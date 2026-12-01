"use client";

import Link from "next/link";
import type { Route } from "next";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Play, RefreshCw } from "lucide-react";

import { Badge, type BadgeTone } from "@/components/ui";
import { REVIEWED_BUNDLE_COPY, executeZipDownload } from "@/lib/reportExport";
import { reviewedBundleDownloadUrl } from "@/lib/reportVersion";
import {
  fetchReviewWorklistPage,
  type ReviewWorklistPageView,
} from "@/lib/reviewWorklistViews";
import { publishReviewPendingCount } from "@/lib/reviewWorklistEvents";
import { ReviewBatchTab } from "./ReviewBatchTab";
import { ReviewPreviewDrawer } from "./ReviewPreviewDrawer";
import {
  REVIEW_LIST_LABELS,
  buildSequenceStartingAt,
  isReviewTodo,
  reviewDetailPath,
  reviewListFilters,
  reviewListPath,
  saveReviewSequence,
  type ReviewListFilter,
  type ReviewListFilters,
  type ReviewListItem,
  type ReviewListSort,
  type ReviewListStatus,
} from "./reviewListAdapters";
import {
  getReviewSeverityStyle,
  REVIEW_SEVERITY_ORDER,
} from "./reviewSeverityTokens";

const PAGE_SIZE = 20;

const STATUS_TABS: ReviewListFilter[] = [
  "todo",
  "pending",
  "in_progress",
  "invalidated",
  "completed",
  "waiting_analysis",
  "history_only",
  "all",
];

const STATUS_BADGE_TONES: Record<ReviewListStatus, BadgeTone> = {
  pending: "review",
  in_progress: "processing",
  invalidated: "failed",
  completed: "done",
  waiting_analysis: "neutral",
  history_only: "neutral",
};

function reportKindLabel(kind: string): string {
  if (kind === "budget") return "预算公开";
  if (kind === "final") return "决算公开";
  return kind || "公开材料";
}

function formatShortTime(value: string | null | undefined): string {
  if (!value) return "—";
  const ts = Date.parse(value);
  if (!Number.isFinite(ts)) return value;
  const d = new Date(ts);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function ReviewListPage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const root = useRef<HTMLDivElement>(null);

  const [activeTab, setActiveTab] = useState<"materials" | "batch">("materials");
  const [data, setData] = useState<ReviewWorklistPageView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);
  const [batchRefreshTick, setBatchRefreshTick] = useState(0);
  const [previewItem, setPreviewItem] = useState<ReviewListItem | null>(null);
  const [batchRuleCount, setBatchRuleCount] = useState<number>(0);
  const summarySyncedTickRef = useRef<number | null>(null);
  const [exportingJobId, setExportingJobId] = useState<string | null>(null);
  const [exportNotice, setExportNotice] = useState<{ tone: "error" | "info"; text: string } | null>(null);

  const handleBatchRuleCountChange = useCallback(
    (count: number) => {
      setBatchRuleCount(count);
      summarySyncedTickRef.current = refreshTick;
    },
    [refreshTick],
  );

  const handleExportItemZip = useCallback(async (item: ReviewListItem) => {
    if (!item.job_id || exportingJobId) return;
    setExportingJobId(item.job_id);
    setExportNotice(null);
    try {
      const safeName = (item.organization_name || item.job_id).replace(/[\\/:*?"<>|\s]+/g, "_");
      const result = await executeZipDownload({
        url: reviewedBundleDownloadUrl(item.job_id),
        fallbackFilename: `${safeName}.zip`,
      });
      if (!result.ok) {
        setExportNotice({ tone: "error", text: result.message });
      }
    } finally {
      setExportingJobId(null);
    }
  }, [exportingJobId]);

  const filters = useMemo(
    () => reviewListFilters(searchParams),
    [searchParams]
  );
  const [localFilters, setLocalFilters] = useState<ReviewListFilters>(filters);
  const filtersRef = useRef<ReviewListFilters>(filters);
  const searchKey = searchParams.toString();

  useEffect(() => {
    if (activeTab !== "materials") return;
    if (summarySyncedTickRef.current === refreshTick) return;
    const controller = new AbortController();
    fetch("/api/reviews/finding-groups?summary_only=true", {
      cache: "no-store",
      signal: controller.signal,
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((payload) => {
        if (controller.signal.aborted || !payload?.ok) return;
        const groups = Array.isArray(payload.data?.groups)
          ? (payload.data.groups as Array<{ item_count?: number }>)
          : [];
        const multiCount =
          typeof payload.data?.multi_item_group_count === "number"
            ? Number(payload.data.multi_item_group_count)
            : groups.filter((g) => Number(g.item_count ?? 0) >= 2).length;
        setBatchRuleCount(multiCount);
        summarySyncedTickRef.current = refreshTick;
      })
      .catch(() => {
        // 清单页徽标属增强提示，读取失败静默降级
      });
    return () => controller.abort();
  }, [activeTab, refreshTick]);

  useEffect(() => {
    const parsed = reviewListFilters(searchParams);
    filtersRef.current = parsed;
    setLocalFilters(parsed);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchKey]);

  const effectiveFilters: ReviewListFilters = useMemo(
    () => ({ ...localFilters, sort: localFilters.sort ?? "severity" }),
    [localFilters]
  );
  const returnTo = useMemo(() => reviewListPath(localFilters), [localFilters]);

  useEffect(() => {
    if (activeTab !== "materials") return;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    fetchReviewWorklistPage(effectiveFilters, PAGE_SIZE, controller.signal)
      .then((view) => {
        if (!controller.signal.aborted) {
          setData(view);
          publishReviewPendingCount(view.pending_total);
        }
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        publishReviewPendingCount(null);
        setError(
          err instanceof Error
            ? err.message
            : "复核清单暂时不可用，请检查服务后重试。"
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [activeTab, effectiveFilters, refreshTick]);

  const update = useCallback(
    (patch: Partial<ReviewListFilters>) => {
      const next: ReviewListFilters = {
        ...filtersRef.current,
        ...patch,
        page: patch.page ?? 1,
      };
      filtersRef.current = next;
      setLocalFilters(next);
      router.replace(reviewListPath(next) as Route);
    },
    [router]
  );

  const visible = data?.items ?? [];
  const counts = data?.counts ?? {
    pending: 0,
    in_progress: 0,
    invalidated: 0,
    completed: 0,
    waiting_analysis: 0,
    history_only: 0,
  };
  const pendingTotal =
    data?.pending_total ??
    (counts.pending ?? 0) + (counts.in_progress ?? 0) + (counts.invalidated ?? 0);
  const years = data?.years ?? [];
  const organizations = data?.organizations ?? [];
  const lastReview = data?.last_review ?? null;
  const pageCount = Math.max(1, data?.page_count ?? 1);
  const currentPage = Math.min(Math.max(1, data?.page ?? filters.page), pageCount);

  const sequenceJobIds = useMemo(() => {
    const actionable = visible.filter((item) => item.job_id && isReviewTodo(item));
    const list =
      actionable.length > 0
        ? actionable
        : visible.filter((item) => item.job_id);
    return list.map((item) => item.job_id!).filter(Boolean);
  }, [visible]);

  const handleStartSequence = () => {
    if (sequenceJobIds.length === 0) return;
    saveReviewSequence(sequenceJobIds, returnTo);
    router.push(reviewDetailPath(sequenceJobIds[0], returnTo) as Route);
  };

  const countForTab = (tab: ReviewListFilter): number | null => {
    if (!data) return null;
    if (tab === "todo") return pendingTotal;
    if (tab === "all") return data.all_total;
    return counts[tab] ?? 0;
  };

  return (
    <div
      ref={root}
      className="mx-auto max-w-[1440px] p-4 md:p-6"
      data-testid="gbc-review-list-page"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 pb-4">
        <div>
          <div className="flex flex-wrap items-center gap-3">
            <h1 className="text-xl font-bold text-slate-900">人工复核</h1>
            <div
              className="inline-flex rounded-lg border border-slate-200 bg-surface-100 p-0.5 text-xs"
              role="tablist"
              aria-label="复核视图切换"
            >
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "materials"}
                data-testid="gbc-review-tab-materials"
                onClick={() => setActiveTab("materials")}
                className={`rounded-md px-3 py-1.5 font-medium transition ${
                  activeTab === "materials"
                    ? "bg-white text-slate-900 shadow-sm"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                按材料复核
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "batch"}
                data-testid="gbc-review-tab-batch"
                onClick={() => setActiveTab("batch")}
                className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition ${
                  activeTab === "batch"
                    ? "bg-white text-slate-900 shadow-sm"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                <span>同类问题批量处理</span>
                {batchRuleCount > 0 ? (
                  <span
                    data-testid="gbc-review-tab-batch-count"
                    className="rounded bg-warning-100 px-1.5 py-0.2 font-mono text-[11px] font-semibold text-warning-800"
                  >
                    {batchRuleCount}
                  </span>
                ) : null}
              </button>
            </div>
          </div>
          <p className="mt-1 text-xs text-slate-500">
            先按严重程度分布挑材料，点击任意行预览问题列表或直接进入双栏连续复核。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => {
              if (activeTab === "batch") {
                setBatchRefreshTick((t) => t + 1);
              } else {
                setRefreshTick((t) => t + 1);
              }
            }}
            className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-surface-50"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            刷新清单
          </button>
          {activeTab === "materials" ? (
            <button
              type="button"
              onClick={handleStartSequence}
              disabled={sequenceJobIds.length === 0}
              data-testid="gbc-review-list-start-sequence"
              className="inline-flex items-center gap-1.5 rounded-md bg-primary-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-primary-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
              开始连续复核（{sequenceJobIds.length} 份）
            </button>
          ) : null}
        </div>
      </div>

      {activeTab === "batch" ? (
        <div className="mt-4">
          <ReviewBatchTab
            returnTo={returnTo}
            refreshTick={batchRefreshTick}
            onBatchRuleCountChange={handleBatchRuleCountChange}
            onDataChanged={() => setRefreshTick((t) => t + 1)}
          />
        </div>
      ) : (
        <>
          {error && !(loading && !data) ? (
            <div
              role="alert"
              className="mt-4 rounded-md border border-warning-200 bg-warning-50 p-3 text-sm text-warning-800"
              data-testid="gbc-review-list-error"
            >
              {error}
              {data ? " 当前展示的是上次成功读取的数据。" : ""}
            </div>
          ) : null}

          {exportNotice ? (
            <div
              role="alert"
              className={`mt-4 flex flex-wrap items-center justify-between gap-2 rounded-md border p-3 text-sm ${
                exportNotice.tone === "error"
                  ? "border-danger-200 bg-danger-50 text-danger-700"
                  : "border-warning-200 bg-warning-50 text-warning-800"
              }`}
              data-testid="gbc-review-list-export-notice"
            >
              <span>{exportNotice.text}</span>
              <button
                type="button"
                onClick={() => setExportNotice(null)}
                className="text-xs underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
              >
                关闭
              </button>
            </div>
          ) : null}

          {lastReview && lastReview.job_id ? (
            <div
              className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-primary-200 bg-primary-50/60 px-4 py-3"
              data-testid="gbc-review-list-continue"
            >
              <div className="min-w-0">
                <div className="text-xs font-semibold text-primary-800">
                  继续上次复核
                </div>
                <div className="mt-0.5 truncate text-sm font-medium text-slate-900">
                  {lastReview.organization_name || lastReview.filename || lastReview.job_id}
                  {lastReview.fiscal_year ? ` · ${lastReview.fiscal_year}年` : ""}
                  {lastReview.pending_findings != null
                    ? ` · 剩余 ${lastReview.pending_findings} 条待判定`
                    : ""}
                </div>
              </div>
              <Link
                href={reviewDetailPath(lastReview.job_id, returnTo) as Route}
                onClick={() =>
                  saveReviewSequence(
                    buildSequenceStartingAt(sequenceJobIds, lastReview.job_id!, false),
                    returnTo,
                  )
                }
                className="shrink-0 rounded-md bg-primary-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-primary-700"
              >
                继续复核 →
              </Link>
            </div>
          ) : null}

          <div className="mt-4 flex flex-wrap items-center gap-1.5">
            {STATUS_TABS.map((status) => {
              const count = countForTab(status);
              const active = filters.status === status;
              return (
                <button
                  key={status}
                  type="button"
                  onClick={() => update({ status })}
                  aria-pressed={active}
                  data-testid={`gbc-review-list-status-${status}`}
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium transition ${
                    active
                      ? "border-primary-600 bg-primary-50 text-primary-800"
                      : "border-slate-200 bg-white text-slate-600 hover:bg-surface-50 hover:text-slate-900"
                  }`}
                >
                  <span>{REVIEW_LIST_LABELS[status]}</span>
                  {count !== null ? (
                    <span
                      className={`rounded px-1.5 py-0.2 font-mono text-[11px] ${
                        active
                          ? "bg-primary-100 text-primary-800"
                          : "bg-surface-100 text-slate-500"
                      }`}
                    >
                      {count}
                    </span>
                  ) : null}
                </button>
              );
            })}
          </div>

          <div className="mt-3 flex flex-wrap items-center gap-2">
            <input
              value={filters.keyword}
              onChange={(event) => update({ keyword: event.target.value })}
              placeholder="搜索文件名、部门或单位"
              aria-label="搜索复核材料"
              data-testid="gbc-review-list-search"
              className="min-w-[200px] flex-1 rounded-md border border-border bg-white px-3 py-1.5 text-sm text-slate-800"
            />
            <select
              value={filters.year}
              onChange={(event) => update({ year: event.target.value })}
              aria-label="按自然年度筛选"
              data-testid="gbc-review-list-year"
              className="rounded-md border border-border bg-white px-3 py-1.5 text-sm text-slate-700"
            >
              <option value="">全部年度</option>
              {years.map((year) => (
                <option key={year} value={String(year)}>
                  {year} 年度（{year}预算/{year - 1}决算）
                </option>
              ))}
              <option value="unknown">年度未识别到</option>
            </select>
            {organizations.length > 0 ? (
              <select
                value={filters.organization}
                onChange={(event) =>
                  update({ organization: event.target.value })
                }
                aria-label="按部门单位筛选"
                data-testid="gbc-review-list-org"
                className="max-w-[200px] rounded-md border border-border bg-white px-3 py-1.5 text-sm text-slate-700"
              >
                <option value="">全部单位</option>
                {organizations.map((org) => (
                  <option key={org.id} value={org.id}>
                    {org.name}
                  </option>
                ))}
              </select>
            ) : null}
            <select
              value={filters.kind}
              onChange={(event) => update({ kind: event.target.value })}
              aria-label="按文种筛选"
              data-testid="gbc-review-list-kind"
              className="rounded-md border border-border bg-white px-3 py-1.5 text-sm text-slate-700"
            >
              <option value="all">全部文种</option>
              <option value="budget">预算公开</option>
              <option value="final">决算公开</option>
            </select>
            <select
              value={effectiveFilters.sort ?? "severity"}
              onChange={(event) =>
                update({ sort: event.target.value as ReviewListSort })
              }
              aria-label="排序方式"
              data-testid="gbc-review-list-sort"
              className="rounded-md border border-border bg-white px-3 py-1.5 text-sm text-slate-700"
            >
              <option value="severity">严重问题多的优先</option>
              <option value="updated">最近更新优先</option>
            </select>
          </div>

          {data ? (
            visible.length === 0 ? (
              <div
                className="mt-4 rounded-lg border border-dashed border-slate-300 bg-white p-10 text-center text-sm text-slate-500"
                data-testid="gbc-review-list-empty"
              >
                当前筛选条件下没有复核材料。
              </div>
            ) : (
              <div className="mt-4 overflow-x-auto rounded-lg border border-border bg-white">
                <table
                  className="w-full text-left text-sm"
                  data-testid="gbc-review-list-table"
                >
                  <thead className="border-b border-border bg-surface-50 text-xs text-slate-500">
                    <tr>
                      <th className="px-4 py-3 font-medium">材料</th>
                      <th className="px-4 py-3 font-medium">待判定问题</th>
                      <th className="px-4 py-3 font-medium">进度</th>
                      <th className="px-4 py-3 font-medium">状态</th>
                      <th className="px-4 py-3 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visible.map((item) => {
                      const title =
                        item.organization_name ||
                        item.filename ||
                        item.job_id ||
                        item.item_id;
                      const yearText =
                        item.fiscal_year != null
                          ? `${item.fiscal_year}年`
                          : "年度未识别";
                      const subline = [
                        yearText,
                        reportKindLabel(item.report_kind),
                        item.filename && item.organization_name
                          ? item.filename
                          : "",
                        item.pages ? `${item.pages} 页` : "",
                      ]
                        .filter(Boolean)
                        .join(" · ");

                      const severityCounts = item.pending_by_severity ?? {};
                      const hasSeverityBreakdown = REVIEW_SEVERITY_ORDER.some(
                        (bucket) => Number(severityCounts[bucket] ?? 0) > 0
                      );

                      const totalFindings = item.total_findings ?? null;
                      const decidedFindings = item.decided_findings ?? 0;
                      const pct =
                        totalFindings && totalFindings > 0
                          ? Math.min(
                              100,
                              Math.round(
                                (decidedFindings / totalFindings) * 100
                              )
                            )
                          : item.review_status === "completed"
                            ? 100
                            : 0;

                      const canPreview = Boolean(item.slot_id);
                      const isRowSelected = previewItem?.item_id === item.item_id;
                      const isDoneOrReadonly =
                        item.review_status === "completed" || item.review_status === "history_only";

                      return (
                        <tr
                          key={item.item_id}
                          onClick={() => {
                            if (canPreview) setPreviewItem(item);
                          }}
                          data-testid={`gbc-review-list-row-${item.job_id}`}
                          className={`border-b border-border last:border-0 transition ${
                            isRowSelected
                              ? "bg-primary-50"
                              : canPreview
                                ? "cursor-pointer hover:bg-primary-50/70"
                                : ""
                          }`}
                        >
                          <td className="px-4 py-3">
                            <div className="font-medium text-slate-900">
                              {title}
                            </div>
                            <div className="mt-0.5 text-xs text-slate-500">
                              {subline}
                            </div>
                          </td>
                          <td className="px-4 py-3">
                            {item.review_status === "completed" ? (
                              <span className="text-xs text-slate-400">—</span>
                            ) : hasSeverityBreakdown ? (
                              <div className="flex flex-wrap gap-1.5">
                                {REVIEW_SEVERITY_ORDER.map((bucket) => {
                                  const count = Number(
                                    severityCounts[bucket] ?? 0
                                  );
                                  if (count <= 0) return null;
                                  const style = getReviewSeverityStyle(bucket);
                                  return (
                                    <span
                                      key={bucket}
                                      className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-xs font-medium ${style.pillClass}`}
                                    >
                                      <span className={`h-1.5 w-1.5 rounded-full ${style.dotClass}`} />
                                      {style.label} {count}
                                    </span>
                                  );
                                })}
                              </div>
                            ) : item.pending_findings != null ? (
                              <span className="text-xs font-medium text-slate-700">
                                {item.pending_findings > 0
                                  ? `${item.pending_findings} 条待处理`
                                  : "0 条待处理"}
                              </span>
                            ) : (
                              <span className="text-xs text-slate-400">—</span>
                            )}
                          </td>
                          <td className="min-w-[140px] px-4 py-3">
                            {totalFindings != null && totalFindings > 0 ? (
                              <div>
                                <div className="flex items-center justify-between text-xs text-slate-600">
                                  <span className="font-mono tabular-nums">
                                    {decidedFindings}/{totalFindings}
                                  </span>
                                  <span className="text-[11px] text-slate-400">
                                    {pct}%
                                  </span>
                                </div>
                                <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-surface-100">
                                  <div
                                    className="h-full rounded-full bg-primary-600 transition-all"
                                    style={{ width: `${pct}%` }}
                                  />
                                </div>
                              </div>
                            ) : (
                              <span className="text-xs text-slate-500">
                                {item.pending_checks != null
                                  ? `${item.pending_checks} 项待核`
                                  : formatShortTime(item.updated_at)}
                              </span>
                            )}
                          </td>
                          <td className="whitespace-nowrap px-4 py-3">
                            <Badge
                              tone={STATUS_BADGE_TONES[item.review_status]}
                            >
                              {REVIEW_LIST_LABELS[item.review_status]}
                            </Badge>
                            {item.reviewer ? (
                              <div className="mt-1 text-[11px] text-slate-400">
                                {item.reviewer}
                              </div>
                            ) : null}
                          </td>
                          <td
                            className="whitespace-nowrap px-4 py-3 text-right"
                            onClick={(event) => event.stopPropagation()}
                          >
                            {item.job_id ? (
                              <div className="inline-flex items-center gap-2">
                                {item.review_status === "completed" ? (
                                  <button
                                    type="button"
                                    disabled={exportingJobId === item.job_id}
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      void handleExportItemZip(item);
                                    }}
                                    title={REVIEWED_BUNDLE_COPY.bundleContentsHint}
                                    data-testid={`gbc-review-list-export-${item.job_id}`}
                                    className="inline-flex items-center rounded-md border border-primary-300 bg-primary-50 px-2.5 py-1 text-xs font-medium text-primary-800 transition hover:bg-primary-100 disabled:cursor-not-allowed disabled:opacity-60"
                                  >
                                    {exportingJobId === item.job_id
                                      ? "导出中…"
                                      : REVIEWED_BUNDLE_COPY.bundleButtonLabel}
                                  </button>
                                ) : null}
                                <Link
                                  href={
                                    reviewDetailPath(
                                      item.job_id,
                                      returnTo
                                    ) as Route
                                  }
                                  onClick={() =>
                                    saveReviewSequence(
                                      buildSequenceStartingAt(
                                        sequenceJobIds,
                                        item.job_id!,
                                        !isReviewTodo(item),
                                      ),
                                      returnTo,
                                    )
                                  }
                                  data-testid={`gbc-review-list-open-${item.job_id}`}
                                  className={`inline-flex items-center rounded-md border px-3 py-1 text-xs font-semibold transition ${
                                    isDoneOrReadonly
                                      ? "border-slate-300 bg-white text-slate-700 hover:bg-surface-50"
                                      : "border-primary-600 bg-primary-600 text-white hover:bg-primary-700"
                                  }`}
                                >
                                  {item.review_status === "history_only"
                                    ? "查看"
                                    : item.review_status === "completed"
                                      ? "查看结论"
                                      : item.review_status === "in_progress"
                                        ? "继续复核"
                                        : "开始复核"}
                                </Link>
                              </div>
                            ) : (
                              <span className="text-xs text-slate-400">
                                等待任务
                              </span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )
          ) : loading ? (
            <div className="mt-4 rounded-lg border border-border bg-white p-8 text-center text-sm text-slate-500">
              正在加载人工复核清单…
            </div>
          ) : null}

          <p className="mt-3 text-xs text-slate-500">
            提示：单击行可预览问题概要；“开始连续复核”按当前筛选和排序依次打开材料，完成一份自动提示进入下一份。
          </p>

          {data && pageCount > 1 ? (
            <div className="mt-4 flex items-center justify-between text-xs text-slate-600">
              <span>
                第 {currentPage} / {pageCount} 页（共 {data.total} 份）
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={currentPage <= 1}
                  onClick={() => update({ page: currentPage - 1 })}
                  className="rounded border border-slate-300 bg-white px-2.5 py-1 hover:bg-surface-50 disabled:opacity-40"
                >
                  上一页
                </button>
                <button
                  type="button"
                  disabled={currentPage >= pageCount}
                  onClick={() => update({ page: currentPage + 1 })}
                  className="rounded border border-slate-300 bg-white px-2.5 py-1 hover:bg-surface-50 disabled:opacity-40"
                >
                  下一页
                </button>
              </div>
            </div>
          ) : null}
        </>
      )}

      <ReviewPreviewDrawer
        slotId={previewItem?.slot_id ?? null}
        initialItem={previewItem}
        returnTo={returnTo}
        onBeforeNavigate={(jid) =>
          saveReviewSequence(
            buildSequenceStartingAt(
              sequenceJobIds,
              jid,
              previewItem ? !isReviewTodo(previewItem) : false,
            ),
            returnTo,
          )
        }
        onClose={() => setPreviewItem(null)}
      />
    </div>
  );
}
