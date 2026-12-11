import { expect, test } from "../../app/node_modules/playwright/test";

/**
 * Task 15.3：关键流程 E2E —— 上传 → 等待 → 复核 → 导出。
 *
 * 为什么这条链要单独测：
 * 既有 e2e 分别覆盖了上传（upload-center）、报告动作（report-actions）、
 * 安全头（security-headers），但**没有一条用例把"上传后等分析跑完、再复核、再导出"
 * 串起来**。这条链恰好是 PLAN 第 15 节 Gate 5「上传、处理、复核和导出流程可用」的
 * 验收对象，也是最容易在改动状态模型（M1 引入 review_required）时被打断的路径。
 *
 * 两条用例：
 * 1. 完整闭环：上传（/upload）→ 队列轮询等待（/queue: processing → done）→ 复核工作台确认问题（/review）→ 导出 PDF；
 * 2. 反例：终态是 review_required 时，界面必须显示"需要人工复核"，
 *    **不得**显示成"分析完成"——这正是整改前"虚假成功"的表现形式。
 */

const sessionCookie = {
  name: "gbc_session",
  value: "e2e-session",
  url: "http://127.0.0.1:3000",
  sameSite: "Lax" as const,
};

const JOB_ID = "job-full-flow-2026";
const FILENAME = "上海市普陀区某单位 2026 年度部门预算.pdf";
const RULE_ID = "C-001";

const organization = {
  id: "dept-full-flow",
  name: "上海市普陀区某单位",
  level: "department",
  parent_id: null,
};

function jobSummary(overrides: Record<string, unknown> = {}) {
  return {
    job_id: JOB_ID,
    filename: FILENAME,
    status: "processing",
    stage: "解析PDF内容",
    progress: 40,
    report_year: 2026,
    doc_type: "dept_budget",
    report_kind: "budget",
    organization_id: organization.id,
    organization_name: organization.name,
    organization_level: "department",
    merged_issue_total: 0,
    created_ts: "2026-08-27T01:00:00Z",
    updated_ts: "2026-08-27T01:00:00Z",
    ...overrides,
  };
}

const finding = {
  id: "FIN-FULL-1",
  rule_id: RULE_ID,
  severity: "high",
  title: "三公经费合计不等于分项之和",
  message: "合计 35.20 万元，分项之和 33.00 万元",
  evidence_status: "complete",
  evidence_verification: { status: "verified", source_identity_complete: true },
  evidence: [
    {
      page: 12,
      bbox: [100, 200, 400, 260],
      text: "合计 35.20，其中因公出国 10.00",
      location_level: "exact_span",
      verification_status: "verified",
    },
  ],
  location: { page: 12 },
};

test.describe("关键流程：上传 → 等待 → 复核 → 导出", () => {
  test("完成一次上传、等待分析结束、确认问题并导出 PDF", async ({ page }) => {
    test.setTimeout(120_000);

    // 状态机：上传完成后先返回 processing（校验队列入口禁用），开放 finish 后轮询切换为 done
    let analysisStarted = false;
    let allowFinish = false;
    let jobsPollsAfterAllow = 0;
    let uploadCalls = 0;
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssues: Record<string, Record<string, unknown>> = {};

    const isFinished = () => analysisStarted && allowFinish && jobsPollsAfterAllow >= 1;

    await page.addInitScript(() => {
      const opened: string[] = [];
      (window as unknown as { __openedUrls: string[] }).__openedUrls = opened;
      window.open = ((url?: string | URL) => {
        opened.push(String(url ?? ""));
        return null;
      }) as typeof window.open;
    });

    await page.context().addCookies([sessionCookie]);
    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const method = request.method().toUpperCase();
      const url = new URL(request.url());
      const path = url.pathname;
      const json = (body: unknown, status = 200) =>
        route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

      if (path === "/api/auth/me") {
        return json({ user: { username: "e2e-admin", is_admin: true } });
      }
      if (path === "/api/health") {
        return json({ status: "ok" });
      }
      if (path === "/api/config") {
        return json({ max_upload_mb: 30, max_upload_pages: 800 });
      }
      if (path === "/api/organizations") {
        return json({ tree: [{ ...organization, children: [] }], total: 1 });
      }
      if (path === "/api/organizations/list") {
        return json({ organizations: [organization], total: 1 });
      }
      if (path === "/api/workflow") {
        if (method === "POST") {
          const body = request.postDataJSON() as Record<string, unknown>;
          workflowUpdates.push(body);
          const issueId = String(body.issue_id ?? "");
          if (issueId) {
            workflowIssues[issueId] = {
              issue_id: issueId,
              job_id: String(body.job_id ?? ""),
              status: String(body.status ?? ""),
              note: typeof body.note === "string" ? body.note : null,
            };
          }
          return json({ issues: workflowIssues, packages: [] });
        }
        return json({ issues: workflowIssues, packages: [] });
      }
      if (path === "/api/reviews") {
        return json({
          data: {
            review_context: { available: true, slot_id: "slot-full-flow" },
            review: {
              slot_id: "slot-full-flow",
              current_document_version_id: 101,
              current_analysis: {
                job_uuid: JOB_ID,
                document_version_id: 101,
                analysis_basis_token: `${JOB_ID}:1`,
                completed: true,
              },
              current_session: {
                review_session_id: "session-full-flow",
                slot_id: "slot-full-flow",
                document_version_id: 101,
                analysis_job_uuid: JOB_ID,
                analysis_basis_token: `${JOB_ID}:1`,
                status: "in_progress",
                started_by: "e2e-admin",
              },
              history: [],
              completion_gate: { can_complete: false, blockers: [] },
            },
          },
        });
      }
      if (path === "/api/jobs") {
        if (!analysisStarted) {
          return json([]);
        }
        if (allowFinish) {
          jobsPollsAfterAllow += 1;
        }
        const item = isFinished()
          ? jobSummary({ status: "done", stage: "完成", progress: 100, merged_issue_total: 1 })
          : jobSummary();
        return json([item]);
      }
      if (path === "/api/documents/preflight" && method === "POST") {
        return json({
          filename: FILENAME,
          report_year: 2026,
          doc_type: "dept_budget",
          report_kind: "budget",
          page_count: 24,
          current: {
            organization_id: organization.id,
            organization_name: organization.name,
            level: "department",
            confidence: 0.97,
            match_basis: "cover",
          },
          suggestions: [],
        });
      }
      if (path === "/api/documents/upload" && method === "POST") {
        uploadCalls += 1;
        analysisStarted = true;
        return json({ job_id: JOB_ID, analysis: { started: true, status: "started" } });
      }
      if (path === `/api/analyze/${JOB_ID}` && method === "POST") {
        analysisStarted = true;
        return json({ job_id: JOB_ID, status: "started" });
      }
      if (path === `/api/jobs/${JOB_ID}`) {
        if (!isFinished()) {
          return json(jobSummary());
        }
        return json({
          ...jobSummary({ status: "done", stage: "完成", progress: 100, merged_issue_total: 1 }),
          analysis_conclusion: "findings_detected",
          page_coverage: 1.0,
          scanned_page_count: 0,
          result: {
            rule_findings: [finding],
            meta: { pages: 24 },
          },
        });
      }
      if (path === `/api/jobs/${JOB_ID}/structured-ingest`) {
        return json({ status: "done", review_item_count: 0, review_items: [] });
      }
      if (path.startsWith("/api/files/")) {
        return route.fulfill({
          status: 200,
          contentType: "image/svg+xml",
          body: '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="840"><rect width="100%" height="100%" fill="white"/></svg>',
        });
      }
      return json({});
    });

    // ---- 第 1 步：正式上传中心上传并启动分析 ----
    await page.goto("/upload");
    await expect(page.getByTestId("gbc-upload-limit-hint")).toContainText("单个文件不超过", {
      timeout: 15_000,
    });
    await page.getByTestId("gbc-upload-file-input").setInputFiles({
      name: FILENAME,
      mimeType: "application/pdf",
      buffer: Buffer.from("%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n", "utf-8"),
    });
    const row = page.locator('[data-testid^="gbc-upload-file-row-"]').first();
    await expect(row).toContainText("校验通过", { timeout: 15_000 });
    await expect(page.getByTestId("gbc-upload-submit")).toBeEnabled({ timeout: 15_000 });
    await page.getByTestId("gbc-upload-submit").click();

    await expect(page).toHaveURL(new RegExp(`/queue\\?job=${JOB_ID}`), { timeout: 30_000 });
    expect(uploadCalls).toBe(1);

    // ---- 第 2 步：队列页等待分析结束（反例：processing 时不得进入复核）----
    const reviewEntry = page.getByTestId(`gbc-workbench-queue-review-${JOB_ID}`);
    await expect(reviewEntry).toBeVisible({ timeout: 20_000 });
    await expect(reviewEntry).toBeDisabled();

    allowFinish = true;
    await expect(reviewEntry).toHaveAttribute("href", new RegExp(`/review\\?job=${JOB_ID}`), {
      timeout: 60_000,
    });
    expect(jobsPollsAfterAllow).toBeGreaterThanOrEqual(1);

    // ---- 第 3 步：进入复核工作台确认问题 ----
    await reviewEntry.click();
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 20_000 });
    const issueRow = page.getByTestId("gbc-review-issue-card-FIN-FULL-1");
    await expect(issueRow).toBeVisible({ timeout: 20_000 });
    if ((await issueRow.getAttribute("aria-expanded")) !== "true") {
      await issueRow.click();
    }
    await expect(page.getByTestId("gbc-review-issue-detail")).toContainText(RULE_ID);

    await page.getByTestId("gbc-review-issue-confirm-FIN-FULL-1").click();
    await expect.poll(() => workflowUpdates.length, { timeout: 20_000 }).toBeGreaterThan(0);
    const update = workflowUpdates[0];
    expect(update.action).toBe("update_issue");
    expect(update.job_id).toBe(JOB_ID);
    expect(update.issue_id).toBe("FIN-FULL-1");
    expect(update.status).toBe("confirmed");

    // ---- 第 4 步：从复核工作台导出 PDF ----
    await page.getByTestId("gbc-review-tab-more").click();
    await page.getByTestId("gbc-review-export").click();
    await expect
      .poll(() => page.evaluate(() => (window as unknown as { __openedUrls: string[] }).__openedUrls ?? []), {
        timeout: 15_000,
      })
      .toEqual([expect.stringMatching(new RegExp(`/api/reports/download\\?job_id=${JOB_ID}&format=pdf`))]);
  });

  test("终态 review_required 必须显示为需要人工复核，而不是分析完成", async ({ page }) => {
    test.setTimeout(90_000);
    const reviewJobId = "job-review-required-2026";

    await page.context().addCookies([sessionCookie]);
    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      const json = (body: unknown, status = 200) =>
        route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

      const reviewJob = {
        ...jobSummary({
          status: "review_required",
          stage: "完成",
          progress: 100,
        }),
        job_id: reviewJobId,
        analysis_conclusion: "incomplete",
        quality_status: "review_required",
        page_coverage: 0.42,
        scanned_page_count: 7,
        review_reason_codes: ["low_page_coverage", "scanned_pages_detected"],
      };

      if (path === "/api/auth/me") {
        return json({ user: { username: "e2e-admin", is_admin: true } });
      }
      if (path === `/api/jobs/${reviewJobId}`) {
        return json({ ...reviewJob, result: { rule_findings: [] } });
      }
      if (path === `/api/jobs/${reviewJobId}/structured-ingest`) {
        return json({ status: "done", review_item_count: 0, review_items: [] });
      }
      if (path.startsWith("/api/files/")) {
        return route.fulfill({ status: 404, body: "" });
      }
      return json({});
    });

    await page.goto(`/task/${reviewJobId}`);

    // 正例：新状态被如实展示（任务页已改为复核工作台，徽标文案为「需要人工复核」）
    await expect(page.getByText("需要人工复核").first()).toBeVisible({ timeout: 30_000 });
    // 反例：绝不能出现"分析完成"字样——那正是整改前的虚假成功
    await expect(page.getByText("分析完成", { exact: false })).toHaveCount(0);
  });
});
