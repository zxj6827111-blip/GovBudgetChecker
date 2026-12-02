"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, Download, History, Loader2, Package } from "lucide-react";

import {
  REVIEWED_BUNDLE_COPY,
  executeZipDownload,
  extractCompletedVersionExports,
  materialVersionsExportNotice,
  type CompletedVersionExport,
} from "@/lib/reportExport";
import {
  materialVersionsBundleDownloadUrl,
  reviewedBundleDownloadUrl,
} from "@/lib/reportVersion";
import type { MaterialVersion } from "./materialReportAdapters";

export interface MaterialVersionExportMenuProps {
  slotId: string | null | undefined;
  versionCount?: number | null;
  hasPreviousReview?: boolean;
  organizationName?: string | null;
  testId?: string;
  compact?: boolean;
  onError?: (message: string) => void;
}

function formatShortDate(value?: string | null): string {
  if (!value) return "时间未记录";
  const match = value.match(/(\d{4})-(\d{1,2})-(\d{1,2})/);
  if (match) {
    return `${match[1]}-${match[2].padStart(2, "0")}-${match[3].padStart(2, "0")}`;
  }
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date.toLocaleDateString("zh-CN") : "时间未记录";
}

export function MaterialVersionExportMenu({
  slotId,
  versionCount,
  hasPreviousReview = false,
  organizationName,
  testId = "material-report-version-exports",
  compact = false,
  onError,
}: MaterialVersionExportMenuProps) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [versions, setVersions] = useState<MaterialVersion[] | null>(null);
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [exportNotice, setExportNotice] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);

  const shouldShow = Boolean(slotId && ((versionCount ?? 1) > 1 || hasPreviousReview));

  const fetchHistory = useCallback(async () => {
    if (!slotId) return;
    setLoading(true);
    setLoadError(null);
    try {
      const response = await fetch(
        `/api/materials/reports/${encodeURIComponent(slotId)}/history`,
        { cache: "no-store" },
      );
      if (!response.ok) {
        throw new Error(`版本记录加载失败（HTTP ${response.status}）`);
      }
      const payload = (await response.json()) as { data?: { versions?: unknown } };
      if (!Array.isArray(payload?.data?.versions)) {
        throw new Error("版本记录响应无效");
      }
      setVersions(payload.data.versions as MaterialVersion[]);
    } catch (reason: unknown) {
      setLoadError(reason instanceof Error ? reason.message : "加载历次版本失败");
    } finally {
      setLoading(false);
    }
  }, [slotId]);

  useEffect(() => {
    if (!open) return;
    if (versions === null && !loading) {
      void fetchHistory();
    }
  }, [open, versions, loading, fetchHistory]);

  useEffect(() => {
    if (!open) return;
    const onDocumentClick = (event: MouseEvent) => {
      if (downloadingKey) return;
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !downloadingKey) {
        setOpen(false);
      }
    };
    document.addEventListener("click", onDocumentClick);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("click", onDocumentClick);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open, downloadingKey]);

  const completedVersions = useMemo<CompletedVersionExport[]>(
    () => (versions ? extractCompletedVersionExports(versions) : []),
    [versions],
  );

  if (!shouldShow || !slotId) return null;

  const safePrefix = (organizationName || slotId).replace(/[\\/:*?"<>|\s]+/g, "_");

  const handleDownloadVersion = async (item: CompletedVersionExport) => {
    if (downloadingKey) return;
    const key = item.reviewSessionId ?? `v-${item.documentVersionId}`;
    setDownloadingKey(key);
    setActionError(null);
    setExportNotice(null);
    try {
      const result = await executeZipDownload({
        url: reviewedBundleDownloadUrl(item.jobId, item.analysisRevision, item.versionTag, item.reviewSessionId),
        fallbackFilename: `${safePrefix}_${item.versionTag || `V${item.versionNumber}`}.zip`,
      });
      if (!result.ok) {
        setActionError(result.message);
        onError?.(result.message);
      }
    } finally {
      setDownloadingKey(null);
    }
  };

  const handleDownloadAllVersions = async () => {
    if (downloadingKey) return;
    setDownloadingKey("all");
    setActionError(null);
    setExportNotice(null);
    try {
      const result = await executeZipDownload({
        url: materialVersionsBundleDownloadUrl(slotId),
        fallbackFilename: `${safePrefix}_历次版本.zip`,
      });
      if (!result.ok) {
        setActionError(result.message);
        onError?.(result.message);
      } else {
        setExportNotice(materialVersionsExportNotice(result));
      }
    } finally {
      setDownloadingKey(null);
    }
  };

  return (
    <div ref={containerRef} className="relative inline-block">
      <button
        type="button"
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={() => setOpen((v) => !v)}
        data-testid={testId}
        title="查看并导出历次整改版本（V1/V2/...）的复核报告"
        className={`inline-flex items-center gap-1 rounded border border-border bg-white text-slate-700 hover:border-primary-300 hover:text-primary-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 ${
          compact ? "px-2 py-0.5 text-xs" : "px-2.5 py-1 text-xs font-medium"
        }`}
      >
        <History className="h-3.5 w-3.5" aria-hidden="true" />
        <span>
          历次版本{versionCount && versionCount > 1 ? `(${versionCount})` : ""}
        </span>
        <ChevronDown className="h-3 w-3" aria-hidden="true" />
      </button>

      {open ? (
        <div
          role="dialog"
          aria-label="历次已复核版本导出"
          data-testid="material-version-export-popover"
          className="absolute left-0 top-full z-30 mt-1.5 w-80 max-w-[calc(100vw-2rem)] rounded-card border border-border bg-white p-3 shadow-lg"
        >
          <div className="mb-2 flex items-center justify-between gap-2">
            <span className="text-xs font-semibold text-slate-800">
              历次已复核版本（{REVIEWED_BUNDLE_COPY.redBoxLabel} + 报告）
            </span>
          </div>

          {loading ? (
            <div className="flex items-center gap-2 py-3 text-xs text-slate-500">
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              <span>正在加载版本记录…</span>
            </div>
          ) : loadError ? (
            <div className="space-y-2 py-1 text-xs text-danger-700">
              <p role="alert">{loadError}</p>
              <button
                type="button"
                onClick={() => void fetchHistory()}
                className="text-primary-700 underline"
              >
                重试
              </button>
            </div>
          ) : completedVersions.length === 0 ? (
            <p className="py-2 text-xs text-slate-500">暂无已完成人工复核的历史版本。</p>
          ) : (
            <div className="space-y-2">
              <ul className="max-h-52 space-y-1.5 overflow-y-auto">
                {completedVersions.map((ver) => {
                  const rowKey = ver.reviewSessionId ?? `v-${ver.documentVersionId}`;
                  const busy = downloadingKey === rowKey;
                  return (
                    <li
                      key={rowKey}
                      className="flex items-center justify-between gap-2 rounded border border-border/80 bg-slate-50/70 px-2.5 py-2 text-xs"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5">
                          <span className="font-semibold text-slate-900">V{ver.versionNumber}</span>
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] ${
                              ver.isCurrent
                                ? "bg-primary-50 text-primary-700"
                                : "bg-slate-200/70 text-slate-600"
                            }`}
                          >
                            {ver.isCurrent ? "当前" : "历史"}
                          </span>
                          <span className="text-slate-500">{formatShortDate(ver.reviewedAt)}</span>
                        </div>
                        <p className="mt-0.5 truncate text-[11px] text-slate-500">
                          {typeof ver.confirmedCount === "number"
                            ? `确认 ${ver.confirmedCount} 项问题`
                            : "已复核"}
                        </p>
                      </div>
                      <button
                        type="button"
                        disabled={Boolean(downloadingKey)}
                        onClick={() => void handleDownloadVersion(ver)}
                        data-testid={`material-version-download-v${ver.versionNumber}`}
                        className="inline-flex shrink-0 items-center gap-1 rounded border border-primary-200 bg-primary-50 px-2 py-1 text-xs font-medium text-primary-700 hover:bg-primary-100 disabled:opacity-50"
                      >
                        <Download className="h-3 w-3" aria-hidden="true" />
                        {busy ? "导出中…" : "下载(.zip)"}
                      </button>
                    </li>
                  );
                })}
              </ul>

              {completedVersions.length >= 2 ? (
                <button
                  type="button"
                  disabled={Boolean(downloadingKey)}
                  onClick={() => void handleDownloadAllVersions()}
                  data-testid="material-report-export-all-versions"
                  className="flex w-full items-center justify-center gap-1.5 rounded-md border border-primary-600 bg-primary-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-primary-700 disabled:opacity-50"
                >
                  <Package className="h-3.5 w-3.5" aria-hidden="true" />
                  {downloadingKey === "all"
                    ? "正在打包全部版本…"
                    : `打包下载全部历次版本 (${completedVersions.length} 份 .zip)`}
                </button>
              ) : null}
            </div>
          )}

          {actionError ? (
            <p
              role="alert"
              data-testid="material-version-export-error"
              className="mt-2 rounded border border-danger-200 bg-danger-50 px-2 py-1 text-[11px] text-danger-700"
            >
              {actionError}
            </p>
          ) : null}
          {exportNotice ? (
            <p role="status" data-testid="material-version-export-notice" className="mt-2 rounded border border-border bg-slate-50 px-2 py-1 text-xs text-slate-800">
              {exportNotice}
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export default MaterialVersionExportMenu;
