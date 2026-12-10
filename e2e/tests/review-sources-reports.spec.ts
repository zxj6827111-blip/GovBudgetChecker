import { buildDepartmentReportPageLocally } from "../../app/app/components/reports/departmentReportAdapters";
import type { JobSummaryRecord } from "../../app/lib/uiAdapters";
import { expect, test, type Page } from "../../app/node_modules/playwright/test";

async function mockSession(page: Page) {
  await page.context().addCookies([{ name: "gbc_session", value: "e2e-session", url: "http://127.0.0.1:3000", sameSite: "Lax" }]);
}

test("部门报告同时保留 2026 预算、2025 和 2024 决算及未归属历史材料", async ({ page }) => {
  await mockSession(page);
  const jobs = [
    { job_id: "budget26", organization_id: "dept", organization_name: "部门甲", filename: "2026预算.pdf", report_year: 2026, report_kind: "budget", status: "completed" },
    { job_id: "final25", organization_id: "dept", organization_name: "部门甲", filename: "2025决算.pdf", report_year: 2025, report_kind: "final", status: "completed" },
    { job_id: "final24", organization_id: "unit", organization_name: "单位甲", filename: "2024决算.pdf", report_year: 2024, report_kind: "final", status: "completed" },
    { job_id: "legacy", filename: "历史文件.pdf", status: "completed" },
  ];
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const reports = buildDepartmentReportPageLocally(jobs as JobSummaryRecord[], [{ id: "dept", name: "部门甲", level: "department", parent_id: null, depth: 0 }, { id: "unit", name: "单位甲", level: "unit", parent_id: "dept", depth: 1 }], { organizationId: url.searchParams.get("org") ?? "", includeDescendants: url.searchParams.get("org_scope") === "descendants", year: url.searchParams.get("year") ?? "", kind: (url.searchParams.get("kind") ?? "all") as "all" | "budget" | "final" | "unknown", keyword: "", page: 1, pageSize: 10 });
    const materialView = { ...reports, material_total: 3, legacy_total: 1, unassigned_total: 1, items: reports.items.map(job => ({ item_id: job.job_id, slot_id: job.organization_id ? job.job_id : null, job_id: job.job_id, organization_id: job.organization_id, organization_name: job.organization_name, filename: job.filename, fiscal_year: job.report_year ?? null, report_year: job.report_year ?? null, report_kind: job.report_kind ?? "unknown", material_scope: "department_summary", version_count: job.organization_id ? 1 : null, analysis_task_count: 1, review: { status: job.organization_id ? "pending" : "history_only", confirmed_count: null }, current_version: null })) };
    const body = path === "/api/auth/me" ? { user: { username: "reviewer", is_admin: false } }
      : path === "/api/health" ? { status: "ok" }
        : path === "/api/materials/reports" ? { ok: true, data: materialView }
          : path === "/api/organizations" ? { tree: [{ id: "dept", name: "部门甲", level: "department", children: [{ id: "unit", name: "单位甲", level: "unit" }] }] } : {};
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/reports");
  await expect(page.getByTestId("gbc-workspace-nav-reports")).toBeVisible();
  await page.getByTestId("gbc-reports-org-dept").click();
  await expect(page).toHaveURL(/\/reports\/dept$/);
  await expect(page.getByTestId("gbc-reports-year-tab-2026")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByTestId("gbc-reports-year-tab-2025")).toBeVisible();
  await expect(page.getByTestId("gbc-reports-year-tab-2024")).toHaveCount(0);
  await expect(page.getByTestId("material-report-budget26")).toBeVisible();
  await expect(page.getByTestId("material-report-final25")).toBeVisible();
  await expect(page.getByTestId("material-report-final24")).toHaveCount(0);
  await page.getByTestId("gbc-reports-year-tab-2025").click();
  await expect(page.getByTestId("material-report-final24")).toBeVisible();
  await expect(page.getByTestId("material-report-empty-budget")).toContainText("2025 年预算");
  await expect(page.getByTestId("material-report-budget26")).toHaveCount(0);
  // 下属单位发布的部门汇总写明主体。
  await expect(page.getByTestId("material-report-final24")).toContainText("单位甲");
  await expect(page.getByTestId("material-report-final25")).toHaveCount(0);
  await expect(page.getByTestId("material-report-final24").getByRole("link", { name: "进入复核" })).toHaveAttribute("href", "/task/final24");
  await page.getByTestId("gbc-reports-back-directory").click();
  await page.getByTestId("gbc-reports-org-unassigned").click();
  await expect(page.getByTestId("material-report-legacy")).toBeVisible();
  await expect(page.getByTestId("gbc-reports-year-unknown")).toBeVisible();
});
