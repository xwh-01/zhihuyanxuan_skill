import { execFile } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { access, copyFile, cp, mkdir, readFile, readdir, rename, rm, stat, unlink, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import { fileURLToPath, pathToFileURL } from "node:url";

export const ENTRY_URL = "https://www.zhihu.com/fiore/h5/vip-web";

const moduleDirectory = path.dirname(fileURLToPath(import.meta.url));
const execFileAsync = promisify(execFile);
const RUN_STATE_FILENAME = "run-state.json";
const RUN_STATE_VERSION = 1;
const RETRY_POLICY_VERSION = 2;
const SCREEN_PIPELINE_VERSION = 2;
const SCREEN_METHOD = "title_first_two_chapters_api";
const tabKey = (value) => String(value?.id ?? "");
const delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));
const recoveredFeedTabs = new WeakMap();

function isArticleUrl(value) {
  try {
    const parsed = new URL(value);
    return parsed.hostname.endsWith("zhihu.com") && /\/market\/paid_column\//u.test(parsed.pathname);
  } catch {
    return false;
  }
}

function isAuthenticationUrl(value) {
  try {
    return /\/(?:signin|login)(?:\/|$)/iu.test(new URL(value).pathname);
  } catch {
    return false;
  }
}

function isBrowserSessionError(error) {
  return /Tab not found|Tab .*not part of browser session|Existing tabs:\s*none|Browser webview.*attach|webview.*detached|Timed out translating CDP input command/iu.test(
    String(error?.message || error || ""),
  );
}

function isStaleFeedInputError(error) {
  return /Unable to translate Input\.dispatchMouseEvent.*No element found at point/isu.test(
    String(error?.message || error || ""),
  );
}

function staleFeedTabError(title, cause) {
  const error = new Error(
    `作品“${title}”所在的列表页点击状态已失效，将重新载入后重试`,
    { cause },
  );
  error.code = "FEED_TAB_STALE";
  return error;
}

function cardOpenError(message, cause = null) {
  const error = new Error(message, cause ? { cause } : undefined);
  error.code = "CARD_OPEN_FAILED";
  return error;
}

async function openDirectArticleTab(browser, title, directUrl, maxAttempts = 3) {
  let lastError = null;
  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    const directTab = await browser.tabs.new();
    try {
      await directTab.goto(directUrl);
      await directTab.playwright.waitForLoadState({ state: "domcontentloaded", timeoutMs: 20000 });
      return { tab: directTab, sourceUrl: await directTab.url() };
    } catch (error) {
      lastError = error;
      await closeArticleTab(directTab);
    }
  }
  if (isBrowserSessionError(lastError)) throw lastError;
  throw cardOpenError(
    `作品“${title}”直达链接打开 ${maxAttempts} 次后仍失败：${lastError?.message || lastError}`,
    lastError,
  );
}

function parseTomlString(value) {
  const text = String(value ?? "").trim();
  if (text.startsWith("'") && text.endsWith("'")) return text.slice(1, -1);
  if (text.startsWith('"') && text.endsWith('"')) {
    try {
      return JSON.parse(text);
    } catch {
      return text.slice(1, -1);
    }
  }
  return null;
}

async function localMarketplaceSources(root) {
  let config;
  try {
    config = await readFile(path.join(root, "config.toml"), "utf8");
  } catch {
    return [];
  }
  const sources = [];
  let inMarketplace = false;
  let sourceType = null;
  let source = null;
  const commitSection = () => {
    if (inMarketplace && sourceType === "local" && source) sources.push(source);
    sourceType = null;
    source = null;
  };
  for (const rawLine of config.split(/\r?\n/u)) {
    const line = rawLine.trim();
    if (line.startsWith("[")) {
      commitSection();
      inMarketplace = /^\[marketplaces\./u.test(line);
      continue;
    }
    if (!inMarketplace || !line || line.startsWith("#")) continue;
    const assignment = line.match(/^([A-Za-z0-9_-]+)\s*=\s*(.+)$/u);
    if (!assignment) continue;
    const value = parseTomlString(assignment[2]);
    if (assignment[1] === "source_type") sourceType = value;
    if (assignment[1] === "source") source = value;
  }
  commitSection();
  return sources;
}

async function cacheMarketplaceBrowserClient(root, sourceClient) {
  const sourceScripts = path.dirname(sourceClient);
  const sourcePlugin = path.dirname(sourceScripts);
  const sourceInfo = await stat(sourceClient);
  const cacheKey = createHash("sha256")
    .update(`full-plugin-v1\0${sourcePlugin}\0${sourceInfo.size}\0${sourceInfo.mtimeMs}`)
    .digest("hex")
    .slice(0, 16);
  const cacheParent = path.join(root, ".tmp", "yanxuan-browser-runtime");
  const runtimeDirectory = path.join(cacheParent, cacheKey);
  const cachedClient = path.join(runtimeDirectory, "browser", "scripts", "browser-client.mjs");
  try {
    await access(cachedClient);
    return cachedClient;
  } catch {
    // Build an executable user-local copy of the packaged Browser runtime.
  }

  await mkdir(cacheParent, { recursive: true });
  const temporaryDirectory = `${runtimeDirectory}.${randomUUID()}.tmp`;
  try {
    await cp(sourcePlugin, path.join(temporaryDirectory, "browser"), { recursive: true });
    await access(path.join(temporaryDirectory, "browser", "scripts", "browser-client.mjs"));
    try {
      await rename(temporaryDirectory, runtimeDirectory);
    } catch (error) {
      try {
        await access(cachedClient);
      } catch {
        await rm(runtimeDirectory, { recursive: true, force: true });
        await rename(temporaryDirectory, runtimeDirectory);
      }
      if (error?.code !== "EEXIST" && error?.code !== "EPERM") {
        await access(cachedClient);
      }
    }
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
  await access(cachedClient);
  return cachedClient;
}

export async function findBrowserClientPath(dataRoot = null) {
  const roots = [
    dataRoot,
    path.resolve(moduleDirectory, "..", "..", ".."),
    globalThis.nodeRepl?.homeDir ? path.join(globalThis.nodeRepl.homeDir, ".codex") : null,
    path.join(homedir(), ".codex"),
  ].filter(Boolean);
  const uniqueRoots = [...new Set(roots.map((root) => path.resolve(root)))];
  const searched = [];
  for (const root of uniqueRoots) {
    const bundledCandidate = path.join(
      root,
      ".tmp",
      "bundled-marketplaces",
      "openai-bundled",
      "plugins",
      "browser",
      "scripts",
      "browser-client.mjs",
    );
    searched.push(bundledCandidate);
    try {
      await access(bundledCandidate);
      return bundledCandidate;
    } catch {
      // Try this root's active versioned cache next.
    }
    const browserCache = path.join(root, "plugins", "cache", "openai-bundled", "browser");
    let versions = [];
    try {
      versions = (await readdir(browserCache, { withFileTypes: true }))
        .filter((entry) => entry.isDirectory())
        .map((entry) => entry.name)
        .sort((left, right) => right.localeCompare(left, undefined, { numeric: true }));
    } catch {
      // Try the next possible Codex home.
    }
    for (const version of versions) {
      const candidate = path.join(browserCache, version, "scripts", "browser-client.mjs");
      searched.push(candidate);
      try {
        await access(candidate);
        return candidate;
      } catch {
        // Try the next installed Browser Plugin version.
      }
    }
    for (const marketplaceSource of await localMarketplaceSources(root)) {
      const sourceCandidates = [
        path.join(marketplaceSource, "plugins", "browser", "scripts", "browser-client.mjs"),
        path.join(marketplaceSource, "browser", "scripts", "browser-client.mjs"),
        path.join(marketplaceSource, "scripts", "browser-client.mjs"),
      ];
      for (const candidate of sourceCandidates) {
        searched.push(candidate);
        try {
          await access(candidate);
          return await cacheMarketplaceBrowserClient(root, candidate);
        } catch {
          // Try the next configured local marketplace layout.
        }
      }
    }
  }
  throw new Error(
    `Codex Browser client was not found in plugin caches or configured local marketplaces. Searched: ${searched.join("; ")}`,
  );
}

export async function connectIab() {
  let initialized = false;
  if (globalThis.agent?.browsers == null) {
    const clientPath = await findBrowserClientPath();
    const { setupBrowserRuntime } = await import(pathToFileURL(clientPath).href);
    await setupBrowserRuntime({ globals: globalThis });
    initialized = true;
  }
  if (globalThis.iab == null) {
    globalThis.iab = await globalThis.agent.browsers.get("iab");
    initialized = true;
  }
  return {
    browser: globalThis.iab,
    documentation: initialized ? await globalThis.iab.documentation() : null,
  };
}

export function parseLikeCount(value) {
  const normalized = String(value ?? "")
    .trim()
    .replace(/[，,\s]/g, "")
    .replace(/赞同$/u, "")
    .toLowerCase();
  const match = normalized.match(/^(\d+(?:\.\d+)?)(万|w)?$/u);
  if (!match) return null;
  const multiplier = match[2] ? 10000 : 1;
  return Math.round(Number(match[1]) * multiplier);
}

export async function claimFeedTab(browser, entryUrl = ENTRY_URL) {
  const userTabs = await browser.user.openTabs();
  const matches = userTabs.filter((tab) => {
    try {
      return new URL(tab.url).href === new URL(entryUrl).href;
    } catch {
      return tab.url === entryUrl;
    }
  });
  if (matches.length > 1) {
    throw new Error(`发现 ${matches.length} 个盐选入口页，请只保留一个后重试`);
  }
  if (matches.length === 1) {
    const claimed = await browser.user.claimTab(matches[0]);
    recoveredFeedTabs.set(browser, claimed);
    return claimed;
  }
  const tab = await browser.tabs.new();
  await tab.goto(entryUrl);
  await tab.playwright.waitForLoadState({ state: "domcontentloaded", timeoutMs: 20000 });
  recoveredFeedTabs.set(browser, tab);
  return tab;
}

async function ensureFeedTab(browser, providedTab) {
  const candidates = [...new Set([providedTab, recoveredFeedTabs.get(browser)].filter(Boolean))];
  for (const candidate of candidates) {
    try {
      const currentUrl = await candidate.url();
      let isEntry = false;
      try {
        isEntry = new URL(currentUrl).href === new URL(ENTRY_URL).href;
      } catch {
        // A released Browser tab can briefly report an empty URL.
      }
      if (!isEntry) {
        await candidate.goto(ENTRY_URL);
        await candidate.playwright.waitForLoadState({ state: "domcontentloaded", timeoutMs: 20000 });
        await readWatchingCards(candidate);
      }
      recoveredFeedTabs.set(browser, candidate);
      return candidate;
    } catch (error) {
      if (!isBrowserSessionError(error)) throw error;
    }
  }
  const claimed = await claimFeedTab(browser);
  await readWatchingCards(claimed);
  return claimed;
}

async function discardFeedTab(browser, feedTab) {
  if (recoveredFeedTabs.get(browser) === feedTab) recoveredFeedTabs.delete(browser);
  try {
    await feedTab?.close();
  } catch {
    // A stale or released feed tab may already be gone.
  }
}

async function readWatchingCards(feedTab, options = {}) {
  const timeoutMs = options.timeoutMs ?? 20000;
  if (!Number.isFinite(timeoutMs) || timeoutMs < 250) {
    throw new Error("timeoutMs must be at least 250 milliseconds");
  }
  const deadline = Date.now() + timeoutMs;
  let cards = null;
  while (Date.now() < deadline) {
    try {
      const result = await feedTab.playwright.evaluate(() => {
        const headings = Array.from(document.querySelectorAll("section *")).filter(
          (element) => (element.textContent || "").trim() === "大家在看",
        );
        const sections = [...new Set(headings.map((element) => element.closest("section")).filter(Boolean))];
        if (sections.length !== 1) return { sectionCount: sections.length, cards: [] };
        const sectionClass = Array.from(sections[0].classList).find((name) => name.includes("feedSection"))
          || Array.from(sections[0].classList)[0]
          || "";
        const extracted = Array.from(sections[0].querySelectorAll('[role="button"]'))
          .map((card, cardIndex) => {
            const lines = (card.innerText || "")
              .split(/\n+/u)
              .map((line) => line.trim())
              .filter(Boolean);
            const explicitLike = lines
              .map((line) => line.match(/\d+(?:\.\d+)?\s*(?:万|w)?\s*赞同/iu)?.[0] || "")
              .find(Boolean);
            const compactLike = [...lines]
              .reverse()
              .find((line) => /^\d+(?:\.\d+)?\s*(?:万|w)?$/iu.test(line));
            const likeText = explicitLike || compactLike || "";
            const type = lines.find((line, index) => index > 0 && line.includes("·") && !/评论|第\s*\d+\s*名/u.test(line)) || "";
            const link = card.closest("a[href]") || card.querySelector("a[href]");
            return { title: lines[0] || "", type, likeText, href: link?.href || "", cardIndex, sectionClass };
          })
          .filter((card) => card.title && card.likeText);
        return { sectionCount: sections.length, cards: extracted };
      });
      if (result.sectionCount > 1) {
        throw new Error(`“大家在看”容器数量应为 1，实际为 ${result.sectionCount}`);
      }
      if (result.sectionCount === 1 && result.cards.length > 0) {
        cards = result.cards;
        break;
      }
    } catch (error) {
      if (isBrowserSessionError(error)) throw error;
      cards = null;
    }
    await delay(300);
  }
  if (cards == null) {
    const currentUrl = await feedTab.url();
    if (isAuthenticationUrl(currentUrl)) {
      const error = new Error("Zhihu authentication is required in the current browser session");
      error.code = "AUTH_REQUIRED";
      throw error;
    }
    const error = new Error(`等待“大家在看”模块加载超时，当前页面：${currentUrl}`);
    error.code = "FEED_LOAD_TIMEOUT";
    throw error;
  }
  return cards.map((card) => ({ ...card, likeCount: parseLikeCount(card.likeText) }));
}

async function readWatchingScrollState(feedTab) {
  return feedTab.playwright.evaluate(() => {
    const headings = Array.from(document.querySelectorAll("section *")).filter(
      (element) => (element.textContent || "").trim() === "大家在看",
    );
    const sections = [...new Set(headings.map((element) => element.closest("section")).filter(Boolean))];
    if (sections.length !== 1) return { sectionCount: sections.length };

    const documentScroller = document.scrollingElement || document.documentElement;
    let scroller = sections[0];
    while (scroller && scroller !== document.body && scroller !== document.documentElement) {
      const style = getComputedStyle(scroller);
      const canScroll = /^(auto|scroll|overlay)$/u.test(style.overflowY);
      if (canScroll && scroller.scrollHeight > scroller.clientHeight + 1) break;
      scroller = scroller.parentElement;
    }
    if (!scroller || scroller === document.body || scroller === document.documentElement) {
      scroller = documentScroller;
    }

    const usesDocumentScroller = scroller === documentScroller;
    const viewportHeight = usesDocumentScroller ? window.innerHeight : scroller.clientHeight;
    return {
      sectionCount: 1,
      usesDocumentScroller,
      scrollTop: scroller.scrollTop,
      scrollHeight: scroller.scrollHeight,
      viewportHeight,
    };
  });
}

async function scrollWatchingFeed(feedTab) {
  const before = await readWatchingScrollState(feedTab);
  if (before.sectionCount !== 1) return before;
  if (!before.usesDocumentScroller) {
    throw new Error("“大家在看”使用了不受支持的内部滚动容器");
  }
  const step = Math.max(Math.floor(before.viewportHeight * 0.8), 480);
  await feedTab.dom_cua.scroll({ x: 0, y: step });
  const after = await readWatchingScrollState(feedTab);
  return {
    sectionCount: after.sectionCount,
    afterTop: after.scrollTop,
    scrollHeight: after.scrollHeight,
    viewportHeight: after.viewportHeight,
  };
}

async function resetWatchingFeed(feedTab) {
  let state = await readWatchingScrollState(feedTab);
  if (state.sectionCount !== 1) throw new Error(`“大家在看”容器数量应为 1，实际为 ${state.sectionCount}`);
  if (!state.usesDocumentScroller) throw new Error("“大家在看”使用了不受支持的内部滚动容器");
  for (let attempt = 0; attempt < 3 && state.scrollTop > 4; attempt += 1) {
    await feedTab.dom_cua.scroll({ x: 0, y: -Math.max(state.scrollHeight, state.scrollTop + state.viewportHeight) });
    await delay(100);
    state = await readWatchingScrollState(feedTab);
  }
  if (state.scrollTop > 4) throw new Error("无法将“大家在看”列表滚动到顶部");
  await delay(300);
}

export async function collectWatchingCards(feedTab, options = {}) {
  const limit = options.limit;
  const minLikeCount = options.minLikeCount ?? 0;
  const targetTitle = String(options.targetTitle ?? "").trim();
  if (!Number.isInteger(limit) || limit < 1) throw new Error("采集批次数量 limit 必须是正整数");
  if (!Number.isFinite(minLikeCount) || minLikeCount < 0) {
    throw new Error("最低点赞数 minLikeCount 必须是非负数");
  }
  if (options.excludedTitles != null && !Array.isArray(options.excludedTitles)) {
    throw new Error("excludedTitles 必须是标题数组");
  }
  const excludedTitles = new Set(
    (options.excludedTitles ?? []).map((title) => String(title).trim()).filter(Boolean),
  );
  const pollMs = options.pollMs ?? 500;
  const stableMs = options.stableMs ?? 8000;
  const stalledMs = options.stalledMs ?? 12000;
  const maxDurationMs = options.maxDurationMs ?? null;
  if (maxDurationMs != null && (!Number.isFinite(maxDurationMs) || maxDurationMs < 1000)) {
    throw new Error("maxDurationMs must be null or at least 1000 milliseconds");
  }
  const deadline = maxDurationMs == null ? null : Date.now() + maxDurationMs;
  await feedTab.playwright.domSnapshot();

  const collected = new Map();
  let deadlineReached = false;
  let bottomWithoutChangeAt = null;
  let lastProgressAt = Date.now();
  let previousScrollTop = null;
  let previousScrollHeight = null;
  while (true) {
    const remainingMs = deadline == null ? null : deadline - Date.now();
    if (remainingMs != null && remainingMs <= 0) {
      deadlineReached = true;
      break;
    }
    const cards = await readWatchingCards(feedTab, {
      timeoutMs: remainingMs == null ? 20000 : Math.max(250, Math.min(5000, remainingMs)),
    });
    const previousSize = collected.size;
    for (const card of cards) {
      if (targetTitle && card.title !== targetTitle) continue;
      if (excludedTitles.has(card.title)) continue;
      if (minLikeCount > 0 && (card.likeCount == null || card.likeCount < minLikeCount)) continue;
      collected.set(card.title, card);
    }
    const changed = collected.size > previousSize;
    if (collected.size >= limit) {
      return {
        cards: [...collected.values()].slice(0, limit),
        exhausted: false,
        deadlineReached: false,
        stopReason: "limit",
      };
    }
    if (deadline != null && Date.now() >= deadline) {
      deadlineReached = true;
      break;
    }
    const scroll = await scrollWatchingFeed(feedTab);
    if (scroll.sectionCount !== 1) {
      throw new Error(`“大家在看”容器数量应为 1，实际为 ${scroll.sectionCount}`);
    }

    const now = Date.now();
    const moved = previousScrollTop == null
      || scroll.afterTop !== previousScrollTop
      || scroll.scrollHeight !== previousScrollHeight;
    if (changed || moved) lastProgressAt = now;
    previousScrollTop = scroll.afterTop;
    previousScrollHeight = scroll.scrollHeight;

    const atBottom = scroll.afterTop + scroll.viewportHeight >= scroll.scrollHeight - 4;
    if (changed || !atBottom) {
      bottomWithoutChangeAt = null;
    } else if (bottomWithoutChangeAt == null) {
      bottomWithoutChangeAt = now;
    } else if (now - bottomWithoutChangeAt >= stableMs) {
      break;
    }
    if (!changed && !moved && now - lastProgressAt >= stalledMs) break;
    if (deadline != null && now >= deadline) {
      deadlineReached = true;
      break;
    }
    await delay(pollMs);
  }
  return {
    cards: [...collected.values()],
    exhausted: !deadlineReached,
    deadlineReached,
    stopReason: deadlineReached ? "scan_timeout" : "stable_bottom",
  };
}

export async function openCardOnce(browser, feedTab, title, options = {}) {
  const pollMs = options.pollMs ?? 200;
  const settleMs = options.settleMs ?? 400;
  const maxClickAttempts = 3;
  const attemptTimeoutsMs = options.attemptTimeoutsMs ?? [2500, 2500, 5000];
  if (
    !Array.isArray(attemptTimeoutsMs)
    || attemptTimeoutsMs.length !== maxClickAttempts
    || attemptTimeoutsMs.some((value) => !Number.isFinite(value) || value < pollMs)
  ) {
    throw new Error("attemptTimeoutsMs must contain three valid click wait durations");
  }
  if (!title || typeof title !== "string") throw new Error("作品标题不能为空");

  let directUrl = null;
  try {
    const parsed = new URL(options.href || "");
    if (parsed.hostname.endsWith("zhihu.com") && /\/market\/paid_column\//u.test(parsed.pathname)) {
      directUrl = parsed.href;
    }
  } catch {
    // Fall back to the visible card when the feed exposes no usable URL.
  }
  if (directUrl) {
    return openDirectArticleTab(browser, title, directUrl, maxClickAttempts);
  }

  const safeSectionClass = String(options.sectionClass || "").replace(/\\/gu, "\\\\").replace(/"/gu, '\\"');
  const scopedSelector = safeSectionClass
    ? `section[class~="${safeSectionClass}"] [role="button"]`
    : '[role="button"]';
  const cardIndex = Number.isInteger(options.cardIndex) ? options.cardIndex : null;
  const resolveClickableCard = async () => {
    await feedTab.playwright.domSnapshot();
    const scopedCards = feedTab.playwright.locator(scopedSelector);
    const scopedCount = await scopedCards.count();
    let card;
    if (cardIndex != null && cardIndex >= 0 && cardIndex < scopedCount) {
      card = scopedCards.nth(cardIndex);
      const indexedTitle = (await card.innerText()).split(/\n+/u)[0]?.trim();
      if (indexedTitle !== title) {
        throw new Error(`作品“${title}”卡片位置已经变化，请重新采集当前视图`);
      }
    } else {
      card = scopedCards.filter({ hasText: title });
    }
    const cardCount = await card.count();
    if (cardCount !== 1) throw new Error(`作品“${title}”卡片数量应为 1，实际为 ${cardCount}`);
    return card;
  };

  const [beforeAgentTabs, beforeUserTabs] = await Promise.all([
    browser.tabs.list(),
    browser.user.openTabs(),
  ]);
  const beforeAgentIds = new Set(beforeAgentTabs.map(tabKey));
  const beforeUserIds = new Set(beforeUserTabs.map(tabKey));
  const discoverAddedTabs = async () => {
    const [agentTabs, userTabs] = await Promise.all([
      browser.tabs.list(),
      browser.user.openTabs(),
    ]);
    const addedAgent = agentTabs
      .filter((tab) => !beforeAgentIds.has(tabKey(tab)))
      .map((info) => ({ surface: "agent", info }));
    const addedAgentIds = new Set(addedAgent.map((entry) => tabKey(entry.info)));
    const addedUser = userTabs
      .filter((tab) => !beforeUserIds.has(tabKey(tab)) && !addedAgentIds.has(tabKey(tab)))
      .map((info) => ({ surface: "user", info }));
    return [...addedAgent, ...addedUser];
  };
  const acquireDiscoveredTab = (entry) => entry.surface === "agent"
    ? browser.tabs.get(tabKey(entry.info))
    : browser.user.claimTab(entry.info);

  const feedUrlBefore = await feedTab.url();
  let added = [];
  let clickAttempts = 0;
  let successfulClicks = 0;
  let lastClickError = null;
  for (let attempt = 1; attempt <= maxClickAttempts; attempt += 1) {
    clickAttempts = attempt;
    let clickFailed = false;
    try {
      const clickableCard = await resolveClickableCard();
      await clickableCard.click();
      successfulClicks += 1;
    } catch (error) {
      if (isStaleFeedInputError(error)) throw staleFeedTabError(title, error);
      clickFailed = true;
      lastClickError = error;
    }

    const attemptTimeoutMs = Math.max(pollMs, attemptTimeoutsMs[attempt - 1]);
    const attemptDeadline = Date.now() + (clickFailed ? Math.min(attemptTimeoutMs, 1000) : attemptTimeoutMs);
    while (Date.now() < attemptDeadline) {
      added = await discoverAddedTabs();
      if (added.length > 0) break;
      const currentFeedUrl = await feedTab.url();
      if (currentFeedUrl !== feedUrlBefore && isArticleUrl(currentFeedUrl)) {
        await delay(settleMs);
        return { tab: feedTab, sourceUrl: currentFeedUrl, usesFeedTab: true };
      }
      await delay(pollMs);
    }
    if (added.length > 0) break;

    added = await discoverAddedTabs();
    if (added.length > 0) break;
  }
  if (added.length === 0) {
    if (successfulClicks === 0 && lastClickError) {
      if (isBrowserSessionError(lastClickError)) throw lastClickError;
      throw cardOpenError(
        `作品“${title}”点击 ${maxClickAttempts} 次均失败：${lastClickError?.message || lastClickError}`,
        lastClickError,
      );
    }
    throw cardOpenError(`作品“${title}”点击 ${maxClickAttempts} 次后仍没有打开文章页`);
  }

  await delay(settleMs);
  const settled = await discoverAddedTabs();
  if (settled.length > 0) added = settled;
  const preferred = added.find((entry) => isArticleUrl(entry.info.url)) ?? added[0];
  for (const entry of added) {
    if (entry.surface === preferred?.surface && tabKey(entry.info) === tabKey(preferred?.info)) continue;
    try {
      const extraTab = await acquireDiscoveredTab(entry);
      await closeArticleTab(extraTab);
    } catch {
      // Continue closing the remaining duplicate popups.
    }
  }
  if (!preferred) {
    throw new Error(`作品“${title}”点击 ${clickAttempts} 次后没有可用文章标签页`);
  }
  let claimedTab = null;
  try {
    claimedTab = await acquireDiscoveredTab(preferred);
    await claimedTab.playwright.waitForLoadState({ state: "domcontentloaded", timeoutMs: 20000 });
    return { tab: claimedTab, sourceUrl: await claimedTab.url() };
  } catch (error) {
    await closeArticleTab(claimedTab);
    throw error;
  }
}

async function extractCurrentArticleSection(articleTab) {
  return articleTab.playwright.evaluate(() => {
    const main = document.querySelector("main");
    const mainText = (main?.innerText || "").replace(/\s+/gu, " ");
    const paragraphs = Array.from(document.querySelectorAll("main h2, main h3, main p"))
      .map((element) => element.innerText)
      .filter((text) => text != null && text.trim());
    const first = document.querySelector("main p");
    const fontFamily = first
      ? getComputedStyle(first).fontFamily.split(",")[0].replace(/["']/gu, "").trim()
      : "";
    let fontBase64 = null;
    if (fontFamily.startsWith("zh_")) {
      for (const sheet of Array.from(document.styleSheets)) {
        try {
          for (const rule of Array.from(sheet.cssRules || [])) {
            if (rule.type !== CSSRule.FONT_FACE_RULE) continue;
            const family = rule.style.getPropertyValue("font-family").replace(/["']/gu, "").trim();
            const weight = rule.style.getPropertyValue("font-weight").trim();
            if (family !== fontFamily || !["", "normal", "400"].includes(weight)) continue;
            const match = rule.cssText.match(/base64,([^"')]+)/iu);
            if (match) fontBase64 = match[1];
          }
        } catch {
          // Cross-origin stylesheets are irrelevant to the inline article font.
        }
        if (fontBase64) break;
      }
    }
    const nextControl = Array.from(document.querySelectorAll("a[href], button, [role='button']")).find((element) => {
      const text = (element.textContent || "").replace(/\s+/gu, "");
      return text.includes("点击查看下一节") || /^(?:下一节|下一章)$/u.test(text);
    });
    const nextAnchor = nextControl?.closest("a[href]") || nextControl?.querySelector?.("a[href]");
    const rawNextUrl = nextAnchor?.href
      || nextControl?.getAttribute?.("data-href")
      || nextControl?.getAttribute?.("data-url")
      || "";
    return {
      paragraphs,
      paragraphCount: paragraphs.length,
      fontFamily,
      fontBase64,
      sectionTitle: (document.querySelector("main h1")?.innerText || document.querySelector("h1")?.innerText || "").trim(),
      hasNextSection: Boolean(nextControl),
      nextSectionUrl: rawNextUrl ? new URL(rawNextUrl, location.href).href : null,
      accessBlocked: /(?:登录后|开通|成为).{0,12}(?:盐选)?会员.{0,12}(?:阅读|查看)|仅限.{0,8}会员/u.test(mainText),
    };
  });
}

function paidColumnId(value) {
  try {
    return new URL(value).pathname.match(/\/market\/paid_column\/([^/]+)\/section\//u)?.[1] ?? null;
  } catch {
    return null;
  }
}

export async function extractArticle(articleTab, options = {}) {
  const maxSections = options.maxSections ?? 200;
  if (!Number.isInteger(maxSections) || maxSections < 1) throw new Error("maxSections must be a positive integer");
  const firstUrl = await articleTab.url();
  const columnId = paidColumnId(firstUrl);
  const visited = new Set();
  const sections = [];
  let currentUrl = firstUrl;
  let encounteredNextSection = false;

  if (isAuthenticationUrl(firstUrl)) {
    const error = new Error("Zhihu authentication is required in the current browser session");
    error.code = "AUTH_REQUIRED";
    throw error;
  }

  while (sections.length < maxSections) {
    if (visited.has(currentUrl)) throw new Error(`Article section loop detected at ${currentUrl}`);
    visited.add(currentUrl);
    const section = await extractCurrentArticleSection(articleTab, options);
    if (section.accessBlocked) {
      const error = new Error("Zhihu membership authentication is required in the current browser session");
      error.code = "AUTH_REQUIRED";
      throw error;
    }
    if (!section.paragraphs.length || section.paragraphs.join("").trim().length < 100) {
      throw new Error(`Article section has no complete readable body: ${currentUrl}`);
    }
    sections.push({ ...section, sourceUrl: currentUrl });
    encounteredNextSection ||= section.hasNextSection;
    if (!section.hasNextSection) break;
    if (!section.nextSectionUrl) {
      throw new Error(`Next-section control has no navigable URL: ${currentUrl}`);
    }
    const nextColumnId = paidColumnId(section.nextSectionUrl);
    if (!columnId || nextColumnId !== columnId) break;
    currentUrl = section.nextSectionUrl;
    await articleTab.goto(currentUrl);
    await articleTab.playwright.waitForLoadState({ state: "domcontentloaded", timeoutMs: 20000 });
  }
  if (sections.length >= maxSections && sections.at(-1)?.hasNextSection) {
    throw new Error(`Article exceeded the ${maxSections}-section safety limit`);
  }

  return {
    sections,
    paragraphs: sections.flatMap((section) => section.paragraphs),
    paragraphCount: sections.reduce((total, section) => total + section.paragraphCount, 0),
    sectionCount: sections.length,
    sectionUrls: sections.map((section) => section.sourceUrl),
    hasNextSection: encounteredNextSection,
    extractionComplete: true,
  };
}

export async function writeArticleProbe(article, outputDirectory, stem = "article") {
  if (!article || !Array.isArray(article.paragraphs)) throw new Error("无有效正文数据");
  const directory = path.resolve(outputDirectory);
  await mkdir(directory, { recursive: true });
  const rawTextPath = path.join(directory, `${stem}.raw.txt`);
  await writeFile(rawTextPath, article.paragraphs.join("\n\n"), "utf8");
  let fontPath = null;
  if (article.fontBase64) {
    fontPath = path.join(directory, `${stem}.ttf`);
    await writeFile(fontPath, Buffer.from(article.fontBase64, "base64"));
  }
  return { rawTextPath, fontPath };
}

function normalizeRunMode(value) {
  const mode = String(value ?? "").trim().toLowerCase();
  if (["full", "full-delivery", "delivery"].includes(mode)) return "full-delivery";
  if (["review", "review-only"].includes(mode)) return "review-only";
  throw new Error("Run mode must be full-delivery or review-only");
}

function normalizeTitles(values) {
  if (!Array.isArray(values)) throw new Error("existingTitles must be an array");
  return [...new Set(values.map((value) => String(value).trim()).filter(Boolean))];
}

function runStatePath(outputDirectory) {
  return path.join(path.resolve(outputDirectory), RUN_STATE_FILENAME);
}

function validateRunState(state) {
  if (state?.version !== RUN_STATE_VERSION) throw new Error("Unsupported Yanxuan run-state version");
  if (state?.screenPipelineVersion !== SCREEN_PIPELINE_VERSION) {
    throw new Error("This run predates the opening-screen pipeline; start a new run directory");
  }
  if (!Number.isInteger(state.target) || state.target < 1) throw new Error("Invalid run-state target");
  if (!Array.isArray(state.existingTitles) || !Array.isArray(state.candidates)) {
    throw new Error("Invalid Yanxuan run-state structure");
  }
  normalizeRunMode(state.mode);
  return state;
}

function migrateRetryPolicy(state) {
  if (state.retryPolicyVersion === RETRY_POLICY_VERSION) return false;
  for (const candidate of state.candidates) {
    const missedOpenedTab = candidate.status === "failed"
      && candidate.failureStage === "extract_or_decode"
      && /点击\s*3\s*次后仍没有打开文章页/u.test(String(candidate.error || ""));
    if (!missedOpenedTab) continue;
    candidate.status = "retry_pending";
    candidate.attempts = 0;
    candidate.retryReason = candidate.error;
    delete candidate.failedAt;
  }
  if (state.candidates.some((candidate) => candidate.status === "retry_pending")) {
    state.feedExhausted = false;
  }
  state.retryPolicyVersion = RETRY_POLICY_VERSION;
  return true;
}

async function loadRunState(outputDirectory) {
  const statePath = runStatePath(outputDirectory);
  const state = JSON.parse(await readFile(statePath, "utf8"));
  return { statePath, state: validateRunState(state) };
}

async function saveRunState(outputDirectory, state) {
  const directory = path.resolve(outputDirectory);
  await mkdir(directory, { recursive: true });
  state.updatedAt = new Date().toISOString();
  const statePath = runStatePath(directory);
  const temporaryPath = `${statePath}.${randomUUID()}.tmp`;
  await writeFile(temporaryPath, `${JSON.stringify(state, null, 2)}\n`, "utf8");
  try {
    await rename(temporaryPath, statePath);
  } catch (error) {
    try {
      await unlink(temporaryPath);
    } catch {
      // Preserve the original state error.
    }
    throw error;
  }
  return statePath;
}

function summarizeRunState(state) {
  const reviewed = state.candidates.filter(
    (candidate) => candidate.status === "reviewed" && candidate.extractionComplete === true,
  );
  const suitable = reviewed.filter((candidate) => candidate.verdict === "Suitable");
  const failed = state.candidates.filter((candidate) => candidate.status === "failed");
  const awaitingReview = state.candidates.filter((candidate) => candidate.status === "ready_for_review");
  const discarded = state.candidates.filter((candidate) => candidate.status === "discarded");
  return {
    status: state.status,
    target: state.target,
    mode: state.mode,
    reviewed: reviewed.length,
    completedSelections: suitable.length,
    suitable: suitable.length,
    rejected: reviewed.length - suitable.length,
    failed: failed.length,
    queuedForReview: awaitingReview.length,
    discarded: discarded.length,
    discovered: state.candidates.length,
    feedExhausted: Boolean(state.feedExhausted),
    awaitingReview: awaitingReview[0]?.title ?? null,
  };
}

function publicCandidate(candidate) {
  if (!candidate) return null;
  return {
    sequence: candidate.sequence,
    title: candidate.title,
    type: candidate.type,
    likeText: candidate.likeText,
    likeCount: candidate.likeCount,
    sourceUrl: candidate.sourceUrl,
    paragraphCount: candidate.paragraphCount,
    hasNextSection: candidate.hasNextSection,
    sectionCount: candidate.sectionCount,
    extractionComplete: candidate.extractionComplete,
    rawTextPath: candidate.rawTextPath,
    fontPath: candidate.fontPath,
    decodedTextPath: candidate.decodedTextPath,
    decodedSha256: candidate.decodedSha256,
    decodedTextLength: candidate.decodedTextLength,
    reviewOffset: candidate.reviewOffset,
    verdict: candidate.verdict,
    reason: candidate.reason,
    screenMethod: candidate.screenMethod,
    screeningReceipt: candidate.screeningReceipt,
    status: candidate.status,
    attempts: candidate.attempts,
    error: candidate.error,
  };
}

export async function createOrResumeRun(outputDirectory, options = {}) {
  const target = Number(options.target);
  if (!Number.isInteger(target) || target < 1) throw new Error("Run target must be a positive integer");
  const mode = normalizeRunMode(options.mode);
  const existingTitles = normalizeTitles(options.existingTitles ?? []);
  const directory = path.resolve(outputDirectory);
  let state;
  let resumed = false;
  try {
    ({ state } = await loadRunState(directory));
    resumed = true;
    if (state.target !== target || normalizeRunMode(state.mode) !== mode) {
      throw new Error("Existing run-state target or mode does not match this run");
    }
    state.existingTitles = normalizeTitles([...state.existingTitles, ...existingTitles]);
    migrateRetryPolicy(state);
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
    const now = new Date().toISOString();
    state = {
      version: RUN_STATE_VERSION,
      status: "running",
      target,
      mode,
      existingTitles,
      retryPolicyVersion: RETRY_POLICY_VERSION,
      screenPipelineVersion: SCREEN_PIPELINE_VERSION,
      feedExhausted: false,
      candidates: [],
      createdAt: now,
      updatedAt: now,
    };
  }
  const statePath = await saveRunState(directory, state);
  return {
    runDirectory: directory,
    statePath,
    target: state.target,
    mode: state.mode,
    resumed,
    summary: summarizeRunState(state),
  };
}

export async function getRunState(outputDirectory) {
  const { statePath, state } = await loadRunState(outputDirectory);
  return { statePath, state, summary: summarizeRunState(state) };
}

async function decodeArticleProbe(article, probe, outputDirectory, stem, options = {}) {
  const decodedTextPath = path.join(path.resolve(outputDirectory), `${stem}.decoded.txt`);
  if (!article.fontFamily.startsWith("zh_")) {
    await copyFile(probe.rawTextPath, decodedTextPath);
    return { decodedTextPath, decoderReport: { mode: "plain-text" } };
  }
  if (!probe.fontPath) throw new Error("Dynamic article font was detected but no font file was extracted");
  const decoderPath = path.join(moduleDirectory, "decode_zhihu_font.py");
  const inheritedEnv = globalThis.process?.env;
  const python = options.pythonExecutable || inheritedEnv?.PYTHON || "python";
  const { stdout } = await execFileAsync(
    python,
    ["-X", "utf8", decoderPath, probe.rawTextPath, probe.fontPath, decodedTextPath, "--json"],
    {
      encoding: "utf8",
      windowsHide: true,
      maxBuffer: 8 * 1024 * 1024,
      env: inheritedEnv ? { ...inheritedEnv, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" } : undefined,
    },
  );
  let decoderReport = null;
  try {
    decoderReport = JSON.parse(stdout.trim());
  } catch {
    decoderReport = { mode: "dynamic-font", output: decodedTextPath };
  }
  return { decodedTextPath, decoderReport };
}

async function decodeExtractedArticle(article, outputDirectory, stem, options = {}) {
  if (!Array.isArray(article.sections) || article.sections.length < 1 || article.extractionComplete !== true) {
    throw new Error("The complete article section set was not extracted");
  }
  const directory = path.resolve(outputDirectory);
  const artifactPaths = [];
  const decodedSections = [];
  const reports = [];
  let firstFontPath = null;
  try {
    for (let index = 0; index < article.sections.length; index += 1) {
      const section = article.sections[index];
      const sectionStem = article.sections.length === 1
        ? stem
        : `${stem}.section-${String(index + 1).padStart(3, "0")}`;
      const probe = await writeArticleProbe(section, directory, sectionStem);
      artifactPaths.push(probe.rawTextPath);
      if (probe.fontPath) {
        artifactPaths.push(probe.fontPath);
        firstFontPath ??= probe.fontPath;
      }
      const decoded = await decodeArticleProbe(section, probe, directory, sectionStem, options);
      artifactPaths.push(decoded.decodedTextPath);
      decodedSections.push((await readFile(decoded.decodedTextPath, "utf8")).trim());
      reports.push({ section: index + 1, ...decoded.decoderReport });
    }

    const rawTextPath = path.join(directory, `${stem}.raw.txt`);
    const decodedTextPath = path.join(directory, `${stem}.decoded.txt`);
    if (article.sections.length > 1) {
      const rawSections = article.sections.map((section) => section.paragraphs.join("\n\n").trim());
      await writeFile(rawTextPath, `${rawSections.join("\n\n").trim()}\n`, "utf8");
      await writeFile(decodedTextPath, `${decodedSections.join("\n\n").trim()}\n`, "utf8");
      artifactPaths.push(rawTextPath, decodedTextPath);
    }
    return {
      rawTextPath,
      fontPath: firstFontPath,
      decodedTextPath,
      artifactPaths: [...new Set(artifactPaths)],
      decoderReport: reports,
    };
  } catch (error) {
    for (const artifactPath of new Set(artifactPaths)) {
      try {
        await unlink(artifactPath);
      } catch (cleanupError) {
        if (cleanupError?.code !== "ENOENT") error.cleanupError = String(cleanupError?.message || cleanupError);
      }
    }
    throw error;
  }
}

async function closeArticleTab(tab) {
  if (!tab) return;
  try {
    await tab.close();
  } catch {
    // The browser may already have released the popup tab.
  }
}

function sha256Text(value) {
  return createHash("sha256").update(value, "utf8").digest("hex");
}

function plannedArticleArtifactPaths(article, directory, stem) {
  const paths = [];
  for (let index = 0; index < article.sections.length; index += 1) {
    const sectionStem = article.sections.length === 1
      ? stem
      : `${stem}.section-${String(index + 1).padStart(3, "0")}`;
    paths.push(
      path.join(directory, `${sectionStem}.raw.txt`),
      path.join(directory, `${sectionStem}.ttf`),
      path.join(directory, `${sectionStem}.decoded.txt`),
    );
  }
  if (article.sections.length > 1) {
    paths.push(path.join(directory, `${stem}.raw.txt`), path.join(directory, `${stem}.decoded.txt`));
  }
  return [...new Set(paths)];
}

async function maintainLongBrowserRun(browser, feedTab, directory, state, every) {
  if (!Number.isInteger(every) || every < 1) return feedTab;
  const completed = state.candidates.length;
  if (completed === 0 || completed % every !== 0 || state.browserMaintenanceAt === completed) {
    return feedTab;
  }
  const feedId = tabKey(feedTab);
  for (const info of await browser.tabs.list()) {
    if (tabKey(info) === feedId || !isArticleUrl(info.url)) continue;
    try {
      await closeArticleTab(await browser.tabs.get(tabKey(info)));
    } catch {
      // Continue cleaning the remaining stale article tabs.
    }
  }
  await feedTab.goto(ENTRY_URL);
  await feedTab.playwright.waitForLoadState({ state: "domcontentloaded", timeoutMs: 20000 });
  await readWatchingCards(feedTab);
  state.browserMaintenanceAt = completed;
  state.lastAction = `browser_maintenance:${completed}`;
  await saveRunState(directory, state);
  recoveredFeedTabs.set(browser, feedTab);
  return feedTab;
}

async function startCandidateDecodeJob(browser, activeFeedTab, directory, state, options) {
  const minLikeCount = options.minLikeCount;
  const maxCandidateAttempts = options.maxCandidateAttempts;
  const retryCandidate = state.candidates.find((candidate) => candidate.status === "retry_pending");
  if (retryCandidate) await resetWatchingFeed(activeFeedTab);
  const excludedTitles = normalizeTitles([
    ...state.existingTitles,
    ...state.candidates
      .filter((item) => item.status !== "retry_pending")
      .map((item) => item.title),
  ]);
  state.lastAction = retryCandidate ? `relocate:${retryCandidate.title}` : "collect_feed_card";
  state.lastError = null;
  await saveRunState(directory, state);

  let batch;
  try {
    batch = await collectWatchingCards(activeFeedTab, {
      limit: 1,
      minLikeCount,
      excludedTitles,
      targetTitle: retryCandidate?.title,
      maxDurationMs: retryCandidate ? (options.retryRelocateTimeoutMs ?? 15000) : null,
    });
  } catch (error) {
    state.lastError = String(error?.message || error);
    state.lastErrorAt = new Date().toISOString();
    await saveRunState(directory, state);
    throw error;
  }

  const card = batch.cards[0];
  if (!card) {
    if (retryCandidate) {
      Object.assign(retryCandidate, {
        status: "failed",
        failureStage: batch.stopReason === "scan_timeout" ? "feed_relocate_timeout" : "feed_relocate",
        error: batch.deadlineReached
          ? `作品“${retryCandidate.title}”在限时重新定位后未再出现`
          : `作品“${retryCandidate.title}”在列表页重新加载后未再出现`,
        failedAt: new Date().toISOString(),
      });
      state.lastAction = `failed:${retryCandidate.title}:feed_relocate`;
      state.lastError = retryCandidate.error;
      state.lastErrorAt = retryCandidate.failedAt;
      await saveRunState(directory, state);
      return {
        kind: "outcome",
        result: {
          status: "candidate_failed",
          mustContinue: true,
          nextAction: "extract_decoded_batch",
          candidate: publicCandidate(retryCandidate),
          summary: summarizeRunState(state),
        },
      };
    }
    state.feedExhausted = Boolean(batch.exhausted);
    await saveRunState(directory, state);
    return {
      kind: "terminal",
      result: {
        status: "feed_exhausted",
        mustContinue: true,
        nextAction: "publish_or_finish_run",
        summary: summarizeRunState(state),
      },
    };
  }

  state.feedExhausted = false;
  let candidate = state.candidates.find(
    (item) => item.status === "retry_pending" && item.title === String(card.title).trim(),
  );
  if (candidate) {
    await removeCandidateFiles(candidate);
    for (const key of [
      "rawTextPath", "fontPath", "decodedTextPath", "artifactPaths", "sourceUrl",
      "paragraphCount", "hasNextSection", "sectionCount", "sectionUrls", "extractionComplete",
      "decoderReport", "error", "failureStage", "failedAt", "cleanupError",
    ]) delete candidate[key];
    Object.assign(candidate, {
      type: card.type || candidate.type || "",
      likeText: card.likeText || candidate.likeText || "",
      likeCount: card.likeCount,
      status: "extracting",
      attempts: Number(candidate.attempts || 0) + 1,
      retriedAt: new Date().toISOString(),
    });
  } else {
    candidate = {
      sequence: state.candidates.length + 1,
      title: String(card.title).trim(),
      type: card.type || "",
      likeText: card.likeText || "",
      likeCount: card.likeCount,
      status: "extracting",
      attempts: 1,
      discoveredAt: new Date().toISOString(),
    };
    state.candidates.push(candidate);
  }

  const stem = String(candidate.sequence).padStart(3, "0");
  state.lastAction = `extract:${candidate.title}`;
  await saveRunState(directory, state);
  let opened = null;
  try {
    opened = await openCardOnce(browser, activeFeedTab, candidate.title, {
      href: card.href,
      cardIndex: card.cardIndex,
      sectionClass: card.sectionClass,
    });
    const article = await extractArticle(opened.tab);
    Object.assign(candidate, {
      sourceUrl: opened.sourceUrl,
      paragraphCount: article.paragraphCount,
      hasNextSection: article.hasNextSection,
      sectionCount: article.sectionCount,
      sectionUrls: article.sectionUrls,
      extractionComplete: article.extractionComplete,
      status: "decoding",
      artifactPaths: plannedArticleArtifactPaths(article, directory, stem),
    });
    state.lastAction = `decoding:${candidate.title}`;
    await saveRunState(directory, state);
    const decodePromise = decodeExtractedArticle(article, directory, stem, options)
      .then((decoded) => ({ ok: true, decoded }))
      .catch((error) => ({ ok: false, error }));
    return { kind: "job", candidate, decodePromise };
  } catch (error) {
    const message = String(error?.message || error);
    if (error?.code === "AUTH_REQUIRED") {
      Object.assign(candidate, {
        status: "retry_pending",
        failureStage: "authentication",
        error: message,
      });
      try {
        await removeCandidateFiles(candidate);
      } catch (cleanupError) {
        candidate.cleanupError = String(cleanupError?.message || cleanupError);
      }
      await saveRunState(directory, state);
      throw error;
    }
    const staleFeedFailure = error?.code === "FEED_TAB_STALE";
    const browserSessionFailure = staleFeedFailure || isBrowserSessionError(error);
    if (browserSessionFailure) candidate.attempts = Math.max(0, Number(candidate.attempts || 1) - 1);
    if (staleFeedFailure || (browserSessionFailure && !opened)) {
      await discardFeedTab(browser, activeFeedTab);
    }
    const deterministicFailure = error?.code === "CARD_OPEN_FAILED"
      || /字形无法可靠还原|Dynamic article font|no complete readable body|no navigable URL/iu.test(message);
    const willRetry = browserSessionFailure || (!deterministicFailure && candidate.attempts < maxCandidateAttempts);
    Object.assign(candidate, {
      status: willRetry ? "retry_pending" : "failed",
      failureStage: browserSessionFailure ? "browser_session" : "extract_or_decode",
      error: message,
      failedAt: new Date().toISOString(),
    });
    state.lastError = candidate.error;
    state.lastErrorAt = candidate.failedAt;
    try {
      await removeCandidateFiles(candidate);
    } catch (cleanupError) {
      candidate.cleanupError = String(cleanupError?.message || cleanupError);
    }
    await saveRunState(directory, state);
    return {
      kind: "outcome",
      stopBatch: browserSessionFailure,
      result: {
        status: willRetry ? "candidate_retry" : "candidate_failed",
        mustContinue: true,
        nextAction: "extract_decoded_batch",
        candidate: publicCandidate(candidate),
        summary: summarizeRunState(state),
      },
    };
  } finally {
    if (opened?.usesFeedTab) {
      try {
        await opened.tab.goto(ENTRY_URL);
        await opened.tab.playwright.waitForLoadState({ state: "domcontentloaded", timeoutMs: 20000 });
      } catch {
        // The next extraction will reclaim the feed tab if this one disappeared.
      }
    } else {
      await closeArticleTab(opened?.tab);
    }
  }
}

export async function extractDecodedBatch(browser, feedTab, outputDirectory, options = {}) {
  const minLikeCount = options.minLikeCount ?? 20000;
  const maxCandidateAttempts = options.maxCandidateAttempts ?? 3;
  const batchSize = options.batchSize ?? 2;
  const queueTarget = options.queueTarget ?? null;
  const maxExtractionOutcomes = options.maxExtractionOutcomes ?? Math.max(4, batchSize * 3);
  if (!Number.isInteger(maxCandidateAttempts) || maxCandidateAttempts < 1) {
    throw new Error("maxCandidateAttempts must be a positive integer");
  }
  if (!Number.isInteger(batchSize) || batchSize < 1 || batchSize > 3) {
    throw new Error("batchSize must be an integer from 1 to 3");
  }
  if (queueTarget != null && (!Number.isInteger(queueTarget) || queueTarget < 1 || queueTarget > 100)) {
    throw new Error("queueTarget must be null or an integer from 1 to 100");
  }
  if (!Number.isInteger(maxExtractionOutcomes) || maxExtractionOutcomes < batchSize) {
    throw new Error("maxExtractionOutcomes must be an integer at least as large as batchSize");
  }
  const directory = path.resolve(outputDirectory);
  const { state } = await loadRunState(directory);

  const interrupted = state.candidates.filter(
    (candidate) => candidate.status === "extracting" || candidate.status === "decoding",
  );
  for (const candidate of interrupted) {
    candidate.status = "retry_pending";
    candidate.failureStage = "interrupted";
    candidate.error = "The previous extraction ended before a reviewable text was saved";
    try {
      await removeCandidateFiles(candidate);
    } catch (cleanupError) {
      candidate.cleanupError = String(cleanupError?.message || cleanupError);
    }
  }
  if (interrupted.length > 0) await saveRunState(directory, state);

  const pending = state.candidates.filter((candidate) => candidate.status === "ready_for_review");
  if (pending.length > 0 && options.fillQueue !== true) {
    return {
      status: "ready_for_review_batch",
      mustContinue: true,
      nextAction: "read_and_record_review_batch",
      candidates: pending.slice(0, batchSize).map(publicCandidate),
      summary: summarizeRunState(state),
    };
  }
  const effectiveBatchSize = queueTarget == null
    ? batchSize
    : Math.min(batchSize, Math.max(0, queueTarget - pending.length));
  if (effectiveBatchSize === 0) {
    return {
      status: "ready_for_review_batch",
      mustContinue: true,
      nextAction: "read_and_record_review_batch",
      candidates: pending.slice(0, queueTarget).map(publicCandidate),
      summary: summarizeRunState(state),
    };
  }
  let summary = summarizeRunState(state);
  if (state.status === "finished") return { status: "finished", mustContinue: false, summary };
  if (summary.completedSelections >= state.target) {
    return { status: "target_reached", mustContinue: true, nextAction: "publish_or_finish_run", summary };
  }

  if (state.feedExhausted) {
    return { status: "feed_exhausted", mustContinue: true, nextAction: "publish_or_finish_run", summary };
  }
  let activeFeedTab = await ensureFeedTab(browser, feedTab);
  activeFeedTab = await maintainLongBrowserRun(
    browser,
    activeFeedTab,
    directory,
    state,
    options.browserMaintenanceEvery ?? 10,
  );
  const jobs = [];
  let outcomes = 0;
  let lastOutcome = null;
  let terminal = null;
  while (jobs.length < effectiveBatchSize && outcomes < maxExtractionOutcomes && !terminal) {
    const started = await startCandidateDecodeJob(browser, activeFeedTab, directory, state, {
      ...options,
      minLikeCount,
      maxCandidateAttempts,
    });
    outcomes += 1;
    if (started.kind === "job") {
      jobs.push(started);
      continue;
    }
    lastOutcome = started.result;
    if (started.kind === "terminal") terminal = started.result;
    if (started.stopBatch) break;
  }

  const decodedResults = await Promise.all(jobs.map((job) => job.decodePromise));
  const ready = [];
  for (let index = 0; index < jobs.length; index += 1) {
    const { candidate } = jobs[index];
    const outcome = decodedResults[index];
    if (outcome.ok) {
      const decoded = outcome.decoded;
      Object.assign(candidate, {
        rawTextPath: decoded.rawTextPath,
        fontPath: decoded.fontPath,
        artifactPaths: decoded.artifactPaths,
      });
      const decodedText = await readFile(decoded.decodedTextPath, "utf8");
      if (!decodedText.trim()) throw new Error("Decoded text is empty");
      Object.assign(candidate, {
        status: "ready_for_review",
        decodedTextPath: decoded.decodedTextPath,
        decodedSha256: sha256Text(decodedText),
        decodedTextLength: decodedText.length,
        reviewOffset: 0,
        reviewChunks: [],
        decoderReport: decoded.decoderReport,
        extractedAt: new Date().toISOString(),
      });
      state.lastAction = `review_pending:${candidate.title}`;
      state.lastError = null;
      ready.push(candidate);
    } else {
      const error = outcome.error;
      const message = String(error?.message || error);
      const deterministicFailure = /字形无法可靠还原|Dynamic article font|no complete readable body|no navigable URL/iu.test(message);
      const willRetry = !deterministicFailure && candidate.attempts < maxCandidateAttempts;
      Object.assign(candidate, {
        status: willRetry ? "retry_pending" : "failed",
        failureStage: "decode",
        error: message,
        failedAt: new Date().toISOString(),
      });
      state.lastError = candidate.error;
      state.lastErrorAt = candidate.failedAt;
      try {
        await removeCandidateFiles(candidate);
      } catch (cleanupError) {
        candidate.cleanupError = String(cleanupError?.message || cleanupError);
      }
    }
    await saveRunState(directory, state);
  }

  if (ready.length > 0) {
    return {
      status: "ready_for_review_batch",
      mustContinue: true,
      nextAction: "read_and_record_review_batch",
      candidates: ready.map(publicCandidate),
      summary: summarizeRunState(state),
    };
  }
  if (terminal) return { ...terminal, summary: summarizeRunState(state) };
  return lastOutcome ?? {
    status: "candidate_retry",
    mustContinue: true,
    nextAction: "extract_decoded_batch",
    summary: summarizeRunState(state),
  };
}

export async function fillReviewQueue(browser, feedTab, outputDirectory, options = {}) {
  const queueTarget = options.queueTarget ?? 20;
  const batchSize = options.batchSize ?? 2;
  const maxFillCalls = options.maxFillCalls ?? Math.max(20, queueTarget * 3);
  if (!Number.isInteger(queueTarget) || queueTarget < 1 || queueTarget > 100) {
    throw new Error("queueTarget must be an integer from 1 to 100");
  }
  if (!Number.isInteger(batchSize) || batchSize < 1 || batchSize > 3) {
    throw new Error("batchSize must be an integer from 1 to 3");
  }
  if (!Number.isInteger(maxFillCalls) || maxFillCalls < 1) {
    throw new Error("maxFillCalls must be a positive integer");
  }
  const directory = path.resolve(outputDirectory);
  let lastResult = null;
  for (let call = 0; call < maxFillCalls; call += 1) {
    const { state } = await loadRunState(directory);
    const summary = summarizeRunState(state);
    const queued = state.candidates.filter((candidate) => candidate.status === "ready_for_review");
    if (summary.completedSelections >= state.target) {
      return {
        status: "target_reached",
        mustContinue: true,
        nextAction: "discard_review_queue_then_publish_or_finish",
        candidates: queued.map(publicCandidate),
        summary,
      };
    }
    if (queued.length >= queueTarget || state.feedExhausted) {
      return {
        status: queued.length > 0 ? "review_queue_ready" : "feed_exhausted",
        mustContinue: true,
        nextAction: queued.length > 0 ? "review_local_queue" : "publish_or_finish_run",
        candidates: queued.slice(0, queueTarget).map(publicCandidate),
        summary,
      };
    }
    lastResult = await extractDecodedBatch(browser, feedTab, directory, {
      ...options,
      batchSize,
      queueTarget,
      fillQueue: true,
    });
    if (lastResult.status === "target_reached" || lastResult.status === "finished") return lastResult;
  }
  const { state } = await loadRunState(directory);
  const queued = state.candidates.filter((candidate) => candidate.status === "ready_for_review");
  return {
    status: queued.length > 0 ? "review_queue_partial" : (lastResult?.status ?? "candidate_retry"),
    mustContinue: true,
    nextAction: queued.length > 0 ? "review_local_queue" : "fill_review_queue",
    candidates: queued.slice(0, queueTarget).map(publicCandidate),
    summary: summarizeRunState(state),
  };
}

export async function extractNextDecodedWork(browser, feedTab, outputDirectory, options = {}) {
  const result = await extractDecodedBatch(browser, feedTab, outputDirectory, {
    ...options,
    batchSize: 1,
  });
  if (result.status !== "ready_for_review_batch") return result;
  return {
    ...result,
    status: "ready_for_review",
    nextAction: "read_and_record_review",
    candidate: result.candidates[0],
    candidates: undefined,
  };
}

async function removeCandidateFiles(candidate) {
  const paths = new Set([
    candidate.rawTextPath,
    candidate.fontPath,
    candidate.decodedTextPath,
    ...(Array.isArray(candidate.artifactPaths) ? candidate.artifactPaths : []),
  ]);
  for (const filePath of paths) {
    if (!filePath) continue;
    try {
      await unlink(filePath);
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }
}

export async function discardReviewQueue(outputDirectory, options = {}) {
  const directory = path.resolve(outputDirectory);
  const { state } = await loadRunState(directory);
  const pending = state.candidates.filter((candidate) => candidate.status === "ready_for_review");
  const deleteFiles = options.deleteFiles ?? state.mode === "review-only";
  const reason = String(options.reason || "Suitable target reached before this cached work was reviewed").trim();
  for (const candidate of pending) {
    Object.assign(candidate, {
      status: "discarded",
      discardedAt: new Date().toISOString(),
      discardReason: reason,
    });
    if (deleteFiles) {
      try {
        await removeCandidateFiles(candidate);
      } catch (cleanupError) {
        candidate.cleanupError = String(cleanupError?.message || cleanupError);
      }
    }
  }
  state.lastAction = `discarded_review_queue:${pending.length}`;
  await saveRunState(directory, state);
  return {
    discarded: pending.map(publicCandidate),
    deletedFiles: deleteFiles,
    summary: summarizeRunState(state),
  };
}

export async function finishRun(outputDirectory, result = {}) {
  const directory = path.resolve(outputDirectory);
  const { state } = await loadRunState(directory);
  const summary = summarizeRunState(state);
  if (summary.completedSelections < state.target && !state.feedExhausted) {
    throw new Error("Cannot finish before the target is reached or the feed is exhausted");
  }
  if (state.candidates.some((candidate) => candidate.status === "ready_for_review")) {
    throw new Error("Cannot finish while a candidate is awaiting review");
  }
  const reviewed = state.candidates.filter(
    (candidate) => candidate.status === "reviewed" && candidate.extractionComplete === true,
  );
  if (reviewed.some((candidate) => (
    candidate.screenMethod !== SCREEN_METHOD
    || candidate.screeningReceipt?.method !== SCREEN_METHOD
    || !candidate.screeningReceipt?.sampleSha256
    || candidate.screeningReceipt?.chapterCount !== 2
    || candidate.screeningReceipt?.fullDecodedSha256 !== candidate.decodedSha256
  ))) {
    throw new Error("Cannot finish with a work that lacks a valid opening-screen receipt");
  }
  if (state.mode === "full-delivery") {
    if (result?.ok !== true) throw new Error("Full delivery did not return a successful publish result");
    const suitable = reviewed.filter((candidate) => candidate.verdict === "Suitable");
    const deliveredTitles = new Set([
      ...(Array.isArray(result.completed) ? result.completed.map((item) => String(item?.title ?? "").trim()) : []),
      ...(Array.isArray(result.skipped_existing) ? result.skipped_existing.map((title) => String(title).trim()) : []),
    ]);
    const missing = suitable.map((candidate) => candidate.title).filter((title) => !deliveredTitles.has(title));
    if (missing.length > 0) throw new Error(`Suitable works were not delivered: ${missing.join(", ")}`);
    if (suitable.length > 0 && result.cleanup?.ok !== true) {
      throw new Error("Remote delivery succeeded but local content cleanup is incomplete");
    }
    for (const candidate of suitable) {
      const candidatePaths = new Set([
        candidate.rawTextPath,
        candidate.fontPath,
        candidate.decodedTextPath,
        ...(Array.isArray(candidate.artifactPaths) ? candidate.artifactPaths : []),
      ]);
      for (const filePath of candidatePaths) {
        if (!filePath) continue;
        try {
          await access(filePath);
          throw new Error(`Local content file still exists after delivery cleanup: ${filePath}`);
        } catch (error) {
          if (error?.code !== "ENOENT") throw error;
        }
      }
    }
  }
  state.status = "finished";
  state.finishedAt = new Date().toISOString();
  state.delivery = result;
  state.lastAction = `finished:${state.mode}`;
  await saveRunState(directory, state);
  return { summary: summarizeRunState(state) };
}
