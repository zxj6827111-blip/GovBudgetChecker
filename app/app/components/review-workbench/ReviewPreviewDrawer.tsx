"use client";

import Link from "next/link";
import type { Route } from "next";
import { useEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@/components/ui";
import { REVIEWED_BUNDLE_COPY, executeZipDownload } from "@/lib/reportExport";
import { reviewedBundleDownloadUrl } from "@/lib/reportVersion";
import {
  reviewDetailPath,
  type ReviewListItem,
} from "./reviewListAdapters";
import {
  getReviewSeverityStyle,
  REVIEW_SEVERITY_ORDER,
  reviewSeverityRank,
} from "./reviewSeverityTokens";

export interface ReviewPreviewFindingItem {
  id: string;
  num: number;
  rule_id: string | null;
  severity: string;
  page: number | null;
  title: string;
  status: string;
}

export interface ReviewPreviewData {
  slot_id: string;
  job_id: string | null;
  review_status?: string | null;
  organization_name: string | null;
  fiscal_year: string | null;
  report_kind: string | null;
  filename: string | null;
  pages: number | number[] | null;
  problem_pages?: number[];
  pending_by_severity: Record<string, number>;
  total_findings: number;
  decided_findings: number;
  reference_count: number;
  items: ReviewPreviewFindingItem[];
}

export interface ReviewPreviewDrawerProps {
  slotId: string | null;
  initialItem?: ReviewListItem | null;
  returnTo: string;
  onBeforeNavigate?: (jobId: string) => void;
  onClose: () => void;
}

function reportKindLabel(kind: string | null | undefined): string {
  if (!kind || kind === "unknown") return "";
  if (kind === "budget") return "预算公开";
  if (kind === "final") return "决算公开";
  return kind;
}

function previewStatusLabel(status: string): {
  label: string;
  textClass: string;
} {
  if (status === "confirmed") {
    return { label: "✓ 已确认是问题", textClass: "text-danger-700" };
  }
  if (status === "no_issue") {
    return { label: "✗ 已判误报", textClass: "text-slate-500" };
  }
  return { label: "待判定", textClass: "text-warning-700" };
}

export function ReviewPreviewDrawer({
  slotId,
  initialItem = null,
  returnTo,
  onBeforeNavigate,
  onClose,
}: ReviewPreviewDrawerProps) {
  const [data, setData] = useState<ReviewPreviewData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isExportingZip, setIsExportingZip] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const activeSlotRef = useRef<string | null>(slotId);
  const exportSeqRef = useRef(0);
  const exportAbortRef = useRef<AbortController | null>(null);
  activeSlotRef.current = slotId;

  useEffect(() => {
    exportAbortRef.current?.abort();
    exportAbortRef.current = null;
    exportSeqRef.current += 1;
    activeSlotRef.current = slotId;
    setExportError(null);
    setIsExportingZip(false);
    if (!slotId) {
      setData(null);
      setError(null);
      setLoading(false);
      return;
    }

    let cancelled = false;
    setLoading(true);
    setError(null);
    fetch(`/api/reviews/${encodeURIComponent(slotId)}/preview`, {
      cache: "no-store",
    })
      .then(async (res) => {
        const body = await res.json().catch(() => null);
        if (!res.ok || !body?.ok) {
          throw new Error(body?.detail || `HTTP ${res.status}`);
        }
        if (!cancelled) {
          setData(body.data as ReviewPreviewData);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "加载材料预览失败");
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [slotId]);

  useEffect(() => {
    return () => {
      exportAbortRef.current?.abort();
      exportAbortRef.current = null;
      exportSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    if (!slotId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [slotId, onClose]);

  const sortedItems = useMemo(() => {
    if (!data?.items) return [];
    return [...data.items].sort((a, b) => {
      const rankDiff =
        reviewSeverityRank(a.severity) - reviewSeverityRank(b.severity);
      if (rankDiff !== 0) return rankDiff;
      return a.num - b.num;
    });
  }, [data?.items]);

  const problemPages = useMemo(() => {
    if (Array.isArray(data?.problem_pages) && data.problem_pages.length > 0) {
      return data.problem_pages;
    }
    if (Array.isArray(data?.pages) && data.pages.length > 0) {
      return data.pages;
    }
    const pageSet = new Set<number>();
    for (const item of data?.items ?? []) {
      if (typeof item.page === "number" && item.page > 0) pageSet.add(item.page);
    }
    return Array.from(pageSet).sort((a, b) => a - b);
  }, [data?.items, data?.pages, data?.problem_pages]);

  if (!slotId) return null;

  const displayName =
    data?.organization_name ||
    initialItem?.organization_name ||
    data?.filename ||
    initialItem?.filename ||
    "材料预览";
  const fiscalYear = data?.fiscal_year || initialItem?.fiscal_year || "";
  const reportKind = reportKindLabel(data?.report_kind || initialItem?.report_kind);
  const totalPages = typeof data?.pages === "number" ? data.pages : (initialItem?.pages ?? null);
  const metaParts = [
    fiscalYear ? `${fiscalYear}年` : "",
    reportKind,
    totalPages ? `${totalPages} 页` : "",
  ].filter(Boolean);
  const jobId = data?.job_id || initialItem?.job_id || null;
  const resolvedReviewStatus = data?.review_status ?? initialItem?.review_status ?? null;
  const isCompletedMaterial = resolvedReviewStatus === "completed";
  const canExportReviewedBundle = isCompletedMaterial;

  const handleExportZip = async () => {
    const targetSlotId = slotId;
    if (!jobId || !targetSlotId || isExportingZip) return;
    const seq = ++exportSeqRef.current;
    exportAbortRef.current?.abort();
    const controller = new AbortController();
    exportAbortRef.current = controller;
    const isStale = () =>
      controller.signal.aborted ||
      activeSlotRef.current !== targetSlotId ||
      exportSeqRef.current !== seq;
    setIsExportingZip(true);
    setExportError(null);
    try {
      const safeName = (displayName || jobId).replace(/[\\/:*?"<>|\s]+/g, "_");
      const result = await executeZipDownload({
        url: reviewedBundleDownloadUrl(jobId),
        fallbackFilename: `${safeName}.zip`,
        signal: controller.signal,
        shouldAbort: isStale,
      });
      if (isStale()) return;
      if (!result.ok && !result.aborted) {
        setExportError(result.message);
      }
    } finally {
      if (exportAbortRef.current === controller) {
        exportAbortRef.current = null;
      }
      if (!isStale()) {
        setIsExportingZip(false);
      }
    }
  };
  const severityCounts =
    data?.pending_by_severity || initialItem?.pending_by_severity || {};
  const totalFindings =
    data?.total_findings ??
    initialItem?.total_findings ??
    initialItem?.pending_findings ??
    0;
  const decidedFindings =
    data?.decided_findings ?? initialItem?.decided_findings ?? 0;

  return (
    <div
      className="fixed inset-0 z-40 flex justify-end bg-slate-900/30"
      data-testid="gbc-review-preview-drawer"
      onClick={onClose}
    >
      <aside
        role="dialog"
        aria-modal="true"
        aria-label={`${displayName} 复核预览`}
        className="flex h-full w-full max-w-[460px] flex-col border-l border-slate-200 bg-white shadow-card"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-200 px-5 py-4">
          <div className="min-w-0">
            <h2 className="truncate text-base font-semibold text-slate-900">
              {displayName}
            </h2>
            <p className="mt-0.5 truncate text-xs text-slate-500">
              {metaParts.length > 0 ? metaParts.join(" · ") : "待复核材料"}
              {data?.filename ? ` · ${data.filename}` : ""}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭预览"
            data-testid="gbc-review-preview-close"
            className="rounded border border-slate-200 px-2 py-1 text-xs font-medium text-slate-600 transition hover:bg-slate-100 hover:text-slate-900"
          >
            ✕
          </button>
        </div>

        <div className="border-b border-slate-200 bg-surface-100 px-5 py-3">
          <div className="flex items-center justify-between gap-2 text-xs text-slate-600">
            <span>
              已判定{" "}
              <strong className="font-semibold tabular-nums text-slate-900">
                {decidedFindings} / {totalFindings}
              </strong>
            </span>
            {problemPages.length > 0 ? (
              <span className="truncate text-slate-500">
                涉及页码：{problemPages.slice(0, 6).map((p) => `P${p}`).join(" ")}
                {problemPages.length > 6 ? " …" : ""}
              </span>
            ) : null}
          </div>
          <div className="mt-2 flex flex-wrap gap-1.5">
            {REVIEW_SEVERITY_ORDER.map((bucket) => {
              const count = Number(severityCounts[bucket] ?? 0);
              if (count <= 0) return null;
              const style = getReviewSeverityStyle(bucket);
              return (
                <span
                  key={bucket}
                  className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium ${style.pillClass}`}
                >
                  <span className={`h-1.5 w-1.5 rounded-full ${style.dotClass}`} />
                  {style.label} {count}
                </span>
              );
            })}
            {REVIEW_SEVERITY_ORDER.every(
              (bucket) => Number(severityCounts[bucket] ?? 0) === 0
            ) ? (
              <Badge tone="done">暂无待判定问题</Badge>
            ) : null}
          </div>
          {canExportReviewedBundle && jobId ? (
            <p className="mt-2 text-xs text-primary-800">
              复核已完成，可打包下载（{REVIEWED_BUNDLE_COPY.bundleContentsHint}）
            </p>
          ) : null}
        </div>

        <div className="flex-1 overflow-y-auto px-5 py-4">
          {loading ? (
            <div className="space-y-2.5">
              {Array.from({ length: 4 }).map((_, index) => (
                <div
                  key={index}
                  className="h-12 animate-pulse rounded-lg border border-slate-200 bg-surface-100"
                />
              ))}
            </div>
          ) : error ? (
            <div className="rounded-lg border border-danger-200 bg-danger-50 p-3 text-xs text-danger-800">
              {error}
            </div>
          ) : sortedItems.length === 0 ? (
            <div className="rounded-lg border border-slate-200 bg-surface-100 p-4 text-center text-xs text-slate-500">
              该材料暂无问题条目。
            </div>
          ) : (
            <ul className="space-y-2">
              {sortedItems.map((item) => {
                const style = getReviewSeverityStyle(item.severity);
                const statusInfo = previewStatusLabel(item.status);
                const rowContent = (
                  <div className="flex items-start gap-2.5 rounded-lg border border-slate-200 bg-white px-3 py-2.5 transition hover:border-slate-300 hover:bg-surface-100">
                    <span
                      className={`mt-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold ${style.circleClass}`}
                    >
                      {item.num}
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate text-xs font-medium text-slate-900">
                          {item.title}
                        </span>
                        {item.page ? (
                          <span className="shrink-0 font-mono text-[11px] text-slate-500">
                            P{item.page}
                          </span>
                        ) : null}
                      </div>
                      <div className="mt-1 flex items-center justify-between gap-2 text-[11px]">
                        <span className="text-slate-500">
                          {style.label}
                          {item.rule_id ? ` · ${item.rule_id}` : ""}
                        </span>
                        <span className={`font-medium ${statusInfo.textClass}`}>
                          {statusInfo.label}
                        </span>
                      </div>
                    </div>
                  </div>
                );

                return (
                  <li key={item.id}>
                    {jobId ? (
                      <Link
                        href={
                          reviewDetailPath(
                            jobId,
                            returnTo,
                            undefined,
                            item.id
                          ) as Route
                        }
                        onClick={() => onBeforeNavigate?.(jobId)}
                      >
                        {rowContent}
                      </Link>
                    ) : (
                      rowContent
                    )}
                  </li>
                );
              })}
            </ul>
          )}

          {data && data.reference_count > 0 ? (
            <p className="mt-4 rounded-lg border border-slate-200 bg-surface-100 px-3 py-2 text-xs text-slate-500">
              另有 {data.reference_count} 条仅供参考（已通过核对，不影响完成）
            </p>
          ) : null}
        </div>

        {exportError ? (
          <div
            role="alert"
            data-testid="gbc-review-preview-export-error"
            className="border-t border-danger-200 bg-danger-50 px-5 py-2 text-xs text-danger-700"
          >
            {exportError}
          </div>
        ) : null}

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 bg-white px-5 py-3">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100"
          >
            关闭
          </button>
          <div className="flex flex-wrap items-center gap-2">
            {canExportReviewedBundle && jobId ? (
              <button
                type="button"
                disabled={isExportingZip}
                onClick={() => void handleExportZip()}
                data-testid="gbc-review-preview-export-zip"
                className="inline-flex items-center rounded-md border border-primary-300 bg-primary-50 px-3 py-1.5 text-xs font-medium text-primary-800 transition hover:bg-primary-100 disabled:cursor-not-allowed disabled:opacity-60"
              >
                {isExportingZip ? "导出中…" : REVIEWED_BUNDLE_COPY.bundleButtonLabel}
              </button>
            ) : null}
            {jobId ? (
              <Link
                href={reviewDetailPath(jobId, returnTo) as Route}
                onClick={() => onBeforeNavigate?.(jobId)}
                data-testid="gbc-review-preview-enter"
                className="inline-flex items-center rounded-md bg-primary-600 px-4 py-1.5 text-xs font-semibold text-white transition hover:bg-primary-700"
              >
                {isCompletedMaterial ? "查看结论 →" : "进入复核 →"}
              </Link>
            ) : (
              <span className="text-xs text-slate-400">暂无关联任务</span>
            )}
          </div>
        </div>
      </aside>
    </div>
  );
}
