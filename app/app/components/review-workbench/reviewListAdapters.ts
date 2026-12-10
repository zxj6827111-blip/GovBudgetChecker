import { toReportingYear } from "../../../lib/reportingYear";

export type ReviewListStatus = "pending" | "in_progress" | "invalidated" | "completed" | "waiting_analysis" | "history_only";
export type ReviewListFilter = "todo" | "all" | ReviewListStatus;
export type ReviewListSort = "severity" | "updated";
export interface ReviewListItem {
  item_id: string;
  slot_id: string | null;
  job_id: string | null;
  document_version_id: number | null;
  filename: string | null;
  organization_id: string | null;
  organization_name: string | null;
  department_name: string | null;
  fiscal_year: number | null;
  reporting_year?: number | null;
  report_kind: string;
  review_status: ReviewListStatus;
  pending_findings: number | null;
  pending_checks: number | null;
  total_findings?: number | null;
  decided_findings?: number | null;
  pending_by_severity?: Record<string, number>;
  pages?: number | null;
  reviewer: string | null;
  reviewed_at: string | null;
  updated_at: string | null;
}
export interface ReviewListData {
  items: ReviewListItem[];
  counts: Record<ReviewListStatus, number>;
  pending_total: number;
  viewer: string;
}
export interface ReviewListFilters {
  status: ReviewListFilter;
  keyword: string;
  year: string;
  organization: string;
  kind: string;
  page: number;
  sort?: ReviewListSort;
}
export const REVIEW_LIST_LABELS: Record<ReviewListFilter, string> = {
  todo: "待办", pending: "待复核", in_progress: "复核中", invalidated: "需重新复核",
  completed: "已完成", waiting_analysis: "等待分析", history_only: "历史结果（只读）", all: "全部",
};
const PRIORITY: Record<ReviewListStatus, number> = { invalidated: 0, pending: 1, in_progress: 2, completed: 3, waiting_analysis: 4, history_only: 5 };
export function isReviewTodo(item: ReviewListItem) { return ["pending", "in_progress", "invalidated"].includes(item.review_status); }
export function reviewListFilters(params: Pick<URLSearchParams, "get">): ReviewListFilters {
  const status = params.get("status") ?? "todo";
  const rawSort = params.get("sort");
  return {
    status: Object.hasOwn(REVIEW_LIST_LABELS, status) ? status as ReviewListFilter : "todo",
    keyword: params.get("q") ?? "", year: params.get("year") ?? "",
    organization: params.get("org") ?? "", kind: params.get("kind") ?? "all",
    page: Math.max(1, Math.floor(Number(params.get("page")) || 1)),
    ...(rawSort === "severity" || rawSort === "updated" ? { sort: rawSort } : {}),
  };
}
export function reviewListPath(filters: ReviewListFilters): string {
  const params = new URLSearchParams();
  if (filters.status !== "todo") params.set("status", filters.status);
  if (filters.keyword) params.set("q", filters.keyword);
  if (filters.year) params.set("year", filters.year);
  if (filters.organization) params.set("org", filters.organization);
  if (filters.kind !== "all") params.set("kind", filters.kind);
  if (filters.sort) params.set("sort", filters.sort);
  if (filters.page > 1) params.set("page", String(filters.page));
  return `/review${params.size ? `?${params}` : ""}`;
}
export function reviewItemReportingYear(item: Pick<ReviewListItem, "fiscal_year" | "reporting_year" | "report_kind">): number | null {
  return item.reporting_year ?? toReportingYear(item.fiscal_year, item.report_kind);
}
export function filterReviewList(items: ReviewListItem[], filters: ReviewListFilters): ReviewListItem[] {
  const keyword = filters.keyword.trim().toLocaleLowerCase();
  const sortMode = filters.sort ?? "updated";
  return items.filter(item => {
    const reportingYear = reviewItemReportingYear(item);
    return (
      (filters.status === "all" || (filters.status === "todo" ? isReviewTodo(item) : item.review_status === filters.status))
      && (!filters.year || (filters.year === "unknown" ? reportingYear === null : String(reportingYear) === filters.year))
      && (!filters.organization || item.organization_id === filters.organization)
      && (filters.kind === "all" || item.report_kind === filters.kind)
      && (!keyword || [item.filename, item.organization_name, item.department_name, item.fiscal_year, reportingYear, item.job_id]
        .join(" ").toLocaleLowerCase().includes(keyword))
    );
  }).sort((a, b) => {
    const statusDiff = PRIORITY[a.review_status] - PRIORITY[b.review_status];
    if (statusDiff !== 0) return statusDiff;
    if (sortMode === "severity") {
      const sa = a.pending_by_severity ?? {};
      const sb = b.pending_by_severity ?? {};
      for (const bucket of ["critical", "high", "medium", "low", "manual_review"]) {
        const diff = (sb[bucket] ?? 0) - (sa[bucket] ?? 0);
        if (diff !== 0) return diff;
      }
      const totalDiff = (b.pending_findings ?? 0) - (a.pending_findings ?? 0);
      if (totalDiff !== 0) return totalDiff;
    }
    return (Date.parse(b.updated_at ?? "") || 0) - (Date.parse(a.updated_at ?? "") || 0)
      || a.item_id.localeCompare(b.item_id);
  });
}

const REVIEW_SEQUENCE_KEY = "gbc:review-sequence";

export interface StoredReviewSequence {
  jobIds: string[];
  returnTo: string;
}

/** 构建从指定材料开始的连续复核序列；已完成材料独立成单份序列，不混入待办池。 */
export function buildSequenceStartingAt(
  jobIds: string[],
  startJobId: string,
  isCompleted = false,
): string[] {
  if (!startJobId) return Array.from(new Set(jobIds.filter(Boolean)));
  if (isCompleted) return [startJobId];
  const clean = Array.from(new Set(jobIds.filter(Boolean)));
  if (!clean.includes(startJobId)) return [startJobId];
  return [startJobId, ...clean.filter((id) => id !== startJobId)];
}

export function saveReviewSequence(jobIds: string[], returnTo: string): void {
  if (typeof window === "undefined") return;
  try {
    const clean = Array.from(new Set(jobIds.filter(Boolean)));
    window.sessionStorage.setItem(REVIEW_SEQUENCE_KEY, JSON.stringify({ jobIds: clean, returnTo: safeReviewReturnPath(returnTo) }));
  } catch {
    // 忽略浏览器存储限制
  }
}

export function loadReviewSequence(): StoredReviewSequence | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(REVIEW_SEQUENCE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredReviewSequence>;
    if (!Array.isArray(parsed?.jobIds)) return null;
    return {
      jobIds: parsed.jobIds.map(String).filter(Boolean),
      returnTo: safeReviewReturnPath(parsed.returnTo),
    };
  } catch {
    return null;
  }
}
/** 返回地址只接受站内列表入口，拒绝外部地址与递归详情参数。 */
export function safeReviewReturnPath(value: string | null | undefined): string {
  if (!value?.startsWith("/") || value.startsWith("//") || value.includes("\\")) return "/review";
  try {
    const url = new URL(value, "http://gbc.local");
    if (url.origin !== "http://gbc.local" || !/^\/(review|queue|materials|reports|history|workbench|archive|department)(\/|$)/.test(url.pathname)) return "/review";
    if (url.pathname === "/review") { url.searchParams.delete("job"); url.searchParams.delete("returnTo"); }
    return `${url.pathname}${url.search}`;
  } catch { return "/review"; }
}
export function reviewDetailPath(jobId: string, returnTo = "/review", tab?: "checks", issueId?: string): string {
  const params = new URLSearchParams({ job: jobId, returnTo: safeReviewReturnPath(returnTo) });
  if (tab) params.set("tab", tab);
  if (issueId) params.set("issue", issueId);
  return `/review?${params}`;
}
export function nextReviewItem(items: ReviewListItem[], jobId: string, returnTo: string): ReviewListItem | null {
  const path = safeReviewReturnPath(returnTo);
  const url = new URL(path, "http://gbc.local");
  if (url.pathname !== "/review") return null;
  const filtered = filterReviewList(items, reviewListFilters(url.searchParams)).filter(item => item.job_id);
  const current = filtered.findIndex(item => item.job_id === jobId);
  if (current < 0) return filtered.find(item => item.job_id !== jobId) ?? null;
  // 列表按状态优先级排序；进入工作台会自动开始复核，当前条目随即变成
  // in_progress 并排到待复核条目之后。若仍只取"当前之后"，打开第一条待复核
  // 后就会永远没有下一份。因此末尾时回退到同筛选内**仍待复核**的条目；
  // 已在复核中的条目不参与回退，避免两个进行中条目来回跳。
  const nextInOrder = filtered[current + 1];
  if (nextInOrder) return nextInOrder;
  const stillPending = (item: ReviewListItem) =>
    item.review_status === "pending" || item.review_status === "invalidated";
  return filtered.slice(0, current).find(stillPending) ?? null;
}
