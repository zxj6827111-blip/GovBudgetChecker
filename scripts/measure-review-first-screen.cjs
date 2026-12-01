/* 在两个授权的隔离服务间交替测量。输出仅含样本标签、请求类别和数值。
 * GBC_BENCH_BASELINE/GBC_BENCH_CANDIDATE 为站点，GBC_BENCH_USER/GBC_BENCH_PASSWORD
 * 为隔离账号。用法：node scripts/measure-review-first-screen.cjs samples.json result.json [次数]
 * 样本 JSON 是数组，每项含 label、job；可选 targetPage、issue、revision、evidenceTestId。
 */
const { chromium } = require("../app/node_modules/playwright");
const { readFileSync, writeFileSync } = require("node:fs");
const { performance } = require("node:perf_hooks");
const assert = require("node:assert/strict");

const [sampleFile, output, rawRepeats = "5"] = process.argv.slice(2);
const repeats = Number(rawRepeats);
const targets = [
  ["baseline", process.env.GBC_BENCH_BASELINE],
  ["candidate", process.env.GBC_BENCH_CANDIDATE],
];
const credentials = { username: process.env.GBC_BENCH_USER, password: process.env.GBC_BENCH_PASSWORD };
const timeout = 25_000;
const cardSelector = '[data-testid^="gbc-review-issue-card-"][aria-current="true"]';
const imageSelector = '[data-testid="gbc-review-pdf-page-image"]';
const highlightSelector = '[data-testid="gbc-review-evidence-highlight"]';

function requestCategory(url) {
  const path = url.pathname;
  if (path.endsWith("/structured-ingest")) return "structured";
  if (path.startsWith("/api/jobs/")) return url.searchParams.get("view") || "detail";
  if (path.endsWith("/preview")) return "pdf-preview";
  if (path.endsWith("/page-geometry")) return "pdf-geometry";
  if (path.endsWith("/worklist")) return "worklist-" + (url.searchParams.get("view") || "list");
  return path.replace(/^\/api\//, "").replace(/[0-9a-f-]{16,}/g, "{id}");
}

async function waitForPdf(page, expected, requireHighlight = false) {
  return page.waitForFunction(({ imageSelector, expected, requireHighlight, highlightSelector }) => {
    const image = document.querySelector(imageSelector);
    if (!image?.complete || !image.naturalWidth || image.getBoundingClientRect().width === 0) return false;
    const pageNumber = Number(image.alt.match(/\d+/)?.[0]);
    if (expected && expected !== pageNumber) return false;
    if (requireHighlight && !document.querySelector(highlightSelector)?.getBoundingClientRect().height) return false;
    return pageNumber;
  }, { imageSelector, expected, requireHighlight, highlightSelector }, { timeout }).then(handle => handle.jsonValue());
}

async function measure(page, origin, sample, mode, cache) {
  await page.goto(origin + "/history");
  const task = page.locator(`a[href*="job=${sample.job}"][href*="returnTo=%2Fhistory"]`).first();
  await task.waitFor({ timeout });
  // 历史版本或深链使用同一清单行，在 click 时跳到指定的已存版本。
  if (sample.revision || sample.issue) {
    await task.evaluate((link, entry) => link.addEventListener("click", event => {
      event.preventDefault();
      event.stopImmediatePropagation();
      const url = new URL(link.href);
      if (entry.revision) url.searchParams.set("analysis_revision", entry.revision);
      if (entry.issue) url.searchParams.set("issue", entry.issue);
      location.assign(url.href);
    }, { once: true, capture: true }), { revision: sample.revision, issue: sample.issue });
  }
  const observed = new Map();
  const startedAt = new Map();
  const onRequest = request => startedAt.set(request, performance.now());
  const onResponse = response => {
    const url = new URL(response.url());
    const at = startedAt.get(response.request());
    if (at && url.pathname.startsWith("/api/")) observed.set(response.request(), performance.now());
  };
  page.on("request", onRequest);
  page.on("response", onResponse);
  try {
    await task.click({ trial: true, timeout });
    const start = performance.now();
    const navigation = task.click({ timeout });
    const active = page.locator(cardSelector).first();
    const [issueSample, pdfSample] = await Promise.all([
      (async () => {
        await navigation;
        await active.waitFor({ timeout });
        const issueId = await active.getAttribute("data-review-problem-id");
        const list = page.getByTestId("gbc-review-issues-list");
        const rows = list.locator('button[data-review-problem-id]');
        if (await rows.count()) await rows.first().click({ trial: true, timeout });
        return { issueId, ms: performance.now() - start };
      })(),
      (async () => {
        const pageNumber = await waitForPdf(page, sample.targetPage);
        return { pageNumber, ms: performance.now() - start };
      })(),
    ]);
    const end = performance.now();

    let evidence = null;
    const load = active.getByTestId("gbc-review-load-evidence");
    const evidenceStart = performance.now();
    const refs = active.locator('[data-testid^="gbc-review-evidence-ref-"]');
    const evidenceRef = sample.evidenceTestId ? active.getByTestId(sample.evidenceTestId)
      : sample.evidenceSelector ? active.locator(sample.evidenceSelector).first() : refs.first();
    const hydrated = await load.isVisible() && !await evidenceRef.isVisible();
    if (hydrated) {
      await load.click({ timeout });
      await load.waitFor({ state: "hidden", timeout });
    }
    if (await evidenceRef.isVisible()) {
      const label = await evidenceRef.getAttribute("title") || await evidenceRef.innerText();
      const refPage = Number(label.match(/第\s*(\d+)\s*页/)?.[1]);
      const refClick = performance.now();
      await evidenceRef.click({ timeout });
      await waitForPdf(page, refPage || undefined, true);
      const rect = await page.locator(highlightSelector).evaluate(box => {
        const image = document.querySelector('[data-testid="gbc-review-pdf-page-image"]');
        const a = box.getBoundingClientRect();
        const b = image.getBoundingClientRect();
        return [ (a.left-b.left)/b.width, (a.top-b.top)/b.height, a.width/b.width, a.height/b.height ];
      });
      evidence = {
        page: refPage, key: await evidenceRef.getAttribute("data-testid"), box: rect,
        clickMs: Math.round(performance.now() - refClick), expandedMs: Math.round(performance.now() - evidenceStart),
      };
      if (process.env.GBC_BENCH_SCREENSHOT_DIR && mode === "candidate" && sample.evidenceTestId && cache === "cold") {
        await page.screenshot({ path: `${process.env.GBC_BENCH_SCREENSHOT_DIR}/${sample.label}.png` });
      }
    }
    // 等待首屏期间发出的响应结束，再从浏览器读取解压前后的实际字节。
    const pending = [...startedAt].filter(([request, at]) =>
      at >= start && at <= end && new URL(request.url()).pathname.startsWith("/api/"),
    );
    const firstScreen = (await Promise.all(pending.map(async ([request, at]) => {
      const response = await request.response();
      if (!response) return null;
      await response.finished();
      return { response, at, category: requestCategory(new URL(request.url())), headersAt: observed.get(request) };
    }))).filter(Boolean);
    const resources = await page.evaluate(() => performance.getEntriesByType("resource").map(entry => entry.toJSON()));
    const remaining = [...resources].reverse();
    const requests = firstScreen.reverse().map(item => {
      const { response, category, at, headersAt } = item;
      const json = (response.headers()["content-type"] || "").includes("application/json");
      const index = remaining.findIndex(entry => entry.name === response.url());
      const entry = index >= 0 ? remaining.splice(index, 1)[0] : undefined;
      return {
        category, status: response.status(), json,
        raw: entry?.decodedBodySize ?? null,
        encoded: entry?.encodedBodySize ?? null,
        encoding: response.headers()["content-encoding"] ?? null,
        wire: entry?.transferSize ?? null,
        ttfbMs: headersAt ? Math.round(headersAt - at) : null,
        durationMs: entry ? Math.round(entry.duration) : null,
        startMs: Math.round(at - start),
      };
    }).reverse();
    const business = requests.filter(row => row.json);
    return {
      sample: sample.label, mode, cache, issueId: issueSample.issueId, targetPage: pdfSample.pageNumber, evidence,
      issuesMs: Math.round(issueSample.ms), pdfMs: Math.round(pdfSample.ms), requests,
      businessRaw: business.reduce((sum, row) => sum + (row.raw ?? 0), 0),
      businessGzip: business.reduce((sum, row) => sum + (row.encoded ?? 0), 0),
      missingBusinessSizes: business.filter(row => row.raw === null).length,
      businessNotGzip: business.filter(row => row.encoded && row.encoding !== "gzip").length,
      previewBytes: requests.filter(row => row.category === "pdf-preview").reduce((sum, row) => sum + (row.wire ?? 0), 0),
    };
  } finally {
    page.off("request", onRequest);
    page.off("response", onResponse);
  }
}

async function run() {
  assert(targets.every(([, origin]) => origin) && credentials.username && credentials.password && repeats > 0);
  for (const [, origin] of targets) {
    const site = new URL(origin);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(site.hostname), "性能脚本使用回环地址上的隔离实例");
  }
  const samples = JSON.parse(readFileSync(sampleFile, "utf8"));
  const browser = await chromium.launch({ channel: process.env.GBC_BENCH_CHROME_CHANNEL || "chrome", headless: true });
  const rows = [];
  try {
    for (const sample of samples) {
      for (let index = 0; index < (sample.repeats ?? repeats); index++) {
        const order = index % 2 ? [...targets].reverse() : targets;
        for (const [mode, origin] of order) {
          const context = await browser.newContext({ viewport: { width: 1450, height: 1000 } });
          try {
            const login = await context.request.post(origin + "/api/auth/login", { data: credentials });
            assert.equal(login.status(), 200, "隔离账号登录失败");
            const page = await context.newPage();
            for (const cache of ["cold", "warm"]) {
              try {
                const result = await measure(page, origin, sample, mode, cache);
                rows.push({ run: index + 1, ...result });
                console.log(sample.label, mode, cache, result.issuesMs, result.pdfMs, result.evidence?.expandedMs ?? "-", result.businessGzip);
              } catch (error) {
                rows.push({ run: index + 1, sample: sample.label, mode, cache, error: error.name });
                console.log(sample.label, mode, cache, error.name);
                if (process.env.GBC_BENCH_DEBUG) console.log(error.message);
              }
              writeFileSync(output, JSON.stringify(rows, null, 2));
            }
          } finally {
            await context.close();
          }
        }
      }
    }
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
