/**
 * HistoryPage：Task 8.2 任务历史页——终态任务检索与报告下载。
 *
 * 复用：
 * - WorkbenchQueueTable（通过新增的 renderRowActions 可选 prop 在操作列
 *   渲染报告下载入口，默认行为不变，工作台/处理队列页零影响）；
 * - 与处理队列页完全一致的筛选器与排序，外加只看终态任务；筛选、排序、分页由
 *   /api/jobs?view=page&scope=finished 在服务端完成（口径同 filterHistoryJobs），
 *   后端未升级时回退到本地同口径计算；
 * - OrganizationFilterSelect。
 *
 * 报告下载接既有 /api/reports/download（支持 pdf/cvs/json 三种格式，
 * require_job_access 鉴权由后端负责，前端只构造 URL）。
 * 终态口径：completed / review_required / failed（isUiTaskFinished 同源），
 * queued / processing 还在跑，不属于历史。
 */
"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { SectionTitle } from "@/components/ui";
import { publishJobCounts } from "@/lib/jobListEvents";
import { resolvePollingDecisionFromActivity } from "@/lib/jobPolling";
import type { JobSummaryRecord } from "@/lib/uiAdapters";

import {
  DEFAULT_QUEUE_FILTERS,
  QUEUE_SORT_LABELS,
  QUEUE_STAGE_FILTER_LABELS,
  type QueuePageFilters,
  type QueueReportKindFilter,
  type QueueSortKey,
  type QueueStageFilter,
} from "../queue/queuePageAdapters";
import { OrganizationFilterSelect } from "../workspace/OrganizationFilterSelect";
import { PollRefreshStatus } from "../workspace/PollRefreshStatus";
import { WorkbenchQueueTable } from "../workspace/WorkbenchQueueTable";
import { useJobPageLoader } from "../workspace/useJobPageLoader";
import { useJobPolling } from "../workspace/useJobPolling";
import type { WorkbenchStatusFilter } from "../workspace/workbenchAdapters";
import {
  REPORT_DOWNLOAD_FORMATS,
  buildHistoryPageViewLocally,
  buildReportDownloadUrl,
  historyPageQuery,
  terminalCountFromStatusCounts,
} from "./historyPageAdapters";

const PAGE_SIZE = 20;

const STATUS_FILTER_OPTIONS: Array<{ value: WorkbenchStatusFilter; label: string }> = [
  { value: "all", label: "全部状态" },
  { value: "review_required", label: "待人工复核" },
  { value: "failed", label: "处理失败" },
  { value: "completed", label: "已完成" },
  // 注意：analyzing 不在选项里——任务历史只检索终态任务（isUiTaskFinished），
  // "正在处理"的任务请去处理队列页看。
];

const KIND_FILTER_OPTIONS: Array<{ value: QueueReportKindFilter; label: string }> = [
  { value: "all", label: "全部类型" },
  { value: "budget", label: "部门预算" },
  { value: "final", label: "部门决算" },
  { value: "unknown", label: "待复核（未识别）" },
];

const SORT_OPTIONS: Array<{ value: QueueSortKey; label: string }> = (
  Object.keys(QUEUE_SORT_LABELS) as QueueSortKey[]
).map((key) => ({ value: key, label: QUEUE_SORT_LABELS[key] }));

const STAGE_OPTIONS: Array<{ value: QueueStageFilter; label: string }> = (
  Object.keys(QUEUE_STAGE_FILTER_LABELS) as QueueStageFilter[]
).map((key) => ({ value: key, label: QUEUE_STAGE_FILTER_LABELS[key] }));

interface HistoryQueryKey {
  filters: QueuePageFilters;
  sortKey: QueueSortKey;
  page: number;
}

const toHistoryQuery = (key: HistoryQueryKey) => historyPageQuery(key.filters, key.sortKey, key.page, PAGE_SIZE);
const buildHistoryLocally = (jobs: JobSummaryRecord[], key: HistoryQueryKey) =>
  buildHistoryPageViewLocally(jobs, key.filters, key.sortKey, key.page, PAGE_SIZE);

export function HistoryPage() {
  const [filters, setFilters] = useState<QueuePageFilters>(DEFAULT_QUEUE_FILTERS);
  const [sortKey, setSortKey] = useState<QueueSortKey>("updated_desc");
  const [page, setPage] = useState(1);

  /** 修复 1：任务历史页同样接轮询——终态任务列表需要感知"还在跑的任务跑完了"
   *  （跑完才会出现在历史里）。只取当前一页加全量汇总；失败时抛错（由轮询层上报
   *  并继续重试），保持旧数据。 */
  const loader = useJobPageLoader<HistoryQueryKey>({
    initialKey: { filters, sortKey, page },
    toQuery: toHistoryQuery,
    buildLocally: buildHistoryLocally,
    onLoaded: (next) => publishJobCounts({ total: next.job_total, status_counts: next.status_counts, activity: next.activity }),
    onPageClamped: setPage,
  });
  const { view, viewRef } = loader;

  const polling = useJobPolling({
    fetcher: loader.load,
    decide: useCallback(() => resolvePollingDecisionFromActivity(viewRef.current?.activity), [viewRef]),
  });
  const refreshNow = polling.refreshNow;

  // 筛选、排序或翻页后重新取数；关键词输入稍作停顿再请求，避免每敲一个字打一次后端。
  const { keyRef, setKey } = loader;
  const lastKeywordRef = useRef(filters.keyword);
  useEffect(() => {
    const current = keyRef.current;
    if (current.filters === filters && current.sortKey === sortKey && current.page === page) return;
    const delay = filters.keyword !== lastKeywordRef.current ? 300 : 0;
    lastKeywordRef.current = filters.keyword;
    const timer = window.setTimeout(() => {
      setKey({ filters, sortKey, page });
      refreshNow();
    }, delay);
    return () => window.clearTimeout(timer);
  }, [filters, sortKey, page, keyRef, setKey, refreshNow]);

  const availableYears = view?.years ?? [];
  const terminalCount = terminalCountFromStatusCounts(view?.status_counts);

  const updateFilters = useCallback((patch: Partial<QueuePageFilters>) => {
    setFilters((prev) => ({ ...prev, ...patch }));
    setPage(1);
  }, []);

  const renderDownloadActions = useCallback((job: JobSummaryRecord) => {
    const jobId = String(job.job_id ?? "");
    return (
      <span
        className="inline-flex items-center gap-1"
        data-testid={`gbc-history-download-${jobId}`}
      >
        {REPORT_DOWNLOAD_FORMATS.map((format) => (
          <a
            key={format}
            href={buildReportDownloadUrl(jobId, format)}
            aria-label={`下载任务 ${jobId} 的 ${format.toUpperCase()} 报告`}
            data-testid={`gbc-history-download-${jobId}-${format}`}
            className="rounded-md border border-border px-2 py-1 text-xs font-medium text-slate-600 transition-colors hover:border-primary-300 hover:bg-primary-50 hover:text-primary-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
          >
            {format.toUpperCase()}
          </a>
        ))}
      </span>
    );
  }, []);

  return (
    <div className="p-8" data-testid="gbc-history-page">
      <SectionTitle
        title="任务历史"
        desc={`已完成、待人工复核与失败任务的检索；每个任务可下载 PDF / CSV / JSON 格式报告（${terminalCount === null ? "正在统计终态任务" : `当前共 ${terminalCount} 个终态任务`}）。`}
      />

      <div
        className="mt-4 rounded-md border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900"
        data-testid="gbc-history-compat-notice"
      >
        <p className="font-medium">任务历史已退出一级业务导航。</p>
        <p className="mt-1">
          查找历史材料请使用「材料台账」或顶部全局搜索；单份材料的历史分析请进入
          「材料详情 → 处理记录」。
        </p>
        <p className="mt-1 text-amber-800">
          本页面暂作为兼容 / 运维任务历史入口保留（未关联到材料槽位的历史任务只能在这里查到）。
        </p>
      </div>

      <div className="mt-6 mb-3 flex flex-wrap items-center gap-2">
        <input
          value={filters.keyword}
          onChange={(event) => updateFilters({ keyword: event.target.value })}
          placeholder="搜索文件名、组织或任务 ID"
          data-testid="gbc-history-search"
          className="min-w-[220px] flex-1 rounded-md border border-border bg-white px-3 py-2 text-sm text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
        />
        <select
          value={filters.status}
          onChange={(event) => updateFilters({ status: event.target.value as WorkbenchStatusFilter })}
          data-testid="gbc-history-status-filter"
          aria-label="按状态筛选"
          className="rounded-md border border-border bg-white px-3 py-2 text-sm text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
        >
          {STATUS_FILTER_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
        <select
          value={filters.year}
          onChange={(event) => updateFilters({ year: event.target.value })}
          data-testid="gbc-history-year-filter"
          aria-label="按自然年度筛选"
          className="rounded-md border border-border bg-white px-3 py-2 text-sm text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
        >
          <option value="">全部年度</option>
          {availableYears.map((year) => (
            <option key={year} value={String(year)}>
              {year} 年度
            </option>
          ))}
          <option value="unresolved">未识别到</option>
        </select>
        <select
          value={filters.reportKind}
          onChange={(event) =>
            updateFilters({ reportKind: event.target.value as QueueReportKindFilter })
          }
          data-testid="gbc-history-kind-filter"
          aria-label="按文档类型筛选"
          className="rounded-md border border-border bg-white px-3 py-2 text-sm text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
        >
          {KIND_FILTER_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
        <select
          value={filters.stage}
          onChange={(event) => updateFilters({ stage: event.target.value as QueueStageFilter })}
          data-testid="gbc-history-stage-filter"
          aria-label="按失败阶段筛选"
          className="rounded-md border border-border bg-white px-3 py-2 text-sm text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
        >
          {STAGE_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
        <OrganizationFilterSelect
          value={filters.organizationId}
          onChange={(organizationId) => updateFilters({ organizationId })}
          data-testid="gbc-history-org-filter"
        />
        <select
          value={sortKey}
          onChange={(event) => {
            setSortKey(event.target.value as QueueSortKey);
            setPage(1);
          }}
          data-testid="gbc-history-sort"
          aria-label="排序方式"
          className="rounded-md border border-border bg-white px-3 py-2 text-sm text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
        >
          {SORT_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </div>

      <div className="mb-3 flex items-center justify-between text-sm text-slate-500">
        <span data-testid="gbc-history-result-count">
          {view ? `共 ${view.total} 个终态任务（总 ${view.job_total} 个任务）` : "正在统计任务…"}
        </span>
        <PollRefreshStatus
          lastSyncedAt={polling.lastSyncedAt}
          lastErrorMessage={polling.lastErrorMessage}
          isRefreshing={polling.isManualRefreshing}
          onRefresh={polling.refreshNow}
          testIdPrefix="gbc-history-refresh"
        />
        {view && view.page_count > 1 ? (
          <span data-testid="gbc-history-pagination-info">
            第 {view.page} / {view.page_count} 页
          </span>
        ) : null}
      </div>

      {view === null ? (
        <div
          className="rounded-card border border-dashed border-border bg-white p-8 text-center text-sm text-slate-500"
          data-testid={loader.error ? "gbc-history-load-failed" : "gbc-history-loading"}
        >
          {loader.error ?? "正在加载任务历史…"}
        </div>
      ) : (
        <WorkbenchQueueTable
          jobs={view.items}
          onReanalyze={() => {
            // 历史页的操作列渲染下载入口（renderRowActions），此回调不会被触发，
            // 但 prop 保持必填以兼容组件签名。
          }}
          renderRowActions={renderDownloadActions}
        />
      )}

      {view && view.page_count > 1 ? (
        <div className="mt-4 flex items-center justify-end gap-2" data-testid="gbc-history-pagination">
          <button
            type="button"
            onClick={() => setPage((prev) => Math.max(1, prev - 1))}
            disabled={view.page <= 1}
            data-testid="gbc-history-prev-page"
            className="rounded-md border border-border bg-white px-3 py-1.5 text-sm text-slate-600 transition-colors hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
          >
            上一页
          </button>
          <button
            type="button"
            onClick={() => setPage((prev) => Math.min(view.page_count, prev + 1))}
            disabled={view.page >= view.page_count}
            data-testid="gbc-history-next-page"
            className="rounded-md border border-border bg-white px-3 py-1.5 text-sm text-slate-600 transition-colors hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
          >
            下一页
          </button>
        </div>
      ) : null}
    </div>
  );
}

export default HistoryPage;
