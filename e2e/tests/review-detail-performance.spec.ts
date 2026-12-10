import { expect, test, type Page } from "../../app/node_modules/playwright/test";

const issues = Array.from({ length: 12 }, (_, index) => ({
  id: `issue-${index + 1}`, source: "rule", severity: "high",
  title: `金额不一致 ${index + 1}`, page: 1,
  evidence_status: "complete",
  evidence_verification: { status: "verified", source_identity_complete: true },
}));
const check = {
  id: "check-1", record_type: "unfinished_check", title: "核对指标",
  message: "该指标需要抽查。", has_more_detail: true, page: 1,
};
const group = {
  id: "group-1", title: "核对指标", check_ids: ["check-1"], page: 1,
  handling_mode: "manual_required", blocks_completion: true,
};

async function fixtures(page: Page, options: {
  holdDetail?: boolean;
  failDetail?: boolean;
  legacy?: boolean;
  history?: boolean;
  withChecks?: boolean;
} = {}) {
  await page.context().addCookies([{ name: "gbc_session", value: "e2e-session", url: "http://127.0.0.1:3000", sameSite: "Lax" }]);
  const reads: Record<string, number> = {};
  const writes: string[] = [];
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let failDetail = options.failDetail ?? false;
  let checkAttempts = 0;
  await page.route("**/api/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (request.method() === "GET") reads[path + url.search] = (reads[path + url.search] ?? 0) + 1;
    else writes.push(path);
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/api/auth/me") return json({ user: { username: "reviewer", is_admin: true } });
    if (path === "/api/health") return json({ status: "ok" });
    if (path === "/api/jobs") return json([]);
    if (path === "/api/reviews/worklist") return json({ data: { items: [], counts: {}, pending_total: 0 } });
    if (path === "/api/jobs/a") {
      const view = url.searchParams.get("view");
      if (view === "diagnostics" && url.searchParams.get("check_id") === "check-1") {
        if (++checkAttempts === 1) return json({ detail: "temporarily unavailable" }, 503);
        return json({
          analysis_revision: "rev-a",
          check: { ...check, message: undefined, detail: "完整核对说明已读取。" },
        });
      }
      if (options.holdDetail) await gate;
      if (failDetail) return json({}, 503);
      if (view === "summary" && options.legacy) return json({ review_view: "legacy", reason: "stable_reference_unavailable" });
      return json({
        job_id: "a", filename: "当前材料.pdf", status: "done", page_count: 1, analysis_revision: "rev-a",
        ...(view === "summary" ? { review_view: "summary", structured_ingest: { document_version_id: 2 } } : {}),
        result: { meta: { pages: 1 }, issues: { all: [] } },
        review_report: {
          issues: options.history ? issues : [],
          ...(options.history || options.withChecks ? { unfinished_checks: [check], unfinished_check_groups: [group] } : {}),
        },
        human_decisions: options.history ? [
          { issue_id: "issue-1", analysis_revision: "rev-a", status: "confirmed", note: "历史确认" },
          { issue_id: "issue-2", analysis_revision: "rev-new", status: "no_issue" },
        ] : [],
      });
    }
    if (path === "/api/jobs/a/structured-ingest") return json({ document_version_id: 2 });
    if (path === "/api/workflow") return json({ issues: {}, packages: [] });
    if (path === "/api/reviews") return json({ data: { review_context: { available: false, reason: "review_context_unavailable" }, review: null } });
    if (path.startsWith("/api/files/")) return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="800"><rect width="600" height="800" fill="white"/></svg>' });
    return json({});
  });
  return { reads, writes, release, recover: () => { failDetail = false; } };
}

test("轻详情、工作流和复核上下文并行，首屏只读取一次轻详情", async ({ page }) => {
  const state = await fixtures(page, { holdDetail: true });
  await page.goto("/review?job=a");
  try {
    await expect.poll(() => state.reads["/api/reviews?job_uuid=a"]).toBe(1);
    await expect.poll(() => state.reads["/api/workflow?job_id=a"]).toBe(1);
    await expect.poll(() => state.reads["/api/jobs/a?view=summary"]).toBe(1);
    await expect(page.getByTestId("gbc-review-loading")).toBeVisible();
  } finally {
    state.release();
  }
  await expect(page.getByTestId("gbc-review-filename")).toHaveText("当前材料.pdf");
  await expect(page.getByTestId("gbc-review-pdf-page-image")).toBeVisible();
  expect(state.reads["/api/jobs/a?view=summary"]).toBe(1);
  expect(state.reads["/api/jobs/a"]).toBeUndefined();
  expect(state.reads["/api/jobs/a/structured-ingest"]).toBeUndefined();
  expect(state.reads["/api/workflow"]).toBeUndefined();
  expect(state.writes).toEqual([]);
});

for (const legacy of [false, true]) {
  test(legacy ? "旧任务兼容读取仅在服务端明确回退后启用" : "主动回退分别读取完整详情和结构化数据", async ({ page }) => {
    const state = await fixtures(page, { legacy });
    await page.goto(legacy ? "/review?job=a" : "/review?job=a&review_read=full");
    await expect(page.getByTestId("gbc-review-filename")).toHaveText("当前材料.pdf");
    await expect(page.getByTestId("gbc-review-pdf-page-image")).toBeVisible();
    expect(state.reads["/api/jobs/a?view=summary"]).toEqual(legacy ? 1 : undefined);
    expect(state.reads["/api/jobs/a"]).toBe(1);
    expect(state.reads["/api/jobs/a/structured-ingest"]).toBe(1);
    expect(state.writes).toEqual([]);
  });
}

test("历史卡片、顶部进度和待判数量只使用所选分析版本", async ({ page }) => {
  const state = await fixtures(page, { history: true });
  await page.goto("/review?job=a&analysis_revision=rev-a&issue=issue-1");
  await expect(page.getByTestId("gbc-review-issue-card-issue-1")).toHaveAttribute("data-workflow-status", "confirmed");
  await expect(page.getByTestId("gbc-review-state-progress")).toHaveText("已判定 1 / 12");
  await expect(page.getByTestId("gbc-review-tab-issues")).toContainText("待判 11");
  await expect(page.getByTestId("gbc-review-complete")).toBeDisabled();
  expect(state.reads["/api/workflow?job_id=a"]).toBeUndefined();
  expect(state.writes).toEqual([]);
});

test("核对分组首屏可定位，长说明按需读取并可重试", async ({ page }) => {
  const state = await fixtures(page, { withChecks: true });
  const path = "/api/jobs/a?view=diagnostics&expected_revision=rev-a&check_id=check-1";
  await page.goto("/review?job=a&tab=checks");
  await expect(page.getByTestId("gbc-unfinished-group-group-1")).toBeVisible();
  await expect(page.getByTestId("gbc-review-pdf-page-image")).toBeVisible();
  expect(state.reads[path]).toBeUndefined();
  const detail = page.getByTestId("gbc-unfinished-check-detail-check-1");
  await detail.click();
  await expect(detail).toHaveText("重试读取完整说明");
  await detail.click();
  await expect(page.getByText("完整核对说明已读取。", { exact: true })).toBeVisible();
  expect(state.reads[path]).toBe(2);
  expect(state.reads["/api/jobs/a"]).toBeUndefined();
  expect(state.writes).toEqual([]);
});

test("详情读取失败结束加载，用户可以立即重试", async ({ page }) => {
  const state = await fixtures(page, { failDetail: true });
  await page.goto("/review?job=a");
  await expect(page.getByTestId("gbc-review-not-found")).toContainText("暂时无法读取");
  state.recover();
  await page.getByRole("button", { name: "重新加载", exact: true }).click();
  await expect(page.getByTestId("gbc-review-filename")).toHaveText("当前材料.pdf");
  expect(state.reads["/api/jobs/a?view=summary"]).toBe(2);
  expect(state.reads["/api/jobs/a"]).toBeUndefined();
  expect(state.reads["/api/jobs/a/structured-ingest"]).toBeUndefined();
  expect(state.writes).toEqual([]);
});
