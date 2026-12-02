import type { SeverityCode } from "./issueSeverity";

export type Severity = SeverityCode;

export interface ProblemEvidenceRef {
  key: string;
  role: string;
  quoteText?: string;
  relationId?: string;
  operandId?: string;
  sourceCellId?: string;
  blankAsZero?: boolean;
  tableName?: string;
  measureCode?: string;
  measureName?: string;
  subjectCode?: string;
  subjectName?: string;
  page: number;
  locationText: string;
  valueText?: string;
  bbox?: number[];
  locationLevel: string;
  verificationStatus: string;
}

export interface ProblemRoundingCase {
  relationId: string;
  summary: string;
  operandIds: string[];
}

export interface ExpenditureContext {
  checkedIndicator: string;
  rows: Array<{ code: string; name: string; rowDifference: string; rowStatus: string;
    cells: Array<{ key: string; indicator: string; value: string; page: number; bbox: number[]; blankAsZero: boolean }> }>;
  columns: Array<{ indicator: string; actual: string; computed: string; difference: string; status: string }>;
}

export interface ColumnShiftPair {
  detailRole: string;
  detailLabel: string;
  detailSum: string;
  totalRole: string;
  totalLabel: string;
  total: string;
}

export interface ColumnShiftContext {
  direction: "left" | "right";
  missingLabel?: string;
  blankLabel?: string;
  rowsChecked?: number;
  rowsMismatched?: number;
  pairs: ColumnShiftPair[];
}

export interface NarrativeSumItemDetail {
  index: number;
  kind?: "budget" | "final";
  page?: number;
  span?: string;
  itemHead?: string;
  raw: string;
  unit?: string;
  unitOriginal?: string;
  valueWan?: string;
}

export interface NarrativeSumEvidence {
  kind?: "budget" | "final";
  label?: string;
  includedCount: number;
  items: NarrativeSumItemDetail[];
  subtotalWan?: string;
  statedTotalWan?: string;
  differenceWan?: string;
}

export interface Problem {
  id: string;
  ruleId: string;
  title: string;
  severity: Severity;
  severityLabel?: string;
  category: string;
  // Some structured-ingest review items identify a table but have no reliable
  // PDF page.  Keep that distinction instead of inventing a page number.
  page?: number;
  location?: string;
  description: string;
  suggestion: string;
  snippet: string;
  evidenceImage: string;
  status: 'pending' | 'resolved' | 'ignored';
  source?: string;
  /** Verified issue, informational tip, unverified finding, or system notice. */
  reviewKind?: "issue" | "tip" | "manual_review" | "review_notice";
  bbox?: number[];
  evidenceRefs?: ProblemEvidenceRef[];
  roundingCases?: ProblemRoundingCase[];
  expenditureContext?: ExpenditureContext;
  narrativeSumEvidences?: NarrativeSumEvidence[];
  columnShift?: ColumnShiftContext;
  tableCode?: string;
  columnIndicator?: string;
  jobId?: string;
  expectedName?: string;
  actualName?: string;
  codeLevel?: string;
  sourceOfTruth?: string;
  /** 同一原文缺陷的稳定组身份与全部成员规则（批次 1）。 */
  problemGroupId?: string;
  relatedRuleIds?: string[];
  memberIssueIds?: string[];
  /** 解释字段：与后端 IssueItem 同名；历史数据为空时保持 undefined。 */
  expected?: string;
  actual?: string;
  difference?: string;
  check?: string;
  tableOrSection?: string;
  amountsProvenance?: string;
  calculationBasis?: Record<string, unknown>;
  /**
   * 证据完整性状态（src/services/evidence_guard.py 的 evidence_status 字段）。
   * "degraded_missing_evidence" 表示这是一条因缺证据被降级为待复核的 AI finding，
   * 用户有权知道哪条证据不完整——这是 M2 evidence_guard 成果第一次在前端露面
   * （Task 6 审核工作台新增，旧 task-review 组件未消费此字段，属于纯新增能力，
   * 不改变旧组件已有行为）。历史产物没有该字段时为 undefined，不视为降级。
   */
  evidenceStatus?: string;
  /** 结论引用了审核员对照原页补录的数据（后端 manual_fill_fact_ids）。 */
  usesManualFill?: boolean;
  /** 模型原先标注的页码；与已核验的实际 PDF 页码分开显示。 */
  claimedPage?: number;
  evidenceVerificationStatus?: string;
  evidenceVerificationReasons?: string[];
  evidenceMissing?: string[];
  /** True only after the backend authenticates the original file and reference. */
  sourceIdentityVerified?: boolean;
  /** Explicit source provenance used by the review workbench comparison views. */
  findingSources?: Array<"ai" | "rule">;
  sourceRelationLabel?: string;
  reviewIssueNumber?: string;
  commonSourceDetails?: Array<{
    id: string;
    source: "rule" | "ai";
    ruleId: string;
    severity: string;
    title: string;
    message: string;
    suggestion: string;
    evidence: Array<{ page: number; quote: string }>;
  }>;
  /** Original manual_review record_type (e.g. "ai_candidate") when projected from review_report. */
  manualReviewType?: string;
  /** Original severity preserved before manual_review normalization. */
  originalSeverity?: Severity;
  /** Document kind ("budget" | "final" | "unknown") for context-aware wording. */
  reportKind?: "budget" | "final" | "unknown";
}

export interface Task {
  id: string;
  /** 当前页面实际读取的不可变分析版本，导出必须携带同一版本。 */
  analysisRevision?: string;
  filename: string;
  department: string;
  departmentId?: string;
  year: string;
  type: 'budget' | 'final';
  reportLabel: string;
  /**
   * review_required 是独立终态："分析跑完了，但质量门禁没过，结论不可交付"。
   * 它既不能算 completed（会变成虚假成功），也不能算 failed（分析本身没出错）。
   */
  /**
   * pending_analysis 是独立静止态："已上传、分析未启动"（后端 status=uploaded）。
   * 它既不是 analyzing（后端没有在干活），更不是 completed/review_required——
   * 把它归到任何其它状态都会制造虚假进度或虚假成功。
   */
  status: 'analyzing' | 'pending_analysis' | 'completed' | 'review_required' | 'failed';
  /** 质量门禁判定结果，用于在 completed 上叠加"部分降级"标记 */
  qualityStatus?: 'complete' | 'degraded' | 'review_required';
  /** 分析结论四态，可区分"确实没问题"与"没查完" */
  analysisConclusion?: 'findings_detected' | 'no_findings' | 'incomplete' | 'analysis_error';
  /** 需要人工复核的原因（供徽标 tooltip / 详情展示） */
  reviewReasons?: string[];
  problemCount: number;
  highRiskCount: number;
  updatedAt: string;
  version: number;
  pipeline: {
    parse: 'done' | 'processing' | 'pending';
    extract: 'done' | 'processing' | 'pending';
    review: 'done' | 'processing' | 'pending';
    report: 'done' | 'processing' | 'pending';
  };
  structuredData: {
    tables: number;
    facts: number;
    psTables: number;
    psRows: number;
    syncStatus: 'synced' | 'pending';
  };
}

export const MOCK_ORGS = [
  { id: 'org-1', name: '市财政局', children: [
    { id: 'org-1-1', name: '预算处' },
    { id: 'org-1-2', name: '国库处' },
  ]},
  { id: 'org-2', name: '市教育局', children: [
    { id: 'org-2-1', name: '财务处' },
    { id: 'org-2-2', name: '高教处' },
  ]},
  { id: 'org-3', name: '市卫健委', children: [] },
];

export const MOCK_TASKS: Task[] = [
  {
    id: 'task-1',
    filename: '2025年市教育局部门预算草案.pdf',
    department: '市教育局',
    year: '2025',
    type: 'budget',
    reportLabel: '部门预算',
    status: 'completed',
    problemCount: 12,
    highRiskCount: 3,
    updatedAt: '2026-03-12 14:30',
    version: 3,
    pipeline: { parse: 'done', extract: 'done', review: 'done', report: 'done' },
    structuredData: { tables: 9, facts: 342, psTables: 2, psRows: 45, syncStatus: 'synced' }
  },
  {
    id: 'task-2',
    filename: '2024年市卫健委部门决算报告.pdf',
    department: '市卫健委',
    year: '2024',
    type: 'final',
    reportLabel: '部门决算',
    status: 'completed',
    problemCount: 5,
    highRiskCount: 0,
    updatedAt: '2026-03-12 10:15',
    version: 1,
    pipeline: { parse: 'done', extract: 'done', review: 'done', report: 'done' },
    structuredData: { tables: 9, facts: 280, psTables: 2, psRows: 30, syncStatus: 'synced' }
  },
  {
    id: 'task-3',
    filename: '2025年市财政局本级预算.pdf',
    department: '市财政局',
    year: '2025',
    type: 'budget',
    reportLabel: '部门预算',
    status: 'analyzing',
    problemCount: 0,
    highRiskCount: 0,
    updatedAt: '2026-03-12 16:00',
    version: 1,
    pipeline: { parse: 'done', extract: 'processing', review: 'pending', report: 'pending' },
    structuredData: { tables: 0, facts: 0, psTables: 0, psRows: 0, syncStatus: 'pending' }
  }
];

export const MOCK_PROBLEMS: Problem[] = [
  {
    id: 'prob-1',
    ruleId: 'CMM-006',
    title: '口径描述矛盾：文中写“财政拨款收入支出增加”，但收入/支出同比方向不一致。这段文字出现了错误：财政拨款收入支出增加（减少）的主要原因是基建项目减少。',
    severity: 'medium',
    category: '文数一致性',
    page: 6,
    description: '口径描述矛盾：文中写“财政拨款收入支出增加”，但收入/支出同比方向不一致。这段文字出现了错误：财政拨款收入支出增加（减少）的主要原因是基建项目减少。',
    suggestion: '请核对上下文，确保文字描述与实际数据增减方向一致。',
    snippet: '财政拨款收入支出增加（减少）的主要原因是基建项目减少。',
    evidenceImage: 'https://picsum.photos/seed/budget1/800/400',
    status: 'pending'
  },
  {
    id: 'prob-2',
    ruleId: 'R-TXT-005',
    title: '文数一致性校验：文字说明与表格数据冲突',
    severity: 'high',
    category: '文数一致性',
    page: 5,
    description: '第一部分“部门基本情况”中描述“本年一般公共预算拨款收入 800 万元”，但《一般公共预算拨款收支表》中显示该项收入为“850 万元”。',
    suggestion: '请修正文字说明，使其与表格数据（850万元）保持一致。',
    snippet: '...本年一般公共预算拨款收入 800 万元，比上年增长...',
    evidenceImage: 'https://picsum.photos/seed/budget2/800/300',
    status: 'pending'
  },
  {
    id: 'prob-3',
    ruleId: 'R-AI-012',
    title: 'AI 智能审查：项目绩效目标描述过于宽泛',
    severity: 'medium',
    category: 'AI 智能分析',
    page: 24,
    description: '“信息化建设专项”的绩效目标描述为“提升信息化水平，保障系统运行”，缺乏可量化的产出指标和效益指标。',
    suggestion: '建议补充具体的量化指标，如“系统可用性达到 99.9%”、“完成 3 个业务模块的升级改造”等。',
    snippet: '项目绩效目标：提升信息化水平，保障系统运行。',
    evidenceImage: 'https://picsum.photos/seed/budget3/800/200',
    status: 'pending'
  },
  {
    id: 'prob-4',
    ruleId: 'R-FMT-002',
    title: '文档规范：缺少法定公开章节',
    severity: 'info',
    category: '基础信息合规',
    page: 2,
    description: '目录及正文中未发现“三公”经费预算安排情况说明的独立章节。',
    suggestion: '按照预决算公开模板要求，需单列“三公”经费增减变化原因说明。',
    snippet: '目录：一、部门概况... 二、收支总体情况... 四、机关运行经费...',
    evidenceImage: 'https://picsum.photos/seed/budget4/800/600',
    status: 'resolved'
  }
];
