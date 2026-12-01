"use client";

import { ArrowRight, CheckCircle2, Download, Package, X } from "lucide-react";

import { REVIEWED_BUNDLE_COPY } from "../../../lib/reportExport";
import type { Problem } from "../../../lib/mock";
import { getReviewSeverityStyle } from "./reviewSeverityTokens";
import type { ReviewListItem } from "./reviewListAdapters";

export interface CompleteDialogPendingItem {
  problem: Problem;
  num: number;
}

export interface CompleteDialogManualCheckItem {
  id: string;
  title: string;
  page?: number | null;
  reason?: string | null;
}

export interface CompleteReviewDialogProps {
  open: boolean;
  isCompleted: boolean;
  completedSummary: string | null;
  isSubmitting: boolean;
  canComplete: boolean;
  pendingItems: CompleteDialogPendingItem[];
  pendingManualChecks?: CompleteDialogManualCheckItem[];
  hasBlockingObligationGate?: boolean;
  gateBlockerLines: string[];
  confirmedItems: Array<{ problem: Problem; num: number | string }>;
  ignoredCount: number;
  referenceCount: number;
  nextMaterial: ReviewListItem | null;
  zipExportUrl?: string | null;
  onDownloadZip?: () => void | Promise<void>;
  isExportingZip?: boolean;
  exportError?: string | null;
  onJumpToProblem: (problemId: string) => void;
  onJumpToManualCheck?: (groupId?: string | null) => void;
  onConfirmComplete: () => Promise<boolean>;
  onConfirmCompleteAndStay?: () => Promise<boolean>;
  onReopen: () => Promise<void>;
  onClose: () => void;
}

export function CompleteReviewDialog({
  open,
  isCompleted,
  completedSummary,
  isSubmitting,
  canComplete,
  pendingItems,
  pendingManualChecks = [],
  hasBlockingObligationGate = false,
  gateBlockerLines,
  confirmedItems,
  ignoredCount,
  referenceCount,
  nextMaterial,
  zipExportUrl,
  onDownloadZip,
  isExportingZip = false,
  exportError = null,
  onJumpToProblem,
  onJumpToManualCheck,
  onConfirmComplete,
  onConfirmCompleteAndStay,
  onReopen,
  onClose,
}: CompleteReviewDialogProps) {
  if (!open) return null;

  const isBlocked =
    !isCompleted &&
    (pendingItems.length > 0 ||
      pendingManualChecks.length > 0 ||
      !canComplete ||
      gateBlockerLines.length > 0 ||
      hasBlockingObligationGate);
  const blockSummaryParts: string[] = [];
  if (pendingItems.length > 0) blockSummaryParts.push(`剩 ${pendingItems.length} 条待判定`);
  if (pendingManualChecks.length > 0) blockSummaryParts.push(`剩 ${pendingManualChecks.length} 处待核对`);
  const nextTitle = nextMaterial
    ? [
        nextMaterial.organization_name || nextMaterial.filename || nextMaterial.job_id,
        nextMaterial.fiscal_year ? `${nextMaterial.fiscal_year}年` : null,
        nextMaterial.report_kind === "budget" ? "预算" : nextMaterial.report_kind === "final" ? "决算" : null,
      ]
        .filter(Boolean)
        .join(" · ")
    : null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4"
      data-testid="gbc-review-complete-dialog"
      role="dialog"
      aria-modal="true"
      aria-labelledby="gbc-complete-modal-title"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[calc(100vh-32px)] w-full max-w-[680px] flex-col rounded-[10px] bg-white shadow-dialog">
        <header className="flex items-center border-b border-border px-4 py-3 text-[15px] font-bold text-slate-900">
          <span id="gbc-complete-modal-title">
            {isCompleted
              ? "本份材料已完成复核"
              : isBlocked
                ? `还不能完成复核${blockSummaryParts.length > 0 ? `（${blockSummaryParts.join("、")}）` : ""}`
                : "确认完成本份材料复核"}
          </span>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭弹窗"
            className="ml-auto rounded p-1 text-slate-500 hover:bg-surface-100"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4 text-sm text-slate-700">
          {isCompleted ? (
            <div className="space-y-3">
              <div className="flex items-center gap-2 rounded-lg border border-success-200 bg-success-50 px-3.5 py-2.5 text-success-700">
                <CheckCircle2 className="h-4 w-4 shrink-0" aria-hidden="true" />
                <span>已完成复核{completedSummary ? `：${completedSummary}` : ""}</span>
              </div>
              {zipExportUrl || onDownloadZip ? (
                <div className="rounded-lg border border-primary-200 bg-primary-50/60 p-3.5" data-testid="gbc-complete-export-panel">
                  <div className="mb-1 text-xs font-semibold text-slate-800">
                    {REVIEWED_BUNDLE_COPY.bundleDialogHeading}
                  </div>
                  <p className="mb-2.5 text-xs text-slate-600">
                    {REVIEWED_BUNDLE_COPY.bundleContentsHint}
                  </p>
                  <button
                    type="button"
                    disabled={isExportingZip}
                    onClick={() => {
                      if (onDownloadZip) {
                        void onDownloadZip();
                      } else if (zipExportUrl) {
                        window.location.assign(zipExportUrl);
                      }
                    }}
                    data-testid="gbc-complete-export-zip"
                    className="flex w-full items-center justify-center gap-2 rounded-md border border-primary-600 bg-primary-600 px-3.5 py-2 text-xs font-semibold text-white shadow-sm transition-colors hover:bg-primary-700 disabled:cursor-not-allowed disabled:opacity-60"
                  >
                    <Package className="h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>
                      {isExportingZip ? "正在打包导出…" : REVIEWED_BUNDLE_COPY.bundleButtonLabel}
                    </span>
                    <Download className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  </button>
                  {exportError ? (
                    <p
                      role="alert"
                      data-testid="gbc-complete-export-error"
                      className="mt-2 rounded border border-danger-200 bg-danger-50 px-2.5 py-1.5 text-xs text-danger-700"
                    >
                      {exportError}
                    </p>
                  ) : null}
                </div>
              ) : null}
              <p className="text-xs leading-relaxed text-slate-500">
                复核完成时已锁定全部问题判定。如需修改任何一条结论，请先点击下方“重新复核”。
              </p>
            </div>
          ) : isBlocked ? (
            <div className="space-y-3">
              {pendingItems.length > 0 ? (
                <>
                  <p className="text-xs text-slate-500">请对以下必须处理的问题做出“确认是问题”或“误报，忽略”判定：</p>
                  <div className="divide-y divide-dashed divide-border rounded-lg border border-border px-3">
                    {pendingItems.map(({ problem, num }) => {
                      const style = getReviewSeverityStyle(problem.severity, {
                        isManualReviewKind: problem.reviewKind === "manual_review" || problem.source === "obligation",
                      });
                      return (
                        <div key={problem.id} className="flex items-center gap-2.5 py-2 text-[13px]" data-testid={`gbc-complete-blocker-issue-${problem.id}`}>
                          <span className={`grid h-[22px] w-[22px] shrink-0 place-items-center rounded-full text-[11px] font-bold ${style.circleClass}`}>
                            {num}
                          </span>
                          <span className="min-w-0 flex-1 truncate font-medium text-slate-800">{problem.title}</span>
                          {problem.page ? <span className="shrink-0 text-xs tabular-nums text-slate-500">P{problem.page}</span> : null}
                          <button
                            type="button"
                            onClick={() => {
                              onJumpToProblem(problem.id);
                              onClose();
                            }}
                            className="shrink-0 text-xs font-medium text-primary-700 hover:underline"
                          >
                            去查看 →
                          </button>
                        </div>
                      );
                    })}
                  </div>
                  <p className="text-xs text-slate-400">“仅供参考”的条目不影响完成。</p>
                </>
              ) : null}

              {pendingManualChecks.length > 0 ? (
                <div className="space-y-1.5" data-testid="gbc-complete-blocker-manual-checks">
                  <p className="text-xs font-medium text-slate-600">
                    请先对以下 {pendingManualChecks.length} 处需人工核对项表态：
                  </p>
                  <div className="divide-y divide-dashed divide-warning-200 rounded-lg border border-warning-200 bg-warning-50/40 px-3">
                    {pendingManualChecks.map((item, idx) => (
                      <div
                        key={item.id}
                        className="flex items-start gap-2.5 py-2.5 text-[13px]"
                        data-testid={`gbc-complete-blocker-manual-${item.id}`}
                      >
                        <span className="mt-0.5 grid h-[22px] w-[22px] shrink-0 place-items-center rounded-full bg-warning-100 text-[11px] font-bold text-warning-800">
                          {idx + 1}
                        </span>
                        <div className="min-w-0 flex-1">
                          <div className="font-medium text-slate-800">{item.title}</div>
                          {item.reason ? (
                            <p className="mt-0.5 text-xs leading-relaxed text-slate-500">{item.reason}</p>
                          ) : null}
                        </div>
                        {item.page ? (
                          <span className="mt-0.5 shrink-0 text-xs tabular-nums text-slate-500">P{item.page}</span>
                        ) : null}
                        {onJumpToManualCheck ? (
                          <button
                            type="button"
                            onClick={() => {
                              onJumpToManualCheck(item.id);
                              onClose();
                            }}
                            className="mt-0.5 shrink-0 text-xs font-medium text-primary-700 hover:underline"
                          >
                            去核对 →
                          </button>
                        ) : null}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}

              {gateBlockerLines.length > 0 ? (
                <div className="rounded-lg border border-warning-200 bg-warning-50 px-3.5 py-2.5 text-xs text-warning-800" data-testid="gbc-complete-modal-blockers">
                  <div className="mb-1 font-semibold">当前阻塞项：</div>
                  <ul className="list-disc space-y-1 pl-4">
                    {gateBlockerLines.map((line) => (
                      <li key={line}>{line}</li>
                    ))}
                  </ul>
                  {hasBlockingObligationGate && pendingManualChecks.length === 0 && onJumpToManualCheck ? (
                    <button
                      type="button"
                      onClick={() => {
                        onJumpToManualCheck(null);
                        onClose();
                      }}
                      className="mt-2 inline-flex items-center font-semibold text-primary-700 hover:underline"
                    >
                      前往「需人工核对」处理 →
                    </button>
                  ) : null}
                </div>
              ) : null}
            </div>
          ) : (
            <div className="space-y-3">
              <div className="grid grid-cols-3 gap-2.5">
                <div className="rounded-lg border border-border bg-white px-3 py-2.5">
                  <div className="text-xs text-slate-500">确认是问题</div>
                  <div className="mt-0.5 text-[22px] font-bold tabular-nums text-danger-700">{confirmedItems.length}</div>
                </div>
                <div className="rounded-lg border border-border bg-white px-3 py-2.5">
                  <div className="text-xs text-slate-500">判为误报</div>
                  <div className="mt-0.5 text-[22px] font-bold tabular-nums text-slate-700">{ignoredCount}</div>
                </div>
                <div className="rounded-lg border border-border bg-white px-3 py-2.5">
                  <div className="text-xs text-slate-500">仅供参考</div>
                  <div className="mt-0.5 text-[22px] font-bold tabular-nums text-slate-400">{referenceCount}</div>
                  <div className="text-[11px] text-slate-400">不影响完成</div>
                </div>
              </div>

              {confirmedItems.length > 0 ? (
                <div className="rounded-lg border border-border bg-surface-50 px-3 py-2.5">
                  <div className="mb-1.5 text-xs font-semibold text-slate-600">已确认的问题清单：</div>
                  <ul className="max-h-40 space-y-1 overflow-y-auto text-[12.5px] text-slate-700">
                    {confirmedItems.map(({ problem, num }) => (
                      <li key={problem.id} className="flex items-baseline gap-2">
                        <span className="shrink-0 font-semibold text-danger-700">#{num}</span>
                        {problem.source === "ai" ? (
                          <span className="shrink-0 rounded border border-info-200 bg-info-50 px-1 py-px text-[10.5px] font-medium text-info-700">
                            AI
                          </span>
                        ) : null}
                        <span className="min-w-0 flex-1 truncate">{problem.title}</span>
                        {problem.page ? <span className="shrink-0 text-xs text-slate-400">第 {problem.page} 页</span> : null}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : (
                <div className="rounded-lg border border-success-200 bg-success-50 px-3 py-2 text-xs text-success-700">
                  所有必须处理项已判定为误报或无异常。
                </div>
              )}

              {nextMaterial ? (
                <div className="flex items-center gap-2 rounded-lg border border-primary-200 bg-primary-50 px-3 py-2 text-xs text-primary-700">
                  <ArrowRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>
                    下一份待复核：<strong className="font-semibold">{nextTitle}</strong>
                    {typeof nextMaterial.pending_findings === "number" ? `（待判定 ${nextMaterial.pending_findings} 条）` : ""}
                  </span>
                </div>
              ) : (
                <div className="rounded-lg border border-border bg-surface-50 px-3 py-2 text-xs text-slate-600">
                  这是当前序列的最后一份材料，完成后可留在本页查看结论或返回复核清单。
                </div>
              )}
            </div>
          )}
        </div>

        <footer className="flex items-center justify-end gap-2 border-t border-border px-4 py-3">
          {isCompleted ? (
            <>
              <button
                type="button"
                onClick={onClose}
                className="rounded-md border border-border bg-white px-3.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-surface-100"
              >
                关闭
              </button>
              <button
                type="button"
                disabled={isSubmitting}
                onClick={() => void onReopen()}
                data-testid="gbc-review-complete-reopen"
                className="rounded-md border border-primary-600 bg-primary-600 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-primary-700 disabled:opacity-50"
              >
                {isSubmitting ? "提交中…" : "重新复核"}
              </button>
            </>
          ) : isBlocked ? (
            <>
              {(pendingManualChecks.length > 0 || hasBlockingObligationGate) && onJumpToManualCheck ? (
                pendingItems.length > 0 ? (
                  <button
                    type="button"
                    onClick={() => {
                      onJumpToManualCheck(pendingManualChecks[0]?.id ?? null);
                      onClose();
                    }}
                    data-testid="gbc-complete-jump-manual-check"
                    className="rounded-md border border-border bg-white px-3.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-surface-100"
                  >
                    去人工核对 →
                  </button>
                ) : (
                  <>
                    <button
                      type="button"
                      onClick={onClose}
                      className="rounded-md border border-border bg-white px-3.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-surface-100"
                    >
                      继续复核
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        onJumpToManualCheck(pendingManualChecks[0]?.id ?? null);
                        onClose();
                      }}
                      data-testid="gbc-complete-jump-manual-check"
                      className="rounded-md border border-primary-600 bg-primary-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-primary-700"
                    >
                      {pendingManualChecks.length > 0 ? "去人工核对 →" : "去核对未完成 →"}
                    </button>
                  </>
                )
              ) : null}
              {pendingItems.length > 0 ? (
                <button
                  type="button"
                  onClick={() => {
                    onJumpToProblem(pendingItems[0].problem.id);
                    onClose();
                  }}
                  data-testid="gbc-complete-jump-first"
                  className="rounded-md border border-primary-600 bg-primary-600 px-4 py-1.5 text-xs font-medium text-white hover:bg-primary-700"
                >
                  处理第一条
                </button>
              ) : !(pendingManualChecks.length > 0 || hasBlockingObligationGate) || !onJumpToManualCheck ? (
                <button
                  type="button"
                  onClick={onClose}
                  className="rounded-md border border-primary-600 bg-primary-600 px-4 py-1.5 text-xs font-medium text-white hover:bg-primary-700"
                >
                  继续复核
                </button>
              ) : null}
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={onClose}
                className="rounded-md border border-border bg-white px-3.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-surface-100"
              >
                留在本份
              </button>
              {nextMaterial && onConfirmCompleteAndStay ? (
                <button
                  type="button"
                  disabled={isSubmitting}
                  onClick={() => void onConfirmCompleteAndStay()}
                  data-testid="gbc-review-complete-and-stay"
                  className="rounded-md border border-primary-300 bg-primary-50 px-3.5 py-1.5 text-xs font-medium text-primary-800 hover:bg-primary-100 disabled:opacity-50"
                >
                  {isSubmitting ? "提交中…" : "完成并导出报告"}
                </button>
              ) : null}
              <button
                type="button"
                disabled={isSubmitting}
                onClick={() => void onConfirmComplete()}
                data-testid="gbc-review-complete-confirm"
                className="inline-flex items-center gap-1 rounded-md border border-primary-600 bg-primary-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-primary-700 disabled:opacity-50"
              >
                {isSubmitting ? "提交中…" : nextMaterial ? "完成并进入下一份 →" : "确认完成复核"}
              </button>
            </>
          )}
        </footer>
      </div>
    </div>
  );
}

export default CompleteReviewDialog;
