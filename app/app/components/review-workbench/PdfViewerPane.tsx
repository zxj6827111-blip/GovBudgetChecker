/* eslint-disable @next/next/no-img-element */
/**
 * PdfViewerPane：审核工作台左栏原文 PDF 视图（Plan A Demo 1:1 还原）。
 *
 * 特性：
 * - 适应宽度（等比填满左栏，仅留 10px 内边距） / 整页（完整装入视口高度）双模式切换 + 手动 ± 缩放；
 * - 工具栏显示“本页 N 个问题 · 有问题的页：P#●●”，按严重度圆点标示，整页判定后变灰，点击跳页；
 * - 同页画出所有有定位框的问题编号标框（当前激活项实线加粗脉冲，其他项虚线可点击切换）；
 * - 当前激活问题的多处原文证据用蓝色虚线框与 A/B/C 方角标标注，右侧点击触发闪烁定位；
 * - 保留读取校正原页框选（regionPick）与相邻页静默预取逻辑。
 */
"use client";

import { useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";

import {
  getProblemOverlayLabelStyle,
  getProblemOverlayStyle,
} from "../task-review/problemPreview";
import {
  shouldDrawProblemOverlay,
  computeOverlayBoxAtScale,
  computePdfPrefetchPages,
  computeSiblingBadgeOffsets,
} from "./reviewWorkbenchAdapters";
import {
  formatEvidenceBadgeLabel,
  selectCardEvidenceRefs,
} from "./reviewReadingAdapters";
import { getReviewSeverityStyle } from "./reviewSeverityTokens";
import type { Problem } from "../../../lib/mock";
import { toPreviewBbox, usePageGeometry } from "@/lib/pageGeometry";

const MIN_SCALE_PERCENT = 50;
const MAX_SCALE_PERCENT = 200;
const SCALE_STEP_PERCENT = 25;
const DEFAULT_SCALE_PERCENT = 100;
const RENDER_SCALE_BASE = 1.6;
const PREFETCH_CACHE_LIMIT = 32;

const PROCESSED_STATUSES = new Set([
  "confirmed",
  "no_issue",
  "in_package",
  "verified_ok",
  "verified_issue",
  "not_applicable",
]);

export interface PdfProblemMarker {
  problem: Problem;
  num: number;
  status: string;
}

export interface PdfRelatedRef {
  key: string;
  page: number;
  bbox?: number[];
  tone: "total" | "item" | "blank_item" | "focus";
  badge?: string;
  label?: string;
  blankAsZero?: boolean;
  isSuspect?: boolean;
}

export interface PdfViewerPaneProps {
  jobId: string;
  totalPages: number | null;
  currentPage: number;
  onPageChange: (page: number) => void;
  highlightedProblem: Problem | null;
  leadingControls?: ReactNode;
  regionPick?: { active: boolean; label?: string } | null;
  onRegionPicked?: (region: { physical_page: number; bbox: number[] }) => void;
  onRegionPickCancel?: () => void;
  relatedRefs?: PdfRelatedRef[];
  locator?: { label: string; page: number } | null;
  focusSeq?: number;
  /** 本材料所有已编号问题，用于渲染页码指示点与同页可点击编号标记 */
  pageMarkers?: PdfProblemMarker[];
  onSelectProblem?: (problemId: string) => void;
  activeEvidenceRefKey?: string | null;
  evidenceFlashSeq?: number;
}

function invertAffine(matrix: number[] | null | undefined): ((x: number, y: number) => [number, number]) | null {
  if (!matrix || matrix.length !== 6 || matrix.some((value) => !Number.isFinite(value))) return null;
  const [a, b, c, d, e, f] = matrix;
  const det = a * d - b * c;
  if (Math.abs(det) < 1e-9) return null;
  const [A, B, C, D] = [d / det, -b / det, -c / det, a / det];
  const [E, F] = [(c * f - d * e) / det, (b * e - a * f) / det];
  return (x, y) => [A * x + C * y + E, B * x + D * y + F];
}

function buildPageImageUrl(jobId: string, page: number, renderScale: number): string {
  const params = new URLSearchParams({ page: String(page), scale: String(renderScale), padding: "0" });
  return `/api/files/${encodeURIComponent(jobId)}/preview?${params.toString()}`;
}

/** 紧贴文字行（如 native_text span）的高亮框向外舒展 3px/2px，避免边框线直接压在数字笔画上。 */
function getReadableOverlayStyle(box: { leftPct: number; topPct: number; widthPct: number; heightPct: number }): CSSProperties {
  if (box.heightPct < 2.6) {
    return {
      left: `calc(${box.leftPct}% - 3px)`,
      top: `calc(${box.topPct}% - 2px)`,
      width: `calc(${box.widthPct}% + 6px)`,
      height: `calc(${box.heightPct}% + 4px)`,
    };
  }
  return getProblemOverlayStyle(box);
}

export function PdfViewerPane({
  jobId,
  totalPages,
  currentPage,
  onPageChange,
  highlightedProblem,
  leadingControls,
  regionPick,
  onRegionPicked,
  onRegionPickCancel,
  relatedRefs,
  locator,
  focusSeq,
  pageMarkers = [],
  onSelectProblem,
  activeEvidenceRefKey,
  evidenceFlashSeq = 0,
}: PdfViewerPaneProps) {
  const [scalePercent, setScalePercent] = useState(DEFAULT_SCALE_PERCENT);
  const [fitMode, setFitMode] = useState<"width" | "page">("width");
  const [manualZoom, setManualZoom] = useState(false);
  const [loadedImage, setLoadedImage] = useState<{ url: string; width: number; height: number } | null>(null);
  const [imageLoadFailed, setImageLoadFailed] = useState(false);
  const [loadErrorKind, setLoadErrorKind] = useState<"auth" | "rate_limit" | "generic" | null>(null);
  const [retryNonce, setRetryNonce] = useState(0);
  const [pageInput, setPageInput] = useState(String(currentPage));
  const [pageInputError, setPageInputError] = useState("");
  const [pickStart, setPickStart] = useState<{ x: number; y: number } | null>(null);
  const [pickCurrent, setPickCurrent] = useState<{ x: number; y: number } | null>(null);
  const [relocateTick, setRelocateTick] = useState(0);
  const [showAllPageMarkers, setShowAllPageMarkers] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  const imageRef = useRef<HTMLImageElement>(null);
  const pageGeometry = usePageGeometry(jobId);

  const renderScale = (scalePercent / 100) * RENDER_SCALE_BASE;
  const imageUrl = useMemo(
    () => buildPageImageUrl(jobId, currentPage, renderScale),
    [jobId, currentPage, renderScale],
  );
  const latestImageUrlRef = useRef(imageUrl);
  latestImageUrlRef.current = imageUrl;
  const imageLoadFailedRef = useRef(imageLoadFailed);
  imageLoadFailedRef.current = imageLoadFailed;
  const prevTriggerRef = useRef<{ focusSeq: number | undefined; relocateTick: number }>({
    focusSeq,
    relocateTick,
  });

  useEffect(() => {
    setImageLoadFailed(false);
    setLoadErrorKind(null);
    setRetryNonce(0);
  }, [imageUrl]);

  useEffect(() => {
    const prev = prevTriggerRef.current;
    const triggered = prev.focusSeq !== focusSeq || prev.relocateTick !== relocateTick;
    prevTriggerRef.current = { focusSeq, relocateTick };
    if (triggered && imageLoadFailedRef.current) {
      setImageLoadFailed(false);
      setLoadErrorKind(null);
      setRetryNonce((value) => value + 1);
    }
  }, [focusSeq, relocateTick]);

  useEffect(() => {
    setPageInput(String(currentPage));
    setPageInputError("");
  }, [currentPage]);
  const prefetchedRef = useRef(new Map<string, { objectUrl: string; width: number | null; height: number | null }>());
  const naturalSizeMapRef = useRef(new Map<string, { width: number; height: number }>());
  const inFlightPrefetchRef = useRef(new Set<string>());
  const prefetchAbortRef = useRef<AbortController | null>(null);

  const cachedPrefetch = retryNonce === 0 ? (prefetchedRef.current.get(imageUrl) ?? null) : null;
  const cachedSize = naturalSizeMapRef.current.get(imageUrl) ?? null;
  const naturalSize = loadedImage?.url === imageUrl ? loadedImage : cachedSize;
  const imageLoading = !imageLoadFailed && naturalSize === null;
  const imageSrc = cachedPrefetch?.objectUrl ?? imageUrl;
  const effectiveImageSrc = retryNonce > 0 ? `${imageUrl}&_r=${retryNonce}` : imageSrc;

  const triggerManualRetry = () => {
    naturalSizeMapRef.current.delete(imageUrl);
    const bad = prefetchedRef.current.get(imageUrl);
    if (bad) {
      URL.revokeObjectURL(bad.objectUrl);
      prefetchedRef.current.delete(imageUrl);
    }
    setImageLoadFailed(false);
    setLoadErrorKind(null);
    setRetryNonce((value) => value + 1);
  };

  const otherRelatedPages = useMemo(() => {
    const pages = new Set<number>();
    for (const ref of relatedRefs ?? []) {
      if (typeof ref.page === "number" && Number.isFinite(ref.page) && ref.page > 0 && ref.page !== currentPage) {
        pages.add(ref.page);
      }
    }
    return Array.from(pages).sort((a, b) => a - b);
  }, [currentPage, relatedRefs]);

  const prefetchTargetPages = useMemo(
    () =>
      computePdfPrefetchPages({
        currentPage,
        totalPages,
        pageMarkers,
        highlightedProblemId: highlightedProblem?.id ?? null,
        extraEvidencePages: otherRelatedPages,
        limit: 12,
      }),
    [currentPage, totalPages, pageMarkers, highlightedProblem?.id, otherRelatedPages],
  );

  useEffect(() => {
    const controller = new AbortController();
    prefetchAbortRef.current = controller;
    const prefetched = prefetchedRef.current;
    const sizeMap = naturalSizeMapRef.current;
    const inFlight = inFlightPrefetchRef.current;
    return () => {
      controller.abort();
      if (prefetchAbortRef.current === controller) {
        prefetchAbortRef.current = null;
      }
      prefetched.forEach((entry) => URL.revokeObjectURL(entry.objectUrl));
      prefetched.clear();
      sizeMap.clear();
      inFlight.clear();
    };
  }, [jobId, renderScale]);

  useEffect(() => {
    if (!naturalSize || totalPages === null || prefetchTargetPages.length === 0) return;
    const abortSignal = prefetchAbortRef.current?.signal;
    if (abortSignal?.aborted) return;
    let cancelled = false;
    const prefetched = prefetchedRef.current;
    const sizeMap = naturalSizeMapRef.current;
    const inFlight = inFlightPrefetchRef.current;
    const displayedUrl = buildPageImageUrl(jobId, currentPage, renderScale);
    const protectedUrls = new Set<string>([
      displayedUrl,
      ...prefetchTargetPages.slice(0, 6).map((pg) => buildPageImageUrl(jobId, pg, renderScale)),
    ]);
    const queue = prefetchTargetPages
      .map((page) => buildPageImageUrl(jobId, page, renderScale))
      .filter((url) => !prefetched.has(url) && !inFlight.has(url));

    if (queue.length === 0) return;

    let cursor = 0;
    const worker = async () => {
      while (!cancelled && !abortSignal?.aborted) {
        const idx = cursor;
        cursor += 1;
        if (idx >= queue.length) return;
        const url = queue[idx];
        if (prefetched.has(url) || inFlight.has(url)) continue;
        inFlight.add(url);
        try {
          const response = await fetch(url, { cache: "default", signal: abortSignal });
          if (!response.ok || abortSignal?.aborted) continue;
          const blob = await response.blob();
          if (abortSignal?.aborted || prefetched.has(url)) continue;
          const objectUrl = URL.createObjectURL(blob);
          prefetched.set(url, { objectUrl, width: null, height: null });
          const preImg = new Image();
          preImg.src = objectUrl;
          preImg.onload = () => {
            if (abortSignal?.aborted) return;
            if (preImg.naturalWidth > 0 && preImg.naturalHeight > 0) {
              sizeMap.set(url, { width: preImg.naturalWidth, height: preImg.naturalHeight });
              const entry = prefetched.get(url);
              if (entry) {
                entry.width = preImg.naturalWidth;
                entry.height = preImg.naturalHeight;
              }
            }
          };
          for (const [oldUrl, oldEntry] of Array.from(prefetched)) {
            if (prefetched.size <= PREFETCH_CACHE_LIMIT) break;
            if (oldUrl === url || protectedUrls.has(oldUrl)) continue;
            URL.revokeObjectURL(oldEntry.objectUrl);
            prefetched.delete(oldUrl);
          }
        } catch {
          // 忽略取消或后台预加载失败
        } finally {
          inFlight.delete(url);
        }
      }
    };

    const workerCount = Math.min(2, queue.length);
    for (let i = 0; i < workerCount; i += 1) {
      void worker();
    }
    return () => {
      cancelled = true;
    };
  }, [jobId, currentPage, renderScale, totalPages, naturalSize, prefetchTargetPages]);

  const markersByPage = useMemo(() => {
    const grouped = new Map<number, PdfProblemMarker[]>();
    for (const marker of pageMarkers) {
      const pg = marker.problem.page;
      if (typeof pg !== "number" || !Number.isFinite(pg) || pg <= 0) continue;
      const list = grouped.get(pg) ?? [];
      list.push(marker);
      grouped.set(pg, list);
    }
    return grouped;
  }, [pageMarkers]);

  const problemPages = useMemo(
    () => Array.from(markersByPage.keys()).sort((a, b) => a - b),
    [markersByPage],
  );
  const currentPageMarkers = useMemo(
    () => markersByPage.get(currentPage) ?? [],
    [markersByPage, currentPage],
  );

  const overlayProblem = shouldDrawProblemOverlay(highlightedProblem, currentPage) ? highlightedProblem : null;
  const overlayBox = overlayProblem
    ? computeOverlayBoxAtScale(toPreviewBbox(overlayProblem.bbox, currentPage, pageGeometry), naturalSize, renderScale)
    : null;
  const activeMarkerEntry = highlightedProblem
    ? currentPageMarkers.find((m) => m.problem.id === highlightedProblem.id) ?? null
    : null;
  const activeMarkerStyle = highlightedProblem
    ? getReviewSeverityStyle(highlightedProblem.severity, {
        isManualReviewKind: highlightedProblem.reviewKind === "manual_review" || highlightedProblem.source === "obligation",
      })
    : null;

  // 选中问题时默认隐藏同页其他问题的编号框，避免跨题干扰；仅在未选中问题或用户手动开启总览时显示
  const siblingMarkers = useMemo(() => {
    if (highlightedProblem && !showAllPageMarkers) return [];
    const items = currentPageMarkers.flatMap((entry) => {
      if (highlightedProblem && entry.problem.id === highlightedProblem.id) return [];
      if (!entry.problem.bbox || entry.problem.bbox.length < 4) return [];
      const box = computeOverlayBoxAtScale(toPreviewBbox(entry.problem.bbox, currentPage, pageGeometry), naturalSize, renderScale);
      return box ? [{ ...entry, box }] : [];
    });
    const offsets = computeSiblingBadgeOffsets(items.map((item) => ({ id: item.problem.id, box: item.box })));
    return items.map((item) => ({ ...item, badgeOffsetPx: offsets.get(item.problem.id) ?? 0 }));
  }, [currentPage, currentPageMarkers, highlightedProblem, naturalSize, pageGeometry, renderScale, showAllPageMarkers]);

  // 激活问题的 A/B/C 多处原文证据叠加层：与右侧 IssueCard 严格同源（排除计算明细，按 bbox 去重）
  const evidenceBoxes = useMemo(() => {
    const cardRefs = selectCardEvidenceRefs(highlightedProblem);
    if (cardRefs.length === 0) return [];
    const totalRefs = cardRefs.length;
    return cardRefs.flatMap((ref, idx) => {
      if (ref.page !== currentPage || !ref.bbox || ref.bbox.length < 4) return [];
      // 只有 1 条证据且位置与主框完全一致时，主框已表达，不重复叠画 A 框遮挡主框
      if (
        totalRefs === 1
        && overlayProblem?.bbox
        && ref.bbox.every((value, i) => Math.abs(value - (overlayProblem.bbox?.[i] ?? NaN)) < 0.01)
      ) {
        return [];
      }
      const box = computeOverlayBoxAtScale(toPreviewBbox(ref.bbox, currentPage, pageGeometry), naturalSize, renderScale);
      if (!box) return [];
      return [{
        key: ref.key,
        letter: formatEvidenceBadgeLabel(idx, totalRefs),
        box,
        isSelected: activeEvidenceRefKey === ref.key,
      }];
    });
  }, [activeEvidenceRefKey, currentPage, highlightedProblem, naturalSize, overlayProblem?.bbox, pageGeometry, renderScale]);

  const matchedOverlayCalcRef = (relatedRefs ?? []).find(
    (ref) => ref.page === currentPage
      && ref.bbox
      && overlayProblem?.bbox
      && ref.bbox.every((value, i) => Math.abs(value - (overlayProblem.bbox?.[i] ?? NaN)) < 0.5),
  );
  const overlayHighlightIsItem = matchedOverlayCalcRef?.tone === "item" || matchedOverlayCalcRef?.tone === "blank_item";
  const crossPageTotalPage = !matchedOverlayCalcRef
    ? (relatedRefs ?? []).find((ref) => ref.tone === "total" && ref.page > 0 && ref.page !== currentPage)?.page
    : undefined;
  const relatedBoxes = (relatedRefs ?? []).flatMap((ref) => {
    if (ref.page !== currentPage || !ref.bbox) return [];
    // 若与当前主红框完全重合，由主红框统一绘制边框与“= 总计”标签，避免双框重叠
    if (
      overlayProblem?.bbox
      && ref.bbox.every((value, i) => Math.abs(value - (overlayProblem.bbox?.[i] ?? NaN)) < 0.5)
    ) {
      return [];
    }
    const box = computeOverlayBoxAtScale(toPreviewBbox(ref.bbox, currentPage, pageGeometry), naturalSize, renderScale);
    return box ? [{ ...ref, box, isSelected: activeEvidenceRefKey === ref.key }] : [];
  });
  const hasBlankRelated = (relatedRefs ?? []).some((ref) => ref.tone === "blank_item");
  const isDenseEvidencePage = evidenceBoxes.length > 8;

  const selectedSources = highlightedProblem?.findingSources
    ?? (highlightedProblem?.source === "ai" || highlightedProblem?.source === "rule" ? [highlightedProblem.source] : []);
  const isAiSelected = selectedSources.includes("ai");
  const isRuleSelected = selectedSources.includes("rule");
  const showUnlocatedAiNotice = Boolean(
    highlightedProblem && isAiSelected && shouldDrawProblemOverlay(highlightedProblem, currentPage) && !highlightedProblem.bbox,
  );

  const canGoPrev = currentPage > 1;
  const canGoNext = totalPages !== null && currentPage < totalPages;
  const regionPicking = Boolean(regionPick?.active && naturalSize && !imageLoading);

  const pickRatio = (event: React.PointerEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    return {
      x: Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)),
      y: Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height)),
    };
  };

  const finishPick = () => {
    if (!pickStart || !pickCurrent || !naturalSize) return;
    const left = Math.min(pickStart.x, pickCurrent.x) * naturalSize.width;
    const right = Math.max(pickStart.x, pickCurrent.x) * naturalSize.width;
    const top = Math.min(pickStart.y, pickCurrent.y) * naturalSize.height;
    const bottom = Math.max(pickStart.y, pickCurrent.y) * naturalSize.height;
    setPickStart(null);
    setPickCurrent(null);
    const pdfBox = [left / renderScale, top / renderScale, right / renderScale, bottom / renderScale];
    if (pdfBox[2] - pdfBox[0] < 3 || pdfBox[3] - pdfBox[1] < 3) return;
    const inverse = invertAffine(pageGeometry?.[String(currentPage)]);
    const points = inverse
      ? [inverse(pdfBox[0], pdfBox[1]), inverse(pdfBox[2], pdfBox[3])]
      : [[pdfBox[0], pdfBox[1]], [pdfBox[2], pdfBox[3]]];
    const bbox = [
      Math.min(points[0][0], points[1][0]),
      Math.min(points[0][1], points[1][1]),
      Math.max(points[0][0], points[1][0]),
      Math.max(points[0][1], points[1][1]),
    ];
    onRegionPicked?.({ physical_page: currentPage, bbox });
  };

  const selectedOtherPage = highlightedProblem?.page && highlightedProblem.page !== currentPage ? highlightedProblem.page : null;
  const activeEvBox = evidenceBoxes.find((e) => e.isSelected)?.box;
  const scrollTarget = activeEvBox ?? overlayBox ?? relatedBoxes[0]?.box;
  const overlayTop = scrollTarget?.topPct;
  const overlayLeft = scrollTarget?.leftPct;

  useEffect(() => {
    const viewport = scrollRef.current;
    const img = imageRef.current;
    if (!viewport || !img || !naturalSize) return;
    const imageTop = img.getBoundingClientRect().top - viewport.getBoundingClientRect().top + viewport.scrollTop;
    viewport.scrollTop = overlayTop === undefined
      ? 0
      : Math.max(0, imageTop + (img.clientHeight * overlayTop) / 100 - viewport.clientHeight * 0.25);
    viewport.scrollLeft = 0;
  }, [imageUrl, naturalSize, loadedImage?.url, highlightedProblem?.id, overlayTop, overlayLeft, relocateTick, focusSeq, evidenceFlashSeq]);

  const jumpToProblemPage = (pg: number) => {
    onPageChange(pg);
    const markers = markersByPage.get(pg) ?? [];
    if (markers.length > 0 && onSelectProblem) {
      const hasCurrentOnPage = highlightedProblem && markers.some((m) => m.problem.id === highlightedProblem.id);
      if (!hasCurrentOnPage) {
        const firstPending = markers.find((m) => !PROCESSED_STATUSES.has(m.status)) ?? markers[0];
        if (firstPending) onSelectProblem(firstPending.problem.id);
      }
    }
  };

  return (
    <div className="gbc-pdf-pane flex h-full min-h-0 min-w-0 flex-col bg-surface-200" data-testid="gbc-review-pdf-viewer">
      {/* 41px 工具栏：翻页 + 本页问题与页码圆点 + 适应宽度/整页 + 缩放 */}
      <div className="gbc-pdf-tool flex min-h-[41px] shrink-0 items-center gap-2 border-b border-border bg-white px-2.5 py-1 text-xs">
        {leadingControls}
        <div className="flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={() => onPageChange(currentPage - 1)}
            disabled={!canGoPrev}
            aria-label="上一页"
            data-testid="gbc-review-pdf-prev-page"
            className="rounded border border-border bg-white px-1.5 py-0.5 text-slate-600 transition-colors hover:bg-surface-100 disabled:cursor-not-allowed disabled:text-slate-300"
          >
            ‹
          </button>
          <form
            className="flex items-center gap-1 text-slate-600"
            data-testid="gbc-review-pdf-current-page"
            onSubmit={(event) => {
              event.preventDefault();
              const value = Number(pageInput);
              if (!/^\d+$/.test(pageInput) || !Number.isSafeInteger(value) || value < 1 || (totalPages !== null && value > totalPages)) {
                setPageInputError(totalPages ? `1–${totalPages}` : "无效");
                return;
              }
              setPageInputError("");
              onPageChange(value);
            }}
          >
            <span className="hidden sm:inline">第</span>
            <input
              id={`pdf-page-${jobId}`}
              aria-label="PDF 页码"
              inputMode="numeric"
              value={pageInput}
              onFocus={(event) => event.currentTarget.select()}
              onChange={(event) => {
                setPageInput(event.target.value);
                setPageInputError("");
              }}
              className="w-9 rounded border border-border bg-white py-0.5 text-center tabular-nums text-slate-800"
              data-testid="gbc-review-pdf-page-input"
              aria-invalid={Boolean(pageInputError)}
            />
            <span className="whitespace-nowrap tabular-nums">{totalPages ? `/ ${totalPages} 页` : "页"}</span>
            <button
              type="submit"
              data-testid="gbc-review-pdf-jump"
              className="rounded px-1.5 py-0.5 text-[11px] text-slate-500 hover:bg-surface-100 hover:text-slate-800"
            >
              跳转
            </button>
          </form>
          {pageInputError ? <span role="alert" className="text-danger-600">{pageInputError}</span> : null}
          <button
            type="button"
            onClick={() => onPageChange(currentPage + 1)}
            disabled={!canGoNext}
            aria-label="下一页"
            data-testid="gbc-review-pdf-next-page"
            className="rounded border border-border bg-white px-1.5 py-0.5 text-slate-600 transition-colors hover:bg-surface-100 disabled:cursor-not-allowed disabled:text-slate-300"
          >
            ›
          </button>
        </div>

        {/* 有问题的页码导航芯片条 */}
        <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto scrollbar-hide" data-testid="gbc-review-problem-pages">
          {pageMarkers.length > 0 ? (
            <span className="shrink-0 whitespace-nowrap text-slate-500">
              本页 {currentPageMarkers.length} 个问题
              {problemPages.length > 0 ? <span className="gbc-pagechips-label"> · 有问题的页：</span> : null}
            </span>
          ) : null}
          {problemPages.map((pg) => {
            const markers = markersByPage.get(pg) ?? [];
            const isCurrent = pg === currentPage;
            return (
              <button
                key={pg}
                type="button"
                onClick={() => jumpToProblemPage(pg)}
                data-testid={`gbc-review-pagechip-${pg}`}
                title={`第 ${pg} 页共 ${markers.length} 个问题`}
                className={`inline-flex shrink-0 items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] tabular-nums transition-colors ${
                  isCurrent
                    ? "border-primary-600 bg-primary-50 font-semibold text-primary-700"
                    : "border-border bg-white text-slate-600 hover:bg-surface-50"
                }`}
              >
                <span>P{pg}</span>
                <span className="inline-flex items-center gap-0.5">
                  {markers.slice(0, 4).map((m) => {
                    const decided = PROCESSED_STATUSES.has(m.status);
                    const dotStyle = getReviewSeverityStyle(m.problem.severity, {
                      isManualReviewKind: m.problem.reviewKind === "manual_review" || m.problem.source === "obligation",
                    });
                    return (
                      <i
                        key={m.problem.id}
                        className={`h-1.5 w-1.5 rounded-full ${decided ? "bg-slate-300" : dotStyle.dotClass}`}
                      />
                    );
                  })}
                </span>
              </button>
            );
          })}
        </div>

        {/* 适应宽度 / 整页 + 缩放 */}
        <div className="flex shrink-0 items-center gap-1.5">
          <div className="inline-flex items-center gap-0.5 rounded-md bg-surface-100 p-0.5">
            <button
              type="button"
              onClick={() => {
                setFitMode("width");
                setManualZoom(false);
                setScalePercent(DEFAULT_SCALE_PERCENT);
              }}
              aria-pressed={!manualZoom && fitMode === "width"}
              data-testid="gbc-review-pdf-fit-width"
              className={`rounded px-2 py-0.5 text-[11.5px] transition-colors ${
                !manualZoom && fitMode === "width" ? "bg-white font-semibold text-primary-700 shadow-sm" : "text-slate-600 hover:text-slate-900"
              }`}
            >
              适应宽度
            </button>
            <button
              type="button"
              onClick={() => {
                setFitMode("page");
                setManualZoom(false);
                setScalePercent(DEFAULT_SCALE_PERCENT);
              }}
              aria-pressed={!manualZoom && fitMode === "page"}
              data-testid="gbc-review-pdf-fit-page"
              className={`rounded px-2 py-0.5 text-[11.5px] transition-colors ${
                !manualZoom && fitMode === "page" ? "bg-white font-semibold text-primary-700 shadow-sm" : "text-slate-600 hover:text-slate-900"
              }`}
            >
              整页
            </button>
          </div>
          <div className="flex items-center gap-0.5">
            <button
              type="button"
              onClick={() => {
                setFitMode("width");
                setManualZoom(true);
                setScalePercent((prev) => Math.max(MIN_SCALE_PERCENT, prev - SCALE_STEP_PERCENT));
              }}
              disabled={scalePercent <= MIN_SCALE_PERCENT}
              data-testid="gbc-review-pdf-zoom-out"
              className="rounded px-1.5 py-0.5 text-slate-600 hover:bg-surface-100 disabled:cursor-not-allowed disabled:text-slate-300"
            >
              −
            </button>
            <span className="min-w-[3em] whitespace-nowrap text-center tabular-nums text-slate-500" data-testid="gbc-review-pdf-zoom-level">
              {scalePercent}%
            </span>
            <button
              type="button"
              onClick={() => {
                setFitMode("width");
                setManualZoom(true);
                setScalePercent((prev) => Math.min(MAX_SCALE_PERCENT, prev + SCALE_STEP_PERCENT));
              }}
              disabled={scalePercent >= MAX_SCALE_PERCENT}
              data-testid="gbc-review-pdf-zoom-in"
              className="rounded px-1.5 py-0.5 text-slate-600 hover:bg-surface-100 disabled:cursor-not-allowed disabled:text-slate-300"
            >
              +
            </button>
          </div>
        </div>
      </div>

      {locator && !selectedOtherPage ? (
        <div className="flex shrink-0 items-center gap-2 border-b border-primary-100 bg-primary-50 px-3 py-1.5 text-[11.5px] text-primary-800" data-testid="gbc-review-pdf-locator">
          <span className="min-w-0 flex-1 truncate font-medium" title={locator.label}>
            {locator.label.startsWith("核对指引") ? locator.label : `当前定位：${locator.label}`} · 第 {locator.page} 页
          </span>
          {highlightedProblem && currentPageMarkers.length > 1 ? (
            <button
              type="button"
              onClick={() => setShowAllPageMarkers((value) => !value)}
              data-testid="gbc-review-pdf-toggle-siblings"
              className="shrink-0 rounded border border-primary-200 bg-white px-1.5 py-0.5 text-[11px] font-medium text-primary-700 hover:bg-primary-100"
            >
              {showAllPageMarkers ? "仅看当前问题" : `显示本页其他问题 (${currentPageMarkers.length - 1})`}
            </button>
          ) : null}
          <button
            type="button"
            className="shrink-0 font-medium text-primary-700 hover:underline"
            data-testid="gbc-review-pdf-relocate"
            onClick={() => setRelocateTick((value) => value + 1)}
          >
            回到高亮
          </button>
        </div>
      ) : null}

      {selectedOtherPage ? (
        <div className="flex shrink-0 items-center gap-2 border-b border-border bg-white px-3 py-1 text-xs text-slate-500" data-testid="gbc-review-selected-page-mismatch">
          <span>正在浏览第 {currentPage} 页；当前问题位于第 {selectedOtherPage} 页。</span>
          <button type="button" className="font-medium text-primary-700 hover:underline" onClick={() => onPageChange(selectedOtherPage)}>
            返回证据页（第 {selectedOtherPage} 页）
          </button>
        </div>
      ) : null}

      {regionPick?.active ? (
        <div className="flex shrink-0 items-center gap-2 border-b border-primary-200 bg-primary-50 px-3 py-1 text-xs text-primary-700" data-testid="gbc-review-region-pick-hint">
          <span>在原页上拖拽框选{regionPick.label ? `“${regionPick.label}”` : "补录"}区域。</span>
          <button type="button" className="ml-auto text-primary-700 underline" onClick={() => onRegionPickCancel?.()}>
            取消框选
          </button>
        </div>
      ) : null}

      <div ref={scrollRef} className="min-h-0 min-w-0 flex-1 overflow-auto p-2.5">
        {showUnlocatedAiNotice ? (
          <div
            className="mx-auto mb-2.5 max-w-[900px] rounded-md border border-warning-200 bg-warning-50 px-3 py-2 text-xs leading-relaxed text-warning-800"
            data-testid="gbc-review-ai-location-unavailable"
          >
            大模型发现已跳转到第 {currentPage} 页，但引用没有通过原文定位，暂时无法画出问题框。
          </div>
        ) : null}

        <div
          className={`relative mx-auto ${fitMode === "page" ? "flex h-full w-fit max-w-full items-start justify-center" : ""}`}
          style={fitMode === "width" ? { width: `${scalePercent}%` } : undefined}
        >
          {imageLoadFailed ? (
            <div
              className="flex min-h-[400px] w-full flex-col items-center justify-center gap-3 rounded border border-dashed border-border bg-white px-6 text-center text-sm text-slate-600"
              data-testid="gbc-review-pdf-page-error"
            >
              <p className="font-medium text-slate-700">
                {loadErrorKind === "auth"
                  ? `登录状态已失效，无法加载第 ${currentPage} 页`
                  : loadErrorKind === "rate_limit"
                    ? `请求过于频繁，请稍后重试加载第 ${currentPage} 页`
                    : "页面加载失败"}
              </p>
              {loadErrorKind === "auth" ? (
                <p className="text-xs text-slate-500">请重新登录后继续查看原文，右侧已判定记录不会丢失。</p>
              ) : null}
              <div className="flex flex-wrap items-center justify-center gap-2">
                {loadErrorKind === "auth" ? (
                  <button
                    type="button"
                    data-testid="gbc-review-pdf-relogin"
                    onClick={() => {
                      const nextPath = `${window.location.pathname}${window.location.search}`;
                      window.location.assign(`/login?next=${encodeURIComponent(nextPath)}`);
                    }}
                    className="rounded-md border border-primary-600 bg-primary-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-primary-700"
                  >
                    重新登录
                  </button>
                ) : null}
                <button
                  type="button"
                  data-testid="gbc-review-pdf-retry"
                  onClick={triggerManualRetry}
                  className="rounded-md border border-border bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-surface-100"
                >
                  重试加载
                </button>
              </div>
            </div>
          ) : (
            <>
              {imageLoading ? (
                <div
                  className="flex aspect-[210/297] w-full animate-pulse items-center justify-center rounded border border-border bg-white text-sm text-slate-400"
                  data-testid="gbc-review-pdf-page-loading"
                  role="status"
                >
                  正在加载第 {currentPage} 页…
                </div>
              ) : null}
              <img
                key={`${imageUrl}:${retryNonce}`}
                ref={imageRef}
                src={effectiveImageSrc}
                alt={`第 ${currentPage} 页`}
                data-testid="gbc-review-pdf-page-image"
                style={naturalSize ? { aspectRatio: `${naturalSize.width} / ${naturalSize.height}` } : undefined}
                className={`${imageLoading ? "hidden" : "block"} ${
                  fitMode === "page" ? "max-h-full w-auto max-w-full" : "h-auto w-full"
                } rounded border border-border bg-white shadow-sm`}
                onLoad={(event) => {
                  const target = event.currentTarget;
                  const size = { width: target.naturalWidth, height: target.naturalHeight };
                  naturalSizeMapRef.current.set(imageUrl, size);
                  setLoadedImage({ url: imageUrl, ...size });
                  setImageLoadFailed(false);
                  setLoadErrorKind(null);
                }}
                onError={() => {
                  const failedUrl = imageUrl;
                  const currentAttempt = retryNonce;
                  naturalSizeMapRef.current.delete(failedUrl);
                  const bad = prefetchedRef.current.get(failedUrl);
                  if (bad) {
                    URL.revokeObjectURL(bad.objectUrl);
                    prefetchedRef.current.delete(failedUrl);
                  }
                  setImageLoadFailed(true);
                  setLoadErrorKind("generic");
                  void fetch(failedUrl, { cache: "no-store", credentials: "same-origin" })
                    .then((res) => {
                      if (latestImageUrlRef.current !== failedUrl) return;
                      if (res.status === 401) {
                        setLoadErrorKind("auth");
                      } else if (res.status === 429) {
                        setLoadErrorKind("rate_limit");
                      } else if (res.ok && currentAttempt === 0) {
                        setImageLoadFailed(false);
                        setLoadErrorKind(null);
                        setRetryNonce(1);
                      }
                    })
                    .catch(() => {
                      // 保留通用加载失败与重试按钮
                    });
                }}
              />
            </>
          )}

          {regionPicking ? (
            <div
              className="absolute inset-0 z-30 cursor-crosshair touch-none"
              data-testid="gbc-review-region-pick-layer"
              onPointerDown={(event) => {
                event.preventDefault();
                const point = pickRatio(event);
                if (!point) return;
                event.currentTarget.setPointerCapture(event.pointerId);
                setPickStart(point);
                setPickCurrent(point);
              }}
              onPointerMove={(event) => {
                if (!pickStart) return;
                const point = pickRatio(event);
                if (point) setPickCurrent(point);
              }}
              onPointerUp={() => finishPick()}
              onPointerCancel={() => {
                setPickStart(null);
                setPickCurrent(null);
              }}
            >
              {pickStart && pickCurrent ? (
                <div
                  className="pointer-events-none absolute border-2 border-primary-600 bg-primary-200/30"
                  style={{
                    left: `${Math.min(pickStart.x, pickCurrent.x) * 100}%`,
                    top: `${Math.min(pickStart.y, pickCurrent.y) * 100}%`,
                    width: `${Math.abs(pickCurrent.x - pickStart.x) * 100}%`,
                    height: `${Math.abs(pickCurrent.y - pickStart.y) * 100}%`,
                  }}
                />
              ) : null}
            </div>
          ) : null}

          {relatedBoxes.map((ref) => {
            const hasSameRowNeighbor = relatedBoxes.some(
              (other) => other.key !== ref.key && Math.abs(other.box.topPct - ref.box.topPct) < 2.0,
            );
            const nearRightEdge = ref.box.leftPct + ref.box.widthPct > 92;
            const badgePosClass = ref.blankAsZero
              ? "left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 px-1 py-px text-[10px] leading-tight"
              : hasSameRowNeighbor
                ? "-top-[15px] left-0 px-1 py-0 text-[9.5px] leading-[13px]"
                : nearRightEdge
                  ? "right-full mr-1 top-1/2 -translate-y-1/2 px-1 py-0 text-[9.5px] leading-[13px]"
                  : "left-full ml-1 top-1/2 -translate-y-1/2 px-1 py-0 text-[9.5px] leading-[13px]";
            return (
              <div
                key={ref.key}
                title={ref.label}
                className={`pointer-events-none absolute rounded-sm ${
                  ref.isSelected ? "z-[18] ring-2 ring-info-600/50" : "z-[14]"
                } ${
                  ref.tone === "focus"
                    ? "border-2 border-warning-600 bg-warning-100/45 shadow-sm"
                    : ref.tone === "total"
                      ? "border-2 border-danger-600 bg-danger-100/35"
                      : ref.tone === "blank_item"
                        ? ref.isSuspect
                          ? "border-[1.5px] border-dashed border-warning-600 bg-warning-100/25"
                          : "border-[1.5px] border-dashed border-info-500 bg-info-100/20"
                        : ref.isSuspect
                          ? "border-2 border-warning-600 bg-warning-100/45 shadow-sm"
                          : "border-2 border-info-600 bg-info-500/15 shadow-sm"
                }`}
                style={getReadableOverlayStyle(ref.box)}
                data-testid="gbc-review-related-highlight"
                data-tone={ref.tone}
              >
                {ref.badge ? (
                  <span
                    className={`absolute whitespace-nowrap rounded font-bold shadow-sm ${badgePosClass} ${
                      ref.tone === "total"
                        ? "bg-danger-600 text-white"
                        : ref.tone === "blank_item"
                          ? ref.isSuspect
                            ? "border border-warning-400 bg-white/95 text-warning-800"
                            : "border border-info-300 bg-white/95 text-info-700"
                          : ref.isSuspect
                            ? "bg-warning-700 text-white"
                            : "bg-info-600 text-white"
                    }`}
                  >
                    {ref.badge}
                  </span>
                ) : null}
              </div>
            );
          })}

          {/* 同页非当前选中问题的虚线编号标框（点击可切换，碰撞时圆标横向错位排开） */}
          {siblingMarkers.map((marker) => {
            const isDecided = PROCESSED_STATUSES.has(marker.status);
            const mStyle = getReviewSeverityStyle(marker.problem.severity, {
              isManualReviewKind: marker.problem.reviewKind === "manual_review" || marker.problem.source === "obligation",
            });
            return (
              <div
                key={marker.problem.id}
                role="button"
                tabIndex={0}
                title={`切换到第 ${marker.num} 条：${marker.problem.title}`}
                onClick={() => onSelectProblem?.(marker.problem.id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelectProblem?.(marker.problem.id);
                  }
                }}
                data-testid={`gbc-review-sibling-marker-${marker.problem.id}`}
                className={`absolute z-[8] cursor-pointer rounded-sm border-2 border-dashed opacity-70 transition-opacity hover:z-[18] hover:opacity-100 ${
                  isDecided ? "border-slate-400 bg-slate-300/15" : `${mStyle.markerBorderClass} ${mStyle.markerBgClass}`
                }`}
                style={getProblemOverlayStyle(marker.box)}
              >
                <span
                  style={{ left: `${-10 + marker.badgeOffsetPx}px` }}
                  className={`absolute -top-2.5 grid h-5 w-5 place-items-center rounded-full text-[11px] font-bold shadow-sm ${
                    isDecided ? "bg-slate-400 text-white" : mStyle.circleClass
                  }`}
                >
                  {marker.num}
                </span>
              </div>
            );
          })}

          {/* 激活问题的 A/B/C 多处原文证据蓝色虚线标框（角标放右上角，不挡左上角题号圆标） */}
          {evidenceBoxes.map((ev, idx) => {
            const showBadge = !isDenseEvidencePage || ev.isSelected || idx < 5;
            return (
              <div
                key={`${ev.key}:${evidenceFlashSeq}`}
                className={`pointer-events-none absolute rounded-sm ${
                  ev.isSelected
                    ? "z-[22] border-2 border-solid border-info-600 bg-info-500/15 gbc-mk-flash"
                    : isDenseEvidencePage
                      ? "z-[11] border border-dotted border-info-500/70 bg-info-500/5"
                      : "z-[12] border-2 border-dotted border-info-600 bg-info-500/10"
                }`}
                style={getReadableOverlayStyle(ev.box)}
                data-testid={`gbc-review-evidence-marker-${ev.letter}`}
              >
                {showBadge ? (
                  <span className="absolute -right-2.5 -top-2.5 grid h-5 min-w-[20px] place-items-center rounded bg-info-600 px-1 text-[11px] font-bold text-white shadow-sm">
                    {ev.letter}
                  </span>
                ) : null}
              </div>
            );
          })}

          {/* 当前激活问题的主高亮框（z-20 置于普通证据框之上，确保主锚点与题号永不被遮挡） */}
          {overlayBox && overlayProblem ? (
            <>
              {overlayProblem.source === "manual_correction" ? (
                <div
                  className="pointer-events-none absolute z-[25]"
                  style={getProblemOverlayLabelStyle(overlayBox)}
                  data-testid="gbc-review-evidence-label"
                >
                  <div
                    className={`inline-flex max-w-full items-center gap-1 whitespace-nowrap rounded-md border px-1.5 py-0.5 text-[11px] font-medium leading-4 shadow-sm ${
                      isAiSelected
                        ? "border-info-600 bg-info-100/95 text-info-700"
                        : "border-warning-600 bg-warning-100/95 text-warning-700"
                    }`}
                  >
                    <span className="truncate">
                      {overlayProblem.source === "manual_correction"
                        ? `对照原页 · ${overlayProblem.title}`
                        : `${isAiSelected && isRuleSelected ? "共同发现原文" : isAiSelected ? "大模型引用原文" : "本地规则证据"} · ${overlayProblem.ruleId}`}
                    </span>
                  </div>
                </div>
              ) : null}
              <div
                className={`pointer-events-none absolute z-20 rounded-sm border-2 gbc-mk-active ${
                  activeMarkerEntry && PROCESSED_STATUSES.has(activeMarkerEntry.status)
                    ? "border-slate-400 bg-slate-300/15"
                    : overlayHighlightIsItem
                      ? "border-info-600 bg-info-500/15"
                      : activeMarkerStyle
                        ? `${activeMarkerStyle.markerBorderClass} ${activeMarkerStyle.markerBgClass}`
                        : "border-danger-600 bg-danger-600/10"
                }`}
                style={getReadableOverlayStyle(overlayBox)}
                data-testid="gbc-review-evidence-highlight"
              >
                {activeMarkerEntry ? (
                  <span
                    className={`absolute -left-3 -top-3 grid h-5 w-5 place-items-center rounded-full text-[11px] font-bold shadow ${
                      PROCESSED_STATUSES.has(activeMarkerEntry.status)
                        ? "bg-slate-400 text-white"
                        : activeMarkerStyle?.circleClass ?? "bg-danger-600 text-white"
                    }`}
                  >
                    {activeMarkerEntry.num}
                  </span>
                ) : null}
                {matchedOverlayCalcRef?.badge ? (
                  <span
                    className={`absolute whitespace-nowrap rounded font-bold shadow-sm ${
                      matchedOverlayCalcRef.blankAsZero
                        ? "left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 px-1 py-px text-[10px] leading-tight"
                        : relatedBoxes.some((other) => Math.abs(other.box.topPct - overlayBox.topPct) < 2.0)
                          ? "-top-[15px] right-0 px-1 py-0 text-[9.5px] leading-[13px]"
                          : overlayBox.leftPct + overlayBox.widthPct > 92
                            ? "right-full mr-1 top-1/2 -translate-y-1/2 px-1 py-0 text-[9.5px] leading-[13px]"
                            : "left-full ml-1 top-1/2 -translate-y-1/2 px-1 py-0 text-[9.5px] leading-[13px]"
                    } ${
                      overlayHighlightIsItem
                        ? matchedOverlayCalcRef.blankAsZero
                          ? "border border-info-300 bg-white/95 text-info-700"
                          : "bg-info-600 text-white"
                        : "bg-danger-600 text-white"
                    }`}
                  >
                    {matchedOverlayCalcRef.badge}
                  </span>
                ) : null}
              </div>
            </>
          ) : null}
        </div>
      </div>

      {relatedBoxes.length > 0 || otherRelatedPages.length > 0 ? (
        <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-t border-border bg-white px-3 py-1.5 text-[11px] text-slate-600" data-testid="gbc-review-pdf-legend">
          <span className="inline-flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-sm border-2 border-danger-600 bg-danger-100" />
            = 被核对总计/本级
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-sm border-2 border-info-600 bg-info-100" />
            + 参与加总分项
          </span>
          {hasBlankRelated ? (
            <span className="inline-flex items-center gap-1">
              <span className="h-2.5 w-2.5 rounded-sm border border-dashed border-info-500 bg-info-100/30" />
              空=0 原件空白
            </span>
          ) : null}
          {otherRelatedPages.length > 0 ? (
            <span className="ml-auto inline-flex flex-wrap items-center gap-1 text-warning-800">
              <span>{crossPageTotalPage ? "跨页关联格：" : "跨页参与分项："}</span>
              {otherRelatedPages.map((pg) => (
                <button
                  key={pg}
                  type="button"
                  onClick={() => onPageChange(pg)}
                  data-testid={`gbc-review-pdf-jump-related-${pg}`}
                  className="rounded border border-warning-300 bg-warning-50 px-1.5 py-0.5 font-semibold text-warning-800 hover:bg-warning-100"
                >
                  {pg === crossPageTotalPage ? `查看第 ${pg} 页上级 →` : `第 ${pg} 页 →`}
                </button>
              ))}
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export default PdfViewerPane;
