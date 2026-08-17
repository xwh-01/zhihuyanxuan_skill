import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync } from "node:fs";
import { homedir, platform } from "node:os";
import path from "node:path";

const delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

class CdpSession {
  constructor(webSocketUrl) {
    this.socket = new WebSocket(webSocketUrl);
    this.nextId = 0;
    this.pending = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.socket.addEventListener("open", resolve, { once: true });
      this.socket.addEventListener("error", reject, { once: true });
    });
    this.socket.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      const request = this.pending.get(message.id);
      if (!request) return;
      this.pending.delete(message.id);
      if (message.error) request.reject(new Error(message.error.message));
      else request.resolve(message.result);
    });
    this.socket.addEventListener("close", () => {
      for (const request of this.pending.values()) request.reject(new Error("Chrome target closed"));
      this.pending.clear();
    });
  }

  async call(method, params = {}) {
    await this.ready;
    const id = ++this.nextId;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  async close() {
    if (this.socket.readyState === WebSocket.CLOSED) return;
    await new Promise((resolve) => {
      const timeout = setTimeout(resolve, 1000);
      this.socket.addEventListener("close", () => {
        clearTimeout(timeout);
        resolve();
      }, { once: true });
      this.socket.close();
    });
  }
}

function jsString(value) {
  return JSON.stringify(String(value ?? ""));
}

class CdpLocator {
  constructor(tab, selector, options = {}) {
    this.tab = tab;
    this.selector = selector;
    this.text = options.text ?? null;
    this.index = options.index ?? null;
  }

  expression(action) {
    const filter = this.text == null
      ? ""
      : `.filter((element) => (element.innerText || element.textContent || '').includes(${jsString(this.text)}))`;
    const selection = this.index == null
      ? `elements`
      : `(elements[${Number(this.index)}] ? [elements[${Number(this.index)}]] : [])`;
    return `(() => { const elements = Array.from(document.querySelectorAll(${jsString(this.selector)}))${filter}; const items = ${selection}; return ${action}; })()`;
  }

  async count() {
    return this.tab.evaluateExpression(this.expression("items.length"));
  }

  nth(index) {
    return new CdpLocator(this.tab, this.selector, { text: this.text, index });
  }

  filter(options = {}) {
    return new CdpLocator(this.tab, this.selector, {
      text: String(options.hasText ?? ""),
      index: this.index,
    });
  }

  async innerText() {
    return this.tab.evaluateExpression(this.expression("items[0]?.innerText || ''"));
  }

  async click() {
    const clicked = await this.tab.evaluateExpression(this.expression(`(() => {
      const element = items[0];
      if (!element) return false;
      element.scrollIntoView({ block: 'center', inline: 'center' });
      element.click();
      return true;
    })()`), { userGesture: true });
    if (!clicked) throw new Error(`No element matched selector: ${this.selector}`);
  }
}

class CdpTab {
  constructor(browser, info) {
    this.browser = browser;
    this.id = String(info.id || info.targetId || "");
    this.info = info;
    this.sessionPromise = null;
    this.playwright = {
      evaluate: async (fn) => this.evaluateExpression(`(${fn.toString()})()`),
      domSnapshot: async () => ({ ok: true }),
      locator: (selector) => new CdpLocator(this, selector),
      waitForLoadState: async (options = {}) => this.waitForLoadState(options),
    };
    this.dom_cua = {
      scroll: async ({ x = 0, y = 0 } = {}) => this.evaluateExpression(
        `(() => { window.scrollBy(${Number(x)}, ${Number(y)}); return {x:scrollX,y:scrollY}; })()`,
        { userGesture: true },
      ),
    };
  }

  async session() {
    if (!this.sessionPromise) {
      this.sessionPromise = (async () => {
        const info = await this.browser.targetInfo(this.id);
        if (!info?.webSocketDebuggerUrl) throw new Error(`Chrome target not found: ${this.id}`);
        const session = new CdpSession(info.webSocketDebuggerUrl);
        this.browser.sessions.add(session);
        await session.call("Page.enable");
        await session.call("Runtime.enable");
        return session;
      })();
    }
    return this.sessionPromise;
  }

  async evaluateExpression(expression, options = {}) {
    const session = await this.session();
    const result = await session.call("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
      userGesture: Boolean(options.userGesture),
    });
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text || "Page evaluation failed");
    }
    return result.result?.value;
  }

  async goto(url) {
    const session = await this.session();
    const result = await session.call("Page.navigate", { url: String(url) });
    if (result.errorText) throw new Error(result.errorText);
    this.info.url = String(url);
  }

  async waitForLoadState(options = {}) {
    const timeoutMs = options.timeoutMs ?? 20000;
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      try {
        const state = await this.evaluateExpression("document.readyState");
        if (state === "interactive" || state === "complete") return;
      } catch {
        // Navigation can briefly replace the execution context.
      }
      await delay(100);
    }
    throw new Error(`Timed out waiting for page load after ${timeoutMs}ms`);
  }

  async url() {
    try {
      return await this.evaluateExpression("location.href");
    } catch {
      return (await this.browser.targetInfo(this.id))?.url || "";
    }
  }

  async close() {
    const response = await fetch(`${this.browser.endpoint}/json/close/${encodeURIComponent(this.id)}`);
    if (!response.ok) throw new Error(`Could not close Chrome target ${this.id}: HTTP ${response.status}`);
    if (this.sessionPromise) await (await this.sessionPromise).close();
  }
}

export class CdpBrowser {
  constructor(endpoint) {
    this.endpoint = endpoint.replace(/\/$/u, "");
    this.sessions = new Set();
    this.tabs = {
      list: async () => this.listTargets(),
      get: async (id) => new CdpTab(this, await this.requireTarget(id)),
      new: async () => {
        const response = await fetch(`${this.endpoint}/json/new?${encodeURIComponent("about:blank")}`, { method: "PUT" });
        if (!response.ok) throw new Error(`Could not create Chrome tab: HTTP ${response.status}`);
        return new CdpTab(this, await response.json());
      },
    };
    this.user = {
      openTabs: async () => this.listTargets(),
      claimTab: async (info) => new CdpTab(this, await this.requireTarget(info.id || info.targetId)),
    };
  }

  async listTargets() {
    const response = await fetch(`${this.endpoint}/json/list`);
    if (!response.ok) throw new Error(`Chrome target list returned HTTP ${response.status}`);
    const targets = await response.json();
    return targets
      .filter((target) => target.type === "page")
      .map((target) => ({ ...target, id: String(target.id || target.targetId || "") }));
  }

  async targetInfo(id) {
    return (await this.listTargets()).find((target) => target.id === String(id)) || null;
  }

  async requireTarget(id) {
    const target = await this.targetInfo(id);
    if (!target) throw new Error(`Chrome target not found: ${id}`);
    return target;
  }

  async documentation() {
    return "Local Chrome CDP adapter bundled with the Yanxuan skill.";
  }

  async disconnect() {
    await Promise.allSettled([...this.sessions].map((session) => session.close()));
    this.sessions.clear();
  }
}

function findChromeExecutable() {
  if (process.env.CHROME_PATH && existsSync(process.env.CHROME_PATH)) return process.env.CHROME_PATH;
  const candidates = platform() === "win32"
    ? [
        path.join(process.env.PROGRAMFILES || "C:\\Program Files", "Google", "Chrome", "Application", "chrome.exe"),
        path.join(process.env["PROGRAMFILES(X86)"] || "C:\\Program Files (x86)", "Google", "Chrome", "Application", "chrome.exe"),
        path.join(process.env.LOCALAPPDATA || "", "Google", "Chrome", "Application", "chrome.exe"),
      ]
    : platform() === "darwin"
      ? ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
      : ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"];
  for (const candidate of candidates) {
    if (path.isAbsolute(candidate) && existsSync(candidate)) return candidate;
    if (!path.isAbsolute(candidate)) {
      const probe = spawnSync("which", [candidate], { encoding: "utf8" });
      if (probe.status === 0 && probe.stdout.trim()) return probe.stdout.trim();
    }
  }
  throw new Error("Google Chrome was not found. Set CHROME_PATH to the browser executable.");
}

async function endpointReady(endpoint) {
  try {
    const response = await fetch(`${endpoint}/json/version`);
    return response.ok;
  } catch {
    return false;
  }
}

export async function connectChrome(options = {}) {
  const port = Number(options.port || process.env.YANXUAN_CHROME_PORT || 9224);
  if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("Invalid Chrome debugging port");
  const endpoint = `http://127.0.0.1:${port}`;
  if (!(await endpointReady(endpoint))) {
    const profileDirectory = path.resolve(
      options.profileDirectory
      || process.env.YANXUAN_CHROME_PROFILE
      || path.join(homedir(), ".yanxuan-skill", "chrome-profile"),
    );
    mkdirSync(profileDirectory, { recursive: true });
    const chrome = findChromeExecutable();
    const args = [
      `--remote-debugging-port=${port}`,
      "--remote-debugging-address=127.0.0.1",
      `--user-data-dir=${profileDirectory}`,
      "--no-first-run",
      "--no-default-browser-check",
    ];
    if (options.headless || process.env.YANXUAN_CHROME_HEADLESS === "1") args.push("--headless=new", "--disable-gpu");
    args.push(options.entryUrl || "about:blank");
    const child = spawn(chrome, args, {
      detached: true,
      stdio: "ignore",
      windowsHide: Boolean(options.headless),
    });
    child.unref();
    const deadline = Date.now() + 20000;
    while (!(await endpointReady(endpoint))) {
      if (Date.now() >= deadline) throw new Error("Chrome CDP did not start within 20 seconds");
      await delay(250);
    }
  }
  return new CdpBrowser(endpoint);
}
