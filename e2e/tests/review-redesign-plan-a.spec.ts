import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "../../app/node_modules/playwright/test";

const SCREENSHOT_DIR =
  "/Users/zhangxingjin/.gemini/antigravity/brain/db1e15b4-efcc-4680-8cdd-824f5eedaae4/scratch";

const sessionCookie = {
  name: "gbc_session",
  value: "e2e-session",
  url: "http://127.0.0.1:3000",
  sameSite: "Lax" as const,
};

function makeFindings(jobPrefix: string) {
  const formalMeta = {
    evidence_status: "complete",
    evidence_verification: { status: "verified", source_identity_complete: true },
  };
  return [
    {
      id: `${jobPrefix}-CRIT-1`,
      rule_id: "R-CRIT",
      severity: "critical",
      title: "三公经费合计不等于三项之和",
      message: "正文合计 120.00 万元，三项分项之和为 110.00 万元。",
      suggestion: "请核对并修改三公经费分项合计数。",
      ...formalMeta,
      evidence: [
        {
          page: 3,
          bbox: [90, 180, 420, 220],
          text: "三公经费合计 120.00 万元",
          role: "total",
          location_level: "exact_span",
          verification_status: "verified",
        },
        {
          page: 3,
          bbox: [90, 240, 420, 280],
          text: "因公出国 20.00 万元，公务用车 60.00 万元，接待 30.00 万元",
          role: "child",
          location_level: "exact_span",
          verification_status: "verified",
        },
      ],
      location: {
        page: 3,
        table_refs: [
          {
            page: 3,
            physical_page: 3,
            bbox: [90, 180, 420, 220],
            quote: "三公经费合计 120.00 万元",
            role: "合计数",
            location_level: "exact_span",
            verification_status: "verified",
          },
          {
            page: 3,
            physical_page: 3,
            bbox: [90, 240, 420, 280],
            quote: "因公出国 20.00 万元，公务用车 60.00 万元，接待 30.00 万元",
            role: "三项明细",
            location_level: "exact_span",
            verification_status: "verified",
          },
        ],
      },
    },
    {
      id: `${jobPrefix}-HIGH-1`,
      rule_id: "R-HIGH",
      severity: "high",
      title: "正文财政拨款支出金额与总表不一致",
      message: "正文为 8,210.00 万元，总表为 8,120.00 万元。",
      ...formalMeta,
      evidence: [
        {
          page: 5,
          bbox: [100, 150, 380, 190],
          text: "财政拨款支出 8,210.00 万元",
          location_level: "exact_span",
          verification_status: "verified",
        },
      ],
      location: { page: 5 },
    },
    {
      id: `${jobPrefix}-MED-1`,
      rule_id: "R-MED",
      severity: "medium",
      title: "财政拨款收入增加未写明原因",
      message: "写明了同比增加 12.50%，但缺少具体增减原因。",
      ...formalMeta,
      evidence: [
        {
          page: 6,
          bbox: [100, 210, 450, 255],
          text: "一般公共预算财政拨款收入比上年增加 12.50%。",
          location_level: "exact_span",
          verification_status: "verified",
        },
      ],
      location: { page: 6 },
    },
    {
      id: `${jobPrefix}-LOW-1`,
      rule_id: "R-LOW",
      severity: "low",
      title: "模板残留“增长（下降）”",
      message: "第 6 页保留了模板二选一措辞。",
      ...formalMeta,
      evidence: [
        {
          page: 6,
          bbox: [100, 310, 390, 345],
          text: "较上年预算增长（下降）5.00%。",
          location_level: "exact_span",
          verification_status: "verified",
        },
      ],
      location: { page: 6 },
    },
    {
      id: `${jobPrefix}-MR-1`,
      rule_id: "R-MR",
      severity: "low",
      review_kind: "manual_review",
      title: "表格跨页断裂，合计行识别不稳定",
      message: "第 8 页表格跨越分页，建议人工复核原文合计数。",
      ...formalMeta,
      evidence: [
        {
          page: 8,
          bbox: [110, 160, 440, 220],
          text: "表 4 合计",
          location_level: "exact_span",
          verification_status: "verified",
        },
      ],
      location: { page: 8 },
    },
    {
      id: `${jobPrefix}-REF-1`,
      rule_id: "R-REF",
      severity: "info",
      title: "政府采购预算三项之和与总额一致（仅供参考）",
      message: "系统自动核对一致，无需处理。",
      evidence_status: "degraded_missing_evidence",
      evidence: [{ page: 10, text: "政府采购预算 3,560.00 万元" }],
      location: { page: 10 },
    },
  ];
}

async function installPlanAMocks(page: Page) {
  const docs = [
    {
      slot_id: "slot-pa-1",
      job_id: "job-pa-1",
      org: "上海市普陀区教育局",
      year: 2026,
      kind: "budget",
      filename: "普陀区教育局2026预算公开.pdf",
      pages: 16,
      findings: makeFindings("P1"),
      completed: false,
    },
    {
      slot_id: "slot-pa-2",
      job_id: "job-pa-2",
      org: "上海市普陀区民政局",
      year: 2026,
      kind: "budget",
      filename: "普陀区民政局2026预算公开.pdf",
      pages: 14,
      findings: [makeFindings("P2")[2]], // shares R-MED medium issue
      completed: false,
    },
  ];

  const issueDecisions: Record<
    string,
    {
      issue_id: string;
      job_id: string;
      rule_id?: string | null;
      status: string;
      reason_code?: string | null;
      batch_id?: string | null;
      note?: string | null;
    }
  > = {};
  const batchSnapshots: Record<string, Array<{ key: string; prev: (typeof issueDecisions)[string] | null }>> = {};
  let batchSeq = 0;

  const findDocByJob = (jobId: string) => docs.find((d) => d.job_id === jobId) ?? docs[0];
  const findDocBySlot = (slotId: string) => docs.find((d) => d.slot_id === slotId) ?? docs[0];

  const formalFindingsForDoc = (doc: (typeof docs)[number]) =>
    doc.findings.filter((f) => f.evidence_status === "complete");

  const pendingBySeverityForDoc = (doc: (typeof docs)[number]) => {
    const counts: Record<string, number> = {};
    let decided = 0;
    const formal = formalFindingsForDoc(doc);
    for (const f of formal) {
      const rec = issueDecisions[`${doc.job_id}::${f.id}`];
      if (rec && (rec.status === "confirmed" || rec.status === "no_issue")) {
        decided += 1;
      } else {
        const key = f.review_kind === "manual_review" ? "manual_review" : f.severity;
        counts[key] = (counts[key] ?? 0) + 1;
      }
    }
    const pending = formal.length - decided;
    return { counts, formal, total: formal.length, decided, pending };
  };

  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const method = req.method().toUpperCase();
    const url = new URL(req.url());
    const pathname = url.pathname;
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

    if (pathname === "/api/auth/me") {
      return json({ user: { username: "e2e-reviewer", is_admin: true } });
    }
    if (pathname === "/api/health") {
      return json({ status: "ok" });
    }
    if (pathname === "/api/reviews/worklist") {
      const items = docs.map((doc) => {
        const stats = pendingBySeverityForDoc(doc);
        return {
          item_id: doc.slot_id,
          slot_id: doc.slot_id,
          job_id: doc.job_id,
          document_version_id: 101,
          filename: doc.filename,
          organization_id: `org-${doc.slot_id}`,
          organization_name: doc.org,
          department_name: doc.org,
          fiscal_year: doc.year,
          report_kind: doc.kind,
          review_status: doc.completed ? "completed" : "in_progress",
          pending_findings: stats.pending,
          pending_checks: 0,
          total_findings: stats.total,
          decided_findings: stats.decided,
          pending_by_severity: stats.counts,
          pages: doc.pages,
          reviewer: "e2e-reviewer",
          reviewed_at: "2026-11-26T08:00:00Z",
          updated_at: "2026-11-26T08:00:00Z",
        };
      });
      return json({
        data: {
          items,
          total: items.length,
          all_total: items.length,
          page: 1,
          page_size: 20,
          page_count: 1,
          counts: {
            pending: 0,
            in_progress: docs.filter((d) => !d.completed).length,
            invalidated: 0,
            completed: docs.filter((d) => d.completed).length,
            waiting_analysis: 0,
            history_only: 0,
          },
          pending_total: docs.filter((d) => !d.completed).length,
          years: [2026],
          organizations: docs.map((d) => ({ id: `org-${d.slot_id}`, name: d.org })),
          last_review: null,
          viewer: "e2e-reviewer",
        },
      });
    }
    if (pathname.startsWith("/api/reviews/") && pathname.endsWith("/preview")) {
      const slotId = pathname.split("/")[3] ?? "slot-pa-1";
      const doc = findDocBySlot(slotId);
      const stats = pendingBySeverityForDoc(doc);
      const formal = stats.formal;
      return json({
        ok: true,
        data: {
          slot_id: doc.slot_id,
          job_id: doc.job_id,
          organization_name: doc.org,
          fiscal_year: String(doc.year),
          report_kind: doc.kind,
          filename: doc.filename,
          pages: doc.pages,
          problem_pages: Array.from(new Set(formal.map((f) => f.location.page))).sort((a, b) => a - b),
          pending_by_severity: stats.counts,
          total_findings: stats.total,
          decided_findings: stats.decided,
          reference_count: doc.findings.length - formal.length,
          items: formal.map((f, idx) => ({
            id: f.id,
            num: idx + 1,
            rule_id: f.rule_id,
            severity: f.severity,
            page: f.location.page,
            title: f.title,
            status: issueDecisions[`${doc.job_id}::${f.id}`]?.status ?? "pending",
          })),
        },
      });
    }
    if (pathname === "/api/reviews/finding-groups") {
      const byRule = new Map<string, Array<{ doc: (typeof docs)[number]; f: (typeof docs)[number]["findings"][number] }>>();
      for (const doc of docs) {
        for (const f of formalFindingsForDoc(doc)) {
          const rec = issueDecisions[`${doc.job_id}::${f.id}`];
          if (rec && (rec.status === "confirmed" || rec.status === "no_issue")) continue;
          if (!byRule.has(f.rule_id)) byRule.set(f.rule_id, []);
          byRule.get(f.rule_id)!.push({ doc, f });
        }
      }
      const groups = Array.from(byRule.entries()).map(([ruleId, entries]) => {
        const sev = entries[0].f.severity;
        const batchAllowed = sev !== "critical" && sev !== "high";
        return {
          rule_id: ruleId,
          rule_name: entries[0].f.title,
          severity: sev,
          batch_allowed: batchAllowed,
          material_count: new Set(entries.map((e) => e.doc.job_id)).size,
          item_count: entries.length,
          history_total: 4,
          history_false_positive: ruleId === "R-MED" ? 3 : 0,
          history_false_positive_rate: ruleId === "R-MED" ? 0.75 : 0,
          items: entries.map(({ doc, f }) => ({
            job_id: doc.job_id,
            slot_id: doc.slot_id,
            issue_id: f.id,
            rule_id: f.rule_id,
            severity: f.severity,
            organization_name: doc.org,
            fiscal_year: doc.year,
            report_kind: doc.kind,
            filename: doc.filename,
            page: f.location.page,
            title: f.title,
            quote: f.evidence[0]?.text ?? f.message,
          })),
        };
      });
      return json({
        ok: true,
        data: {
          groups,
          total_groups: groups.length,
          batchable_item_count: groups.filter((g) => g.batch_allowed).reduce((sum, g) => sum + g.item_count, 0),
        },
      });
    }
    if (pathname === "/api/reviews/similar-findings") {
      const ruleId = url.searchParams.get("rule_id") ?? "";
      const exJob = url.searchParams.get("exclude_job_id") ?? "";
      const exIssue = url.searchParams.get("exclude_issue_id") ?? "";
      if (ruleId === "R-CRIT" || ruleId === "R-HIGH") {
        return json({ ok: true, data: { rule_id: ruleId, batch_allowed: false, same_material: [], other_materials: [] } });
      }
      const otherMaterials: Array<Record<string, unknown>> = [];
      for (const doc of docs) {
        for (const f of formalFindingsForDoc(doc)) {
          if (f.rule_id !== ruleId) continue;
          if (doc.job_id === exJob && f.id === exIssue) continue;
          otherMaterials.push({
            job_id: doc.job_id,
            slot_id: doc.slot_id,
            issue_id: f.id,
            rule_id: f.rule_id,
            severity: f.severity,
            organization_name: doc.org,
            fiscal_year: doc.year,
            report_kind: doc.kind,
            page: f.location.page,
            title: f.title,
            quote: f.evidence[0]?.text ?? f.message,
          });
        }
      }
      return json({ ok: true, data: { rule_id: ruleId, batch_allowed: true, same_material: [], other_materials: otherMaterials } });
    }
    if (pathname === "/api/reviews") {
      const jobId = url.searchParams.get("job_uuid") ?? url.searchParams.get("job_id") ?? "job-pa-1";
      const doc = findDocByJob(jobId);
      const stats = pendingBySeverityForDoc(doc);
      return json({
        data: {
          review_context: { available: true, slot_id: doc.slot_id },
          review: {
            slot_id: doc.slot_id,
            current_document_version_id: 101,
            current_analysis: {
              job_uuid: doc.job_id,
              document_version_id: 101,
              analysis_basis_token: `${doc.job_id}:1`,
              completed: true,
            },
            current_session: {
              review_session_id: `session-${doc.job_id}`,
              slot_id: doc.slot_id,
              document_version_id: 101,
              analysis_job_uuid: doc.job_id,
              analysis_basis_token: `${doc.job_id}:1`,
              status: doc.completed ? "completed" : "in_progress",
              started_by: "e2e-reviewer",
            },
            history: [],
            completion_gate: {
              can_complete: stats.pending === 0,
              blockers: stats.pending > 0 ? [{ code: "pending_findings", message: `仍有 ${stats.pending} 条问题待判定`, detail: "" }] : [],
            },
          },
        },
      });
    }
    if (pathname.startsWith("/api/reviews/") && pathname.endsWith("/complete")) {
      const slotId = pathname.split("/")[3] ?? "slot-pa-1";
      const doc = findDocBySlot(slotId);
      doc.completed = true;
      return json({
        data: {
          slot_id: doc.slot_id,
          current_session: {
            review_session_id: `session-${doc.job_id}`,
            slot_id: doc.slot_id,
            document_version_id: 101,
            analysis_job_uuid: doc.job_id,
            analysis_basis_token: `${doc.job_id}:1`,
            status: "completed",
            completed_by: "e2e-reviewer",
            completed_at: "2026-11-26T08:15:00Z",
          },
        },
      });
    }
    if (pathname.startsWith("/api/jobs/") && !pathname.endsWith("/structured-ingest")) {
      const jobId = pathname.split("/")[3] ?? "job-pa-1";
      const doc = findDocByJob(jobId);
      return json({
        job_id: doc.job_id,
        filename: doc.filename,
        status: "review_required",
        quality_status: "review_required",
        report_year: doc.year,
        report_kind: doc.kind,
        organization_name: doc.org,
        structured_report_id: `GBC-${doc.job_id}`,
        stage_progress: { phase: "quality_gate", percent: 100 },
        result: {
          rule_findings: doc.findings,
          meta: {
            pages: doc.pages,
            versions: { rule_versions: ["v3_3_portable"], engine_version: "0.1.0", model_versions: [], prompt_versions: [] },
          },
        },
      });
    }
    if (pathname.endsWith("/structured-ingest")) {
      return json({ status: "done", review_item_count: 0, review_items: [] });
    }
    if (pathname === "/api/workflow") {
      if (method === "POST") {
        const body = req.postDataJSON() as Record<string, unknown>;
        const action = String(body.action ?? "");
        if (action === "update_issue") {
          const jid = String(body.job_id ?? "");
          const iid = String(body.issue_id ?? "");
          const key = `${jid}::${iid}`;
          issueDecisions[key] = {
            issue_id: iid,
            job_id: jid,
            status: String(body.status ?? "pending"),
            reason_code: typeof body.reason_code === "string" ? body.reason_code : null,
            note: typeof body.note === "string" ? body.note : null,
          };
          const scoped: Record<string, unknown> = {};
          for (const [k, v] of Object.entries(issueDecisions)) {
            if (v.job_id === jid) scoped[k] = v;
          }
          return json({ issues: scoped, packages: [] });
        }
        if (action === "cross_job_batch_update") {
          const items = Array.isArray(body.items) ? (body.items as Array<{ job_id: string; issue_id: string }>) : [];
          for (const item of items) {
            const doc = findDocByJob(item.job_id);
            const found = doc.findings.find((f) => f.id === item.issue_id);
            if (found && (found.severity === "critical" || found.severity === "high")) {
              return json({ detail: "batch_ignore_high_severity_forbidden" }, 400);
            }
          }
          batchSeq += 1;
          const batchId = `batch-${batchSeq}`;
          const snap: Array<{ key: string; prev: (typeof issueDecisions)[string] | null }> = [];
          for (const item of items) {
            const key = `${item.job_id}::${item.issue_id}`;
            snap.push({ key, prev: issueDecisions[key] ? { ...issueDecisions[key] } : null });
            issueDecisions[key] = {
              issue_id: item.issue_id,
              job_id: item.job_id,
              status: String(body.status ?? "no_issue"),
              reason_code: typeof body.reason_code === "string" ? body.reason_code : null,
              batch_id: batchId,
              note: typeof body.note === "string" ? body.note : null,
            };
          }
          batchSnapshots[batchId] = snap;
          return json({
            issues: issueDecisions,
            packages: [],
            batch_id: batchId,
            updated_count: items.length,
            affected_jobs: Array.from(new Set(items.map((i) => i.job_id))),
          });
        }
        if (action === "undo_batch") {
          const bid = String(body.batch_id ?? "");
          const snap = batchSnapshots[bid] ?? [];
          for (const entry of snap) {
            if (entry.prev) issueDecisions[entry.key] = entry.prev;
            else delete issueDecisions[entry.key];
          }
          return json({ issues: issueDecisions, packages: [], batch_id: bid, restored_count: snap.length });
        }
      }
      const reqJobId = url.searchParams.get("job_id");
      const filtered: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(issueDecisions)) {
        if (!reqJobId || v.job_id === reqJobId) filtered[k] = v;
      }
      return json({ issues: filtered, packages: [] });
    }
    if (pathname.startsWith("/api/files/")) {
      return route.fulfill({
        status: 200,
        contentType: "image/svg+xml",
        body: `<svg xmlns="http://www.w3.org/2000/svg" width="840" height="1188"><rect width="100%" height="100%" fill="white"/><text x="72" y="120" font-size="22" fill="#1e293b">上海市普陀区教育局 2026 年度部门预算公开</text><text x="72" y="210" font-size="16" fill="#334155">三公经费合计 120.00 万元，其中因公出国 20.00 万元，公务用车 60.00 万元。</text></svg>`,
      });
    }
    return json({});
  });
}

test.describe("Plan A 人工复核 1:1 还原与全流程验收", () => {
  test.beforeEach(async ({ context }) => {
    mkdirSync(SCREENSHOT_DIR, { recursive: true });
    await context.addCookies([sessionCookie]);
  });

  test("清单、预览抽屉、双栏工作台(1280x720 & 1536x864)、快捷键、多标记联动与完成弹窗", async ({ page }) => {
    await installPlanAMocks(page);
    await page.setViewportSize({ width: 1280, height: 720 });

    // 1. Worklist (/review)
    await page.goto("/review");
    await expect(page.getByTestId("gbc-review-tab-materials")).toBeVisible();
    await expect(page.getByTestId("gbc-review-tab-batch")).toBeVisible();
    await expect(page.getByTestId("gbc-review-list-row-job-pa-1")).toContainText("严重 1");
    await expect(page.getByTestId("gbc-review-list-row-job-pa-1")).toContainText("0/5");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "review-list-1280.png") });

    // Worklist tab shows batchable count badge; row click opens right preview drawer
    await expect(page.getByTestId("gbc-review-tab-batch-count")).toContainText("1");
    await page.getByTestId("gbc-review-list-row-job-pa-1").click();
    await expect(page.getByTestId("gbc-review-preview-drawer")).toBeVisible();
    await expect(page.getByTestId("gbc-review-preview-drawer")).toContainText("2026年 · 预算公开 · 16 页");
    await expect(page.getByTestId("gbc-review-preview-drawer")).toContainText("涉及页码：P3 P5 P6 P8");
    await expect(page.getByTestId("gbc-review-preview-drawer")).toContainText("三公经费合计不等于三项之和");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "review-preview-1280.png") });
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("gbc-review-preview-drawer")).toHaveCount(0);

    // Start continuous sequence
    await page.getByTestId("gbc-review-list-start-sequence").click();
    await expect(page).toHaveURL(/job=job-pa-1/);
    await expect(page.getByTestId("gbc-review-workbench-page")).toBeVisible();
    await expect(page.getByTestId("gbc-review-next")).toBeVisible();

    // 2. Check zero horizontal overflow & visual layout at 1280x720
    const overflow1280 = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
    expect(overflow1280).toBe(true);

    for (const bucket of ["critical", "high", "medium", "low", "manual_review"]) {
      await expect(page.getByTestId(`gbc-review-severity-group-${bucket}`)).toBeVisible();
    }
    await expect(page.getByTestId("gbc-review-reference-drawer")).toBeVisible();

    // Collapsed row P1-HIGH-1 is single-line (no brief), expanded P1-CRIT-1 shows detail
    await expect(page.getByTestId("gbc-review-issue-detail")).toHaveAttribute("data-detail-problem-id", "P1-CRIT-1");
    await expect(page.getByTestId("gbc-review-issue-card-P1-HIGH-1")).not.toContainText("正文为 8,210.00 万元");

    // PDF evidence marker & problem-page chips
    await expect(page.getByTestId("gbc-review-problem-pages")).toBeVisible();
    await expect(page.getByTestId("gbc-review-pdf-fit-width")).toBeVisible();
    await page.getByTestId("gbc-review-pdf-fit-page").click();
    await page.getByTestId("gbc-review-pdf-fit-width").click();

    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "workbench-1280x720.png") });

    // 3. Hotkeys: '?' modal + Esc
    await page.keyboard.press("Shift+?");
    await expect(page.getByTestId("gbc-review-shortcut-modal")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("gbc-review-shortcut-modal")).toHaveCount(0);

    // 4. Complete dialog shows blockers cleanly when items are still pending
    await page.getByTestId("gbc-review-complete").click();
    await expect(page.getByTestId("gbc-review-complete-dialog")).toBeVisible();
    await expect(page.getByTestId("gbc-review-complete-dialog")).toContainText("剩 5 条待判定");
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("gbc-review-complete-dialog")).toHaveCount(0);

    // 5. Critical issue Ignore modal blocks batch selection & suppresses single-key hotkeys; cancel cleanly
    await page.keyboard.press("i");
    await expect(page.getByTestId("gbc-review-ignore-panel")).toBeVisible();
    await expect(page.getByTestId("gbc-review-ignore-panel")).toContainText("不支持跨材料批量忽略");
    await page.keyboard.press("c");
    await expect(page.getByTestId("gbc-review-state-progress")).toContainText("已判定 0 / 5");
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("gbc-review-ignore-panel")).toHaveCount(0);

    // 6. Confirm with C hotkey + Undo with Z hotkey + re-confirm all 5 items
    await page.keyboard.press("c");
    await expect(page.getByTestId("gbc-review-undo-toast")).toBeVisible();
    await page.keyboard.press("z");
    await expect(page.getByTestId("gbc-review-undo-toast")).toHaveCount(0);

    for (let i = 1; i <= 5; i += 1) {
      await page.keyboard.press("c");
      await expect(page.getByTestId("gbc-review-state-progress")).toContainText(`已判定 ${i} / 5`);
    }

    // Deciding the last pending item auto-opens CompleteReviewDialog (confirm manually -> enters job-pa-2 without reloading job-pa-1)
    let job1ReloadsOnComplete = 0;
    await page.route("**/api/jobs/job-pa-1", async (route) => {
      job1ReloadsOnComplete += 1;
      await route.fallback();
    });
    await expect(page.getByTestId("gbc-review-complete")).toHaveText("完成本份");
    await expect(page.getByTestId("gbc-review-complete-dialog")).toBeVisible();
    await expect(page.getByTestId("gbc-review-complete-confirm")).toBeVisible();
    await page.getByTestId("gbc-review-complete-confirm").click();
    await expect(page).toHaveURL(/job=job-pa-2/);
    expect(job1ReloadsOnComplete).toBe(0);
    await expect(page.getByTestId("gbc-review-complete")).toContainText("还剩 1 条");

    // 7. Check 1536x864 layout & capture screenshot
    await page.setViewportSize({ width: 1536, height: 864 });
    await page.waitForTimeout(150);
    const overflow1536 = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
    expect(overflow1536).toBe(true);
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "workbench-1536x864.png") });
  });

  test("跨材料同类问题批量忽略：严重/较重禁用批量，一般/轻微支持跨材料批处理与撤回", async ({ page }) => {
    await installPlanAMocks(page);
    await page.setViewportSize({ width: 1280, height: 800 });

    await page.goto("/review");
    await page.getByTestId("gbc-review-tab-batch").click();
    await expect(page.getByTestId("gbc-review-batch-tab")).toBeVisible();
    await expect(page.getByTestId("gbc-review-batch-locked-R-CRIT")).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "review-batch-1280.png") });

    // R-MED group allows select all -> batch ignore -> Undo via Z hotkey
    await page.getByTestId("gbc-review-batch-select-group-R-MED").click();
    await expect(page.getByTestId("gbc-review-batch-bar")).toBeVisible();
    await page.getByTestId("gbc-review-batch-ignore").click();
    await expect(page.getByTestId("gbc-review-ignore-panel")).toBeVisible();
    await page.getByTestId("gbc-review-ignore-reason-scope").check();
    await page.getByTestId("gbc-review-ignore-save").click();

    await expect(page.getByTestId("gbc-review-batch-undo-toast")).toBeVisible();
    await page.keyboard.press("z");
    await expect(page.getByTestId("gbc-review-batch-undo-toast")).toHaveCount(0);
    await expect(page.getByTestId("gbc-review-batch-group-R-MED")).toContainText("2 份材料");
  });
});
