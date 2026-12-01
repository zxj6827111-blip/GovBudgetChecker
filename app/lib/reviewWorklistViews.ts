import {
  filterReviewList,
  reviewItemReportingYear,
  type ReviewListData,
  type ReviewListFilters,
  type ReviewListItem,
  type ReviewListStatus,
} from "../app/components/review-workbench/reviewListAdapters";

/**
 * 人工复核清单的服务端视图（/api/reviews/worklist?view=counts|nav|page）。
 *
 * 后端未升级或 E2E mock 忽略 view 参数时，仍照旧返回完整 ReviewListData：
 * 此时调用方回落到本地 buildLocalReviewWorklistPageView，保持行为与口径一致。
 */

export interface ReviewWorklistCountsView {
  counts: Partial<Record<ReviewListStatus, number>>;
  pending_total: number;
  total?: number;
  viewer?: string;
}

export interface ReviewWorklistOrgOption {
  id: string;
  name: string;
}

export interface ReviewWorklistPageView {
  items: ReviewListItem[];
  total: number;
  all_total: number;
  page: number;
  page_size: number;
  page_count: number;
  counts: Record<ReviewListStatus, number>;
  pending_total: number;
  years: number[];
  organizations: ReviewWorklistOrgOption[];
  last_review: ReviewListItem | null;
  viewer: string;
}

export function reviewWorklistPageSearchParams(
  filters: ReviewListFilters,
  pageSize: number,
): URLSearchParams {
  const params = new URLSearchParams({
    view: "page",
    status: filters.status,
    page: String(Math.max(1, Math.floor(filters.page) || 1)),
    page_size: String(Math.max(1, Math.min(200, Math.floor(pageSize) || 20))),
  });
  if (filters.keyword.trim()) params.set("q", filters.keyword);
  if (filters.year) params.set("year", filters.year);
  if (filters.organization) params.set("org", filters.organization);
  if (filters.kind !== "all") params.set("kind", filters.kind);
  if (filters.sort) params.set("sort", filters.sort);
  return params;
}

export function buildLocalReviewWorklistPageView(
  data: ReviewListData,
  filters: ReviewListFilters,
  pageSize: number,
): ReviewWorklistPageView {
  const items = data.items ?? [];
  const filtered = filterReviewList(items, filters);
  const safePageSize = Math.max(1, Math.min(200, Math.floor(pageSize) || 20));
  const pageCount = Math.max(1, Math.ceil(filtered.length / safePageSize));
  const page = Math.min(Math.max(1, Math.floor(filters.page) || 1), pageCount);
  const visible = filtered.slice((page - 1) * safePageSize, page * safePageSize);
  const years = Array.from(
    new Set(items.map(item => reviewItemReportingYear(item)).filter((year): year is number => year !== null)),
  ).sort((a, b) => b - a);
  const organizations = Array.from(
    new Map(
      items
        .filter(item => item.organization_id)
        .map(item => [item.organization_id!, item.organization_name || "名称未识别到"]),
    ),
    ([id, name]) => ({ id, name }),
  );
  const lastReview =
    items
      .filter(item => item.review_status === "in_progress" && item.reviewer === data.viewer)
      .sort((a, b) => (Date.parse(b.reviewed_at ?? "") || 0) - (Date.parse(a.reviewed_at ?? "") || 0))[0] ?? null;

  return {
    items: visible,
    total: filtered.length,
    all_total: items.length,
    page,
    page_size: safePageSize,
    page_count: pageCount,
    counts: data.counts,
    pending_total: data.pending_total,
    years,
    organizations,
    last_review: lastReview,
    viewer: data.viewer,
  };
}

async function readWorklistPayload(response: Response): Promise<unknown> {
  if (!response.ok) {
    throw new Error(
      response.status === 401
        ? "登录已失效，请重新登录。"
        : "复核清单暂时不可用，请检查服务后重试。",
    );
  }
  return response.json();
}

export async function fetchReviewWorklistCounts(signal?: AbortSignal): Promise<ReviewWorklistCountsView> {
  const response = await fetch("/api/reviews/worklist?view=counts", { cache: "no-store", signal });
  const payload = (await readWorklistPayload(response)) as { data?: Partial<ReviewWorklistCountsView> } | null;
  if (typeof payload?.data?.pending_total !== "number") {
    throw new Error("复核清单数据不完整，请重试。");
  }
  return {
    counts: payload.data.counts ?? {},
    pending_total: payload.data.pending_total,
    total: payload.data.total,
    viewer: payload.data.viewer,
  };
}

export async function fetchReviewWorklistNav(signal?: AbortSignal): Promise<ReviewListData> {
  const response = await fetch("/api/reviews/worklist?view=nav", { cache: "no-store", signal });
  const payload = (await readWorklistPayload(response)) as { data?: ReviewListData } | null;
  if (!Array.isArray(payload?.data?.items) || typeof payload.data.pending_total !== "number") {
    throw new Error("复核清单数据不完整，请重试。");
  }
  return payload.data;
}

export async function fetchReviewWorklistPage(
  filters: ReviewListFilters,
  pageSize: number,
  signal?: AbortSignal,
): Promise<ReviewWorklistPageView> {
  const query = reviewWorklistPageSearchParams(filters, pageSize);
  const response = await fetch(`/api/reviews/worklist?${query}`, { cache: "no-store", signal });
  const payload = (await readWorklistPayload(response)) as { data?: Partial<ReviewWorklistPageView & ReviewListData> } | null;
  const d = payload?.data;
  if (
    d &&
    Array.isArray(d.items) &&
    typeof d.pending_total === "number" &&
    typeof d.total === "number" &&
    typeof d.all_total === "number" &&
    typeof d.page === "number" &&
    typeof d.page_count === "number" &&
    d.counts !== null &&
    typeof d.counts === "object" &&
    Array.isArray(d.years) &&
    Array.isArray(d.organizations)
  ) {
    return d as ReviewWorklistPageView;
  }
  if (d && Array.isArray(d.items) && typeof d.pending_total === "number") {
    return buildLocalReviewWorklistPageView(d as ReviewListData, filters, pageSize);
  }
  throw new Error("复核清单数据不完整，请重试。");
}
