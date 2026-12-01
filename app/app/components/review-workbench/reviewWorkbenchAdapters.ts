/**
 * reviewWorkbenchAdapters.ts：Task 6 审核工作台的纯逻辑层。
 *
 * 拆分原因与本项目既有约定一致（见 app/app/components/ui/buttonStyles.ts 顶部
 * 注释）：前端单测用 jiti 直跑 .ts 文件，无 JSX 依赖的纯函数拆出后才能被
 * tests/*.test.ts 直接 import 断言，.tsx 组件文件仍走完整 Next.js 编译 + e2e。
 *
 * 本文件承载 Task 6 任务书里最容易被复核抓到的红线：
 * - 缩略图懒加载/并发上限/缓存的调度逻辑（性能关键路径，任务书要求"实测数据"）；
 * - 问题数与排序口径必须与 count_formal_findings 对齐，不得前端另算；
 * - 年份未识别显示"未识别到"，禁止 2000 兜底；
 * - review_required 状态徽章不得显示成"分析完成"；
 * - 底部状态条计数必须来自真实工作流状态，不得写死原型图的 2/1/3。
 */

import type { Problem } from "../../../lib/mock";
import type { JobDetailRecord, JobSummaryRecord } from "../../../lib/uiAdapters";
import { isUiTaskFinished, normalizeUiTaskStatus, resolveReportLabel } from "../../../lib/uiAdapters";
import { computeVerifiedOverlayBox } from "../task-review/problemPreview";
import type { OverlayBox } from "../task-review/problemPreview";

// ---------------------------------------------------------------------------
// 缩略图懒加载调度（Task 6.2，性能关键）
// ---------------------------------------------------------------------------

/**
 * 缩略图加载请求调度器：并发上限 + 客户端缓存 + 去重。
 *
 * 设计目标（对照任务书"⚠️ 性能硬要求"）：
 * 1. 懒加载：由调用方（ThumbnailRail 组件）通过 IntersectionObserver 决定何时
 *    调用 requestPage()，本类不主动拉取任何未被请求的页；
 * 2. 并发上限：同时在途的请求数不超过 maxConcurrent，超出的请求排队等待；
 * 3. 客户端缓存：同一 job 同一页只真正发起一次网络请求，后续请求直接复用
 *    已完成的结果（无论成功还是失败，失败也缓存——避免同一张坏图反复重试
 *    拖慢整体加载）。
 *
 * 之所以做成一个独立可测的调度器类，而不是直接在组件里用 useEffect + fetch，
 * 是因为"并发上限是否真的生效"这件事必须能在没有真实浏览器/网络的情况下用
 * 纯单测验证（mock fetch 统计同时在途请求数的峰值），这是任务书明确要求的
 * 测试形式（"可 mock fetch 统计请求数"）。
 */
export interface ThumbnailLoaderOptions {
  /** 同时在途的最大请求数。原型图 48 页齐发会拖垮后端，必须设上限。 */
  maxConcurrent: number;
  /** 实际发起请求的函数，测试时可注入 mock 统计调用次数/峰值并发。 */
  fetchPage: (page: number) => Promise<string>;
}

export type ThumbnailEntryStatus = "idle" | "loading" | "loaded" | "error";

export interface ThumbnailEntry {
  status: ThumbnailEntryStatus;
  /** 加载成功后的图片来源（对象 URL 或直接的图片地址），失败/加载中为 null。 */
  src: string | null;
}

export class ThumbnailLoadScheduler {
  private readonly maxConcurrent: number;
  private readonly fetchPage: (page: number) => Promise<string>;
  private readonly entries = new Map<number, ThumbnailEntry>();
  private readonly pending: number[] = [];
  private activeCount = 0;
  private peakConcurrent = 0;
  private totalRequestCount = 0;
  private listeners = new Set<() => void>();

  constructor(options: ThumbnailLoaderOptions) {
    this.maxConcurrent = Math.max(1, options.maxConcurrent);
    this.fetchPage = options.fetchPage;
  }

  /** 订阅状态变化（组件用它触发重渲染），返回取消订阅函数。 */
  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private notify(): void {
    for (const listener of Array.from(this.listeners)) {
      listener();
    }
  }

  getEntry(page: number): ThumbnailEntry {
    return this.entries.get(page) ?? { status: "idle", src: null };
  }

  /** 已发起的真实网络请求总数（去重后），供性能实测统计"总请求数"。 */
  getTotalRequestCount(): number {
    return this.totalRequestCount;
  }

  /** 实测到的并发峰值，供性能实测统计"并发峰值"。 */
  getPeakConcurrent(): number {
    return this.peakConcurrent;
  }

  /**
   * 请求某一页缩略图。懒加载语义：只有调用方主动调用本方法（通常由
   * IntersectionObserver 触发"进入视口"）才会真正排队/加载，本类不会
   * 自己扫描全部页码提前拉取。
   *
   * 幂等：同一页已经 loaded/loading/error/在排队中时直接返回，不产生重复请求
   * （客户端缓存 + 去重）。失败结果会被缓存为 sticky 的 error 态，不会被普通的
   * requestPage 调用自动重试——这正是"避免同一张坏图反复重试拖慢整体加载"的
   * 落地：懒加载滚动来回触发 IntersectionObserver 时，同一张坏图不应该在短时间内
   * 被反复打网络请求。需要重试失败页时用 retryPage()，语义上是一次显式的、
   * 用户可感知的操作，与"被动懒加载触发"分开。
   */
  requestPage(page: number): void {
    const existing = this.entries.get(page);
    if (existing) {
      // loaded / loading / error / 已在排队中：均不重复发起请求。
      return;
    }
    if (this.pending.includes(page)) {
      return;
    }
    this.entries.set(page, { status: "idle", src: null });
    this.pending.push(page);
    this.drain();
  }

  /** 显式重试失败页（例如用户手动点击"重新加载"），会清除 sticky 的 error 态
   *  并重新排队，仍然经过同一套并发调度，不会绕过上限直接发起请求。 */
  retryPage(page: number): void {
    const existing = this.entries.get(page);
    if (existing?.status !== "error") {
      return;
    }
    this.entries.delete(page);
    this.requestPage(page);
  }

  private drain(): void {
    while (this.activeCount < this.maxConcurrent && this.pending.length > 0) {
      const page = this.pending.shift();
      if (page === undefined) {
        break;
      }
      void this.loadOne(page);
    }
  }

  private async loadOne(page: number): Promise<void> {
    this.activeCount += 1;
    this.peakConcurrent = Math.max(this.peakConcurrent, this.activeCount);
    this.totalRequestCount += 1;
    this.entries.set(page, { status: "loading", src: null });
    this.notify();

    try {
      const src = await this.fetchPage(page);
      this.entries.set(page, { status: "loaded", src });
    } catch {
      this.entries.set(page, { status: "error", src: null });
    } finally {
      this.activeCount -= 1;
      this.notify();
      this.drain();
    }
  }
}

// ---------------------------------------------------------------------------
// 中栏 PDF 视图：bbox 高亮定位（Task 6.3，复用 problemPreview.ts 的换算逻辑）
// ---------------------------------------------------------------------------

/**
 * 计算 bbox 在渲染图片上的百分比定位框，支持可变渲染缩放（用户可调"缩放 X%"）。
 *
 * 复用而非重写：`app/app/components/task-review/problemPreview.ts` 的
 * `getProblemOverlayBox` 已经实现了同一套"bbox（PDF 点坐标）× 渲染缩放 /
 * 图片自然像素宽高 = 百分比"换算公式，本函数直接复用其中的核心算术，
 * 唯一区别是把硬编码的 `PROBLEM_PREVIEW_SCALE=1.6` 换成调用方传入的
 * `renderScale`——旧模态的图片永远以固定 1.6 倍缩放请求，因此可以把缩放值
 * 写死在那个函数里；审核工作台的中栏 PDF 视图有用户可调的"缩放 X%"控件，
 * 请求图片时的实际缩放会变化，所以百分比换算必须把这个变量当参数传入，
 * 不能沿用那个写死 1.6 的版本（沿用会导致缩放变化后高亮框错位）。
 * `getProblemOverlayStyle`/`getProblemOverlayLabelStyle`（把 OverlayBox 转成
 * CSSProperties）本身与渲染缩放无关，本文件不重复实现，直接从
 * problemPreview.ts 导入使用（见 PdfViewerPane.tsx）。
 */
export function computeOverlayBoxAtScale(
  bbox: number[] | undefined,
  naturalSize: { width: number; height: number } | null,
  renderScale: number,
): OverlayBox | null {
  return computeVerifiedOverlayBox(bbox, naturalSize, renderScale);
}

/** 从 Problem.location（"第 N 页"文案，来自 resolveProblemLocation）或 page 字段
 *  解析出问题所在页码；无法定位时返回 null，调用方不得猜测一个页码跳转。 */
export function resolveProblemTargetPage(problem: Problem): number | null {
  if (typeof problem.page === "number" && Number.isFinite(problem.page) && problem.page > 0) {
    return problem.page;
  }
  return null;
}

/**
 * 计算同页非激活问题编号圆标的横向避让偏移（px）。
 * 当多条问题锚点落在同一位置或左上角间距 < 2.2% 时，依次右移 22px 排开，避免圆点互相叠压无法点击。
 */
export function computeSiblingBadgeOffsets(
  markers: Array<{ id: string; box: { leftPct: number; topPct: number } }>,
): Map<string, number> {
  const offsets = new Map<string, number>();
  const placed: Array<{ leftPct: number; topPct: number; count: number }> = [];
  for (const marker of markers) {
    const cluster = placed.find(
      (item) => Math.abs(item.leftPct - marker.box.leftPct) < 2.2 && Math.abs(item.topPct - marker.box.topPct) < 2.2,
    );
    if (cluster) {
      offsets.set(marker.id, cluster.count * 22);
      cluster.count += 1;
    } else {
      placed.push({ leftPct: marker.box.leftPct, topPct: marker.box.topPct, count: 1 });
      offsets.set(marker.id, 0);
    }
  }
  return offsets;
}

/** ZC-00（SYS-11）：高亮框只画在问题所属页上。
 *  bbox 是页面局部坐标，翻到其他页后继续绘制必然错位；问题没有有效页码时
 *  不绘制（不得猜页）。PdfViewerPane 与任务详情页共用这条判定。 */
export function shouldDrawProblemOverlay(
  problem: Problem | null | undefined,
  currentPage: number,
): boolean {
  if (!problem || typeof currentPage !== "number" || !Number.isFinite(currentPage)) {
    return false;
  }
  if (typeof problem.page !== "number" || !Number.isFinite(problem.page) || problem.page <= 0) {
    return false;
  }
  return problem.page === currentPage;
}

// ---------------------------------------------------------------------------
// 阶段记录 tab（Task 6.4，接第一批 Task 3 的阶段数据）
// ---------------------------------------------------------------------------

/** 5 态阶段枚举，顺序与 src/services/pipeline_stages.py 的 PipelineStage 完全一致
 *  （上传/PDF 解析/元数据识别/规则与 AI 分析/质量门禁），明确不含 OCR。
 *  前端不重新发明这个顺序的来源——它必须与后端枚举保持同构，任何一处新增
 *  阶段都要同步改两处，但两处各自独立维护（前端不能直接 import 后端 Python
 *  枚举），这是跨语言共享枚举定义的既有做法（对照 BadgeTone 等纯字符串常量）。 */
export const PIPELINE_STAGE_SEQUENCE = [
  "upload",
  "pdf_parse",
  "metadata_recognition",
  "rule_ai_analysis",
  "quality_gate",
] as const;

export type PipelineStageId = (typeof PIPELINE_STAGE_SEQUENCE)[number];

export const PIPELINE_STAGE_LABELS: Record<PipelineStageId, string> = {
  upload: "上传",
  pdf_parse: "PDF 解析",
  metadata_recognition: "元数据识别",
  rule_ai_analysis: "规则与 AI 分析",
  quality_gate: "质量门禁",
};

export type StageHistoryStatus = "done" | "current" | "pending" | "failed" | "unknown";

export interface StageHistoryEntry {
  stage: PipelineStageId;
  label: string;
  status: StageHistoryStatus;
  /** 仅 current 阶段有意义的完成度百分比；null 表示进度未知，调用方必须显示"—"
   *  （复用 isProgressUnknown 的语义，不在本函数重新判定）。 */
  percent: number | null;
}

export interface StageProgressLike {
  phase?: string | null;
  percent?: number | null;
}

export interface StageFailedAtLike {
  phase?: string | null;
}

/**
 * 从 job detail 的 stage_progress/stage_failed_at 派生 5 态阶段记录列表。
 *
 * 判定规则：
 * - 有 stage_failed_at 时：该阶段之前（不含）的阶段视为 done，该阶段本身视为
 *   failed，该阶段之后的阶段视为 unknown（失败后流水线中断，不知道后续阶段
 *   本来会不会顺利完成，不能说它们"待处理"，那意味着还会继续跑）；
 * - 无失败、有 stage_progress.phase 时：该阶段之前视为 done，该阶段本身视为
 *   current（带 percent），之后视为 pending；
 * - phase 不在 5 态枚举里（未知/历史脏数据）或完全没有 stage_progress 时，
 *   全部阶段视为 unknown——不得凭空把某个阶段标成"已完成"。
 */
export function deriveStageHistory(
  stageProgress: StageProgressLike | null | undefined,
  stageFailedAt: StageFailedAtLike | null | undefined,
): StageHistoryEntry[] {
  const failedPhase = stageFailedAt?.phase;
  const failedIndex =
    typeof failedPhase === "string"
      ? (PIPELINE_STAGE_SEQUENCE as readonly string[]).indexOf(failedPhase)
      : -1;

  if (failedIndex >= 0) {
    return PIPELINE_STAGE_SEQUENCE.map((stage, index) => ({
      stage,
      label: PIPELINE_STAGE_LABELS[stage],
      status: index < failedIndex ? "done" : index === failedIndex ? "failed" : "unknown",
      percent: index === failedIndex ? null : null,
    }));
  }

  const currentPhase = stageProgress?.phase;
  const currentIndex =
    typeof currentPhase === "string"
      ? (PIPELINE_STAGE_SEQUENCE as readonly string[]).indexOf(currentPhase)
      : -1;

  if (currentIndex < 0) {
    return PIPELINE_STAGE_SEQUENCE.map((stage) => ({
      stage,
      label: PIPELINE_STAGE_LABELS[stage],
      status: "unknown",
      percent: null,
    }));
  }

  return PIPELINE_STAGE_SEQUENCE.map((stage, index) => ({
    stage,
    label: PIPELINE_STAGE_LABELS[stage],
    status: index < currentIndex ? "done" : index === currentIndex ? "current" : "pending",
    percent:
      index === currentIndex && typeof stageProgress?.percent === "number" ? stageProgress.percent : null,
  }));
}

// ---------------------------------------------------------------------------
// 问题计数与排序（必须与 count_formal_findings 同口径，不得前端另算）
// ---------------------------------------------------------------------------

/** Formal workflow counts are narrower than the visible material issue list. */
export const EVIDENCE_STATUS_DEGRADED = "degraded_missing_evidence";

export function problemReviewKind(problem: Problem): "issue" | "tip" | "manual_review" | "review_notice" | "obligation" {
  // 补核义务并入必须处理后自成一类（「未能自动核对」），不混进正式问题或复核事项。
  if (problem.source === "obligation") return "obligation";
  if (problem.reviewKind) return problem.reviewKind;
  if (problem.source === "manual_review" || problem.source === "structured_ingest") return "review_notice";
  return problem.severity === "info" ? "tip" : "issue";
}

export function isFormalProblem(problem: Problem): boolean {
  // 「未能自动核对」移入参考区，不阻断完成复核。
  if (problem.source === "obligation") return false;
  if (problem.source === "structured_ingest") return true;
  // Match backend evidence_guard.is_formal_finding: source identity affects
  // whether the row is a verified issue or a review candidate, but a human
  // decision still participates in the workflow unless evidence was explicitly
  // degraded or the row is informational/manual-review severity.
  return problem.severity !== "info"
    && problem.severity !== "manual_review"
    && problem.evidenceStatus !== EVIDENCE_STATUS_DEGRADED;
}

export function countFormalProblems(problems: Problem[]): number {
  return problems.filter(isFormalProblem).length;
}

export function isProblemDegraded(problem: Problem): boolean {
  return problem.evidenceStatus === EVIDENCE_STATUS_DEGRADED;
}

/** 大模型独立语义发现：未进入正式必核门禁，但证据未被降级时应独立展示并允许确认入账。 */
export function isAiCandidateProblem(problem: Problem): boolean {
  if (isFormalProblem(problem)) return false;
  if (problem.evidenceStatus === EVIDENCE_STATUS_DEGRADED) return false;
  return problem.manualReviewType === "ai_candidate";
}

/** 审核工作台允许执行「确认 / 忽略 / 备注」判定的条目（正式问题 + 可复核 AI 候选）。 */
export function canReviewProblem(problem: Problem): boolean {
  return isFormalProblem(problem) || isAiCandidateProblem(problem);
}

/** 用于列表与详情卡片展示的有效严重度：AI 候选还原其原始严重度，其余保持原值。 */
export function effectiveDisplaySeverity(problem: Problem): Problem["severity"] {
  if (
    isAiCandidateProblem(problem)
    && problem.originalSeverity
    && problem.originalSeverity !== "info"
  ) {
    return problem.originalSeverity;
  }
  return problem.severity;
}

/**
 * 证据定位按"物理位置"去重后再展示。
 *
 * 同一问题可能由多条勾稽关系合并而来（如 `FIN_03_expenditure:21011:total_actual`
 * 与 `expenditure:vertical:total_actual:21011`），两组 table_refs 指向完全相同的
 * 单元格，原样渲染会出现两组一模一样的"查看 合计项…"按钮。
 *
 * 只在展示层去重、保留首次出现的 ref（及其 key），不改 problem.evidenceRefs 本身：
 * 取整说明仍按 relationId/operandId 关联各自的 ref。角色不同（同一格在一条关系里是
 * 合计项、在另一条里是明细项）视为不同条目，照常展示。
 */
export function dedupeEvidenceRefsForDisplay<T extends NonNullable<Problem["evidenceRefs"]>[number]>(refs: T[]): T[] {
  const seen = new Set<string>();
  return refs.filter((ref) => {
    const bboxKey = ref.bbox?.map((value) => value.toFixed(1)).join(",") ?? "";
    const identity = [ref.role, ref.page, ref.locationText, ref.valueText ?? "", bboxKey].join("|");
    if (seen.has(identity)) return false;
    seen.add(identity);
    return true;
  });
}

export interface FindingSourceRelation {
  aiIssueIds: string[];
  ruleIssueIds: string[];
  status: string;
}

export interface FindingSourceClassification {
  commonIssueIds: Set<string>;
  aiOnlyIssueIds: Set<string>;
  ruleOnlyIssueIds: Set<string>;
  commonRelations: FindingSourceRelation[];
}

/**
 * Classify dual-mode findings only through backend-provided fact/check relations.
 * Similar titles or nearby page numbers are not enough to call two findings common.
 */
export function classifyFindingSources(resultValue: unknown): FindingSourceClassification {
  const result = resultValue && typeof resultValue === "object" && !Array.isArray(resultValue)
    ? resultValue as Record<string, unknown>
    : {};
  const merged = result.merged && typeof result.merged === "object" && !Array.isArray(result.merged)
    ? result.merged as Record<string, unknown>
    : {};
  const aiFindings = Array.isArray(result.ai_findings) ? result.ai_findings : [];
  const ruleFindings = Array.isArray(result.rule_findings) ? result.rule_findings : [];
  const commonIssueIds = new Set<string>();
  const aiOnlyIssueIds = new Set<string>();
  const ruleOnlyIssueIds = new Set<string>();
  const commonRelations: FindingSourceRelation[] = [];
  const relatedAiIds = new Set<string>();
  const relatedRuleIds = new Set<string>();

  const relations = [
    ...(Array.isArray(merged.relations) ? merged.relations : []),
    ...(Array.isArray(result.source_overlap_relations) ? result.source_overlap_relations : []),
  ];
  for (const value of relations) {
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    const relation = value as Record<string, unknown>;
    const aiIssueIds = Array.isArray(relation.ai_issue_ids)
      ? relation.ai_issue_ids.map((id) => String(id ?? "").trim()).filter(Boolean)
      : [];
    const ruleIssueIds = Array.isArray(relation.rule_issue_ids)
      ? relation.rule_issue_ids.map((id) => String(id ?? "").trim()).filter(Boolean)
      : [];
    const status = String(relation.status ?? "unknown");
    if (aiIssueIds.length > 0 && ruleIssueIds.length > 0) {
      aiIssueIds.forEach((id) => { commonIssueIds.add(id); relatedAiIds.add(id); });
      ruleIssueIds.forEach((id) => { commonIssueIds.add(id); relatedRuleIds.add(id); });
      commonRelations.push({ aiIssueIds, ruleIssueIds, status });
    } else if (aiIssueIds.length > 0) {
      aiIssueIds.forEach((id) => { aiOnlyIssueIds.add(id); relatedAiIds.add(id); });
    } else if (ruleIssueIds.length > 0) {
      ruleIssueIds.forEach((id) => { ruleOnlyIssueIds.add(id); relatedRuleIds.add(id); });
    }
  }

  for (const value of aiFindings) {
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    const id = String((value as Record<string, unknown>).id ?? "").trim();
    if (id && !relatedAiIds.has(id)) aiOnlyIssueIds.add(id);
  }
  for (const value of ruleFindings) {
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    const id = String((value as Record<string, unknown>).id ?? "").trim();
    if (id && !relatedRuleIds.has(id)) ruleOnlyIssueIds.add(id);
  }

  // Remove any stale one-sided membership if the same finding participates in
  // a confirmed two-source relation elsewhere in the payload.
  commonIssueIds.forEach((id) => { aiOnlyIssueIds.delete(id); ruleOnlyIssueIds.delete(id); });
  return { commonIssueIds, aiOnlyIssueIds, ruleOnlyIssueIds, commonRelations };
}

/** 问题卡默认排序：按页码升序，页码缺失的排最后（不能定位页码的问题不应该
 *  混在有页码的问题中间打乱阅读顺序）。同页时保持原始顺序（稳定排序）。 */
export function sortProblemsForReview(problems: Problem[]): Problem[] {
  return problems
    .map((problem, index) => ({ problem, index }))
    .sort((a, b) => {
      const pageA = a.problem.page ?? Number.POSITIVE_INFINITY;
      const pageB = b.problem.page ?? Number.POSITIVE_INFINITY;
      if (pageA !== pageB) {
        return pageA - pageB;
      }
      return a.index - b.index;
    })
    .map((entry) => entry.problem);
}

/** 从 job detail 的 result.meta.pages 提取真实总页数；缺失时返回 null，
 *  调用方（缩略图栏/顶部信息条）必须显示"—"或不渲染，不得猜测一个页数
 *  （原型图"12 / 48"里的 48 必须是真实解析出的页数，不是设计稿占位）。 */
export function extractTotalPageCount(detail: JobDetailRecord | null | undefined): number | null {
  const result = detail?.result;
  if (!result || typeof result !== "object") {
    return null;
  }
  const meta = (result as Record<string, unknown>).meta;
  if (!meta || typeof meta !== "object") {
    return null;
  }
  const pages = (meta as Record<string, unknown>).pages;
  if (typeof pages === "number" && Number.isFinite(pages) && pages > 0) {
    return pages;
  }
  return null;
}

// ---------------------------------------------------------------------------
// 元数据 tab（M2 版本留痕首次前端露面）
// ---------------------------------------------------------------------------

export interface CheckSubjectSummary {
  /** 规则视为"本单位"的名称；与所属组织不同时说明检查改用了封面单位。 */
  name: string;
  /** 检查主体与任务关联组织的冲突说明；无冲突为 null。 */
  conflictMessage: string | null;
}

/** 从 result.meta.check_subject 提取检查主体；旧任务没有该字段时返回 null，
 *  元数据页不显示这一行，而不是拿所属组织冒充检查主体。 */
export function extractCheckSubject(detail: JobDetailRecord | null | undefined): CheckSubjectSummary | null {
  const meta = (detail?.result as Record<string, unknown> | undefined)?.meta;
  if (!meta || typeof meta !== "object") {
    return null;
  }
  const subject = (meta as Record<string, unknown>).check_subject;
  if (!subject || typeof subject !== "object") {
    return null;
  }
  const record = subject as Record<string, unknown>;
  const name = String(record.name ?? "").trim();
  if (!name) {
    return null;
  }
  const conflict = record.conflict;
  const message =
    conflict && typeof conflict === "object"
      ? String((conflict as Record<string, unknown>).message ?? "").trim()
      : "";
  return { name, conflictMessage: message || null };
}

export interface FindingVersionsSummary {
  rule_versions?: string[];
  model_versions?: string[];
  prompt_versions?: string[];
  engine_versions?: string[];
  engine_version?: string | null;
}

/** 从 job detail 的 result.meta.versions 提取版本留痕摘要；缺失时返回 null，
 *  调用方必须显示"未识别到"而不是猜测或留空白。 */
export function extractFindingVersions(detail: JobDetailRecord | null | undefined): FindingVersionsSummary | null {
  const result = detail?.result;
  if (!result || typeof result !== "object") {
    return null;
  }
  const meta = (result as Record<string, unknown>).meta;
  if (!meta || typeof meta !== "object") {
    return null;
  }
  const versions = (meta as Record<string, unknown>).versions;
  if (!versions || typeof versions !== "object") {
    return null;
  }
  return versions as FindingVersionsSummary;
}

/** 把去重版本列表格式化为展示文案，多个值用"、"连接；空列表/缺失显示"未识别到"。 */
export function formatVersionList(values: string[] | null | undefined): string {
  if (!Array.isArray(values) || values.length === 0) {
    return "未识别到";
  }
  return values.join("、");
}

/** 年份展示：未识别到（null/undefined/非正数）必须显示"未识别到"，禁止 2000 兜底。 */
export function formatMetadataYear(reportYear: JobSummaryRecord["report_year"]): string {
  if (typeof reportYear === "number" && Number.isFinite(reportYear) && reportYear > 0) {
    return String(reportYear);
  }
  return "未识别到";
}

/**
 * 文档类型展示：unknown/缺失必须显示"未识别到"，不得猜测成"部门预算"等具体类型。
 * 主体层级已知时跟随层级：单位材料显示“单位预算/单位决算”，不能写成“部门”。
 */
export function formatMetadataReportKind(
  reportKind: JobSummaryRecord["report_kind"],
  subjectType: "department" | "unit" = "department",
): string {
  if (reportKind === "budget" || reportKind === "final") {
    return resolveReportLabel(reportKind, subjectType);
  }
  return "未识别到";
}

// ---------------------------------------------------------------------------
// 顶部状态徽章（review_required 不得显示成"分析完成"）
// ---------------------------------------------------------------------------

export type WorkbenchHeaderBadgeTone = "review" | "processing" | "lowconf" | "failed" | "done";

export interface WorkbenchHeaderBadge {
  tone: WorkbenchHeaderBadgeTone;
  label: string;
}

/**
 * 顶部状态徽章的 tone + 文案，判定逻辑与 WorkbenchQueueTable.resolveQualityBadge
 * 保持一致口径（review_required 独立分支显示"需要人工复核"，不跟随 completed
 * 分支——这是任务书明确写出的反例："review_required 状态徽章不得显示成
 * '分析完成'"）。两处各自维护一份实现（不抽公共函数）是因为输入类型不同
 * （这里吃 JobDetailRecord 的 status/quality_status，Queue 表吃 JobSummaryRecord），
 * 但判定顺序必须保持同构，任何一处改动都要同步检查另一处。
 */
export function resolveWorkbenchHeaderBadge(job: {
  status?: string | null;
  quality_status?: string | null;
}): WorkbenchHeaderBadge {
  const status = String(job.status ?? "").trim().toLowerCase();
  if (status === "review_required" || status === "needs_review") {
    return { tone: "review", label: "需要人工复核" };
  }
  if (status === "error" || status === "failed") {
    return { tone: "failed", label: "处理失败" };
  }
  if (status === "processing" || status === "analyzing" || status === "queued") {
    return { tone: "processing", label: "正在分析" };
  }
  if (job.quality_status === "degraded") {
    return { tone: "lowconf", label: "低置信度" };
  }
  return { tone: "done", label: "分析完成" };
}

// ---------------------------------------------------------------------------
// 底部状态条：已确认/已忽略/待处理计数（必须来自真实工作流状态）
// ---------------------------------------------------------------------------

export interface FindingMemberDecision {
  issue_id: string;
  status: string;
  actor?: string | null;
  updated_at?: string | null;
  note?: string | null;
}

export interface WorkflowIssueRecord {
  member_decisions?: FindingMemberDecision[];
  issue_id: string;
  status: string;
  inherited?: boolean;
  reason_code?: string | null;
  batch_id?: string | null;
  batch_size?: number | null;
  decision_revision?: number | null;
  decision_actor?: string | null;
  updated_at?: string | null;
}

export interface WorkflowStateResponse {
  issues?: Record<string, {
    issue_id: string;
    job_id: string;
    status: string;
    note?: string | null;
    inherited?: boolean;
    member_decisions?: FindingMemberDecision[];
    reason_code?: string | null;
    batch_id?: string | null;
    batch_size?: number | null;
    decision_revision?: number | string | null;
    decision_actor?: string | null;
    updated_at?: string | null;
  }>;
  prior_decisions?: Array<{ issue_id: string; job_id: string; title?: string; status: string; note?: string; page?: number }>;
}

/** 当前决定和历史备注分别读取，避免别的任务或旧结论被计入已处理数量。 */
export function workflowViewForJob(payload: WorkflowStateResponse, jobId: string) {
  const issues: Record<string, WorkflowIssueRecord> = {};
  const notes: Record<string, string> = {};
  for (const record of Object.values(payload.issues ?? {})) {
    if (record.job_id !== jobId) continue;
    const rawRev = record.decision_revision;
    const parsedRev =
      typeof rawRev === "number" && Number.isFinite(rawRev)
        ? rawRev
        : typeof rawRev === "string" && /^\d+$/.test(rawRev.trim())
          ? Number(rawRev.trim())
          : null;
    issues[record.issue_id] = {
      issue_id: record.issue_id,
      status: record.status,
      inherited: record.inherited === true,
      member_decisions: record.member_decisions,
      reason_code: record.reason_code ?? null,
      batch_id: record.batch_id ?? null,
      batch_size: typeof record.batch_size === "number" ? record.batch_size : null,
      decision_revision: parsedRev,
      decision_actor: record.decision_actor ?? null,
      updated_at: record.updated_at ?? null,
    };
    if (record.note) notes[record.issue_id] = record.note;
  }
  return { issues, notes, priorDecisions: (payload.prior_decisions ?? []).filter((record) => record.job_id === jobId) };
}

export interface WorkflowStatusCounts {
  confirmed: number;
  ignored: number;
  /** 已进整改包（`in_package`）。与后端门禁同属"已处理"终态。 */
  inPackage: number;
  /** 显式标记为待复核（`needs_review`）。与 `pending` 一样阻塞完成。 */
  needsReview: number;
  pending: number;
}

/**
 * 从真实 /api/workflow 状态计算底部状态条的三个计数。
 *
 * 口径：
 * - confirmed：workflow 状态为 "confirmed" 的问题数；
 * - ignored：workflow 状态为 "no_issue" 的问题数（"忽略"操作写入的状态，见
 *   ReviewWorkbenchPage 的 handleConfirm/handleIgnore）；
 * - inPackage：workflow 状态为 "in_package" 的问题数（已进整改包）；
 * - pending：既不在 workflow 记录里、也不是上述三种终态的问题数。
 *
 * **三个终态必须与后端完成门禁完全一致**（WP3-A §四十/§四十三）：
 * `confirmed` / `no_issue` / `in_package` 都算"已处理"，`pending` 与
 * `needs_review` 都算未处理。此前 `in_package` 被算进 pending，
 * 于是"问题已进整改包"的材料会显示"还有待处理问题"，
 * 而后端门禁允许完成——两侧对同一份材料给出相反的结论。
 * 跨语言契约由 `tests/fixtures/review_problem_fixture.json` 双向锁定：
 * 后端 `tests/test_review_lifecycle_service.py` 与前端
 * `app/tests/reviewWorkbenchContract.test.ts` 读同一份夹具。
 *
 * 反例（核心，对照任务书"计数接真实工作流状态，不得写死原型图的 2/1/3"）：
 * 全部问题数与 workflowRecords 都为空时，各项计数必须是真实的 0，
 * 不是原型图示例的 2/1/3。
 */
export function computeWorkflowStatusCounts(
  problems: Problem[],
  workflowRecords: Record<string, WorkflowIssueRecord | string>,
): WorkflowStatusCounts {
  const formalProblems = problems.filter(isFormalProblem);
  let confirmed = 0;
  let ignored = 0;
  let inPackage = 0;
  let needsReview = 0;
  for (const problem of formalProblems) {
    const record = workflowRecords[problem.id];
    const status = typeof record === "string" ? record : record?.status;
    if (status === "confirmed") {
      confirmed += 1;
    } else if (status === "no_issue") {
      ignored += 1;
    } else if (status === "in_package") {
      inPackage += 1;
    } else if (status === "needs_review") {
      needsReview += 1;
    }
  }
  // pending 用"总数 - 已解决"而不是单独循环累加：这样"未识别的状态码"
  // 一定落在待处理里，绝不会因为漏了一个 if 分支而被当成已处理。
  const pending = Math.max(
    0,
    formalProblems.length - confirmed - ignored - inPackage - needsReview,
  );
  return { confirmed, ignored, inPackage, needsReview, pending };
}

const PREFETCH_PROCESSED_STATUSES = new Set([
  "confirmed",
  "no_issue",
  "in_package",
  "verified_ok",
  "verified_issue",
  "not_applicable",
]);

/**
 * 计算原文预加载页码优先级：
 * 1. 按当前选中问题在清单中的顺序，往后（并回绕）的待判定问题所在页（前 5 个不重复页）；
 * 2. 当前问题的其他证据页；
 * 3. 相邻物理页（currentPage + 1 / currentPage - 1）；
 * 4. 其余待判定问题所在页。
 */
export function computePdfPrefetchPages({
  currentPage,
  totalPages,
  pageMarkers,
  highlightedProblemId = null,
  extraEvidencePages = [],
  limit = 12,
}: {
  currentPage: number;
  totalPages: number | null;
  pageMarkers: Array<{ problem: { id: string; page?: number }; status: string }>;
  highlightedProblemId?: string | null;
  extraEvidencePages?: number[];
  limit?: number;
}): number[] {
  if (totalPages === null || totalPages <= 1 || limit <= 0) return [];
  const result: number[] = [];
  const seen = new Set<number>([currentPage]);

  const pushPage = (rawPage: unknown): boolean => {
    if (typeof rawPage !== "number" || !Number.isFinite(rawPage)) return false;
    const page = Math.trunc(rawPage);
    if (page < 1 || page > totalPages || seen.has(page)) return false;
    seen.add(page);
    result.push(page);
    return result.length >= limit;
  };

  const startIdx = highlightedProblemId
    ? pageMarkers.findIndex((marker) => marker.problem.id === highlightedProblemId)
    : -1;
  const orderedMarkers = startIdx >= 0
    ? [...pageMarkers.slice(startIdx + 1), ...pageMarkers.slice(0, startIdx)]
    : pageMarkers;
  const pendingPages: number[] = [];
  const pendingSeen = new Set<number>();
  for (const marker of orderedMarkers) {
    if (PREFETCH_PROCESSED_STATUSES.has(marker.status)) continue;
    const rawPage = marker.problem.page;
    if (typeof rawPage !== "number" || !Number.isFinite(rawPage)) continue;
    const page = Math.trunc(rawPage);
    if (page < 1 || page > totalPages || page === currentPage || pendingSeen.has(page)) continue;
    pendingSeen.add(page);
    pendingPages.push(page);
  }

  for (const page of pendingPages.slice(0, 5)) {
    if (pushPage(page)) return result;
  }
  for (const page of extraEvidencePages) {
    if (pushPage(page)) return result;
  }
  if (pushPage(currentPage + 1)) return result;
  if (pushPage(currentPage - 1)) return result;
  for (const page of pendingPages.slice(5)) {
    if (pushPage(page)) return result;
  }
  return result;
}

/**
 * 顶栏「完成本份」按钮文案：同时反映正式问题待判定数与需人工核对阻塞数，
 * 避免“问题 14/14 已判完，却仍显示可直接完成”的误导。
 */
export function formatCompleteButtonLabel({
  reviewBusy,
  completed,
  requiredPending,
  manualCheckPending,
}: {
  reviewBusy: boolean;
  completed: boolean;
  requiredPending: number;
  manualCheckPending: number;
}): string {
  if (reviewBusy) return "提交中…";
  if (completed) return "重新复核";
  const pendingIssues = Math.max(0, Math.trunc(requiredPending));
  const pendingManual = Math.max(0, Math.trunc(manualCheckPending));
  if (pendingIssues > 0 && pendingManual > 0) {
    return `完成本份（剩 ${pendingIssues} 条 + ${pendingManual} 处核对）`;
  }
  if (pendingIssues > 0) {
    return `完成本份（还剩 ${pendingIssues} 条）`;
  }
  if (pendingManual > 0) {
    return `完成本份（还剩 ${pendingManual} 处待核对）`;
  }
  return "完成本份";
}
