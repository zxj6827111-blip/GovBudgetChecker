/**
 * IssueCard：审核工作台右侧手风琴列表与展开详情卡（Plan A Demo 1:1 还原）。
 *
 * - Collapsed（IssueRow）：严格单行「彩色编号圆 + 单行标题 + 状态 + P# + ▸」，无重复灰字。
 * - Expanded（IssueCard）：三段式阅读（标题摘要 + 三栏大字对照 → 证据 A/B/C + 修改建议 → 默认折叠计算明细与检查依据 + 处理记录）。
 * - Actionbar（IssueDecisionFooter）：底部固定两行大按钮，保留快捷键提示（C / I / N / K / J）。
 */
"use client";

import { useState } from "react";
import { ChevronDown, ChevronRight, ChevronUp } from "lucide-react";

import { FindingSourceDetails } from "../FindingSourceDetails";
import { ExpenditureContextTable } from "./ExpenditureContextTable";
import {
  HorizontalReconciliationTable,
  StructuredBreakdownPanel,
  VerticalCalculationTable,
} from "./IssueReconciliationPanels";
import { getSeverityMeta, normalizeSeverityCode, type SeverityCode } from "../../../lib/issueSeverity";
import type { Problem } from "../../../lib/mock";
import type { UnfinishedCheckGroup } from "../../../lib/uiAdapters";
import { ignoreReasonLabel, parseDecisionNote } from "./reviewDecisionNotes";
import type { ObligationCascadeItemRecord, ObligationReviewItemRecord } from "./reviewLifecycleAdapters";
import type { ObligationPanelDecision } from "./ObligationDecisionPanel";
import {
  buildAmountComparison,
  buildCalculationGroups,
  buildEvidenceRefDisplay,
  buildStructuredIssueBreakdown,
  detailSummary,
  formatEvidenceBadgeLabel,
  humanizeSuggestion,
  isBudgetProblem,
  selectCardEvidenceRefs,
  splitBlankZeroSummary,
  type RelatedRootCauseLink,
} from "./reviewReadingAdapters";
import {
  canReviewProblem,
  effectiveDisplaySeverity,
  isAiCandidateProblem,
  isProblemDegraded,
  type WorkflowIssueRecord,
} from "./reviewWorkbenchAdapters";
import { getReviewSeverityStyle } from "./reviewSeverityTokens";
import { OBLIGATION_DECISION_LABELS, isObligationProblem, type ObligationDecision } from "./obligationProblems";

export type IssueWorkflowAction = "confirm" | "ignore" | "note" | "restore";

function sourceLabel(problem: Problem): string {
  const mapped = (problem.findingSources ?? (problem.source === "ai" || problem.source === "rule" ? [problem.source] : []))
    .map((source) => (source === "ai" ? "大模型" : "本地规则"));
  if (mapped.length > 0) return mapped.join(" + ");
  if (problem.source === "obligation") return "未能自动核对";
  if (problem.source === "manual_review") return "系统复核";
  return "规则检测";
}

function sourceBadgeInfo(problem: Problem): { shortLabel: string; fullLabel: string; pillClass: string } | null {
  const sources = new Set<"ai" | "rule">(
    problem.findingSources
    ?? (problem.source === "ai" ? ["ai"] : problem.source === "rule" ? ["rule"] : []),
  );
  if (sources.has("ai") && sources.has("rule")) {
    return {
      shortLabel: "规则＋AI",
      fullLabel: problem.sourceRelationLabel ? `大模型 + 本地规则 · ${problem.sourceRelationLabel}` : "大模型 + 本地规则",
      pillClass: "border-primary-200 bg-primary-50 text-primary-700",
    };
  }
  if (sources.has("ai") || problem.source === "ai") {
    return {
      shortLabel: "AI",
      fullLabel: problem.sourceRelationLabel ? `大模型 · ${problem.sourceRelationLabel}` : "大模型",
      pillClass: "border-info-200 bg-info-50 text-info-700",
    };
  }
  if (sources.has("rule") || problem.source === "rule") {
    return {
      shortLabel: "规则",
      fullLabel: problem.sourceRelationLabel ? `本地规则 · ${problem.sourceRelationLabel}` : "本地规则",
      pillClass: "border-slate-200 bg-slate-100 text-slate-600",
    };
  }
  return null;
}

export function WorkflowStatusBadge({ workflowStatus }: { workflowStatus: string | null }) {
  if (workflowStatus === "verified_issue") return <span className="shrink-0 rounded-full bg-success-100 px-2 py-0.5 text-[11px] font-medium text-success-700">✓ 已确认有问题</span>;
  if (workflowStatus === "verified_ok") return <span className="shrink-0 rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600">✓ 已核对无误</span>;
  if (workflowStatus === "not_applicable") return <span className="shrink-0 rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-500">不适用</span>;
  if (workflowStatus === "needs_review") return <span className="shrink-0 rounded-full bg-warning-100 px-2 py-0.5 text-[11px] font-medium text-warning-800">需重新确认</span>;
  if (workflowStatus === "confirmed") return <span className="shrink-0 rounded-full bg-success-100 px-2 py-0.5 text-[11px] font-medium text-success-700">✓ 已确认</span>;
  if (workflowStatus === "no_issue") return <span className="shrink-0 rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-500">✗ 误报</span>;
  if (workflowStatus === "in_package") return <span className="shrink-0 rounded-full bg-success-100 px-2 py-0.5 text-[11px] font-medium text-success-700">已进整改包</span>;
  return null;
}

export interface IssueRowProps {
  problem: Problem;
  itemNumber?: string | number;
  isReference?: boolean;
  isActive: boolean;
  workflowStatus: string | null;
  onSelect: () => void;
}

/** 未展开单行项：严格单行「彩色编号 + 单行标题 + 状态 + 页码 + ▸」，不显示灰字说明。 */
export function IssueRow({
  problem,
  itemNumber,
  isReference = false,
  isActive,
  workflowStatus,
  onSelect,
}: IssueRowProps) {
  const displaySev = effectiveDisplaySeverity(problem);
  const isManual =
    displaySev === "manual_review"
    || (!isAiCandidateProblem(problem) && problem.reviewKind === "manual_review")
    || isObligationProblem(problem);
  const sevStyle = getReviewSeverityStyle(displaySev, { isManualReviewKind: isManual, isReference });
  const sourceBadge = sourceBadgeInfo(problem);
  const isConfirmed = workflowStatus === "confirmed" || workflowStatus === "verified_issue" || workflowStatus === "in_package";
  const isIgnored = workflowStatus === "no_issue" || workflowStatus === "verified_ok" || workflowStatus === "not_applicable";
  const isDecided = isConfirmed || isIgnored;

  return (
    <div
      onClick={onSelect}
      role="button"
      tabIndex={0}
      aria-expanded="false"
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect();
        }
      }}
      data-testid={`gbc-review-issue-card-${problem.id}`}
      data-review-problem-id={problem.id}
      data-workflow-status={workflowStatus ?? "pending"}
      aria-current={isActive ? "true" : undefined}
      title={problem.title}
      className="my-1 grid cursor-pointer grid-cols-[24px_minmax(0,1fr)_auto] items-center gap-2.5 rounded-lg border border-border bg-white px-3 py-2 text-[13.5px] leading-[1.4] shadow-sm transition-all hover:border-primary-300 hover:bg-primary-50/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
    >
      <span
        className={`grid h-6 w-6 shrink-0 place-items-center rounded-full text-[11.5px] font-bold ${
          isConfirmed ? "bg-success-600 text-white" : isIgnored ? "bg-slate-400 text-white" : sevStyle.circleClass
        }`}
      >
        {isConfirmed ? "✓" : isIgnored ? "✗" : itemNumber ?? "•"}
      </span>
      <span
        className={`truncate ${
          isIgnored
            ? "text-slate-400 line-through"
            : isDecided
              ? "text-slate-400"
              : "text-slate-800"
        }`}
      >
        {problem.title}
      </span>
      <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap text-xs text-slate-500">
        {isConfirmed ? (
          <span className="text-[11.5px] font-semibold text-success-700">
            {workflowStatus === "in_package" ? "✓ 已进整改包" : "✓ 已确认"}
          </span>
        ) : null}
        {isIgnored ? <span className="text-[11.5px] font-semibold text-slate-400">✗ 误报</span> : null}
        {sourceBadge ? (
          <span
            data-testid="gbc-review-row-source-badge"
            title={sourceBadge.fullLabel}
            className={`inline-flex items-center rounded border px-1 py-px text-[10.5px] font-medium leading-none ${sourceBadge.pillClass}`}
          >
            {sourceBadge.shortLabel}
          </span>
        ) : null}
        {problem.page ? <span className="text-[11.5px] tabular-nums text-slate-500">P{problem.page}</span> : null}
        <ChevronRight className="h-3.5 w-3.5 text-slate-400" aria-hidden="true" />
      </span>
    </div>
  );
}

export interface LinkedUnfinishedGroupContext {
  group: UnfinishedCheckGroup;
  mode: "manual_required" | "covered_by_issue" | "notice_only";
  records: ObligationReviewItemRecord[];
  unhandledRecords: ObligationReviewItemRecord[];
  handledLabel: string | null;
  handledNote: string | null;
  open: () => void;
  locate: () => void;
}

export interface UnfinishedChecksLinkData {
  count: number;
  open: () => void;
  groups?: LinkedUnfinishedGroupContext[];
}

export interface IssueCardProps {
  problem: Problem;
  itemNumber?: string | number;
  workflowStatus: string | null;
  workflowNote?: string;
  workflowInherited?: boolean;
  workflowRecord?: WorkflowIssueRecord;
  positionLabel?: string;
  isReference?: boolean;
  onCollapse?: () => void;
  selectedEvidenceRefKey?: string | null;
  onLoadEvidence?: () => void;
  evidenceRequest?: { error?: string };
  onSelectEvidenceRef?: (refKey: string) => void;
  onSelectPage?: (page: number) => void;
  cascadedChecks?: ObligationCascadeItemRecord[];
  unfinishedChecksLink?: UnfinishedChecksLinkData;
  readOnly?: boolean;
  submittingUnfinishedGroupId?: string | null;
  onStartUnfinishedGroupDecision?: (ctx: LinkedUnfinishedGroupContext, decision: ObligationPanelDecision) => void;
  onUndoUnfinishedGroupDecision?: (ctx: LinkedUnfinishedGroupContext) => void;
  onConfirmUnit?: (problem: Problem) => void;
  confirmUnitBusy?: boolean;
  relatedRootCauses?: RelatedRootCauseLink[];
  onSelectRelatedProblem?: (problemId: string) => void;
}

function isCompactValue(value: string): boolean {
  return value.length <= 16;
}

export function IssueCard({
  problem,
  itemNumber,
  workflowStatus,
  workflowNote,
  workflowInherited,
  workflowRecord,
  positionLabel,
  isReference = false,
  onCollapse,
  selectedEvidenceRefKey,
  onLoadEvidence,
  evidenceRequest,
  onSelectEvidenceRef,
  onSelectPage,
  cascadedChecks,
  unfinishedChecksLink,
  readOnly = false,
  submittingUnfinishedGroupId = null,
  onStartUnfinishedGroupDecision,
  onUndoUnfinishedGroupDecision,
  relatedRootCauses,
  onSelectRelatedProblem,
}: IssueCardProps) {
  const [showAllEvidenceRefs, setShowAllEvidenceRefs] = useState(false);
  const isAiCandidate = isAiCandidateProblem(problem);
  const displaySev = effectiveDisplaySeverity(problem);
  const isManual =
    displaySev === "manual_review"
    || (!isAiCandidate && problem.reviewKind === "manual_review")
    || isObligationProblem(problem);
  const sevStyle = getReviewSeverityStyle(displaySev, { isManualReviewKind: isManual, isReference });
  const sourceBadge = sourceBadgeInfo(problem);
  const degraded = isProblemDegraded(problem);
  const sources = sourceLabel(problem);
  const groups = onLoadEvidence ? [] : buildCalculationGroups(problem);
  const horizontalGroups = groups.filter((group) => group.direction === "horizontal");
  const verticalGroups = groups.filter((group) => group.direction !== "horizontal");
  const structuredBreakdown = !onLoadEvidence && !problem.expenditureContext && groups.length === 0
    ? buildStructuredIssueBreakdown(problem)
    : null;
  const comparison = buildAmountComparison(problem, groups);
  const showTopComparisonBox = Boolean(
    comparison
      && structuredBreakdown?.kind !== "narrative_sum"
      && (
        (problem.actual && problem.expected)
        || (!structuredBreakdown && (problem.actual || problem.expected || problem.difference))
        || (!problem.expenditureContext && groups.length === 0 && !structuredBreakdown)
      ),
  );
  const evidenceRefs = onLoadEvidence
    ? (problem.manualReviewType === "merge_conflict" ? [] : problem.evidenceRefs ?? [])
    : selectCardEvidenceRefs(problem);
  const hasCalculationDetails = Boolean(problem.expenditureContext) || groups.length > 0 || Boolean(structuredBreakdown);
  const visibleEvidenceRefs = !showAllEvidenceRefs && evidenceRefs.length > 6 ? evidenceRefs.slice(0, 4) : evidenceRefs;
  const summary = detailSummary(problem.title, problem.description, isBudgetProblem(problem));
  const { mainText: summaryMain, blankNotes } = splitBlankZeroSummary(summary);
  const displayLeadText = structuredBreakdown?.leadSummary ?? summaryMain;
  const { ignoreReason, userNote } = parseDecisionNote(workflowNote);
  const compactComparison = comparison?.values.every(isCompactValue) ?? false;
  const quote = problem.snippet ? (problem.sourceIdentityVerified ? `“${problem.snippet}”` : problem.snippet) : "";
  const verified = problem.sourceIdentityVerified === true;

  const unlocatedReasonLabels = Array.from(
    new Set([...(problem.evidenceMissing ?? []), ...(problem.evidenceVerificationReasons ?? [])]),
  ).flatMap((reason) => {
    if (reason.includes("text_not_found_on_page")) return ["引用原文未在对应页找到"];
    if (reason.includes("missing_or_invalid_source_identity")) return ["证据未绑定当前 PDF 原件"];
    if (reason.includes("missing_bbox")) return ["缺少精确坐标"];
    if (reason.includes("page_out_of_range")) return ["页码超出范围"];
    return [];
  });

  const linkedGroups = unfinishedChecksLink?.groups ?? [];
  const manualLinkedGroups = linkedGroups.filter((ctx) => ctx.mode === "manual_required");
  const resolvedManualGroups = manualLinkedGroups.filter(
    (ctx) => ctx.records.length > 0 && ctx.unhandledRecords.length === 0 && Boolean(ctx.handledLabel),
  );
  const pendingManualGroups = manualLinkedGroups.filter(
    (ctx) => !(ctx.records.length > 0 && ctx.unhandledRecords.length === 0 && Boolean(ctx.handledLabel)),
  );
  const allLinkedManualResolved = linkedGroups.length > 0 && manualLinkedGroups.length > 0 && pendingManualGroups.length === 0;
  const resolvedDecisionSummary = Array.from(
    new Set(resolvedManualGroups.map((ctx) => ctx.handledLabel).filter(Boolean)),
  ).join("、");
  const hasPartialManualResolved = linkedGroups.length > 0 && manualLinkedGroups.length > 0 && resolvedManualGroups.length > 0 && pendingManualGroups.length > 0;

  const isConfirmed = workflowStatus === "confirmed" || workflowStatus === "in_package";
  const isIgnored = workflowStatus === "no_issue";

  return (
    <article
      data-testid="gbc-review-issue-detail"
      data-detail-problem-id={problem.id}
      data-workflow-status={workflowStatus ?? "pending"}
      className="min-w-0 text-slate-800"
    >
      {/* 手风琴专属顶栏：自带当前题号圆形徽章（如 ②），与上方闭合行明确区隔 */}
      <header className="flex items-start gap-2.5 border-b border-primary-200 bg-primary-50/90 px-3.5 py-2.5">
        <span
          className={`mt-0.5 grid h-6 w-6 shrink-0 place-items-center rounded-full text-xs font-bold shadow-sm ${
            isConfirmed ? "bg-success-600 text-white" : isIgnored ? "bg-slate-400 text-white" : sevStyle.circleClass
          }`}
        >
          {isConfirmed ? "✓" : isIgnored ? "✗" : itemNumber ?? "•"}
        </span>
        <div className="min-w-0 flex-1">
          <h2 className="gbc-d-title break-words text-[16px] font-bold leading-[1.35] text-slate-900">
            {problem.title}
          </h2>
          <div className="gbc-d-meta mt-1 flex flex-wrap items-center gap-1.5 text-xs text-slate-500">
            <span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-semibold ${sevStyle.pillClass}`}>
              {sevStyle.label}
            </span>
            {sourceBadge ? (
              <span
                data-testid="gbc-review-card-source-badge"
                title={sourceBadge.fullLabel}
                className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${sourceBadge.pillClass}`}
              >
                {sourceBadge.shortLabel === "规则＋AI" ? "规则＋AI" : sourceBadge.shortLabel === "AI" ? "大模型" : "本地规则"}
                {problem.sourceRelationLabel ? ` · ${problem.sourceRelationLabel}` : ""}
              </span>
            ) : null}
            {isAiCandidate ? (
              <span className="inline-flex items-center rounded-full border border-info-200 bg-info-50 px-2 py-0.5 text-[11px] font-medium text-info-700">
                AI 复核 · 不阻断完成
              </span>
            ) : null}
            <span data-testid="gbc-review-issue-position" className="tabular-nums">
              {[positionLabel, problem.page ? `第 ${problem.page} 页` : ""].filter(Boolean).join(" · ")}
            </span>
            {problem.usesManualFill ? (
              <span className="rounded-full bg-warning-100 px-2 py-0.5 text-[11px] font-medium text-warning-800">含人工补录</span>
            ) : null}
            {degraded ? (
              <span
                className="rounded-full bg-warning-100 px-2 py-0.5 text-[11px] font-medium text-warning-800"
                data-testid={`gbc-review-issue-degraded-badge-${problem.id}`}
              >
                证据不足待复核
              </span>
            ) : null}
            <WorkflowStatusBadge workflowStatus={workflowStatus} />
          </div>
        </div>
        {onCollapse ? (
          <button
            type="button"
            onClick={onCollapse}
            data-testid="gbc-review-collapse-card"
            className="shrink-0 inline-flex items-center gap-0.5 rounded border border-primary-200 bg-white px-2 py-0.5 text-xs font-medium text-slate-600 hover:bg-primary-100/60 hover:text-slate-900"
          >
            收起 <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        ) : null}
      </header>

      <div className={`min-w-0 border-l-4 p-3.5 ${sevStyle.cardBorderLeftClass}`}>

      {displayLeadText ? (
        <p className="gbc-d-brief mb-2 whitespace-pre-line break-words text-[14px] leading-[1.65] text-slate-700">
          {displayLeadText}
        </p>
      ) : null}
      <FindingSourceDetails problem={problem} decisions={workflowRecord?.member_decisions} />
      {blankNotes.length > 0 ? (
        <details className="mb-3 rounded-md border border-border bg-surface-50 px-2.5 py-1.5 text-xs text-slate-600">
          <summary className="cursor-pointer font-medium text-slate-700">
            含 {blankNotes.length} 处原件空白格（按 0 参与核对）
          </summary>
          <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[11.5px] text-slate-600">
            {blankNotes.map((note, idx) => (
              <li key={idx}>{note}</li>
            ))}
          </ul>
        </details>
      ) : null}

      {problem.ruleId === "V33-227" ? (
        unfinishedChecksLink ? (
          allLinkedManualResolved ? (
            <section
              className="mb-3 rounded-md border border-border bg-surface-50 px-3 py-2 text-xs leading-relaxed text-slate-700"
              data-testid="gbc-review-amount-check-status"
              data-amount-check-state="resolved"
            >
              <span className="mr-1.5 inline-block rounded bg-success-50 px-1.5 py-0.5 font-medium text-success-700">
                影响金额自动核对 · 已人工表态
              </span>
              <span>
                因说明与表格的科目名称存在实质差异，受影响的 {resolvedManualGroups.length} 项表文金额核对已完成人工表态
                {resolvedDecisionSummary ? `（${resolvedDecisionSummary}）` : ""}。
              </span>
            </section>
          ) : (
            <section
              className="mb-3 rounded-md border border-warning-200 bg-warning-50 px-3 py-2 text-xs leading-relaxed text-slate-700"
              data-testid="gbc-review-amount-check-status"
              data-amount-check-state="pending"
            >
              <span className="mr-1.5 inline-block rounded bg-warning-100 px-1.5 py-0.5 font-medium text-warning-700">
                影响金额自动核对
              </span>
              <span>
                因说明与表格的科目名称存在实质差异，受影响的{" "}
                {hasPartialManualResolved ? pendingManualGroups.length : unfinishedChecksLink.count}{" "}
                项表文金额核对尚未完成（可在下方直接核对表态）。
              </span>
            </section>
          )
        ) : !(cascadedChecks && cascadedChecks.length > 0) ? (
          <section
            className="mb-3 rounded-md border border-border bg-surface-50 px-3 py-2 text-xs leading-relaxed text-slate-700"
            data-testid="gbc-review-amount-check-status"
            data-amount-check-state="auto_verified"
          >
            <span className="mr-1.5 inline-block rounded bg-success-50 px-1.5 py-0.5 font-medium text-success-700">
              仅文字规范 · 金额已自动核对
            </span>
            <span>系统已唯一匹配对应表格科目并完成金额比对，此处仅涉及科目名称写法规范，无需人工补核金额。</span>
          </section>
        ) : null
      ) : null}

      {degraded && unlocatedReasonLabels.length > 0 ? (
        <p className="mb-2.5 rounded-md bg-warning-50 px-2.5 py-1.5 text-xs text-warning-800">
          未绘制定位框：{unlocatedReasonLabels.join("；")}
        </p>
      ) : null}

      {onLoadEvidence ? (
        <div className="mb-3 flex flex-wrap items-center gap-2 text-xs">
          <button
            type="button"
            className="rounded-md border border-border px-3 py-1.5 text-primary-700 hover:bg-surface-100 disabled:opacity-50"
            data-testid="gbc-review-load-evidence"
            disabled={Boolean(evidenceRequest && !evidenceRequest.error)}
            onClick={onLoadEvidence}
          >
            {evidenceRequest?.error ? "重试读取证据" : evidenceRequest ? "正在读取证据…" : "查看完整证据"}
          </button>
          {evidenceRequest?.error ? <span role="alert">{evidenceRequest.error}</span> : null}
        </div>
      ) : null}

      {/* 第一视觉焦点：所有能出对账表的问题直接在最上方展示结构化对账表 */}
      {problem.expenditureContext ? (
        <div className="mt-1">
          <ExpenditureContextTable context={problem.expenditureContext} selectedKey={selectedEvidenceRefKey} onSelect={onSelectEvidenceRef} />
        </div>
      ) : groups.length > 0 ? (
        <div className="mt-1">
          {horizontalGroups.length > 0 ? (
            <HorizontalReconciliationTable
              problem={problem}
              groups={horizontalGroups}
              selectedKey={selectedEvidenceRefKey}
              onSelect={onSelectEvidenceRef}
              defaultOpen={!isReference}
              attachTestId
            />
          ) : null}
          {verticalGroups.map((group, idx) => (
            <VerticalCalculationTable
              key={group.relationId}
              problem={problem}
              group={group}
              selectedKey={selectedEvidenceRefKey}
              onSelect={onSelectEvidenceRef}
              defaultOpen={!isReference && (verticalGroups.length === 1 || idx === 0)}
              attachTestId={horizontalGroups.length === 0 && idx === 0}
            />
          ))}
        </div>
      ) : structuredBreakdown ? (
        <div className="mt-1">
          <StructuredBreakdownPanel problem={problem} onSelect={onSelectEvidenceRef} onSelectPage={onSelectPage} />
        </div>
      ) : null}

      {showTopComparisonBox && comparison ? (
        <div data-testid={`gbc-review-issue-explanation-${problem.id}`}>
          {compactComparison ? (
            <div className="gbc-cmp mb-3 grid grid-cols-3 rounded-lg border border-border bg-surface-50" aria-label="金额对照">
              {comparison.labels.map((label, index) => (
                <div key={label} className={`gbc-cmp-cell px-3 py-2 ${index > 0 ? "border-l border-border" : ""}`}>
                  <div className="text-xs text-slate-500">{label}</div>
                  <div
                    className={`gbc-cmp-val mt-0.5 break-all text-[20px] font-bold tabular-nums ${
                      index === 2 ? "text-danger-700" : "text-slate-900"
                    }`}
                  >
                    {comparison.values[index]}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="mb-3 space-y-1 rounded-lg border border-border bg-surface-50 px-3 py-2 text-[13px] text-slate-700">
              {comparison.labels.map((label, index) => (
                <div key={label}>
                  <span className="text-slate-500">{label}：</span>
                  <span className={index === 2 ? "font-semibold text-danger-700" : "font-medium"}>{comparison.values[index]}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : null}

      {relatedRootCauses && relatedRootCauses.length > 0 ? (
        <div className="mb-3 space-y-1.5 rounded-lg border border-warning-200 bg-warning-50 px-3 py-2 text-xs text-warning-900" data-testid="gbc-review-root-cause-links">
          {relatedRootCauses.map((link) => (
            <div key={link.problemId} className="flex flex-wrap items-center justify-between gap-2">
              <span className="min-w-0 flex-1 leading-relaxed">
                <strong className="font-semibold">{link.relation === "cause" ? "关联根因线索：" : "关联影响线索："}</strong>
                {link.summary}
              </span>
              {onSelectRelatedProblem ? (
                <button
                  type="button"
                  onClick={() => onSelectRelatedProblem(link.problemId)}
                  className="shrink-0 rounded border border-warning-300 bg-white px-2 py-0.5 font-medium text-warning-800 hover:bg-warning-100"
                >
                  查看第 {link.num} 条 →
                </button>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}

      {/* 第二段：可点击原文证据 A/B/C（仅在有非计算明细的独立证据，或没有计算明细时显示，避免孤立 A 框重复） */}
      {evidenceRefs.length > 0 || (!hasCalculationDetails && problem.snippet) ? (
        <section className="mb-3">
          <div className="mb-1.5 text-xs font-bold tracking-wide text-slate-500">
            原文证据（点击在左侧原文定位）
          </div>
          {evidenceRefs.length > 0 ? (
            <div className="space-y-1.5">
              {visibleEvidenceRefs.map((ref, index) => {
                // 摘要只包含部分引用，不能把整条问题的引文贴到某一个定位上。
                const display = buildEvidenceRefDisplay(ref, evidenceRefs.length, onLoadEvidence ? "" : quote, verified);
                const location = /^第 \d+ 页$/.test(ref.locationText) ? "" : ref.locationText.replace(/^第 \d+ 页 · /, "");
                const locText = [`第 ${ref.page} 页`, location].filter(Boolean).join(" · ");
                const letter = formatEvidenceBadgeLabel(index, evidenceRefs.length);
                const isSelected = selectedEvidenceRefKey === ref.key;
                return (
                  <button
                    key={ref.key}
                    type="button"
                    onClick={() => onSelectEvidenceRef?.(ref.key)}
                    aria-pressed={isSelected}
                    data-testid={`gbc-review-evidence-ref-${problem.id}-${ref.key}`}
                    className={`gbc-ev-btn grid w-full grid-cols-[22px_1fr] items-start gap-2 rounded-md border px-2.5 py-1.5 text-left text-[13px] transition-colors ${
                      isSelected
                        ? "border-info-600 bg-info-50"
                        : "border-border bg-white hover:border-info-600 hover:bg-info-50"
                    }`}
                  >
                    <span className="mt-0.5 grid h-5 min-w-[20px] place-items-center rounded bg-info-600 px-1 text-[11px] font-bold text-white">
                      {letter}
                    </span>
                    <span className="min-w-0">
                      {display.heading ? (
                        <span className="block text-[11.5px] font-medium text-slate-600">{display.heading}</span>
                      ) : null}
                      <span className="block break-words font-serif leading-relaxed text-slate-800">{display.body}</span>
                      <span className="block text-[11px] text-slate-500">{locText} ↗</span>
                    </span>
                  </button>
                );
              })}
              {evidenceRefs.length > 6 ? (
                <button
                  type="button"
                  onClick={() => setShowAllEvidenceRefs((prev) => !prev)}
                  className="inline-flex items-center gap-1 rounded border border-border bg-surface-50 px-2.5 py-1 text-xs font-medium text-primary-700 hover:bg-primary-50"
                >
                  {showAllEvidenceRefs ? (
                    <>收起部分证据 <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" /></>
                  ) : (
                    <>展开其余 {evidenceRefs.length - 4} 处证据（共 {evidenceRefs.length} 处） <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" /></>
                  )}
                </button>
              ) : null}
            </div>
          ) : (
            <div className="grid grid-cols-[22px_1fr] items-start gap-2 rounded-md border border-border bg-white px-2.5 py-1.5 text-[13px] text-slate-700">
              <span className="mt-0.5 grid h-5 w-5 place-items-center rounded bg-info-600 text-[11px] font-bold text-white">
                A
              </span>
              <span className="min-w-0">
                <span className="block break-words font-serif leading-relaxed text-slate-800">{quote}</span>
                {problem.page ? <span className="block text-[11px] text-slate-500">第 {problem.page} 页 ↗</span> : null}
              </span>
            </div>
          )}
        </section>
      ) : null}

      <section className="gbc-sugg my-3 rounded-lg bg-primary-50 px-3 py-2.5 text-[13.5px] leading-[1.6]">
        <b className="mb-0.5 block text-xs text-primary-700">修改建议</b>
        <p className="whitespace-pre-line text-slate-700">{humanizeSuggestion(problem)}</p>
      </section>

      {/* 科目名称不一致导致的金额人工补核（仅存在关联核对时显示） */}
      {unfinishedChecksLink ? (
        <section
          className="mb-3 rounded-lg border border-border bg-surface-50 px-3 py-2.5 text-xs"
          data-testid="gbc-review-linked-unfinished"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span
              className="font-semibold text-slate-800"
              data-testid={problem.ruleId === "V33-227" ? undefined : "gbc-review-amount-check-status"}
              data-amount-check-state={allLinkedManualResolved ? "resolved" : "pending"}
            >
              {allLinkedManualResolved
                ? `已完成 ${resolvedManualGroups.length} 项人工核对`
                : hasPartialManualResolved
                  ? `还有 ${pendingManualGroups.length} 项核对未完成`
                  : `有 ${unfinishedChecksLink.count} 项核对未完成`}
            </span>
            <button type="button" onClick={unfinishedChecksLink.open} className="font-medium text-primary-700 hover:underline">
              查看受影响的 {unfinishedChecksLink.count} 项核对 →
            </button>
          </div>
          {unfinishedChecksLink.groups && unfinishedChecksLink.groups.length > 0 ? (
            <div className="mt-2 space-y-1.5">
              {unfinishedChecksLink.groups.map((ctx) => {
                const { group, mode, records, handledLabel, handledNote } = ctx;
                const isBusy = submittingUnfinishedGroupId === group.id;
                return (
                  <div
                    key={group.id}
                    className="rounded border border-border bg-white px-2.5 py-2 text-slate-700"
                    data-testid={`gbc-review-linked-group-${group.id}`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-medium text-slate-800">
                        {group.page ? `第 ${group.page} 页 · ` : ""}{group.subject || group.title}
                      </span>
                      {handledLabel ? (
                        <span className="rounded bg-success-50 px-1.5 py-0.5 text-[11px] text-success-700">
                          已完成金额核对（{handledLabel}）{handledNote ? ` · ${handledNote}` : ""}
                        </span>
                      ) : null}
                    </div>
                    {group.plainReason ? (
                      <p className="mt-1 text-[11.5px] leading-relaxed text-slate-500">{group.plainReason}</p>
                    ) : null}
                    {mode === "manual_required" && records.length > 0 && !readOnly ? (
                      <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                        {handledLabel && onUndoUnfinishedGroupDecision ? (
                          <button
                            type="button"
                            disabled={isBusy}
                            data-testid={`gbc-inline-unfinished-undo-${group.id}`}
                            onClick={() => onUndoUnfinishedGroupDecision(ctx)}
                            className="text-slate-500 hover:underline"
                          >
                            撤销表态
                          </button>
                        ) : onStartUnfinishedGroupDecision ? (
                          <>
                            <button
                              type="button"
                              disabled={isBusy}
                              data-testid={`gbc-inline-unfinished-decide-ok-${group.id}`}
                              onClick={() => onStartUnfinishedGroupDecision(ctx, "verified_ok")}
                              className="rounded bg-primary-600 px-2 py-0.5 text-white hover:bg-primary-700"
                            >
                              核对无误
                            </button>
                            <button
                              type="button"
                              disabled={isBusy}
                              data-testid={`gbc-inline-unfinished-decide-issue-${group.id}`}
                              onClick={() => onStartUnfinishedGroupDecision(ctx, "verified_issue")}
                              className="rounded border border-border px-2 py-0.5 hover:bg-surface-100"
                            >
                              确认有问题
                            </button>
                            <button
                              type="button"
                              disabled={isBusy}
                              data-testid={`gbc-inline-unfinished-decide-na-${group.id}`}
                              onClick={() => onStartUnfinishedGroupDecision(ctx, "not_applicable")}
                              className="rounded border border-border px-2 py-0.5 hover:bg-surface-100"
                            >
                              不适用
                            </button>
                          </>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                );
              })}
            </div>
          ) : null}
        </section>
      ) : null}

      <details className="gbc-fold border-t border-border py-2 text-[13px]" data-testid={`gbc-review-basis-${problem.id}`}>
        <summary className="cursor-pointer font-semibold text-slate-600 hover:text-slate-900">检查依据</summary>
        <div className="mt-2 grid grid-cols-[76px_1fr] gap-x-2 gap-y-1 text-[12.5px] text-slate-600">
          <div className="text-slate-400">检查规则</div>
          <div>
            {problem.check || problem.ruleId || "未记录"}
            {problem.ruleId && problem.check !== problem.ruleId ? `（${problem.ruleId}）` : ""}
            {problem.relatedRuleIds && problem.relatedRuleIds.length > 1
              ? ` · 同源：${problem.relatedRuleIds.join("、")}`
              : ""}
          </div>
          <div className="text-slate-400">发现方式</div>
          <div>{sources}</div>
          {problem.tableOrSection ? (
            <>
              <div className="text-slate-400">表/章节</div>
              <div>{problem.tableOrSection}</div>
            </>
          ) : null}
          <div className="text-slate-400">判定口径</div>
          <div>
            {problem.amountsProvenance === "model_claimed_not_verified"
              ? "模型声称，尚未经程序核实，请人工对照原页核对。"
              : `${problem.amountsProvenance === "program_calculated" ? "程序按已定位事实计算 · " : ""}${
                  problem.calculationBasis && typeof problem.calculationBasis === "object"
                    ? `单位：${String(problem.calculationBasis.unit ?? "万元")}，精度：${String(problem.calculationBasis.precision ?? "两位小数")}，规则版本：${String(problem.calculationBasis.rule_version ?? "v3_3_portable")}`
                    : "金额统一换算为万元后比较，默认容差 0.01 万元。"
                }`}
          </div>
        </div>
        {cascadedChecks && cascadedChecks.length > 0 ? (
          <div className="mt-2 border-t border-border pt-2 text-xs text-slate-500" data-testid="gbc-review-cascaded-checks">
            受此问题影响未自动进行的核对（{cascadedChecks.length} 项）：
            {cascadedChecks.map((c) => c.title).join("；")}
          </div>
        ) : null}
      </details>

      {/* 处理记录 */}
      {isConfirmed ? (
        <div className="mt-2.5 rounded-lg bg-success-50 px-3 py-2 text-[13px] text-success-700">
          ✓ {workflowStatus === "in_package" ? "已确认并加入整改包" : "已确认是问题"}
          {workflowRecord?.decision_actor ? ` · ${workflowRecord.decision_actor}` : ""}
          {workflowInherited ? "（沿用同源历史判定）" : ""}
        </div>
      ) : null}

      {isIgnored ? (
        <div className="mt-2.5 rounded-lg bg-surface-100 px-3 py-2 text-[13px] text-slate-600" data-testid="gbc-review-ignore-record">
          {workflowRecord?.batch_id ? (
            <div>
              已由 {workflowRecord.decision_actor || "复核人"} 批量判为误报
              {workflowRecord.batch_size ? `（同类 ${workflowRecord.batch_size} 条一起判定）` : ""}
              {workflowRecord.reason_code ? ` · 理由：${ignoreReasonLabel(workflowRecord.reason_code)}` : ""}
            </div>
          ) : (
            <div>
              ✗ 已判为误报
              {workflowRecord?.decision_actor ? ` · ${workflowRecord.decision_actor}` : ""}
              {ignoreReason ? ` · 理由：${ignoreReason.label}` : workflowRecord?.reason_code ? ` · 理由：${ignoreReasonLabel(workflowRecord.reason_code)}` : ""}
            </div>
          )}
          {ignoreReason?.detail ? <div className="mt-0.5 text-xs text-slate-500">说明：{ignoreReason.detail}</div> : null}
        </div>
      ) : null}

      {userNote ? (
        <div className="mt-2 rounded-lg border border-border bg-surface-50 px-3 py-2 text-[12.5px] text-slate-700" data-testid="gbc-review-note-record">
          <span className="font-semibold text-slate-500">备注：</span>
          <span className="whitespace-pre-line">{userNote}</span>
        </div>
      ) : null}
      </div>
    </article>
  );
}

export interface IssueDecisionNoticeView {
  text: string;
  canUndo: boolean;
  onUndo: () => void;
}

export interface IssueDecisionFooterProps {
  problem: Problem | null;
  workflowStatus: string | null;
  showActions: boolean;
  isReference?: boolean;
  readOnlyHint?: { text: string; invalidatedReason: string | null; completed?: boolean } | null;
  savedAtText?: string | null;
  isSubmitting: boolean;
  onAction: (action: IssueWorkflowAction) => void;
  onObligationDecision?: (decision: ObligationDecision) => void;
  onConfirmUnit?: (problem: Problem) => void;
  confirmUnitBusy?: boolean;
  notice: IssueDecisionNoticeView | null;
  nextStep?: { label: string; onClick: () => void } | null;
  canMovePrev?: boolean;
  canMoveNext?: boolean;
  onMovePrev?: () => void;
  onMoveNext?: () => void;
}

/** 右栏底部固定两行操作栏（对齐 Plan A Demo）。 */
export function IssueDecisionFooter({
  problem,
  workflowStatus,
  showActions,
  isReference = false,
  readOnlyHint,
  savedAtText,
  isSubmitting,
  onAction,
  onObligationDecision,
  onConfirmUnit,
  confirmUnitBusy = false,
  canMovePrev = false,
  canMoveNext = false,
  onMovePrev,
  onMoveNext,
}: IssueDecisionFooterProps) {
  const isConfirmed = workflowStatus === "confirmed" || workflowStatus === "in_package";
  const isIgnored = workflowStatus === "no_issue";
  const isDecided = isConfirmed || isIgnored;
  const obligation = problem ? isObligationProblem(problem) : false;
  const isAiCandidate = problem ? isAiCandidateProblem(problem) : false;
  const displaySev = problem ? effectiveDisplaySeverity(problem) : "manual_review";
  const isManualReview = isAiCandidate
    ? displaySev === "manual_review"
    : problem?.reviewKind === "manual_review";
  const effectiveIsReference = Boolean(isReference && !(problem && canReviewProblem(problem)));
  const actions = Boolean(problem && showActions);

  return (
    <footer
      className="gbc-actionbar shrink-0 border-t border-border bg-white px-3.5 py-2.5"
      data-testid="gbc-review-decision-footer"
    >
      {readOnlyHint ? (
        <p
          className="mb-2 text-xs leading-relaxed text-slate-600"
          data-testid={readOnlyHint.completed ? "gbc-review-readonly-hint" : "gbc-review-preview-notice"}
        >
          {readOnlyHint.invalidatedReason ? (
            <span className="font-medium text-warning-700" data-testid="gbc-review-invalidated-notice">
              {readOnlyHint.invalidatedReason}。
            </span>
          ) : null}
          {readOnlyHint.text}
        </p>
      ) : null}

      {/* 第一行：主判定按钮 */}
      {actions && problem ? (
        obligation ? (
          <div className="grid grid-cols-3 gap-2" data-testid="gbc-review-obligation-actions">
            {(Object.keys(OBLIGATION_DECISION_LABELS) as Array<keyof typeof OBLIGATION_DECISION_LABELS>).map((decision, index) => (
              <button
                key={decision}
                type="button"
                onClick={() => onObligationDecision?.(decision)}
                disabled={isSubmitting || workflowStatus === decision}
                data-testid={`gbc-review-obligation-${decision}-${problem.id}`}
                className={
                  index === 0
                    ? "rounded-md border border-primary-600 bg-primary-600 px-2.5 py-2 text-xs font-semibold text-white hover:bg-primary-700 disabled:opacity-50"
                    : "rounded-md border border-border bg-white px-2.5 py-2 text-xs font-medium text-slate-700 hover:bg-surface-100 disabled:opacity-50"
                }
              >
                {OBLIGATION_DECISION_LABELS[decision]}
              </button>
            ))}
          </div>
        ) : effectiveIsReference ? (
          <div className="flex items-center justify-between text-xs text-slate-500">
            <span>仅供参考，无需判定（不计入完成条件）</span>
            {savedAtText ? <span data-testid="gbc-review-status-bar-saved-at">{savedAtText}</span> : null}
          </div>
        ) : isDecided ? (
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => onAction("restore")}
              disabled={isSubmitting}
              data-testid={`gbc-review-issue-restore-${problem.id}`}
              className="rounded-md border border-border bg-white px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-surface-100 disabled:opacity-50"
            >
              改回待判定
            </button>
            {workflowStatus === "confirmed" || workflowStatus === "in_package" ? (
              <button
                type="button"
                onClick={() => onAction("ignore")}
                disabled={isSubmitting}
                data-testid={`gbc-review-issue-ignore-${problem.id}`}
                className="rounded-md border border-border bg-white px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-surface-100 disabled:opacity-50"
              >
                ✗ 误报，忽略
              </button>
            ) : (
              <button
                type="button"
                onClick={() => onAction("confirm")}
                disabled={isSubmitting}
                data-testid={`gbc-review-issue-confirm-${problem.id}`}
                className="rounded-md border border-danger-600 bg-danger-600 px-3 py-2 text-xs font-semibold text-white hover:bg-danger-700 disabled:opacity-50"
              >
                ✓ 确认是问题
              </button>
            )}
          </div>
        ) : (
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => onAction("confirm")}
              disabled={isSubmitting}
              data-testid={`gbc-review-issue-confirm-${problem.id}`}
              className="flex items-center justify-center gap-1.5 rounded-md border border-danger-600 bg-danger-600 px-3 py-2 text-[13.5px] font-semibold text-white transition-colors hover:bg-danger-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <span>✓ {isManualReview ? "核实有问题" : "确认是问题"}</span>
              <kbd className="rounded border border-white/50 px-1 font-mono text-[11px] leading-4">C</kbd>
            </button>
            <button
              type="button"
              onClick={() => onAction("ignore")}
              disabled={isSubmitting}
              data-testid={`gbc-review-issue-ignore-${problem.id}`}
              className="flex items-center justify-center gap-1.5 rounded-md border border-border bg-white px-3 py-2 text-[13.5px] font-semibold text-slate-700 transition-colors hover:bg-surface-100 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <span>✗ {isManualReview ? "核实无误" : "误报，忽略"}</span>
              <kbd className="rounded border border-slate-300 px-1 font-mono text-[11px] leading-4 text-slate-500">I</kbd>
            </button>
          </div>
        )
      ) : !readOnlyHint ? (
        <div className="text-xs text-slate-400">
          {problem ? "当前为只读模式" : "请点击上方问题查看详情"}
        </div>
      ) : null}

      {/* 第二行：备注 / 读数校正 / 上一条 · 下一条 */}
      <div className="mt-2 flex items-center gap-2 text-xs">
        {actions && problem && !obligation && !effectiveIsReference ? (
          <button
            type="button"
            onClick={() => onAction("note")}
            disabled={isSubmitting}
            data-testid={`gbc-review-issue-note-${problem.id}`}
            className="inline-flex items-center gap-1 rounded-md border border-border bg-white px-2.5 py-1 text-slate-700 hover:bg-surface-100 disabled:opacity-50"
          >
            <span>备注</span>
            <kbd className="rounded border border-slate-300 px-1 font-mono text-[10px] leading-4 text-slate-400">N</kbd>
          </button>
        ) : null}

        {actions && problem && problem.ruleId === "CMM-011"
          && `${problem.title} ${problem.description}`.includes("缺少单位")
          && onConfirmUnit ? (
          <button
            type="button"
            onClick={() => onConfirmUnit(problem)}
            disabled={isSubmitting || confirmUnitBusy}
            data-testid={`gbc-review-confirm-unit-${problem.id}`}
            className="rounded-md border border-info-200 bg-info-50 px-2.5 py-1 font-medium text-info-700 hover:bg-info-100 disabled:opacity-50"
          >
            {confirmUnitBusy ? "提交中…" : "校正正文单位"}
          </button>
        ) : null}

        {savedAtText ? (
          <span className="hidden truncate text-[11px] text-slate-400 xl:inline" data-testid="gbc-review-status-bar-saved-at">
            {savedAtText}
          </span>
        ) : null}

        <div className="ml-auto flex items-center gap-1">
          <button
            type="button"
            onClick={onMovePrev}
            disabled={!canMovePrev}
            data-testid="gbc-review-issue-prev"
            className="inline-flex items-center gap-1 rounded-md border border-border bg-white px-2.5 py-1 text-slate-700 hover:bg-surface-100 disabled:cursor-not-allowed disabled:opacity-40"
          >
            <span>‹ 上一条</span>
            <kbd className="rounded border border-slate-300 px-1 font-mono text-[10px] leading-4 text-slate-400">K</kbd>
          </button>
          <button
            type="button"
            onClick={onMoveNext}
            disabled={!canMoveNext}
            data-testid="gbc-review-issue-next"
            className="inline-flex items-center gap-1 rounded-md border border-border bg-white px-2.5 py-1 text-slate-700 hover:bg-surface-100 disabled:cursor-not-allowed disabled:opacity-40"
          >
            <span>下一条 ›</span>
            <kbd className="rounded border border-slate-300 px-1 font-mono text-[10px] leading-4 text-slate-400">J</kbd>
          </button>
        </div>
      </div>
    </footer>
  );
}

// Re-export unused imports guard
export { getSeverityMeta, normalizeSeverityCode, type SeverityCode };
export default IssueCard;
