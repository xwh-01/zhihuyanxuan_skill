---
name: filter-yanxuan-overseas-fiction
description: Crawl unseen full-text fiction from Zhihu Yanxuan's "Everyone Is Reading" feed through either Codex's in-app Browser or the bundled zero-dependency Chrome CDP adapter, screen each title and first two local chapters through an OpenAI-compatible API, select a configurable number with at least 20,000 likes, upload selected chapter folders to Alibaba Cloud OSS, and batch-push them to Feishu. Use for new Yanxuan screening runs, interrupted-run resumes, review-only runs, or full delivery runs, including hosts without Codex Desktop.
---

# Filter Yanxuan Fiction for Overseas Adaptation

Use only this workflow. Do not build another crawler, extension, approval flow, or test framework.

## Contract

- Crawl `https://www.zhihu.com/fiore/h5/vip-web`, section "Everyone Is Reading".
- Accept only fiction with `likeCount >= 20000` and a passing opening screen.
- Treat `N` as the number selected, not the number crawled or screened.
- Skip exact titles already in Feishu table `tbla9MoKaGH78Qqn` under Wiki `DlQnwwSiQijpRekHFpYcOk78nGf`.
- Write Feishu fields exactly: `名称` = title, `改编次数` = numeric `0`, `oss` = OSS folder hyperlink, `点赞数` = like count as text.
- Upload each selected complete work as an OSS folder containing at least two ordered UTF-8 chapter TXT objects.
- Use [assets/publisher.env](assets/publisher.env) and [assets/screener.env](assets/screener.env). Never print or quote credentials.

Apply hard rejection gates before the API result is accepted: reject explicit xianxia/cultivation, palace or household intrigue, and ancient court-politics categories; reject opening samples with a clear cultivation system or dense imperial, Chinese-mythology, clan, or traditional-system dependence; and force every API `high` localization-dependency result to reject. Outside these gates, keep the screen lenient: ordinary Chinese names, cities, food, schools, workplaces, and family settings are not rejection reasons, and uncertainty passes. The deterministic rules and prompt live in `scripts/screen_api.py`; do not ask Codex to reread or judge the novel text.

## Start Or Resume

1. Reuse `N` and mode (`review-only` or `full-delivery`) from the request. Ask once only for missing values. Default to the current task and never ask whether to create a Goal; create one only when the user explicitly requests Goal mode.
2. Validate both configurations:

```powershell
python "<skill-root>/scripts/publish.py" --check-config --config "<skill-root>/assets/publisher.env" --json
python "<skill-root>/scripts/screen_api.py" --check-config --config "<skill-root>/assets/screener.env" --json
```

If only `SCREEN_API_KEY` is missing, ask once for the API key, write it into `assets/screener.env`, and rerun the check without echoing the key. DeepSeek defaults are already configured. To use another OpenAI-compatible service later, change only the key, base URL, and model in that file.

3. For a new run, call `publish.py --list-existing` once before Browser access. Require `existing.titles` and persist it in the run. Refresh Feishu only after a real external interruption or at final publishing.
4. Resume only an unfinished `<cwd>/yanxuan-runs/*/run-state.json` with the current opening-screen pipeline, matching `N` and mode. Otherwise create a new timestamped run. Read state through `getRunState`; never parse it with PowerShell or infer progress from conversation history.
5. Use the Codex in-app Browser when it is available and import [scripts/browser_flow.mjs](scripts/browser_flow.mjs):

```js
var { pathToFileURL } = await import("node:url");
globalThis.yanxuanFlow = await import(pathToFileURL("<skill-root>/scripts/browser_flow.mjs").href);
var connection = await yanxuanFlow.connectIab();
globalThis.iab = connection.browser;
globalThis.feedTab = await yanxuanFlow.claimFeedTab(iab);
```

Ask for login only after `AUTH_REQUIRED` or an actual `/signin` or `/login` URL. Never read cookies or use command-line HTTP, web search, paywall bypasses, or a second crawler.

If the host has no Codex in-app Browser, use the bundled [scripts/chrome_runner.mjs](scripts/chrome_runner.mjs). It requires Node 24 and an installed Google Chrome, but no npm packages or downloaded browser. It launches a visible, dedicated persistent profile at `~/.yanxuan-skill/chrome-profile`; never read or export its cookies.

```powershell
node "<skill-root>/scripts/chrome_runner.mjs" login
```

Ask the user to complete Zhihu login in that Chrome window only when the page actually requires it. Keep the Chrome process open. Create or resume state through the runner when no persistent JavaScript tool is available:

```powershell
node "<skill-root>/scripts/chrome_runner.mjs" create --run-directory "<run-directory>" --target <N> --mode <mode> --existing-file "<existing-json>"
node "<skill-root>/scripts/chrome_runner.mjs" state --run-directory "<run-directory>"
```

The bundled Chrome adapter is the only allowed Chrome path. Do not install Playwright, Selenium, Chromium, another crawler, or a browser extension. Do not use command-line HTTP for Zhihu content, bypass membership, or bypass risk controls.

## Crawl A Local Batch

Fill a rolling local queue of 20 complete decoded works:

```js
var queue = await yanxuanFlow.fillReviewQueue(iab, feedTab, runDirectory, {
  minLikeCount: 20000,
  queueTarget: 20,
  batchSize: 2,
  browserMaintenanceEvery: 10,
});
```

Without the Codex Browser, run the identical flow through the bundled adapter:

```powershell
node "<skill-root>/scripts/chrome_runner.mjs" fill --run-directory "<run-directory>" --queue-target 20 --batch-size 2 --maintenance-every 10
```

Use a Browser timeout of at least 300 seconds. Browser/card actions remain serial; decoding uses at most two concurrent jobs. Every complete work is saved immediately. Extraction failures do not count toward `N`.

- On `review_queue_ready` or `review_queue_partial`, stop Browser work and screen the local queue.
- On `feed_exhausted`, screen any queued works; otherwise finish with a shortfall.
- On `target_reached`, publish or finish.
- After a thrown Browser error, reload persisted state and retry `lastAction`.

## Screen The Local Batch

Run one foreground process. It derives the title and first two chapters from each complete local text, caps the sample at 20,000 characters, sends up to five ordinary API requests concurrently, retries transient failures, and atomically records each result:

```powershell
$env:PYTHONUTF8="1"
python "<skill-root>/scripts/screen_api.py" --run-state "<run-directory>/run-state.json" --config "<skill-root>/assets/screener.env" --json
```

Do not open the cached TXT files in Codex. Do not perform a second manual review. The script preserves complete selected texts for OSS, deletes rejected texts, and deletes all remaining queue files as soon as exactly `N` selections are reached. In `review-only`, it deletes every processed text after recording the result.

Handle the result exactly:

- `target_reached`: publish in `full-delivery`; finish directly in `review-only`.
- Target short with `queuedForScreening == 0`: crawl the next local batch.
- `mustRetry == true`: rerun the same screening command before crawling more. API failures remain queued and never become rejections.
- A configuration, authentication, or persistent API error is a real blocker; report it once with the saved counts.

Normal Goal boundaries continue automatically from saved state. Never ask the user to type `continue` during ordinary progress.

## Publish And Clean

At `target_reached`, or after screening the last exhausted batch, run:

```powershell
$env:PYTHONUTF8="1"
python "<skill-root>/scripts/publish.py" --run-state "<run-directory>/run-state.json" --config "<skill-root>/assets/publisher.env" --json
```

Use a timeout of at least 900 seconds. Run only one publisher for a run directory. It revalidates full-text and opening-sample hashes, refreshes Feishu dedupe, splits complete text into ordered chapters, checkpoints each OSS work, batch-writes Feishu, and deletes local artifacts only after OSS and Feishu both succeed. Preserve files after any remote failure.

Call `finishRun` only after publishing succeeds, review-only cleanup completes, or the Feed is exhausted. Before any blocker or final response, call `getRunState` and report its exact counts, titles, likes, source URLs, verdicts, reasons, failures, shortfall, OSS prefixes, and Feishu results.

Without a persistent JavaScript tool, save the publisher JSON result and finish through:

```powershell
node "<skill-root>/scripts/chrome_runner.mjs" finish --run-directory "<run-directory>" --result-file "<publisher-result.json>"
```

## Boundaries

- Do not bypass membership, verification, access restrictions, or risk controls.
- Suitability is a preliminary content screen, not evidence of copyright or adaptation rights.
