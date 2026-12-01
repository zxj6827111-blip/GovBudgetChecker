import { expect, test, type Page } from "../../app/node_modules/playwright/test";

/**
 * 审核工作台左右对照布局 e2e 验证。
 *
 * 覆盖范围（对照任务书 Task 6 测试要求）：
 * 1. 打开任务 → 选中问题 → 跳页 → 确认 → 计数变化 → 刷新仍在（核心闭环）；
 * 2. 反例：年份未识别不出现 2000；evidence_status=degraded 必须出现降级标识；
 *    进度未知显示"—"；
 * 3. 反例：review_required 状态徽章不得显示成"分析完成"；
 * 4. 三 tab 切换与计数准确性（问题数与后端 count_formal_findings 同口径）。
 *
 * 解释区占满问题栏：问题列表按需展开（选中后收起），必须处理与参考分两个
 * 页签；降级的 FIN-2 属于参考，不计入完成条件。忽略须先选理由。
 */

const sessionCookie = {
  name: "gbc_session",
  value: "e2e-session",
  url: "http://127.0.0.1:3000",
  sameSite: "Lax" as const,
};


const JOB_ID = "job-review-workbench-2026";

interface MockOptions {
  status?: string;
  qualityStatus?: string;
  reportYear?: number | null;
  totalPages?: number;
  workflowUpdates: Array<Record<string, unknown>>;
  workflowIssuesState: Record<string, { issue_id: string; job_id: string; status: string; note?: string | null }>;
  ruleFindings?: Array<Record<string, unknown>>;
  unfinishedChecks?: Array<Record<string, unknown>>;
  unfinishedCheckGroups?: Array<Record<string, unknown>>;
}

function buildJobDetail(options: MockOptions) {
  return {
    job_id: JOB_ID,
    filename: "2026年度上海市教育局部门预算公开说明.pdf",
    status: options.status ?? "review_required",
    quality_status: options.qualityStatus ?? "review_required",
    report_year: options.reportYear === undefined ? null : options.reportYear,
    report_kind: "budget",
    organization_name: "上海市教育局",
    structured_report_id: "GBC-2026-0731-0187",
    stage_progress: { phase: "quality_gate", percent: 100 },
    stage_failed_at: null,
    ...(options.unfinishedChecks ? { review_report: {
      unfinished_checks: options.unfinishedChecks, unfinished_check_groups: options.unfinishedCheckGroups,
    } } : {}),
    result: {
      rule_findings: options.ruleFindings ?? [
        {
          id: "FIN-1",
          rule_id: "GBC-BUD-014",
          severity: "high",
          title: "预算分项合计与公开总额不一致",
          message: "基本支出与项目支出合计为 129,650.00 万元，比财政拨款支出预算总额高 1,000.00 万元。",
          evidence_status: "complete",
          evidence_verification: { status: "verified", source_identity_complete: true },
          evidence: [{ page: 12, bbox: [100, 200, 400, 260], text: "基本支出 76,300.00 万元", location_level: "exact_span", verification_status: "verified" }],
          location: { page: 12 },
        },
        {
          id: "FIN-2",
          rule_id: "GBC-META-003",
          severity: "medium",
          title: "公开年份与任务元数据存在冲突",
          message: "封面识别为 2026 年，但上传报送年份为 2025 年。",
          evidence: [{ page: 1, text: "2026 年度部门预算" }],
          location: { page: 1 },
          evidence_status: "degraded_missing_evidence",
        },
      ],
      meta: {
        pages: options.totalPages ?? 15,
        versions: {
          rule_versions: ["v3_3"],
          engine_version: "0.1.0",
          model_versions: [],
          prompt_versions: [],
        },
      },
    },
  };
}

async function installReviewWorkbenchMocks(page: Page, options: MockOptions) {
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const method = request.method().toUpperCase();
    const url = new URL(request.url());
    const path = url.pathname;
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

    if (path === "/api/auth/me") {
      return json({ user: { username: "e2e-reviewer", is_admin: true } });
    }
    if (path === "/api/health") {
      return json({ status: "ok" });
    }
    if (path === "/api/reviews") {
      return json({ data: { review_context: { available: true, slot_id: "slot-workbench" }, review: {
        slot_id: "slot-workbench", current_document_version_id: 101,
        current_analysis: { job_uuid: JOB_ID, document_version_id: 101, analysis_basis_token: `${JOB_ID}:1`, completed: true },
        current_session: { review_session_id: "session-workbench", slot_id: "slot-workbench", document_version_id: 101,
          analysis_job_uuid: JOB_ID, analysis_basis_token: `${JOB_ID}:1`, status: "in_progress", started_by: "e2e-reviewer" },
        history: [], completion_gate: { can_complete: false, blockers: [] },
      } } });
    }
    if (path === `/api/jobs/${JOB_ID}`) {
      return json(buildJobDetail(options));
    }
    if (path === `/api/jobs/${JOB_ID}/structured-ingest`) {
      return json({ status: "done", review_item_count: 0, review_items: [] });
    }
    if (path === "/api/workflow") {
      if (method === "POST") {
        const body = request.postDataJSON() as Record<string, unknown>;
        options.workflowUpdates.push(body);
        const issueId = String(body.issue_id ?? "");
        options.workflowIssuesState[issueId] = {
          issue_id: issueId,
          job_id: String(body.job_id ?? ""),
          status: String(body.status ?? ""),
          note: typeof body.note === "string" ? body.note : null,
        };
        return json({ issues: options.workflowIssuesState, packages: [] });
      }
      return json({ issues: options.workflowIssuesState, packages: [] });
    }
    if (path.startsWith("/api/files/")) {
      return route.fulfill({
        status: 200,
        contentType: "image/svg+xml",
        body: `<svg xmlns="http://www.w3.org/2000/svg" width="${600 * Number(new URL(request.url()).searchParams.get("scale") ?? 1.6)}" height="${840 * Number(new URL(request.url()).searchParams.get("scale") ?? 1.6)}"><rect width="100%" height="100%" fill="white"/></svg>`,
      });
    }
    return json({});
  });
}

/** 处理计数与完成阻塞收在「完成条件」说明里：打开说明断言后关闭。 */
async function expectStatusCounts(page: Page, text: string) {
  await page.getByTestId("gbc-review-state-progress").click();
  await expect(page.getByTestId("gbc-review-status-bar-counts")).toContainText(text);
  await page.getByTestId("gbc-review-info-panel-close").click();
}

/** text 为 null 表示服务端门禁已无阻塞。 */
async function expectGateBlockers(page: Page, text: string | null) {
  await page.getByTestId("gbc-review-state-progress").click();
  if (text === null) await expect(page.getByTestId("gbc-review-gate-blockers")).toHaveCount(0);
  else await expect(page.getByTestId("gbc-review-gate-blockers")).toContainText(text);
  await page.getByTestId("gbc-review-info-panel-close").click();
}

/** 问题列表在 Plan A 右栏手风琴中默认展开。 */
async function openIssueList(page: Page) {
  await expect(page.getByTestId("gbc-review-issues-list")).toBeVisible();
}

/** 从手风琴选中一条；仅在未展开时点击展开，详情与原文定位同步。 */
async function selectIssue(page: Page, id: string) {
  await openIssueList(page);
  const row = page.getByTestId(`gbc-review-issue-card-${id}`);
  if ((await row.getAttribute("aria-expanded")) !== "true") {
    await row.click();
  }
  await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", id);
}

test("业务分类：同类一个入口、原文独立定位、跨队列关联及逐项处理", async ({ page }) => {
  const workflowUpdates: Array<Record<string, unknown>> = [];
  const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
  const finding = (id: string, rule: string, title: string, physicalPage: number, extra = {}) => ({
    id, rule_id: rule, title, message: title, source: "rule", severity: "low",
    evidence_verification: { status: "verified", source_identity_complete: true },
    evidence: [{ page: physicalPage, text: title, bbox: [100, 200, 400, 260], location_level: "exact_span", verification_status: "verified" }],
    location: { page: physicalPage }, ...extra,
  });
  await page.context().addCookies([sessionCookie]);
  await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState,
    ruleFindings: [
      finding("FORMAT-1", "CMM-010", "金额未分千分位：1234.56万元", 5),
      finding("FORMAT-2", "CMM-010", "金额小数位不统一：20万元", 7),
      finding("TEMPLATE-1", "CMM-008", "二选一模板语未处理", 9),
      finding("AI-FORMAT-REF", "AI-TEXT-005", "金额书写格式待核：79,85.49", 11,
        { source: "ai", severity: "manual_review", review_kind: "manual_review" }),
    ],
  });
  await page.goto(`/review?job=${JOB_ID}`);
  await expect(page.getByTestId("gbc-review-issues-count")).toContainText("待判定 3");
  await selectIssue(page, "FORMAT-1");
  await expect(page.getByTestId("gbc-review-issue-detail")).toContainText("金额未分千分位");
  await selectIssue(page, "TEMPLATE-1");
  await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("9");
  await selectIssue(page, "FORMAT-2");
  await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("7");

  // 参考条默认收在底部「仅供参考」，展开查看不改变正式待判定计数。
  await page.getByTestId("gbc-review-toggle-reference").click();
  await page.getByTestId("gbc-review-issue-card-AI-FORMAT-REF").click();
  await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "AI-FORMAT-REF");
  await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("11");
  expect(workflowUpdates).toHaveLength(0);
  await selectIssue(page, "FORMAT-1");
  await page.getByTestId("gbc-review-issue-confirm-FORMAT-1").click();
  await expect(page.getByTestId("gbc-review-issues-count")).toContainText("待判定 2");
  expect(workflowUpdates).toHaveLength(1);
  expect(workflowUpdates[0]).toMatchObject({ issue_id: "FORMAT-1", status: "confirmed" });
  await expect(page.getByTestId("gbc-review-issue-card-FORMAT-1")).toContainText("已确认");
  await expect(page.getByTestId("gbc-review-issue-card-FORMAT-2")).toHaveAttribute("data-workflow-status", "pending");
});

/** 忽略必须先记录理由。 */
async function ignoreWithReason(page: Page, id: string, reason = "false_positive") {
  await page.getByTestId(`gbc-review-issue-ignore-${id}`).click();
  await page.getByTestId(`gbc-review-ignore-reason-${reason}`).check();
  await page.getByTestId("gbc-review-ignore-save").click();
}

/** 读取校正、元数据、阶段记录收在「更多」菜单里。 */
async function openMoreTab(page: Page, tab: "corrections" | "metadata" | "stages") {
  await page.getByTestId("gbc-review-tab-more").click();
  await page.getByTestId(`gbc-review-tab-${tab}`).click();
}

test.describe("Review workbench (Task 6)", () => {
  test("核对直达入口可高亮同页原格并打开关联正式问题", async ({ page }) => {
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, {
      reportYear: 2026, workflowUpdates: [], workflowIssuesState: {},
      unfinishedChecks: [{
        id: "table-map", record_type: "structured_review", title: "两列未能绑定",
        message: "部分金额格没有确定列名。", page: 12,
        cells: [{ page: 12, bbox: [100, 200, 130, 260] }, { page: 12, bbox: [132, 200, 180, 260] }],
        root_issue_ids: ["FIN-1"],
      }, {
        id: "OBL-TXT-T5", record_type: "unfinished_check", title: "表文金额核对",
        detail: "第 12 页「基本支出 76,300.00 万元」对应的表文关系未完成。",
      }],
      unfinishedCheckGroups: [{
        id: "source-1", title: "本年支出子列未确认", page: 12, location_level: "exact",
        table_name: "政府性基金预算财政拨款收入支出决算表", check_ids: ["table-map", "OBL-TXT-T5"],
        evidence: [{ page: 12, bbox: [100, 200, 130, 260] }, { page: 12, bbox: [132, 200, 180, 260] }],
      }],
    });
    await page.goto(`/review?job=${JOB_ID}&tab=checks`);
    const checks = page.getByTestId("gbc-review-unfinished-checks");
    await expect(checks).toBeVisible();
    await page.getByTestId("gbc-review-tab-more").click();
    await expect(page.getByTestId("gbc-review-tab-checks")).toContainText("核对未完成（2）");
    await page.getByLabel("关闭菜单").click();
    await expect(checks.getByTestId("gbc-unfinished-summary")).toHaveText("1 处待核对 · 影响 2 项检查");
    await checks.getByRole("button", { name: /定位第 12 页/ }).click();
    await expect(page.getByTestId("gbc-review-related-highlight")).toHaveCount(2);
    await checks.getByText("影响的 2 项检查").click();
    await expect(checks.getByText("表文金额核对")).toBeVisible();
    await checks.getByRole("button", { name: /查看关联问题 预算分项合计/ }).click();
    await expect(page.getByRole("heading", { name: "预算分项合计与公开总额不一致" })).toBeVisible();
    await page.getByRole("button", { name: /查看受影响的 2 项核对/ }).click();
    await expect(checks).toBeVisible();
  });

  test("历史分析版本只读回看：显示版本横幅且禁用完成复核", async ({ page }) => {
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, {
      reportYear: 2026, workflowUpdates: [], workflowIssuesState: {},
    });
    await page.goto(`/review?job=${JOB_ID}&analysis_revision=rev-20261119T112550-cc0db76d`);
    const banner = page.getByTestId("gbc-review-history-banner");
    await expect(banner).toBeVisible();
    await expect(banner).toContainText("rev-20261119T112550-cc0db76d");
    await expect(page.getByTestId("gbc-review-complete")).toBeDisabled();
  });

  test("新后端分组显示 1 处影响 2 项检查", async ({ page }) => {
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, {
      reportYear: 2026, workflowUpdates: [], workflowIssuesState: {},
      unfinishedChecks: [{
        id: "OBL-A", record_type: "unfinished_check", title: "分项加总",
        detail: "第 12 页分项加总未完成。",
      }, {
        id: "OBL-B", record_type: "unfinished_check", title: "表文金额",
        detail: "第 12 页表文金额未完成。",
      }],
      unfinishedCheckGroups: [{
        id: "source-1", title: "事业运行条目显式决算金额", page: 12,
        location_level: "page", check_ids: ["OBL-A", "OBL-B"],
        handling_mode: "manual_required", blocks_completion: true,
        affected_check_count: 2, evidence: [],
      }],
    });
    await page.goto(`/review?job=${JOB_ID}&tab=checks`);
    await expect(page.getByTestId("gbc-unfinished-summary")).toHaveText(
      "1 处需人工核对 · 影响 2 项检查（核对表态后才能完成复核）",
    );
  });

  test("核心闭环：确认移出待处理，自动接续证据，全部问题及刷新保留记录", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    // 打开任务：默认左右对照，缩略图按需展开。
    await expect(page.getByTestId("gbc-review-filename")).toContainText("上海市教育局");
    await expect(page.getByTestId("gbc-review-filename")).toHaveAttribute("title", "2026年度上海市教育局部门预算公开说明.pdf");
    await expect(page.getByTestId("gbc-review-thumbnail-rail")).toHaveCount(0);
    await page.getByTestId("gbc-review-toggle-thumbnails").click();
    await expect(page.getByTestId("gbc-review-thumbnail-rail")).toBeVisible();
    await expect(page.getByTestId("gbc-review-pdf-viewer")).toBeVisible();
    await expect(page.getByTestId("gbc-review-issues-tab")).toBeVisible();

    // 底部状态条初始计数：2 条 finding 中只有 1 条是正式问题（FIN-2 因证据不足
    // 被降级，不计入正式问题数，也不计入待处理），均未操作，应是
    // 0 已确认 · 0 已忽略 · 1 待处理
    await expectStatusCounts(page, "已确认 0");
    await expectStatusCounts(page, "待处理 1");

    // 选中问题：从列表点击第一条，应跳转到该问题所在页（第 12 页）
    await selectIssue(page, "FIN-1");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("12");
    // 证据高亮应出现，标签包含问题的 rule_id
    // 证据说明在原文上方的定位条里，不再贴在框上压住原文。
    await expect(page.getByTestId("gbc-review-pdf-locator")).toContainText("GBC-BUD-014");
    await expect(page.getByTestId("gbc-review-evidence-label")).toHaveCount(0);

    // 确认问题：点击"确认问题"按钮
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect.poll(() => workflowUpdates.length, { timeout: 10_000 }).toBeGreaterThan(0);
    expect(workflowUpdates[0].action).toBe("update_issue");
    expect(workflowUpdates[0].job_id).toBe(JOB_ID);
    expect(workflowUpdates[0].issue_id).toBe("FIN-1");
    expect(workflowUpdates[0].status).toBe("confirmed");

    // 计数变化：已确认应从 0 变为 1，待处理从 1 变为 0
    await expectStatusCounts(page, "已确认 1");
    await expectStatusCounts(page, "待处理 0");
    // 自动保存时间应从"尚无保存记录"变为真实的 HH:MM
    await expect(page.getByTestId("gbc-review-status-bar-saved-at")).toContainText("自动保存于");

    // 保存成功移出待判定并提示「全部待判定已完成」；降级的 FIN-2 在底部仅供参考区。
    await expect(page.getByTestId("gbc-review-all-clear")).toBeVisible();
    await expect(page.getByTestId("gbc-review-issues-count")).toContainText("待判定 0");
    await expect(page.getByTestId("gbc-review-toggle-reference")).toContainText("仅供参考 1");
    await page.getByTestId("gbc-review-toggle-reference").click();
    await page.getByTestId("gbc-review-issue-card-FIN-2").click();
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "FIN-2");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("1");
    await page.screenshot({ path: test.info().outputPath("pending-after-confirm.png") });
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toContainText("已确认");

    // 刷新后已确认记录在清单中持续可查，勾选「只看待判定」后只剩 0 条待判定。
    await page.reload();
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });
    await expectStatusCounts(page, "已确认 1");
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toContainText("已确认");
    await page.getByTestId("gbc-review-scope-pending-toggle").check();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveCount(0);
    await page.getByTestId("gbc-review-scope-pending-toggle").uncheck();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toContainText("已确认");
    await expect(page.getByTestId("gbc-review-issue-card-FIN-2")).toHaveCount(0);
    await page.screenshot({ path: test.info().outputPath("all-confirmed.png") });
  });

  test("三 tab 切换与计数准确性：元数据/阶段记录 tab 显示真实数据", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    // 清单计数必须是 1（FIN-2 是降级问题，放在仅供参考区，不计入正式问题数）
    await expect(page.getByTestId("gbc-review-issues-count")).toContainText("共 1 条");

    // 元数据 tab
    await openMoreTab(page, "metadata");
    await expect(page.getByTestId("gbc-review-metadata-tab")).toBeVisible();
    await expect(page.getByTestId("gbc-review-metadata-year")).toContainText("2026");
    await expect(page.getByTestId("gbc-review-metadata-rule-version")).toContainText("v3_3");
    await expect(page.getByTestId("gbc-review-metadata-engine-version")).toContainText("0.1.0");
    await expect(page.getByTestId("gbc-review-metadata-report-id")).toContainText("GBC-2026-0731-0187");

    // 阶段记录 tab：quality_gate 应是最终阶段，显示已完成
    await openMoreTab(page, "stages");
    await expect(page.getByTestId("gbc-review-stage-history-tab")).toBeVisible();
    await expect(page.getByTestId("gbc-review-stage-quality_gate")).toBeVisible();
  });

  test("REGRESSION: degraded 问题必须带降级标识，不计入审核问题数", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    // FIN-2 是降级问题：放在底部「仅供参考」抽屉并带独立的降级标识
    await page.getByTestId("gbc-review-toggle-reference").click();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-2")).toBeVisible();
    await page.getByTestId("gbc-review-issue-card-FIN-2").click();
    await expect(page.getByTestId("gbc-review-issue-degraded-badge-FIN-2")).toBeVisible();
    await expect(page.getByTestId("gbc-review-issue-degraded-badge-FIN-2")).toContainText("证据不足待复核");
    // 正式问题数不应把它算进去：2 条 finding 里只有 1 条正式
    await expect(page.getByTestId("gbc-review-issues-count")).toContainText("共 1 条");
    await expect(page.getByTestId("gbc-review-issues-count")).not.toContainText("共 2 条");
  });

  test("列表 + 详情：打开即选中首条，↑↓ 与上一条/下一条同步切换详情和原文", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    const [fin1, fin2] = buildJobDetail({ workflowUpdates, workflowIssuesState }).result.rule_findings;
    const fin3 = {
      ...fin1, id: "FIN-3", title: "第二条必须处理的问题",
      evidence: [{ page: 14, bbox: [100, 200, 400, 260], text: "项目支出 52,350.00 万元", location_level: "exact_span", verification_status: "verified" }],
      location: { page: 14 },
    };
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState, ruleFindings: [fin1, fin2, fin3] });
    await page.goto(`/review?job=${JOB_ID}`);

    const detail = page.getByTestId("gbc-review-issue-detail");
    await expect(detail).toHaveAttribute("data-detail-problem-id", "FIN-1");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("12");
    await expect(page.getByTestId("gbc-review-issue-position")).toContainText("第 1 条 / 共 2 条");
    await expect(page.getByTestId("gbc-review-issue-prev")).toBeDisabled();

    await page.getByTestId("gbc-review-issue-next").click();
    await expect(detail).toHaveAttribute("data-detail-problem-id", "FIN-3");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("14");
    await expect(page.getByTestId("gbc-review-issue-next")).toBeDisabled();

    // 使用「上一条」或 K 热键切回首条，详情与原文同步切换。
    await page.getByTestId("gbc-review-issue-prev").click();
    await expect(detail).toHaveAttribute("data-detail-problem-id", "FIN-1");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("12");
    await page.getByTestId("gbc-review-issue-card-FIN-3").click();
    await expect(detail).toHaveAttribute("data-detail-problem-id", "FIN-3");
    expect(workflowUpdates).toHaveLength(0);
  });

  test("REGRESSION: 年份未识别到时元数据必须显示'未识别到'，不出现 2000 兜底", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: null, workflowUpdates, workflowIssuesState });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    await openMoreTab(page, "metadata");
    await expect(page.getByTestId("gbc-review-metadata-year")).toContainText("未识别到");
    await expect(page.getByTestId("gbc-review-metadata-year")).not.toContainText("2000");
  });

  test("REGRESSION: review_required 状态徽章不得显示成'分析完成'", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, {
      status: "review_required",
      qualityStatus: "review_required",
      reportYear: 2026,
      workflowUpdates,
      workflowIssuesState,
    });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    // 复核页顶部只放复核状态；分析状态在「更多」里。
    await page.getByTestId("gbc-review-tab-more").click();
    await expect(page.getByTestId("gbc-review-analysis-status")).toContainText("需要人工复核");
    await expect(page.getByText("分析完成", { exact: false })).toHaveCount(0);
  });

  test("忽略问题后计数变化，且忽略的问题不再计入待处理", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    // 未选理由不能确认忽略；“其他”必须写说明。
    await page.getByTestId("gbc-review-issue-ignore-FIN-1").click();
    await expect(page.getByTestId("gbc-review-ignore-save")).toBeDisabled();
    await page.getByTestId("gbc-review-ignore-reason-other").check();
    await expect(page.getByTestId("gbc-review-ignore-save")).toBeDisabled();
    await page.getByTestId("gbc-review-ignore-reason-false_positive").check();
    await page.getByTestId("gbc-review-ignore-detail").fill("第 12 页按全口径列示");
    await page.getByTestId("gbc-review-ignore-save").click();
    await expect.poll(() => workflowUpdates.length, { timeout: 10_000 }).toBeGreaterThan(0);
    expect(workflowUpdates[0].status).toBe("no_issue");
    // 理由随工作流 note 保存，导出记录直接可读。
    expect(workflowUpdates[0].note).toBe("忽略理由：规则误报\n说明：第 12 页按全口径列示");

    await expectStatusCounts(page, "已忽略 1");
    await expectStatusCounts(page, "待处理 0");
    await openIssueList(page);
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toContainText("✗ 误报");
    await page.getByTestId("gbc-review-scope-pending-toggle").check();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveCount(0);
    await page.getByTestId("gbc-review-scope-pending-toggle").uncheck();
    await page.getByTestId("gbc-review-issue-card-FIN-1").click();
    await expect(page.getByTestId("gbc-review-ignore-record")).toContainText("理由：规则误报");
    await page.getByTestId("gbc-review-issue-restore-FIN-1").click();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "pending");
    await expectStatusCounts(page, "待处理 1");
    // 恢复待处理时去掉忽略理由。
    expect(workflowUpdates.at(-1)).toMatchObject({ status: "pending", note: "" });
    await page.reload();
    await openIssueList(page);
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "pending");
  });

  test("忽略确认保存后即使后续上下文刷新较慢，弹窗也应立即关闭并禁止重复提交", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, {
      reportYear: 2026,
      workflowUpdates,
      workflowIssuesState,
      ruleFindings: [
        {
          id: "FIN-LOW-1",
          rule_id: "CMM-010",
          severity: "medium",
          title: "金额或百分比小数位不统一：全文共 8 处未保留两位小数",
          message: "全文共 8 处未保留两位小数",
          evidence_status: "complete",
          evidence_verification: { status: "verified", source_identity_complete: true },
          evidence: [{ page: 12, bbox: [100, 200, 400, 260], text: "1086.06 万元", location_level: "exact_span", verification_status: "verified" }],
          location: { page: 12 },
        },
        {
          id: "FIN-LOW-2",
          rule_id: "CMM-010",
          severity: "medium",
          title: "金额未按半角逗号分千分位：全文共 1 处",
          message: "全文共 1 处",
          evidence_status: "complete",
          evidence_verification: { status: "verified", source_identity_complete: true },
          evidence: [{ page: 13, bbox: [100, 220, 400, 280], text: "1086.06 万元", location_level: "exact_span", verification_status: "verified" }],
          location: { page: 13 },
        },
      ],
    });
    await page.route("**/api/reviews?*", async (route) => {
      if (workflowUpdates.length > 0) {
        await new Promise((resolve) => setTimeout(resolve, 2500));
      }
      await route.fallback();
    });
    await page.route("**/api/workflow?*", async (route) => {
      if (route.request().method() === "GET" && workflowUpdates.length > 0) {
        await new Promise((resolve) => setTimeout(resolve, 2500));
      }
      await route.fallback();
    });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    await page.getByTestId("gbc-review-issue-ignore-FIN-LOW-1").click();
    await expect(page.getByTestId("gbc-review-ignore-panel")).toBeVisible();
    await page.getByTestId("gbc-review-ignore-reason-other").check();
    await page.getByTestId("gbc-review-ignore-detail").fill("可以忽略两位小数的问题");
    await page.getByTestId("gbc-review-ignore-save").click();

    await expect(page.getByTestId("gbc-review-ignore-panel")).toHaveCount(0, { timeout: 1000 });
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "FIN-LOW-2");
    expect(workflowUpdates).toHaveLength(1);
  });

  test("按待判定队列预加载跨页原文：确认后进入下一条不重复请求目标页", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    const previewRequestsByPage = new Map<number, number>();
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, {
      reportYear: 2026,
      totalPages: 40,
      workflowUpdates,
      workflowIssuesState,
      ruleFindings: [
        {
          id: "FIN-P5",
          rule_id: "GBC-BUD-014",
          severity: "high",
          title: "第 5 页问题",
          message: "第 5 页问题",
          evidence_status: "complete",
          evidence_verification: { status: "verified", source_identity_complete: true },
          evidence: [{ page: 5, bbox: [100, 200, 400, 260], text: "第 5 页证据", location_level: "exact_span", verification_status: "verified" }],
          location: { page: 5 },
        },
        {
          id: "FIN-P28",
          rule_id: "GBC-BUD-015",
          severity: "high",
          title: "第 28 页问题",
          message: "第 28 页问题",
          evidence_status: "complete",
          evidence_verification: { status: "verified", source_identity_complete: true },
          evidence: [{ page: 28, bbox: [100, 220, 400, 280], text: "第 28 页证据", location_level: "exact_span", verification_status: "verified" }],
          location: { page: 28 },
        },
      ],
    });
    await page.route(`**/api/files/${JOB_ID}/preview*`, async (route) => {
      const pg = Number(new URL(route.request().url()).searchParams.get("page") ?? "0");
      previewRequestsByPage.set(pg, (previewRequestsByPage.get(pg) ?? 0) + 1);
      await route.fallback();
    });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("gbc-review-pdf-page-image")).toHaveAttribute("alt", "第 5 页");
    // 在点击确认前，就应按待判定队列后台预加载非相邻的第 28 页
    await expect.poll(() => previewRequestsByPage.get(28) ?? 0, { timeout: 10_000 }).toBe(1);

    await page.getByTestId("gbc-review-issue-confirm-FIN-P5").click();
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "FIN-P28");
    await expect(page.getByTestId("gbc-review-pdf-page-image")).toHaveAttribute("alt", "第 28 页");
    await expect(page.getByTestId("gbc-review-pdf-page-image")).toBeVisible();
    // 命中内存 blob 缓存，不再向后端重复请求第 28 页
    expect(previewRequestsByPage.get(28)).toBe(1);
  });

  test("补充意见：保存备注后随问题一并持久化（复用既有 note 能力）", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    await page.getByTestId("gbc-review-issue-note-FIN-1").click();
    await expect(page.getByTestId("gbc-review-issue-note-dialog")).toBeVisible();
    await page.getByTestId("gbc-review-issue-note-textarea").fill("已与预算处电话核实，属实需整改。");
    await page.getByTestId("gbc-review-issue-note-save").click();

    await expect.poll(() => workflowUpdates.length, { timeout: 10_000 }).toBeGreaterThan(0);
    expect(workflowUpdates[0].note).toBe("已与预算处电话核实，属实需整改。");
    await expect(page.getByTestId("gbc-review-note-record")).toContainText("已与预算处电话核实");
    await openIssueList(page);
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "pending");
    await expect(page.getByTestId("gbc-review-undo")).toHaveCount(0);
  });

  test("撤销确认恢复原来的待复核状态、意见及证据定位", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {
      "FIN-1": { issue_id: "FIN-1", job_id: JOB_ID, status: "needs_review", note: "待核对财政拨款口径" },
    };
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });
    await page.goto(`/review?job=${JOB_ID}`);
    await openIssueList(page);
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "needs_review");
    await page.getByTestId("gbc-review-scope-pending-toggle").check();
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveCount(0);
    await page.getByTestId("gbc-review-undo").click();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "needs_review");
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("aria-current", "true");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("12");
    await expectStatusCounts(page, "待复核 1");
    expect(workflowUpdates.at(-1)).toMatchObject({ status: "needs_review", note: "待核对财政拨款口径" });
    await page.reload();
    await openIssueList(page);
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "needs_review");
  });

  test("全部问题中修改判定后，撤销恢复已确认状态而不是一律改成待处理", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {
      "FIN-1": { issue_id: "FIN-1", job_id: JOB_ID, status: "confirmed", note: "已核实" },
    };
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });
    await page.goto(`/review?job=${JOB_ID}`);
    await expectStatusCounts(page, "已确认 1");
    await selectIssue(page, "FIN-1");
    await ignoreWithReason(page, "FIN-1", "scope");
    expect(workflowUpdates.at(-1)).toMatchObject({ status: "no_issue", note: "忽略理由：口径不同\n\n已核实" });
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toContainText("✗ 误报");
    await page.getByTestId("gbc-review-undo").click();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "confirmed");
    expect(workflowUpdates.at(-1)).toMatchObject({ status: "confirmed", note: "已核实" });
  });

  test("最后一条处理后展示全部问题入口，保留来源筛选而不跳到其他类型", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });
    await page.goto(`/review?job=${JOB_ID}`);
    await openIssueList(page);
    await page.getByTestId("gbc-review-toggle-source-details").click();
    await page.getByTestId("gbc-review-source-rule").click();
    await page.getByTestId("gbc-review-scope-pending-toggle").check();
    await page.getByTestId("gbc-review-issue-card-FIN-1").click();
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-issues-empty")).toBeVisible();
    await expect(page.getByTestId("gbc-review-evidence-highlight")).toHaveCount(0);
    await expect(page.getByTestId("gbc-review-issue-card-FIN-2")).toHaveCount(0);
    await page.getByTestId("gbc-review-view-all").click();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toContainText("已确认");
    await page.getByTestId("gbc-review-toggle-source-details").click();
    await page.getByTestId("gbc-review-source-all").click();
    // 降级的 FIN-2 一直在底部仅供参考区，不因必须处理项清空而混入。
    await page.getByTestId("gbc-review-toggle-reference").click();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-2")).toBeVisible();
  });

  test("保存被拒时保留当前问题、选中状态和证据，不显示撤销成功入口", async ({ page }) => {
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates: [], workflowIssuesState: {} });
    await page.route("**/api/workflow", async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: { error: "review_context_mismatch", message: "分析结果已更新，请刷新后重新核对" } }) });
    });
    await page.goto(`/review?job=${JOB_ID}`);
    await selectIssue(page, "FIN-1");
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-action-notice")).toContainText("分析结果已更新");
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "pending");
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("aria-current", "true");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("12");
    await expect(page.getByTestId("gbc-review-undo")).toHaveCount(0);
  });

  test("决定保存成功后，工作流重取短暂失败也不能让已处理问题重新出现", async ({ page }) => {
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates: [], workflowIssuesState });
    await page.route("**/api/workflow?**", async (route) => {
      if (!workflowIssuesState["FIN-1"]) return route.fallback();
      return route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "temporarily unavailable" }) });
    });
    await page.goto(`/review?job=${JOB_ID}`);
    await page.getByTestId("gbc-review-scope-pending-toggle").check();
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-undo")).toBeEnabled();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveCount(0);
    await expectStatusCounts(page, "已确认 1");
    await page.getByTestId("gbc-review-scope-pending-toggle").uncheck();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toContainText("已确认");
  });

  test("长列表保存前保留卡片并阻止重复操作，成功后下一条标题接续当前位置", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 850 });
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    const template = buildJobDetail({ workflowUpdates, workflowIssuesState }).result.rule_findings[0];
    const ruleFindings = Array.from({ length: 6 }, (_, i) => ({
      ...template, id: `LONG-${i}`, title: `连续审核问题 ${i}`, message: "长证据说明，核对当前材料原始表格。".repeat(60),
      evidence: [{ page: i + 2, bbox: [100, 200, 400, 260], text: `测试原文 ${i}`, location_level: "exact_span", verification_status: "verified" }],
      location: { page: i + 2 },
    }));
    let releaseWrite!: () => void;
    const writeGate = new Promise<void>((resolve) => { releaseWrite = resolve; });
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState, ruleFindings });
    await page.route("**/api/workflow", async (route) => {
      if (route.request().method() === "POST") await writeGate;
      return route.fallback();
    });
    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "LONG-0");
    await page.getByTestId("gbc-review-scope-pending-toggle").check();
    await page.getByTestId("gbc-review-issue-detail-pane").evaluate((element) => { element.scrollTop = element.scrollHeight; });
    await page.getByTestId("gbc-review-issue-confirm-LONG-0").click();
    await expect(page.getByTestId("gbc-review-issue-confirm-LONG-0")).toBeDisabled();
    await expect(page.getByTestId("gbc-review-issue-ignore-LONG-0")).toBeDisabled();
    await expect(page.getByTestId("gbc-review-issue-card-LONG-0")).toHaveCount(1);
    expect(workflowUpdates).toHaveLength(0);
    releaseWrite();
    await expect(page.getByTestId("gbc-review-issue-card-LONG-0")).toHaveCount(0);
    const next = page.getByTestId("gbc-review-issue-card-LONG-1");
    await expect(next).toHaveAttribute("aria-current", "true");
    await expect(page.getByTestId("gbc-review-pdf-page-input")).toHaveValue("3");
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "LONG-1");
    await expect(page.getByTestId("gbc-review-issue-confirm-LONG-1")).toBeVisible();
    await expect(page.getByTestId("gbc-review-issue-detail").locator("h2")).toBeInViewport();
    expect(workflowUpdates).toHaveLength(1);
  });

  test("待处理只排除已处理终态，已进整改包仍在全部问题中保留", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    const template = buildJobDetail({ workflowUpdates, workflowIssuesState }).result.rule_findings[0];
    const statuses = ["confirmed", "no_issue", "in_package", "needs_review", "future_status", undefined];
    const ruleFindings = statuses.map((status, i) => {
      const id = `STATUS-${i}`;
      if (status) workflowIssuesState[id] = { issue_id: id, job_id: JOB_ID, status };
      return { ...template, id, title: `处理状态边界 ${i}` };
    });
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState, ruleFindings });
    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-issues-count")).toContainText("待判定 3");
    await page.getByTestId("gbc-review-scope-pending-toggle").check();
    for (let i = 0; i < 3; i++) await expect(page.getByTestId(`gbc-review-issue-card-STATUS-${i}`)).toHaveCount(0);
    for (let i = 3; i < 6; i++) await expect(page.getByTestId(`gbc-review-issue-card-STATUS-${i}`)).toHaveCount(1);
    await page.getByTestId("gbc-review-scope-pending-toggle").uncheck();
    await expect(page.getByTestId("gbc-review-issues-count")).toContainText("共 6 条");
    await expect(page.getByTestId("gbc-review-issue-card-STATUS-2")).toContainText("已进整改包");
  });

  test("保存期间切换材料，旧决定不串入新材料且操作锁正常释放", async ({ page }) => {
    const nextJob = `${JOB_ID}-next`;
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });
    await page.route(url => url.pathname === `/api/jobs/${nextJob}`, (route) => route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({ ...buildJobDetail({ reportYear: 2026, workflowUpdates, workflowIssuesState }), job_id: nextJob }),
    }));
    await page.route("**/api/reviews?**", (route) => {
      if (new URL(route.request().url()).searchParams.get("job_uuid") !== nextJob) return route.fallback();
      return route.fulfill({ contentType: "application/json", body: JSON.stringify({ data: {
        review_context: { available: true, slot_id: "slot-next" },
        review: {
          slot_id: "slot-next", current_document_version_id: 102,
          current_analysis: { job_uuid: nextJob, document_version_id: 102, analysis_basis_token: `${nextJob}:1`, completed: true },
          current_session: { review_session_id: "session-next", slot_id: "slot-next", document_version_id: 102,
            analysis_job_uuid: nextJob, analysis_basis_token: `${nextJob}:1`, status: "in_progress", started_by: "e2e-reviewer" },
          history: [], completion_gate: { can_complete: false, blockers: [] },
        },
      } }) });
    });
    let releaseWrite!: () => void;
    const writeGate = new Promise<void>((resolve) => { releaseWrite = resolve; });
    await page.route("**/api/workflow", async (route) => {
      if (route.request().method() === "POST") await writeGate;
      return route.fallback();
    });
    await page.goto(`/review?job=${JOB_ID}`);
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-issue-confirm-FIN-1")).toBeDisabled();
    // Next 支持的原生历史导航保留页面组件，覆盖同一个工作台切换 job 的竞态。
    await page.evaluate((url) => window.history.pushState(null, "", url), `/review?job=${nextJob}`);
    await expect(page.getByTestId("gbc-review-issues-count")).toContainText("待判定 1");
    releaseWrite();
    await expect(page.getByTestId("gbc-review-issue-confirm-FIN-1")).toBeEnabled();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toHaveAttribute("data-workflow-status", "pending");
    await expect(page.getByTestId("gbc-review-decision-notice")).toHaveCount(0);
    await ignoreWithReason(page, "FIN-1");
    await expect(page.getByTestId("gbc-review-undo")).toBeEnabled();
    expect(workflowUpdates).toEqual([
      expect.objectContaining({ job_id: JOB_ID, status: "confirmed" }),
      expect.objectContaining({ job_id: nextJob, status: "no_issue" }),
    ]);
  });

  test("REGRESSION: 阶段进度未知时必须显示 —，不得显示 0% 或猜测值", async ({ page }) => {
    const workflowUpdates: Array<Record<string, unknown>> = [];
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    // 先注册通配的通用 mock，再注册更具体的 job detail 路由覆盖 stage_progress
    // 为 null 的场景——Playwright 的路由匹配是"后注册的先尝试"，因此更具体的
    // 覆盖路由必须在通用路由之后注册，才能真正生效覆盖掉通用响应。
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates, workflowIssuesState });
    await page.route(url => url.pathname === `/api/jobs/${JOB_ID}`, async (route) => {
      const detail = buildJobDetail({ reportYear: 2026, workflowUpdates, workflowIssuesState });
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ...detail, stage_progress: null, stage_failed_at: null }),
      });
    });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });

    await openMoreTab(page, "stages");
    await expect(page.getByTestId("gbc-review-stage-history-tab")).toBeVisible();
    // 5 个阶段在数据缺失时都应显示 —（unknown 态），不得显示 0% 或误标为已完成
    for (const stage of ["upload", "pdf_parse", "metadata_recognition", "rule_ai_analysis", "quality_gate"]) {
      await expect(page.getByTestId(`gbc-review-stage-status-${stage}`)).toContainText("—");
    }
  });

  test("未带 job 参数时显示复核清单，不自动选择任务", async ({ page }) => {
    await page.context().addCookies([sessionCookie]);
    await page.route("**/api/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === "/api/auth/me") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ user: { username: "e2e-reviewer", is_admin: true } }),
        });
      }
      if (url.pathname === "/api/reviews/worklist") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ data: { items: [], counts: {}, pending_total: 0, viewer: "e2e-reviewer" } }) });
      }
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({}) });
    });

    await page.goto("/review");
    await expect(page.getByTestId("gbc-review-list-page")).toBeVisible({ timeout: 15_000 });
    await expect(page).toHaveURL(/\/review$/);
  });

  // -------------------------------------------------------------------------
  // 修复 B：真实入口路径回归。此前 /review?job= 只能手敲 URL（全仓无链接指向
  // 它），e2e 全绿却没覆盖入口。本用例从处理队列列表点击「复核」进入审核台，
  // 不允许用直接构造 URL 的方式绕过入口验证。
  // -------------------------------------------------------------------------
  test("REGRESSION (fix B): entering from the queue list via the 复核 button loads the real issues", async ({
    page,
  }) => {
    const workflowIssuesState: MockOptions["workflowIssuesState"] = {};
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, { reportYear: 2026, workflowUpdates: [], workflowIssuesState });
    // 补充列表接口 mock：安装顺序在后，优先于通配 mock 生效
    // 按 pathname 精确匹配：glob `**/api/jobs` 不匹配 `?view=page&...`，
    // 而且不能误伤 /api/jobs/{id}、/api/jobs/counts 等子路径。
    await page.route((url) => url.pathname === "/api/jobs", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([
          { job_id: JOB_ID, filename: "2026年度上海市教育局部门预算公开说明.pdf", status: "review_required", report_year: 2026 },
        ]),
      });
    });

    await page.goto("/queue");
    const reviewEntry = page.getByTestId(`gbc-workbench-queue-review-${JOB_ID}`);
    await expect(reviewEntry).toBeVisible({ timeout: 15_000 });

    // 从列表点击进入（真实入口路径）
    await reviewEntry.click();

    await expect(page).toHaveURL(new RegExp(`/review\\?job=${JOB_ID}`), { timeout: 15_000 });
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible({ timeout: 15_000 });
    // 看到该任务的真实问题列表（与直接访问 URL 相同的数据与断言口径）
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "FIN-1");
    await openIssueList(page);
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toBeVisible();
    await expectStatusCounts(page, "待处理 1");
  });

  test("REGRESSION (fix B): hand-typed /review?job= for a running job shows a clear guidance state, not an empty workbench", async ({
    page,
  }) => {
    await page.context().addCookies([sessionCookie]);
    await page.route("**/api/**", async (route) => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      if (path === "/api/auth/me") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ user: { username: "e2e-reviewer", is_admin: true } }),
        });
      }
      if (path === "/api/jobs/running-job-1") {
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            job_id: "running-job-1",
            filename: "正在分析的材料.pdf",
            status: "processing",
            result: { rule_findings: [], meta: { pages: 10 } },
          }),
        });
      }
      if (path === "/api/jobs/running-job-1/structured-ingest") {
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "none" }) });
      }
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({}) });
    });

    await page.goto("/review?job=running-job-1");
    await expect(page.getByTestId("gbc-review-not-ready")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("gbc-review-not-ready")).toContainText("尚未分析完成");
    // 引导态提供返回路径，不允许是死胡同
    await expect(page.getByTestId("gbc-review-not-ready")).toContainText("前往处理队列");
  });

  test("P24 同页两科目未闭环项：按 group.related_issue_ids 各自绑定 207 类问题与 2080501 问题，不跨科目误跳", async ({
    page,
  }) => {
    await page.context().addCookies([sessionCookie]);
    await installReviewWorkbenchMocks(page, {
      reportYear: 2023,
      workflowUpdates: [],
      workflowIssuesState: {},
      ruleFindings: [
        {
          id: "issue-207",
          rule_id: "V33-227",
          severity: "medium",
          title: "说明5功能分类类款项名称与T5不一致",
          message: "说明5类级科目名称与T5不一致（207）：表格“文化旅游体育与传媒支出”，说明“文化体育与传媒支出”",
          evidence_status: "verified",
          location: {
            page: 24,
            pages: [16, 24],
            actual_name: "文化体育与传媒支出",
            table_refs: [{ page: 24, span: "5、文化体育与传媒支出（类）其他文化体育与传媒支出（款）\n文化产业发展专项支出（项）" }],
          },
        },
        {
          id: "issue-2080501",
          rule_id: "V33-227",
          severity: "medium",
          title: "说明5功能分类类款项名称与T5不一致",
          message: "说明5科目名称与T5不一致：归口管理的行政单位离退休",
          evidence_status: "verified",
          location: {
            page: 24,
            pages: [16, 24],
            actual_name: "归口管理的行政单位离退休",
            table_refs: [{ page: 24, span: "归口管理的行政单位离退休（项）" }],
          },
        },
      ],
      unfinishedChecks: [
        {
          id: "OBL-TXT-T5-culture",
          record_type: "unfinished_check",
          title: "说明5与T5表核对",
          detail: "说明第24页「文化产业发展专项支出」找不到对应编码：类级名称不一致",
          page: 24,
        },
        {
          id: "OBL-TXT-T5-retire",
          record_type: "unfinished_check",
          title: "说明5与T5表核对",
          detail: "说明第24页「归口管理的行政单位离退休」项名称不一致",
          page: 24,
        },
      ],
      unfinishedCheckGroups: [
        {
          id: "source-1",
          title: "文化产业发展专项支出",
          subject: "文化产业发展专项支出",
          page: 24,
          handling_mode: "manual_required",
          blocks_completion: true,
          check_ids: ["OBL-TXT-T5-culture"],
          related_issue_ids: ["issue-207"],
          evidence: [],
        },
        {
          id: "source-2",
          title: "归口管理的行政单位离退休",
          subject: "归口管理的行政单位离退休",
          page: 24,
          handling_mode: "manual_required",
          blocks_completion: true,
          check_ids: ["OBL-TXT-T5-retire"],
          related_issue_ids: ["issue-2080501"],
          evidence: [],
        },
      ],
    });

    await page.goto(`/review?job=${JOB_ID}&tab=checks`);
    const checks = page.getByTestId("gbc-review-unfinished-checks");
    await expect(checks).toBeVisible();

    const cultureGroup = checks.getByTestId("gbc-unfinished-group-source-1");
    await expect(cultureGroup).toBeVisible();
    const cultureBtn = cultureGroup.locator("button", { hasText: /去处理：文化体育与传媒支出/ });
    await expect(cultureBtn).toBeVisible();
    await cultureBtn.click();
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "issue-207");

    await page.getByTestId("gbc-review-tab-more").click();
    await page.getByTestId("gbc-review-tab-checks").click();
    const retireGroup = checks.getByTestId("gbc-unfinished-group-source-2");
    await retireGroup.locator("button").first().click();
    const retireBtn = retireGroup.locator("button", { hasText: /去处理：归口管理的行政单位离退休/ });
    await expect(retireBtn).toBeVisible();
    await retireBtn.click();
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "issue-2080501");
  });

  test("V33-227 问题卡直接区分支出后缀与实质错名，并可内联同步表态受影响的金额核对", async ({
    page,
  }) => {
    await page.context().addCookies([sessionCookie]);
    const decideBodies: Array<Record<string, unknown>> = [];
    let currentDecision: string | null = null;
    let currentNote: string | null = null;
    let decisionRevision = 0;

    const buildReviewPayload = () => {
      const obligationItem = {
        obligation_id: "OBL-TXT-T5",
        group_id: "grp-txt-t5",
        group_title: "一般公共预算支出决算说明与T5核对",
        title: "说明5与T5表核对",
        status: "insufficient_data",
        reason: "code_name_conflict",
        reason_label: "科目名称差异",
        detail: "说明第24页「文化产业发展专项支出」1,544万元因上级类名缺少“旅游”二字未能自动核对。",
        locations: [{ page: 24, label: "文化产业发展专项支出", bbox: [80, 320, 420, 360] }],
        missing_operands: [{ source: "text", page: 24, row_key: "文化产业发展专项支出", column: "决算金额", role: "条目决算金额" }],
        blocked_by: [],
        decision: currentDecision,
        decision_revision: decisionRevision || null,
        decided_by: currentDecision ? "e2e-reviewer" : null,
        decided_at: currentDecision ? "2026-11-21T20:00:00Z" : null,
        note: currentNote,
        evidence_reference: currentDecision ? "第 24 页（按系统定位核对）" : null,
        scope_decisions: currentDecision
          ? {
              "grp:culture-24": {
                decision: currentDecision,
                decision_revision: decisionRevision,
                note: currentNote,
                decided_by: "e2e-reviewer",
                decided_at: "2026-11-21T20:00:00Z",
              },
            }
          : {},
      };
      return {
        data: {
          review_context: { available: true, slot_id: "slot-v33227" },
          review: {
            slot_id: "slot-v33227",
            current_document_version_id: 201,
            current_analysis: { job_uuid: JOB_ID, document_version_id: 201, analysis_basis_token: `${JOB_ID}:201`, completed: true },
            current_session: {
              review_session_id: "session-v33227",
              slot_id: "slot-v33227",
              document_version_id: 201,
              analysis_job_uuid: JOB_ID,
              analysis_basis_token: `${JOB_ID}:201`,
              status: "in_progress",
              started_by: "e2e-reviewer",
            },
            obligation_review: {
              available: true,
              items: [obligationItem],
              cascaded: [],
            },
            history: [],
            completion_gate: { can_complete: false, blockers: [] },
          },
        },
      };
    };

    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const method = request.method().toUpperCase();
      const url = new URL(request.url());
      const path = url.pathname;
      const json = (body: unknown, status = 200) =>
        route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

      if (path === "/api/auth/me") return json({ user: { username: "e2e-reviewer", is_admin: true } });
      if (path === "/api/reviews") return json(buildReviewPayload());
      if (path === "/api/reviews/slot-v33227/obligations/OBL-TXT-T5" && method === "PUT") {
        const body = request.postDataJSON() as Record<string, unknown>;
        decideBodies.push(body);
        const rawDecision = String(body.decision ?? "verified_ok");
        currentDecision = rawDecision === "pending" ? null : rawDecision;
        currentNote = rawDecision === "pending" ? null : (typeof body.note === "string" ? body.note : null);
        decisionRevision += 1;
        return json({ status: "ok", decision: rawDecision, decision_revision: decisionRevision });
      }
      if (path === `/api/jobs/${JOB_ID}`) {
        return json(buildJobDetail({
          reportYear: 2023,
          totalPages: 33,
          workflowUpdates: [],
          workflowIssuesState: {},
          ruleFindings: [
            {
              id: "issue-201-suffix",
              rule_id: "V33-227",
              severity: "low",
              title: "说明5功能分类类款项名称与T5不一致",
              message: "十三、说明5类级科目名称与T5不一致（201）：表格“一般公共服务支出”，说明“一般公共服务”（名称多/少“支出/决算”等字；涉及说明第3、4项）",
              evidence_status: "verified",
              evidence: [{ page: 24, bbox: [80, 120, 420, 150], text: "3、一般公共服务（类）商贸事务（款）外资管理（项）。", verification_status: "verified" }],
              location: { page: 24, pages: [16, 24], actual_name: "一般公共服务" },
            },
            {
              id: "issue-207-culture",
              rule_id: "V33-227",
              severity: "medium",
              title: "说明5功能分类类款项名称与T5不一致",
              message: "十四、说明5类级科目名称与T5不一致（207）：表格“文化旅游体育与传媒支出”，说明“文化体育与传媒支出”（应以表格“文化旅游体育与传媒支出”为准）",
              evidence_status: "verified",
              evidence: [{ page: 24, bbox: [80, 320, 420, 360], text: "5、文化体育与传媒支出（类）其他文化体育与传媒支出（款）文化产业发展专项支出（项）", verification_status: "verified" }],
              location: {
                page: 24,
                pages: [16, 24],
                actual_name: "文化体育与传媒支出",
                table_refs: [{ page: 24, span: "5、文化体育与传媒支出（类）其他文化体育与传媒支出（款）\n文化产业发展专项支出（项）" }],
              },
            },
            {
              id: "issue-20799-culture",
              rule_id: "V33-227",
              severity: "medium",
              title: "说明5功能分类类款项名称与T5不一致",
              message: "十五、说明5款级科目名称与T5不一致（207-99）：表格“其他文化旅游体育与传媒支出”，说明“其他文化体育与传媒支出”（应以表格“其他文化旅游体育与传媒支出”为准）",
              evidence_status: "verified",
              evidence: [{ page: 24, bbox: [80, 320, 420, 360], text: "5、文化体育与传媒支出（类）其他文化体育与传媒支出（款）文化产业发展专项支出（项）", verification_status: "verified" }],
              location: {
                page: 24,
                pages: [16, 24],
                actual_name: "其他文化体育与传媒支出",
                table_refs: [{ page: 24, span: "5、文化体育与传媒支出（类）其他文化体育与传媒支出（款）\n文化产业发展专项支出（项）" }],
              },
            },
          ],
          unfinishedChecks: [
            {
              id: "OBL-TXT-T5",
              record_type: "unfinished_check",
              title: "说明5与T5表核对",
              detail: "说明第24页「文化产业发展专项支出」1,544万元因上级类名缺少“旅游”二字未能自动核对。",
              page: 24,
            },
          ],
          unfinishedCheckGroups: [
            {
              id: "source-1",
              title: "文化产业发展专项支出",
              subject: "文化产业发展专项支出",
              page: 24,
              handling_mode: "manual_required",
              blocks_completion: true,
              decision_scope: "grp:culture-24",
              blocking_obligation_ids: ["OBL-TXT-T5"],
              check_ids: ["OBL-TXT-T5"],
              related_issue_ids: ["issue-207-culture", "issue-20799-culture"],
              plain_reason: "说明第24页「文化产业发展专项支出」1,544万元因上级类名缺少“旅游”二字未能自动核对。",
              evidence: [{ page: 24, bbox: [80, 320, 420, 360] }],
            },
          ],
        }));
      }
      if (path === `/api/jobs/${JOB_ID}/structured-ingest`) return json({ status: "done", review_item_count: 0, review_items: [] });
      if (path === "/api/workflow") return json({ issues: {}, packages: [] });
      if (path.startsWith("/api/files/")) {
        return route.fulfill({
          status: 200,
          contentType: "image/svg+xml",
          body: `<svg xmlns="http://www.w3.org/2000/svg" width="960" height="1344"><rect width="100%" height="100%" fill="white"/></svg>`,
        });
      }
      return json({});
    });

    await page.goto(`/review?job=${JOB_ID}`);
    await page.getByTestId("gbc-review-tab-more").click();
    await expect(page.getByTestId("gbc-review-tab-checks")).toContainText("核对未完成（1）");
    await page.getByLabel("关闭菜单").click();

    // 1. 十三号（仅少“支出”）：直接亮明“仅文字规范 · 金额已自动核对”
    await selectIssue(page, "issue-201-suffix");
    await expect(page.getByTestId("gbc-review-amount-check-status")).toContainText("仅文字规范 · 金额已自动核对");
    await expect(page.getByTestId("gbc-review-amount-check-status")).toContainText("无需人工补核金额");
    await expect(page.getByTestId("gbc-review-linked-unfinished")).toHaveCount(0);

    // 2. 十四号（207 类实质错名）：亮明“影响金额自动核对”、内联展开第 24 页「文化产业发展专项支出」并一次提交表态
    await selectIssue(page, "issue-207-culture");
    const statusBanner = page.getByTestId("gbc-review-amount-check-status");
    await expect(statusBanner).toContainText("影响金额自动核对");
    await expect(statusBanner).toContainText("尚未完成");
    const linkedSection = page.getByTestId("gbc-review-linked-unfinished");
    await expect(linkedSection).toContainText("有 1 项核对未完成");
    await expect(linkedSection).toContainText("第 24 页 · 文化产业发展专项支出");
    await expect(linkedSection).toContainText("1,544万元");

    await linkedSection.getByTestId("gbc-inline-unfinished-decide-ok-source-1").click();
    await page.getByTestId("gbc-review-obligation-note").fill("已对照第16页207表与第24页正文，1,544万元一致。");
    await page.getByTestId("gbc-review-obligation-scope-confirm").check();
    await page.getByTestId("gbc-review-obligation-save").click();

    await expect(linkedSection).toContainText("已完成金额核对（核对无误）");
    await expect(linkedSection).toContainText("已完成 1 项人工核对");
    await expect(linkedSection).not.toContainText("核对未完成");
    await expect(linkedSection).not.toContainText("尚未自动核对");
    await expect(statusBanner).toContainText("已人工表态");
    await expect(statusBanner).toContainText("核对无误");
    await expect(statusBanner).not.toContainText("尚未完成");
    await page.getByTestId("gbc-review-tab-more").click();
    await expect(page.getByTestId("gbc-review-tab-checks")).toContainText("核对未完成（0）");
    await page.getByLabel("关闭菜单").click();

    // 3. 切到共享同一 source-1 的十五号（207-99 款）：顶部与内联标题均应同步显示已完成人工核对，不再提示尚未完成
    await selectIssue(page, "issue-20799-culture");
    await expect(statusBanner).toContainText("已人工表态");
    await expect(statusBanner).not.toContainText("尚未完成");
    await expect(linkedSection).toContainText("已完成 1 项人工核对");
    await expect(linkedSection).not.toContainText("核对未完成");

    // 4. 在 207-99 卡内撤销表态后，计数与两张卡的提示均应同步恢复为“尚未完成 / 有 1 项核对未完成”
    await linkedSection.getByTestId("gbc-inline-unfinished-undo-source-1").click();
    await page.getByTestId("gbc-review-tab-more").click();
    await expect(page.getByTestId("gbc-review-tab-checks")).toContainText("核对未完成（1）");
    await page.getByLabel("关闭菜单").click();
    await expect(statusBanner).toContainText("影响金额自动核对");
    await expect(statusBanner).toContainText("尚未完成");
    await expect(linkedSection).toContainText("有 1 项核对未完成");
    await selectIssue(page, "issue-207-culture");
    await expect(statusBanner).toContainText("尚未完成");
    await expect(linkedSection).toContainText("有 1 项核对未完成");

    expect(decideBodies).toHaveLength(2);
    expect(decideBodies[0]).toMatchObject({
      decision: "verified_ok",
      scope_confirmed: true,
      scope_key: "grp:culture-24",
    });
    expect(decideBodies[1]).toMatchObject({
      decision: "pending",
      scope_key: "grp:culture-24",
    });
  });
});
