/**
 * IssuesTab：右栏「手风琴清单 + 原地展开详情 + 底部固定操作栏」（Plan A Demo 1:1 还原）。
 *
 * 布局规则：
 * - 问题按 5 档严重度（严重 / 较重 / 一般 / 轻微 / 待核实）+ 页码排序，分组标题吸顶；
 * - 未展开项仅显示「彩色序号圆 + 单行标题 + 状态 + P# + ▸」，不显示多余说明文字；
 * - 当前选中项原地展开为带青色描边卡片（.gbc-acc-card），判定后自动收起打勾并展开下一条待判定；
 * - 底部默认折叠「仅供参考 N（不影响完成）」，不混入待判定队列；
 * - 忽略弹窗内置同规则同类问题跨材料批量处理。
 */
"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { SlidersHorizontal } from "lucide-react";

import {
  canReviewProblem,
  effectiveDisplaySeverity,
  isAiCandidateProblem,
  isFormalProblem,
  type WorkflowIssueRecord,
} from "./reviewWorkbenchAdapters";
import { findRelatedRootCauseLinks } from "./reviewReadingAdapters";
import type { IssueWorkflowAction, LinkedUnfinishedGroupContext, UnfinishedChecksLinkData } from "./IssueCard";
import { IssueCard, IssueDecisionFooter, IssueRow } from "./IssueCard";
import { IgnoreReasonPanel, type SimilarFindingItem } from "./IgnoreReasonPanel";
import { ObligationCard } from "./ObligationCard";
import { ObligationDecisionPanel, type ObligationPanelDecision } from "./ObligationDecisionPanel";
import { isObligationProblem, obligationAutoEvidence, readableObligationReason, type ObligationDecision } from "./obligationProblems";
import { parseDecisionNote, type IgnoreReason } from "./reviewDecisionNotes";
import { groupEvidenceReference, mergeObligationRecords } from "./UnfinishedChecksTab";
import type { ObligationCascadeItemRecord, ObligationReviewItemRecord } from "./reviewLifecycleAdapters";
import type { Problem } from "../../../lib/mock";
import {
  REVIEW_SEVERITY_ORDER,
  getReviewSeverityStyle,
  reviewSeverityRank,
  toReviewSeverityBucket,
  type ReviewSeverityBucket,
} from "./reviewSeverityTokens";

export interface SourceFindingViews {
  enabled: boolean;
  common: Problem[];
  ai?: Problem[];
  rule?: Problem[];
  aiOnly: Problem[];
  ruleOnly: Problem[];
  other: Problem[];
  aiFindingCount: number;
  ruleFindingCount: number;
  commonRelationCount: number;
  aiState?: string;
  aiModel?: string;
  aiCoverage?: {
    status?: string;
    planned_calls?: number;
    completed_calls?: number;
    completed_calls_includes_failed?: boolean;
    finished_calls?: number;
    succeeded_calls?: number;
    effective_completed_calls?: number;
    failed_calls?: number;
    valid_empty_calls?: number;
    partial_calls?: number;
    invalid_calls?: number;
    truncated_calls?: number;
    retried_calls?: number;
    retry_attempts?: number;
    failed_units?: Array<{
      specialty?: string;
      window_id?: number;
      pages?: number[];
      status?: string;
      error_type?: string | null;
      http_status?: number | null;
      retryable?: boolean | null;
      attempts?: number | null;
      retry_count?: number | null;
    }>;
    pages_total?: number;
    pages_covered?: number[];
    uncovered_ranges?: Array<{ start?: number; end?: number; pages?: number[]; reason?: string }>;
    capabilities?: Record<string, string>;
    coverage_note?: string;
    can_resume_failed_ai?: boolean;
  };
}

export type ReviewQueue = "required" | "reference";
export type ReviewTextSize = "standard" | "large";
export const REVIEW_TEXT_SIZE_PX: Record<ReviewTextSize, number> = { standard: 14, large: 16 };
type SourceView = "all" | "common" | "rule" | "ai" | "other";
export type { SourceView };

export interface IssueDecisionNotice {
  problem: Problem;
  previousStatus: string;
  previousNote?: string;
  status: string;
  batchId?: string;
  batchCount?: number;
}

export interface NumberedProblemItem {
  problem: Problem;
  num: number;
  bucket: ReviewSeverityBucket;
}

export interface IssuesTabProps {
  jobId: string;
  reportKind?: string | null;
  problems: Problem[];
  sourceFindings?: SourceFindingViews;
  selectedProblemId: string | null;
  onSelectProblem: (problemId: string | null, options?: { keepLayout?: boolean }) => void;
  selectedEvidenceRefKey: string | null;
  evidenceRequest?: { id: string; error?: string } | null;
  loadedEvidence?: Record<string, Problem>;
  onLoadEvidence?: (problem: Problem) => void;
  workflowStatusByIssueId: Record<string, string>;
  workflowRecords?: Record<string, WorkflowIssueRecord>;
  workflowNotes: Record<string, string>;
  workflowInheritedByIssueId?: Record<string, boolean>;
  priorDecisions?: Array<{ issue_id: string; title?: string; status: string; note?: string; page?: number }>;
  onAction: (problem: Problem, action: IssueWorkflowAction, ignoreReason?: IgnoreReason) => Promise<boolean>;
  onBatchIgnoreSimilar?: (params: {
    currentProblem: Problem;
    reasonCode: string;
    label: string;
    detail: string;
    selectedSimilar: SimilarFindingItem[];
  }) => Promise<boolean>;
  submittingIssueId: string | null;
  lastDecision: IssueDecisionNotice | null;
  onUndo: () => Promise<boolean>;
  obligationItems?: Record<string, ObligationReviewItemRecord>;
  cascadedChecks?: Record<string, ObligationCascadeItemRecord[]>;
  onOpenUnfinishedChecks?: (problemId: string) => UnfinishedChecksLinkData | undefined;
  onDecideUnfinishedGroup?: (
    items: ObligationReviewItemRecord[],
    decision: ObligationDecision,
    note: string,
    evidenceReference: string,
    scopeConfirmed: boolean,
    decisionScope: string | null,
  ) => Promise<boolean>;
  onObligationDecision?: (problem: Problem, decision: ObligationDecision, note: string, evidenceReference: string, scopeConfirmed: boolean) => Promise<boolean>;
  onOpenScope?: () => void;
  onSelectEvidenceRef: (problem: Problem, refKey: string) => void;
  onSelectPage?: (page: number) => void;
  onConfirmUnit?: (problem: Problem) => void;
  confirmUnitBusy?: boolean;
  readOnly?: boolean;
  readOnlyHint?: { text: string; invalidatedReason: string | null; completed?: boolean } | null;
  savedAtText?: string | null;
  sourceRequest?: { value: SourceView; queue?: ReviewQueue; nonce: number } | null;
  confirmTriggerNonce?: number;
  ignoreModalTriggerNonce?: number;
  onOpenCompleteModal?: () => void;
  pendingManualCheckCount?: number;
  onOpenManualChecks?: () => void;
  onAllRequiredDecided?: () => void;
  onModalOpenChange?: (open: boolean) => void;
  hasNextMaterial?: boolean;
}

const PROCESSED_STATUSES = new Set([
  "confirmed",
  "no_issue",
  "in_package",
  "verified_ok",
  "verified_issue",
  "not_applicable",
]);

function isProcessedStatus(status: string | undefined): boolean {
  return PROCESSED_STATUSES.has(status ?? "");
}

function sortBySeverityAndPage(items: Problem[]): Problem[] {
  return [...items].sort((a, b) => {
    const sevA = effectiveDisplaySeverity(a);
    const sevB = effectiveDisplaySeverity(b);
    const rankA = reviewSeverityRank(sevA, {
      isManualReviewKind:
        sevA === "manual_review"
        || (!isAiCandidateProblem(a) && a.reviewKind === "manual_review")
        || isObligationProblem(a),
    });
    const rankB = reviewSeverityRank(sevB, {
      isManualReviewKind:
        sevB === "manual_review"
        || (!isAiCandidateProblem(b) && b.reviewKind === "manual_review")
        || isObligationProblem(b),
    });
    if (rankA !== rankB) return rankA - rankB;
    const pageA = typeof a.page === "number" && a.page > 0 ? a.page : 9999;
    const pageB = typeof b.page === "number" && b.page > 0 ? b.page : 9999;
    if (pageA !== pageB) return pageA - pageB;
    return a.id.localeCompare(b.id);
  });
}

function findCard(container: HTMLElement, id: string): HTMLElement | undefined {
  return Array.from(container.querySelectorAll<HTMLElement>("[data-review-problem-id]")).find(
    (el) => el.dataset.reviewProblemId === id,
  );
}

const STICKY_GROUP_HEIGHT = 40;

function keepCardInView(list: HTMLElement, card: HTMLElement) {
  const listBox = list.getBoundingClientRect();
  const cardBox = card.getBoundingClientRect();
  const topSafe = listBox.top + STICKY_GROUP_HEIGHT + 8;
  if (cardBox.top < topSafe) {
    list.scrollTop -= topSafe - cardBox.top;
  } else if (cardBox.bottom > listBox.bottom - 8) {
    const maxScrollDown = Math.max(0, cardBox.top - topSafe);
    list.scrollTop += Math.min(cardBox.bottom - listBox.bottom + 8, maxScrollDown);
  }
}

export function IssuesTab({
  jobId,
  reportKind,
  problems,
  sourceFindings,
  selectedProblemId,
  onSelectProblem,
  selectedEvidenceRefKey,
  evidenceRequest,
  loadedEvidence,
  onLoadEvidence,
  workflowStatusByIssueId,
  workflowRecords = {},
  workflowNotes,
  workflowInheritedByIssueId = {},
  priorDecisions = [],
  onAction,
  onBatchIgnoreSimilar,
  submittingIssueId,
  lastDecision,
  onUndo,
  obligationItems = {},
  cascadedChecks = {},
  onOpenUnfinishedChecks,
  onDecideUnfinishedGroup,
  onObligationDecision,
  onOpenScope,
  onSelectEvidenceRef,
  onSelectPage,
  onConfirmUnit,
  confirmUnitBusy = false,
  readOnly = false,
  readOnlyHint = null,
  savedAtText = null,
  sourceRequest = null,
  confirmTriggerNonce = 0,
  ignoreModalTriggerNonce = 0,
  onOpenCompleteModal,
  pendingManualCheckCount = 0,
  onOpenManualChecks,
  onAllRequiredDecided,
  onModalOpenChange,
  hasNextMaterial = false,
}: IssuesTabProps) {
  const [onlyPending, setOnlyPending] = useState(false);
  const [sourceView, setSourceView] = useState<SourceView>("all");
  const [showSourcePopover, setShowSourcePopover] = useState(false);
  const [aiSectionOpen, setAiSectionOpen] = useState(true);
  const [refOpen, setRefOpen] = useState(false);
  const [collapsedManually, setCollapsedManually] = useState(false);
  const [ignoreTarget, setIgnoreTarget] = useState<Problem | null>(null);
  const [ignoreError, setIgnoreError] = useState<string | null>(null);
  const [obligationPanel, setObligationPanel] = useState<{ problem: Problem; decision: ObligationPanelDecision } | null>(null);
  const [obligationSubmitting, setObligationSubmitting] = useState(false);
  const [linkedGroupPanel, setLinkedGroupPanel] = useState<{
    ctx: LinkedUnfinishedGroupContext;
    decision: ObligationPanelDecision;
  } | null>(null);
  const [submittingUnfinishedGroupId, setSubmittingUnfinishedGroupId] = useState<string | null>(null);

  const listRef = useRef<HTMLDivElement>(null);
  const pendingAdvanceRef = useRef<{
    issueId: string;
    status: string;
    nextId: string | null;
    advanceQueue: "required" | "ai";
  } | null>(null);

  useEffect(() => {
    if (!sourceRequest) return;
    setSourceView(sourceRequest.value);
    setShowSourcePopover(sourceRequest.value !== "all");
    if (sourceRequest.value === "ai") {
      setAiSectionOpen(true);
    }
    if (sourceRequest.queue === "reference") {
      setRefOpen(true);
    }
  }, [sourceRequest]);

  useEffect(() => {
    if (selectedProblemId) {
      setCollapsedManually(false);
    }
  }, [selectedProblemId]);

  const sourceCounts = useMemo<Record<SourceView, number>>(() => {
    if (!sourceFindings?.enabled) {
      return { all: problems.length, rule: 0, ai: 0, common: 0, other: 0 };
    }
    return {
      all: problems.length,
      rule: (sourceFindings.rule ?? sourceFindings.ruleOnly).length,
      ai: (sourceFindings.ai ?? sourceFindings.aiOnly).length,
      common: sourceFindings.common.length,
      other: sourceFindings.other.length,
    };
  }, [problems.length, sourceFindings]);

  // 划分三层队列：必核问题（规则） / 大模型复核发现（可确认入整改清单，不阻断完成） / 仅供参考
  const sourceFiltered = useMemo(() => {
    if (!sourceFindings?.enabled || sourceView === "all") return problems;
    const subset =
      sourceView === "common"
        ? sourceFindings.common
        : sourceView === "rule"
          ? sourceFindings.rule ?? sourceFindings.ruleOnly
          : sourceView === "ai"
            ? sourceFindings.ai ?? sourceFindings.aiOnly
            : sourceFindings.other;
    return subset;
  }, [problems, sourceFindings, sourceView]);

  const requiredSorted = useMemo(
    () => sortBySeverityAndPage(sourceFiltered.filter(isFormalProblem)),
    [sourceFiltered],
  );
  const aiCandidateSorted = useMemo(
    () => sortBySeverityAndPage(sourceFiltered.filter(isAiCandidateProblem)),
    [sourceFiltered],
  );
  const referenceSorted = useMemo(
    () => sortBySeverityAndPage(sourceFiltered.filter((p) => !isFormalProblem(p) && !isAiCandidateProblem(p))),
    [sourceFiltered],
  );

  const numberedRequired: NumberedProblemItem[] = useMemo(
    () =>
      requiredSorted.map((problem, index) => ({
        problem,
        num: index + 1,
        bucket: toReviewSeverityBucket(problem.severity, {
          isManualReviewKind: problem.reviewKind === "manual_review" || isObligationProblem(problem),
        }) as ReviewSeverityBucket,
      })),
    [requiredSorted],
  );

  const numberedAiCandidates: NumberedProblemItem[] = useMemo(
    () =>
      aiCandidateSorted.map((problem, index) => {
        const displaySev = effectiveDisplaySeverity(problem);
        return {
          problem,
          num: index + 1,
          bucket: toReviewSeverityBucket(displaySev, {
            isManualReviewKind: displaySev === "manual_review" || isObligationProblem(problem),
          }) as ReviewSeverityBucket,
        };
      }),
    [aiCandidateSorted],
  );

  const visibleRequired = useMemo(
    () => (onlyPending ? numberedRequired.filter((item) => !isProcessedStatus(workflowStatusByIssueId[item.problem.id])) : numberedRequired),
    [numberedRequired, onlyPending, workflowStatusByIssueId],
  );

  const visibleAiCandidates = useMemo(
    () => (onlyPending ? numberedAiCandidates.filter((item) => !isProcessedStatus(workflowStatusByIssueId[item.problem.id])) : numberedAiCandidates),
    [numberedAiCandidates, onlyPending, workflowStatusByIssueId],
  );

  const confirmedAiCount = useMemo(
    () =>
      numberedAiCandidates.filter(({ problem }) => {
        const st = workflowStatusByIssueId[problem.id];
        return st === "confirmed" || st === "in_package" || st === "verified_issue";
      }).length,
    [numberedAiCandidates, workflowStatusByIssueId],
  );

  useEffect(() => {
    if (!onlyPending || !selectedProblemId) return;
    if (
      visibleRequired.length > 0
      || (aiSectionOpen && visibleAiCandidates.length > 0)
      || (refOpen && referenceSorted.length > 0)
    ) {
      return;
    }
    if (!pendingAdvanceRef.current) {
      onSelectProblem(null, { keepLayout: true });
    }
  }, [onlyPending, selectedProblemId, visibleRequired.length, aiSectionOpen, visibleAiCandidates.length, refOpen, referenceSorted.length, onSelectProblem]);

  const pendingRequiredCount = useMemo(
    () => numberedRequired.filter((item) => !isProcessedStatus(workflowStatusByIssueId[item.problem.id])).length,
    [numberedRequired, workflowStatusByIssueId],
  );

  const allNavigationOrder = useMemo(
    () => [
      ...visibleRequired.map((entry) => entry.problem),
      ...(aiSectionOpen ? visibleAiCandidates.map((entry) => entry.problem) : []),
      ...(refOpen ? referenceSorted : []),
    ],
    [visibleRequired, aiSectionOpen, visibleAiCandidates, refOpen, referenceSorted],
  );

  // 判定完成一条后自动跳到下一条待判定；仅必核队列全部判定完成才提示完成弹窗
  useLayoutEffect(() => {
    const pendingNav = pendingAdvanceRef.current;
    if (!pendingNav) return;
    if (workflowStatusByIssueId[pendingNav.issueId] !== pendingNav.status) return;
    pendingAdvanceRef.current = null;
    if (pendingNav.nextId) {
      setCollapsedManually(false);
      onSelectProblem(pendingNav.nextId);
    } else if (pendingNav.advanceQueue === "required") {
      setCollapsedManually(true);
      onAllRequiredDecided?.();
    } else {
      setCollapsedManually(true);
    }
  }, [onAllRequiredDecided, onSelectProblem, workflowStatusByIssueId]);

  const activeProblem = useMemo(() => {
    if (collapsedManually) return null;
    const found =
      problems.find((p) => p.id === selectedProblemId) ??
      sourceFiltered.find((p) => p.id === selectedProblemId) ??
      null;
    if (!found) return null;
    if (onlyPending && isFormalProblem(found)) {
      const stillVisible = visibleRequired.some((entry) => entry.problem.id === found.id);
      if (!stillVisible) return null;
    }
    if (onlyPending && isAiCandidateProblem(found)) {
      const stillVisible = visibleAiCandidates.some((entry) => entry.problem.id === found.id);
      if (!stillVisible) return null;
    }
    return found;
  }, [collapsedManually, onlyPending, problems, selectedProblemId, sourceFiltered, visibleAiCandidates, visibleRequired]);

  const hasChildModalOpen = Boolean(ignoreTarget || obligationPanel || linkedGroupPanel);
  useLayoutEffect(() => {
    onModalOpenChange?.(hasChildModalOpen);
    return () => onModalOpenChange?.(false);
  }, [hasChildModalOpen, onModalOpenChange]);

  const setIgnoreModal = (target: Problem | null) => {
    setIgnoreError(null);
    setIgnoreTarget(target);
    onModalOpenChange?.(Boolean(target || obligationPanel || linkedGroupPanel));
  };

  const activeIsAiCandidate = Boolean(activeProblem && isAiCandidateProblem(activeProblem));
  const activeIsReference = Boolean(activeProblem && !canReviewProblem(activeProblem));
  useEffect(() => {
    if (activeIsAiCandidate && !aiSectionOpen) {
      setAiSectionOpen(true);
    }
  }, [activeIsAiCandidate, aiSectionOpen]);
  useEffect(() => {
    if (activeIsReference && !refOpen) {
      setRefOpen(true);
    }
  }, [activeIsReference, refOpen]);

  // 外部快捷键 C / I 触发确认或打开忽略弹窗（走 IssuesTab 内统一提交流程以保持自动推进）
  useEffect(() => {
    if (confirmTriggerNonce <= 0 || readOnly || !activeProblem || !canReviewProblem(activeProblem)) return;
    if (isObligationProblem(activeProblem)) return;
    if (isProcessedStatus(workflowStatusByIssueId[activeProblem.id])) return;
    void handleAction(activeProblem, "confirm");
  }, [confirmTriggerNonce]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (ignoreModalTriggerNonce <= 0 || readOnly || !activeProblem || !canReviewProblem(activeProblem)) return;
    if (isObligationProblem(activeProblem)) return;
    if (isProcessedStatus(workflowStatusByIssueId[activeProblem.id])) return;
    setIgnoreModal(activeProblem);
  }, [ignoreModalTriggerNonce]); // eslint-disable-line react-hooks/exhaustive-deps

  // 切换问题时滚入可视区
  useEffect(() => {
    const container = listRef.current;
    if (!container || !activeProblem) return;
    const card = findCard(container, activeProblem.id);
    if (card) keepCardInView(container, card);
    setLinkedGroupPanel(null);
  }, [activeProblem?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const activeIndex = activeProblem
    ? allNavigationOrder.findIndex((p) => p.id === activeProblem.id)
    : -1;

  const moveSelection = (delta: number) => {
    if (!allNavigationOrder.length) return;
    const nextIdx = activeIndex < 0
      ? (delta >= 0 ? 0 : allNavigationOrder.length - 1)
      : Math.max(0, Math.min(allNavigationOrder.length - 1, activeIndex + delta));
    const target = allNavigationOrder[nextIdx];
    if (target) {
      setCollapsedManually(false);
      onSelectProblem(target.id);
    }
  };

  const selectAccordionItem = (problemId: string) => {
    setCollapsedManually(false);
    onSelectProblem(problemId);
  };

  const nextPendingAfter = (
    issueId: string,
    extraExcludedIds?: ReadonlySet<string>,
    queueKind: "required" | "ai" = "required",
  ): string | null => {
    const list = queueKind === "ai" ? numberedAiCandidates : numberedRequired;
    const isExcluded = (id: string) => Boolean(extraExcludedIds?.has(id) || isProcessedStatus(workflowStatusByIssueId[id]));
    const idx = list.findIndex((entry) => entry.problem.id === issueId);
    for (let i = idx + 1; i < list.length; i += 1) {
      const candidate = list[i].problem;
      if (!isExcluded(candidate.id)) return candidate.id;
    }
    for (let i = 0; i < idx; i += 1) {
      const candidate = list[i].problem;
      if (!isExcluded(candidate.id)) return candidate.id;
    }
    return null;
  };

  const handleAction = async (problem: Problem, action: IssueWorkflowAction, ignoreReason?: IgnoreReason) => {
    if (action === "ignore" && !ignoreReason) {
      setIgnoreModal(problem);
      return;
    }
    if (action === "ignore") {
      setIgnoreError(null);
    }
    if (action === "confirm" || action === "ignore") {
      const advanceQueue: "required" | "ai" = isAiCandidateProblem(problem) ? "ai" : "required";
      pendingAdvanceRef.current = {
        issueId: problem.id,
        status: action === "confirm" ? "confirmed" : "no_issue",
        nextId: nextPendingAfter(problem.id, undefined, advanceQueue),
        advanceQueue,
      };
    }
    const saved = await onAction(problem, action, ignoreReason);
    if (!saved && pendingAdvanceRef.current?.issueId === problem.id) {
      pendingAdvanceRef.current = null;
    }
    if (action === "ignore") {
      if (saved) {
        setIgnoreModal(null);
      } else {
        setIgnoreError("保存未完成，请重试或刷新后核对。");
      }
    }
  };

  const handleObligation = async (problem: Problem, decision: ObligationDecision, note?: string) => {
    const item = obligationItems[problem.id];
    if (!item || !onObligationDecision) return;
    const autoEvidence = decision === "verified_ok" ? obligationAutoEvidence(item) : null;
    if (note === undefined && decision !== "pending") {
      setObligationPanel({ problem, decision });
      return;
    }
    if (decision !== "pending") {
      pendingAdvanceRef.current = {
        issueId: problem.id,
        status: decision,
        nextId: nextPendingAfter(problem.id, undefined, "required"),
        advanceQueue: "required",
      };
    }
    setObligationSubmitting(true);
    const saved = await onObligationDecision(problem, decision, note ?? "", autoEvidence ?? "", true);
    setObligationSubmitting(false);
    if (!saved && pendingAdvanceRef.current?.issueId === problem.id) pendingAdvanceRef.current = null;
    if (saved) setObligationPanel(null);
  };

  const handleLinkedGroupSubmit = async (
    ctx: LinkedUnfinishedGroupContext,
    decision: ObligationDecision,
    note: string,
    scopeConfirmed: boolean,
  ) => {
    if (!onDecideUnfinishedGroup || !ctx.records.length) return;
    const targetRecords = decision === "pending" ? ctx.records : (ctx.unhandledRecords.length ? ctx.unhandledRecords : ctx.records);
    setSubmittingUnfinishedGroupId(ctx.group.id);
    const saved = await onDecideUnfinishedGroup(
      targetRecords,
      decision,
      note,
      groupEvidenceReference(ctx.group),
      scopeConfirmed,
      ctx.group.decisionScope ?? null,
    );
    setSubmittingUnfinishedGroupId(null);
    if (saved) setLinkedGroupPanel(null);
  };

  const noticeText = lastDecision
    ? `${lastDecision.status === "confirmed" ? "已确认" : lastDecision.status === "no_issue" ? "已忽略" : "已恢复为待判定"}：${lastDecision.problem.title}`
    : "";

  const baseProblemIds = useMemo(() => new Set(problems.map((p) => p.id)), [problems]);
  const activeRequiredNum = numberedRequired.find((e) => e.problem.id === activeProblem?.id)?.num;
  const activeAiNum = numberedAiCandidates.find((e) => e.problem.id === activeProblem?.id)?.num;
  const positionLabel = activeRequiredNum && numberedRequired.length > 0
    ? `第 ${activeRequiredNum} 条 / 共 ${numberedRequired.length} 条`
    : activeAiNum && numberedAiCandidates.length > 0
      ? `AI 第 ${activeAiNum} 条 / 共 ${numberedAiCandidates.length} 条`
      : activeIsReference
        ? `参考 ${referenceSorted.findIndex((p) => p.id === activeProblem?.id) + 1}`
        : undefined;

  const sourceToggleLabel =
    sourceView === "all"
      ? sourceCounts.ai > 0
        ? `来源 · AI ${sourceCounts.ai}`
        : "来源"
      : sourceView === "rule"
        ? `规则 ${sourceCounts.rule}`
        : sourceView === "ai"
          ? `大模型 ${sourceCounts.ai}`
          : sourceView === "common"
            ? `共同 ${sourceCounts.common}`
            : `其他 ${sourceCounts.other}`;

  const renderSeverityGroups = (
    items: NumberedProblemItem[],
    allQueueItems: NumberedProblemItem[],
    options: { isAiSection: boolean },
  ) =>
    REVIEW_SEVERITY_ORDER.map((bucket) => {
      const bucketItems = items.filter((entry) => entry.bucket === bucket);
      if (!bucketItems.length) return null;
      const style = getReviewSeverityStyle(bucket);
      const pendingInBucket = bucketItems.filter((entry) => !isProcessedStatus(workflowStatusByIssueId[entry.problem.id])).length;
      const totalQueueCount = allQueueItems.length;
      return (
        <section
          key={`${options.isAiSection ? "ai" : "req"}-${bucket}`}
          className="mb-1"
          data-testid={options.isAiSection ? undefined : `gbc-review-severity-group-${bucket}`}
        >
          <div className="sticky -top-2 z-10 flex items-center gap-1.5 bg-surface-50 px-1 py-2 text-xs font-bold">
            <span className={`h-3 w-[3px] rounded-sm ${style.barClass}`} />
            <span className={style.groupTextClass}>{style.label}</span>
            <span className="text-slate-500">
              · {pendingInBucket > 0 ? `待判定 ${pendingInBucket}` : <span className="font-semibold text-success-700">已全部判定</span>}
            </span>
          </div>
          <div>
            {bucketItems.map(({ problem, num }) => {
              const isExpanded = activeProblem?.id === problem.id;
              const status = workflowStatusByIssueId[problem.id] ?? null;
              const badgeNumber = options.isAiSection ? `A${num}` : num;
              const itemPosLabel = options.isAiSection
                ? `AI 第 ${num} 条 / 共 ${totalQueueCount} 条`
                : `第 ${num} 条 / 共 ${totalQueueCount} 条`;
              if (!isExpanded) {
                return (
                  <IssueRow
                    key={problem.id}
                    problem={problem}
                    itemNumber={badgeNumber}
                    isActive={false}
                    workflowStatus={status}
                    onSelect={() => selectAccordionItem(problem.id)}
                  />
                );
              }
              return (
                <div
                  key={problem.id}
                  data-testid={`gbc-review-issue-card-${problem.id}`}
                  data-review-problem-id={problem.id}
                  data-workflow-status={status ?? "pending"}
                  aria-expanded="true"
                  aria-current="true"
                  className="gbc-acc-card my-3 overflow-hidden rounded-[10px] border-2 border-primary-600 bg-white shadow-md ring-4 ring-primary-100/70"
                >
                  {isObligationProblem(problem) && obligationItems[problem.id] ? (
                    <div className="p-3.5">
                      <ObligationCard
                        problem={problem}
                        item={obligationItems[problem.id]}
                        allItems={Object.values(obligationItems)}
                        workflowStatus={status}
                        reportKind={reportKind}
                        positionLabel={itemPosLabel}
                        onCollapse={() => setCollapsedManually(true)}
                        selectedEvidenceRefKey={selectedEvidenceRefKey}
                        onSelectEvidenceRef={(refKey) => onSelectEvidenceRef(problem, refKey)}
                        onOpenScope={onOpenScope}
                      />
                    </div>
                  ) : (
                    <IssueCard
                      problem={problem}
                      onLoadEvidence={onLoadEvidence && !loadedEvidence?.[problem.id] ? () => onLoadEvidence(problem) : undefined}
                      evidenceRequest={evidenceRequest?.id === problem.id ? evidenceRequest : undefined}
                      itemNumber={badgeNumber}
                      workflowStatus={status}
                      workflowNote={workflowNotes[problem.id]}
                      workflowInherited={workflowInheritedByIssueId[problem.id]}
                      workflowRecord={workflowRecords[problem.id]}
                      positionLabel={itemPosLabel}
                      onCollapse={() => setCollapsedManually(true)}
                      selectedEvidenceRefKey={selectedEvidenceRefKey}
                      onSelectEvidenceRef={(refKey) => onSelectEvidenceRef(problem, refKey)}
                      onSelectPage={onSelectPage}
                      onConfirmUnit={readOnly ? undefined : onConfirmUnit}
                      confirmUnitBusy={confirmUnitBusy}
                      cascadedChecks={cascadedChecks[problem.id]}
                      unfinishedChecksLink={onOpenUnfinishedChecks?.(problem.id)}
                      readOnly={readOnly}
                      submittingUnfinishedGroupId={submittingUnfinishedGroupId}
                      onStartUnfinishedGroupDecision={
                        onDecideUnfinishedGroup
                          ? (ctx, decision) => setLinkedGroupPanel({ ctx, decision })
                          : undefined
                      }
                      onUndoUnfinishedGroupDecision={
                        onDecideUnfinishedGroup
                          ? (ctx) => void handleLinkedGroupSubmit(ctx, "pending", "", false)
                          : undefined
                      }
                      relatedRootCauses={findRelatedRootCauseLinks(problem, allQueueItems)}
                      onSelectRelatedProblem={(targetId) => selectAccordionItem(targetId)}
                    />
                  )}
                </div>
              );
            })}
          </div>
        </section>
      );
    });

  return (
    <div className="relative flex h-full min-h-0 min-w-0 flex-col bg-surface-50" data-testid="gbc-review-issues-tab">
      {/* 右栏头部（41px 与左栏工具栏齐平）：问题清单 共 X 条 · 待判定 Y + 只看待判定 */}
      <div className="flex min-h-[41px] shrink-0 items-center gap-2 border-b border-border bg-white px-3.5 py-1.5 text-[13px]" data-testid="gbc-review-issue-toolbar">
        <strong className="font-semibold text-slate-900">问题清单</strong>
        <span className="text-xs tabular-nums text-slate-500" data-testid="gbc-review-issues-count">
          {numberedRequired.length > 0 || numberedAiCandidates.length === 0
            ? `共 ${numberedRequired.length} 条 · 待判定 ${pendingRequiredCount}`
            : `大模型发现 ${numberedAiCandidates.length} 条`}
        </span>

        <div className="ml-auto flex items-center gap-2.5">
          {sourceFindings?.enabled ? (
            <div className="relative">
              <button
                type="button"
                onClick={() => setShowSourcePopover((v) => !v)}
                data-testid="gbc-review-toggle-source-details"
                className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 text-xs ${
                  sourceView !== "all"
                    ? "border-primary-300 bg-primary-50 text-primary-700"
                    : sourceCounts.ai > 0
                      ? "border-info-200 bg-info-50 text-info-700 hover:bg-info-100"
                      : "border-border text-slate-600 hover:bg-surface-50"
                }`}
              >
                <SlidersHorizontal className="h-3 w-3" aria-hidden="true" />
                {sourceToggleLabel}
              </button>
              {showSourcePopover ? (
                <div className="absolute right-0 top-full z-30 mt-1 w-52 rounded-md border border-border bg-white p-1.5 shadow-float" data-testid="gbc-review-source-filter">
                  {(
                    [
                      ["all", "全部来源"],
                      ["rule", "本地规则"],
                      ["ai", "大模型"],
                      ["common", "共同发现"],
                      ["other", "其他复核"],
                    ] as Array<[SourceView, string]>
                  ).map(([id, label]) => (
                    <button
                      key={id}
                      type="button"
                      aria-pressed={sourceView === id}
                      onClick={() => {
                        setSourceView(id);
                        if (id === "ai") setAiSectionOpen(true);
                        setShowSourcePopover(false);
                      }}
                      data-testid={`gbc-review-source-${id}`}
                      className={`flex w-full items-center justify-between gap-2 rounded px-2.5 py-1.5 text-left text-xs ${
                        sourceView === id ? "bg-primary-50 font-semibold text-primary-700" : "text-slate-700 hover:bg-surface-50"
                      }`}
                    >
                      <span>{label}</span>
                      <span className="tabular-nums text-[11px] text-slate-400">{sourceCounts[id]}</span>
                    </button>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}

          <label className="inline-flex cursor-pointer select-none items-center gap-1.5 text-xs text-slate-600">
            <input
              type="checkbox"
              checked={onlyPending}
              onChange={(e) => setOnlyPending(e.target.checked)}
              data-testid="gbc-review-scope-pending-toggle"
              className="accent-primary-600"
            />
            只看待判定
          </label>
        </div>
      </div>

      {/* 手风琴列表滚动体 */}
      <div
        ref={listRef}
        className="min-h-0 flex-1 overflow-y-auto px-3 py-2"
        style={{ fontSize: REVIEW_TEXT_SIZE_PX.standard }}
        data-testid="gbc-review-issue-detail-pane"
      >
        <div data-testid="gbc-review-issues-list">
          {priorDecisions.length > 0 ? (
            <details className="mb-2 rounded-lg border border-border bg-white px-3 py-2 text-xs" data-testid="gbc-prior-decisions">
              <summary className="cursor-pointer font-medium text-slate-700">历史复核决定待重新对应（{priorDecisions.length}）</summary>
              {priorDecisions.map((record) => (
                <div key={record.issue_id} className="mt-1.5 border-t border-border pt-1.5 text-slate-600">
                  {record.title ?? "历史复核事项"} {record.page ? `· P${record.page}` : ""}（{record.status}）
                </div>
              ))}
            </details>
          ) : null}

          {numberedRequired.length > 0 && pendingRequiredCount === 0 ? (
            pendingManualCheckCount > 0 && onOpenManualChecks ? (
              <div
                className="mb-3 flex flex-wrap items-center gap-2 rounded-lg border border-warning-200 bg-warning-50 px-3 py-2.5 text-[13px] text-warning-800"
                data-testid="gbc-review-pending-manual-banner"
              >
                <span className="font-semibold">
                  ✓ 本份 {numberedRequired.length} 条问题已全部判定，还剩 {pendingManualCheckCount} 处需人工核对
                </span>
                <button
                  type="button"
                  onClick={onOpenManualChecks}
                  data-testid="gbc-review-go-manual-checks"
                  className="ml-auto rounded-md border border-warning-600 bg-warning-600 px-3 py-1 text-xs font-semibold text-white hover:bg-warning-700"
                >
                  去人工核对 →
                </button>
              </div>
            ) : (
              <div
                className="mb-3 flex items-center gap-2 rounded-lg border border-success-200 bg-success-50 px-3 py-2.5 text-[13px] text-success-700"
                data-testid="gbc-review-all-clear"
              >
                <span className="font-semibold">✓ 本份 {numberedRequired.length} 条问题已全部判定</span>
                {onOpenCompleteModal && !readOnly ? (
                  <button
                    type="button"
                    onClick={onOpenCompleteModal}
                    className="ml-auto rounded-md border border-primary-600 bg-primary-600 px-3 py-1 text-xs font-semibold text-white hover:bg-primary-700"
                  >
                    {hasNextMaterial ? "完成并进入下一份 →" : "完成本份 →"}
                  </button>
                ) : null}
              </div>
            )
          ) : null}

          {visibleRequired.length === 0 && visibleAiCandidates.length === 0 ? (
            <div className="py-10 text-center text-sm text-slate-500" data-testid="gbc-review-issues-empty">
              {onlyPending && (numberedRequired.length > 0 || numberedAiCandidates.length > 0)
                ? "当前待判定条目已全部处理。"
                : sourceView === "rule" && referenceSorted.length > 0
                  ? "本地规则没有必须处理的问题，可在下方「仅供参考」查看提示。"
                  : "当前没有需要处理的问题。"}
              {onlyPending && (numberedRequired.length > 0 || numberedAiCandidates.length > 0) ? (
                <div>
                  <button
                    type="button"
                    onClick={() => setOnlyPending(false)}
                    data-testid="gbc-review-view-all"
                    className="mt-2 text-xs font-medium text-primary-700 hover:underline"
                  >
                    显示全部条目
                  </button>
                </div>
              ) : null}
            </div>
          ) : visibleRequired.length > 0 ? (
            renderSeverityGroups(visibleRequired, numberedRequired, { isAiSection: false })
          ) : null}

          {/* 独立分区：大模型复核发现（默认展开、保留高/中/低优先级，可确认入整改清单，不阻断完成） */}
          {numberedAiCandidates.length > 0 && (!onlyPending || visibleAiCandidates.length > 0) ? (
            <section
              className={visibleRequired.length > 0 ? "mt-3 border-t border-border pt-2" : ""}
              data-testid="gbc-review-ai-candidates-section"
            >
              <button
                type="button"
                onClick={() => setAiSectionOpen((value) => !value)}
                aria-expanded={aiSectionOpen}
                data-testid="gbc-review-toggle-ai-candidates"
                className="flex w-full flex-wrap items-center gap-1.5 rounded-md border border-info-200 bg-info-50/70 px-2.5 py-2 text-left text-xs font-semibold text-info-800 transition-colors hover:bg-info-50"
              >
                <span>{aiSectionOpen ? "▾" : "▸"}</span>
                <span>大模型复核发现 {numberedAiCandidates.length}</span>
                {confirmedAiCount > 0 ? (
                  <span className="rounded-full bg-success-100 px-1.5 py-0.5 text-[11px] font-medium text-success-700">
                    已确认 {confirmedAiCount}
                  </span>
                ) : null}
                <span className="ml-auto text-[11px] font-normal text-info-700">
                  可确认入整改清单 · 不阻断完成
                </span>
              </button>
              {aiSectionOpen ? (
                <div className="mt-1">
                  {renderSeverityGroups(visibleAiCandidates, numberedAiCandidates, { isAiSection: true })}
                </div>
              ) : null}
            </section>
          ) : null}

          {/* 底部默认折叠的「仅供参考」 */}
          {referenceSorted.length > 0 ? (
            <section className="mt-3 border-t border-border pt-2" data-testid="gbc-review-reference-drawer">
              <button
                type="button"
                onClick={() => setRefOpen((value) => !value)}
                aria-expanded={refOpen}
                data-testid="gbc-review-toggle-reference"
                className="flex w-full items-center gap-1.5 rounded-md px-2 py-1.5 text-left text-xs font-semibold text-slate-500 hover:bg-white hover:text-slate-800"
              >
                <span>{refOpen ? "▾" : "▸"}</span>
                <span>仅供参考 {referenceSorted.length}（不影响完成）</span>
              </button>
              {refOpen ? (
                <div className="mt-1">
                  {referenceSorted.map((problem, idx) => {
                    const isExpanded = activeProblem?.id === problem.id;
                    const status = workflowStatusByIssueId[problem.id] ?? null;
                    if (!isExpanded) {
                      return (
                        <IssueRow
                          key={problem.id}
                          problem={problem}
                          itemNumber={`R${idx + 1}`}
                          isReference
                          isActive={false}
                          workflowStatus={status}
                          onSelect={() => selectAccordionItem(problem.id)}
                        />
                      );
                    }
                    return (
                      <div
                        key={problem.id}
                        data-testid={`gbc-review-issue-card-${problem.id}`}
                        data-review-problem-id={problem.id}
                        data-workflow-status={status ?? "pending"}
                        aria-current="true"
                        className="gbc-acc-card my-3 overflow-hidden rounded-[10px] border-2 border-primary-600 bg-white shadow-md ring-4 ring-primary-100/70"
                      >
                        <IssueCard
                          problem={problem}
                          onLoadEvidence={onLoadEvidence && !loadedEvidence?.[problem.id] ? () => onLoadEvidence(problem) : undefined}
                          evidenceRequest={evidenceRequest?.id === problem.id ? evidenceRequest : undefined}
                          itemNumber={`R${idx + 1}`}
                          workflowStatus={status}
                          workflowNote={workflowNotes[problem.id]}
                          workflowInherited={workflowInheritedByIssueId[problem.id]}
                          workflowRecord={workflowRecords[problem.id]}
                          positionLabel={`参考 R${idx + 1}`}
                          isReference
                          onCollapse={() => setCollapsedManually(true)}
                          selectedEvidenceRefKey={selectedEvidenceRefKey}
                          onSelectEvidenceRef={(refKey) => onSelectEvidenceRef(problem, refKey)}
                          onSelectPage={onSelectPage}
                        />
                      </div>
                    );
                  })}
                </div>
              ) : null}
            </section>
          ) : null}
        </div>
      </div>

      {/* 固定在底部的两行操作栏 */}
      <IssueDecisionFooter
        problem={activeProblem}
        workflowStatus={activeProblem ? workflowStatusByIssueId[activeProblem.id] ?? null : null}
        showActions={
          Boolean(activeProblem)
          && !readOnly
          && !obligationPanel
          && !linkedGroupPanel
          && (sourceView === "all" || (activeProblem !== null && baseProblemIds.has(activeProblem.id)))
        }
        isReference={activeIsReference}
        readOnlyHint={readOnlyHint}
        savedAtText={savedAtText}
        isSubmitting={submittingIssueId !== null || obligationSubmitting}
        onAction={(action) => {
          if (activeProblem) void handleAction(activeProblem, action);
        }}
        onObligationDecision={(decision) => {
          if (activeProblem) void handleObligation(activeProblem, decision);
        }}
        onConfirmUnit={readOnly ? undefined : onConfirmUnit}
        confirmUnitBusy={confirmUnitBusy}
        notice={lastDecision ? { text: noticeText, canUndo: !readOnly, onUndo: () => void onUndo() } : null}
        canMovePrev={allNavigationOrder.length > 0 && (activeIndex > 0 || activeIndex < 0)}
        canMoveNext={allNavigationOrder.length > 0 && activeIndex < allNavigationOrder.length - 1}
        onMovePrev={() => moveSelection(-1)}
        onMoveNext={() => moveSelection(1)}
      />

      {/* 误报忽略 + 同类批量处理弹窗 */}
      {ignoreTarget ? (
        <IgnoreReasonPanel
          key={ignoreTarget.id}
          problemTitle={ignoreTarget.title}
          isSubmitting={submittingIssueId !== null}
          errorMessage={ignoreError}
          jobId={jobId}
          issueId={ignoreTarget.id}
          ruleId={ignoreTarget.ruleId}
          severity={effectiveDisplaySeverity(ignoreTarget)}
          isManualReviewKind={
            isAiCandidateProblem(ignoreTarget)
              ? effectiveDisplaySeverity(ignoreTarget) === "manual_review"
              : ignoreTarget.reviewKind === "manual_review"
          }
          onSubmit={(reason) => void handleAction(ignoreTarget, "ignore", reason)}
          onSubmitWithSimilar={
            onBatchIgnoreSimilar
              ? async ({ reasonCode, label, detail, selectedSimilar }) => {
                  setIgnoreError(null);
                  const ok = await onBatchIgnoreSimilar({
                    currentProblem: ignoreTarget,
                    reasonCode,
                    label,
                    detail,
                    selectedSimilar,
                  });
                  if (ok) {
                    const excludedIds = new Set<string>([
                      ignoreTarget.id,
                      ...selectedSimilar.filter((item) => item.job_id === jobId).map((item) => item.issue_id),
                    ]);
                    const advanceQueue: "required" | "ai" = isAiCandidateProblem(ignoreTarget) ? "ai" : "required";
                    const nextId = nextPendingAfter(ignoreTarget.id, excludedIds, advanceQueue);
                    if (nextId) {
                      setCollapsedManually(false);
                      onSelectProblem(nextId);
                    } else {
                      setCollapsedManually(true);
                      if (advanceQueue === "required") {
                        onAllRequiredDecided?.();
                      }
                    }
                    setIgnoreModal(null);
                  } else {
                    setIgnoreError("批量忽略未完成，请重试或刷新后核对。");
                  }
                }
              : undefined
          }
          onCancel={() => setIgnoreModal(null)}
        />
      ) : null}

      {obligationPanel ? (
        <ObligationDecisionPanel
          key={`${obligationPanel.problem.id}:${obligationPanel.decision}`}
          decision={obligationPanel.decision}
          checkName={obligationItems[obligationPanel.problem.id]?.title ?? obligationPanel.problem.title}
          defaultNote={readableObligationReason(
            obligationItems[obligationPanel.problem.id]?.detail,
            reportKind && reportKind !== "unknown"
              ? reportKind
              : [
                  obligationItems[obligationPanel.problem.id]?.obligation_id,
                  obligationItems[obligationPanel.problem.id]?.title,
                  obligationPanel.problem.title,
                ]
                  .filter(Boolean)
                  .join(" "),
          )}
          item={obligationItems[obligationPanel.problem.id] ?? null}
          isSubmitting={obligationSubmitting}
          onSubmit={(note) => void handleObligation(obligationPanel.problem, obligationPanel.decision, note)}
          onCancel={() => setObligationPanel(null)}
        />
      ) : null}

      {linkedGroupPanel ? (
        <ObligationDecisionPanel
          key={`linked:${linkedGroupPanel.ctx.group.id}:${linkedGroupPanel.decision}`}
          decision={linkedGroupPanel.decision}
          checkName={`${linkedGroupPanel.ctx.group.page ? `第 ${linkedGroupPanel.ctx.group.page} 页 · ` : ""}${linkedGroupPanel.ctx.group.title}`}
          defaultNote={
            linkedGroupPanel.ctx.group.plainReason ||
            readableObligationReason(
              linkedGroupPanel.ctx.records[0]?.detail,
              reportKind && reportKind !== "unknown"
                ? reportKind
                : [
                    linkedGroupPanel.ctx.records[0]?.obligation_id,
                    linkedGroupPanel.ctx.records[0]?.title,
                    linkedGroupPanel.ctx.group.title,
                  ]
                    .filter(Boolean)
                    .join(" "),
            )
          }
          item={mergeObligationRecords(
            linkedGroupPanel.ctx.group,
            linkedGroupPanel.ctx.unhandledRecords.length
              ? linkedGroupPanel.ctx.unhandledRecords
              : linkedGroupPanel.ctx.records,
          )}
          scopeLabel={
            linkedGroupPanel.ctx.group.decisionScope
              ? [
                  linkedGroupPanel.ctx.group.page ? `第 ${linkedGroupPanel.ctx.group.page} 页` : null,
                  linkedGroupPanel.ctx.group.subject || linkedGroupPanel.ctx.group.title,
                ]
                  .filter(Boolean)
                  .join(" · ")
              : null
          }
          isSubmitting={submittingUnfinishedGroupId === linkedGroupPanel.ctx.group.id}
          onSubmit={(note) =>
            void handleLinkedGroupSubmit(
              linkedGroupPanel.ctx,
              linkedGroupPanel.decision,
              note,
              true,
            )
          }
          onCancel={() => setLinkedGroupPanel(null)}
        />
      ) : null}
    </div>
  );
}

export default IssuesTab;
