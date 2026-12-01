import assert from "node:assert/strict";

import {
  REVIEWED_BUNDLE_COPY,
  buildBatchExportPayload,
  executeZipDownload,
  extractCompletedVersionExports,
  fetchBatchExportPreview,
  formatVersionTag,
  getDispositionFilename,
  materialVersionsExportNotice,
  parseExportErrorMessage,
} from "../lib/reportExport";

// 1. Copy contract check
const copyText = Object.values(REVIEWED_BUNDLE_COPY).join(" ");
assert.ok(copyText.includes("红框定位"), "文案必须使用“红框定位”");
for (const forbidden of [
  ["清爽", "红框定位版"].join(""),
  ["导出", "清爽", "红框定位版"].join(""),
  ["导出", "红框定位版"].join(""),
  ["导出", "定位原件"].join(""),
]) {
  assert.ok(!copyText.includes(forbidden), `文案不得包含旧称呼：${forbidden}`);
}

// 2. buildBatchExportPayload
assert.deepEqual(buildBatchExportPayload(), {
  scope_type: "all",
  org_id: null,
  include_descendants: true,
  management_scope: "all",
  management_region: "",
  report_category: "all",
  year: "",
  kind: "all",
  keyword: "",
});

assert.deepEqual(
  buildBatchExportPayload({
    scope_type: "department",
    org_id: "  dept-1  ",
    include_descendants: false,
    management_scope: "district",
    management_region: " putuo ",
    report_category: "department",
    year: " 2026 ",
    kind: "budget",
    keyword: " 财政 ",
  }),
  {
    scope_type: "department",
    org_id: "dept-1",
    include_descendants: false,
    management_scope: "district",
    management_region: "putuo",
    report_category: "department",
    year: "2026",
    kind: "budget",
    keyword: "财政",
  },
);

assert.equal(buildBatchExportPayload({ org_id: "   " }).org_id, null);

// 3. getDispositionFilename
assert.equal(
  getDispositionFilename("attachment; filename*=UTF-8''%E6%99%AE%E9%99%80%E5%8C%BA_%E6%8A%A5%E5%91%8A.zip", "fallback.zip"),
  "普陀区_报告.zip",
);
assert.equal(
  getDispositionFilename('attachment; filename="reviewed-reports.zip"', "fallback.zip"),
  "reviewed-reports.zip",
);
assert.equal(getDispositionFilename(null, "fallback.zip"), "fallback.zip");
assert.equal(
  getDispositionFilename("attachment; filename*=UTF-8''%E0%A4%A.zip", "fallback.zip"),
  "%E0%A4%A.zip",
);
assert.equal(
  getDispositionFilename("attachment; filename*=UTF-8'zh-CN'%E4%B8%AD%E6%96%87.zip", "fallback.zip"),
  "中文.zip",
);

// 4. parseExportErrorMessage
assert.equal(
  parseExportErrorMessage(
    404,
    JSON.stringify({
      error: "no_completed_reports",
      detail: "当前所选范围及筛选条件下暂无已完成人工复核的可导出材料",
    }),
  ),
  "当前所选范围及筛选条件下暂无已完成人工复核的可导出材料",
);
assert.equal(
  parseExportErrorMessage(404, JSON.stringify({ error: "no_completed_reports" })),
  REVIEWED_BUNDLE_COPY.emptyBatchMessage,
);
assert.equal(parseExportErrorMessage(404, ""), REVIEWED_BUNDLE_COPY.emptyBatchMessage);
assert.equal(parseExportErrorMessage(500, ""), "导出失败（HTTP 500）");
assert.equal(parseExportErrorMessage(403, "无权限"), "无权限");
assert.equal(
  parseExportErrorMessage(
    422,
    JSON.stringify({
      detail: [
        { type: "string_pattern_mismatch", loc: ["body", "year"], msg: "String should match pattern" },
        { type: "value_error", loc: ["body", "kind"], msg: "无效的材料类型" },
      ],
    }),
  ),
  "String should match pattern；无效的材料类型",
);

// 5. executeZipDownload behavior (mocked fetch/DOM/URL)
async function runExecuteTests() {
  const originalFetch = globalThis.fetch;
  const originalDocument = globalThis.document;
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;
  const originalSetTimeout = globalThis.setTimeout;

  const downloads: Array<{ href: string; download: string }> = [];
  const revoked: string[] = [];
  const scheduledRevokes: Array<{ fn: () => void; delay: number | undefined }> = [];

  (globalThis as unknown as { document: unknown }).document = {
    createElement: () => {
      const link = {
        href: "",
        download: "",
        click() {
          downloads.push({ href: link.href, download: link.download });
        },
      };
      return link;
    },
    body: {
      appendChild: () => {},
      removeChild: () => {},
    },
  };
  URL.createObjectURL = () => "blob:mock-1";
  URL.revokeObjectURL = (url: string) => {
    revoked.push(url);
  };
  globalThis.setTimeout = ((fn: (...args: unknown[]) => void, delay?: number) => {
    scheduledRevokes.push({ fn: () => fn(), delay });
    return 1 as unknown as ReturnType<typeof setTimeout>;
  }) as typeof setTimeout;

  try {
    // 5a. Valid zip download with deferred URL.revokeObjectURL
    globalThis.fetch = (async () =>
      new Response(new Blob(["PK\x03\x04test-zip"], { type: "application/zip" }), {
        status: 200,
        headers: {
          "Content-Type": "application/zip",
          "Content-Disposition": "attachment; filename*=UTF-8''%E6%B5%8B%E8%AF%95.zip",
        },
      })) as typeof fetch;

    const okResult = await executeZipDownload({
      url: "/api/reports/batch-export",
      method: "POST",
      body: buildBatchExportPayload({ scope_type: "region", org_id: "district" }),
      fallbackFilename: "fallback.zip",
    });
    assert.deepEqual(okResult, { ok: true, filename: "测试.zip" });
    assert.deepEqual(downloads, [{ href: "blob:mock-1", download: "测试.zip" }]);
    assert.deepEqual(revoked, [], "URL.revokeObjectURL 不得在 click 后同步立即释放");
    assert.equal(scheduledRevokes.length, 1);
    assert.equal(scheduledRevokes[0].delay, 1000);
    scheduledRevokes[0].fn();
    assert.deepEqual(revoked, ["blob:mock-1"]);

    // 5b. 404 no_completed_reports triggers 0 downloads
    downloads.length = 0;
    globalThis.fetch = (async () =>
      new Response(
        JSON.stringify({
          error: "no_completed_reports",
          detail: "当前所选范围及筛选条件下暂无已完成人工复核的可导出材料",
        }),
        { status: 404, headers: { "Content-Type": "application/json" } },
      )) as typeof fetch;

    const emptyResult = await executeZipDownload({
      url: "/api/reports/batch-export",
      method: "POST",
      body: buildBatchExportPayload(),
      fallbackFilename: "fallback.zip",
    });
    assert.equal(emptyResult.ok, false);
    if (!emptyResult.ok) {
      assert.equal(emptyResult.status, 404);
      assert.equal(emptyResult.isEmptyBatch, true);
      assert.ok(emptyResult.message.includes("暂无已完成人工复核"));
    }
    assert.equal(downloads.length, 0, "404 空批次绝不能触发浏览器下载");

    globalThis.fetch = (async () => new Response(
      new Blob(["PK\x03\x04partial-zip"], { type: "application/zip" }),
      { status: 200, headers: { "Content-Type": "application/zip", "X-Exported-Count": "1", "X-Failed-Versions": "V1_20250310,V3_20250311" } },
    )) as typeof fetch;
    const partial = await executeZipDownload({ url: "/api/reports/material-versions/download", fallbackFilename: "partial.zip" });
    assert.deepEqual(partial, { ok: true, filename: "partial.zip", exportedCount: 1, failedVersions: ["V1_20250310", "V3_20250311"] });
    if (partial.ok) assert.equal(materialVersionsExportNotice(partial), "已导出 1 份复核报告。V1、V3 导出失败。");
    assert.equal(downloads.length, 1);
    downloads.length = 0;

    const renderFailure = "已复核材料的报告生成失败，请稍后重试。";
    globalThis.fetch = (async () => new Response(
      JSON.stringify({ error: "batch_export_failed", detail: renderFailure }),
      { status: 500, headers: { "Content-Type": "application/json" } },
    )) as typeof fetch;
    const failedBatch = await executeZipDownload({
      url: "/api/reports/batch-export",
      method: "POST",
      body: buildBatchExportPayload(),
      fallbackFilename: "fallback.zip",
    });
    assert.deepEqual(failedBatch, { ok: false, status: 500, message: renderFailure, isEmptyBatch: false });
    assert.equal(downloads.length, 0);

    // 5c. 200 empty 0-byte blob rejected
    globalThis.fetch = (async () =>
      new Response(new Blob([], { type: "application/zip" }), {
        status: 200,
        headers: { "Content-Type": "application/zip" },
      })) as typeof fetch;
    const zeroResult = await executeZipDownload({
      url: "/api/reports/download?job_id=j1&format=zip",
      fallbackFilename: "j1.zip",
    });
    assert.equal(zeroResult.ok, false);
    if (!zeroResult.ok) {
      assert.equal(zeroResult.isEmptyBatch, true);
    }
    assert.equal(downloads.length, 0, "0 字节响应不得触发下载");

    // 5d. Network error
    globalThis.fetch = (async () => {
      throw new Error("network down");
    }) as typeof fetch;
    const netResult = await executeZipDownload({
      url: "/api/reports/batch-export",
      method: "POST",
      body: buildBatchExportPayload(),
      fallbackFilename: "fallback.zip",
    });
    assert.deepEqual(netResult, {
      ok: false,
      status: 0,
      message: "network down",
      isEmptyBatch: false,
    });
    assert.equal(downloads.length, 0);

    // 5e. 200 application/zip mid-stream abort (response.blob() rejects with Error)
    downloads.length = 0;
    globalThis.fetch = (async () =>
      ({
        ok: true,
        status: 200,
        headers: new Headers({
          "Content-Type": "application/zip",
          "Content-Disposition": "attachment; filename*=UTF-8''%E6%B5%8B%E8%AF%95.zip",
        }),
        blob: async () => {
          throw new Error("stream aborted mid-transfer");
        },
      }) as unknown as Response) as typeof fetch;
    const streamAbortResult = await executeZipDownload({
      url: "/api/reports/batch-export",
      method: "POST",
      body: buildBatchExportPayload(),
      fallbackFilename: "fallback.zip",
    });
    assert.deepEqual(streamAbortResult, {
      ok: false,
      status: 200,
      message: "stream aborted mid-transfer",
      isEmptyBatch: false,
    });
    assert.equal(downloads.length, 0, "流读取中断不得触发浏览器下载");

    // 5f. 200 application/zip blob() rejects with non-Error uses Chinese fallback message
    downloads.length = 0;
    globalThis.fetch = (async () =>
      ({
        ok: true,
        status: 200,
        headers: new Headers({
          "Content-Type": "application/zip",
        }),
        blob: async () => {
          throw "aborted";
        },
      }) as unknown as Response) as typeof fetch;
    const nonErrorAbortResult = await executeZipDownload({
      url: "/api/reports/download?job_id=j1&format=zip",
      fallbackFilename: "j1.zip",
    });
    assert.equal(nonErrorAbortResult.ok, false);
    if (!nonErrorAbortResult.ok) {
      assert.equal(nonErrorAbortResult.status, 200);
      assert.equal(nonErrorAbortResult.isEmptyBatch, false);
      assert.ok(nonErrorAbortResult.message.trim().length > 0, "失败提示不能为空");
    }
    assert.equal(downloads.length, 0, "非 Error 异常流中断不得触发浏览器下载");

    // 5g. 200 text/html login/proxy page rejected without downloadBlob
    downloads.length = 0;
    globalThis.fetch = (async () =>
      new Response("<html><body>Login</body></html>", {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8" },
      })) as typeof fetch;
    const htmlResult = await executeZipDownload({
      url: "/api/reports/batch-export",
      method: "POST",
      body: buildBatchExportPayload(),
      fallbackFilename: "batch.zip",
    });
    assert.equal(htmlResult.ok, false);
    if (!htmlResult.ok) {
      assert.equal(htmlResult.isEmptyBatch, false);
    }
    assert.equal(downloads.length, 0, "200 text/html 响应不得触发下载");

    // 5h. 200 application/zip without PK magic bytes rejected without downloadBlob
    downloads.length = 0;
    globalThis.fetch = (async () =>
      new Response(new Blob(["NOT_A_ZIP_PAYLOAD"], { type: "application/zip" }), {
        status: 200,
        headers: { "Content-Type": "application/zip" },
      })) as typeof fetch;
    const nonPkResult = await executeZipDownload({
      url: "/api/reports/download?job_id=j1&format=zip",
      fallbackFilename: "j1.zip",
    });
    assert.equal(nonPkResult.ok, false);
    if (!nonPkResult.ok) {
      assert.equal(nonPkResult.isEmptyBatch, false);
    }
    assert.equal(downloads.length, 0, "非 PK 魔数负载不得触发下载");

    // 5i. shouldAbort prevents downloadBlob when caller switches/closes drawer
    downloads.length = 0;
    globalThis.fetch = (async () =>
      new Response(new Blob(["PK\x03\x04test-zip"], { type: "application/zip" }), {
        status: 200,
        headers: { "Content-Type": "application/zip" },
      })) as typeof fetch;
    let abortedFlag = false;
    const abortResult = await executeZipDownload({
      url: "/api/reports/download?job_id=j1&format=zip",
      fallbackFilename: "j1.zip",
      shouldAbort: () => {
        const cur = abortedFlag;
        abortedFlag = true;
        return cur;
      },
    });
    assert.equal(abortResult.ok, false);
    if (!abortResult.ok) {
      assert.equal(abortResult.aborted, true);
    }
    assert.equal(downloads.length, 0, "中止的下载不得触发浏览器下载");

    // 6. formatVersionTag
    assert.equal(formatVersionTag(1, "2025-03-10T09:00:00Z"), "V1_20250310");
    assert.equal(formatVersionTag(2, null), "V2");
    assert.equal(formatVersionTag(0, "2025-03-10"), "");

    // 7. extractCompletedVersionExports
    const extracted = extractCompletedVersionExports([
      {
        document_version_id: 1,
        version_number: 1,
        is_current: false,
        filename: "v1.pdf",
        review: { status: "invalidated", confirmed_count: null },
        current_run: { job_id: "job-v1", status: "done", analysis_revision: 1, current_fact_revision_id: "fact-v1" },
        runs: [{ job_id: "job-v1", status: "done", analysis_revision: 1, current_fact_revision_id: "fact-v1" }],
        reviews: [
          {
            status: "invalidated",
            completed_at: "2025-03-10T08:00:00Z",
            analysis_job_uuid: "job-v1",
            analysis_basis_token: "job-v1:1",
            confirmed_count: 7,
          },
        ],
      },
      {
        document_version_id: 2,
        version_number: 2,
        is_current: false,
        filename: "v2.pdf",
        review: { status: "completed", confirmed_count: 2, reviewed_at: "2025-03-25T10:00:00Z" },
        current_run: { job_id: "job-v2", status: "done", analysis_revision: 1, current_fact_revision_id: "fact-v2" },
        runs: [{ job_id: "job-v2", status: "done", analysis_revision: 1, current_fact_revision_id: "fact-v2" }],
        reviews: [],
      },
      {
        document_version_id: 3,
        version_number: 3,
        is_current: true,
        filename: "v3.pdf",
        review: { status: "pending", confirmed_count: null },
        current_run: { job_id: "job-v3", status: "done", analysis_revision: 1 },
        runs: [],
        reviews: [],
      },
    ]);
    assert.equal(extracted.length, 2);
    assert.equal(extracted[0].versionNumber, 2);
    assert.equal(extracted[0].versionTag, "V2_20250325");
    assert.equal(extracted[0].analysisRevision, "fact-v2");
    assert.equal(extracted[1].versionNumber, 1);
    assert.equal(extracted[1].versionTag, "V1_20250310");
    assert.equal(extracted[1].confirmedCount, 7);

    // 8. fetchBatchExportPreview
    globalThis.fetch = (async () =>
      new Response(
        JSON.stringify({
          ok: true,
          total_completed: 2,
          excluded_uncompleted: 1,
          org_count: 2,
          available_years: [2026, 2025],
          completed_years: [2026],
          items: [{ slot_id: "s1", job_id: "j1", organization_id: "o1" }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      )) as typeof fetch;
    const prevOk = await fetchBatchExportPreview({ scope_type: "region", org_id: "dist-1", year: "2026" });
    assert.equal(prevOk.ok, true);
    if (prevOk.ok) {
      assert.equal(prevOk.total_completed, 2);
      assert.equal(prevOk.excluded_uncompleted, 1);
      assert.deepEqual(prevOk.completed_years, [2026]);
    }
  } finally {
    globalThis.fetch = originalFetch;
    (globalThis as unknown as { document: unknown }).document = originalDocument;
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
    globalThis.setTimeout = originalSetTimeout;
  }
}

void runExecuteTests()
  .then(() => {
    console.log("reportExport.test.ts passed");
  })
  .catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
