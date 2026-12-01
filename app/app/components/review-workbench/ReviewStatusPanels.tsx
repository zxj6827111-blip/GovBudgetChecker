/**
 * 复核页的三类状态：AI 文字检查（执行与覆盖）、整体检查（未能自动核对的检查）、
 * 人工复核进度（必须处理的问题与未能自动核对的检查）。三者分开记录，不能互相替代：
 * AI 4/4 完成不代表整体检查完成，更不代表人工复核完成。
 *
 * 常驻的只有两枚状态标识（AI 检查、完成条件）；剩余条数已在页签上，这里不再
 * 重复。AI 标识同时写出未完成的专项与页码，问题队列里不再另放一条检查范围条。
 * 点开后在问题栏内一次说清三类状态、处理计数和服务端给出的全部阻塞原因。
 * 完成与否仍由服务端门禁判定。
 */
"use client";

import { useEffect, useRef } from "react";
import { AlertTriangle, CheckCircle2, ChevronRight, Info, X } from "lucide-react";

import { AiScopeBanner } from "../AiScopeBanner";
import { formatPageList, type AiScopeView } from "../../../lib/aiScope";
import type { ReviewDiagnosticItem } from "../../../lib/uiAdapters";

type ChipTone = "success" | "warning" | "danger" | "muted";

const CHIP_TONE_CLASSES: Record<ChipTone, string> = {
  success: "text-success-700",
  warning: "text-warning-700",
  danger: "text-danger-700",
  muted: "text-slate-500",
};

function ChipIcon({ tone }: { tone: ChipTone }) {
  if (tone === "success") return <CheckCircle2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />;
  if (tone === "muted") return <Info className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />;
  return <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />;
}

/**
 * 状态条上的短标签：count 是检查单元完成计数，where 是未检的专项与页码，或全部完成时
 * 的大模型发现条数（窄栏时只截断 where）；完整说法放在悬停提示和状态说明里。
 * 写明“单元”，避免把 4/4 读成问题条数。
 */
export function aiScopeChipParts(scope: AiScopeView | undefined, aiFindingCount?: number): { count: string; where: string } {
  if (!scope) return { count: "AI 检查未记录", where: "" };
  if (scope.requested === false) return { count: "AI 检查未执行", where: "" };
  if (scope.planned !== null && scope.succeeded !== null && scope.planned > 0) {
    const complete = scope.succeeded >= scope.planned && !scope.failed;
    const count = `AI 检查完成 ${scope.succeeded}/${scope.planned} 单元`;
    if (complete && scope.uncoveredPages.length === 0) {
      return { count, where: aiFindingCount === undefined ? "" : `发现 ${aiFindingCount} 条` };
    }
    const where = scope.failedGroups.length > 0
      ? scope.failedGroups.map((group) => `${group.specialtyLabel}${group.pagesLabel}`).join("；")
      : scope.uncoveredPages.length > 0 ? `未覆盖${formatPageList(scope.uncoveredPages)}` : "";
    return { count, where: where ? `未完成：${where}` : "未完成" };
  }
  return { count: `AI 检查${scope.recorded ? scope.stateLabel : "未记录"}`, where: "" };
}

export function aiScopeChipLabel(scope: AiScopeView | undefined, aiFindingCount?: number): string {
  const { count, where } = aiScopeChipParts(scope, aiFindingCount);
  return where ? `${count} · ${where}` : count;
}

function aiScopeChipTitle(scope: AiScopeView | undefined, aiFindingCount?: number): string {
  if (!scope) return "AI 文字检查：未记录";
  return [
    `${scope.headline}（${scope.conclusionScopeLabel}）`,
    scope.planned ? `检查单元是大模型的调用分段，不是问题条数${scope.unitBreakdown ? `：共 ${scope.planned} 个 = ${scope.unitBreakdown}` : ""}` : null,
    aiFindingCount === undefined ? null : `大模型发现 ${aiFindingCount} 条，按“必须处理 / 参考”分在两个页签`,
    ...scope.failedUnits.map((unit) => `未完成：${unit.specialtyLabel} · ${unit.pagesLabel} · ${unit.statusLabel}`),
    "点击查看检查与复核状态",
  ].filter((line): line is string => line !== null).join("\n");
}

export interface ReviewProgressCounts {
  requiredTotal: number;
  confirmed: number;
  ignored: number;
  inPackage: number;
  needsReview: number;
  pending: number;
  /** 补核块不可用（旧后端/旧数据）时为 null。 */
  obligationTotal: number | null;
  obligationPending: number | null;
  /** v3 报告处理摘要；旧结果没有时保持 null，回退到义务覆盖提示。 */
  coverageState?: string | null;
  technicalDiagnosticTotal?: number | null;
  materialDefectBlockedTotal?: number | null;
  checkComplete?: boolean | null;
}

export interface ReviewStatusChipsProps {
  aiScope?: AiScopeView;
  /** 本次大模型发现条数；没有来源分桶（旧结果）时不传。 */
  aiFindingCount?: number;
  /** 服务端门禁是否已放行（已完成复核时也视为满足）。 */
  canComplete: boolean;
  open: boolean;
  /** AI 标识打开时直接定位到 AI 文字检查一节；完成条件标识从头看。 */
  onOpen: (section: "ai" | null) => void;
}

export function ReviewStatusChips({ aiScope, aiFindingCount, canComplete, open, onOpen }: ReviewStatusChipsProps) {
  const aiTone: ChipTone = aiScope?.tone ?? "muted";
  const gateTone: ChipTone = canComplete ? "success" : "warning";
  const chipClass = (tone: ChipTone) => `inline-flex items-center gap-1 whitespace-nowrap rounded px-0.5 py-0.5 text-[11px] hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400 ${CHIP_TONE_CLASSES[tone]}`;
  const aiParts = aiScopeChipParts(aiScope, aiFindingCount);
  return (
    // 两项占外层一行的剩余宽度：窄时先截断 AI 标识里的页码，不把右侧按钮挤到第二行。
    // 换行只看这里的显式最小宽度（完成计数 + 完成条件），文字本身的长度不参与。
    <div className="flex min-w-[17rem] flex-1 items-center gap-x-3" aria-label="检查与复核状态">
      <button type="button" onClick={() => onOpen("ai")} aria-expanded={open} data-testid="gbc-review-state-ai" data-tone={aiTone} className={`${chipClass(aiTone)} min-w-0`}
        title={aiScopeChipTitle(aiScope, aiFindingCount)}>
        <ChipIcon tone={aiTone} /><span className="shrink-0">{aiParts.count}</span>
        {aiParts.where ? <span className="min-w-0 truncate" data-testid="gbc-review-state-ai-where">· {aiParts.where}</span> : null}
      </button>
      <button type="button" onClick={() => onOpen(null)} aria-expanded={open} data-testid="gbc-review-state-progress" data-tone={gateTone} className={`${chipClass(gateTone)} shrink-0`}>
        <ChipIcon tone={gateTone} />{canComplete ? "完成条件已满足" : "完成条件未满足"}<ChevronRight className="h-3 w-3" aria-hidden="true" />
      </button>
    </div>
  );
}

export interface ReviewInfoPanelProps {
  aiScope?: AiScopeView;
  progress: ReviewProgressCounts;
  /** 服务端完成门禁给出的阻塞原因（已转成中文）。 */
  gateBlockerLines: string[];
  savedAtText: string | null;
  onClose: () => void;
  onShowRequired: () => void;
  /** 查看参考条目；传 "ai" 时直接带上「大模型」来源筛选，避免在全量参考里翻找。 */
  onShowReference: (source?: "ai") => void;
  onRecheck?: () => void;
  /** 从检查范围条的“详情”进入时直接定位到 AI 文字检查一节。 */
  focusSection?: "ai" | null;
  /** 技术诊断与未完成检查明细（v3）。 */
  diagnostics?: ReviewDiagnosticItem[];
  diagnosticsLoading?: boolean;
  diagnosticsError?: string;
  onRetryDiagnostics?: () => void;
  diagnosticTotal?: number;
  onMoreDiagnostics?: () => void;
  /** 点击诊断页码跳转到左侧 PDF 原文对应页。 */
  onJumpToPage?: (page: number, item: ReviewDiagnosticItem) => void;
}

const BUTTON = "rounded-md border border-border px-3 py-1.5 text-xs text-slate-700 hover:bg-surface-100";
const SECTION = "border-b border-border pb-4";
const HEADING = "mb-1.5 text-sm font-semibold text-slate-900";

export function ReviewInfoPanel({
  aiScope,
  progress,
  gateBlockerLines,
  savedAtText,
  onClose,
  onShowRequired,
  onShowReference,
  onRecheck,
  focusSection = null,
  diagnostics = [],
  diagnosticsLoading,
  diagnosticsError,
  onRetryDiagnostics,
  diagnosticTotal,
  onMoreDiagnostics,
  onJumpToPage,
}: ReviewInfoPanelProps) {
  const aiSectionRef = useRef<HTMLElement>(null);
  useEffect(() => {
    if (focusSection === "ai") aiSectionRef.current?.scrollIntoView({ block: "start" });
  }, [focusSection]);
  const handled = progress.confirmed + progress.ignored + progress.inPackage;
  const requiredHandled = handled;
  const requiredAll = progress.requiredTotal;
  const coverageLabel = progress.coverageState === "partial"
    ? "部分完成"
    : progress.coverageState === "complete" ? "完整" : "未知";
  return (
    <div
      className="absolute inset-0 z-40 flex flex-col bg-white"
      data-testid="gbc-review-info-panel"
      onKeyDown={(event) => { if (event.key === "Escape") onClose(); }}
    >
      <div className="flex shrink-0 items-center justify-between border-b border-border px-4 py-2.5">
        <strong className="text-sm font-semibold text-slate-900">检查与复核状态</strong>
        <button type="button" onClick={onClose} aria-label="关闭说明" data-testid="gbc-review-info-panel-close" className="rounded p-1 text-slate-500 hover:bg-surface-100">
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-4 py-4 text-sm leading-relaxed text-slate-700">
        <section className={SECTION} data-testid="gbc-review-info-progress">
          <h3 className={HEADING}>
            人工复核：必须处理 {requiredHandled}/{requiredAll}
          </h3>
          <p className="mb-2 text-xs text-slate-600" data-testid="gbc-review-status-bar-counts">
            正式问题：已确认 {progress.confirmed} · 已忽略 {progress.ignored} · 已进整改包 {progress.inPackage} · 待复核 {progress.needsReview} · 待处理 {progress.pending}
            {savedAtText ? <span className="ml-2 text-slate-400">{savedAtText}</span> : null}
          </p>
          {gateBlockerLines.length > 0 ? (
            <div className="mb-2 rounded-md bg-warning-50 px-3 py-2 text-xs text-warning-700" data-testid="gbc-review-gate-blockers">
              <span className="font-medium">当前无法完成复核：</span>
              <ul className="mt-1 list-disc space-y-0.5 pl-4">
                {gateBlockerLines.map((line) => <li key={line} data-testid="gbc-review-gate-blocker-item">{line}</li>)}
              </ul>
            </div>
          ) : (
            <p className="mb-2 text-xs text-success-700">服务端完成条件已满足。</p>
          )}
          <p className="mb-2 text-xs text-slate-500">系统检出的正式问题需确认（或记录理由后忽略）；具体材料疑点仍在「参考」区，技术诊断不进入问题队列。</p>
          <div className="flex flex-wrap gap-2">
            <button type="button" className={BUTTON} onClick={onShowRequired}>查看必须处理</button>
          </div>
        </section>
        <section className={SECTION}>
          <h3 className={HEADING}>整体检查</h3>
          {progress.coverageState ? (
            progress.checkComplete === true ? (
              <p>本次检查覆盖完整，未发现内部关系未完成。</p>
            ) : (
              <p>
                本次检查结果尚不完整：覆盖状态为{coverageLabel}
                {typeof progress.technicalDiagnosticTotal === "number" && progress.technicalDiagnosticTotal > 0
                  ? `；技术诊断 ${progress.technicalDiagnosticTotal} 项`
                  : ""}
                {typeof progress.materialDefectBlockedTotal === "number" && progress.materialDefectBlockedTotal > 0
                  ? `；材料缺陷阻断 ${progress.materialDefectBlockedTotal} 项`
                  : ""}
                。已发现的问题可继续核实，技术诊断不需要逐项人工表态。
              </p>
            )
          ) : progress.obligationPending === null ? (
            <p>当前复核上下文没有提供检查覆盖信息。</p>
          ) : progress.obligationPending > 0 ? (
            <p>已发现的问题可继续核实；本次检查有 {progress.obligationPending} 项内部关系未完成，结果尚不完整。相关技术记录保留在材料检查档案中，不需要逐项人工表态。</p>
          ) : (
            <p>当前没有未完成的检查义务；完整覆盖状态以报告处理摘要为准。</p>
          )}
          <p className="mt-1 text-xs text-slate-500">这是整体检查覆盖度，与 AI 文字检查是否执行完成分开记录。</p>
          {diagnosticsLoading ? <p role="status">正在读取检查明细…</p> : null}
          {diagnosticsError ? (
            <p role="alert">{diagnosticsError} <button type="button" className="underline" onClick={onRetryDiagnostics}>重试</button></p>
          ) : null}
          {diagnostics.length > 0 ? (
            <div className="mt-3 space-y-2" data-testid="gbc-review-diagnostics-list">
              <div className="text-xs font-medium text-slate-700">具体未完成项与技术说明（{diagnosticTotal ?? diagnostics.length} 项）</div>
              <ul className="space-y-1.5">
                {[
                  ...diagnostics.filter((item) => item.recordType === "unfinished_check" || item.recordType === "structured_review"),
                  ...diagnostics.filter((item) => item.recordType !== "unfinished_check" && item.recordType !== "structured_review"),
                ].map((item) => (
                  <li
                    key={item.id}
                    data-testid="gbc-review-diagnostic-item"
                    className="rounded-md border border-border bg-surface-50 px-2.5 py-2 text-xs text-slate-700"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="font-medium text-slate-900">{item.title}</span>
                      {item.page && onJumpToPage ? (
                        <button
                          type="button"
                          onClick={() => onJumpToPage(item.page!, item)}
                          className="shrink-0 whitespace-nowrap text-primary-700 hover:underline"
                          data-testid={`gbc-review-diagnostic-jump-${item.id}`}
                        >
                          第 {item.page} 页 ↖
                        </button>
                      ) : item.page ? (
                        <span className="shrink-0 whitespace-nowrap text-slate-500">第 {item.page} 页</span>
                      ) : null}
                    </div>
                    {item.message && item.message !== item.title ? (
                      <p className="mt-1 whitespace-pre-line text-slate-600">{item.message}</p>
                    ) : null}
                    {item.suggestion ? (
                      <p className="mt-1 text-slate-500">处理建议：{item.suggestion}</p>
                    ) : null}
                  </li>
                ))}
              </ul>
              {onMoreDiagnostics && !diagnosticsError ? (
                <button type="button" className={BUTTON} disabled={diagnosticsLoading} onClick={onMoreDiagnostics}>读取更多检查明细</button>
              ) : null}
            </div>
          ) : null}
        </section>
        <section ref={aiSectionRef} data-testid="gbc-review-info-ai">
          <h3 className={HEADING}>AI 文字检查</h3>
          {aiScope ? (
            <AiScopeBanner scope={aiScope} testId="gbc-review-ai-scope-panel" onRecheck={aiScope.needsRecheck ? onRecheck : undefined} recheckLabel="重新分析补检" />
          ) : <p>本次分析没有记录 AI 文字检查的执行情况。</p>}
          {aiScope?.tone === "success" && aiScope.conclusionScope === "incomplete_scope" ? (
            <p className="mt-2 text-xs text-warning-700" data-testid="gbc-review-ai-scope-incomplete-note">
              AI 文字检查本身已全部完成；“检查未完成”指本次分析仍有内部关系未完成，结果尚不完整。
            </p>
          ) : null}
          <p className="mt-2 text-xs text-slate-500">大模型复核发现在问题清单中独立分区展示，可对照原文确认入整改清单（不阻断完成复核）；证据不足条目留在下方“仅供参考”。</p>
          <button type="button" className={`${BUTTON} mt-2`} onClick={() => onShowReference("ai")}>查看大模型参考条目</button>
        </section>
      </div>
    </div>
  );
}
