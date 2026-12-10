import fs from "node:fs";
import { expect, test, type Download, type Page, type Route } from "../../app/node_modules/playwright/test";
import { DETAIL_BODY, VERSIONS_BODY } from "./materialLedgerDetailFixtures";

const SESSION_COOKIE = {
  name: "gbc_session",
  value: "e2e-session",
  url: "http://127.0.0.1:3000",
  sameSite: "Lax" as const,
};

const PNG_1X1_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=";

const FORBIDDEN_COPY = [
  "清爽红框定位版",
  "导出清爽红框定位版",
  "导出红框定位版",
  "导出定位原件",
] as const;

const FORBIDDEN_EXACT_TESTIDS = [
  "gbc-complete-export-xlsx",
  "gbc-complete-export-clean-pdf",
  "gbc-review-export-xlsx",
  "gbc-review-export-clean-pdf",
  "gbc-workbench-export-xlsx",
  "gbc-workbench-export-clean-pdf",
  "material-report-export-xlsx",
  "material-report-export-clean-pdf",
] as const;

const CRC_TABLE: Uint32Array = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let k = 0; k < 8; k += 1) {
      c = (c & 1) !== 0 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[i] = c >>> 0;
  }
  return table;
})();

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i += 1) {
    crc = CRC_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

/** Build a real valid PKZIP buffer so Playwright download.path() yields an authentic .zip archive. */
function buildMinimalZipBuffer(entries: Array<{ name: string; content: string }>): Buffer {
  const localParts: Buffer[] = [];
  const centralParts: Buffer[] = [];
  let offset = 0;

  for (const entry of entries) {
    const nameBuf = Buffer.from(entry.name, "utf8");
    const dataBuf = Buffer.from(entry.content, "utf8");
    const sum = crc32(dataBuf);

    const localHeader = Buffer.alloc(30);
    localHeader.writeUInt32LE(0x04034b50, 0);
    localHeader.writeUInt16LE(20, 4);
    localHeader.writeUInt16LE(0x0800, 6); // UTF-8 filename flag
    localHeader.writeUInt16LE(0, 8); // store
    localHeader.writeUInt16LE(0, 10);
    localHeader.writeUInt16LE(0, 12);
    localHeader.writeUInt32LE(sum, 14);
    localHeader.writeUInt32LE(dataBuf.length, 18);
    localHeader.writeUInt32LE(dataBuf.length, 22);
    localHeader.writeUInt16LE(nameBuf.length, 26);
    localHeader.writeUInt16LE(0, 28);

    localParts.push(localHeader, nameBuf, dataBuf);

    const centralHeader = Buffer.alloc(46);
    centralHeader.writeUInt32LE(0x02014b50, 0);
    centralHeader.writeUInt16LE(20, 4);
    centralHeader.writeUInt16LE(20, 6);
    centralHeader.writeUInt16LE(0x0800, 8);
    centralHeader.writeUInt16LE(0, 10);
    centralHeader.writeUInt16LE(0, 12);
    centralHeader.writeUInt16LE(0, 14);
    centralHeader.writeUInt32LE(sum, 16);
    centralHeader.writeUInt32LE(dataBuf.length, 20);
    centralHeader.writeUInt32LE(dataBuf.length, 24);
    centralHeader.writeUInt16LE(nameBuf.length, 28);
    centralHeader.writeUInt16LE(0, 30);
    centralHeader.writeUInt16LE(0, 32);
    centralHeader.writeUInt16LE(0, 34);
    centralHeader.writeUInt16LE(0, 36);
    centralHeader.writeUInt32LE(0, 38);
    centralHeader.writeUInt32LE(offset, 42);

    centralParts.push(centralHeader, nameBuf);
    offset += localHeader.length + nameBuf.length + dataBuf.length;
  }

  const centralDir = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralDir.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localParts, centralDir, eocd]);
}

interface OrgNode {
  id: string;
  name: string;
  level: "city" | "district" | "department" | "unit";
  children?: OrgNode[];
}

type ReviewStatusValue =
  | "pending"
  | "in_progress"
  | "completed"
  | "invalidated"
  | "waiting_analysis"
  | "history_only";

interface MockMaterialVersionRecord {
  document_version_id: number;
  version_number: number;
  is_current: boolean;
  filename: string;
  file_hash?: string;
  created_at?: string;
  source_job_id?: string;
  current_run: {
    job_id: string;
    status: string;
    analysis_revision: number | string;
    current_fact_revision_id?: string | null;
  } | null;
  review: {
    status: ReviewStatusValue;
    confirmed_count: number | null;
    reviewer?: string | null;
    reviewed_at?: string | null;
  };
  runs: Array<{
    job_id: string;
    status: string;
    analysis_revision: number | string;
    current_fact_revision_id?: string | null;
  }>;
  reviews: Array<{
    status: string;
    completed_at?: string | null;
    analysis_job_uuid: string;
    analysis_basis_token: string;
    completed_by?: string;
    confirmed_count?: number | null;
  }>;
}

interface MockMaterialRecord {
  item_id: string;
  slot_id: string | null;
  job_id: string;
  organization_id: string;
  organization_name: string;
  department_name?: string;
  fiscal_year: number | null;
  report_kind: "budget" | "final" | "unknown";
  material_scope: "department_summary" | "unit_self" | "unknown";
  filename: string;
  review_status: ReviewStatusValue;
  confirmed_count: number | null;
  version_count?: number;
  previous_review?: Record<string, unknown> | null;
  versions?: MockMaterialVersionRecord[];
}

interface BatchExportPayload {
  scope_type?: string;
  org_id?: string | null;
  include_descendants?: boolean;
  management_scope?: string;
  management_region?: string;
  report_category?: string;
  year?: string;
  kind?: string;
  keyword?: string;
}

interface SingleDownloadRecord {
  jobId: string;
  format: string;
  analysisRevision: string | null;
  versionTag: string | null;
}

interface MockHarnessOptions {
  forceBatch500?: boolean;
  startWorkbenchPendingJob?: boolean;
}

interface MockHarness {
  singleDownloads: SingleDownloadRecord[];
  batchExports: BatchExportPayload[];
  materialVersionsDownloads: string[];
  pageErrors: string[];
  records: MockMaterialRecord[];
  setForceBatch500: (value: boolean) => void;
}

const ORG_TREE: OrgNode[] = [
  {
    id: "city-sh",
    name: "上海市",
    level: "city",
    children: [
      {
        id: "city-dept",
        name: "上海市教育委员会",
        level: "department",
        children: [{ id: "city-unit", name: "上海市教育考试院", level: "unit" }],
      },
      {
        id: "district-pt",
        name: "普陀区",
        level: "district",
        children: [
          {
            id: "pt-dept",
            name: "普陀区财政局",
            level: "department",
            children: [
              { id: "pt-unit", name: "普陀区国库收付中心", level: "unit" },
            ],
          },
        ],
      },
      {
        id: "district-ja",
        name: "静安区",
        level: "district",
        children: [
          { id: "ja-dept", name: "静安区财政局", level: "department" },
        ],
      },
    ],
  },
];

const ORG_PARENTS: Record<string, string | null> = {
  "city-sh": null,
  "city-dept": "city-sh",
  "city-unit": "city-dept",
  "district-pt": "city-sh",
  "pt-dept": "district-pt",
  "pt-unit": "pt-dept",
  "district-ja": "city-sh",
  "ja-dept": "district-ja",
};

function isDescendant(orgId: string, ancestorId: string): boolean {
  let cursor: string | null | undefined = orgId;
  const seen = new Set<string>();
  while (cursor && !seen.has(cursor)) {
    if (cursor === ancestorId) return true;
    seen.add(cursor);
    cursor = ORG_PARENTS[cursor];
  }
  return false;
}

function isDistrictOrg(orgId: string): boolean {
  return isDescendant(orgId, "district-pt") || isDescendant(orgId, "district-ja");
}

function toReportingYear(fiscalYear: number | null, kind: string): number | null {
  if (fiscalYear === null) return null;
  if (kind === "budget") return fiscalYear;
  if (kind === "final") return fiscalYear + 1;
  return null;
}

function createDefaultRecords(): MockMaterialRecord[] {
  return [
    {
      item_id: "slot:slot-city-dept-25f",
      slot_id: "slot-city-dept-25f",
      job_id: "job-city-dept-25f",
      organization_id: "city-dept",
      organization_name: "上海市教育委员会",
      department_name: "上海市教育委员会",
      fiscal_year: 2025,
      report_kind: "final",
      material_scope: "department_summary",
      filename: "上海市教育委员会2025年度部门决算.pdf",
      review_status: "completed",
      confirmed_count: 2,
    },
    {
      item_id: "slot:slot-pt-dept-26b",
      slot_id: "slot-pt-dept-26b",
      job_id: "job-pt-dept-26b",
      organization_id: "pt-dept",
      organization_name: "普陀区财政局",
      department_name: "普陀区财政局",
      fiscal_year: 2026,
      report_kind: "budget",
      material_scope: "department_summary",
      filename: "普陀区财政局2026年度部门预算.pdf",
      review_status: "completed",
      confirmed_count: 1,
    },
    {
      item_id: "slot:slot-pt-dept-25f-pending",
      slot_id: "slot-pt-dept-25f-pending",
      job_id: "job-pt-dept-25f-pending",
      organization_id: "pt-dept",
      organization_name: "普陀区财政局",
      department_name: "普陀区财政局",
      fiscal_year: 2025,
      report_kind: "final",
      material_scope: "department_summary",
      filename: "普陀区财政局2025年度部门决算.pdf",
      review_status: "pending",
      confirmed_count: null,
    },
    {
      item_id: "slot:slot-pt-unit-25f",
      slot_id: "slot-pt-unit-25f",
      job_id: "job-pt-unit-25f",
      organization_id: "pt-unit",
      organization_name: "普陀区国库收付中心",
      department_name: "普陀区财政局",
      fiscal_year: 2025,
      report_kind: "final",
      material_scope: "unit_self",
      filename: "普陀区国库收付中心2025年度单位决算.pdf",
      review_status: "completed",
      confirmed_count: 1,
    },
    {
      item_id: "slot:slot-pt-unit-26b-inprog",
      slot_id: "slot-pt-unit-26b-inprog",
      job_id: "job-pt-unit-26b-inprog",
      organization_id: "pt-unit",
      organization_name: "普陀区国库收付中心",
      department_name: "普陀区财政局",
      fiscal_year: 2026,
      report_kind: "budget",
      material_scope: "unit_self",
      filename: "普陀区国库收付中心2026年度单位预算.pdf",
      review_status: "in_progress",
      confirmed_count: null,
    },
    {
      item_id: "slot:slot-ja-dept-26b-inv",
      slot_id: "slot-ja-dept-26b-inv",
      job_id: "job-ja-dept-26b-inv",
      organization_id: "ja-dept",
      organization_name: "静安区财政局",
      department_name: "静安区财政局",
      fiscal_year: 2026,
      report_kind: "budget",
      material_scope: "department_summary",
      filename: "静安区财政局2026年度部门预算.pdf",
      review_status: "invalidated",
      confirmed_count: null,
    },
    {
      item_id: "slot:slot-pt-dept-24b-wait",
      slot_id: "slot-pt-dept-24b-wait",
      job_id: "job-pt-dept-24b-wait",
      organization_id: "pt-dept",
      organization_name: "普陀区财政局",
      department_name: "普陀区财政局",
      fiscal_year: 2024,
      report_kind: "budget",
      material_scope: "department_summary",
      filename: "普陀区财政局2024年度部门预算.pdf",
      review_status: "waiting_analysis",
      confirmed_count: null,
    },
  ];
}

function filterRecords(
  records: MockMaterialRecord[],
  criteria: {
    org: string;
    includeDescendants: boolean;
    managementScope: string;
    managementRegion: string;
    reportCategory: string;
    year: string;
    kind: string;
    keyword: string;
    review: string;
  },
): MockMaterialRecord[] {
  return records.filter((rec) => {
    if (criteria.managementScope === "city" && isDistrictOrg(rec.organization_id)) {
      return false;
    }
    if (criteria.managementScope === "district" && !isDistrictOrg(rec.organization_id)) {
      return false;
    }
    if (
      criteria.managementRegion &&
      !isDescendant(rec.organization_id, criteria.managementRegion)
    ) {
      return false;
    }
    if (criteria.org) {
      if (criteria.includeDescendants) {
        if (!isDescendant(rec.organization_id, criteria.org)) return false;
      } else if (rec.organization_id !== criteria.org) {
        return false;
      }
    }
    if (criteria.reportCategory === "department" && rec.material_scope !== "department_summary") {
      return false;
    }
    if (criteria.reportCategory === "units" && rec.material_scope !== "unit_self") {
      return false;
    }
    const rYear = toReportingYear(rec.fiscal_year, rec.report_kind);
    if (criteria.year) {
      const targetYear = criteria.year === "unknown" ? "unknown" : criteria.year;
      if (String(rYear ?? "unknown") !== targetYear) return false;
    }
    if (criteria.kind && criteria.kind !== "all" && rec.report_kind !== criteria.kind) {
      return false;
    }
    if (criteria.review && criteria.review !== "all" && rec.review_status !== criteria.review) {
      return false;
    }
    if (criteria.keyword.trim()) {
      const q = criteria.keyword.trim().toLowerCase();
      if (
        !rec.filename.toLowerCase().includes(q) &&
        !rec.organization_name.toLowerCase().includes(q)
      ) {
        return false;
      }
    }
    return true;
  });
}

function buildMaterialReportResponse(
  allRecords: MockMaterialRecord[],
  params: URLSearchParams,
) {
  const org = params.get("org") ?? "";
  const includeDescendants = (params.get("org_scope") ?? "descendants") === "descendants";
  const managementScope = params.get("management_scope") ?? "all";
  const managementRegion = params.get("management_region") ?? "";
  const reportCategory = params.get("report_category") ?? "all";
  const year = params.get("year") ?? "";
  const kind = params.get("kind") ?? "all";
  const keyword = params.get("q") ?? "";
  const review = params.get("review") ?? "all";

  const mgmtFiltered = filterRecords(allRecords, {
    org: "",
    includeDescendants: true,
    managementScope,
    managementRegion,
    reportCategory: "all",
    year: "",
    kind: "all",
    keyword: "",
    review: "all",
  });

  const scoped = filterRecords(allRecords, {
    org,
    includeDescendants,
    managementScope,
    managementRegion,
    reportCategory,
    year: "",
    kind: "all",
    keyword: "",
    review: "all",
  });

  const selected = filterRecords(allRecords, {
    org,
    includeDescendants,
    managementScope,
    managementRegion,
    reportCategory,
    year,
    kind,
    keyword,
    review,
  });

  const years = [
    ...new Set(
      scoped.flatMap((rec) => {
        const ry = toReportingYear(rec.fiscal_year, rec.report_kind);
        return ry !== null ? [ry] : [];
      }),
    ),
  ].sort((a, b) => b - a);

  const counts: Record<string, number> = {};
  const unitCounts: Record<string, number> = {};
  const orgReviewStatus: Record<
    string,
    {
      review_counts: Record<string, number>;
      unit_review_counts: Record<string, number>;
      latest: Record<string, unknown>;
    }
  > = {};

  for (const rec of mgmtFiltered) {
    counts[rec.organization_id] = (counts[rec.organization_id] ?? 0) + 1;
    if (rec.material_scope === "unit_self") {
      unitCounts[rec.organization_id] = (unitCounts[rec.organization_id] ?? 0) + 1;
    }
    const entry = (orgReviewStatus[rec.organization_id] ??= {
      review_counts: {},
      unit_review_counts: {},
      latest: {},
    });
    entry.review_counts[rec.review_status] =
      (entry.review_counts[rec.review_status] ?? 0) + 1;
    if (rec.material_scope === "unit_self") {
      entry.unit_review_counts[rec.review_status] =
        (entry.unit_review_counts[rec.review_status] ?? 0) + 1;
    }
    if (rec.fiscal_year && (rec.report_kind === "budget" || rec.report_kind === "final")) {
      entry.latest[`${rec.material_scope}:${rec.report_kind}`] = {
        fiscal_year: rec.fiscal_year,
        review_status: rec.review_status,
        confirmed_count: rec.confirmed_count,
        run_status: "review_required",
      };
    }
  }

  const reviewStatusCounts: Record<string, number> = {};
  for (const rec of scoped) {
    reviewStatusCounts[rec.review_status] = (reviewStatusCounts[rec.review_status] ?? 0) + 1;
  }

  const mappedItems = selected.map((rec) => {
    const ry = toReportingYear(rec.fiscal_year, rec.report_kind);
    const reviewObj = {
      status: rec.review_status,
      confirmed_count: rec.confirmed_count,
      reviewer: rec.review_status === "completed" ? "e2e-reviewer" : null,
      reviewed_at: rec.review_status === "completed" ? "2026-10-20T09:00:00Z" : null,
    };
    return {
      item_id: rec.item_id,
      slot_id: rec.slot_id,
      job_id: rec.job_id,
      organization_id: rec.organization_id,
      organization_name: rec.organization_name,
      filename: rec.filename,
      fiscal_year: rec.fiscal_year,
      report_year: rec.fiscal_year,
      reporting_year: ry,
      report_kind: rec.report_kind,
      material_scope: rec.material_scope,
      version_count: rec.version_count ?? 1,
      analysis_task_count: rec.versions ? rec.versions.length : 1,
      previous_review: rec.previous_review ?? null,
      review: reviewObj,
      current_version: {
        document_version_id: rec.versions?.[0]?.document_version_id ?? 101,
        version_number: rec.versions?.[0]?.version_number ?? 1,
        is_current: true,
        filename: rec.filename,
        file_hash: "a".repeat(64),
        source_job_id: rec.job_id,
        current_run: {
          job_id: rec.job_id,
          status: "review_required",
          analysis_revision: 1,
        },
        review: reviewObj,
      },
    };
  });

  return {
    ok: true,
    data: {
      items: mappedItems,
      total: mappedItems.length,
      page: 1,
      page_size: 20,
      page_count: 1,
      years,
      has_unknown_year: scoped.some((rec) => rec.fiscal_year === null),
      organization_report_counts: counts,
      organization_unit_report_counts: unitCounts,
      organization_review_status: orgReviewStatus,
      review_status_counts: reviewStatusCounts,
      uncategorized_total: 0,
      material_total: scoped.length,
      legacy_total: 0,
      unassigned_total: 0,
      activity: { running: 0, waiting: 0 },
    },
  };
}

async function installExportMocks(
  page: Page,
  options: MockHarnessOptions = {},
): Promise<MockHarness> {
  const records = createDefaultRecords();
  const singleDownloads: SingleDownloadRecord[] = [];
  const batchExports: BatchExportPayload[] = [];
  const materialVersionsDownloads: string[] = [];
  const pageErrors: string[] = [];
  let forceBatch500 = Boolean(options.forceBatch500);

  page.on("pageerror", (err) => {
    pageErrors.push(err.message);
  });

  const issueDecisions: Record<string, { issue_id: string; job_id: string; status: string }> = {};
  const sessionStarted = new Set<string>();

  await page.context().addCookies([SESSION_COOKIE]);

  await page.context().route("**/api/**", async (route: Route) => {
    const req = route.request();
    const method = req.method().toUpperCase();
    const url = new URL(req.url());
    const pathname = url.pathname;

    const json = (body: unknown, status = 200) =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(body),
      });

    if (pathname === "/api/auth/me") {
      return json({ user: { username: "e2e-reviewer", is_admin: true } });
    }
    if (pathname === "/api/health") {
      return json({ status: "ok" });
    }
    if (pathname === "/api/reporting-tasks/capabilities") {
      return json({ detail: "reporting tasks disabled" }, 404);
    }
    if (pathname === "/api/organizations") {
      return json({ tree: ORG_TREE });
    }
    if (pathname === "/api/materials/reports") {
      return json(buildMaterialReportResponse(records, url.searchParams));
    }
    if (pathname.startsWith("/api/materials/reports/") && pathname.endsWith("/history")) {
      const slotId = pathname.split("/")[4];
      const rec = records.find((r) => r.slot_id === slotId);
      return json({
        ok: true,
        data: {
          versions: rec
            ? rec.versions ?? [
                {
                  document_version_id: 101,
                  version_number: 1,
                  is_current: true,
                  filename: rec.filename,
                  file_hash: "a".repeat(64),
                  source_job_id: rec.job_id,
                  current_run: {
                    job_id: rec.job_id,
                    status: "review_required",
                    analysis_revision: 1,
                  },
                  review: {
                    status: rec.review_status,
                    confirmed_count: rec.confirmed_count,
                    reviewer: rec.review_status === "completed" ? "e2e-reviewer" : null,
                    reviewed_at: rec.review_status === "completed" ? "2026-10-20T09:00:00Z" : null,
                  },
                  runs: [
                    {
                      job_id: rec.job_id,
                      status: "review_required",
                      analysis_revision: 1,
                    },
                  ],
                  reviews: [],
                },
              ]
            : [],
        },
      });
    }
    const slotMatch = pathname.match(/^\/api\/materials\/slots\/([^/]+)(\/(versions|runs|coverage))?$/);
    if (slotMatch) {
      const slotId = decodeURIComponent(slotMatch[1]);
      const sub = slotMatch[3];
      const rec = records.find((r) => r.slot_id === slotId);
      if (!sub) {
        return json({
          ...DETAIL_BODY,
          data: {
            ...DETAIL_BODY.data,
            slot: {
              ...DETAIL_BODY.data.slot,
              slot_id: slotId,
              subject_org_id: rec?.organization_id ?? "pt-dept",
              subject_org_name: rec?.organization_name ?? "普陀区财政局",
              fiscal_year: rec?.fiscal_year ?? 2025,
              report_kind: rec?.report_kind ?? "budget",
            },
            version_total: rec?.versions?.length ?? 1,
          },
        });
      }
      if (sub === "versions") {
        return json({
          ...VERSIONS_BODY,
          data: {
            items: (rec?.versions ?? []).map((v) => ({
              document_version_id: v.document_version_id,
              is_current: v.is_current,
              original_filename: v.filename,
              file_hash: v.file_hash ?? "a".repeat(64),
              file_size_bytes: 2048,
              created_at: v.created_at ?? "2025-03-10T08:00:00Z",
              storage_backend: "local",
              preview_url: null,
              download_url: null,
            })),
          },
        });
      }
      return json({ ok: true, data: { items: [] } });
    }

    if (pathname === "/api/jobs") {
      if (url.searchParams.get("view") === "counts") {
        return json({
          total: records.length,
          status_counts: {
            analyzing: 0,
            review_required: records.length,
            pending_analysis: 0,
            failed: 0,
            completed: records.filter((r) => r.review_status === "completed").length,
          },
          activity: { running: 0, waiting: 0 },
        });
      }
      return json(
        records.map((r) => ({
          job_id: r.job_id,
          filename: r.filename,
          organization_id: r.organization_id,
          organization_name: r.organization_name,
          report_year: r.fiscal_year,
          report_kind: r.report_kind,
          status: "review_required",
        })),
      );
    }

    if (pathname === "/api/reviews/worklist") {
      const counts: Record<string, number> = {
        pending: 0,
        in_progress: 0,
        invalidated: 0,
        completed: 0,
        waiting_analysis: 0,
        history_only: 0,
      };
      for (const rec of records) {
        counts[rec.review_status] = (counts[rec.review_status] ?? 0) + 1;
      }
      const items = records.map((rec) => ({
        item_id: rec.item_id,
        slot_id: rec.slot_id,
        job_id: rec.job_id,
        document_version_id: 101,
        filename: rec.filename,
        organization_id: rec.organization_id,
        organization_name: rec.organization_name,
        department_name: rec.department_name ?? rec.organization_name,
        fiscal_year: rec.fiscal_year,
        report_kind: rec.report_kind,
        review_status: rec.review_status,
        pending_findings: rec.review_status === "completed" ? 0 : 1,
        decided_findings: rec.review_status === "completed" ? 1 : 0,
        total_findings: 1,
        pending_checks: 0,
        reviewer: rec.review_status === "completed" ? "e2e-reviewer" : null,
        reviewed_at: rec.review_status === "completed" ? "2026-10-20T09:00:00Z" : null,
        updated_at: "2026-10-20T09:00:00Z",
      }));
      return json({
        data: {
          items,
          counts,
          pending_total: counts.pending + counts.in_progress + counts.invalidated,
          viewer: "e2e-reviewer",
        },
      });
    }

    const previewMatch = pathname.match(/^\/api\/reviews\/([^/]+)\/preview$/);
    if (previewMatch) {
      const slotId = previewMatch[1];
      const rec = records.find((r) => r.slot_id === slotId) ?? records[0];
      return json({
        ok: true,
        data: {
          slot_id: rec.slot_id,
          job_id: rec.job_id,
          review_status: rec.review_status,
          organization_name: rec.organization_name,
          fiscal_year: rec.fiscal_year,
          report_kind: rec.report_kind,
          filename: rec.filename,
          pages: 12,
          problem_pages: [2],
          pending_by_severity: rec.review_status === "completed" ? {} : { high: 1 },
          total_findings: 1,
          decided_findings: rec.review_status === "completed" ? 1 : 0,
          reference_count: 0,
          items: [
            {
              id: "ISS-1",
              severity: "high",
              title: "预算支出功能分类科目漏项",
              page: 2,
              status: rec.review_status === "completed" ? "confirmed" : "pending",
            },
          ],
        },
      });
    }

    const startMatch = pathname.match(/^\/api\/reviews\/([^/]+)\/start$/);
    if (startMatch) {
      const slotId = startMatch[1];
      sessionStarted.add(slotId);
      const rec = records.find((r) => r.slot_id === slotId);
      if (rec && rec.review_status === "pending") {
        rec.review_status = "in_progress";
      }
      return json({ ok: true, data: { slot_id: slotId } });
    }

    const completeMatch = pathname.match(/^\/api\/reviews\/([^/]+)\/complete$/);
    if (completeMatch) {
      const slotId = completeMatch[1];
      const rec = records.find((r) => r.slot_id === slotId);
      if (rec) {
        rec.review_status = "completed";
        rec.confirmed_count = 1;
      }
      sessionStarted.delete(slotId);
      const jobId = rec?.job_id ?? "job-pt-dept-25f-pending";
      const completedSession = {
        review_session_id: `sess-done-${jobId}`,
        status: "completed",
        slot_id: slotId,
        document_version_id: 101,
        analysis_job_uuid: jobId,
        analysis_basis_token: `${jobId}:1`,
        started_by: "e2e-reviewer",
        started_at: "2026-10-20T08:50:00Z",
        completed_by: "e2e-reviewer",
        completed_at: "2026-10-20T09:00:00Z",
        invalidated_at: null,
        invalidated_reason: null,
        review_result: { issue_counts: { total: 1, confirmed: 1 } },
      };
      return json({
        ok: true,
        data: {
          slot_id: slotId,
          current_document_version_id: 101,
          current_analysis: {
            job_uuid: jobId,
            analysis_revision: 1,
            analysis_basis_token: `${jobId}:1`,
            document_version_id: 101,
            status: "done",
            completed: true,
            formal_issue_count: 1,
          },
          current_session: null,
          history: [completedSession],
          completion_gate: { can_complete: true, blockers: [] },
          obligation_review: {
            available: true,
            reason: null,
            pending_total: 0,
            items: [],
          },
        },
      });
    }

    if (pathname === "/api/reviews") {
      const jobId = url.searchParams.get("job_uuid") ?? "";
      const rec = records.find((r) => r.job_id === jobId);
      const slotId = rec?.slot_id ?? `slot-${jobId}`;
      const isCompleted = rec?.review_status === "completed";
      const issueDecided =
        isCompleted ||
        Boolean(issueDecisions[`${jobId}:FIN-1`]);
      const activeSession = isCompleted
        ? null
        : sessionStarted.has(slotId) || rec?.review_status === "in_progress"
          ? {
              review_session_id: `sess-active-${jobId}`,
              status: "in_progress",
              slot_id: slotId,
              document_version_id: 101,
              analysis_job_uuid: jobId,
              analysis_basis_token: `${jobId}:1`,
              started_by: "e2e-reviewer",
              started_at: "2026-10-20T08:50:00Z",
              completed_by: null,
              completed_at: null,
              invalidated_at: null,
              invalidated_reason: null,
              review_result: {},
            }
          : null;
      const completedSession = isCompleted
        ? [
            {
              review_session_id: `sess-done-${jobId}`,
              status: "completed",
              slot_id: slotId,
              document_version_id: 101,
              analysis_job_uuid: jobId,
              analysis_basis_token: `${jobId}:1`,
              started_by: "e2e-reviewer",
              started_at: "2026-10-20T08:50:00Z",
              completed_by: "e2e-reviewer",
              completed_at: "2026-10-20T09:00:00Z",
              invalidated_at: null,
              invalidated_reason: null,
              review_result: { issue_counts: { total: 1, confirmed: 1 } },
            },
          ]
        : [];
      return json({
        ok: true,
        data: {
          review_context: {
            available: true,
            reason: null,
            slot_id: slotId,
            job_uuid: jobId,
          },
          review: {
            slot_id: slotId,
            current_document_version_id: 101,
            current_analysis: {
              job_uuid: jobId,
              analysis_revision: 1,
              analysis_basis_token: `${jobId}:1`,
              document_version_id: 101,
              status: "done",
              completed: true,
              formal_issue_count: 1,
            },
            current_session: activeSession,
            history: completedSession,
            completion_gate: {
              can_complete: activeSession !== null && issueDecided,
              blockers: issueDecided ? [] : [{ code: "pending_findings", count: 1 }],
            },
            obligation_review: {
              available: true,
              reason: null,
              pending_total: 0,
              items: [],
            },
          },
        },
      });
    }

    if (pathname === "/api/workflow") {
      if (method === "POST") {
        const body = req.postDataJSON() as Record<string, unknown>;
        const jobId = String(body.job_id ?? "");
        const issueId = String(body.issue_id ?? "");
        issueDecisions[`${jobId}:${issueId}`] = {
          issue_id: issueId,
          job_id: jobId,
          status: String(body.status ?? "confirmed"),
        };
      }
      const perJobIssues: Record<string, unknown> = {};
      for (const val of Object.values(issueDecisions)) {
        perJobIssues[val.issue_id] = val;
      }
      return json({ issues: perJobIssues, packages: [] });
    }

    const jobMatch = pathname.match(/^\/api\/jobs\/([^/]+)(\/structured-ingest)?$/);
    if (jobMatch) {
      const jobId = jobMatch[1];
      if (jobMatch[2]) {
        return json({ status: "done", review_item_count: 0, review_items: [] });
      }
      const rec = records.find((r) => r.job_id === jobId) ?? records[0];
      return json({
        job_id: jobId,
        filename: rec.filename,
        status: "review_required",
        quality_status: "review_required",
        report_year: rec.fiscal_year,
        report_kind: rec.report_kind,
        organization_name: rec.organization_name,
        stage_progress: { phase: "quality_gate", percent: 100 },
        result: {
          rule_findings: [
            {
              id: "FIN-1",
              rule_id: "GBC-BUD-014",
              severity: "high",
              title: "预算分项合计与公开总额不一致",
              message: "基本支出与项目支出合计差异 12.00 万元。",
              evidence: [{ page: 2, bbox: [100, 200, 400, 260], text: "基本支出 120.00 万元" }],
              location: { page: 2 },
            },
          ],
          meta: { pages: 8 },
        },
      });
    }

    if (pathname.startsWith("/api/files/")) {
      return route.fulfill({
        status: 200,
        contentType: "image/png",
        body: Buffer.from(PNG_1X1_BASE64, "base64"),
      });
    }

    if (pathname === "/api/reports/download") {
      const jobId = url.searchParams.get("job_id") ?? "";
      const format = url.searchParams.get("format") ?? "";
      const analysisRevision = url.searchParams.get("analysis_revision");
      const versionTag = url.searchParams.get("version_tag");
      singleDownloads.push({ jobId, format, analysisRevision, versionTag });
      const rec = records.find((r) => r.job_id === jobId);
      const basePrefix = rec
        ? `${rec.organization_name}_${rec.fiscal_year ?? ""}年度${rec.report_kind === "final" ? "决算" : "预算"}`
        : jobId;
      const taggedPrefix = versionTag ? `${basePrefix}_${versionTag}` : basePrefix;
      const outName = `${taggedPrefix}.zip`;
      const zipBuf = buildMinimalZipBuffer([
        { name: `${taggedPrefix}公开检查报告.xlsx`, content: "PK-XLSX-MOCK" },
        { name: `${taggedPrefix}_红框定位.pdf`, content: "%PDF-1.4\n%%EOF\n" },
      ]);
      return route.fulfill({
        status: 200,
        contentType: "application/zip",
        headers: {
          "content-disposition": `attachment; filename="report.zip"; filename*=UTF-8''${encodeURIComponent(outName)}`,
        },
        body: zipBuf,
      });
    }

    if (pathname === "/api/reports/material-versions/download") {
      const slotId = url.searchParams.get("slot_id") ?? "";
      materialVersionsDownloads.push(slotId);
      const zipBuf = buildMinimalZipBuffer([
        { name: "V1_20250310/测试_V1_20250310公开检查报告.xlsx", content: "V1-XLSX" },
        { name: "V1_20250310/测试_V1_20250310_红框定位.pdf", content: "%PDF-1.4-V1" },
        { name: "V2_20250325/测试_V2_20250325公开检查报告.xlsx", content: "V2-XLSX" },
        { name: "V2_20250325/测试_V2_20250325_红框定位.pdf", content: "%PDF-1.4-V2" },
      ]);
      const outName = "复核报告_历次版本.zip";
      return route.fulfill({
        status: 200,
        contentType: "application/zip",
        headers: {
          "content-disposition": `attachment; filename="versions.zip"; filename*=UTF-8''${encodeURIComponent(outName)}`,
          "x-exported-count": "2",
        },
        body: zipBuf,
      });
    }

    if (pathname === "/api/reports/batch-export/preview" && method === "POST") {
      const payload = (req.postDataJSON() ?? {}) as BatchExportPayload;
      const scopeRecords = filterRecords(records, {
        org: payload.org_id ?? "",
        includeDescendants: payload.include_descendants ?? true,
        managementScope: payload.management_scope ?? "all",
        managementRegion: payload.management_region ?? "",
        reportCategory: payload.report_category ?? "all",
        year: "",
        kind: "all",
        keyword: "",
        review: "all",
      });
      const availableYears = [
        ...new Set(
          scopeRecords.flatMap((rec) => {
            const ry = toReportingYear(rec.fiscal_year, rec.report_kind);
            return ry !== null ? [ry] : [];
          }),
        ),
      ].sort((a, b) => b - a);
      const completedYears = [
        ...new Set(
          scopeRecords
            .filter((rec) => rec.review_status === "completed")
            .flatMap((rec) => {
              const ry = toReportingYear(rec.fiscal_year, rec.report_kind);
              return ry !== null ? [ry] : [];
            }),
        ),
      ].sort((a, b) => b - a);
      const allFiltered = filterRecords(records, {
        org: payload.org_id ?? "",
        includeDescendants: payload.include_descendants ?? true,
        managementScope: payload.management_scope ?? "all",
        managementRegion: payload.management_region ?? "",
        reportCategory: payload.report_category ?? "all",
        year: payload.year ?? "",
        kind: payload.kind ?? "all",
        keyword: payload.keyword ?? "",
        review: "all",
      });
      const matched = allFiltered.filter((rec) => rec.review_status === "completed");
      const orgCount = new Set(matched.map((rec) => rec.organization_id)).size;
      return json({
        ok: true,
        total_completed: matched.length,
        excluded_uncompleted: allFiltered.length - matched.length,
        org_count: orgCount,
        available_years: availableYears,
        completed_years: completedYears,
        items: matched.map((rec) => ({
          slot_id: rec.slot_id,
          job_id: rec.job_id,
          organization_id: rec.organization_id,
          organization_name: rec.organization_name,
          department_name: rec.department_name ?? rec.organization_name,
          fiscal_year: rec.fiscal_year,
          reporting_year: toReportingYear(rec.fiscal_year, rec.report_kind),
          report_kind: rec.report_kind,
          material_scope: rec.material_scope,
          filename: rec.filename,
          version_number: rec.version_count ?? 1,
          confirmed_count: rec.confirmed_count,
          reviewed_at: "2026-10-20T09:00:00Z",
        })),
      });
    }

    if (pathname === "/api/reports/batch-export" && method === "POST") {
      const payload = (req.postDataJSON() ?? {}) as BatchExportPayload;
      batchExports.push(payload);

      if (forceBatch500) {
        return json({ detail: "export_failed" }, 500);
      }

      const matched = filterRecords(records, {
        org: payload.org_id ?? "",
        includeDescendants: payload.include_descendants ?? true,
        managementScope: payload.management_scope ?? "all",
        managementRegion: payload.management_region ?? "",
        reportCategory: payload.report_category ?? "all",
        year: payload.year ?? "",
        kind: payload.kind ?? "all",
        keyword: payload.keyword ?? "",
        review: "completed",
      });

      if (matched.length === 0) {
        return json(
          {
            error: "no_completed_reports",
            detail: "当前所选范围及筛选条件下暂无已完成人工复核的可导出材料",
            message: "当前所选范围及筛选条件下暂无已完成人工复核的可导出材料",
          },
          404,
        );
      }

      const zipEntries = matched.flatMap((rec) => {
        const prefix = `${rec.organization_name}_${rec.fiscal_year ?? ""}年度${rec.report_kind === "final" ? "决算" : "预算"}`;
        const folder =
          rec.material_scope === "unit_self"
            ? `普陀区/${rec.department_name ?? rec.organization_name}/${rec.organization_name}`
            : `普陀区/${rec.organization_name}`;
        return [
          { name: `${folder}/${prefix}公开检查报告.xlsx`, content: "XLSX" },
          { name: `${folder}/${prefix}_红框定位.pdf`, content: "%PDF-1.4" },
        ];
      });
      const outName = "已复核报告批量导出.zip";
      return route.fulfill({
        status: 200,
        contentType: "application/zip",
        headers: {
          "content-disposition": `attachment; filename="batch.zip"; filename*=UTF-8''${encodeURIComponent(outName)}`,
          "x-exported-count": String(matched.length),
        },
        body: buildMinimalZipBuffer(zipEntries),
      });
    }

    return json({});
  });

  return {
    singleDownloads,
    batchExports,
    materialVersionsDownloads,
    pageErrors,
    records,
    setForceBatch500: (value: boolean) => {
      forceBatch500 = value;
    },
  };
}

async function confirmBatchExportModal(page: Page): Promise<void> {
  const modal = page.getByTestId("gbc-batch-export-modal");
  await expect(modal).toBeVisible();
  const confirmBtn = page.getByTestId("gbc-batch-export-confirm");
  await expect(confirmBtn).toBeEnabled();
  await confirmBtn.click();
}

async function assertNoForbiddenUiSurface(page: Page): Promise<void> {
  const bodyText = await page.locator("body").innerText();
  for (const text of FORBIDDEN_COPY) {
    expect(bodyText).not.toContain(text);
  }
  for (const testId of FORBIDDEN_EXACT_TESTIDS) {
    await expect(page.getByTestId(testId)).toHaveCount(0);
  }
  await expect(page.locator('[data-testid^="material-report-row-export-xlsx-"]')).toHaveCount(0);
  await expect(page.locator('[data-testid^="material-report-row-export-clean-pdf-"]')).toHaveCount(0);
}

async function assertValidZipDownload(download: Download): Promise<void> {
  expect(download.suggestedFilename().toLowerCase()).toMatch(/\.zip$/);
  expect(download.suggestedFilename()).not.toContain("清爽红框定位版");
  const filePath = await download.path();
  expect(filePath).toBeTruthy();
  const bytes = fs.readFileSync(filePath as string);
  expect(bytes.length).toBeGreaterThan(22);
  expect(bytes.subarray(0, 4).equals(Buffer.from([0x50, 0x4b, 0x03, 0x04]))).toBe(true);
}

// =============================================================================
// Tier 1 — Feature Coverage (Happy Paths for F5–F9)
// =============================================================================

test("仅筛选类型待确认时，预览和下载保留全部年度", async ({ page }) => {
  const harness = await installExportMocks(page);
  harness.records.push({
    ...harness.records[0], item_id: "slot:unknown-kind", slot_id: "unknown-kind", job_id: "unknown-kind",
    fiscal_year: null, report_kind: "unknown", filename: "类型待确认.pdf",
  });
  const previewYears: string[] = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/batch-export/preview")) previewYears.push(request.postDataJSON().year);
  });
  await page.goto("/reports");
  await expect(page.getByTestId("gbc-reports-directory-year").locator('option[value="unknown"]')).toHaveCount(1);
  await page.getByTestId("gbc-reports-directory-kind").selectOption("unknown");
  await expect(page.getByTestId("gbc-reports-directory-kind")).toHaveValue("unknown");
  await page.getByTestId("gbc-reports-region-export-zip").click();
  await expect(page.getByTestId("gbc-batch-export-year")).toHaveValue("");
  await expect(page.getByTestId("gbc-batch-export-kind-unknown")).toHaveAttribute("aria-checked", "true");
  const download = page.waitForEvent("download");
  await confirmBatchExportModal(page);
  await assertValidZipDownload(await download);
  expect([...new Set(previewYears)]).toEqual([""]);
  expect(harness.batchExports).toHaveLength(1);
  expect(harness.batchExports[0]).toMatchObject({ year: "", kind: "unknown" });
});

test("地域目录批量导出保留年度和类型待确认筛选", async ({ page }) => {
  const harness = await installExportMocks(page);
  harness.records.push({
    ...harness.records[0],
    item_id: "slot:unknown-year-kind",
    slot_id: "unknown-year-kind",
    job_id: "unknown-year-kind",
    fiscal_year: null,
    report_kind: "unknown",
    filename: "年度与类型待确认.pdf",
  });
  await page.goto("/reports");
  await page.getByTestId("gbc-reports-directory-year").selectOption("unknown");
  await page.getByTestId("gbc-reports-directory-kind").selectOption("unknown");
  const previewRequest = page.waitForRequest((request) =>
    request.url().endsWith("/api/reports/batch-export/preview") && request.method() === "POST",
  );
  await page.getByTestId("gbc-reports-region-export-zip").click();
  expect((await previewRequest).postDataJSON()).toMatchObject({ year: "unknown", kind: "unknown" });
  await expect(page.getByTestId("gbc-batch-export-year")).toHaveValue("unknown");
  await expect(page.getByTestId("gbc-batch-export-kind-unknown")).toHaveAttribute("aria-checked", "true");
  const download = page.waitForEvent("download");
  await confirmBatchExportModal(page);
  await assertValidZipDownload(await download);
  expect(harness.batchExports).toHaveLength(1);
  expect(harness.batchExports[0]).toMatchObject({ year: "unknown", kind: "unknown" });
});

test("全部年度下导出决算不受其他年度预算影响", async ({ page }) => {
  const harness = await installExportMocks(page);
  for (const record of harness.records) {
    record.fiscal_year = record.report_kind === "budget" ? 2026 : 2023;
  }
  const city = harness.records.find((record) => record.organization_id === "city-dept")!;
  harness.records.push({
    ...city, slot_id: "city-new-budget", item_id: "slot:city-new-budget", job_id: "city-new-budget",
    report_kind: "budget", fiscal_year: 2026, filename: "市级部门2026年度预算.pdf",
  });
  const previews: BatchExportPayload[] = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/batch-export/preview")) previews.push(request.postDataJSON());
  });
  await page.goto("/reports");
  const years = page.getByTestId("gbc-reports-directory-year");
  await expect(years.locator('option[value="2024"]')).toHaveCount(1);
  await expect(years.locator('option[value="2026"]')).toHaveCount(1);
  await page.getByTestId("gbc-reports-directory-kind").selectOption("final");
  await page.getByTestId("gbc-reports-region-export-zip").click();
  const download = page.waitForEvent("download");
  await confirmBatchExportModal(page);
  await assertValidZipDownload(await download);
  expect(previews.length).toBeGreaterThan(0);
  expect([...previews, ...harness.batchExports].every((request) => request.year === "" && request.kind === "final")).toBe(true);
  expect(harness.batchExports).toHaveLength(1);
});

test.describe("Tier 1: Feature Coverage", () => {
  test("复核完成弹窗仅保留一键打包下载(.zip)并统一“红框定位”文案", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/review?job=job-pt-dept-25f-pending");
    await expect(page.getByTestId("gbc-review-issue-confirm-FIN-1")).toBeVisible();
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();

    await expect(page.getByTestId("gbc-review-complete-dialog")).toBeVisible();
    await page.getByTestId("gbc-review-complete-and-stay").click();

    const exportPanel = page.getByTestId("gbc-complete-export-panel");
    await expect(exportPanel).toBeVisible();
    await expect(exportPanel).toContainText("红框定位");
    await expect(page.getByTestId("gbc-complete-export-zip")).toBeVisible();
    await assertNoForbiddenUiSurface(page);

    const downloadPromise = page.waitForEvent("download");
    await page.getByTestId("gbc-complete-export-zip").click();
    const download = await downloadPromise;
    await assertValidZipDownload(download);

    expect(harness.singleDownloads).toHaveLength(1);
    expect(harness.singleDownloads[0].jobId).toBe("job-pt-dept-25f-pending");
    expect(["zip", "bundle"]).toContain(harness.singleDownloads[0].format);
    expect(harness.pageErrors).toEqual([]);
  });

  test("复核工作台状态条与更多菜单仅提供单个 .zip 打包下载且保留内部留档导出", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/review?job=job-pt-dept-26b");
    await expect(page.getByTestId("gbc-review-completed-summary")).toBeVisible();
    await expect(page.getByTestId("gbc-workbench-export-zip")).toBeVisible();
    await assertNoForbiddenUiSurface(page);

    const stripDownloadPromise = page.waitForEvent("download");
    await page.getByTestId("gbc-workbench-export-zip").click();
    await assertValidZipDownload(await stripDownloadPromise);

    await page.getByTestId("gbc-review-tab-more").click();
    await expect(page.getByTestId("gbc-review-export-zip")).toBeVisible();
    await expect(page.getByTestId("gbc-review-export-zip")).toContainText("红框定位");
    await expect(page.getByTestId("gbc-review-export")).toBeVisible();
    await assertNoForbiddenUiSurface(page);

    const menuDownloadPromise = page.waitForEvent("download");
    await page.getByTestId("gbc-review-export-zip").click();
    await assertValidZipDownload(await menuDownloadPromise);

    expect(harness.singleDownloads).toHaveLength(2);
    expect(harness.singleDownloads.every((item) => item.jobId === "job-pt-dept-26b")).toBe(true);
    expect(harness.pageErrors).toEqual([]);
  });

  test("复核清单与预览抽屉在已完成材料上提供一键打包下载", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/review");
    await expect(page.getByTestId("gbc-review-list-table")).toBeVisible();
    await page.getByTestId("gbc-review-list-status-all").click();

    await expect(page.getByTestId("gbc-review-list-export-job-pt-dept-26b")).toBeVisible();
    await expect(page.getByTestId("gbc-review-list-export-job-pt-dept-25f-pending")).toHaveCount(0);
    await expect(page.getByTestId("gbc-review-list-export-job-pt-unit-26b-inprog")).toHaveCount(0);
    await expect(page.getByTestId("gbc-review-list-export-job-ja-dept-26b-inv")).toHaveCount(0);
    await assertNoForbiddenUiSurface(page);

    const listDownloadPromise = page.waitForEvent("download");
    await page.getByTestId("gbc-review-list-export-job-pt-dept-26b").click();
    await assertValidZipDownload(await listDownloadPromise);
    await expect(page.getByTestId("gbc-review-preview-drawer")).toHaveCount(0);

    await page.getByTestId("gbc-review-list-row-job-pt-dept-26b").click();
    const drawer = page.getByTestId("gbc-review-preview-drawer");
    await expect(drawer).toBeVisible();
    await expect(drawer).toContainText("红框定位");
    await expect(page.getByTestId("gbc-review-preview-export-zip")).toBeVisible();
    await assertNoForbiddenUiSurface(page);

    const drawerDownloadPromise = page.waitForEvent("download");
    await page.getByTestId("gbc-review-preview-export-zip").click();
    await assertValidZipDownload(await drawerDownloadPromise);

    expect(harness.singleDownloads).toHaveLength(2);
    expect(harness.pageErrors).toEqual([]);
  });

  test("材料卡片与表格行统一使用单份 .zip 导出并清理旧双按钮与文案", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports/pt-dept");
    const completedCard = page.getByTestId("material-report-slot-pt-dept-26b");
    await expect(completedCard).toBeVisible();
    await expect(completedCard.getByTestId("material-report-export-zip")).toBeVisible();
    await expect(completedCard).toContainText("红框定位");

    const pendingCard = page.getByTestId("material-report-slot-pt-dept-25f-pending");
    await expect(pendingCard).toBeVisible();
    await expect(pendingCard.getByTestId("material-report-export-zip")).toHaveCount(0);
    await assertNoForbiddenUiSurface(page);

    const cardDownloadPromise = page.waitForEvent("download");
    await completedCard.getByTestId("material-report-export-zip").click();
    await assertValidZipDownload(await cardDownloadPromise);

    await page.goto("/reports/district-pt");
    const rowZipBtn = page.getByTestId("material-report-row-export-zip-slot:slot-pt-dept-26b");
    await expect(rowZipBtn).toBeVisible();
    await expect(
      page.getByTestId("material-report-row-export-zip-slot:slot-pt-dept-25f-pending"),
    ).toHaveCount(0);
    await assertNoForbiddenUiSurface(page);

    const tableDownloadPromise = page.waitForEvent("download");
    await rowZipBtn.click();
    await assertValidZipDownload(await tableDownloadPromise);

    expect(harness.singleDownloads).toHaveLength(2);
    expect(harness.pageErrors).toEqual([]);
  });

  test("部门报告目录页支持年度与类型筛选及区级/部门浅层级批量导出", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports");
    await expect(page.getByTestId("gbc-reports-directory-year")).toBeVisible();
    await expect(page.getByTestId("gbc-reports-directory-kind")).toBeVisible();

    const cityDeptExport = page.getByTestId("gbc-reports-org-export-city-dept");
    await expect(cityDeptExport).toBeVisible();
    const tagName = await cityDeptExport.evaluate((el) => el.tagName);
    expect(tagName).not.toBe("BUTTON");

    const cityDownloadPromise = page.waitForEvent("download");
    await cityDeptExport.click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await cityDownloadPromise);
    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "department",
      org_id: "city-dept",
      year: "2026",
    });

    await page.getByTestId("gbc-reports-management-district").click();
    await expect(page.getByTestId("gbc-reports-district-picker")).toBeVisible();
    await expect(page.getByTestId("gbc-reports-directory-year")).toBeVisible();
    await expect(page.getByTestId("gbc-reports-directory-kind")).toBeVisible();
    await expect(page.getByTestId("gbc-reports-district-export-district-pt")).toBeVisible();

    const districtPickerDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-district-export-district-pt").click();
    await expect(page.getByTestId("gbc-batch-export-all-depts")).toBeChecked();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await districtPickerDl);
    expect(harness.batchExports[1]).toMatchObject({
      scope_type: "region",
      org_id: "district-pt",
      include_descendants: true,
    });

    await page.getByTestId("gbc-reports-district-district-pt").click();
    await expect(page.getByTestId("gbc-reports-region-export-zip")).toBeVisible();
    await expect(page.getByTestId("gbc-reports-org-export-pt-dept")).toBeVisible();

    const regionToolbarDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-region-export-zip").click();
    await expect(page.getByTestId("gbc-batch-export-all-depts")).toBeChecked();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await regionToolbarDl);
    expect(harness.batchExports[2]).toMatchObject({
      scope_type: "region",
      org_id: "district-pt",
      include_descendants: true,
    });
    expect(harness.pageErrors).toEqual([]);
  });

  test("目录列表视图（list）支持部门批量导出且保持目录按钮不变式", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports");
    await expect(page.getByTestId("gbc-reports-view-list")).toBeVisible();
    await page.getByTestId("gbc-reports-view-list").click();
    await expect(page.getByTestId("gbc-reports-directory-grid")).toHaveAttribute(
      "data-view",
      "list",
    );

    const cityListExport = page.getByTestId("gbc-reports-org-export-city-dept");
    await expect(cityListExport).toBeVisible();
    const cityTag = await cityListExport.evaluate((el) => el.tagName);
    expect(cityTag).not.toBe("BUTTON");

    const cityDl = page.waitForEvent("download");
    await cityListExport.click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await cityDl);
    await expect(page).toHaveURL(/\/reports$/);
    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "department",
      org_id: "city-dept",
      management_scope: "city",
    });

    await page.getByTestId("gbc-reports-management-district").click();
    await page.getByTestId("gbc-reports-district-district-pt").click();
    await expect(page.getByTestId("gbc-reports-directory-grid")).toHaveAttribute(
      "data-view",
      "list",
    );

    const ptListExport = page.getByTestId("gbc-reports-org-export-pt-dept");
    await expect(ptListExport).toBeVisible();
    const ptTag = await ptListExport.evaluate((el) => el.tagName);
    expect(ptTag).not.toBe("BUTTON");

    const ptDl = page.waitForEvent("download");
    await ptListExport.click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await ptDl);
    expect(harness.batchExports[1]).toMatchObject({
      scope_type: "department",
      org_id: "pt-dept",
      management_scope: "district",
      management_region: "district-pt",
    });
    expect(harness.pageErrors).toEqual([]);
  });

  test("部门与单位详情页顶部提供本部门/含下属单位/本单位/本区域批量导出", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports/pt-dept");
    await expect(page.getByTestId("gbc-reports-dept-export-self")).toBeVisible();
    await expect(page.getByTestId("gbc-reports-dept-export-all")).toBeVisible();

    const selfDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-dept-export-self").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await selfDl);
    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "department",
      org_id: "pt-dept",
      include_descendants: false,
      report_category: "department",
    });

    const allDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-dept-export-all").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await allDl);
    expect(harness.batchExports[1]).toMatchObject({
      scope_type: "department",
      org_id: "pt-dept",
      include_descendants: true,
      report_category: "all",
    });

    await page.goto("/reports/pt-unit");
    await expect(page.getByTestId("gbc-reports-unit-export")).toBeVisible();
    const unitDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-unit-export").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await unitDl);
    expect(harness.batchExports[2]).toMatchObject({
      scope_type: "unit",
      org_id: "pt-unit",
      include_descendants: false,
    });

    await page.goto("/reports/district-pt");
    await expect(page.getByTestId("gbc-reports-region-detail-export")).toBeVisible();
    const regionDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-region-detail-export").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await regionDl);
    expect(harness.batchExports[3]).toMatchObject({
      scope_type: "region",
      org_id: "district-pt",
      include_descendants: true,
    });
    expect(harness.pageErrors).toEqual([]);
  });
});

// =============================================================================
// Tier 2 — Boundary & Corner Cases
// =============================================================================

test.describe("Tier 2: Boundary & Corner Cases", () => {
  test("无已完成人工复核材料时确认弹窗阻断下载且绝不下载空包", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);
    let downloadCount = 0;
    page.on("download", () => {
      downloadCount += 1;
    });

    await page.goto("/reports");
    await page.getByTestId("gbc-reports-management-district").click();
    await expect(page.getByTestId("gbc-reports-district-export-district-ja")).toBeVisible();

    await page.getByTestId("gbc-reports-district-export-district-ja").click();
    const modal = page.getByTestId("gbc-batch-export-modal");
    await expect(modal).toBeVisible();
    await expect(page.getByTestId("gbc-batch-export-preview")).toContainText("暂无已完成人工复核");
    await expect(page.getByTestId("gbc-batch-export-confirm")).toBeDisabled();
    expect(downloadCount).toBe(0);
    expect(harness.batchExports).toHaveLength(0);
    await page.getByTestId("gbc-batch-export-close").click();
    await expect(modal).toHaveCount(0);
    expect(harness.pageErrors).toEqual([]);
  });

  test("详情页筛选条件下无已完成复核材料时确认弹窗显示明确提示并阻止下载", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);
    let downloadCount = 0;
    page.on("download", () => {
      downloadCount += 1;
    });

    await page.goto("/reports/pt-dept");
    await expect(page.getByTestId("gbc-reports-card-kind")).toBeVisible();
    await page.getByTestId("gbc-reports-card-kind").selectOption("final");
    await page.getByTestId("gbc-reports-dept-export-self").click();

    await expect(page.getByTestId("gbc-batch-export-modal")).toBeVisible();
    await expect(page.getByTestId("gbc-batch-export-preview")).toContainText("暂无已完成人工复核");
    await expect(page.getByTestId("gbc-batch-export-confirm")).toBeDisabled();
    expect(downloadCount).toBe(0);
    expect(harness.batchExports).toHaveLength(0);
    expect(harness.pageErrors).toEqual([]);
  });

  test("复核未完成各状态（待复核/复核中/需重新复核/等待分析）均不展示单份导出入口", async ({ page }) => {
    test.setTimeout(60_000);
    await installExportMocks(page);

    await page.goto("/review");
    await expect(page.getByTestId("gbc-review-list-table")).toBeVisible();

    for (const status of ["pending", "in_progress", "invalidated", "waiting_analysis"] as const) {
      await page.getByTestId(`gbc-review-list-status-${status}`).click();
      await expect(page.locator('[data-testid^="gbc-review-list-export-"]')).toHaveCount(0);
    }

    await page.getByTestId("gbc-review-list-status-completed").click();
    await expect(page.locator('[data-testid^="gbc-review-list-export-"]')).toHaveCount(3);
  });

  test("详情页 2026 年度卡片联动 gbc-reports-card-kind 传递正确年度与类型", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports/pt-dept");
    await expect(page.getByTestId("gbc-reports-year-tab-2026")).toHaveAttribute("aria-selected", "true");
    await page.getByTestId("gbc-reports-card-kind").selectOption("final");

    const dl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-dept-export-all").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await dl);

    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "department",
      org_id: "pt-dept",
      include_descendants: true,
      year: "2026",
      kind: "final",
    });
  });

  test("批量导出服务端返回 500 时确认弹窗内给出错误提示且无未捕获异常", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page, { forceBatch500: true });
    let downloadCount = 0;
    page.on("download", () => {
      downloadCount += 1;
    });

    await page.goto("/reports/pt-dept");
    await expect(page.getByTestId("gbc-reports-dept-export-all")).toBeVisible();
    await page.getByTestId("gbc-reports-dept-export-all").click();
    await confirmBatchExportModal(page);

    await expect(page.getByTestId("gbc-batch-export-error")).toBeVisible();
    expect(downloadCount).toBe(0);
    expect(harness.pageErrors).toEqual([]);
  });
});

// =============================================================================
// Tier 3 — Cross-Feature Combinations
// =============================================================================

test.describe("Tier 3: Cross-Feature Combinations", () => {
  test("目录页 年度 × 预算/决算类型 × 市/区管理范围 组合联动批量导出", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports");
    await page.getByTestId("gbc-reports-directory-year").selectOption("2026");
    await page.getByTestId("gbc-reports-directory-kind").selectOption("final");

    const cityDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-org-export-city-dept").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await cityDl);
    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "department",
      org_id: "city-dept",
      management_scope: "city",
      year: "2026",
      kind: "final",
    });

    await page.getByTestId("gbc-reports-management-district").click();
    await page.getByTestId("gbc-reports-district-district-pt").click();
    await page.getByTestId("gbc-reports-directory-year").selectOption("2026");
    await page.getByTestId("gbc-reports-directory-kind").selectOption("budget");

    const ptDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-region-export-zip").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await ptDl);
    expect(harness.batchExports[1]).toMatchObject({
      scope_type: "region",
      org_id: "district-pt",
      management_scope: "district",
      management_region: "district-pt",
      year: "2026",
      kind: "budget",
    });
  });

  test("区域详情页表格视图 年度 × 类型 × 关键词 组合筛选后触发批量导出", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports/district-pt");
    await page.getByTestId("gbc-reports-year").selectOption("2026");
    await page.getByTestId("gbc-reports-kind-budget").click();
    await page.getByLabel("搜索报告").fill("财政局");

    const dl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-region-detail-export").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await dl);
    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "region",
      org_id: "district-pt",
      include_descendants: true,
      year: "2026",
      kind: "budget",
      keyword: "财政局",
    });
  });

  test("全系统五大界面巡检：零旧版“清爽红框定位版/导出定位原件”文案及旧双按钮 testid", async ({ page }) => {
    test.setTimeout(60_000);
    await installExportMocks(page);

    for (const url of [
      "/review?job=job-pt-dept-26b",
      "/review",
      "/reports",
      "/reports/pt-dept",
      "/reports/district-pt",
    ]) {
      await page.goto(url);
      await page.waitForLoadState("domcontentloaded");
      await assertNoForbiddenUiSurface(page);
    }
  });
});

// =============================================================================
// Tier 4 — Real-World Application Scenarios
// =============================================================================

test.describe("Tier 4: Real-World Application Scenarios", () => {
  test("真实端到端业务流：复核确认并完成 -> 弹窗下载 -> 工作台下载 -> 清单/抽屉下载 -> 目录批量导出", async ({
    page,
  }) => {
    test.setTimeout(90_000);
    const harness = await installExportMocks(page);

    // 1. Complete a pending review in workbench
    await page.goto("/review?job=job-pt-dept-25f-pending");
    await page.getByTestId("gbc-review-issue-confirm-FIN-1").click();
    await expect(page.getByTestId("gbc-review-complete-dialog")).toBeVisible();
    await page.getByTestId("gbc-review-complete-and-stay").click();
    await expect(page.getByTestId("gbc-complete-export-zip")).toBeVisible();

    const dialogDl = page.waitForEvent("download");
    await page.getByTestId("gbc-complete-export-zip").click();
    await assertValidZipDownload(await dialogDl);

    await page.getByRole("button", { name: "关闭弹窗" }).click();
    await expect(page.getByTestId("gbc-workbench-export-zip")).toBeVisible();

    const stripDl = page.waitForEvent("download");
    await page.getByTestId("gbc-workbench-export-zip").click();
    await assertValidZipDownload(await stripDl);

    // 2. Review list + preview drawer download for newly completed item
    await page.goto("/review");
    await page.getByTestId("gbc-review-list-status-completed").click();
    await expect(page.getByTestId("gbc-review-list-export-job-pt-dept-25f-pending")).toBeVisible();
    await page.getByTestId("gbc-review-list-row-job-pt-dept-25f-pending").click();
    await expect(page.getByTestId("gbc-review-preview-export-zip")).toBeVisible();

    const drawerDl = page.waitForEvent("download");
    await page.getByTestId("gbc-review-preview-export-zip").click();
    await assertValidZipDownload(await drawerDl);

    // 3. Directory batch export now includes newly completed 2025 final report
    await page.goto("/reports");
    await page.getByTestId("gbc-reports-management-district").click();
    await page.getByTestId("gbc-reports-district-district-pt").click();
    await page.getByTestId("gbc-reports-directory-year").selectOption("2026");
    await page.getByTestId("gbc-reports-directory-kind").selectOption("final");

    const batchDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-org-export-pt-dept").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await batchDl);

    expect(harness.singleDownloads).toHaveLength(3);
    expect(harness.batchExports).toHaveLength(1);
    expect(harness.pageErrors).toEqual([]);
  });

  test("真实多层级巡检流：区级汇总导出 -> 部门本级与下属单位导出 -> 单单位导出 -> 空筛选拦截", async ({
    page,
  }) => {
    test.setTimeout(90_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports");
    await page.getByTestId("gbc-reports-management-district").click();
    await page.getByTestId("gbc-reports-district-district-pt").click();

    // Enter district department detail
    await page.getByTestId("gbc-reports-org-pt-dept").click();
    await expect(page).toHaveURL(/\/reports\/pt-dept$/);
    await expect(page.getByTestId("gbc-reports-dept-export-self")).toBeVisible();

    const deptAllDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-dept-export-all").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await deptAllDl);

    // Navigate to subordinate unit tab and into unit detail
    await page.getByTestId("gbc-reports-tab-units").click();
    await expect(page).toHaveURL(/\/reports\/pt-dept\?tab=units$/);
    await page.getByTestId("gbc-reports-org-pt-unit").click();
    await expect(page).toHaveURL(/\/reports\/pt-unit$/);

    const unitDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-unit-export").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await unitDl);

    // Switch to budget on unit (only in_progress exists) -> preview shows empty notice & blocks download
    await page.getByTestId("gbc-reports-card-kind").selectOption("budget");
    await page.getByTestId("gbc-reports-unit-export").click();
    await expect(page.getByTestId("gbc-batch-export-modal")).toBeVisible();
    await expect(page.getByTestId("gbc-batch-export-preview")).toContainText("暂无已完成人工复核");
    await expect(page.getByTestId("gbc-batch-export-confirm")).toBeDisabled();
    expect(harness.pageErrors).toEqual([]);
  });

  test("真实市级部门巡检流：市级目录筛选 -> 部门批量导出 -> 单份卡片导出 -> 更多菜单留档保留", async ({
    page,
  }) => {
    test.setTimeout(90_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports");
    await page.getByTestId("gbc-reports-directory-year").selectOption("2026");
    await page.getByTestId("gbc-reports-directory-kind").selectOption("final");

    const cityBatchDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-org-export-city-dept").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await cityBatchDl);
    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "department",
      org_id: "city-dept",
      management_scope: "city",
      year: "2026",
      kind: "final",
    });

    await page.getByTestId("gbc-reports-org-city-dept").click();
    await expect(page).toHaveURL(/\/reports\/city-dept$/);
    const card = page.getByTestId("material-report-slot-city-dept-25f");
    await expect(card.getByTestId("material-report-export-zip")).toBeVisible();
    await assertNoForbiddenUiSurface(page);

    const cardDl = page.waitForEvent("download");
    await card.getByTestId("material-report-export-zip").click();
    await assertValidZipDownload(await cardDl);

    await page.goto("/review?job=job-city-dept-25f");
    await page.getByTestId("gbc-review-tab-more").click();
    await expect(page.getByTestId("gbc-review-export-zip")).toBeVisible();
    await expect(page.getByTestId("gbc-review-export")).toBeVisible();
    await assertNoForbiddenUiSurface(page);

    expect(harness.pageErrors).toEqual([]);
  });
});

// =============================================================================
// Tier 5 — Adversarial Hardening & Edge Scenarios
// =============================================================================

test.describe("Tier 5: Adversarial Hardening & Edge Scenarios", () => {
  test("部门详情页下属单位页签导出联动当前年度与预算/决算筛选", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    await page.goto("/reports/pt-dept?tab=units");
    await expect(page.getByTestId("gbc-reports-year")).toBeVisible();
    await page.getByTestId("gbc-reports-year").selectOption("2026");
    await page.getByTestId("gbc-reports-kind-final").click();

    const unitDl = page.waitForEvent("download");
    await page.getByTestId("gbc-reports-org-export-pt-unit").click();
    await confirmBatchExportModal(page);
    await assertValidZipDownload(await unitDl);

    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "unit",
      org_id: "pt-unit",
      include_descendants: false,
      year: "2026",
      kind: "final",
    });
    expect(harness.pageErrors).toEqual([]);
  });

  test("工作台导出失败横幅可手动关闭，且重试成功时自动清除", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);
    let failNextDownload = true;

    await page.route("**/api/reports/download*", async (route) => {
      if (failNextDownload) {
        failNextDownload = false;
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ detail: "模拟导出服务暂不可用" }),
        });
        return;
      }
      await route.fallback();
    });

    await page.goto("/review?job=job-pt-dept-26b");
    await expect(page.getByTestId("gbc-workbench-export-zip")).toBeVisible();

    // 1. 首次导出失败弹出横幅，支持手动关闭
    await page.getByTestId("gbc-workbench-export-zip").click();
    const notice = page.getByTestId("gbc-review-action-notice");
    await expect(notice).toBeVisible();
    await expect(notice).toContainText("模拟导出服务暂不可用");
    await page.getByTestId("gbc-review-action-notice-close").click();
    await expect(notice).toHaveCount(0);

    // 2. 再次失败后直接点击重试，成功后旧横幅自动清除
    failNextDownload = true;
    await page.getByTestId("gbc-workbench-export-zip").click();
    await expect(notice).toBeVisible();

    const dlPromise = page.waitForEvent("download");
    await page.getByTestId("gbc-workbench-export-zip").click();
    await assertValidZipDownload(await dlPromise);
    await expect(notice).toHaveCount(0);
    expect(harness.pageErrors).toEqual([]);
  });

  test("复核预览抽屉：全部问题已表态但未完成仍显示进入复核，且切换/关闭抽屉隔离进行中导出", async ({
    page,
  }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);

    // 模拟 in_progress 材料的所有问题都已判定，但尚未点击完成复核
    await page.route("**/api/reviews/slot-pt-unit-26b-inprog/preview", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: true,
          data: {
            slot_id: "slot-pt-unit-26b-inprog",
            job_id: "job-pt-unit-26b-inprog",
            review_status: "in_progress",
            organization_name: "普陀区国库收付中心",
            fiscal_year: 2026,
            report_kind: "budget",
            filename: "普陀区国库收付中心2026年度单位预算.pdf",
            pages: 10,
            problem_pages: [2],
            pending_by_severity: {},
            total_findings: 1,
            decided_findings: 1,
            reference_count: 0,
            items: [
              {
                id: "ISS-1",
                num: 1,
                severity: "high",
                title: "已表态待完成条目",
                page: 2,
                status: "confirmed",
              },
            ],
          },
        }),
      });
    });

    await page.goto("/review");
    await page.getByTestId("gbc-review-list-status-in_progress").click();
    await page.getByTestId("gbc-review-list-row-job-pt-unit-26b-inprog").click();
    await expect(page.getByTestId("gbc-review-preview-drawer")).toBeVisible();
    await expect(page.getByTestId("gbc-review-preview-enter")).toHaveText("进入复核 →");
    await expect(page.getByTestId("gbc-review-preview-export-zip")).toHaveCount(0);
    await page.getByTestId("gbc-review-preview-close").click();

    // 切换抽屉并发竞态：进行中的导出请求在切换抽屉后才返回失败，不应污染新抽屉
    let resolveSlowRouteEntered!: () => void;
    const slowRouteEntered = new Promise<void>((resolve) => {
      resolveSlowRouteEntered = resolve;
    });
    const slowExportGate: { release: (() => void) | null } = { release: null };
    let interceptSlow = true;
    let downloadCount = 0;
    page.on("download", () => {
      downloadCount += 1;
    });
    await page.route("**/api/reports/download*", async (route) => {
      if (interceptSlow) {
        interceptSlow = false;
        await new Promise<void>((resolve) => {
          slowExportGate.release = resolve;
          resolveSlowRouteEntered();
        });
        try {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ detail: "旧抽屉过期导出失败" }),
          });
        } catch {
          // 若旧请求已被 AbortController 取消，忽略 fulfill 竞态异常
        }
        return;
      }
      await route.fallback();
    });

    await page.getByTestId("gbc-review-list-status-completed").click();
    await page.getByTestId("gbc-review-list-row-job-pt-dept-26b").click();
    await expect(page.getByTestId("gbc-review-preview-export-zip")).toBeVisible();
    await page.getByTestId("gbc-review-preview-export-zip").click();
    await expect(page.getByTestId("gbc-review-preview-export-zip")).toBeDisabled();
    await slowRouteEntered;

    // 在请求未完成时关闭并切换到另一条已完成记录
    await page.getByTestId("gbc-review-preview-close").click();
    await page.getByTestId("gbc-review-list-row-job-city-dept-25f").click();
    await expect(page.getByTestId("gbc-review-preview-export-zip")).toBeEnabled();

    // 释放旧请求并确认不会触发下载也不会在新抽屉展示旧错误
    slowExportGate.release?.();
    await page.waitForTimeout(200);
    await expect(page.getByTestId("gbc-review-preview-export-error")).toHaveCount(0);
    await expect(page.getByTestId("gbc-review-preview-export-zip")).toBeEnabled();
    expect(downloadCount).toBe(0);
    expect(harness.pageErrors).toEqual([]);
  });

  test("批量导出确认弹窗：取消全部部门后指定部门与下属开关、年度/类型切换及匹配明细预览联动导出", async ({
    page,
  }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);
    harness.records.push({
      item_id: "slot:slot-pt-dept-25b",
      slot_id: "slot-pt-dept-25b",
      job_id: "job-pt-dept-25b",
      organization_id: "pt-dept",
      organization_name: "普陀区财政局",
      department_name: "普陀区财政局",
      fiscal_year: 2025,
      report_kind: "budget",
      material_scope: "department_summary",
      filename: "普陀区财政局2025年度部门预算.pdf",
      review_status: "completed",
      confirmed_count: 1,
    });

    await page.goto("/reports");
    await page.getByTestId("gbc-reports-management-district").click();
    await page.getByTestId("gbc-reports-district-district-pt").click();
    await page.getByTestId("gbc-reports-region-export-zip").click();

    await expect(page.getByTestId("gbc-batch-export-modal")).toBeVisible();
    await expect(page.getByTestId("gbc-batch-export-all-depts")).toBeChecked();

    // 取消勾选“全部部门（含下属单位）”，选择指定部门并切换“包含下属单位”
    await page.getByTestId("gbc-batch-export-all-depts").uncheck();
    await expect(page.getByTestId("gbc-batch-export-dept-select")).toBeVisible();
    await page.getByTestId("gbc-batch-export-dept-select").selectOption("pt-dept");
    await page.getByTestId("gbc-batch-export-year").selectOption("2026");

    // 含下属单位（2026 年度包含 pt-dept 预算 + pt-unit 决算共 2 份）
    await expect(page.getByTestId("gbc-batch-export-include-descendants")).toBeChecked();
    await expect(page.getByTestId("gbc-batch-export-preview")).toContainText(
      "2 份已完成人工复核材料",
    );

    // 取消含下属单位 -> 仅 1 份
    await page.getByTestId("gbc-batch-export-include-descendants").uncheck();
    await expect(page.getByTestId("gbc-batch-export-preview")).toContainText(
      "1 份已完成人工复核材料",
    );

    // 切换到 2025 年度 + 预算 + 重新勾选含下属单位，并展开明细清单验证
    await page.getByTestId("gbc-batch-export-include-descendants").check();
    await page.getByTestId("gbc-batch-export-year").selectOption("2025");
    await page.getByTestId("gbc-batch-export-kind-budget").click();
    await expect(page.getByTestId("gbc-batch-export-preview")).toContainText(
      "1 份已完成人工复核材料",
    );

    await page.getByTestId("gbc-batch-export-toggle-items").click();
    const previewItems = page.getByTestId("gbc-batch-export-preview-items");
    await expect(previewItems).toContainText("普陀区财政局");
    await expect(previewItems).toContainText("2025年预算");

    const dl = page.waitForEvent("download");
    await page.getByTestId("gbc-batch-export-confirm").click();
    await assertValidZipDownload(await dl);

    expect(harness.batchExports[0]).toMatchObject({
      scope_type: "department",
      org_id: "pt-dept",
      include_descendants: true,
      report_category: "all",
      year: "2025",
      kind: "budget",
    });
    expect(harness.pageErrors).toEqual([]);
  });

  test("多整改版本材料卡片与列表：主按钮保持一键导出，历次版本菜单支持 V1/V2 单版本及全部版本打包", async ({
    page,
  }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);
    harness.records.push(
      {
        item_id: "slot:slot-pt-multi",
        slot_id: "slot-pt-multi",
        job_id: "job-pt-multi-v2",
        organization_id: "pt-dept",
        organization_name: "普陀区财政局",
        department_name: "普陀区财政局",
        fiscal_year: 2025,
        report_kind: "budget",
        material_scope: "department_summary",
        filename: "普陀区财政局2025年度部门预算_V2.pdf",
        review_status: "completed",
        confirmed_count: 1,
        version_count: 2,
        versions: [
          {
            document_version_id: 202,
            version_number: 2,
            is_current: true,
            filename: "普陀区财政局2025年度部门预算_V2.pdf",
            created_at: "2025-03-25T10:00:00Z",
            source_job_id: "job-pt-multi-v2",
            current_run: { job_id: "job-pt-multi-v2", status: "review_required", analysis_revision: 1 },
            review: {
              status: "completed",
              confirmed_count: 1,
              reviewer: "e2e-reviewer",
              reviewed_at: "2025-03-26T09:00:00Z",
            },
            runs: [{ job_id: "job-pt-multi-v2", status: "review_required", analysis_revision: 1 }],
            reviews: [
              {
                status: "completed",
                completed_at: "2025-03-26T09:00:00Z",
                analysis_job_uuid: "job-pt-multi-v2",
                analysis_basis_token: "job-pt-multi-v2:1",
                completed_by: "e2e-reviewer",
                confirmed_count: 1,
              },
            ],
          },
          {
            document_version_id: 201,
            version_number: 1,
            is_current: false,
            filename: "普陀区财政局2025年度部门预算_V1.pdf",
            created_at: "2025-03-10T08:00:00Z",
            source_job_id: "job-pt-multi-v1",
            current_run: { job_id: "job-pt-multi-v1", status: "review_required", analysis_revision: 1 },
            review: {
              status: "history_only",
              confirmed_count: 4,
              reviewer: "e2e-reviewer",
              reviewed_at: "2025-03-11T09:00:00Z",
            },
            runs: [{ job_id: "job-pt-multi-v1", status: "review_required", analysis_revision: 1 }],
            reviews: [
              {
                status: "invalidated",
                completed_at: "2025-03-11T09:00:00Z",
                analysis_job_uuid: "job-pt-multi-v1",
                analysis_basis_token: "job-pt-multi-v1:1",
                completed_by: "e2e-reviewer",
                confirmed_count: 4,
              },
            ],
          },
        ],
      },
      {
        item_id: "slot:slot-pt-v2-pending",
        slot_id: "slot-pt-v2-pending",
        job_id: "job-pt-pending-v2",
        organization_id: "pt-dept",
        organization_name: "普陀区财政局",
        department_name: "普陀区财政局",
        fiscal_year: 2025,
        report_kind: "final",
        material_scope: "department_summary",
        filename: "普陀区财政局2025年度部门决算_V2待审.pdf",
        review_status: "pending",
        confirmed_count: null,
        version_count: 2,
        previous_review: { status: "completed", confirmed_count: 3, reviewed_at: "2026-08-10T09:00:00Z" },
        versions: [
          {
            document_version_id: 302,
            version_number: 2,
            is_current: true,
            filename: "普陀区财政局2025年度部门决算_V2待审.pdf",
            created_at: "2026-08-20T08:00:00Z",
            source_job_id: "job-pt-pending-v2",
            current_run: { job_id: "job-pt-pending-v2", status: "review_required", analysis_revision: 1 },
            review: { status: "pending", confirmed_count: null, reviewer: null, reviewed_at: null },
            runs: [{ job_id: "job-pt-pending-v2", status: "review_required", analysis_revision: 1 }],
            reviews: [],
          },
          {
            document_version_id: 301,
            version_number: 1,
            is_current: false,
            filename: "普陀区财政局2025年度部门决算_V1已审.pdf",
            created_at: "2026-08-08T08:00:00Z",
            source_job_id: "job-pt-pending-v1",
            current_run: { job_id: "job-pt-pending-v1", status: "review_required", analysis_revision: 1 },
            review: {
              status: "history_only",
              confirmed_count: 3,
              reviewer: "e2e-reviewer",
              reviewed_at: "2026-08-10T09:00:00Z",
            },
            runs: [{ job_id: "job-pt-pending-v1", status: "review_required", analysis_revision: 1 }],
            reviews: [
              {
                status: "invalidated",
                completed_at: "2026-08-10T09:00:00Z",
                analysis_job_uuid: "job-pt-pending-v1",
                analysis_basis_token: "job-pt-pending-v1:1",
                completed_by: "e2e-reviewer",
                confirmed_count: 3,
              },
            ],
          },
        ],
      },
    );

    await page.goto("/reports/pt-dept");
    await expect(page.getByTestId("gbc-reports-year-tab-2025")).toBeVisible();
    await page.getByTestId("gbc-reports-year-tab-2025").click();

    // 1. V2 与 V1 均已完成卡片：主按钮保持无版本后缀一键导出，历次版本菜单可单下 V1 或打包全部
    const multiCard = page.getByTestId("material-report-slot-pt-multi");
    await expect(multiCard).toBeVisible();
    const primaryDl = page.waitForEvent("download");
    await multiCard.getByTestId("material-report-export-zip").click();
    await assertValidZipDownload(await primaryDl);
    expect(harness.singleDownloads[0]).toMatchObject({
      jobId: "job-pt-multi-v2",
      versionTag: null,
    });

    await multiCard.getByTestId("material-report-version-exports").click();
    await expect(multiCard.getByTestId("material-version-export-popover")).toBeVisible();
    await expect(multiCard.getByTestId("material-version-download-v1")).toBeVisible();
    await expect(multiCard.getByTestId("material-version-download-v2")).toBeVisible();
    await expect(multiCard.getByTestId("material-report-export-all-versions")).toBeVisible();

    const v1Dl = page.waitForEvent("download");
    await multiCard.getByTestId("material-version-download-v1").click();
    const v1Download = await v1Dl;
    await assertValidZipDownload(v1Download);
    expect(v1Download.suggestedFilename()).toContain("V1_20250311");
    expect(harness.singleDownloads[1]).toMatchObject({
      jobId: "job-pt-multi-v1",
      versionTag: "V1_20250311",
    });

    const allVersionsDl = page.waitForEvent("download");
    await multiCard.getByTestId("material-report-export-all-versions").click();
    await assertValidZipDownload(await allVersionsDl);
    expect(harness.materialVersionsDownloads).toEqual(["slot-pt-multi"]);

    // 2. 新版 V2 待复核但旧版 V1 已完成时，仍可通过“历次版本”导出 V1，但不展示全部版本打包按钮
    await page.getByTestId("gbc-reports-year-tab-2026").click();
    const pendingCard = page.getByTestId("material-report-slot-pt-v2-pending");
    await expect(pendingCard).toBeVisible();
    await expect(pendingCard.getByTestId("material-report-export-zip")).toHaveCount(0);
    await pendingCard.getByTestId("material-report-version-exports").click();
    await expect(pendingCard.getByTestId("material-version-download-v1")).toBeVisible();
    await expect(pendingCard.getByTestId("material-report-export-all-versions")).toHaveCount(0);

    const pendingV1Dl = page.waitForEvent("download");
    await pendingCard.getByTestId("material-version-download-v1").click();
    await assertValidZipDownload(await pendingV1Dl);
    expect(harness.singleDownloads[2]).toMatchObject({
      jobId: "job-pt-pending-v1",
      versionTag: "V1_20260810",
    });
    expect(harness.pageErrors).toEqual([]);
  });

  test("材料详情版本历史 Tab 支持按 V2/V1 单独导出与一键打包全部历次版本", async ({ page }) => {
    test.setTimeout(60_000);
    const harness = await installExportMocks(page);
    harness.records.push({
      item_id: "slot:slot-pt-multi",
      slot_id: "slot-pt-multi",
      job_id: "job-pt-multi-v2",
      organization_id: "pt-dept",
      organization_name: "普陀区财政局",
      department_name: "普陀区财政局",
      fiscal_year: 2025,
      report_kind: "budget",
      material_scope: "department_summary",
      filename: "普陀区财政局2025年度部门预算_V2.pdf",
      review_status: "completed",
      confirmed_count: 1,
      version_count: 2,
      versions: [
        {
          document_version_id: 202,
          version_number: 2,
          is_current: true,
          filename: "普陀区财政局2025年度部门预算_V2.pdf",
          created_at: "2025-03-25T10:00:00Z",
          source_job_id: "job-pt-multi-v2",
          current_run: { job_id: "job-pt-multi-v2", status: "review_required", analysis_revision: 1 },
          review: {
            status: "completed",
            confirmed_count: 1,
            reviewer: "e2e-reviewer",
            reviewed_at: "2025-03-26T09:00:00Z",
          },
          runs: [{ job_id: "job-pt-multi-v2", status: "review_required", analysis_revision: 1 }],
          reviews: [
            {
              status: "completed",
              completed_at: "2025-03-26T09:00:00Z",
              analysis_job_uuid: "job-pt-multi-v2",
              analysis_basis_token: "job-pt-multi-v2:1",
              completed_by: "e2e-reviewer",
              confirmed_count: 1,
            },
          ],
        },
        {
          document_version_id: 201,
          version_number: 1,
          is_current: false,
          filename: "普陀区财政局2025年度部门预算_V1.pdf",
          created_at: "2025-03-10T08:00:00Z",
          source_job_id: "job-pt-multi-v1",
          current_run: { job_id: "job-pt-multi-v1", status: "review_required", analysis_revision: 1 },
          review: {
            status: "history_only",
            confirmed_count: 4,
            reviewer: "e2e-reviewer",
            reviewed_at: "2025-03-11T09:00:00Z",
          },
          runs: [{ job_id: "job-pt-multi-v1", status: "review_required", analysis_revision: 1 }],
          reviews: [
            {
              status: "invalidated",
              completed_at: "2025-03-11T09:00:00Z",
              analysis_job_uuid: "job-pt-multi-v1",
              analysis_basis_token: "job-pt-multi-v1:1",
              completed_by: "e2e-reviewer",
              confirmed_count: 4,
            },
          ],
        },
      ],
    });

    await page.goto("/materials/slots/slot-pt-multi?tab=versions");
    await expect(page.getByTestId("material-history-slot-pt-multi")).toBeVisible();
    await expect(page.getByTestId("material-history-export-v2")).toBeVisible();
    await expect(page.getByTestId("material-history-export-v1")).toBeVisible();
    await expect(page.getByTestId("material-history-export-all-versions")).toBeVisible();

    const v1Dl = page.waitForEvent("download");
    await page.getByTestId("material-history-export-v1").click();
    await assertValidZipDownload(await v1Dl);

    const v2Dl = page.waitForEvent("download");
    await page.getByTestId("material-history-export-v2").click();
    await assertValidZipDownload(await v2Dl);

    const allDl = page.waitForEvent("download");
    await page.getByTestId("material-history-export-all-versions").click();
    await assertValidZipDownload(await allDl);

    expect(harness.singleDownloads.map((d) => ({ jobId: d.jobId, versionTag: d.versionTag }))).toEqual([
      { jobId: "job-pt-multi-v1", versionTag: "V1_20250311" },
      { jobId: "job-pt-multi-v2", versionTag: "V2_20250326" },
    ]);
    expect(harness.materialVersionsDownloads).toEqual(["slot-pt-multi"]);
    expect(harness.pageErrors).toEqual([]);
  });
});
