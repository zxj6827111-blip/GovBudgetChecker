import { expect, test, type Page, type Route } from "../../app/node_modules/playwright/test";

/**
 * 审核闭环（WP3-A）端到端验证。
 *
 * 这一层验证什么
 * --------------
 * 前端**接线**：进入工作台是否真的调用了 `start`、点「完成复核」是否真的发起了
 * `POST /complete`（而不是像整改前那样 `router.push("/queue")`）、服务端拒绝时
 * 是否把业务原因逐条显示出来、刷新之后"已完成复核"是否还在。
 *
 * 这一层不验证什么
 * ----------------
 * 服务端的门禁判定（版本是否变、分析代际是否变、问题是否都有人表态、
 * 检查覆盖是否可信）由 pytest 覆盖：`tests/test_review_lifecycle_service.py`
 * （纯逻辑门禁矩阵）与 `tests/test_review_lifecycle_pg.py`（真库并发与失效）。
 * 这里用一个**有状态的假复核服务**模拟服务端结论，因此本文件断言的是
 * "给定服务端这样回答，页面是否如实呈现并对每个按钮发出正确的请求"。
 *
 * 四条用例对应任务书的四段固定链路：
 * 1. 主链路：进入 → 自动开复核 → 确认问题 → 完成 → 刷新仍已完成；
 * 2. 版本替换：完成被拒，页面必须说"材料文件已更新，请重新复核"；
 * 3. 同 job 重分析：旧完成记录失效，页面必须说"分析结果已更新"；
 * 4. 阻塞义务：还有 2 项检查义务未完成时禁止完成，并把条数说出来。
 */

const JOB_ID = "job-review-lifecycle-2026";

/** 会话 Cookie：`/review` 受 routeAuth 保护，没有它会重定向到 /login，
 *  用例就会以"找不到元素"的形式失败（看起来像前端没渲染，实际是没登录）。 */
const sessionCookie = {
  name: "gbc_session",
  value: "e2e-session",
  url: "http://127.0.0.1:3000",
  sameSite: "Lax" as const,
};
const SLOT_ID = "slot-review-lifecycle-2026";

const PNG_1X1_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=";

interface Blocker {
  code: string;
  count?: number | null;
}

interface SessionRecord {
  review_session_id: string;
  status: string;
  slot_id: string;
  document_version_id: number;
  analysis_job_uuid: string;
  analysis_basis_token: string;
  started_by: string;
  started_at: string;
  completed_by: string | null;
  completed_at: string | null;
  invalidated_at: string | null;
  invalidated_reason: string | null;
  review_result: Record<string, unknown>;
}

/** 假复核服务的可变状态：模拟一台真实后端在每个动作后的结论。 */
interface ReviewServerState {
  /** 当前进行中的会话；null = 没有。 */
  activeSession: SessionRecord | null;
  /** 历史（已完成/已失效）。 */
  history: SessionRecord[];
  /** 完成时服务端给出的阻塞（用来模拟门禁拒绝）。 */
  completionBlockers: Blocker[];
  /** 内部未完成检查条数（技术诊断；0 表示无）。 */
  obligationPending: number;
  /** 进入工作台时是否应该自动开复核。 */
  autoStartAllowed: boolean;
  /** 记录收到的复核请求，供断言"按钮真的打了后端"。 */
  startCalls: number;
  completeCalls: number;
  reopenCalls: number;
  /** 版本替换/重新分析后，页面上的失效提示来源。 */
  invalidatedReason: string | null;
}

function buildSession(overrides: Partial<SessionRecord> = {}): SessionRecord {
  return {
    review_session_id: "sess-e2e-1",
    status: "in_progress",
    slot_id: SLOT_ID,
    document_version_id: 101,
    analysis_job_uuid: JOB_ID,
    analysis_basis_token: `${JOB_ID}:1`,
    started_by: "e2e-reviewer",
    started_at: "2026-09-22T12:00:00+00:00",
    completed_by: null,
    completed_at: null,
    invalidated_at: null,
    invalidated_reason: null,
    review_result: {},
    ...overrides,
  };
}

function buildReviewPayload(state: ReviewServerState, options: { canComplete: boolean }) {
  const blockers: Blocker[] = options.canComplete ? [] : state.completionBlockers;
  return {
    slot_id: SLOT_ID,
    current_document_version_id: 101,
    current_analysis: {
      job_uuid: JOB_ID,
      analysis_revision: 1,
      analysis_basis_token: `${JOB_ID}:1`,
      document_version_id: 101,
      status: "done",
      completed: true,
      formal_issue_count: 1,
    },
    current_session: state.activeSession,
    history: state.history,
    completion_gate: { can_complete: options.canComplete, blockers },
    obligation_review: {
      available: true,
      reason: null,
      pending_total: state.obligationPending,
      items: [],
    },
  };
}

function buildJobDetail(state: ReviewServerState) {
  return {
    job_id: JOB_ID,
    filename: "2026年度上海市教育局部门预算公开说明.pdf",
    status: "review_required",
    quality_status: "review_required",
    report_year: 2026,
    report_kind: "budget",
    organization_name: "上海市教育局",
    structured_report_id: "GBC-2026-0731-0187",
    stage_progress: { phase: "quality_gate", percent: 100 },
    stage_failed_at: null,
    result: {
      rule_findings: [
        {
          id: "FIN-1",
          rule_id: "GBC-BUD-014",
          severity: "high",
          title: "预算分项合计与公开总额不一致",
          message: "基本支出与项目支出合计为 129,650.00 万元。",
          evidence: [{ page: 12, bbox: [100, 200, 400, 260], text: "基本支出 76,300.00 万元" }],
          location: { page: 12 },
        },
      ],
      meta: { pages: 15 },
    },
    ...(state.invalidatedReason ? {} : {}),
  };
}

/** 安装有状态的假复核服务 + 工作台所需的其余接口。 */
async function installMocks(page: Page, state: ReviewServerState) {
  const workflowIssues: Record<string, { issue_id: string; job_id: string; status: string }> = {};

  const handle = async (route: Route) => {
    const request = route.request();
    const method = request.method().toUpperCase();
    const { pathname } = new URL(request.url());
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

    if (pathname === "/api/auth/me") {
      return json({ user: { username: "e2e-reviewer", is_admin: true } });
    }
    if (pathname === "/api/health") {
      return json({ status: "ok" });
    }
    if (pathname === `/api/jobs/${JOB_ID}`) {
      return json(buildJobDetail(state));
    }
    if (pathname === `/api/jobs/${JOB_ID}/structured-ingest`) {
      return json({ status: "done", review_item_count: 0, review_items: [] });
    }
    if (pathname === "/api/workflow") {
      if (method === "POST") {
        const body = request.postDataJSON() as Record<string, unknown>;
        const issueId = String(body.issue_id ?? "");
        workflowIssues[issueId] = {
          issue_id: issueId,
          job_id: String(body.job_id ?? ""),
          status: String(body.status ?? ""),
        };
        // 夹具只有 FIN-1 一项正式问题；服务端在人工处理后重算问题阻塞，
        // 检查补核等其他阻塞继续保留，页面须重新读取才能看到这次变化。
        if (issueId === "FIN-1" && ["confirmed", "no_issue", "in_package"].includes(String(body.status))) {
          state.completionBlockers = state.completionBlockers.filter(
            (blocker) => !["pending_findings", "needs_review_findings"].includes(blocker.code),
          );
        }
      }
      return json({ issues: workflowIssues, packages: [] });
    }
    if (pathname === "/api/reviews") {
      return json({
        ok: true,
        data: {
          review_context: { available: true, reason: null, slot_id: SLOT_ID, job_uuid: JOB_ID },
          review: buildReviewPayload(state, {
            canComplete: state.activeSession !== null && state.completionBlockers.length === 0,
          }),
        },
      });
    }
    if (pathname === `/api/reviews/${SLOT_ID}/start`) {
      state.startCalls += 1;
      if (!state.activeSession && state.autoStartAllowed) {
        state.activeSession = buildSession();
      }
      return json({ ok: true, data: { slot_id: SLOT_ID } });
    }
    if (pathname === `/api/reviews/${SLOT_ID}/complete`) {
      state.completeCalls += 1;
      if (state.completionBlockers.length > 0) {
        return json(
          {
            detail: {
              error: "review_completion_blocked",
              message: "当前无法完成复核",
              blockers: state.completionBlockers,
            },
          },
          409,
        );
      }
      const completed = buildSession({
        status: "completed",
        completed_by: "e2e-reviewer",
        completed_at: "2026-09-22T12:30:00+00:00",
        review_result: { issue_counts: { total: 1, confirmed: 1 } },
      });
      state.activeSession = null;
      state.history = [completed, ...state.history];
      return json({
        ok: true,
        data: buildReviewPayload(state, { canComplete: true }),
      });
    }
    if (pathname === `/api/reviews/${SLOT_ID}/reopen`) {
      state.reopenCalls += 1;
      const previous = state.activeSession ?? state.history[0] ?? null;
      if (previous) {
        state.history = [
          {
            ...previous,
            status: "invalidated",
            invalidated_reason: "review_reopened",
            invalidated_at: "2026-09-22T13:00:00+00:00",
          },
          ...state.history.filter((item) => item.review_session_id !== previous.review_session_id),
        ];
      }
      state.activeSession = buildSession({ review_session_id: "sess-e2e-2" });
      state.invalidatedReason = null;
      return json({ ok: true, data: buildReviewPayload(state, { canComplete: true }) });
    }
    if (pathname.startsWith("/api/files/")) {
      return route.fulfill({
        status: 200,
        contentType: "image/png",
        body: Buffer.from(PNG_1X1_BASE64, "base64"),
      });
    }
    return json({});
  };

  await page.route("**/api/**", handle);
}

function freshState(overrides: Partial<ReviewServerState> = {}): ReviewServerState {
  return {
    activeSession: null,
    history: [],
    completionBlockers: [],
    obligationPending: 0,
    autoStartAllowed: true,
    startCalls: 0,
    completeCalls: 0,
    reopenCalls: 0,
    invalidatedReason: null,
    ...overrides,
  };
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

test.describe("Review lifecycle (WP3-A)", () => {
  test("复核上下文先返回时等待问题详情就绪，再自动开始一次", async ({ page }) => {
    const state = freshState({ completionBlockers: [{ code: "pending_findings", count: 1 }] });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);
    let detailReleased = false;
    let startedBeforeDetail = false;
    await page.route(url => url.pathname === `/api/jobs/${JOB_ID}`, async route => {
      await new Promise(resolve => setTimeout(resolve, 450));
      detailReleased = true;
      await route.fallback();
    });
    await page.route(`**/api/reviews/${SLOT_ID}/start`, async route => {
      if (!detailReleased) startedBeforeDetail = true;
      await route.fallback();
    });

    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");
    expect(startedBeforeDetail).toBe(false);
    expect(state.startCalls).toBe(1);
  });

  test("详情被拒绝时复核上下文不会触发自动开始", async ({ page }) => {
    const state = freshState();
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);
    await page.route(url => url.pathname === `/api/jobs/${JOB_ID}`, async route => {
      await new Promise(resolve => setTimeout(resolve, 300));
      await route.fulfill({ status: 403, json: { detail: "job access denied" } });
    });
    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByText("没有权限读取这项复核数据。")).toBeVisible();
    expect(state.startCalls).toBe(0);
  });

  test("工作流状态不可用时保留问题并禁止完成", async ({ page }) => {
    const state = freshState({ activeSession: buildSession() });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);
    await page.route(url => url.pathname === "/api/workflow", route =>
      route.fulfill({ status: 503, json: { detail: "workflow unavailable" } }),
    );
    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByText(/问题决定：.*HTTP 503/)).toBeVisible();
    await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).toBeVisible();
    await expect(page.getByTestId("gbc-review-complete")).toBeDisabled();
    await expect(page.getByTestId("gbc-review-issue-confirm-FIN-1")).toHaveCount(0);
    expect(state.completeCalls).toBe(0);
  });

  test("主链路：进入自动开始复核→确认问题→完成→刷新仍显示已完成", async ({ page }) => {
    const state = freshState({ completionBlockers: [{ code: "pending_findings", count: 1 }] });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);

    await page.goto(`/review?job=${JOB_ID}`);
    // 43cb2266 起：进入工作台自动开始复核；预览态与手动「开始复核」已移除。
    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");
    await expect(page.getByTestId("gbc-review-preview-notice")).toHaveCount(0);
    expect(state.startCalls).toBeGreaterThan(0);

    // 1. 自动开始后显示复核中
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible();
    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");
    expect(state.startCalls).toBeGreaterThan(0);
    await expectGateBlockers(page, "还有 1 项问题待处理");
    await expect(page.getByTestId("gbc-review-complete")).toContainText("还剩 1 条");

    // 2. 逐个确认问题；判完最后一条后自动弹出完成确认弹窗
    await openIssueList(page);
    await page.getByTestId("gbc-review-issue-card-FIN-1").click();
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-complete-dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expectStatusCounts(page, "已确认 1");
    await expectGateBlockers(page, null);
    await expect(page.getByTestId("gbc-review-complete")).toBeEnabled();

    // 3. 完成复核打开确认弹窗并显式提交到后端（不重复拉取 10MB+ 的旧任务详情）
    let jobReloadsAfterComplete = 0;
    const allDetailRequests = (url: URL) => url.pathname === `/api/jobs/${JOB_ID}`;
    await page.route(allDetailRequests, async (route) => {
      if (state.completeCalls > 0) jobReloadsAfterComplete += 1;
      await route.fallback();
    });
    await page.getByTestId("gbc-review-complete").click();
    await page.getByTestId("gbc-review-complete-confirm").click();
    await expect(page.getByTestId("gbc-review-completed-summary")).toContainText("已完成复核");
    expect(state.completeCalls).toBe(1);
    expect(jobReloadsAfterComplete).toBe(0);
    await page.unroute(allDetailRequests);

    // 4. 刷新之后"已完成复核"仍然是持久化事实（本轮的立项缺陷就是这个）
    await page.reload();
    await expect(page.getByTestId("gbc-review-completed-summary")).toContainText("e2e-reviewer");
    await expect(page.getByTestId("gbc-review-complete")).toHaveText("重新复核");
  });

  test("忽略最后一项后无需刷新即可完成，刷新仍保留决定", async ({ page }) => {
    const state = freshState({ completionBlockers: [{ code: "pending_findings", count: 1 }] });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);
    await page.goto(`/review?job=${JOB_ID}`);
    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");

    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");
    await expect(page.getByTestId("gbc-review-complete")).toContainText("还剩 1 条");
    await page.getByTestId("gbc-review-issue-ignore-FIN-1").click();
    await page.getByTestId("gbc-review-ignore-reason-rounding").check();
    await page.getByTestId("gbc-review-ignore-save").click();
    await expect(page.getByTestId("gbc-review-complete-dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expectStatusCounts(page, "已忽略 1");
    await expectGateBlockers(page, null);
    await expect(page.getByTestId("gbc-review-complete")).toBeEnabled();

    await page.reload();
    await expectStatusCounts(page, "已忽略 1");
    await expect(page.getByTestId("gbc-review-complete")).toBeEnabled();
  });

  test("确认问题后只消除问题阻塞；技术诊断只作范围说明，不阻断完成", async ({ page }) => {
    const state = freshState({
      activeSession: buildSession(),
      completionBlockers: [{ code: "pending_findings", count: 1 }],
      obligationPending: 1,
    });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);
    await page.goto(`/review?job=${JOB_ID}`);

    await expectGateBlockers(page, "还有 1 项问题待处理");
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-complete-dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expectStatusCounts(page, "已确认 1");
    await page.getByTestId("gbc-review-state-progress").click();
    // 正式问题处理完成后，完成门禁不再有阻塞；技术诊断只显示为范围说明。
    await expect(page.getByTestId("gbc-review-gate-blockers")).toHaveCount(0);
    await expect(page.getByTestId("gbc-review-info-panel")).toContainText("本次检查有 1 项内部关系未完成");
    await page.getByTestId("gbc-review-info-panel-close").click();
    await expect(page.getByTestId("gbc-review-complete")).toBeEnabled();
  });

  for (const failure of ["rejected", "network"] as const) {
    test(`问题保存失败（${failure}）显示原因，不伪装已处理或允许完成`, async ({ page }) => {
      const state = freshState({ completionBlockers: [{ code: "pending_findings", count: 1 }] });
      await page.context().addCookies([sessionCookie]);
      await installMocks(page, state);
      await page.route("**/api/workflow", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        if (failure === "network") return route.abort("failed");
        return route.fulfill({
          status: 409,
          contentType: "application/json",
          body: JSON.stringify({
            detail: { error: "analysis_identity_required", message: "当前分析未记录版本，不能认定问题已处理" },
          }),
        });
      });
      await page.goto(`/review?job=${JOB_ID}`);
      // 自动开始复核后直接操作问题卡片。
      await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");
      await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();

      await expect(page.getByTestId("gbc-review-action-notice")).toContainText(
        failure === "network" ? "服务暂时不可用" : "当前分析未记录版本，不能认定问题已处理",
      );
      await openIssueList(page);
      await expect(page.getByTestId("gbc-review-issue-card-FIN-1")).not.toContainText("已确认");
      await expectStatusCounts(page, "待处理 1");
      await expect(page.getByTestId("gbc-review-complete")).toContainText("还剩 1 条");
      expect(state.completeCalls).toBe(0);
    });
  }

  test("版本替换：完成被拒，页面说明「材料文件已更新，请重新复核」", async ({ page }) => {
    const state = freshState({
      activeSession: buildSession(),
      completionBlockers: [{ code: "document_version_changed" }],
    });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);

    await page.goto(`/review?job=${JOB_ID}`);
    if (state.autoStartAllowed && !state.activeSession && !state.history.some(item => item.status === "completed")) {
      await expect(page.getByTestId("gbc-review-preview-notice")).toBeVisible();
      expect(state.startCalls).toBe(0);
      await page.getByTestId("gbc-review-start").click();
    }
    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");

    // 门禁阻塞必须**常驻**显示：按钮在"还有待处理问题"时是灰的，
    // 若只在点击后才显示原因，用户就只能看着一个点不动的按钮。
    // 页签条数表达不了的原因（如材料已更新）在状态条上常驻。
    const blockers = page.getByTestId("gbc-review-gate-blockers-extra");
    await expect(blockers).toBeVisible();
    await expect(blockers).toContainText("材料文件已更新，请重新复核");
    // 不能只显示 HTTP 状态码 —— 那等于把唯一有用的信息丢掉
    await expect(blockers).not.toContainText("409");
  });

  test("同 job 重分析：旧完成记录失效，页面说明「分析结果已更新」", async ({ page }) => {
    const state = freshState({
      activeSession: null,
      history: [
        buildSession({
          review_session_id: "sess-old",
          status: "invalidated",
          invalidated_reason: "analysis_restarted",
          invalidated_at: "2026-09-22T12:40:00+00:00",
        }),
      ],
      autoStartAllowed: false,
    });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);

    await page.goto(`/review?job=${JOB_ID}`);
    if (state.autoStartAllowed && !state.activeSession && !state.history.some(item => item.status === "completed")) {
      await expect(page.getByTestId("gbc-review-preview-notice")).toBeVisible();
      expect(state.startCalls).toBe(0);
      await page.getByTestId("gbc-review-start").click();
    }

    await expect(page.getByTestId("gbc-review-invalidated-notice")).toContainText(
      "分析结果已更新，需要重新复核",
    );
    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核已失效");
  });

  test("技术诊断：2 项内部检查未完成时只作范围说明，不禁止完成", async ({ page }) => {
    const state = freshState({
      activeSession: buildSession(),
      completionBlockers: [],
      obligationPending: 2,
    });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);

    await page.goto(`/review?job=${JOB_ID}`);
    await page.getByTestId("gbc-review-state-progress").click();
    await expect(page.getByTestId("gbc-review-gate-blockers")).toHaveCount(0);
    await expect(page.getByTestId("gbc-review-info-panel")).toContainText(
      "本次检查有 2 项内部关系未完成，结果尚不完整",
    );
    await expect(page.getByTestId("gbc-review-info-panel")).toContainText("不需要逐项人工表态");
    await page.getByTestId("gbc-review-info-panel-close").click();
    await expect(page.getByTestId("gbc-review-complete")).toBeEnabled();
  });

  test("重新复核：显式动作才把完成状态改回进行中", async ({ page }) => {
    const state = freshState({
      activeSession: null,
      history: [
        buildSession({
          review_session_id: "sess-done",
          status: "completed",
          completed_by: "e2e-reviewer",
          completed_at: "2026-09-22T12:30:00+00:00",
        }),
      ],
      autoStartAllowed: false,
    });
    await page.context().addCookies([sessionCookie]);
    await installMocks(page, state);

    await page.goto(`/review?job=${JOB_ID}`);
    if (state.autoStartAllowed && !state.activeSession && !state.history.some(item => item.status === "completed")) {
      await expect(page.getByTestId("gbc-review-preview-notice")).toBeVisible();
      expect(state.startCalls).toBe(0);
      await page.getByTestId("gbc-review-start").click();
    }
    // 打开页面不会自动把 completed 改回 reviewing（§七十六）
    await expect(page.getByTestId("gbc-review-completed-summary")).toContainText("已完成复核");
    expect(state.startCalls).toBe(0);

    await page.getByTestId("gbc-review-complete").click();
    await expect(page.getByTestId("gbc-review-lifecycle-badge")).toContainText("复核中");
    expect(state.reopenCalls).toBe(1);
    // 旧完成记录转为失效并留在历史里（可追溯）
    expect(state.history[0].status).toBe("invalidated");
    expect(state.history[0].invalidated_reason).toBe("review_reopened");
  });
});
