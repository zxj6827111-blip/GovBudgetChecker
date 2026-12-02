/**
 * ReviewWorkbenchPage：Task 6，1:1 还原 `03-review-workbench.png`——把现有
 * "点问题弹模态框看单页"改成可调整宽度的左右对照工作区。
 *
 * 入口约定：`/review?job={job_id}`（与既有 `/queue?job={job_id}` 同构的查询参数
 * 命名）；一级 /review 由 ReviewEntryPage 显示材料清单，用户选择后才进入详情。
 *
 * 左 PDF 视图（缩略图按需展开） | 右 问题/元数据/阶段记录页签。
 * 原文栏从窗口顶端通到底：工作区顶栏、文件信息、操作按钮、状态条和底部统计
 * 都画在右栏（顶栏经 EmbeddedWorkspaceTopbar 由本页绘制），尽量把高度留给原文。
 *
 * 数据来源：
 * - `/api/jobs/{job_id}`：job detail（复用既有 toUiProblems/toUiTask 提取问题
 *   与元数据，不重新发明提取逻辑）；
 * - `/api/workflow`：问题工作流状态（唯一路径，见 workflow/route.ts 顶部注释）；
 * - `/api/reviews?job_uuid=...`：**可持久化的复核生命周期**（WP3-A）——
 *   由服务端把 job 解析到材料槽位，页面据此判定能否复核、为什么不能；
 * - `/api/files/{job_id}/preview`：缩略图与中栏大图（已有接口，无需新增后端）。
 *
 * 「完成复核」的真实语义（WP3-A 起）
 * ---------------------------------
 * 此前这个按钮只在 `pending == 0` 时 `router.push("/queue")`，**没有任何后端写入**
 * ——刷新之后系统并不知道这份材料被复核过。现在它调用
 * `POST /api/reviews/{slot_id}/complete`，由服务端重算全部门禁：
 * 版本是否还是那一版、分析代际是否还是那一代、问题是否都有人表过态、
 * 身份与口径是否已解决、检查覆盖是否可信且没有阻塞义务。
 *
 * 三条前端纪律：
 * 1. 按钮的 disabled 只是**即时提示**（少让用户白跑一趟），能不能完成永远由
 *    服务端决定——它还知道版本/代际/覆盖这些前端未必知道的事实；
 * 2. 服务端返回 `blockers` 时必须逐条显示业务原因，不能只显示"HTTP 409"；
 * 3. 浏览不创建会话，开始与完成均由用户明确点击。
 */
"use client";
import AnalysisCheckProgress from "@/components/AnalysisCheckProgress";
import { ReanalyzeMethodDialog, buildReanalyzeRequestBody, type ReanalyzeMethodValue } from "@/components/ReanalyzeMethodPicker";
import { REVIEWED_BUNDLE_COPY, executeZipDownload } from "@/lib/reportExport";
import { displayedAnalysisRevision, reportDownloadUrl, reviewedBundleDownloadUrl } from "@/lib/reportVersion";

import type { Route } from "next";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Fragment, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowLeft, ChevronDown, PanelLeftClose, PanelLeftOpen, PanelsTopLeft } from "lucide-react";

import { Badge, Button } from "@/components/ui";
import { EmbeddedTopbarContext, EmbeddedWorkspaceTopbar } from "@/components/workspace/EmbeddedWorkspaceTopbar";
import { resolvePollingDecision } from "@/lib/jobPolling";
import type { Problem } from "@/lib/mock";
import { describeBlockers, invalidationReasonLabel } from "@/lib/reviewLifecyclePresentation";
import type { JobDetailRecord, StructuredIngestRecord } from "@/lib/uiAdapters";
import { invalidateReviewWorklist, resetReviewWorklistDataCache } from "@/lib/reviewWorklistEvents";
import { describeReviewReadError, readReviewJson, invalidateReviewReads, ReviewReadError } from "@/lib/reviewReadRequests";
import { mapReviewEvidence, reviewJobReadPath, unfinishedCheckPath, type ReviewEvidence } from "@/lib/reviewDetail";
import { reviewDetailPath, safeReviewReturnPath } from "./reviewListAdapters";
import { selectCorrectionTargets } from "../../../lib/textCorrectionTargets";
import { ReviewDetailNavigation, type ReviewSequenceInfo } from "./ReviewDetailNavigation";
import { extractReviewDiagnostics, extractUnfinishedCheckGroups, inferReportSubjectType, isProblemSubjectBound, isUiTaskFinished, normalizeUiTaskStatus, resolveReportLabel, selectStructuredForJob, toUiProblems, toUiSourceProblems, type UnfinishedCheckGroup, type UnfinishedCheckRelatedLocation } from "@/lib/uiAdapters";

import { CorrectionsTab, type CorrectionFocus } from "./CorrectionsTab";
import type { CorrectionLocation } from "./correctionAdapters";
import { CompleteReviewDialog } from "./CompleteReviewDialog";
import type { SimilarFindingItem } from "./IgnoreReasonPanel";
import { IssueNoteDialog } from "./IssueNoteDialog";
import { ShortcutHelpModal } from "./ShortcutHelpModal";
import { TextCorrectionDialog, type TextCorrectionSubmission, type TextCorrectionTargetRecord } from "./TextCorrectionDialog";
import { useReviewHotkeys } from "./useReviewHotkeys";
import { reviewSeverityRank } from "./reviewSeverityTokens";
import type { IssueWorkflowAction, LinkedUnfinishedGroupContext } from "./IssueCard";
import { IssuesTab } from "./IssuesTab";
import type { IssueDecisionNotice, ReviewQueue, SourceFindingViews, SourceView } from "./IssuesTab";
import { composeDecisionNote, parseDecisionNote, stripIgnoreReason, type IgnoreReason } from "./reviewDecisionNotes";
import {
  buildCalculationGroups,
  buildPdfCalculationHighlights,
  buildPdfCheckGuidance,
  evidenceRoleLabel,
  findRelatedRootCauseLinks,
} from "./reviewReadingAdapters";
import { ReviewInfoPanel, type ReviewProgressCounts } from "./ReviewStatusPanels";
import type { PdfProblemMarker, PdfRelatedRef } from "./PdfViewerPane";
import { deriveAiScope } from "../../../lib/aiScope";
import type { AiScopeView } from "../../../lib/aiScope";
import { MetadataTab } from "./MetadataTab";
import { DocumentScopePanel } from "./DocumentScopePanel";
import { PdfViewerPane } from "./PdfViewerPane";
import {
  REVIEW_CONTEXT_UNAVAILABLE_MESSAGE,
  describeCompletedReview,
  formatReviewMoment,
  latestCompletedSession,
  latestInvalidatedSession,
  canDecideObligations,
  isObligationScopeHandled,
  obligationDecisionForScope,
  parseReviewErrorDetail,
  pendingObligationCount,
  resolveCompleteButtonState,
  resolveReviewBadge,
  canStartReview,
  toReviewContextState,
  type ObligationReviewItemRecord,
  type ReviewByJobDataRecord,
  type ReviewContextState,
  type ReviewErrorDetail,
} from "./reviewLifecycleAdapters";
import {
  obligationAutoEvidence,
  obligationItemsByProblemId,
  cascadedChecksByProblemId,
  obligationStatusEntries,
  type ObligationDecision,
} from "./obligationProblems";
import {
  canReviewProblem,
  computeWorkflowStatusCounts,
  countFormalProblems,
  classifyFindingSources,
  effectiveDisplaySeverity,
  extractTotalPageCount,
  formatCompleteButtonLabel,
  isAiCandidateProblem,
  isFormalProblem,
  resolveProblemTargetPage,
  resolveWorkbenchHeaderBadge,
  workflowViewForJob,
  type WorkflowStateResponse,
  type WorkflowIssueRecord,
} from "./reviewWorkbenchAdapters";
import { StageHistoryTab } from "./StageHistoryTab";
import { decisionSummaryLabel, resolveGroupMode, UnfinishedChecksTab } from "./UnfinishedChecksTab";
import { ThumbnailRail } from "./ThumbnailRail";
import { useJobPolling } from "../workspace/useJobPolling";

type RightTabId = "issues" | "checks" | "corrections" | "metadata" | "stages";
/** 收进「更多」菜单的辅助页签。 */
const MORE_TABS: Array<{ id: RightTabId; label: string }> = [
  { id: "corrections", label: "读取校正" },
  { id: "metadata", label: "元数据" },
  { id: "stages", label: "阶段记录" },
];

async function fetchJson<T>(url: string, fallback: T): Promise<T> {
  try {
    return await readReviewJson<T>(url);
  } catch {
    return fallback;
  }
}

function formatSavedAtTime(date: Date): string {
  const hours = String(date.getHours()).padStart(2, "0");
  const minutes = String(date.getMinutes()).padStart(2, "0");
  return `${hours}:${minutes}`;
}

/** 加载、未找到、未分析完成等状态也要带顶栏：复核详情页的顶栏由页面自己绘制。 */
function ReviewStateFrame({ children }: { children: ReactNode }) {
  return (
    <div className="flex h-full min-h-0 flex-col">
      <EmbeddedWorkspaceTopbar />
      <div className="min-h-0 flex-1">{children}</div>
    </div>
  );
}

type LayoutPreset = "pdf" | "balanced" | "detail";
const LAYOUT_PRESET_KEY = "gbc-review-preset-v2";
const RIGHT_WIDTH_KEY = "gbc-review-rightw-v2";
const MIN_PDF_PANE_PX = 460;
const PRESET_SPECS: Record<LayoutPreset, { label: string; ratio: number; min: number; max: number }> = {
  pdf: { label: "原文优先", ratio: 0.34, min: 420, max: 600 },
  balanced: { label: "均衡", ratio: 0.42, min: 480, max: 760 },
  detail: { label: "详情优先", ratio: 0.5, min: 540, max: 900 },
};

function computePresetRightWidth(containerWidth: number, preset: LayoutPreset): number {
  if (containerWidth <= 0) return 540;
  const spec = PRESET_SPECS[preset];
  const desired = Math.round(Math.max(spec.min, Math.min(spec.max, containerWidth * spec.ratio)));
  const maxAllowed = containerWidth >= 960
    ? Math.max(360, containerWidth - MIN_PDF_PANE_PX - 6)
    : Math.max(320, Math.round(containerWidth * 0.52));
  return Math.min(desired, maxAllowed);
}

function clampRightWidth(containerWidth: number, candidate: number): number {
  if (containerWidth <= 0) return Math.max(380, Math.min(860, candidate));
  const maxAllowed = containerWidth >= 960
    ? Math.max(360, containerWidth - MIN_PDF_PANE_PX - 6)
    : Math.max(320, Math.round(containerWidth * 0.54));
  return Math.max(360, Math.min(maxAllowed, Math.round(candidate)));
}

/** 状态条里阻塞原因超过这个条数时先收起，避免把问题区再挤回去。 */
const COLLAPSED_BLOCKER_COUNT = 4;
/** 已由进度或「开始复核」按钮表达的门禁原因，状态条上不再重复。 */
const COUNTED_BLOCKER_CODES = new Set([
  "pending_findings", "needs_review_findings", "blocking_obligations", "review_not_started", "review_already_completed",
]);

function persistPreference(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // 记不住偏好时仍按本次选择显示。
  }
}

export function ReviewWorkbenchPage({
  initialJobId, preferSummary = false,
}: { initialJobId?: string; preferSummary?: boolean } = {}) {
  const router = useRouter();
  const searchParams = useSearchParams();
  const embeddedTopbar = useContext(EmbeddedTopbarContext);
  const jobId = initialJobId || (searchParams.get("job") ?? "");
  const initialIssueIdParam = (searchParams.get("issue") ?? "").trim() || null;
  const returnTo = safeReviewReturnPath(searchParams.get("returnTo"));
  // 历史版本回看：只读展示当时的报告与核对分组，不写复核决定、不触发完成。
  const analysisRevision = (searchParams.get("analysis_revision") ?? "").trim() || undefined;
  const historySessionId = analysisRevision ? searchParams.get("review_session_id")?.trim() || undefined : undefined;

  const [detail, setDetail] = useState<JobDetailRecord | null>(null);
  const [baseProblems, setProblems] = useState<Problem[]>([]);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [workflowReady, setWorkflowReady] = useState(false);
  const [workflowError, setWorkflowError] = useState<string | null>(null);
  const [contextError, setContextError] = useState<string | null>(null);
  const [evidenceByIssue, setEvidenceByIssue] = useState<Record<string, Problem>>({});
  const [evidenceRequest, setEvidenceRequest] = useState<{ id: string; error?: string } | null>(null);
  const detailReadRef = useRef<AbortController | null>(null);
  const evidenceReadRef = useRef<AbortController | null>(null);
  const summaryMode = detail?.review_view === "summary";
  const problems = useMemo(
    () => baseProblems.map(problem => evidenceByIssue[problem.id] ?? problem),
    [baseProblems, evidenceByIssue],
  );
  const [loading, setLoading] = useState(true);
  const [currentPage, setCurrentPage] = useState(1);
  const [activeTab, setActiveTab] = useState<RightTabId>(() => searchParams.get("tab") === "checks" ? "checks" : "issues");
  const [initialGroupId, setInitialGroupId] = useState<string | null>(() => searchParams.get("group")?.trim() || null);
  const [diagnosticFocus, setDiagnosticFocus] = useState<{ title: string; page?: number; refs: PdfRelatedRef[]; locateSeq?: number } | null>(null);
  const [showThumbnails, setShowThumbnails] = useState(false);
  // 外部跳转要求的问题来源筛选（AI 参考条目直达）；nonce 递增保证重复点击也生效。
  const [issueSourceRequest, setIssueSourceRequest] = useState<{ value: SourceView; queue?: ReviewQueue; nonce: number } | null>(null);
  const [infoPanel, setInfoPanel] = useState(false);
  const [infoPanelSection, setInfoPanelSection] = useState<"ai" | null>(null);
  const [moreMenuOpen, setMoreMenuOpen] = useState(false);
  const [layoutPreset, setLayoutPreset] = useState<LayoutPreset>("balanced");
  const [customRightWidth, setCustomRightWidth] = useState<number | null>(null);
  const [containerWidth, setContainerWidth] = useState<number>(1280);
  const [showAllBlockers, setShowAllBlockers] = useState(false);
  const [completeModalOpen, setCompleteModalOpen] = useState(false);
  const [shortcutModalOpen, setShortcutModalOpen] = useState(false);
  const [confirmHotkeyNonce, setConfirmHotkeyNonce] = useState(0);
  const [ignoreHotkeyNonce, setIgnoreHotkeyNonce] = useState(0);
  const [issuesChildModalOpen, setIssuesChildModalOpen] = useState(false);
  const [sequenceInfo, setSequenceInfo] = useState<ReviewSequenceInfo>({ currentIndex: -1, total: 0, prevItem: null, nextItem: null });
  const [evidenceFlashSeq, setEvidenceFlashSeq] = useState(0);
  const [undoToastOpen, setUndoToastOpen] = useState(false);
  const pendingAutoCompletePromptRef = useRef(false);
  const splitPaneRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    try {
      const savedPreset = window.localStorage.getItem(LAYOUT_PRESET_KEY) as LayoutPreset | null;
      if (savedPreset && savedPreset in PRESET_SPECS) setLayoutPreset(savedPreset);
      const savedRightW = Number(window.localStorage.getItem(RIGHT_WIDTH_KEY));
      if (Number.isFinite(savedRightW) && savedRightW >= 360) setCustomRightWidth(savedRightW);
    } catch {
      // 读不到偏好时使用默认宽度。
    }
  }, []);

  useEffect(() => {
    const el = splitPaneRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const updateWidth = () => {
      const w = el.getBoundingClientRect().width;
      if (w > 0) setContainerWidth(w);
    };
    updateWidth();
    const ro = new ResizeObserver(updateWidth);
    ro.observe(el);
    return () => ro.disconnect();
  }, [loading, detail]);

  const effectiveRightWidth = useMemo(() => {
    if (customRightWidth !== null) return clampRightWidth(containerWidth, customRightWidth);
    return computePresetRightWidth(containerWidth, layoutPreset);
  }, [containerWidth, customRightWidth, layoutPreset]);

  const applyPreset = useCallback((preset: LayoutPreset) => {
    setLayoutPreset(preset);
    setCustomRightWidth(null);
    persistPreference(LAYOUT_PRESET_KEY, preset);
    try {
      window.localStorage.removeItem(RIGHT_WIDTH_KEY);
    } catch {
      // 忽略存储异常
    }
  }, []);
  const [selectedProblemId, setSelectedProblemId] = useState<string | null>(null);
  const [selectedEvidenceRefKey, setSelectedEvidenceRefKey] = useState<string | null>(null);
  const [workflowIssues, setWorkflowIssues] = useState<Record<string, WorkflowIssueRecord>>({});
  const [workflowNotes, setWorkflowNotes] = useState<Record<string, string>>({});
  const [priorDecisions, setPriorDecisions] = useState<NonNullable<WorkflowStateResponse['prior_decisions']>>([]);
  const [submittingIssueId, setSubmittingIssueId] = useState<string | null>(null);
  const [confirmUnitBusy, setConfirmUnitBusy] = useState(false);
  const [textCorrectionDialog, setTextCorrectionDialog] = useState<{
    problem: Problem;
    targets: TextCorrectionTargetRecord[];
    initialTargetId: string | null;
    basisToken: string;
  } | null>(null);
  const [lastIssueDecision, setLastIssueDecision] = useState<IssueDecisionNotice | null>(null);
  const workflowMutationRef = useRef(false);
  const worklistInvalidateTimerRef = useRef<number | null>(null);
  const activeJobIdRef = useRef(jobId);
  activeJobIdRef.current = jobId;

  const scheduleInvalidateReviewWorklist = useCallback(() => {
    if (worklistInvalidateTimerRef.current !== null) {
      window.clearTimeout(worklistInvalidateTimerRef.current);
    }
    worklistInvalidateTimerRef.current = window.setTimeout(() => {
      worklistInvalidateTimerRef.current = null;
      invalidateReviewWorklist();
    }, 350);
  }, []);

  useEffect(() => {
    return () => {
      if (worklistInvalidateTimerRef.current !== null) {
        window.clearTimeout(worklistInvalidateTimerRef.current);
        worklistInvalidateTimerRef.current = null;
      }
    };
  }, [jobId]);
  const [noteDialogProblem, setNoteDialogProblem] = useState<Problem | null>(null);
  const [lastSavedAt, setLastSavedAt] = useState<Date | null>(null);
  const [isReanalyzing, setIsReanalyzing] = useState(false);
  const [isReanalyzeDialogOpen, setIsReanalyzeDialogOpen] = useState(false);
  /** 「读取校正」页签选中的原页位置；只在该页签激活时接管左侧高亮。 */
  const [correctionFocus, setCorrectionFocus] = useState<CorrectionFocus | null>(null);
  /** 整行/整表补录时请求左侧原页框选；pickedRegion 是框选结果。 */
  const [regionRequest, setRegionRequest] = useState<{ label: string } | null>(null);
  const [pickedRegion, setPickedRegion] = useState<CorrectionLocation | null>(null);
  /** 复核生命周期上下文（WP3-A）：由服务端把 job 解析到材料槽位后返回。 */
  const [reviewContext, setReviewContext] = useState<ReviewContextState>({ kind: "loading" });
  /** 正在提交复核写动作（开始/完成/重开）。 */
  const [reviewBusy, setReviewBusy] = useState(false);
  /** 自动开启复核会话的去重键（slotId:jobId），避免重复调用 start。 */
  const autoStartedReviewKeyRef = useRef<string | null>(null);
  /** 服务端拒绝完成时的业务原因（逐条显示，不是一句"HTTP 409"）。 */
  const [reviewBlockers, setReviewBlockers] = useState<ReviewErrorDetail | null>(null);
  /** 复核写动作失败的非门禁原因（网络/权限/服务不可用）。 */
  const [reviewNotice, setReviewNotice] = useState<string | null>(null);
  const loadSeqRef = useRef(0);
  const reviewLoadSeqRef = useRef(0);
  const workflowLoadSeqRef = useRef(0);

  /** 最新 detail 的旁路引用：轮询决策每次续排时实时读取。 */
  const detailRef = useRef<JobDetailRecord | null>(null);
  detailRef.current = detail;

  /**
   * 装载复核生命周期上下文（WP3-A）。
   *
   * 必须由服务端把 job 解析到槽位：页面只知道 job_id，而"这次运行属于哪条应收
   * 材料"只能靠 `structured_ingest.document_version_id` 这条精确链路确定。
   * 解析不出来（旧任务没有精确版本链路）时**不是错误**：页面显示"仅供查看历史
   * 审核内容"并关闭完成入口（§七十三）。
   */
  const loadReviewContext = useCallback(async (): Promise<ReviewContextState> => {
    if (!jobId) {
      return { kind: "unavailable", message: REVIEW_CONTEXT_UNAVAILABLE_MESSAGE };
    }
    const seq = ++reviewLoadSeqRef.current;
    let payload: ReviewByJobDataRecord | null = null;
    try {
      const body = await readReviewJson<{ data?: ReviewByJobDataRecord }>(`/api/reviews?job_uuid=${encodeURIComponent(jobId)}`);
      payload = body.data ?? null;
      if (seq === reviewLoadSeqRef.current) setContextError(null);
    } catch (error) {
      if (seq === reviewLoadSeqRef.current) setContextError(describeReviewReadError(error));
    }
    const next = toReviewContextState(payload);
    if (seq === reviewLoadSeqRef.current) setReviewContext(next);
    return next;
  }, [jobId]);

  /**
   * 提交一次复核写动作（start / complete / reopen）。
   *
   * 返回值把"是否成功 + 业务错误体"一起交给调用方：门禁拒绝与网络失败要分开处理，
   * 前者要逐条展示 blockers，后者只能说"服务暂时不可用"。
   */
  const submitReviewAction = useCallback(
    async (
      slotId: string,
      action: "start" | "complete" | "reopen",
      options?: { deferWorklistInvalidation?: boolean },
    ): Promise<{ ok: boolean; detail: ReviewErrorDetail | null }> => {
      setReviewBusy(true);
      setReviewNotice(null);
      try {
        const response = await fetch(`/api/reviews/${encodeURIComponent(slotId)}/${action}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ job_uuid: jobId }),
        });
        if (response.ok) {
          loadSeqRef.current += 1; reviewLoadSeqRef.current += 1; workflowLoadSeqRef.current += 1;
          invalidateReviewReads(jobId);
          setReviewBlockers(null);
          if (options?.deferWorklistInvalidation) {
            scheduleInvalidateReviewWorklist();
          } else {
            invalidateReviewWorklist();
          }
          return { ok: true, detail: null };
        }
        let body: unknown = null;
        try {
          body = await response.json();
        } catch {
          body = null;
        }
        const parsed = parseReviewErrorDetail(body);
        if (parsed) {
          // 门禁拒绝：逐条展示业务原因。只显示"HTTP 409"等于把唯一有用的信息丢掉。
          // 但 blockers 为空的 409（如问题集合在工作流上已变化）没有可逐条
          // 渲染的条目——业务消息必须落到通知条，不能静默。
          if (parsed.blockers && parsed.blockers.length > 0) {
            setReviewBlockers(parsed);
          } else {
            setReviewNotice(parsed.message);
          }
          return { ok: false, detail: parsed };
        }
        setReviewNotice(
          response.status === 403
            ? "没有权限对这条材料执行该操作。"
            : response.status === 404
              ? "这条材料的复核上下文已不存在。"
              : `操作未完成（HTTP ${response.status}）。`,
        );
        return { ok: false, detail: null };
      } catch {
        setReviewNotice("复核服务暂时不可用，请稍后重试。");
        return { ok: false, detail: null };
      } finally {
        setReviewBusy(false);
      }
    },
    [jobId, scheduleInvalidateReviewWorklist],
  );

  /**
   * 装载问题工作流状态（`/api/workflow` 是问题人工处理状态的**唯一**路径）。
   *
   * 只保留当前任务的记录：同一个 store 里混着全部任务的问题决定，
   * 不过滤会让另一份材料的"已确认"显示在本页上。
   */
  const loadWorkflow = useCallback(async () => {
    if (analysisRevision) return;
    const seq = ++workflowLoadSeqRef.current;
    setWorkflowReady(false);
    try {
      const payload = await readReviewJson<WorkflowStateResponse>(`/api/workflow?job_id=${encodeURIComponent(jobId)}`);
      if (seq !== workflowLoadSeqRef.current) return;
      if (!payload.issues || Array.isArray(payload.issues) || typeof payload.issues !== "object") {
        throw new Error("工作流响应缺少问题状态。");
      }
      const next = workflowViewForJob(payload, jobId);
      setWorkflowIssues(next.issues);
      setWorkflowNotes(next.notes);
      setPriorDecisions(next.priorDecisions);
      setWorkflowError(null);
      setWorkflowReady(true);
    } catch (error) {
      if (seq === workflowLoadSeqRef.current) setWorkflowError(describeReviewReadError(error));
    }
  }, [analysisRevision, jobId]);

  const loadJobDetail = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (!jobId) {
        setLoading(false);
        return;
      }
      const seq = ++loadSeqRef.current;
      // 轮询触发的刷新必须静默：不重置 loading，避免已渲染的内容每 5 秒闪一次加载态。
      if (!options.silent) {
        setLoading(true);
      }
      // 生命周期独立读取，原文和问题不等待复核状态。
      if (!analysisRevision) void loadReviewContext();
      const path = reviewJobReadPath(jobId, analysisRevision, undefined, undefined, undefined, undefined, historySessionId);
      detailReadRef.current?.abort();
      const controller = new AbortController();
      detailReadRef.current = controller;
      setDetailError(null);
      try {
        let jobDetail = preferSummary
          ? await readReviewJson<JobDetailRecord>(reviewJobReadPath(jobId, analysisRevision, "summary", undefined, undefined, undefined, historySessionId), controller.signal)
          : null;
        let structured: StructuredIngestRecord | undefined;
        // 仅服务端声明引用不稳定的旧任务走兼容读取。权限和版本错误由页面直接显示。
        if (!jobDetail || jobDetail.review_view === "legacy") {
          const [full, sidecar] = await Promise.all([
            readReviewJson<JobDetailRecord>(path, controller.signal),
            analysisRevision ? Promise.resolve(undefined) : readReviewJson<StructuredIngestRecord>(
              `/api/jobs/${encodeURIComponent(jobId)}/structured-ingest`, controller.signal,
            ).catch(() => undefined),
          ]);
          jobDetail = full;
          structured = sidecar;
        }
        if (seq !== loadSeqRef.current || controller.signal.aborted) return;
        const loadedJobId = jobDetail.job_id;
        const boundStructured = selectStructuredForJob(jobDetail, structured);
        const nextProblems = toUiProblems({ ...jobDetail, structured_ingest: boundStructured }, {
          includeEvidencePreview: jobDetail.review_view !== "summary",
        }).map(problem => ({ ...problem, jobId: loadedJobId }));
        const previous = detailRef.current;
        if (previous?.analysis_revision !== jobDetail.analysis_revision) {
          evidenceReadRef.current?.abort();
          setEvidenceByIssue({});
          setEvidenceRequest(null);
          setSelectedEvidenceRefKey(null);
          setDiagnosticFocus(null);
          if (previous && !analysisRevision) {
            initialSelectDoneRef.current = null;
            setSelectedProblemId(null);
            setNoteDialogProblem(null);
            setCompleteModalOpen(false);
            setLastIssueDecision(null);
            setUndoToastOpen(false);
            pendingAutoCompletePromptRef.current = false;
            void loadWorkflow();
          }
        }
        detailRef.current = jobDetail;
        setDetail(jobDetail);
        setProblems(nextProblems);
      } catch (error) {
        if (seq !== loadSeqRef.current || controller.signal.aborted) return;
        setDetailError(describeReviewReadError(error));
        detailRef.current = null;
        setDetail(null);
        setProblems([]);
      } finally {
        if (seq === loadSeqRef.current && !controller.signal.aborted) setLoading(false);
      }
    },
    [analysisRevision, historySessionId, jobId, loadReviewContext, loadWorkflow, preferSummary],
  );

  const loadProblemEvidence = useCallback(async (problem: Problem) => {
    const basis = detailRef.current;
    const revision = basis?.analysis_revision;
    if (!basis || typeof revision !== "string") return;
    evidenceReadRef.current?.abort();
    const controller = new AbortController();
    evidenceReadRef.current = controller;
    setEvidenceRequest({ id: problem.id });
    try {
      const response = await readReviewJson<ReviewEvidence>(
        reviewJobReadPath(jobId, analysisRevision, "evidence", revision, problem.id, undefined, historySessionId), controller.signal,
      );
      if (controller.signal.aborted || detailRef.current?.analysis_revision !== revision) return;
      const loaded = mapReviewEvidence(basis, response, problem.id);
      if (!loaded) throw new Error("无法识别该问题的证据。");
      const hydrated = {
        ...loaded, jobId, findingSources: problem.findingSources, sourceRelationLabel: problem.sourceRelationLabel,
      };
      setEvidenceByIssue(previous => ({ ...previous, [problem.id]: hydrated }));
      setEvidenceRequest(null);
    } catch (error) {
      if (!controller.signal.aborted) {
        setEvidenceRequest({ id: problem.id, error: describeReviewReadError(error) });
      }
    }
  }, [analysisRevision, historySessionId, jobId]);

  // 首次详情由轮询控制器负责，避免 effect 与 controller.start 重复发起读取。
  // 两者都要：只拉详情会让"已确认/已忽略"在刷新后归零（工作流状态是另一条接口），
  // 用户会以为自己的处理动作丢了。
  useEffect(() => {
    setWorkflowIssues({});
    setWorkflowNotes({});
    setPriorDecisions([]);
    void loadWorkflow();
    return () => {
      loadSeqRef.current += 1;
      reviewLoadSeqRef.current += 1;
      workflowLoadSeqRef.current += 1;
      detailReadRef.current?.abort();
      evidenceReadRef.current?.abort();
    };
  }, [loadWorkflow]);

  // 修复 1：任务未分析完成时轮询详情（默认 5 秒），完成后任务从"尚未分析完成"
  // 的引导态自动翻转到可复核内容——此前只能手动刷新页面。
  // 任务已终态或拉不到详情时决策为 stop，不向 /api/jobs/{id} 继续打请求。
  const { refreshNow: refreshJobPolling } = useJobPolling({
    fetcher: useCallback(() => loadJobDetail({ silent: true }), [loadJobDetail]),
    decide: useCallback(() => {
      const current = detailRef.current;
      if (current && !isUiTaskFinished(normalizeUiTaskStatus(current.status))) {
        return resolvePollingDecision([current]);
      }
      return current ? { kind: "stop" as const } : resolvePollingDecision(null);
    }, []),
  });

  const handleScopeQueued = useCallback(() => {
    invalidateReviewReads(jobId);
    refreshJobPolling();
    void loadWorkflow();
  }, [jobId, refreshJobPolling, loadWorkflow]);

  useEffect(() => {
    setCurrentPage(1);
    setSelectedProblemId(null);
    setSelectedEvidenceRefKey(null);
    setLastIssueDecision(null);
    setUndoToastOpen(false);
    setCompleteModalOpen(false);
    setIssuesChildModalOpen(false);
    pendingAutoCompletePromptRef.current = false;
    setWorkflowIssues({});
    setWorkflowNotes({});
    // 切换任务时重置复核状态：否则上一条材料的 blockers 会挂在新材料的页面上。
    setReviewBlockers(null);
    setReviewNotice(null);
    setReviewContext({ kind: "loading" });
    // 来源筛选的跳转请求只属于触发它的那份材料，不能带到下一份材料。
    setIssueSourceRequest(null);
    initialSelectDoneRef.current = null;
  }, [jobId]);

  const initialSelectDoneRef = useRef<string | null>(null);

  const totalPages = extractTotalPageCount(detail);

  const historicalDecisions = useMemo(() => {
    const archived = Array.isArray(detail?.human_decisions) ? detail.human_decisions : [];
    const items = analysisRevision ? archived.filter(item =>
      item && item.analysis_revision === analysisRevision && typeof item.issue_id === "string"
        && typeof item.status === "string",
    ) : [];
    return {
      statuses: Object.fromEntries(items.map(item => [item.issue_id, String(item.status)])),
      notes: Object.fromEntries(items.map(item => [item.issue_id, String(item.note ?? "")])),
    };
  }, [analysisRevision, detail]);
  const workflowStatusByIssueId = useMemo(() => {
    const result: Record<string, string> = {};
    for (const [issueId, record] of Object.entries(workflowIssues)) {
      result[issueId] = record.status;
    }
    return result;
  }, [workflowIssues]);

  const aiScope = useMemo<AiScopeView | undefined>(() => {
    if (!detail || !detail.result) return undefined;
    const meta = detail.result.meta && typeof detail.result.meta === "object" && !Array.isArray(detail.result.meta)
      ? detail.result.meta
      : {};
    const conclusionScopeHint = typeof detail.conclusion_scope === "string" ? detail.conclusion_scope : null;
    return deriveAiScope(meta, { conclusionScopeHint });
  }, [detail]);

  // 补核义务并入「必须处理」：只取与本页材料同一分析的补核块，历史分析不混入当前补核。
  const obligationBlock = reviewContext.kind === "available" && reviewContext.review.current_analysis.job_uuid === jobId
    ? reviewContext.review.obligation_review ?? null
    : null;
  const obligationItems = useMemo(() => obligationItemsByProblemId(obligationBlock), [obligationBlock]);
  const obligationById = useMemo(
    () => Object.fromEntries(Object.values(obligationItems).map((item) => [item.obligation_id, item])),
    [obligationItems],
  );
  const cascadedChecks = useMemo(() => cascadedChecksByProblemId(obligationBlock), [obligationBlock]);
  // 技术诊断与未完成检查不进入业务问题队列；只在材料层汇总说明。
  const reviewProblems = problems;
  const processingSummary = useMemo<Record<string, unknown> | null>(() => {
    const report = detail?.review_report;
    if (!report || typeof report !== "object" || Array.isArray(report)) return null;
    const summary = (report as Record<string, unknown>).processing_summary;
    if (!summary || typeof summary !== "object" || Array.isArray(summary)) return null;
    return summary as Record<string, unknown>;
  }, [detail]);
  const [diagnostics, setDiagnostics] = useState<{
    revision: string;
    items: ReturnType<typeof extractReviewDiagnostics>;
    total?: number;
    nextCursor?: string;
    loading: boolean;
    error?: string;
  } | null>(null);
  const diagnosticRevision = typeof detail?.analysis_revision === "string" ? detail.analysis_revision : undefined;
  const diagnosticsReadRef = useRef<AbortController | null>(null);
  const loadDiagnostics = useCallback(async (cursor?: string) => {
    if (!diagnosticRevision) return;
    diagnosticsReadRef.current?.abort();
    const controller = new AbortController();
    diagnosticsReadRef.current = controller;
    setDiagnostics(previous => cursor && previous?.revision === diagnosticRevision
      ? { ...previous, loading: true, error: undefined }
      : { revision: diagnosticRevision, items: [], loading: true });
    try {
      const report = await readReviewJson<{ diagnostic_total: number; next_cursor?: string }>(
        reviewJobReadPath(jobId, analysisRevision, "diagnostics", diagnosticRevision, undefined, cursor, historySessionId), controller.signal,
      );
      const current = detailRef.current;
      if (controller.signal.aborted || current?.analysis_revision !== diagnosticRevision) return;
      const loaded = extractReviewDiagnostics({ ...current, review_report: report });
      setDiagnostics(previous => ({
        revision: diagnosticRevision,
        items: cursor && previous?.revision === diagnosticRevision ? [...previous.items, ...loaded] : loaded,
        total: report.diagnostic_total,
        nextCursor: report.next_cursor,
        loading: false,
      }));
    } catch (error) {
      if (controller.signal.aborted) return;
      setDiagnostics(previous => previous?.revision === diagnosticRevision
        ? { ...previous, loading: false, error: describeReviewReadError(error) } : previous);
    }
  }, [analysisRevision, historySessionId, diagnosticRevision, jobId]);
  useEffect(() => {
    if (!infoPanel || !summaryMode) return;
    void loadDiagnostics();
    return () => diagnosticsReadRef.current?.abort();
  }, [infoPanel, loadDiagnostics, summaryMode]);
  const reviewDiagnostics = useMemo(
    () => summaryMode ? diagnostics?.items : extractReviewDiagnostics(detail),
    [detail, diagnostics?.items, summaryMode],
  );
  const loadUnfinishedCheckDetail = useCallback(async (checkId: string, signal: AbortSignal) => {
    if (!diagnosticRevision) throw new ReviewReadError(409);
    const response = await readReviewJson<{ analysis_revision: string; check: Record<string, unknown> }>(
      unfinishedCheckPath(jobId, analysisRevision, diagnosticRevision, checkId, historySessionId), signal,
    );
    const current = detailRef.current;
    if (!current || response.analysis_revision !== diagnosticRevision
        || current.analysis_revision !== diagnosticRevision || String(response.check?.id) !== checkId) {
      throw new ReviewReadError(409);
    }
    const [check] = extractReviewDiagnostics({ ...current, review_report: { diagnostics: [response.check] } });
    if (!check) throw new ReviewReadError(404);
    return check.message;
  }, [analysisRevision, historySessionId, diagnosticRevision, jobId]);
  const unfinishedChecks = useMemo(() => extractReviewDiagnostics(detail, "unfinished_checks"), [detail]);
  const unfinishedGroups = useMemo(() => extractUnfinishedCheckGroups(detail, unfinishedChecks), [detail, unfinishedChecks]);
  const obligationAuthorityLive = Boolean(obligationBlock?.available);
  const pendingManualCheckGroups = useMemo(() => {
    const hasMode = unfinishedGroups.some((group) => typeof group.blocksCompletion === "boolean" || Boolean(group.handlingMode));
    if (!hasMode && !obligationAuthorityLive) return unfinishedGroups;
    const manualGroups = unfinishedGroups.filter((group) => {
      const ids = group.blockingObligationIds?.length ? group.blockingObligationIds : (group.obligationIds ?? group.checkIds);
      const hasLiveObligation = ids.some((id) => Boolean(obligationById[id]));
      if (obligationAuthorityLive) {
        return hasLiveObligation;
      }
      if (hasLiveObligation) return true;
      return group.handlingMode === "manual_required" || group.blocksCompletion === true;
    });
    return manualGroups.filter((group) => {
      const ids = group.blockingObligationIds?.length ? group.blockingObligationIds : (group.obligationIds ?? group.checkIds);
      const records = ids.map((id) => obligationById[id]).filter((item): item is ObligationReviewItemRecord => Boolean(item));
      return records.length === 0 || records.some((record) => {
        const decision = obligationDecisionForScope(record, group.decisionScope).decision;
        return decision !== "verified_ok" && decision !== "verified_issue" && decision !== "not_applicable";
      });
    });
  }, [obligationAuthorityLive, obligationById, unfinishedGroups]);
  const livePendingObligations = useMemo(() => {
    if (!obligationAuthorityLive) return 0;
    if (typeof obligationBlock?.pending_total === "number" && Number.isFinite(obligationBlock.pending_total)) {
      return Math.max(0, obligationBlock.pending_total);
    }
    return Object.values(obligationById).filter((record) => {
      const decision = String(record.decision ?? "").trim();
      return decision !== "verified_ok" && decision !== "verified_issue" && decision !== "not_applicable";
    }).length;
  }, [obligationAuthorityLive, obligationBlock?.pending_total, obligationById]);
  const unfinishedTabBadge = useMemo(() => {
    const hasMode = unfinishedGroups.some((group) => typeof group.blocksCompletion === "boolean" || Boolean(group.handlingMode));
    if (!hasMode && !obligationAuthorityLive) {
      return { count: unfinishedChecks.length, tone: unfinishedChecks.length > 0 ? ("warning" as const) : ("muted" as const) };
    }
    const pendingCount = pendingManualCheckGroups.length > 0
      ? pendingManualCheckGroups.length
      : livePendingObligations;
    return { count: pendingCount, tone: pendingCount > 0 ? ("warning" as const) : ("muted" as const) };
  }, [livePendingObligations, obligationAuthorityLive, pendingManualCheckGroups.length, unfinishedChecks.length, unfinishedGroups]);
  const pendingManualCheckDialogItems = useMemo(
    () =>
      pendingManualCheckGroups.map((group) => ({
        id: group.id,
        title: group.title,
        page: group.page ?? null,
        reason: group.plainReason ?? null,
      })),
    [pendingManualCheckGroups],
  );
  const relatedProblems = useMemo(() => {
    const groupRelatedIdsByCheck = new Map<string, Set<string>>();
    for (const group of unfinishedGroups) {
      if (!group.relatedIssueIds?.length) continue;
      for (const cid of group.checkIds) {
        const ids = groupRelatedIdsByCheck.get(cid) ?? new Set<string>();
        for (const rid of group.relatedIssueIds) ids.add(rid);
        groupRelatedIdsByCheck.set(cid, ids);
      }
    }
    return new Map(unfinishedChecks.map((check) => {
      const compact = (value: string) => value.normalize("NFKC").replace(/\s+/g, "");
      const diagnosticText = compact(check.message);
      const pages = new Set(check.evidence?.map((ref) => ref.page) ?? []);
      const groupIds = groupRelatedIdsByCheck.get(check.id);
      return [check.id, reviewProblems.filter((problem) => {
        if (check.rootIssueIds?.some((id) => id === problem.id || problem.memberIssueIds?.includes(id))) return true;
        if (groupIds && (groupIds.has(problem.id) || problem.memberIssueIds?.some((id) => groupIds.has(id)))) return true;
        // 历史分析缺显式关联时，只使用同页且逐字可对照的原文证据。页码或规则号相同不够。
        const refs = problem.evidenceRefs ?? [];
        const snippet = compact(problem.snippet);
        if (problem.sourceIdentityVerified && problem.page && pages.has(problem.page)
            && snippet.length >= 6 && diagnosticText.includes(snippet)) return true;
        return refs.some((ref) => {
          const quote = compact(ref.quoteText ?? "");
          return ref.verificationStatus === "verified" && pages.has(ref.page)
            && quote.length >= 6 && diagnosticText.includes(quote);
        });
      })] as const;
    }));
  }, [unfinishedChecks, unfinishedGroups, reviewProblems]);

  const locateUnfinishedGroup = useCallback((group: UnfinishedCheckGroup, target?: UnfinishedCheckRelatedLocation) => {
    const targetPage = target?.page ?? group.page;
    const rawRefs = target ? target.evidence : group.evidence;
    const refs = rawRefs.filter((ref) => ref.page === targetPage && ref.bbox);
    const unique = new Map(refs.map((ref) => [JSON.stringify(ref.bbox), ref]));
    setDiagnosticFocus((prev) => ({
      title: target?.label ? `${group.title} · ${target.label}` : group.title,
      page: targetPage,
      refs: Array.from(unique, ([key, ref]) => ({ ...ref, key, tone: "focus" })),
      locateSeq: (prev?.locateSeq ?? 0) + 1,
    }));
    if (targetPage) setCurrentPage(targetPage);
  }, []);

  useEffect(() => {
    if (activeTab !== "checks" || diagnosticFocus || !unfinishedGroups.length) return;
    const group = unfinishedGroups.find((item) => item.id === initialGroupId) ?? unfinishedGroups[0];
    locateUnfinishedGroup(group);
  }, [activeTab, diagnosticFocus, initialGroupId, locateUnfinishedGroup, unfinishedGroups]);
  const reviewStatusById = useMemo(
    () => {
      // 历史视图只显示服务端绑定所选版本的决定；不合并当前会话或补核状态。
      if (analysisRevision) return historicalDecisions.statuses;
      return { ...workflowStatusByIssueId, ...obligationStatusEntries(obligationBlock) };
    },
    [analysisRevision, historicalDecisions.statuses, workflowStatusByIssueId, obligationBlock],
  );
  // 问题卡、顶部进度和待判数量使用同一版本的决定。
  const statusCounts = useMemo(
    () => computeWorkflowStatusCounts(problems, reviewStatusById),
    [problems, reviewStatusById],
  );

  const sourceFindings = useMemo<SourceFindingViews | undefined>(() => {
    if (!detail || !detail.result) return undefined;
    const result = detail.result;
    const hasSourceBuckets = Array.isArray(result.ai_findings) || Array.isArray(result.rule_findings);
    if (!hasSourceBuckets) return undefined;

    // 来源桶只决定“谁发现的”；同一条已在主列表（服务端复核报告口径）里时，沿用
    // 主列表那一条，否则按来源筛选时会把服务端判为待核实的 AI 候选重新算成正式问题。
    const problemById = new Map(problems.map((problem) => [problem.id, problem]));
    const canonicalGroups = problems.filter((problem) => problem.commonSourceDetails?.length);
    const canonicalByMember = new Map(canonicalGroups.flatMap((problem) =>
      (problem.memberIssueIds ?? []).map((id) => [id, problem] as const)));
    const alignWithReport = (problem: Problem) =>
      canonicalByMember.get(problem.id) ?? problemById.get(problem.id) ?? evidenceByIssue[problem.id] ?? problem;
    const ignoredIds = new Set(detail.ignored_issue_ids ?? []);
    const hiddenMembers = new Set<string>();
    const report = detail.review_report;
    const reportIssues = report && typeof report === "object" && "issues" in report ? report.issues : undefined;
    if (Array.isArray(reportIssues)) {
      for (const issue of reportIssues) {
        if (ignoredIds.has(String(issue.id)) && issue.common_source_details?.length && Array.isArray(issue.member_issue_ids)) {
          issue.member_issue_ids.forEach((id: unknown) => hiddenMembers.add(String(id)));
        }
      }
    }
    const sourceProblems = (source: "ai" | "rule") => {
      const original = toUiSourceProblems(detail, source, { includeEvidencePreview: false })
        .filter((problem) => !hiddenMembers.has(problem.id)).map(alignWithReport);
      return Array.from(new Map(original.map((problem) => [problem.id, problem])).values());
    };
    const aiProblems = sourceProblems("ai");
    const ruleProblems = sourceProblems("rule");
    const aiById = new Map(aiProblems.map((problem) => [problem.id, problem]));
    const ruleById = new Map(ruleProblems.map((problem) => [problem.id, problem]));
    const classification = classifyFindingSources(result);
    const common: Problem[] = [...canonicalGroups];
    const pairedIds = new Set<string>([...Array.from(canonicalByMember.keys()), ...canonicalGroups.map((problem) => problem.id)]);

    let earlierCommonCount = 0;
    for (const relation of classification.commonRelations) {
      if ([...relation.aiIssueIds, ...relation.ruleIssueIds].some((id) => canonicalByMember.has(id))) continue;
      earlierCommonCount += 1;
      const aiItems = relation.aiIssueIds.flatMap((id) => aiById.has(id) ? [aiById.get(id)!] : []);
      const ruleItems = relation.ruleIssueIds.flatMap((id) => ruleById.has(id) ? [ruleById.get(id)!] : []);
      [...relation.aiIssueIds, ...relation.ruleIssueIds].forEach((id) => pairedIds.add(id));
      if (relation.status === "agreement" || relation.status === "same_occurrence") {
        const representative = ruleItems[0] ?? aiItems[0];
        if (representative) {
          common.push({
            ...representative,
            findingSources: ["ai", "rule"],
            sourceRelationLabel: relation.status === "same_occurrence" ? "同一处重复用词" : "两侧一致",
          });
        }
        continue;
      }

      const relationLabel = relation.status === "conflict"
        ? "两侧结论不一致"
        : relation.status === "ambiguous"
          ? "两侧均发现 · 关系待核实"
          : relation.status === "execution_error"
            ? "两侧均发现 · 对照失败"
            : "两侧均发现";
      for (const problem of [...aiItems, ...ruleItems]) {
        common.push({
          ...problem,
          findingSources: [problem.source === "ai" ? "ai" : "rule"],
          sourceRelationLabel: relationLabel,
        });
      }
    }

    const aiOnly = aiProblems
      .filter((problem) => classification.aiOnlyIssueIds.has(problem.id) && !pairedIds.has(problem.id))
      .map((problem) => ({ ...problem, findingSources: ["ai"] as Array<"ai" | "rule"> }));
    const ruleOnly = ruleProblems
      .filter((problem) => classification.ruleOnlyIssueIds.has(problem.id) && !pairedIds.has(problem.id))
      .map((problem) => ({ ...problem, findingSources: ["rule"] as Array<"ai" | "rule"> }));
    const sourceIds = new Set([...aiProblems, ...ruleProblems].map((problem) => problem.id));
    const other = reviewProblems.filter((problem) => !sourceIds.has(problem.id));
    const meta = result.meta && typeof result.meta === "object" && !Array.isArray(result.meta)
      ? result.meta as Record<string, unknown>
      : {};
    const aiExecution = meta.ai_execution && typeof meta.ai_execution === "object" && !Array.isArray(meta.ai_execution)
      ? meta.ai_execution as Record<string, unknown>
      : {};
    const aiCoverage = meta.ai_coverage && typeof meta.ai_coverage === "object" && !Array.isArray(meta.ai_coverage)
      ? meta.ai_coverage as Record<string, unknown>
      : undefined;
    const aiFindingCount = Array.isArray(result.ai_findings) ? result.ai_findings.length : 0;
    const ruleFindingCount = Array.isArray(result.rule_findings) ? result.rule_findings.length : 0;

    return {
      enabled: true,
      common,
      ai: aiProblems,
      rule: ruleProblems,
      aiOnly,
      ruleOnly,
      other,
      aiFindingCount,
      ruleFindingCount,
      commonRelationCount: canonicalGroups.length + earlierCommonCount,
      aiState: String(aiExecution.state ?? meta.ai_status ?? "unknown"),
      aiModel: String(aiExecution.model ?? "").trim() || undefined,
      aiCoverage,
    };
  }, [detail, evidenceByIssue, problems, reviewProblems]);

  const selectableProblems = useMemo(
    () => [
      ...reviewProblems,
      ...(sourceFindings?.ai ?? []),
      ...(sourceFindings?.rule ?? []),
      ...(sourceFindings?.common ?? []),
      ...(sourceFindings?.aiOnly ?? []),
      ...(sourceFindings?.ruleOnly ?? []),
      ...(sourceFindings?.other ?? []),
    ],
    [reviewProblems, sourceFindings],
  );

  const selectedProblem = useMemo(
    () => selectableProblems.find((problem) => problem.id === selectedProblemId) ?? null,
    [selectableProblems, selectedProblemId],
  );

  const highlightedProblem = useMemo(() => {
    if (!selectedProblem || !selectedEvidenceRefKey) return selectedProblem;
    const ref = selectedProblem.evidenceRefs?.find((item) => item.key === selectedEvidenceRefKey);
    return ref ? { ...selectedProblem, page: ref.page, bbox: ref.bbox } : selectedProblem;
  }, [selectedProblem, selectedEvidenceRefKey]);

  const pdfHighlight = useMemo<Problem | null>(() => {
    if (activeTab === "checks") return null;
    if (activeTab !== "corrections") return highlightedProblem;
    if (!correctionFocus) return null;
    return {
      id: "manual-correction-focus",
      ruleId: "读取校正",
      title: correctionFocus.label,
      severity: "info",
      category: "读取校正",
      page: correctionFocus.page,
      bbox: correctionFocus.bbox ?? undefined,
      description: "",
      suggestion: "",
      snippet: "",
      evidenceImage: "",
      status: "pending",
      source: "manual_correction",
    };
  }, [activeTab, correctionFocus, highlightedProblem]);

  const handleCorrectionFocus = useCallback((focus: CorrectionFocus | null) => {
    setCorrectionFocus(focus);
    if (focus) {
      setCurrentPage(focus.page);
    }
  }, []);

  useEffect(() => {
    setRegionRequest(null);
    setPickedRegion(null);
  }, [activeTab]);

  // 原文栏始终可见：选中问题只同步原文页码，不改变用户选的布局。
  const handleSelectProblem = useCallback((problemId: string | null) => {
    evidenceReadRef.current?.abort();
    setEvidenceRequest(null);
    setSelectedProblemId(problemId);
    setSelectedEvidenceRefKey(null);
    const target = selectableProblems.find((problem) => problem.id === problemId);
    if (target) {
      const targetPage = resolveProblemTargetPage(target);
      if (targetPage !== null) setCurrentPage(targetPage);
    }
  }, [selectableProblems]);

  const handleSelectEvidenceRef = useCallback((problem: Problem, refKey: string) => {
    const ref = problem.evidenceRefs?.find((item) => item.key === refKey);
    setSelectedProblemId(problem.id);
    setSelectedEvidenceRefKey(refKey);
    setEvidenceFlashSeq((prev) => prev + 1);
    if (ref) setCurrentPage(ref.page);
  }, []);

  const mutateWorkflow = useCallback(
    async (problem: Problem, status: string, note?: string, reasonCode?: string): Promise<boolean> => {
      if (!workflowReady || workflowMutationRef.current || reviewBusy || isReanalyzing || reviewContext.kind !== "available" || reviewContext.review.current_analysis.job_uuid !== jobId || !canDecideObligations(reviewContext.review)) return false;
      const displayedRevision = detailRef.current?.analysis_revision;
      workflowMutationRef.current = true;
      setSubmittingIssueId(problem.id);
      setReviewNotice(null);
      let response: Response;
      try {
        response = await fetch("/api/workflow", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action: "update_issue",
            job_id: jobId,
            issue_id: problem.id,
            status,
            ...(typeof displayedRevision === "string" && displayedRevision.trim()
              ? { expected_analysis_revision: displayedRevision } : {}),
            ...(problem.commonSourceDetails?.length
              ? { expected_decision_revision: workflowIssues[problem.id]?.decision_revision ?? 0 } : {}),
            note: typeof note === "string" ? note : workflowNotes[problem.id] ?? null,
            ...(reasonCode ? { reason_code: reasonCode } : {}),
          }),
        });
      } catch {
        if (activeJobIdRef.current === jobId) setReviewNotice("问题处理服务暂时不可用，请刷新后核对是否已保存。");
        return false;
      } finally {
        workflowMutationRef.current = false;
        setSubmittingIssueId((prev) => (prev === problem.id ? null : prev));
      }
      if (activeJobIdRef.current !== jobId) return false;
      if (response.ok) {
        loadSeqRef.current += 1; reviewLoadSeqRef.current += 1; workflowLoadSeqRef.current += 1;
        invalidateReviewReads(jobId);
        resetReviewWorklistDataCache();
        let workflowPayload: WorkflowStateResponse | null = null;
        try {
          workflowPayload = (await response.json()) as WorkflowStateResponse;
        } catch {
          workflowPayload = null;
        }
        if (activeJobIdRef.current !== jobId) return false;
        if (workflowPayload?.issues && typeof workflowPayload.issues === "object") {
          const next = workflowViewForJob(workflowPayload, jobId);
          setWorkflowIssues(next.issues);
          setWorkflowNotes(next.notes);
          setPriorDecisions(next.priorDecisions);
        } else {
          setWorkflowIssues((prev) => ({
            ...prev,
            [problem.id]: {
              issue_id: problem.id,
              status,
              ...(reasonCode ? { reason_code: reasonCode } : {}),
            },
          }));
          if (typeof note === "string") {
            setWorkflowNotes((prev) => ({ ...prev, [problem.id]: note }));
          }
          void loadWorkflow();
        }
        setLastSavedAt(new Date());
        setReviewBlockers(null);
        void loadReviewContext();
        return activeJobIdRef.current === jobId;
      }
      let body: unknown = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      const parsed = parseReviewErrorDetail(body);
      setReviewNotice(
        parsed?.message ?? (
          response.status === 403
            ? "没有权限处理这条问题。"
            : response.status === 404
              ? "这条问题已不属于当前分析结果，请刷新后核对。"
              : `问题处理未能确认保存（HTTP ${response.status}），请刷新后核对。`
        ),
      );
      void loadReviewContext();
      return false;
    },
    [workflowReady, jobId, loadReviewContext, loadWorkflow, workflowIssues, workflowNotes, reviewContext, reviewBusy, isReanalyzing],
  );

  const handleIssueAction = useCallback(
    async (problem: Problem, action: IssueWorkflowAction, ignoreReason?: IgnoreReason): Promise<boolean> => {
      if (analysisRevision) return false;
      if (action !== "note") {
        if (action === "ignore" && !ignoreReason) return false;
        const status = action === "confirm" ? "confirmed" : action === "ignore" ? "no_issue" : "pending";
        const previousStatus = workflowIssues[problem.id]?.status ?? "pending";
        const previousNote = workflowNotes[problem.id] ?? "";
        const userNote = stripIgnoreReason(previousNote);
        const note = action === "ignore" && ignoreReason ? composeDecisionNote(ignoreReason, userNote) : userNote;
        const saved = await mutateWorkflow(problem, status, note, action === "ignore" ? ignoreReason?.code : undefined);
        if (saved) {
          setLastIssueDecision({ problem, previousStatus, previousNote, status });
          setUndoToastOpen(true);
        }
        return saved;
      }
      setNoteDialogProblem(problem);
      return false;
    },
    [analysisRevision, mutateWorkflow, workflowIssues, workflowNotes],
  );

  const handleBatchIgnoreSimilar = useCallback(
    async ({
      currentProblem,
      reasonCode,
      label,
      detail: reasonDetail,
      selectedSimilar,
    }: {
      currentProblem: Problem;
      reasonCode: string;
      label: string;
      detail: string;
      selectedSimilar: SimilarFindingItem[];
    }): Promise<boolean> => {
      if (!workflowReady || workflowMutationRef.current || analysisRevision || reviewBusy || isReanalyzing
          || reviewContext.kind !== "available" || reviewContext.review.current_analysis.job_uuid !== jobId
          || !canDecideObligations(reviewContext.review)) {
        return false;
      }
      const userNote = stripIgnoreReason(workflowNotes[currentProblem.id] ?? "");
      const note = composeDecisionNote({ code: reasonCode, label, detail: reasonDetail }, userNote);
      const currentRev = workflowIssues[currentProblem.id]?.decision_revision;
      const displayedRevision = detailRef.current?.analysis_revision;
      const revisionGuard = typeof displayedRevision === "string" && displayedRevision.trim()
        ? { expected_analysis_revision: displayedRevision } : {};
      const batchItems = [
        {
          job_id: jobId,
          issue_id: currentProblem.id,
          ...revisionGuard,
          ...(typeof currentRev === "number" ? { expected_decision_revision: currentRev } : {}),
        },
        ...selectedSimilar.map((item) => ({
          job_id: item.job_id,
          issue_id: item.issue_id,
          ...(item.job_id === jobId ? revisionGuard : {}),
          ...(item.fingerprint ? { fingerprint: item.fingerprint } : {}),
          ...(typeof item.decision_revision === "number"
            ? { expected_decision_revision: item.decision_revision }
            : {}),
        })),
      ];
      workflowMutationRef.current = true;
      setSubmittingIssueId(currentProblem.id);
      setReviewNotice(null);
      try {
        const response = await fetch("/api/workflow", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action: "cross_job_batch_update",
            items: batchItems,
            status: "no_issue",
            reason_code: reasonCode,
            note,
          }),
        });
        if (!response.ok) {
          const body = await response.json().catch(() => null);
          const parsed = parseReviewErrorDetail(body);
          setReviewNotice(parsed?.message ?? `批量忽略未成功（HTTP ${response.status}）`);
          return false;
        }
        const payload = (await response.json().catch(() => ({}))) as { batch_id?: string; updated_count?: number };
        if (activeJobIdRef.current !== jobId) return false;
        loadSeqRef.current += 1;
        reviewLoadSeqRef.current += 1;
        workflowLoadSeqRef.current += 1;
        invalidateReviewReads(jobId);
        scheduleInvalidateReviewWorklist();
        const affectedCurrentIds = [
          currentProblem.id,
          ...selectedSimilar.filter((item) => item.job_id === jobId).map((item) => item.issue_id),
        ];
        setWorkflowIssues((prev) => {
          const next = { ...prev };
          for (const id of affectedCurrentIds) {
            next[id] = {
              issue_id: id,
              status: "no_issue",
              reason_code: reasonCode,
            };
          }
          return next;
        });
        setWorkflowNotes((prev) => {
          const next = { ...prev };
          for (const id of affectedCurrentIds) {
            const existingUserNote = id === currentProblem.id ? userNote : stripIgnoreReason(prev[id] ?? "");
            next[id] = composeDecisionNote({ code: reasonCode, label, detail: reasonDetail }, existingUserNote);
          }
          return next;
        });
        setLastSavedAt(new Date());
        setReviewBlockers(null);
        setLastIssueDecision({
          problem: currentProblem,
          previousStatus: workflowIssues[currentProblem.id]?.status ?? "pending",
          previousNote: workflowNotes[currentProblem.id] ?? "",
          status: "no_issue",
          batchId: payload.batch_id,
          batchCount: payload.updated_count ?? batchItems.length,
        });
        setUndoToastOpen(true);
        void Promise.all([loadReviewContext(), loadWorkflow()]);
        return true;
      } catch {
        setReviewNotice("批量忽略服务暂时不可用，请稍后重试。");
        return false;
      } finally {
        workflowMutationRef.current = false;
        setSubmittingIssueId((prev) => (prev === currentProblem.id ? null : prev));
      }
    },
    [analysisRevision, isReanalyzing, jobId, loadReviewContext, loadWorkflow, reviewBusy, reviewContext,
      scheduleInvalidateReviewWorklist, workflowIssues, workflowNotes, workflowReady],
  );

  const handleUndoIssueDecision = useCallback(async (): Promise<boolean> => {
    if (!lastIssueDecision) return false;
    if (lastIssueDecision.batchId) {
      setSubmittingIssueId(lastIssueDecision.problem.id);
      setReviewNotice(null);
      try {
        const response = await fetch("/api/workflow", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "undo_batch", batch_id: lastIssueDecision.batchId }),
        });
        if (!response.ok) {
          setReviewNotice("批量撤销未能成功，请刷新后核对。");
          return false;
        }
        loadSeqRef.current += 1;
        reviewLoadSeqRef.current += 1;
        workflowLoadSeqRef.current += 1;
        invalidateReviewReads(jobId);
        invalidateReviewWorklist();
        setLastIssueDecision(null);
        setUndoToastOpen(false);
        await Promise.all([loadReviewContext(), loadWorkflow()]);
        return true;
      } catch {
        setReviewNotice("撤销服务暂时不可用，请稍后重试。");
        return false;
      } finally {
        setSubmittingIssueId(null);
      }
    }
    if (workflowIssues[lastIssueDecision.problem.id]?.status !== lastIssueDecision.status) {
      setReviewNotice("该问题的处理状态已变化，请在列表中核对后再修改。");
      return false;
    }
    const saved = await mutateWorkflow(lastIssueDecision.problem, lastIssueDecision.previousStatus, lastIssueDecision.previousNote ?? "");
    if (saved) {
      pendingAutoCompletePromptRef.current = false;
      handleSelectProblem(lastIssueDecision.problem.id);
      setLastIssueDecision(null);
      setUndoToastOpen(false);
    }
    return saved;
  }, [handleSelectProblem, jobId, lastIssueDecision, loadReviewContext, loadWorkflow, mutateWorkflow, workflowIssues]);

  useEffect(() => {
    if (!undoToastOpen) return;
    const timer = window.setTimeout(() => setUndoToastOpen(false), 8000);
    return () => window.clearTimeout(timer);
  }, [undoToastOpen, lastIssueDecision]);

  const handleSaveNote = useCallback(
    (note: string) => {
      if (!noteDialogProblem) {
        return;
      }
      const currentStatus = workflowIssues[noteDialogProblem.id]?.status ?? "pending";
      // 已忽略的问题保留忽略理由，只替换补充意见部分。
      const { ignoreReason } = parseDecisionNote(workflowNotes[noteDialogProblem.id]);
      const nextNote = composeDecisionNote(currentStatus === "no_issue" ? ignoreReason : null, note);
      void mutateWorkflow(noteDialogProblem, currentStatus, nextNote);
      setNoteDialogProblem(null);
    },
    [mutateWorkflow, noteDialogProblem, workflowIssues, workflowNotes],
  );

  const handleReanalyze = useCallback(async (method: ReanalyzeMethodValue, resumeFailedAI = false) => {
    // R6：历史版本只读——必须先显式切回当前版本，才允许触发重分析。
    if (!jobId || isReanalyzing || analysisRevision) {
      return;
    }
    setIsReanalyzing(true);
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/reanalyze`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(resumeFailedAI
          ? { check_method: "inherit", resume_failed_ai: true }
          : buildReanalyzeRequestBody(method)),
      });
      if (response.ok) {
        const payload = (await response.json().catch(() => ({}))) as { inheritance_warnings?: string[] };
        const warnings = Array.isArray(payload.inheritance_warnings) ? payload.inheritance_warnings : [];
        if (warnings.length) alert(`已开始重新分析。\n注意：${warnings.join("；")}`);
        setLastIssueDecision(null);
        invalidateReviewReads(jobId);
        await Promise.all([loadJobDetail(), loadWorkflow()]);
        refreshJobPolling();
      } else {
        const payload = (await response.json().catch(() => ({}))) as { detail?: unknown };
        alert(typeof payload.detail === "string" && payload.detail ? payload.detail : `重新分析未成功（HTTP ${response.status}），请稍后重试。`);
      }
    } catch {
      alert("重新分析请求失败，请检查连接后重试。");
    } finally {
      setIsReanalyzing(false);
      setIsReanalyzeDialogOpen(false);
    }
  }, [analysisRevision, isReanalyzing, jobId, loadJobDetail, loadWorkflow, refreshJobPolling]);

  const handleExport = useCallback(() => {
    if (!jobId || !detail) {
      return;
    }
    window.open(reportDownloadUrl(jobId, "pdf", analysisRevision, undefined, historySessionId), "_blank");
  }, [jobId, detail, analysisRevision, historySessionId]);

  const zipExportUrl = jobId ? reviewedBundleDownloadUrl(jobId, analysisRevision, undefined, historySessionId) : "";
  const [isExportingZip, setIsExportingZip] = useState(false);
  const [completeExportError, setCompleteExportError] = useState<string | null>(null);

  const handleExportZip = useCallback(async () => {
    if (!jobId || !zipExportUrl || isExportingZip) {
      return;
    }
    setIsExportingZip(true);
    setCompleteExportError(null);
    setReviewNotice(null);
    try {
      const safeName = (detail?.organization_name || jobId).replace(/[\\/:*?"<>|\s]+/g, "_");
      const result = await executeZipDownload({
        url: zipExportUrl,
        fallbackFilename: `${safeName}.zip`,
      });
      if (!result.ok) {
        setCompleteExportError(result.message);
        setReviewNotice(result.message);
      }
    } finally {
      setIsExportingZip(false);
    }
  }, [detail?.organization_name, isExportingZip, jobId, zipExportUrl]);

  /**
   * 完成复核：调服务端门禁，只有服务端说通过才算完成。
   *
   * 成功后刷新复核上下文与任务详情：页面必须显示"已完成复核 + 复核人 + 时间"，
   * 而不是跳走——用户需要看到这件事**真的被记下来了**（这正是此前那个假完成
   * 缺的东西）。
   */
  const handleCompleteReview = useCallback(
    async (options?: { willNavigateNext?: boolean }): Promise<boolean> => {
      if (analysisRevision || !workflowReady || reviewBusy || reviewContext.kind !== "available"
          || reviewContext.review.current_analysis.job_uuid !== jobId) return false;
      const result = await submitReviewAction(reviewContext.review.slot_id, "complete", {
        deferWorklistInvalidation: options?.willNavigateNext,
      });
      if (result.ok) {
        setLastIssueDecision(null);
        setUndoToastOpen(false);
        if (!options?.willNavigateNext) {
          await loadReviewContext();
          void loadWorkflow();
        }
        return true;
      }
      return false;
    },
    [analysisRevision, jobId, loadReviewContext, loadWorkflow, reviewBusy, reviewContext, submitReviewAction, workflowReady],
  );

  const handleStartReview = useCallback(async () => {
    if (analysisRevision) return;
    if (reviewContext.kind !== "available" || reviewContext.review.current_analysis.job_uuid !== jobId) return;
    const result = await submitReviewAction(reviewContext.review.slot_id, "start");
    if (result.ok) await Promise.all([loadReviewContext(), loadWorkflow()]);
  }, [analysisRevision, jobId, loadReviewContext, loadWorkflow, reviewContext, submitReviewAction]);

  // 查看检查缺口是只读入口，进入问题工作台时才自动开启复核会话。
  useEffect(() => {
    if (
      analysisRevision || activeTab === "checks" || reviewBusy ||
      loading || !detail || detail.job_id !== jobId ||
      !isUiTaskFinished(normalizeUiTaskStatus(detail.status)) ||
      reviewContext.kind !== "available" ||
      reviewContext.review.current_analysis.job_uuid !== jobId ||
      !canStartReview(reviewContext.review)
    ) {
      return;
    }
    const startKey = `${reviewContext.review.slot_id}:${jobId}`;
    if (autoStartedReviewKeyRef.current === startKey) return;
    autoStartedReviewKeyRef.current = startKey;
    void handleStartReview();
  }, [activeTab, analysisRevision, detail, handleStartReview, jobId, loading, reviewBusy, reviewContext]);

  /** 重新复核：显式 reopen（旧完成记录转失效，另起一条新会话）。 */
  const handleReopenReview = useCallback(async () => {
    if (analysisRevision) return;
    if (reviewContext.kind !== "available") {
      return;
    }
    const result = await submitReviewAction(reviewContext.review.slot_id, "reopen");
    if (result.ok) {
      await loadReviewContext();
      void loadWorkflow();
    }
  }, [analysisRevision, loadReviewContext, loadWorkflow, reviewContext, submitReviewAction]);

  /**
   * 人工补核一条检查义务（WP3-B）。
   *
   * 与复核写动作同一套错误纪律：409 的业务体（并发冲突 / 会话已换 /
   * 复核已完成）逐条展示，网络失败只说"服务暂时不可用"。成功后整段重取
   * 复核上下文——门禁、待办数、别人刚写入的结论都在这一次刷新里收敛。
   *
   * 乐观锁：改写已有结论时必须带上页面上读到的 ``decision_revision``；
   * 带旧版本被拒绝（409 obligation_decision_conflict）就让用户看到
   * "有人先改了"，而不是把别人的结论悄悄冲掉。
   *
   * 补核并入「必须处理」后由问题队列调用：返回是否已保存，队列据此接续下一条。
   */
  const handleObligationDecision = useCallback(
    async (problem: Problem, decision: ObligationDecision, note: string, evidenceReference: string, scopeConfirmed: boolean): Promise<boolean> => {
      if (analysisRevision) return false;
      const item = obligationItems[problem.id];
      if (reviewContext.kind !== "available" || !item) {
        return false;
      }
      const slotId = reviewContext.review.slot_id;
      // 页面必须把自己实际读到的分析代际一并提交；否则重分析后旧页面
      // 仍可能把结论写进新会话。basis 缺失时不发请求，提示刷新。
      const basisToken = String(
        reviewContext.review.current_analysis.analysis_basis_token ?? "",
      ).trim();
      if (!basisToken) {
        setReviewNotice("当前复核分析依据缺失，请刷新页面后再提交。");
        return false;
      }
      setReviewNotice(null);
      try {
        const response = await fetch(
          `/api/reviews/${encodeURIComponent(slotId)}/obligations/${encodeURIComponent(item.obligation_id)}`,
          {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              decision,
              note: note.trim() || undefined,
              evidence_reference: evidenceReference.trim() || undefined,
              scope_confirmed: scopeConfirmed === true,
              job_uuid: jobId,
              analysis_basis_token: basisToken,
              ...(item.decision_revision !== null
                ? { expected_revision: item.decision_revision }
                : {}),
            }),
          },
        );
        if (response.ok) {
          reviewLoadSeqRef.current += 1;
          workflowLoadSeqRef.current += 1;
          invalidateReviewReads(jobId);
          setReviewBlockers(null);
          await Promise.all([loadReviewContext(), loadWorkflow()]);
          setLastSavedAt(new Date());
          return true;
        }
        let body: unknown = null;
        try {
          body = await response.json();
        } catch {
          body = null;
        }
        const parsed = parseReviewErrorDetail(body);
        if (parsed) {
          if (parsed.blockers && parsed.blockers.length > 0) {
            setReviewBlockers(parsed);
          } else {
            // 无 blockers 的 409（并发冲突 / 复核已完成锁定 / 尚未开始复核）：
            // blockers 区不渲染空列表，业务消息必须落到通知条——
            // 否则"点了按钮没反应"，与"409 只显示状态码"同害。
            setReviewNotice(parsed.message);
          }
          // 被拒意味着页面事实可能已过期：静默重取，把面板上的
          // revision / 结论 / 门禁刷成服务端真值。
          await loadReviewContext();
          return false;
        }
        setReviewNotice(
          response.status === 403
            ? "没有权限对这条材料执行该操作。"
            : response.status === 404
              ? "这条检查不在当前复核范围内（可能分析已更新）。"
              : `操作未完成（HTTP ${response.status}）。`,
        );
      } catch {
        setReviewNotice("复核服务暂时不可用，请稍后重试。");
      }
      return false;
    },
    [analysisRevision, jobId, loadReviewContext, loadWorkflow, obligationItems, reviewContext],
  );

  /**
   * 核对未完成页签的分组补核：一次提交同步写入该原文位置关联的全部阻塞义务，
   * 复用与单条补核完全一致的接口、乐观锁与依据纪律。
   */
  const handleUnfinishedGroupDecision = useCallback(
    async (
      items: ObligationReviewItemRecord[],
      decision: ObligationDecision,
      note: string,
      evidenceReference: string,
      scopeConfirmed: boolean,
      decisionScope: string | null = null,
    ): Promise<boolean> => {
      if (analysisRevision) return false;
      if (reviewContext.kind !== "available" || !items.length) return false;
      const slotId = reviewContext.review.slot_id;
      const basisToken = String(reviewContext.review.current_analysis.analysis_basis_token ?? "").trim();
      if (!basisToken) {
        setReviewNotice("当前复核分析依据缺失，请刷新页面后再提交。");
        return false;
      }
      setReviewNotice(null);
      try {
        for (const item of items) {
          const itemEvidence = evidenceReference.trim() || obligationAutoEvidence(item) || undefined;
          const scopedDecision = decisionScope
            ? obligationDecisionForScope(item, decisionScope)
            : { decision: item.decision, revision: item.decision_revision };
          const response = await fetch(
            `/api/reviews/${encodeURIComponent(slotId)}/obligations/${encodeURIComponent(item.obligation_id)}`,
            {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                decision,
                note: note.trim() || undefined,
                evidence_reference: itemEvidence,
                scope_confirmed: scopeConfirmed === true,
                job_uuid: jobId,
                analysis_basis_token: basisToken,
                ...(decisionScope ? { scope_key: decisionScope } : {}),
                ...(scopedDecision.revision !== null ? { expected_revision: scopedDecision.revision } : {}),
              }),
            },
          );
          if (!response.ok) {
            let body: unknown = null;
            try {
              body = await response.json();
            } catch {
              body = null;
            }
            const parsed = parseReviewErrorDetail(body);
            if (parsed) {
              if (parsed.blockers && parsed.blockers.length > 0) setReviewBlockers(parsed);
              else setReviewNotice(parsed.message);
            } else {
              setReviewNotice(
                response.status === 403
                  ? "没有权限对这条材料执行该操作。"
                  : response.status === 404
                    ? "这条检查不在当前复核范围内（可能分析已更新）。"
                    : `操作未完成（HTTP ${response.status}）。`,
              );
            }
            await loadReviewContext();
            return false;
          }
        }
        reviewLoadSeqRef.current += 1;
        workflowLoadSeqRef.current += 1;
        invalidateReviewReads(jobId);
        setReviewBlockers(null);
        await Promise.all([loadReviewContext(), loadWorkflow()]);
        setLastSavedAt(new Date());
        return true;
      } catch {
        setReviewNotice("复核服务暂时不可用，请稍后重试。");
        await loadReviewContext();
        return false;
      }
    },
    [analysisRevision, jobId, loadReviewContext, loadWorkflow, reviewContext],
  );

  /**
   * 漏单位/读数问题的正文校正入口（R4/R5）。
   *
   * 先按唯一问题 ID 选中目标；只有该问题没有唯一绑定时才回退同页候选，
   * 且候选多于一条时必须在面板里由复核人明确选择——不能拿“同页第一条”
   * 代替（上一轮实测：点击第二笔却提交了第一笔的 target_id）。
   * 面板同时确认读数、单位与科目；校正记录进入重分析后才生成新版本。
   */
  const handleConfirmUnit = useCallback(
    async (problem: Problem) => {
      if (!jobId || analysisRevision || confirmUnitBusy) return;
      setConfirmUnitBusy(true);
      try {
        const targets = await fetchJson<{
          analysis_basis_token?: string;
          text_statements?: TextCorrectionTargetRecord[];
        }>(`/api/jobs/${encodeURIComponent(jobId)}/correction-targets`, {});
        const basisToken = String(targets?.analysis_basis_token ?? "").trim();
        const candidates = Array.isArray(targets?.text_statements) ? targets.text_statements : [];
        const selection = selectCorrectionTargets(candidates, {
          id: problem.id,
          page: problem.page,
          ruleId: problem.ruleId,
        });
        if (!basisToken || !selection.pool.length) {
          setReviewNotice("未找到该问题的正文校正目标，请刷新后重试。");
          return;
        }
        setTextCorrectionDialog({
          problem,
          targets: selection.pool,
          initialTargetId: selection.initialTargetId,
          basisToken,
        });
      } catch {
        setReviewNotice("读取正文校正目标失败，请稍后重试。");
      } finally {
        setConfirmUnitBusy(false);
      }
    },
    [analysisRevision, confirmUnitBusy, jobId],
  );

  const submitTextCorrection = useCallback(
    async (submission: TextCorrectionSubmission) => {
      if (!jobId || !textCorrectionDialog) return;
      const target = textCorrectionDialog.targets.find(
        (item) => item.target_id === submission.targetId,
      );
      if (!target) {
        setReviewNotice("校正目标已变化，请刷新后重新选择。");
        return;
      }
      const evidence = Array.isArray(target.evidence) && target.evidence.length
        ? (target.evidence[0] as Record<string, unknown>)
        : null;
      const page = Number(target.page);
      const targetPos = Number(target.pos);
      const location = {
        physical_page: page,
        quote: String(target.span ?? ""),
        // R5：原句页内位置随校正提交，同页同额两笔原句靠它各改各的。
        ...(Number.isFinite(targetPos) && targetPos > 0 ? { pos: Math.round(targetPos) } : {}),
        ...(evidence && Array.isArray(evidence.bbox) ? { bbox: evidence.bbox } : {}),
      };
      const changes: Array<Record<string, unknown>> = [{
        target_type: "text_statement",
        target_id: submission.targetId,
        field: "raw_value",
        value: submission.value,
        location,
      }];
      if (submission.unit) {
        changes.push({
          target_type: "text_statement",
          target_id: submission.targetId,
          field: "unit",
          value: submission.unit,
          location,
        });
      }
      if (submission.subjectCode) {
        changes.push({
          target_type: "text_statement",
          target_id: submission.targetId,
          field: "subject_code",
          value: submission.subjectCode,
          location,
        });
      }
      setConfirmUnitBusy(true);
      try {
        const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/corrections`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            analysis_basis_token: textCorrectionDialog.basisToken,
            reason: submission.note || "按原表与原文核对后确认有效读数、单位与科目",
            changes,
          }),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) {
          const detail = body?.detail;
          setReviewNotice(
            typeof detail === "string" ? detail : detail?.message || "提交正文校正失败，请刷新后重试。",
          );
          return;
        }
        setReviewNotice(
          String(body?.message || "正文金额校正已提交，正在重新分析；完成后会生成新版本。"),
        );
        setTextCorrectionDialog(null);
        window.setTimeout(() => {
          void loadJobDetail({ silent: true });
          void loadReviewContext();
        }, 4000);
      } catch {
        setReviewNotice("提交正文校正失败，请稍后重试。");
      } finally {
        setConfirmUnitBusy(false);
      }
    },
    [jobId, loadJobDetail, loadReviewContext, textCorrectionDialog],
  );

  // 按 5 档严重度 + 页码排序后的全部必查项与页内编号
  const numberedRequired = useMemo(() => {
    const sorted = problems
      .filter(isFormalProblem)
      .sort((a, b) => {
        const rankA = reviewSeverityRank(a.severity, { isManualReviewKind: a.reviewKind === "manual_review" });
        const rankB = reviewSeverityRank(b.severity, { isManualReviewKind: b.reviewKind === "manual_review" });
        if (rankA !== rankB) return rankA - rankB;
        const pageA = typeof a.page === "number" && a.page > 0 ? a.page : 9999;
        const pageB = typeof b.page === "number" && b.page > 0 ? b.page : 9999;
        if (pageA !== pageB) return pageA - pageB;
        return a.id.localeCompare(b.id);
      });
    return sorted.map((problem, index) => ({ problem, num: index + 1 }));
  }, [problems]);

  // 按有效严重度 + 页码排序的大模型复核发现（编号 A1..AM，可确认入账）
  const numberedAiCandidates = useMemo(() => {
    const sorted = problems
      .filter(isAiCandidateProblem)
      .sort((a, b) => {
        const sevA = effectiveDisplaySeverity(a);
        const sevB = effectiveDisplaySeverity(b);
        const rankA = reviewSeverityRank(sevA, { isManualReviewKind: sevA === "manual_review" });
        const rankB = reviewSeverityRank(sevB, { isManualReviewKind: sevB === "manual_review" });
        if (rankA !== rankB) return rankA - rankB;
        const pageA = typeof a.page === "number" && a.page > 0 ? a.page : 9999;
        const pageB = typeof b.page === "number" && b.page > 0 ? b.page : 9999;
        if (pageA !== pageB) return pageA - pageB;
        return a.id.localeCompare(b.id);
      });
    return sorted.map((problem, index) => ({ problem, num: `A${index + 1}` }));
  }, [problems]);

  const pdfPageMarkers: PdfProblemMarker[] = useMemo(
    () =>
      numberedRequired.map(({ problem, num }) => ({
        problem,
        num,
        status: reviewStatusById[problem.id] ?? "pending",
      })),
    [numberedRequired, reviewStatusById],
  );

  /** 当前证据的合计/明细（含支出表当前校验列与根因科目）在原文上一起标出，主框仍是选中的那一处。 */
  const pdfRelatedRefs = useMemo<PdfRelatedRef[]>(() => {
    if (activeTab === "checks") return diagnosticFocus?.refs ?? [];
    if (activeTab !== "issues" || !selectedProblem) return [];
    if (summaryMode && !evidenceByIssue[selectedProblem.id]) return [];
    const rootLinks = findRelatedRootCauseLinks(
      selectedProblem,
      pdfPageMarkers.map(({ problem, num }) => ({ problem, num })),
    );
    return buildPdfCalculationHighlights(selectedProblem, rootLinks);
  }, [activeTab, diagnosticFocus, evidenceByIssue, pdfPageMarkers, selectedProblem, summaryMode]);

  const pdfLocator = useMemo(() => {
    if (activeTab === "checks" && diagnosticFocus?.page) return { label: diagnosticFocus.title, page: diagnosticFocus.page };
    if (activeTab !== "issues" || !selectedProblem || !highlightedProblem?.page) return null;
    const ref = selectedProblem.evidenceRefs?.find((item) => item.key === selectedEvidenceRefKey);
    // 计算明细里的项用解释区同一个名称，便于左右对照。
    const calcRow = buildCalculationGroups(selectedProblem)
      .flatMap((group) => [{ row: group.total, role: "合计" }, ...group.items.map((row) => ({ row, role: "明细" }))])
      .find((item) => item.row.key === selectedEvidenceRefKey);
    const guidance = !calcRow && !ref ? buildPdfCheckGuidance(selectedProblem, highlightedProblem.page) : null;
    const activeNum = pdfPageMarkers.find((m) => m.problem.id === selectedProblem.id)?.num;
    const mappedRole = ref ? evidenceRoleLabel(ref.role) : "";
    const label = calcRow
      ? `${calcRow.role} · ${calcRow.row.label} · ${calcRow.row.valueText} 万元`
      : ref && (ref.role === "parent" || ref.role === "child" || ref.valueText || mappedRole !== ref.role || ref.quoteText)
        ? [mappedRole, ref.valueText ? `${ref.valueText} 万元` : ""].filter(Boolean).join(" · ")
        : guidance
          ?? [
            activeNum ? `第 ${activeNum} 条` : "",
            selectedProblem.title,
            selectedProblem.source === "obligation" ? selectedProblem.check : selectedProblem.ruleId,
          ].filter(Boolean).join(" · ");
    return { label, page: highlightedProblem.page };
  }, [activeTab, diagnosticFocus, selectedProblem, selectedEvidenceRefKey, highlightedProblem, pdfPageMarkers]);

  const confirmedNumbered = useMemo(
    () =>
      [...numberedRequired, ...numberedAiCandidates].filter(({ problem }) => {
        const st = reviewStatusById[problem.id];
        return st === "confirmed" || st === "in_package" || st === "verified_issue";
      }),
    [numberedAiCandidates, numberedRequired, reviewStatusById],
  );

  const pendingNumbered = useMemo(
    () =>
      numberedRequired.filter(({ problem }) => {
        const st = reviewStatusById[problem.id];
        return !["confirmed", "no_issue", "in_package", "verified_ok", "verified_issue", "not_applicable"].includes(st ?? "");
      }),
    [numberedRequired, reviewStatusById],
  );

  // 首次加载或 ?issue= 深链自动选中对应条目（否则首条待判定，或首条问题）并跳到所在页
  useEffect(() => {
    if (loading || !jobId || problems.length === 0) return;
    if (initialSelectDoneRef.current === jobId) return;
    initialSelectDoneRef.current = jobId;
    const requested = initialIssueIdParam ? selectableProblems.find((p) =>
      p.id === initialIssueIdParam || (p.commonSourceDetails?.length && p.memberIssueIds?.includes(initialIssueIdParam))) : null;
    const target =
      requested
      ?? pendingNumbered[0]?.problem
      ?? numberedRequired[0]?.problem
      ?? numberedAiCandidates[0]?.problem
      ?? problems[0]
      ?? null;
    if (target) {
      setSelectedProblemId(target.id);
      const targetPage = resolveProblemTargetPage(target);
      if (targetPage !== null) setCurrentPage(targetPage);
    }
  }, [initialIssueIdParam, jobId, loading, numberedAiCandidates, numberedRequired, pendingNumbered, problems, selectableProblems]);

  const reviewDataForHotkeys = reviewContext.kind === "available" ? reviewContext.review : null;
  const canEditForHotkeys = Boolean(
    !analysisRevision
      && reviewDataForHotkeys?.current_analysis.job_uuid === jobId
      && workflowReady
      && canDecideObligations(reviewDataForHotkeys),
  );
  const hotkeyNavigationOrder = useMemo(() => {
    const base = [
      ...numberedRequired.map((entry) => entry.problem),
      ...numberedAiCandidates.map((entry) => entry.problem),
    ];
    if (selectedProblem && !canReviewProblem(selectedProblem)) {
      return [...base, selectedProblem];
    }
    return base;
  }, [numberedAiCandidates, numberedRequired, selectedProblem]);

  useReviewHotkeys({
    enabled: Boolean(jobId && !loading && detail && activeTab === "issues"),
    modalOpen: Boolean(
      completeModalOpen
        || shortcutModalOpen
        || issuesChildModalOpen
        || noteDialogProblem
        || textCorrectionDialog
        || isReanalyzeDialogOpen
        || infoPanel
        || moreMenuOpen,
    ),
    onCloseModal: () => {
      if (shortcutModalOpen) setShortcutModalOpen(false);
      else if (completeModalOpen) setCompleteModalOpen(false);
      else if (noteDialogProblem) setNoteDialogProblem(null);
      else if (textCorrectionDialog && !confirmUnitBusy) setTextCorrectionDialog(null);
      else if (isReanalyzeDialogOpen && !isReanalyzing) setIsReanalyzeDialogOpen(false);
      else if (infoPanel) setInfoPanel(false);
      else if (moreMenuOpen) setMoreMenuOpen(false);
    },
    onNextIssue: () => {
      if (!hotkeyNavigationOrder.length) return;
      const idx = selectedProblemId ? hotkeyNavigationOrder.findIndex((p) => p.id === selectedProblemId) : -1;
      const next = hotkeyNavigationOrder[Math.min(hotkeyNavigationOrder.length - 1, idx + 1)];
      if (next) handleSelectProblem(next.id);
    },
    onPrevIssue: () => {
      if (!hotkeyNavigationOrder.length) return;
      const idx = selectedProblemId ? hotkeyNavigationOrder.findIndex((p) => p.id === selectedProblemId) : 0;
      const next = hotkeyNavigationOrder[Math.max(0, idx - 1)];
      if (next) handleSelectProblem(next.id);
    },
    onConfirm: () => {
      if (!canEditForHotkeys || !selectedProblem || !canReviewProblem(selectedProblem)) return;
      const st = reviewStatusById[selectedProblem.id];
      if (["confirmed", "no_issue", "in_package", "verified_ok", "verified_issue", "not_applicable"].includes(st ?? "")) return;
      setConfirmHotkeyNonce((prev) => prev + 1);
    },
    onIgnore: () => {
      if (!canEditForHotkeys || !selectedProblem || !canReviewProblem(selectedProblem)) return;
      const st = reviewStatusById[selectedProblem.id];
      if (["confirmed", "no_issue", "in_package", "verified_ok", "verified_issue", "not_applicable"].includes(st ?? "")) return;
      setIgnoreHotkeyNonce((prev) => prev + 1);
    },
    onNote: () => {
      if (!canEditForHotkeys || !selectedProblem) return;
      setNoteDialogProblem(selectedProblem);
    },
    onUndo: () => {
      if (!canEditForHotkeys || !lastIssueDecision) return;
      void handleUndoIssueDecision();
    },
    onNextDocument: sequenceInfo.nextItem?.job_id
      ? () => router.push(reviewDetailPath(sequenceInfo.nextItem!.job_id!, returnTo) as Route)
      : undefined,
    onPrevDocument: sequenceInfo.prevItem?.job_id
      ? () => router.push(reviewDetailPath(sequenceInfo.prevItem!.job_id!, returnTo) as Route)
      : undefined,
    onToggleHelp: () => setShortcutModalOpen((prev) => !prev),
  });

  const requiredPendingBeforeReturn = statusCounts.pending + statusCounts.needsReview;
  const reviewDataBeforeReturn = reviewContext.kind === "available" ? reviewContext.review : null;
  const completeButtonBeforeReturn = resolveCompleteButtonState(reviewDataBeforeReturn, statusCounts.pending);
  const readyForAutoCompleteModal = Boolean(
    !loading
      && detail
      && isUiTaskFinished(normalizeUiTaskStatus(detail.status))
      && !analysisRevision
      && !reviewBusy
      && submittingIssueId === null
      && reviewDataBeforeReturn?.current_analysis.job_uuid === jobId
      && !completeButtonBeforeReturn.completed
      && reviewDataBeforeReturn?.completion_gate?.can_complete === true
      && workflowReady
      && requiredPendingBeforeReturn === 0
      && !issuesChildModalOpen
      && activeTab === "issues",
  );

  useEffect(() => {
    if (!pendingAutoCompletePromptRef.current) return;
    if (requiredPendingBeforeReturn > 0 || completeButtonBeforeReturn.completed) {
      pendingAutoCompletePromptRef.current = false;
      return;
    }
    if (readyForAutoCompleteModal) {
      pendingAutoCompletePromptRef.current = false;
      setCompleteModalOpen(true);
    }
  }, [completeButtonBeforeReturn.completed, readyForAutoCompleteModal, requiredPendingBeforeReturn]);

  if (!jobId) {
    return (
      <div className="flex h-full flex-col items-center justify-center p-8 text-center" data-testid="gbc-review-no-job">
        <p className="text-sm text-slate-500">请从处理队列或任务历史选择一份材料进入审核工作台。</p>
        <Link href={"/queue" as Route} className="mt-3 text-sm font-medium text-primary-600 hover:text-primary-700">
          前往处理队列
        </Link>
      </div>
    );
  }

  if (loading) {
    return (
      <ReviewStateFrame>
        <div className="flex h-full items-center justify-center" data-testid="gbc-review-loading">
          <span className="text-sm text-slate-500">正在加载任务详情…</span>
        </div>
      </ReviewStateFrame>
    );
  }

  if (!detail) {
    return (
      <ReviewStateFrame>
        <div className="flex h-full flex-col items-center justify-center gap-3" data-testid="gbc-review-not-found">
          <span className="text-sm text-slate-500">{detailError ?? "未找到对应任务。"}</span>
          <Button size="sm" variant="secondary" onClick={() => void loadJobDetail()}>重新加载</Button>
        </div>
      </ReviewStateFrame>
    );
  }

  // 修复 B：未分析完成的任务（queued/processing）没有可复核内容。列表入口已对
  // 这类任务禁用，这里兜底处理直接手敲 URL 进入的情况——给出明确提示与返回
  // 路径，不渲染空的三栏（那是另一种形式的"白屏"）。
  if (!isUiTaskFinished(normalizeUiTaskStatus(detail.status))) {
    return (
      <ReviewStateFrame>
      <div
        className="flex h-full flex-col items-center justify-center gap-2 p-8 text-center"
        data-testid="gbc-review-not-ready"
      >
        <p className="text-sm font-medium text-slate-700">
          {normalizeUiTaskStatus(detail.status) === "pending_analysis"
            ? "该任务尚未开始分析，暂无审核内容。"
            : "该任务尚未分析完成，暂无审核内容。"}
        </p>
        <p className="text-xs text-slate-500">
          {normalizeUiTaskStatus(detail.status) === "pending_analysis"
            ? "请在处理队列对该任务点击「开始分析」；分析结束后可进入审核工作台。"
            : "请等待分析结束后再进入审核工作台；可在处理队列查看实时进度。"}
        </p>
        <Link href={"/queue" as Route} className="mt-2 text-sm font-medium text-primary-600 hover:text-primary-700">
          前往处理队列
        </Link>
        <AnalysisCheckProgress value={detail.check_progress} />
      </div>
      </ReviewStateFrame>
    );
  }

  const headerBadge = resolveWorkbenchHeaderBadge(detail);
  const filename = String(detail.filename ?? jobId);
  const reportId = String(detail.structured_report_id ?? "").trim();

  const reviewData = reviewContext.kind === "available" ? reviewContext.review : null;
  const currentReviewJob = reviewData?.current_analysis.job_uuid === jobId;
  const canEditReview = workflowReady && currentReviewJob && canDecideObligations(reviewData);
  const showStartReview = currentReviewJob && canStartReview(reviewData);
  const reviewBadge = resolveReviewBadge(reviewData);
  const completedSummary = describeCompletedReview(latestCompletedSession(reviewData));
  const invalidated = latestInvalidatedSession(reviewData);
  const completeButton = resolveCompleteButtonState(reviewData, statusCounts.pending);
  /**
   * 复核门禁仅针对“系统检出的正式问题”；未能自动核对条目已移入参考区。
   */
  const pendingObligations = currentReviewJob ? pendingObligationCount(reviewData) : null;
  const pendingManualCheckCount = pendingManualCheckGroups.length > 0
    ? pendingManualCheckGroups.length
    : Math.max(0, pendingObligations ?? 0);
  const requiredTotal = countFormalProblems(problems);
  const progressCounts: ReviewProgressCounts = {
    requiredTotal,
    ...statusCounts,
    obligationTotal: pendingObligations,
    obligationPending: pendingObligations,
    coverageState: typeof processingSummary?.coverage_state === "string"
      ? String(processingSummary.coverage_state) : null,
    technicalDiagnosticTotal: typeof processingSummary?.technical_diagnostic_total === "number"
      ? Number(processingSummary.technical_diagnostic_total) : null,
    materialDefectBlockedTotal: typeof processingSummary?.material_defect_blocked_total === "number"
      ? Number(processingSummary.material_defect_blocked_total) : null,
    checkComplete: typeof processingSummary?.check_complete === "boolean"
      ? Boolean(processingSummary.check_complete) : null,
  };
  const requiredPending = statusCounts.pending + statusCounts.needsReview;
  const referenceCount = reviewProblems.filter((problem) => !canReviewProblem(problem)).length;
  const blockerLines = describeBlockers(reviewBlockers?.blockers ?? []);
  /**
   * 服务端算出的门禁阻塞：每一条原因都必须常驻可见，而不是等用户点了按钮才出现
   * （按钮 disabled 时用户根本点不下去，§七十九；版本已换这类事实过期是打开页面
   * 就该知道的事）。但同一件事只说一次：
   * - 还有几项问题/补核待处理 → 页签上的条数；
   * - 尚未开始复核 → 「开始复核」按钮与操作栏提示；
   * - 其余原因（身份未确认、口径冲突、版本已换、覆盖不可用……）→ 状态条常驻。
   * 完整清单在「完成条件」说明里，并作为完成按钮的悬停提示。
   */
  const gateBlockers = reviewData?.completion_gate?.blockers ?? [];
  const gateBlockerLines = describeBlockers(gateBlockers);
  const nonObligationGateBlockerLines = describeBlockers(
    gateBlockers.filter((item) => String(item?.code ?? "") !== "blocking_obligations"),
  );
  const hasBlockingObligationGate = gateBlockers.some(
    (item) => String(item?.code ?? "") === "blocking_obligations",
  );
  const extraGateBlockerLines = describeBlockers(gateBlockers.filter((item) => !COUNTED_BLOCKER_CODES.has(String(item?.code ?? ""))));
  const canComplete = workflowReady && (completeButton.completed || reviewData?.completion_gate?.can_complete === true);
  const visibleBlockerLines = showAllBlockers ? blockerLines : blockerLines.slice(0, COLLAPSED_BLOCKER_COUNT);
  const hiddenBlockerCount = blockerLines.length - visibleBlockerLines.length;
  const startLabel = invalidated ? "重新开始复核" : "开始复核";
  const showInvalidatedNotice = Boolean(invalidated && !completedSummary && !canEditReview);
  // 不能提交判定时，在本该放操作按钮的位置说明原因与下一步；只说一次。
  const readOnlyHint = reviewData && !canEditReview
    ? completeButton.completed ? { text: "复核已完成，判定已锁定；如需修改请点击上方「重新复核」。", invalidatedReason: null, completed: true }
      : !currentReviewJob ? { text: "当前查看的是历史分析，仅供查看。请从复核清单选择当前材料。", invalidatedReason: null }
        : !reviewData.current_analysis.completed ? { text: "当前版本尚未产出可复核的分析结果，请在处理队列检查进度。", invalidatedReason: null }
          : showInvalidatedNotice && invalidated ? {
            text: `点击上方「${startLabel}」后可重新提交判定。`,
            invalidatedReason: invalidationReasonLabel(invalidated.invalidated_reason) || "复核依据已变化，需要重新复核",
          } : { text: `当前为预览：点击上方「${startLabel}」后可确认或忽略问题。`, invalidatedReason: null }
    : null;
  const savedAtText = lastSavedAt ? `自动保存于 ${formatSavedAtTime(lastSavedAt)}` : null;
  const activeMoreTab = MORE_TABS.find((tab) => tab.id === activeTab) ?? null;
  const openTab = (tab: RightTabId) => {
    setActiveTab(tab);
    setInfoPanel(false);
    setMoreMenuOpen(false);
  };
  const openChecks = (groupId: string | null = null) => {
    setInitialGroupId(groupId);
    setDiagnosticFocus(null);
    openTab("checks");
  };
  const openIssueQueue = (queue: ReviewQueue, source?: SourceView) => {
    setIssueSourceRequest((previous) => ({
      value: source ?? "all",
      queue,
      nonce: (previous?.nonce ?? 0) + 1,
    }));
    openTab("issues");
  };
  // 文种标签必须跟随材料主体层级：单位材料显示“单位决算/单位预算”，
  // 不能因为后端 doc_type 统一叫 dept_final/dept_budget 就一律写成“部门”。
  const reportKindLabel =
    detail.report_kind === "budget" || detail.report_kind === "final"
      ? resolveReportLabel(detail.report_kind, inferReportSubjectType(detail))
      : null;
  const orgTitle = detail.organization_name?.trim()
    ? [
        detail.organization_name.trim(),
        detail.fiscal_year ? `${detail.fiscal_year}年` : null,
        reportKindLabel,
      ]
        .filter(Boolean)
        .join(" · ")
    : filename;
  const decidedRequiredCount = statusCounts.confirmed + statusCounts.ignored + statusCounts.inPackage;
  const progressPct = requiredTotal > 0 ? Math.min(100, Math.round((decidedRequiredCount / requiredTotal) * 100)) : 100;
  const documentSharePct = Math.round(((containerWidth - effectiveRightWidth - 6) / Math.max(1, containerWidth)) * 100);
  const canClickCompleteModal =
    !analysisRevision
    && !reviewBusy
    && submittingIssueId === null
    && currentReviewJob
    && workflowReady
    && reviewContext.kind === "available";
  const nextMaterial = sequenceInfo.nextItem;
  const undoLabel = lastIssueDecision
    ? lastIssueDecision.batchId
      ? `已将 ${lastIssueDecision.batchCount ?? 1} 条同类问题判为误报`
      : lastIssueDecision.status === "confirmed"
        ? `已确认：${lastIssueDecision.problem.title}`
        : lastIssueDecision.status === "no_issue"
          ? `已忽略：${lastIssueDecision.problem.title}`
          : `已恢复待判定：${lastIssueDecision.problem.title}`
    : "";

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden bg-white" data-testid="gbc-review-workbench-page">
      {/* 1. 单行全宽顶栏（48px，对齐 Plan A Demo .wb-top） */}
      <header className="flex h-12 shrink-0 items-center gap-2 border-b border-border bg-white px-3">
        {embeddedTopbar ? (
          <button
            type="button"
            onClick={embeddedTopbar.onToggleSidebar}
            aria-label={embeddedTopbar.sidebarCollapsed ? "展开导航" : "收起导航"}
            aria-expanded={!embeddedTopbar.sidebarCollapsed}
            data-testid="gbc-workspace-sidebar-toggle"
            className="shrink-0 rounded-md p-1.5 text-slate-500 hover:bg-surface-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
          >
            {embeddedTopbar.sidebarCollapsed ? <PanelLeftOpen className="h-4 w-4" /> : <PanelLeftClose className="h-4 w-4" />}
          </button>
        ) : null}

        <button
          type="button"
          onClick={() => router.push(returnTo as Route)}
          data-testid="gbc-review-back-button"
          className="inline-flex shrink-0 items-center gap-1 rounded-md border border-border bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-surface-100"
        >
          <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
          清单
        </button>

        <span
          className="min-w-0 truncate text-sm font-semibold text-slate-900"
          title={filename}
          data-testid="gbc-review-filename"
        >
          {orgTitle}
        </span>

        <ReviewDetailNavigation
          jobId={jobId}
          returnTo={returnTo}
          onSequenceResolved={setSequenceInfo}
        />

        {reviewBadge ? (
          <span className="shrink-0" data-testid="gbc-review-lifecycle-badge">
            <Badge tone={reviewBadge.tone}>{reviewBadge.label}</Badge>
          </span>
        ) : (
          <span className="shrink-0">
            <Badge tone={headerBadge.tone}>{headerBadge.label}</Badge>
          </span>
        )}

        <div className="ml-auto flex shrink-0 items-center gap-2">
          {/* 进度条按钮：点击可打开「检查与复核状态」 */}
          <button
            type="button"
            onClick={() => {
              setInfoPanelSection(null);
              setInfoPanel((value) => !value);
            }}
            aria-expanded={infoPanel}
            data-testid="gbc-review-state-progress"
            className="hidden items-center gap-2 rounded-md px-2 py-1 text-xs text-slate-600 hover:bg-surface-100 sm:inline-flex"
            title="点击查看检查与复核详情"
          >
            <span className="whitespace-nowrap tabular-nums font-medium">
              已判定 {decidedRequiredCount} / {requiredTotal}
            </span>
            <span className="h-2 w-24 overflow-hidden rounded bg-surface-100">
              <i className="block h-full bg-primary-500 transition-all duration-300" style={{ width: `${progressPct}%` }} />
            </span>
          </button>

          {showStartReview ? (
            <Button
              size="sm"
              variant="primary"
              onClick={() => void handleStartReview()}
              disabled={reviewBusy || Boolean(analysisRevision)}
              data-testid="gbc-review-start"
            >
              {reviewBusy ? "提交中…" : analysisRevision ? "历史版本只读" : startLabel}
            </Button>
          ) : (
            <button
              type="button"
              onClick={() => {
                if (completeButton.completed) {
                  void handleReopenReview();
                } else {
                  setCompleteModalOpen(true);
                }
              }}
              disabled={!canClickCompleteModal}
              data-testid="gbc-review-complete"
              title={
                reviewContext.kind !== "available"
                  ? REVIEW_CONTEXT_UNAVAILABLE_MESSAGE
                  : completeButton.hint || (gateBlockerLines.length > 0 ? gateBlockerLines.join("；") : undefined)
              }
              className={`inline-flex items-center gap-1 whitespace-nowrap rounded-md border px-3 py-1.5 text-xs font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-45 ${
                completeButton.completed
                  ? "border-border bg-white text-slate-700 hover:bg-surface-100"
                  : canComplete
                    ? "gbc-complete-ready border-primary-600 bg-primary-600 text-white hover:bg-primary-700"
                    : "border-border bg-white text-slate-700 hover:bg-surface-100"
              }`}
            >
              {formatCompleteButtonLabel({
                reviewBusy,
                completed: completeButton.completed,
                requiredPending,
                manualCheckPending: pendingManualCheckCount,
              })}
            </button>
          )}

          {/* 原文优先 | 均衡 | 详情优先 预设切换 */}
          <div className="hidden items-center gap-0.5 rounded-md bg-surface-100 p-0.5 text-xs md:inline-flex" role="group" aria-label="双栏宽度预设">
            {(["pdf", "balanced", "detail"] as LayoutPreset[]).map((presetKey) => {
              const isSelected = customRightWidth === null && layoutPreset === presetKey;
              return (
                <button
                  key={presetKey}
                  type="button"
                  onClick={() => applyPreset(presetKey)}
                  aria-pressed={isSelected}
                  data-testid={presetKey === "detail" ? "gbc-review-focus-toggle" : `gbc-review-preset-${presetKey}`}
                  className={`rounded px-2 py-1 text-xs transition-colors ${
                    isSelected ? "bg-white font-semibold text-primary-700 shadow-sm" : "text-slate-600 hover:text-slate-900"
                  }`}
                >
                  {PRESET_SPECS[presetKey].label}
                </button>
              );
            })}
            {customRightWidth !== null ? (
              <span
                data-testid="gbc-review-preset-custom"
                className="rounded bg-white px-2 py-1 text-xs font-semibold text-primary-700 shadow-sm"
              >
                自定义
              </span>
            ) : null}
          </div>

          {/* 更多菜单 */}
          <div className="relative">
            <button
              type="button"
              onClick={() => setMoreMenuOpen((value) => !value)}
              aria-expanded={moreMenuOpen}
              aria-haspopup="menu"
              data-testid="gbc-review-tab-more"
              className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1.5 text-xs font-medium transition-colors ${
                activeMoreTab !== null
                  ? "border-primary-300 bg-primary-50 text-primary-700"
                  : "border-border bg-white text-slate-700 hover:bg-surface-100"
              }`}
            >
              更多{activeMoreTab ? ` · ${activeMoreTab.label}` : ""}
              <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
            {moreMenuOpen ? (
              <>
                <button type="button" aria-label="关闭菜单" className="fixed inset-0 z-40 cursor-default" onClick={() => setMoreMenuOpen(false)} />
                <div role="menu" className="absolute right-0 top-full z-50 mt-1 w-56 rounded-md border border-border bg-white py-1 shadow-float">
                  <button
                    type="button"
                    role="menuitem"
                    data-testid="gbc-review-menu-status"
                    onClick={() => {
                      setMoreMenuOpen(false);
                      setInfoPanelSection(null);
                      setInfoPanel(true);
                    }}
                    className="block w-full px-3 py-2 text-left text-xs text-slate-700 hover:bg-surface-100"
                  >
                    检查与复核状态
                  </button>
                  {MORE_TABS.map((tab) => (
                    <button
                      key={tab.id}
                      type="button"
                      role="menuitem"
                      onClick={() => openTab(tab.id)}
                      data-testid={`gbc-review-tab-${tab.id}`}
                      aria-current={activeTab === tab.id ? "true" : undefined}
                      className={`block w-full px-3 py-2 text-left text-xs hover:bg-surface-100 ${
                        activeTab === tab.id ? "font-semibold text-primary-700" : "text-slate-700"
                      }`}
                    >
                      {tab.label}
                    </button>
                  ))}
                  {unfinishedChecks.length > 0 || pendingManualCheckCount > 0 || activeTab === "checks" ? (
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => openChecks(pendingManualCheckGroups[0]?.id ?? null)}
                      data-testid="gbc-review-tab-checks"
                      className={`block w-full px-3 py-2 text-left text-xs hover:bg-surface-100 ${
                        activeTab === "checks"
                          ? "font-semibold text-primary-700"
                          : pendingManualCheckCount > 0
                            ? "font-semibold text-warning-800"
                            : "text-slate-700"
                      }`}
                    >
                      核对未完成（{unfinishedTabBadge.count}）
                    </button>
                  ) : null}
                  <div className="mt-1 border-t border-border pt-1">
                    {completeButton.completed ? (
                      <button
                        type="button"
                        role="menuitem"
                        disabled={isExportingZip}
                        onClick={() => {
                          setMoreMenuOpen(false);
                          void handleExportZip();
                        }}
                        data-testid="gbc-review-export-zip"
                        className="block w-full px-3 py-2 text-left text-xs font-medium text-primary-800 hover:bg-primary-50 disabled:cursor-not-allowed disabled:opacity-60"
                      >
                        {isExportingZip ? "正在打包导出…" : REVIEWED_BUNDLE_COPY.bundleMenuLabel}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMoreMenuOpen(false);
                        handleExport();
                      }}
                      data-testid="gbc-review-export"
                      className="block w-full px-3 py-2 text-left text-xs text-slate-700 hover:bg-surface-100"
                    >
                      {completeButton.completed ? "导出系统留档报告" : "导出报告"}
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMoreMenuOpen(false);
                        setIsReanalyzeDialogOpen(true);
                      }}
                      disabled={isReanalyzing || submittingIssueId !== null || Boolean(analysisRevision)}
                      data-testid="gbc-review-reanalyze"
                      className="block w-full px-3 py-2 text-left text-xs text-slate-700 hover:bg-surface-100 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      {isReanalyzing ? "重新分析中…" : analysisRevision ? "重新分析（历史版本只读）" : "重新分析"}
                    </button>
                    {sourceFindings?.aiCoverage?.can_resume_failed_ai === true && !analysisRevision ? (
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => {
                          setMoreMenuOpen(false);
                          void handleReanalyze({ checkMethod: "inherit", aiProfileId: "" }, true);
                        }}
                        disabled={isReanalyzing || submittingIssueId !== null}
                        data-testid="gbc-review-resume-failed-ai"
                        className="block w-full px-3 py-2 text-left text-xs text-slate-700 hover:bg-surface-100 disabled:opacity-50"
                      >
                        仅续跑未完成的 AI 专业
                      </button>
                    ) : null}
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMoreMenuOpen(false);
                        setShortcutModalOpen(true);
                      }}
                      data-testid="gbc-review-shortcuts-btn"
                      className="block w-full px-3 py-2 text-left text-xs text-slate-700 hover:bg-surface-100"
                    >
                      快捷键说明（?）
                    </button>
                  </div>
                  <div className="mt-1 border-t border-border px-3 pb-1 pt-2 text-[11px] text-slate-400" data-testid="gbc-review-header-meta">
                    <span className="mb-1 block" data-testid="gbc-review-analysis-status">分析状态：{headerBadge.label}</span>
                    {reportId ? `报告 ${reportId} · ` : ""}
                    {totalPages !== null ? `${totalPages} 页` : "页数未知"}
                    <Link href={"/reports" as Route} className="mt-1 block text-primary-700 hover:underline" data-testid="gbc-review-department-reports">
                      按部门 / 年度查看报告
                    </Link>
                  </div>
                </div>
              </>
            ) : null}
          </div>
        </div>
      </header>

      {/* 仅在异常或重要生命周期提示时出现的单行提示条 */}
      {analysisRevision ? (
        <div className="shrink-0 border-b border-info-200 bg-info-50 px-3 py-1.5 text-xs text-info-700" data-testid="gbc-review-history-banner">
          当前查看历史分析版本 <code className="font-mono">{analysisRevision}</code>：仅供回看当时的报告与核对记录；复核表态与完成操作已停用。
        </div>
      ) : null}
      {reviewNotice ? (
        <div
          role="alert"
          className="flex shrink-0 items-center justify-between gap-2 border-b border-danger-200 bg-danger-50 px-3 py-1.5 text-xs text-danger-700"
          data-testid="gbc-review-action-notice"
        >
          <span>{reviewNotice}</span>
          <button
            type="button"
            onClick={() => setReviewNotice(null)}
            aria-label="关闭提示"
            data-testid="gbc-review-action-notice-close"
            className="shrink-0 rounded px-1.5 py-0.5 text-danger-700 hover:bg-danger-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger-400"
          >
            ×
          </button>
        </div>
      ) : null}
      {completedSummary || reviewContext.kind === "unavailable" || extraGateBlockerLines.length > 0 || blockerLines.length > 0 || showInvalidatedNotice ? (
        <div
          className={`flex shrink-0 flex-wrap items-baseline gap-x-4 gap-y-0.5 border-b px-3 py-1.5 text-xs ${
            blockerLines.length > 0 || extraGateBlockerLines.length > 0 || showInvalidatedNotice
              ? "border-warning-200 bg-warning-50"
              : "border-border bg-surface-50"
          }`}
          data-testid="gbc-review-status-strip"
        >
          {completedSummary ? <span className="text-success-700" data-testid="gbc-review-completed-summary">已完成复核：{completedSummary}</span> : null}
          {completeButton.completed && completedSummary ? (
            <span className="ml-auto flex flex-wrap items-center gap-2" data-testid="gbc-workbench-export-actions">
              <button
                type="button"
                disabled={isExportingZip}
                onClick={() => void handleExportZip()}
                title={REVIEWED_BUNDLE_COPY.bundleContentsHint}
                data-testid="gbc-workbench-export-zip"
                className="inline-flex items-center rounded border border-primary-300 bg-white px-2 py-0.5 text-[11px] font-medium text-primary-800 hover:bg-primary-50 disabled:cursor-not-allowed disabled:opacity-60"
              >
                {isExportingZip ? "正在打包导出…" : REVIEWED_BUNDLE_COPY.bundleButtonLabel}
              </button>
            </span>
          ) : null}
          {showInvalidatedNotice && invalidated ? (
            <span className="font-medium text-warning-800" data-testid="gbc-review-status-strip-invalidated">
              {invalidationReasonLabel(invalidated.invalidated_reason) || "复核依据已变化，需要重新复核"}
            </span>
          ) : null}
          {reviewContext.kind === "unavailable" ? (
            <span className="text-warning-700" data-testid="gbc-review-context-unavailable">{reviewContext.message}</span>
          ) : null}
          {extraGateBlockerLines.length > 0 ? (
            <span className="text-warning-800" data-testid="gbc-review-gate-blockers-extra">
              <span className="font-medium">完成前还需：</span>{extraGateBlockerLines.join("；")}
            </span>
          ) : null}
          {visibleBlockerLines.length > 0 ? (
            <span className="text-danger-700" data-testid="gbc-review-complete-blockers">
              <span className="font-medium">当前无法完成复核：</span>
              {visibleBlockerLines.map((line, index) => (
                <Fragment key={line}>
                  {index > 0 ? "；" : null}
                  <span data-testid="gbc-review-complete-blocker-item">{line}</span>
                </Fragment>
              ))}
            </span>
          ) : null}
          {blockerLines.length > COLLAPSED_BLOCKER_COUNT ? (
            <button
              type="button"
              onClick={() => setShowAllBlockers((value) => !value)}
              aria-expanded={showAllBlockers}
              data-testid="gbc-review-toggle-blockers"
              className="text-primary-700 hover:underline"
            >
              {showAllBlockers ? "收起" : `另有 ${hiddenBlockerCount} 项，展开`}
            </button>
          ) : null}
        </div>
      ) : null}

      {/* 2. 主体两栏工作区（左 PDF 原文 | 6px 可拖分隔线 | 右手风琴清单） */}
      <div
        ref={splitPaneRef}
        className="grid min-h-0 min-w-0 flex-1 overflow-hidden"
        style={{ gridTemplateColumns: `minmax(0, 1fr) 6px ${effectiveRightWidth}px` }}
        data-testid="gbc-review-split-pane"
        data-focus-mode={layoutPreset === "detail" ? "true" : "false"}
      >
        <div className="flex min-h-0 min-w-0 overflow-hidden bg-surface-200" data-testid="gbc-review-document-pane">
          {showThumbnails ? (
            <div className="w-40 shrink-0 overflow-hidden border-r border-border bg-white">
              <ThumbnailRail jobId={jobId} totalPages={totalPages} currentPage={currentPage} onSelectPage={setCurrentPage} />
            </div>
          ) : null}
          <div className="min-h-0 min-w-0 flex-1">
            <PdfViewerPane
              jobId={jobId}
              totalPages={totalPages}
              currentPage={currentPage}
              onPageChange={(page) => setCurrentPage(Math.max(1, page))}
              highlightedProblem={pdfHighlight}
              relatedRefs={pdfRelatedRefs}
              locator={pdfLocator}
              focusSeq={activeTab === "checks" ? diagnosticFocus?.locateSeq : undefined}
              pageMarkers={activeTab === "issues" ? pdfPageMarkers : []}
              onSelectProblem={(pid) => {
                setActiveTab("issues");
                handleSelectProblem(pid);
              }}
              activeEvidenceRefKey={selectedEvidenceRefKey}
              evidenceFlashSeq={evidenceFlashSeq}
              regionPick={regionRequest ? { active: true, label: regionRequest.label } : null}
              onRegionPicked={(region) => {
                setPickedRegion(region);
                setRegionRequest(null);
                setCurrentPage(region.physical_page);
              }}
              onRegionPickCancel={() => setRegionRequest(null)}
              leadingControls={
                <button
                  type="button"
                  onClick={() => setShowThumbnails((value) => !value)}
                  aria-expanded={showThumbnails}
                  aria-label={showThumbnails ? "收起缩略图" : "展开缩略图"}
                  data-testid="gbc-review-toggle-thumbnails"
                  className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-slate-600 hover:bg-surface-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-400"
                >
                  <PanelsTopLeft className="h-3.5 w-3.5" aria-hidden="true" />
                  <span className="hidden sm:inline">缩略图</span>
                </button>
              }
            />
          </div>
        </div>

        <div
          role="separator"
          tabIndex={0}
          aria-label="调整原文与问题栏宽度（双击恢复均衡）"
          aria-orientation="vertical"
          aria-valuemin={35}
          aria-valuemax={65}
          aria-valuenow={documentSharePct}
          data-testid="gbc-review-resize-handle"
          className="flex touch-none cursor-col-resize items-center justify-center bg-surface-100 transition-colors hover:bg-primary-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-primary-400"
          onDoubleClick={() => applyPreset("balanced")}
          onPointerDown={(event) => {
            event.currentTarget.setPointerCapture(event.pointerId);
            event.preventDefault();
          }}
          onPointerMove={(event) => {
            if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
            const bounds = splitPaneRef.current?.getBoundingClientRect();
            if (!bounds || bounds.width <= 0) return;
            const nextRight = clampRightWidth(bounds.width, bounds.right - event.clientX);
            setCustomRightWidth(nextRight);
          }}
          onPointerUp={(event) => {
            if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
            event.currentTarget.releasePointerCapture(event.pointerId);
            if (customRightWidth !== null) {
              persistPreference(RIGHT_WIDTH_KEY, String(customRightWidth));
            }
          }}
          onKeyDown={(event) => {
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight" && event.key !== "Home") return;
            event.preventDefault();
            if (event.key === "Home") {
              applyPreset("balanced");
              return;
            }
            const next = clampRightWidth(containerWidth, effectiveRightWidth + (event.key === "ArrowLeft" ? 24 : -24));
            setCustomRightWidth(next);
            persistPreference(RIGHT_WIDTH_KEY, String(next));
          }}
        >
          <span className="h-8 w-0.5 rounded bg-slate-300" />
        </div>

        <div className="relative flex min-h-0 min-w-0 flex-col overflow-hidden border-l border-border bg-surface-50" data-testid="gbc-review-problems-pane">
          {contextError ? (
            <div role="alert" className="px-3 py-2 text-xs text-warning-800">
              复核状态：{contextError} <button className="underline" onClick={() => void loadReviewContext()}>重试</button>
            </div>
          ) : null}
          {workflowError ? (
            <div role="alert" className="px-3 py-2 text-xs text-warning-800">
              问题决定：{workflowError} <button className="underline" onClick={() => void loadWorkflow()}>重试</button>
            </div>
          ) : null}
          {(activeTab === "issues" || activeTab === "checks") && (pendingManualCheckCount > 0 || activeTab === "checks") ? (
            <div
              className="flex min-h-[41px] shrink-0 items-center gap-1 border-b border-border bg-white px-3 py-1.5 text-xs"
              role="tablist"
              aria-label="复核工作视图"
              data-testid="gbc-review-right-tabs"
            >
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "issues"}
                onClick={() => openTab("issues")}
                data-testid="gbc-review-tab-issues"
                className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 transition-colors ${
                  activeTab === "issues"
                    ? "bg-primary-50 font-semibold text-primary-700"
                    : "text-slate-600 hover:bg-surface-100 hover:text-slate-900"
                }`}
              >
                <span>问题清单</span>
                <span className="rounded bg-surface-100 px-1.5 py-0.5 text-[11px] tabular-nums text-slate-600">
                  {requiredPending > 0 ? `待判 ${requiredPending}` : `${requiredTotal} 已判`}
                </span>
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "checks"}
                onClick={() => openChecks(pendingManualCheckGroups[0]?.id ?? null)}
                data-testid="gbc-review-tab-checks-bar"
                className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 transition-colors ${
                  activeTab === "checks"
                    ? "bg-primary-50 font-semibold text-primary-700"
                    : "text-slate-600 hover:bg-surface-100 hover:text-slate-900"
                }`}
              >
                <span>需人工核对</span>
                {pendingManualCheckCount > 0 ? (
                  <span className="rounded bg-warning-100 px-1.5 py-0.5 text-[11px] font-semibold tabular-nums text-warning-800">
                    {pendingManualCheckCount}
                  </span>
                ) : (
                  <span className="rounded bg-success-50 px-1.5 py-0.5 text-[11px] font-medium text-success-700">
                    已核对
                  </span>
                )}
              </button>
            </div>
          ) : activeTab !== "issues" ? (
            <div className="flex min-h-[41px] shrink-0 items-center justify-between border-b border-border bg-white px-3 py-1.5 text-xs">
              <button
                type="button"
                onClick={() => openTab("issues")}
                data-testid="gbc-review-tab-issues"
                className="inline-flex items-center gap-1 font-semibold text-primary-700 hover:underline"
              >
                ← 返回问题清单
              </button>
              <span className="font-medium text-slate-600">
                {MORE_TABS.find((t) => t.id === activeTab)?.label ?? ""}
              </span>
            </div>
          ) : null}

          <div className="relative min-h-0 flex-1 overflow-hidden">
            {activeTab === "issues" ? (
              <IssuesTab
                key={`${jobId}:${detail.analysis_revision ?? ""}`}
                evidenceRequest={evidenceRequest}
                onLoadEvidence={summaryMode ? problem => void loadProblemEvidence(problem) : undefined}
                loadedEvidence={evidenceByIssue}
                jobId={jobId}
                reportKind={detail.report_kind}
                problems={reviewProblems}
                sourceFindings={sourceFindings}
                sourceRequest={issueSourceRequest}
                selectedProblemId={selectedProblemId}
                onSelectProblem={handleSelectProblem}
                selectedEvidenceRefKey={selectedEvidenceRefKey}
                workflowStatusByIssueId={reviewStatusById}
                workflowRecords={analysisRevision ? {} : workflowIssues}
                workflowNotes={analysisRevision ? historicalDecisions.notes : workflowNotes}
                workflowInheritedByIssueId={
                  analysisRevision
                    ? {}
                    : Object.fromEntries(Object.entries(workflowIssues).map(([id, record]) => [id, record.inherited === true]))
                }
                priorDecisions={analysisRevision ? [] : priorDecisions}
                onAction={handleIssueAction}
                onBatchIgnoreSimilar={handleBatchIgnoreSimilar}
                submittingIssueId={submittingIssueId}
                lastDecision={lastIssueDecision}
                onUndo={handleUndoIssueDecision}
                obligationItems={obligationItems}
                cascadedChecks={cascadedChecks}
                onOpenUnfinishedChecks={(problemId) => {
                  const ownerProblem = reviewProblems.find((problem) => problem.id === problemId);
                  const checks = unfinishedChecks.filter((check) =>
                    relatedProblems.get(check.id)?.some((problem) => problem.id === problemId),
                  );
                  const candidates = unfinishedGroups.filter(
                    (group) =>
                      checks.some((check) => group.checkIds.includes(check.id))
                      && (!ownerProblem || isProblemSubjectBound(group, ownerProblem)),
                  );
                  if (!candidates.length) return undefined;
                  const targetPage = ownerProblem?.page ?? selectedProblem?.page;
                  const target = candidates.find((group) => group.page === targetPage) ?? candidates[0];
                  const orderedCandidates = [target, ...candidates.filter((group) => group.id !== target.id)];
                  const groups: LinkedUnfinishedGroupContext[] = orderedCandidates.map((group) => {
                    const ids = group.blockingObligationIds?.length ? group.blockingObligationIds : (group.obligationIds ?? group.checkIds);
                    const records = ids.map((id) => obligationById[id]).filter((item): item is ObligationReviewItemRecord => Boolean(item));
                    const unhandledRecords = records.filter((record) => !isObligationScopeHandled(record, group.decisionScope));
                    const mode = resolveGroupMode(group, records);
                    const handledLabel = decisionSummaryLabel(records, group.decisionScope);
                    const handledNote = records[0]
                      ? group.decisionScope
                        ? (records[0].scope_decisions?.[group.decisionScope]?.note ?? records[0].note ?? null)
                        : (records[0].note ?? null)
                      : null;
                    return {
                      group,
                      mode,
                      records,
                      unhandledRecords,
                      handledLabel,
                      handledNote,
                      open: () => openChecks(group.id),
                      locate: () => locateUnfinishedGroup(group),
                    };
                  });
                  const affectedCount = orderedCandidates.reduce((sum, group) => {
                    const count = group.checkIds.filter((id) => checks.some((check) => check.id === id)).length;
                    return sum + (count || group.checkIds.length);
                  }, 0);
                  return { count: affectedCount || checks.length, open: () => openChecks(target.id), groups };
                }}
                onDecideUnfinishedGroup={handleUnfinishedGroupDecision}
                onObligationDecision={handleObligationDecision}
                onOpenScope={() => openTab("metadata")}
                onSelectEvidenceRef={handleSelectEvidenceRef}
                onSelectPage={(page) => setCurrentPage(Math.max(1, page))}
                onConfirmUnit={handleConfirmUnit}
                confirmUnitBusy={confirmUnitBusy}
                readOnly={!canEditReview || Boolean(analysisRevision)}
                readOnlyHint={
                  analysisRevision
                    ? {
                        text: "当前为历史分析版本，仅供回看；请切换到最新版本后再处理。",
                        invalidatedReason: "analysis_revision",
                      }
                    : readOnlyHint
                }
                savedAtText={savedAtText}
                confirmTriggerNonce={confirmHotkeyNonce}
                ignoreModalTriggerNonce={ignoreHotkeyNonce}
                onOpenCompleteModal={() => setCompleteModalOpen(true)}
                pendingManualCheckCount={pendingManualCheckCount}
                onOpenManualChecks={() => openChecks(pendingManualCheckGroups[0]?.id ?? null)}
                onAllRequiredDecided={() => {
                  pendingAutoCompletePromptRef.current = true;
                }}
                onModalOpenChange={setIssuesChildModalOpen}
                hasNextMaterial={Boolean(nextMaterial?.job_id)}
              />
            ) : activeTab === "checks" ? (
              <UnfinishedChecksTab
                key={`${diagnosticRevision ?? "legacy"}:${initialGroupId ?? "all"}`}
                reportKind={detail.report_kind}
                checks={unfinishedChecks}
                onLoadCheckDetail={summaryMode ? loadUnfinishedCheckDetail : undefined}
                groups={unfinishedGroups}
                initialGroupId={initialGroupId}
                related={relatedProblems}
                onLocate={locateUnfinishedGroup}
                obligationById={obligationById}
                onDecideGroup={handleUnfinishedGroupDecision}
                readOnly={!canEditReview || Boolean(analysisRevision)}
                readOnlyHint={analysisRevision ? "当前为历史分析版本，仅供回看。" : readOnlyHint?.text ?? null}
                onOpenProblem={(problem) => {
                  openIssueQueue(isFormalProblem(problem) ? "required" : "reference", "all");
                  handleSelectProblem(problem.id);
                }}
              />
            ) : activeTab === "corrections" ? (
              <CorrectionsTab
                key={`${jobId}:${displayedAnalysisRevision(detail) ?? ""}`}
                jobId={jobId}
                disabled={isReanalyzing || Boolean(analysisRevision)}
                revisionFilter={analysisRevision ?? null}
                onFocus={handleCorrectionFocus}
                pickedRegion={pickedRegion}
                onRequestRegion={(label) => {
                  setPickedRegion(null);
                  setRegionRequest({ label });
                }}
                onClearRegion={() => setPickedRegion(null)}
                onSubmitted={() => {
                  setLastIssueDecision(null);
                  setPickedRegion(null);
                  setRegionRequest(null);
                  invalidateReviewReads(jobId);
                  void Promise.all([loadJobDetail({ silent: true }), loadWorkflow()]);
                }}
              />
            ) : activeTab === "metadata" ? (
              <div className="h-full overflow-y-auto bg-white">
                {analysisRevision ? null : (
                  <DocumentScopePanel key={`${jobId}:${displayedAnalysisRevision(detail) ?? ""}`} jobId={jobId} onQueued={handleScopeQueued} />
                )}
                <MetadataTab job={detail} detail={detail} />
              </div>
            ) : (
              <div className="h-full overflow-y-auto bg-white">
                <AnalysisCheckProgress value={detail.check_progress} />
                <StageHistoryTab
                  stageProgress={detail.stage_progress as { phase?: string | null; percent?: number | null } | null}
                  stageFailedAt={detail.stage_failed_at as { phase?: string | null } | null}
                />
              </div>
            )}

            {infoPanel ? (
              <ReviewInfoPanel
                aiScope={aiScope}
                progress={progressCounts}
                gateBlockerLines={gateBlockerLines}
                savedAtText={savedAtText}
                onClose={() => setInfoPanel(false)}
                onShowRequired={() => openIssueQueue("required", "all")}
                onShowReference={(source) => openIssueQueue("reference", source ?? "all")}
                onRecheck={jobId ? () => setIsReanalyzeDialogOpen(true) : undefined}
                focusSection={infoPanelSection}
                diagnostics={reviewDiagnostics}
                diagnosticsLoading={summaryMode && (!diagnostics || diagnostics.revision !== diagnosticRevision || diagnostics.loading)}
                diagnosticsError={diagnostics?.revision === diagnosticRevision ? diagnostics?.error : undefined}
                diagnosticTotal={diagnostics?.total}
                onRetryDiagnostics={() => void loadDiagnostics(diagnostics?.nextCursor)}
                onMoreDiagnostics={diagnostics?.nextCursor ? () => void loadDiagnostics(diagnostics.nextCursor) : undefined}
                onJumpToPage={(page, diagnostic) => {
                  const check = unfinishedChecks.find(
                    (item) => item.id === diagnostic.id || (diagnostic.obligationId && item.obligationId === diagnostic.obligationId),
                  );
                  const target = check && unfinishedGroups.find((group) => group.page === page && group.checkIds.includes(check.id));
                  if (target) {
                    openChecks(target.id);
                    locateUnfinishedGroup(target);
                    return;
                  }
                  setCurrentPage(page);
                  setInfoPanel(false);
                }}
              />
            ) : null}
          </div>
        </div>
      </div>

      {/* 完成本份确认弹窗 */}
      <CompleteReviewDialog
        open={completeModalOpen}
        isCompleted={completeButton.completed}
        completedSummary={completedSummary}
        isSubmitting={reviewBusy}
        canComplete={workflowReady && Boolean(reviewData?.completion_gate?.can_complete)}
        pendingItems={pendingNumbered}
        pendingManualChecks={pendingManualCheckDialogItems}
        hasBlockingObligationGate={hasBlockingObligationGate}
        gateBlockerLines={pendingManualCheckDialogItems.length > 0 ? nonObligationGateBlockerLines : gateBlockerLines}
        confirmedItems={confirmedNumbered}
        ignoredCount={statusCounts.ignored}
        referenceCount={referenceCount}
        nextMaterial={nextMaterial}
        zipExportUrl={jobId ? zipExportUrl : null}
        onDownloadZip={handleExportZip}
        isExportingZip={isExportingZip}
        exportError={completeExportError}
        onJumpToProblem={(problemId) => {
          setActiveTab("issues");
          handleSelectProblem(problemId);
        }}
        onJumpToManualCheck={(groupId) => openChecks(groupId ?? pendingManualCheckGroups[0]?.id ?? null)}
        onConfirmComplete={async () => {
          const targetNextJobId = nextMaterial?.job_id ?? null;
          const ok = await handleCompleteReview({ willNavigateNext: Boolean(targetNextJobId) });
          if (ok) {
            if (targetNextJobId) {
              setCompleteModalOpen(false);
              router.push(reviewDetailPath(targetNextJobId, returnTo) as Route);
            }
          }
          return ok;
        }}
        onConfirmCompleteAndStay={async () => {
          const ok = await handleCompleteReview({ willNavigateNext: false });
          return ok;
        }}
        onReopen={async () => {
          await handleReopenReview();
          setCompleteModalOpen(false);
        }}
        onClose={() => {
          setCompleteExportError(null);
          setCompleteModalOpen(false);
        }}
      />

      {shortcutModalOpen ? <ShortcutHelpModal onClose={() => setShortcutModalOpen(false)} /> : null}

      {noteDialogProblem ? (
        <IssueNoteDialog
          problemTitle={noteDialogProblem.title}
          initialNote={parseDecisionNote(workflowNotes[noteDialogProblem.id]).userNote}
          onSave={handleSaveNote}
          onCancel={() => setNoteDialogProblem(null)}
          isSubmitting={submittingIssueId === noteDialogProblem.id}
        />
      ) : null}

      {textCorrectionDialog ? (
        <TextCorrectionDialog
          targets={textCorrectionDialog.targets}
          initialTargetId={textCorrectionDialog.initialTargetId}
          problemTitle={textCorrectionDialog.problem.title}
          busy={confirmUnitBusy}
          onSubmit={(payload) => void submitTextCorrection(payload)}
          onCancel={() => {
            if (!confirmUnitBusy) setTextCorrectionDialog(null);
          }}
        />
      ) : null}

      {isReanalyzeDialogOpen && jobId ? (
        <ReanalyzeMethodDialog
          jobId={jobId}
          title="重新分析这份报告"
          submitting={isReanalyzing}
          onConfirm={(value) => void handleReanalyze(value)}
          onCancel={() => {
            if (!isReanalyzing) setIsReanalyzeDialogOpen(false);
          }}
        />
      ) : null}

      {/* 底部撤销提示条 */}
      {undoToastOpen && lastIssueDecision && !completeModalOpen && !issuesChildModalOpen && !shortcutModalOpen && !noteDialogProblem ? (
        <div
          role="status"
          data-testid="gbc-review-undo-toast"
          className="fixed bottom-6 left-1/2 z-50 flex max-w-[85vw] -translate-x-1/2 items-center gap-3 rounded-lg bg-slate-900 px-4 py-2.5 text-[13px] text-white shadow-dialog"
        >
          <span className="min-w-0 truncate" data-testid="gbc-review-decision-notice">{undoLabel}</span>
          <button
            type="button"
            onClick={() => void handleUndoIssueDecision()}
            disabled={submittingIssueId !== null}
            data-testid="gbc-review-undo"
            className="shrink-0 rounded border border-slate-500 px-2.5 py-0.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
          >
            撤销 Z
          </button>
          <button
            type="button"
            onClick={() => setUndoToastOpen(false)}
            aria-label="关闭提示"
            className="text-slate-400 hover:text-white"
          >
            ×
          </button>
        </div>
      ) : null}
    </div>
  );
}

export default ReviewWorkbenchPage;
