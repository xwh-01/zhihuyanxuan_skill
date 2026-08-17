#!/usr/bin/env node

import { readFile } from "node:fs/promises";
import path from "node:path";
import { connectChrome } from "./cdp_browser.mjs";
import * as flow from "./browser_flow.mjs";

function argumentsMap(argv) {
  const result = { _: [] };
  for (let index = 0; index < argv.length; index += 1) {
    const value = argv[index];
    if (!value.startsWith("--")) {
      result._.push(value);
      continue;
    }
    const name = value.slice(2);
    const next = argv[index + 1];
    if (next == null || next.startsWith("--")) result[name] = true;
    else {
      result[name] = next;
      index += 1;
    }
  }
  return result;
}

function emit(value) {
  process.stdout.write(`${JSON.stringify(value, null, 2)}\n`);
}

async function readExistingTitles(filePath) {
  if (!filePath) return [];
  const payload = JSON.parse(await readFile(path.resolve(filePath), "utf8"));
  const titles = payload?.existing?.titles ?? payload?.titles;
  if (!Array.isArray(titles)) throw new Error("Existing-title file has no titles array");
  return titles;
}

const args = argumentsMap(process.argv.slice(2));
const action = String(args._[0] || "").toLowerCase();
const runDirectory = args["run-directory"] ? path.resolve(args["run-directory"]) : null;

let activeBrowser = null;
try {
  if (action === "create") {
    if (!runDirectory) throw new Error("--run-directory is required");
    const result = await flow.createOrResumeRun(runDirectory, {
      target: Number(args.target),
      mode: args.mode,
      existingTitles: await readExistingTitles(args["existing-file"]),
    });
    emit(result);
  } else if (action === "state") {
    if (!runDirectory) throw new Error("--run-directory is required");
    const result = await flow.getRunState(runDirectory);
    emit(args.full ? result : { statePath: result.statePath, summary: result.summary });
  } else if (action === "login" || action === "fill") {
    const browser = await connectChrome({ entryUrl: flow.ENTRY_URL });
    activeBrowser = browser;
    const feedTab = await flow.claimFeedTab(browser);
    if (action === "login") {
      emit({ ok: true, url: await feedTab.url(), instruction: "Complete Zhihu login in the Chrome window, then run fill." });
    } else {
      if (!runDirectory) throw new Error("--run-directory is required");
      const result = await flow.fillReviewQueue(browser, feedTab, runDirectory, {
        minLikeCount: Number(args["min-like-count"] || 20000),
        queueTarget: Number(args["queue-target"] || 20),
        batchSize: Number(args["batch-size"] || 2),
        browserMaintenanceEvery: Number(args["maintenance-every"] || 10),
      });
      emit(result);
    }
  } else if (action === "finish") {
    if (!runDirectory || !args["result-file"]) {
      throw new Error("finish requires --run-directory and --result-file");
    }
    const result = JSON.parse(await readFile(path.resolve(args["result-file"]), "utf8"));
    emit(await flow.finishRun(runDirectory, result));
  } else {
    throw new Error("Action must be create, state, login, fill, or finish");
  }
} catch (error) {
  emit({ ok: false, error: String(error?.message || error) });
  process.exitCode = 2;
} finally {
  await activeBrowser?.disconnect();
}
