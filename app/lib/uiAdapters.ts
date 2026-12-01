import type {
  ColumnShiftContext,
  NarrativeSumEvidence,
  NarrativeSumItemDetail,
  Problem,
  Task,
} from "@/lib/mock";
import { getSeverityMeta, normalizeSeverityCode } from "./issueSeverity";
import {
  cleanReadableTitle,
  humanizeTechnicalText,
} from "../app/components/review-workbench/reviewReadingAdapters";
import { hasVerifiedSourceIdentity } from "./evidenceIdentity";
import { displayedAnalysisRevision, fileAnalysisRevision } from "./reportVersion";
import { issueCategory } from "./issueCategories";

const TABLE_CODE_LABELS: Record<string, string> = {
  FIN_01_income_expenditure_total: "收入支出决算总表",
  FIN_02_income: "收入决算表",
  FIN_03_expenditure: "支出决算表",
  FIN_04_fiscal_grant_total: "财政拨款收入支出决算总表",
  FIN_05_general_public_expenditure: "一般公共预算财政拨款支出决算表",
  FIN_06_basic_expenditure: "一般公共预算财政拨款基本支出决算表",
  FIN_07_three_public: "财政拨款“三公”经费支出决算表",
  FIN_08_gov_fund: "政府性基金预算财政拨款收入支出决算表",
  FIN_09_state_capital: "国有资本经营预算财政拨款收入支出决算表",
  BUD_T1: "财务收支预算总表",
  BUD_T2: "收入预算总表",
  BUD_T3: "支出预算总表",
  BUD_T4: "财政拨款收支预算总表",
  BUD_T5: "一般公共预算支出功能分类预算表",
  BUD_T6: "政府性基金预算支出功能分类预算表",
  BUD_T7: "国有资本经营预算支出功能分类预算表",
  BUD_T8: "一般公共预算基本支出部门预算经济分类预算表",
  BUD_T9: "“三公”经费和机关运行经费预算表",
  BUD_01_income_expenditure_total: "财务收支预算总表",
  BUD_02_income: "收入预算总表",
  BUD_03_expenditure: "支出预算总表",
  BUD_04_fiscal_grant_total: "财政拨款收支预算总表",
  BUD_05_general_public_expenditure: "一般公共预算支出功能分类预算表",
  BUD_06_gov_fund: "政府性基金预算支出功能分类预算表",
  BUD_07_state_capital: "国有资本经营预算支出功能分类预算表",
  BUD_08_basic_expenditure: "一般公共预算基本支出部门预算经济分类预算表",
  BUD_09_three_public: "“三公”经费和机关运行经费预算表",
};

const MEASURE_LABELS: Record<string, string> = {
  total_actual: "决算金额",
  basic_actual: "基本支出决算",
  project_actual: "项目支出决算",
  income_actual: "收入决算金额",
  expenditure_actual: "支出决算金额",
  economic_actual: "经济分类决算金额",
  total_budget: "预算金额",
  budget_amount: "预算金额",
  basic_budget: "基本支出预算",
  project_budget: "项目支出预算",
  income_budget: "收入预算金额",
  expenditure_budget: "支出预算金额",
  general_public_budget: "一般公共预算",
  government_fund_budget: "政府性基金预算",
  state_capital_budget: "国有资本经营预算",
  fiscal_allocation: "财政拨款收入",
  superior_subsidy_income: "上级补助收入",
  business_income: "事业收入",
  operational_income: "经营收入",
  subsidiary_income: "附属单位上缴收入",
  other_income: "其他收入",
  to_superior_actual: "上缴上级支出",
  operational_actual: "经营支出",
  subsidiary_actual: "对附属单位补助支出",
  overseas: "因公出国（境）费",
  vehicle_purchase_operation: "公务用车购置及运行费",
  vehicle_subtotal: "公务用车购置及运行费",
  vehicle_purchase: "公务用车购置费",
  vehicle_operation: "公务用车运行费",
  reception: "公务接待费",
};

const DIAGNOSTIC_DICT_LABELS: Record<string, string> = {
  rule_admission_blocked: "处单元格因编码或行结构异常未纳入自动勾稽",
  amount_column_unmapped: "个金额格未识别到子表头",
  fact_unbound: "个金额格数值归属待确认",
  column_identity_unconfirmed: "处列头归属未确认",
  cell_low_confidence: "个单元格识别置信度低",
};

const DIAGNOSTIC_SCOPE_PREFIX_LABELS: Record<string, string> = {
  general_public_budget: "一般公共预算",
  government_fund_budget: "政府性基金预算",
  state_capital_budget: "国有资本经营预算",
  fiscal_allocation: "财政拨款收入",
  superior_subsidy_income: "上级补助收入",
  business_income: "事业收入",
  operational_income: "经营收入",
  subsidiary_income: "附属单位上缴收入",
  other_income: "其他收入",
  total_actual: "决算合计",
  basic_actual: "基本支出",
  project_actual: "项目支出",
  income_actual: "收入决算",
  expenditure_actual: "支出决算",
  economic_actual: "经济分类决算",
  to_superior_actual: "上缴上级支出",
  operational_actual: "经营支出",
  subsidiary_actual: "对附属单位补助支出",
  overseas: "因公出国（境）费",
  vehicle_purchase_operation: "公务用车购置及运行费",
  vehicle_purchase: "公务用车购置费",
  vehicle_operation: "公务用车运行费",
  reception: "公务接待费",
  total_budget: "预算合计",
  basic_budget: "基本支出预算",
  project_budget: "项目支出预算",
};

const DIAGNOSTIC_SHORT_TABLE_MAP: Record<string, string> = {
  "1": "收入支出决算总表",
  "2": "收入决算表",
  "3": "支出决算表",
  "4": "财政拨款收入支出决算总表",
  "5": "一般公共预算财政拨款支出决算表",
  "6": "一般公共预算财政拨款基本支出决算表",
  "7": "财政拨款“三公”经费支出决算表",
  "8": "政府性基金预算财政拨款收入支出决算表",
  "9": "国有资本经营预算财政拨款收入支出决算表",
};

const DIAGNOSTIC_BUDGET_SHORT_TABLE_MAP: Record<string, string> = {
  "1": "财务收支预算总表",
  "2": "收入预算总表",
  "3": "支出预算总表",
  "4": "财政拨款收支预算总表",
  "5": "一般公共预算支出功能分类预算表",
  "6": "政府性基金预算支出功能分类预算表",
  "7": "国有资本经营预算支出功能分类预算表",
  "8": "一般公共预算基本支出部门预算经济分类预算表",
  "9": "“三公”经费和机关运行经费预算表",
};

function resolveDiagnosticShortTableKind(
  rawText: string,
  reportKind?: string | null,
): "budget" | "final" | "unknown" {
  const explicit = String(reportKind ?? "").trim().toLowerCase();
  if (explicit.includes("final") || explicit.includes("决算") || /\b(?:fin_|obl-fin-)/i.test(explicit)) return "final";
  if (explicit.includes("budget") || explicit.includes("预算") || /\b(?:bud_|obl-bud-)/i.test(explicit)) return "budget";
  if (/\b(?:BUD_(?:T?[1-9]|0[1-9])|OBL-BUD-)/i.test(rawText)) return "budget";
  if (/\b(?:FIN_(?:T?[1-9]|0[1-9])|OBL-FIN-)/i.test(rawText)) return "final";
  // 决算表名常含“一般公共预算”，因此必须先判“决算”再判“预算”
  if (rawText.includes("决算")) return "final";
  if (rawText.includes("预算")) return "budget";
  return "unknown";
}

function resolveDetailReportKind(detail: JobDetailRecord | null | undefined): "budget" | "final" | "unknown" {
  if (!detail) return "unknown";
  const result = isRecord(detail.result) ? detail.result : {};
  const meta = isRecord(result.meta) ? result.meta : {};
  const raw = String(
    detail.report_kind ?? result.report_kind ?? detail.doc_type ?? result.doc_type ?? meta.doc_type ?? "",
  ).trim().toLowerCase();
  if (raw.includes("final") || raw.includes("决算")) return "final";
  if (raw.includes("budget") || raw.includes("预算")) return "budget";
  return "unknown";
}

function humanizeDiagnosticMessage(rawText: string, reportKind?: string | null): string {
  const tableKind = resolveDiagnosticShortTableKind(rawText, reportKind);
  const head = rawText.split(/[；;]\s*结构[：:]/u, 1)[0] ?? rawText;
  return head
    .replace(/\{[^{}]*'([a-z_]+)'\s*:\s*\d+[^{}]*\}/g, (rawDict) => {
      const parts: string[] = [];
      const pairRe = /'([a-z_]+)'\s*:\s*(\d+)/g;
      let match: RegExpExecArray | null;
      while ((match = pairRe.exec(rawDict)) !== null) {
        const label = DIAGNOSTIC_DICT_LABELS[match[1]];
        if (label) parts.push(`${match[2]} ${label}`);
      }
      return parts.length ? `（${parts.join("，")}）` : "";
    })
    .replace(/(?:table:)?((?:FIN|BUD)_[A-Za-z0-9_]+)/g, (_, code: string) => {
      const name = displayTableName(code);
      return name && name !== code ? `《${name}》` : "";
    })
    .replace(/UNKNOWN_P(\d+)_FOOTER\b/gi, "第 $1 页跨页续表")
    .replace(/UNKNOWN_P(\d+)_[A-Za-z0-9_]+/gi, "第 $1 页未识别表格")
    .replace(/单元格\s*[0-9a-f]{8,}:r(\d+)c(\d+)/gi, "第$1行第$2列单元格")
    .replace(/[0-9a-f]{8,}:r(\d+)c(\d+)/gi, "第$1行第$2列单元格")
    .replace(/科目total\/([a-z_]+)/gi, (_, key: string) => {
      const label = MEASURE_LABELS[key] ?? DIAGNOSTIC_SCOPE_PREFIX_LABELS[key] ?? key;
      return `合计行的「${label}」`;
    })
    .replace(/科目total\b/gi, "合计行")
    .replace(/(?<![A-Za-z0-9_])([0-9A-Za-z\u4e00-\u9fff]+)\/(total_actual|basic_actual|project_actual|income_actual|expenditure_actual|economic_actual|fiscal_allocation|superior_subsidy_income|business_income|operational_income|subsidiary_income|other_income|to_superior_actual|operational_actual|subsidiary_actual|overseas|vehicle_purchase_operation|vehicle_purchase|vehicle_operation|reception|general_public_budget|government_fund_budget|state_capital_budget|total_budget|basic_budget|project_budget)\b/gi, (_, prefix: string, key: string) => {
      const label = MEASURE_LABELS[key] ?? DIAGNOSTIC_SCOPE_PREFIX_LABELS[key] ?? key;
      return `${prefix}的「${label}」`;
    })
    .replace(/(?<![A-Za-z0-9_])(total_actual|basic_actual|project_actual|income_actual|expenditure_actual|economic_actual|fiscal_allocation|superior_subsidy_income|business_income|operational_income|subsidiary_income|other_income|to_superior_actual|operational_actual|subsidiary_actual|overseas|vehicle_purchase_operation|vehicle_purchase|vehicle_operation|reception|general_public_budget|government_fund_budget|state_capital_budget|total_budget|basic_budget|project_budget)(?!\/(?:决算|预算))(?![A-Za-z0-9_])/gi, (_, key: string) => {
      const label = MEASURE_LABELS[key] ?? DIAGNOSTIC_SCOPE_PREFIX_LABELS[key] ?? key;
      return `「${label}」`;
    })
    .replace(/(?<=表)\s*[（(](?:BUD_)?T([1-9])[)）]/g, "")
    .replace(/\bT([1-9])(?=[^\dA-Za-z_]|$)/g, (match, num: string) => {
      if (tableKind === "budget") {
        const name = DIAGNOSTIC_BUDGET_SHORT_TABLE_MAP[num];
        return name ? `《${name}》` : `表${num}`;
      }
      if (tableKind === "final") {
        const name = DIAGNOSTIC_SHORT_TABLE_MAP[num];
        return name ? `《${name}》` : `表${num}`;
      }
      return match;
    })
    .replace(/\b(overseas|reception)\/(?=决算|预算)/gi, (_, key: string) =>
      DIAGNOSTIC_SCOPE_PREFIX_LABELS[key.toLowerCase()] ?? key,
    )
    .replace(/([A-Za-z]+_[A-Za-z0-9_]*)\/(?=决算|预算)/g, (_, key: string) =>
      DIAGNOSTIC_SCOPE_PREFIX_LABELS[key] ?? "",
    )
    .replace(/([A-Za-z]+_[A-Za-z0-9_]*)\//g, (_, key: string) =>
      DIAGNOSTIC_SCOPE_PREFIX_LABELS[key] ?? "",
    )
    .replace(/\btotal的/g, "合计行的")
    .replace(/（ambiguous）/g, "（原件数字重叠或存在歧义）")
    .replace(/\s{2,}/g, " ")
    .trim();
}

export const REVIEW_REASON_TITLES: Record<string, string> = {
  table_reading_incomplete: "部分表格读取未完成",
  fact_identity_incomplete: "部分数据身份不完整",
  low_page_coverage: "部分页面未覆盖",
  scanned_pages_detected: "存在扫描页",
  unknown_report_kind: "报告类型未识别",
  unknown_report_year: "报告年度未识别",
  ai_assist_required_but_failed: "语义复核未完成",
  ai_not_run: "大模型检查未执行",
  ai_failed: "大模型检查未完整完成",
  evidence_incomplete_findings: "大模型发现证据不足",
  correction_overlay_incomplete: "人工校正未完全生效",
  structured_ingest_failed: "结构化保存失败",
  missing_required_table: "核心表未识别",
  ambiguous_table_schema: "表结构识别存在歧义",
  fact_materialization_empty: "表格未生成可用事实",
  rule_evidence_incomplete: "规则问题证据不足",
  rule_execution_error: "部分规则执行异常",
  rules_insufficient_data: "部分规则检查数据不足",
  check_obligations_incomplete: "仍有必查事项未完成",
  rules_not_executed: "部分规则未执行",
  report_type_mismatch: "报告类型不一致",
  org_scope_pending: "材料汇总口径待确认",
};

const STRUCTURED_ACTION_SUGGESTIONS: Record<string, string> = {
  inspect_table_column_mapping: "请核对原始 PDF 对应页的表格标题、列头与金额列对齐关系（重点检查跨页续表及表头延续是否完整）。",
  inspect_original_table_reading: "请核对原始 PDF 对应页的表格区域，确认单元格内容及数字是否完整提取。",
  inspect_original_cell_identity: "请核对原始 PDF 中该金额所属的科目编码、科目名称及列归属是否正确。",
  correct_original_number_format: "请核对原始 PDF 对应页的金额格式（如重复小数点或异常分隔符），必要时以原文为准补正。",
  review_table_title_and_headers: "请核对原始 PDF 对应页的表格标题和表头，确认其属于哪张核心表或附表。",
};

export function displayReviewReasonTitle(code: unknown): string {
  const raw = String(code ?? "").trim();
  if (!raw) return "处理状态说明";
  return REVIEW_REASON_TITLES[raw] ?? raw;
}

export function displayRecommendedAction(action: unknown, fallback = "核对原始材料后确认。"): string {
  const raw = String(action ?? "").trim();
  if (!raw) return fallback;
  return STRUCTURED_ACTION_SUGGESTIONS[raw] ?? raw;
}

export function displayTableName(value: unknown): string {
  const raw = String(value ?? "").trim();
  if (!raw) return raw;
  if (TABLE_CODE_LABELS[raw]) return TABLE_CODE_LABELS[raw];
  const footerMatch = /^UNKNOWN_P(\d+)_FOOTER$/i.exec(raw);
  if (footerMatch) return `第 ${footerMatch[1]} 页跨页续表`;
  const unknownMatch = /^UNKNOWN_P(\d+)_[A-Za-z0-9_]+$/i.exec(raw);
  if (unknownMatch) return `第 ${unknownMatch[1]} 页未识别表格`;
  return raw;
}

function displayMeasureName(value: unknown): string {
  const raw = String(value ?? "").trim();
  return MEASURE_LABELS[raw] ?? raw;
}

export interface OrganizationRecord {
  id: string;
  name: string;
  level: string;
  level_name?: string;
  parent_id: string | null;
  children?: OrganizationRecord[];
  job_count?: number;
  issue_count?: number;
}

export interface JobSummaryRecord {
  job_id: string;
  filename?: string;
  status?: string;
  progress?: number;
  created_ts?: number;
  updated_ts?: number;
  /** 来自当前分析结果的真实结束时间，不能用 updated_ts 代替。 */
  analysis_finished_ts?: number | null;
  ts?: number;
  report_year?: number | null;
  report_kind?: "budget" | "final" | "unknown";
  doc_type?: string | null;
  issue_total?: number;
  review_issue_total?: number;
  review_candidate_total?: number;
  tip_total?: number;
  review_notice_total?: number;
  /** 审核台两个页签的条数（后端 review_queue_counts）；旧摘要可能没有。 */
  queue_required_total?: number;
  queue_reference_total?: number;
  /** 内部未完成检查条数；只作覆盖统计，不再计入 queue_required_total。 */
  queue_obligation_total?: number;
  queue_unfinished_check_total?: number;
  queue_unfinished_location_total?: number;
  queue_unfinished_blocking_location_total?: number;
  queue_unfinished_blocking_check_total?: number;
  queue_unfinished_blocking_affected_total?: number;
  queue_unfinished_covered_location_total?: number;
  queue_unfinished_notice_location_total?: number;
  queue_candidate_total?: number;
  queue_degraded_total?: number;
  queue_tip_total?: number;
  queue_notice_total?: number;
  issue_error?: number;
  issue_warn?: number;
  issue_info?: number;
  merged_issue_total?: number;
  review_item_count?: number;
  organization_id?: string | null;
  organization_name?: string | null;
  organization_level?: string | null;
  organization_match_type?: string | null;
  use_local_rules?: boolean | null;
  use_ai_assist?: boolean | null;
  structured_ingest_status?: string | null;
  structured_tables_count?: number | null;
  structured_recognized_tables?: number | null;
  structured_facts_count?: number | null;
  structured_table_data_count?: number | null;
  structured_line_item_count?: number | null;
  quality_status?: "complete" | "degraded" | "review_required" | string | null;
  analysis_conclusion?: "findings_detected" | "no_findings" | "incomplete" | "analysis_error" | string | null;
  review_reasons?: unknown;
  page_count?: number | null;
  page_coverage?: number | null;
  scanned_page_count?: number | null;
  stage?: string | null;
  /** 前置修复 2：任务总耗时（毫秒）。finished_at-started_at 优先，elapsed_ms.total 兜底；
   *  两者都拿不到时为 null（历史任务常见），UI 必须显示"—"，不得显示 0 或估算值。 */
  elapsed_ms?: number | null;
  /** 结构化入库的报告编号（ps_sync.report_id），Task 6 元数据 tab 展示用。 */
  structured_report_id?: string | null;
  [key: string]: unknown;
}

export interface StructuredIngestRecord {
  status?: string;
  tables_count?: number;
  recognized_tables?: number;
  facts_count?: number;
  review_item_count?: number;
  low_confidence_item_count?: number;
  review_items?: StructuredReviewItem[];
  document_profile?: string;
  document_version_id?: number;
  ps_sync?: {
    report_id?: string;
    table_data_count?: number;
    line_item_count?: number;
    match_mode?: string;
  };
  [key: string]: unknown;
}

export interface StructuredReviewItem {
  id?: string | null;
  type?: string | null;
  severity?: string | null;
  table_code?: string | null;
  page?: number | null;
  page_number?: number | null;
  message?: string | null;
  recommended_action?: string | null;
}

export interface JobDetailRecord extends JobSummaryRecord {
  job_id: string;
  filename?: string;
  doc_type?: string | null;
  result?: Record<string, unknown>;
  structured_ingest?: StructuredIngestRecord;
  ignored_issue_ids?: string[];
  organization_match_confidence?: number | null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function toNumber(value: unknown, fallback = 0): number {
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : fallback;
}

function escapeXml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function truncatePreviewText(value: string, maxLength: number): string {
  const text = value.trim();
  if (text.length <= maxLength) {
    return text;
  }
  return `${text.slice(0, Math.max(1, maxLength - 1)).trim()}…`;
}

function splitPreviewText(value: string, lineLength: number, maxLines: number): string[] {
  const text = truncatePreviewText(value, lineLength * maxLines);
  if (!text) {
    return [];
  }

  const lines: string[] = [];
  let remaining = text;

  while (remaining && lines.length < maxLines) {
    if (remaining.length <= lineLength || lines.length === maxLines - 1) {
      lines.push(remaining.trim());
      break;
    }

    let breakpoint = remaining.lastIndexOf(" ", lineLength);
    if (breakpoint < Math.floor(lineLength * 0.6)) {
      breakpoint = lineLength;
    }

    lines.push(remaining.slice(0, breakpoint).trim());
    remaining = remaining.slice(breakpoint).trim();
  }

  return lines.filter(Boolean);
}

function renderSvgTextLines(
  lines: string[],
  options: {
    x: number;
    y: number;
    lineHeight: number;
    fontSize: number;
    fill: string;
    fontWeight?: string;
  },
): string {
  return lines
    .map(
      (line, index) => `
        <text
          x="${options.x}"
          y="${options.y + index * options.lineHeight}"
          fill="${options.fill}"
          font-size="${options.fontSize}"
          ${options.fontWeight ? `font-weight="${options.fontWeight}"` : ""}
          font-family="Microsoft YaHei, Arial, sans-serif"
        >${escapeXml(line)}</text>`,
    )
    .join("");
}

export function normalizeTimestamp(value: unknown): number | null {
  const numeric = Number(value);
  if (!Number.isFinite(numeric) || numeric <= 0) {
    return null;
  }
  return numeric > 1_000_000_000_000 ? numeric : numeric * 1000;
}

export function formatDateTime(value: unknown): string {
  const timestamp = normalizeTimestamp(value);
  if (!timestamp) {
    return "--";
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(new Date(timestamp));
}

export function normalizeUiTaskStatus(value: unknown): Task["status"] {
  const normalized = String(value ?? "").trim().toLowerCase();
  // review_required 必须先判：它是独立终态，既不是 completed 也不是 failed。
  // 归到 completed 会重演"虚假成功"，归到 failed 会误报分析失败。
  if (["review_required", "review", "needs_review"].includes(normalized)) {
    return "review_required";
  }
  // uploaded/pending_analysis 是"已上传、分析未启动"的静止态，必须先于
  // 兜底分支识别：兜底会把一切未知状态归为 analyzing（那会让"还没开始分析"
  // 伪装成"正在分析"，重演本批修复要消除的虚假进度）。
  if (["uploaded", "pending_analysis"].includes(normalized)) {
    return "pending_analysis";
  }
  // degraded 仍归 completed（结论有效），由 qualityStatus 携带降级标记
  if (["done", "completed", "complete", "success", "succeeded", "degraded"].includes(normalized)) {
    return "completed";
  }
  if (["failed", "error", "failure", "cancelled", "canceled"].includes(normalized)) {
    return "failed";
  }
  return "analyzing";
}

/** 任务是否已跑完（含需复核）。用于区分"还在跑"与"跑完但结论不可交付"。 */
export function isUiTaskFinished(status: Task["status"]): boolean {
  return status === "completed" || status === "review_required" || status === "failed";
}

export function normalizeUiQualityStatus(
  value: unknown,
): NonNullable<Task["qualityStatus"]> | undefined {
  const normalized = String(value ?? "").trim().toLowerCase();
  if (normalized === "complete" || normalized === "degraded" || normalized === "review_required") {
    return normalized;
  }
  return undefined;
}

export function normalizeAnalysisConclusion(
  value: unknown,
): NonNullable<Task["analysisConclusion"]> | undefined {
  const normalized = String(value ?? "").trim().toLowerCase();
  if (
    normalized === "findings_detected" ||
    normalized === "no_findings" ||
    normalized === "incomplete" ||
    normalized === "analysis_error"
  ) {
    return normalized;
  }
  return undefined;
}

/** 把后端 review_reasons（对象数组）压成可直接展示的中文文案列表。 */
export function extractReviewReasonMessages(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((item) => {
      if (typeof item === "string") {
        return item.trim();
      }
      if (isRecord(item)) {
        return String(item.message ?? item.code ?? "").trim();
      }
      return "";
    })
    .filter(Boolean);
}

/**
 * 任务状态的展示文案与色调。集中在这里，避免各页面各写一套导致
 * review_required 在某些页面被显示成"失败"。
 */
export function getUiTaskStatusMeta(
  job: Pick<JobSummaryRecord, "status" | "quality_status">,
): { status: Task["status"]; label: string; tone: "green" | "orange" | "red" | "blue" } {
  const status = normalizeUiTaskStatus(job.status);
  if (status === "pending_analysis") {
    // 待分析是静止态：文案不得暗示"正在处理"（严禁"分析中/处理中"类措辞）。
    return { status, label: "待分析", tone: "blue" };
  }
  if (status === "review_required") {
    return { status, label: "需人工复核", tone: "orange" };
  }
  if (status === "failed") {
    return { status, label: "失败", tone: "red" };
  }
  if (status === "completed") {
    if (normalizeUiQualityStatus(job.quality_status) === "degraded") {
      return { status, label: "完成（部分降级）", tone: "orange" };
    }
    return { status, label: "已完成", tone: "green" };
  }
  return { status, label: "执行中", tone: "blue" };
}

export function getDisplayIssueTotal(
  job: Pick<JobSummaryRecord, "review_issue_total" | "review_candidate_total" | "merged_issue_total" | "issue_total" | "review_item_count">,
): number {
  const hasReviewCounts =
    (typeof job.review_issue_total === "number" && Number.isFinite(job.review_issue_total))
    || (typeof job.review_candidate_total === "number" && Number.isFinite(job.review_candidate_total));
  if (hasReviewCounts) {
    // Queue totals include source-verified findings and findings that still need
    // source verification. The detail view labels the latter separately, but
    // omitting them here made many non-empty documents appear to have 0 issues.
    return toNumber(job.review_issue_total, 0) + toNumber(job.review_candidate_total, 0);
  }
  const merged = Number(job.merged_issue_total);
  const ruleAndAiTotal = Number.isFinite(merged) ? merged : toNumber(job.issue_total, 0);
  // 结构化识别项属于技术诊断，不计入业务问题总数。
  return ruleAndAiTotal;
}

export function getHighRiskCount(job: Pick<JobSummaryRecord, "issue_error">): number {
  return toNumber(job.issue_error, 0);
}

function resolvePipelineStepStatus(job: JobSummaryRecord, structured: StructuredIngestRecord) {
  const taskStatus = normalizeUiTaskStatus(job.status);
  const stage = String(job.stage ?? "").trim().toLowerCase();
  const structuredStatus = String(structured.status ?? job.structured_ingest_status ?? "")
    .trim()
    .toLowerCase();
  // review_required 是"跑完了但结论不可交付"，解析/抽取等步骤确实已完成，
  // 不能因为不等于 completed 就把整条流水线显示成未开始。
  const isCompleted = taskStatus === "completed" || taskStatus === "review_required";
  const isRunning = taskStatus === "analyzing";

  const parse: Task["pipeline"]["parse"] =
    isCompleted || isRunning || stage === "parse" ? "done" : "pending";
  const extract: Task["pipeline"]["extract"] =
    structuredStatus === "done"
      ? "done"
      : isRunning || stage === "extract"
        ? "processing"
        : isCompleted
          ? "done"
          : "pending";
  const review: Task["pipeline"]["review"] =
    isCompleted
      ? "done"
      : isRunning || stage === "review"
        ? "processing"
        : "pending";
  const report: Task["pipeline"]["report"] =
    isCompleted
      ? "done"
      : isRunning || stage === "report"
        ? "processing"
        : "pending";

  return { parse, extract, review, report };
}

export function selectStructuredForJob(job: JobSummaryRecord, structured?: StructuredIngestRecord): StructuredIngestRecord {
  const revision = displayedAnalysisRevision(job);
  const embedded = isRecord(job.structured_ingest) ? job.structured_ingest as StructuredIngestRecord : undefined;
  const snapshotRevision = (value?: StructuredIngestRecord) => {
    const snapshot = value?.fact_snapshot;
    return isRecord(snapshot) ? fileAnalysisRevision(snapshot.revision_id) : undefined;
  };
  if (revision && (isRecord(job.fact_snapshot) || snapshotRevision(embedded) || snapshotRevision(structured))) {
    if (snapshotRevision(embedded) === revision) return embedded!;
    if (snapshotRevision(structured) === revision) return structured!;
    return {}; // 两次请求恰好跨过发布时刻，不能把另一版复核项混进来。
  }
  if (structured && Object.keys(structured).length > 0) {
    return structured;
  }
  if (isRecord(job.structured_ingest)) {
    return job.structured_ingest as StructuredIngestRecord;
  }
  return {};
}

const getStructuredPayload = selectStructuredForJob;

function stripFileExtension(filename: string): string {
  return filename.replace(/\.[^.]+$/u, "").trim();
}

function getFallbackSubjectName(filename: string): string {
  const withoutExtension = stripFileExtension(filename);
  const stripped = withoutExtension
    .replace(/[ _-]+/gu, "")
    .replace(/20\d{2}年?/gu, "")
    .replace(/(部门|单位)?(预算|决算)/gu, "")
    .trim();

  return stripped || withoutExtension;
}

export function inferReportSubjectType(
  job: Pick<JobSummaryRecord, "organization_level" | "doc_type" | "filename">,
): "department" | "unit" {
  const organizationLevel = String(job.organization_level ?? "").trim().toLowerCase();
  if (organizationLevel === "unit") {
    return "unit";
  }
  if (organizationLevel === "department") {
    return "department";
  }

  const hintText = `${String(job.doc_type ?? "")} ${String(job.filename ?? "")}`.toLowerCase();
  if (hintText.includes("单位") || hintText.includes("unit")) {
    return "unit";
  }
  if (hintText.includes("部门") || hintText.includes("department")) {
    return "department";
  }

  return "department";
}

/**
 * 报告类型标签。unknown 一律显示为"待复核"，绝不猜成"预算"——
 * 猜错类型会让使用者以为系统已按预算口径审过（缺口 P1-05）。
 *
 * 此前这里还有一个 getReportLabel（unknown→"预算"）和一个
 * getDisplayReportLabel（unknown→"类型待确认"），三份并存且口径不一致，
 * 现已合并为这一个唯一实现。
 */
export function resolveReportLabel(
  reportKind: JobSummaryRecord["report_kind"],
  subjectType: "department" | "unit",
): string {
  const subjectLabel = subjectType === "unit" ? "单位" : "部门";
  if (reportKind === "final") {
    return `${subjectLabel}决算`;
  }
  if (reportKind === "budget") {
    return `${subjectLabel}预算`;
  }
  return `${subjectLabel}待复核`;
}

export function formatJobDisplayName(
  job: Pick<
    JobSummaryRecord,
    "job_id" | "filename" | "organization_name" | "organization_level" | "report_year" | "report_kind" | "doc_type"
  >,
): string {
  const rawFilename = String(job.filename ?? "").trim();
  if (job.report_kind === "unknown" && rawFilename) {
    return rawFilename;
  }
  const subjectName =
    String(job.organization_name ?? "").trim() ||
    getFallbackSubjectName(rawFilename) ||
    String(job.job_id ?? "").trim() ||
    "未命名报告";
  const reportYear =
    typeof job.report_year === "number" && job.report_year > 0 ? String(job.report_year) : "";
  const reportLabel = resolveReportLabel(job.report_kind, inferReportSubjectType(job));

  return `${subjectName}${reportYear}${reportLabel}`;
}

export function toUiTask(job: JobSummaryRecord, structuredInput?: StructuredIngestRecord): Task {
  const structured = getStructuredPayload(job, structuredInput);
  const reportYear =
    typeof job.report_year === "number" && job.report_year > 0
      ? String(job.report_year)
      : "--";
  const taskStatus = normalizeUiTaskStatus(job.status);
  const reportLabel = resolveReportLabel(job.report_kind, inferReportSubjectType(job));
  const syncStatus =
    String(structured.status ?? job.structured_ingest_status ?? "")
      .trim()
      .toLowerCase() === "done"
      ? "synced"
      : "pending";

  const task = {
    id: job.job_id,
    filename: String(job.filename ?? job.job_id ?? "未命名文件"),
    department: String(job.organization_name ?? "未关联单位"),
    departmentId: job.organization_id ? String(job.organization_id) : undefined,
    year: reportYear,
    type: job.report_kind === "final" ? "final" : "budget",
    status: taskStatus,
    problemCount: getDisplayIssueTotal(job),
    highRiskCount: getHighRiskCount(job),
    updatedAt: formatDateTime(job.updated_ts ?? job.ts),
    version: 1,
    pipeline: resolvePipelineStepStatus(job, structured),
    structuredData: {
      tables: toNumber(structured.tables_count ?? job.structured_tables_count, 0),
      facts: toNumber(structured.facts_count ?? job.structured_facts_count, 0),
      psTables: toNumber(
        structured.ps_sync?.table_data_count ?? job.structured_table_data_count,
        0,
      ),
      psRows: toNumber(
        structured.ps_sync?.line_item_count ?? job.structured_line_item_count,
        0,
      ),
      syncStatus,
    },
  } as Task;

  task.filename = formatJobDisplayName(job);
  task.department = String(job.organization_name ?? "未关联单位");
  task.reportLabel = reportLabel;
  task.qualityStatus = normalizeUiQualityStatus(job.quality_status);
  task.analysisConclusion = normalizeAnalysisConclusion(job.analysis_conclusion);
  task.reviewReasons = extractReviewReasonMessages(job.review_reasons);
  const revision = displayedAnalysisRevision(job);
  if (revision) task.analysisRevision = revision;

  return task;
}

function inferProblemCategory(issue: Record<string, unknown>): string {
  if (issue.source === "structured_ingest") return "结构化识别复核";
  return issueCategory({
    ruleId: String(issue.rule_id ?? issue.rule ?? ""),
    title: String(issue.title ?? ""),
    description: String(issue.message ?? ""),
    source: String(issue.source ?? ""),
  }).label;
}

function mapSeverity(value: unknown): Problem["severity"] {
  return normalizeSeverityCode(value);
}

function getPageNumber(issue: Record<string, unknown>): number | undefined {
  const location = isRecord(issue.location) ? issue.location : null;
  const page = toNumber(issue.physical_page ?? issue.page_number ?? location?.page ?? issue.page);
  return page > 0 ? page : undefined;
}

/** 页码、框和引文必须来自同一个定位对象，不能把另一页的框嫁接到首条证据。 */
export function resolveIssueAnchor(issue: Record<string, unknown>): {
  page?: number; bbox?: number[]; evidence: Record<string, unknown> | null;
} {
  const location = isRecord(issue.location) ? issue.location : {};
  const evidence = Array.isArray(issue.evidence) ? issue.evidence.filter(isRecord) : [];
  if (issue.source === "ai" && issue.source_binding_status === "unresolved") {
    return { evidence: evidence[0] ?? null };
  }
  const isExact = (item: Record<string, unknown>) =>
    ["exact_cell", "exact_span"].includes(String(item.location_level ?? ""))
    && item.verification_status === "verified"
    && Array.isArray(item.bbox) && item.bbox.length === 4;
  const root = { ...location, ...issue,
    bbox: issue.bbox ?? location.bbox,
    location_level: issue.location_level ?? location.location_level,
    verification_status: issue.verification_status ?? location.verification_status,
  };
  const page = getPageNumber(issue);
  if (page && isExact(root)) {
    const matching = evidence.find((item) => getPageNumber({ ...item, page_number: item.physical_page ?? item.page }) === page
      && JSON.stringify(item.bbox) === JSON.stringify(root.bbox));
    return { page, bbox: (root.bbox as unknown[]).map(Number), evidence: matching ?? null };
  }
  const exact = evidence.find((item) => isExact(item) && toNumber(item.physical_page ?? item.page) > 0);
  const anchor = exact ?? evidence.find((item) => toNumber(item.physical_page ?? item.page) > 0);
  if (anchor) return {
    page: toNumber(anchor.physical_page ?? anchor.page),
    bbox: exact ? (exact.bbox as unknown[]).map(Number) : undefined,
    evidence: anchor,
  };
  return { page, evidence: evidence[0] ?? null };
}

export function resolveProblemLocation(issue: Record<string, unknown>, page?: number): string {
  const location = isRecord(issue.location) ? issue.location : {};
  if (location.table_name) {
    return `定位表：${String(location.table_name)}`;
  }
  if (location.table) {
    return `定位表：${String(location.table)}`;
  }
  if (location.section) {
    return `定位章节：${String(location.section)}`;
  }
  return page ? `第 ${page} 页` : "当前无法定位页码";
}

export function createEvidencePreviewDataUrl(
  title: string,
  snippet: string,
  page: number | undefined,
  location: string,
): string {
  const titleLines = splitPreviewText(title, 18, 2);
  const snippetLines = splitPreviewText(snippet || "暂无可用证据", 28, 2);
  const locationLine = truncatePreviewText(location, 34);
  const svg = `
    <svg xmlns="http://www.w3.org/2000/svg" width="900" height="520" viewBox="0 0 900 520">
      <defs>
        <linearGradient id="bg" x1="0%" x2="100%" y1="0%" y2="100%">
          <stop offset="0%" stop-color="#f8fafc" />
          <stop offset="100%" stop-color="#eef2ff" />
        </linearGradient>
      </defs>
      <rect width="900" height="520" fill="url(#bg)" />
      <rect x="52" y="46" width="796" height="428" rx="24" fill="#ffffff" stroke="#e2e8f0" stroke-width="2" />
      <rect x="702" y="60" width="124" height="42" rx="21" fill="#eef2ff" stroke="#c7d2fe" stroke-width="2" />
      <rect x="96" y="156" width="708" height="168" rx="22" fill="#f8fafc" stroke="#e2e8f0" stroke-width="2" />
      <rect x="130" y="190" width="430" height="18" rx="9" fill="#e2e8f0" />
      <rect x="130" y="224" width="612" height="18" rx="9" fill="#e2e8f0" />
      <rect x="130" y="258" width="560" height="18" rx="9" fill="#e2e8f0" />
      ${renderSvgTextLines(titleLines, { x: 96, y: 98, lineHeight: 38, fontSize: 28, fill: "#0f172a", fontWeight: "700" })}
      ${renderSvgTextLines(snippetLines, { x: 96, y: 340, lineHeight: 34, fontSize: 24, fill: "#475569" })}
      ${renderSvgTextLines([locationLine], { x: 96, y: 408, lineHeight: 28, fontSize: 20, fill: "#64748b" })}
      <text x="764" y="88" text-anchor="middle" fill="#1d4ed8" font-size="20" font-weight="700" font-family="Microsoft YaHei, Arial, sans-serif">${page ? `第 ${page} 页` : "待人工定位"}</text>
    </svg>
  `.trim();

  return `data:image/svg+xml;charset=UTF-8,${encodeURIComponent(svg)}`;
}

function collectLegacyIssues(result: Record<string, unknown>): Record<string, unknown>[] {
  if (isRecord(result.issues)) {
    if (Array.isArray(result.issues.all)) {
      return result.issues.all.filter(isRecord);
    }

    return [
      ...(Array.isArray(result.issues.error) ? result.issues.error.filter(isRecord) : []),
      ...(Array.isArray(result.issues.warn) ? result.issues.warn.filter(isRecord) : []),
      ...(Array.isArray(result.issues.info) ? result.issues.info.filter(isRecord) : []),
    ];
  }

  if (Array.isArray(result.issues)) {
    return result.issues.filter(isRecord);
  }

  return [];
}

function dedupeIssuesById(issues: Record<string, unknown>[]): Record<string, unknown>[] {
  const deduped: Record<string, unknown>[] = [];
  const seen = new Set<string>();

  for (const issue of issues) {
    const issueId = String(issue.id ?? "").trim();
    if (issueId) {
      if (seen.has(issueId)) {
        continue;
      }
      seen.add(issueId);
    }
    deduped.push(issue);
  }

  return deduped;
}

function collectDisplayIssues(result: Record<string, unknown>): Record<string, unknown>[] {
  const aiFindings = Array.isArray(result.ai_findings) ? result.ai_findings.filter(isRecord) : [];
  const ruleFindings = Array.isArray(result.rule_findings) ? result.rule_findings.filter(isRecord) : [];
  const sourceIssues = dedupeIssuesById([...aiFindings, ...ruleFindings]);
  const merged = isRecord(result.merged) ? result.merged : {};
  const mergedIds = Array.isArray(merged.merged_ids)
    ? merged.merged_ids.map((item) => String(item ?? "").trim()).filter(Boolean)
    : [];

  if (merged.merge_policy_version === "fact-check-relation-v1") {
    const issueById = new Map<string, Record<string, unknown>>();
    for (const issue of sourceIssues) {
      const issueId = String(issue.id ?? "").trim();
      if (issueId && !issueById.has(issueId)) issueById.set(issueId, issue);
    }
    return dedupeIssuesById(
      mergedIds.map((mergedId) => issueById.get(mergedId)).filter(isRecord),
    );
  }

  if (mergedIds.length > 0 && sourceIssues.length > 0) {
    const issueById = new Map<string, Record<string, unknown>>();
    for (const issue of sourceIssues) {
      const issueId = String(issue.id ?? "").trim();
      if (issueId && !issueById.has(issueId)) {
        issueById.set(issueId, issue);
      }
    }

    const mergedIssues: Record<string, unknown>[] = [];
    const seen = new Set<string>();
    for (const mergedId of mergedIds) {
      if (seen.has(mergedId)) {
        continue;
      }
      const issue = issueById.get(mergedId);
      if (!issue) {
        continue;
      }
      seen.add(mergedId);
      mergedIssues.push(issue);
    }

    if (mergedIssues.length > 0) {
      return mergedIssues;
    }
  }

  const legacyIssues = collectLegacyIssues(result);
  if (legacyIssues.length > 0) {
    return dedupeIssuesById(legacyIssues);
  }

  if (sourceIssues.length > 0) {
    return sourceIssues;
  }

  return [];
}

function collectStructuredReviewIssues(detail: JobDetailRecord): Record<string, unknown>[] {
  const structured = getStructuredPayload(detail, detail.structured_ingest);
  const reviewItems = Array.isArray(structured.review_items)
    ? structured.review_items.filter(isRecord)
    : [];

  return reviewItems.map((item, index) => {
    const cells = Array.isArray(item.cells) ? item.cells.filter(isRecord) : [];
    const firstCellPage = cells.map((cell) => toNumber(cell.page)).find((value) => value > 0) ?? 0;
    const rawPage = toNumber(
      item.page
      ?? item.page_number
      ?? (Array.isArray(item.page_numbers) ? item.page_numbers[0] : undefined)
      ?? firstCellPage,
    );
    const page = rawPage > 0 ? Math.floor(rawPage) : undefined;
    const tableCode = String(item.table_code ?? "").trim();
    const itemType = String(item.type ?? "review").trim() || "review";
    const rawId = String(item.id ?? "").trim();
    // id 合成仍用原始表代码，与后端 review_problem_set 逐字一致；只有标题换成中文表名。
    const id = rawId || `${detail.job_id}:structured-review:${itemType}:${tableCode || "document"}:${page ?? "unlocated"}:${index + 1}`;
    const title = tableCode
      ? `表格识别待复核：${displayTableName(tableCode)}`
      : "表格识别待复核";
    const message = String(item.message ?? "该项材料识别结果需要人工确认后再作为审校依据。").trim();
    const location: Record<string, unknown> = {};
    if (page) {
      location.page = page;
    }
    if (tableCode) {
      location.table = tableCode;
    }
    const tableRefs = cells.flatMap((cell, cellIndex) => {
      const cellPage = toNumber(cell.page ?? page);
      if (cellPage <= 0) return [];
      const bbox = Array.isArray(cell.bbox) && cell.bbox.length === 4 ? cell.bbox.map((v) => Number(v)) : undefined;
      return [{
        role: "待复核表格单元格",
        page: Math.floor(cellPage),
        table: tableCode,
        value: cell.raw_text == null ? undefined : String(cell.raw_text),
        bbox,
        location_level: bbox ? "exact_cell" : "region",
        verification_status: bbox ? "verified" : "unverified",
        index: cellIndex,
      }];
    });
    if (tableRefs.length > 0) {
      location.table_refs = tableRefs;
    }

    return {
      id,
      source: "structured_ingest",
      review_kind: "review_notice",
      rule_id: `STRUCTURED-${itemType.toUpperCase()}`,
      severity: String(item.severity ?? "manual_review"),
      title,
      message,
      location,
      evidence: [],
      suggestion: displayRecommendedAction(
        item.recommended_action,
        "核对原始 PDF 对应页的表格标题、金额和单位后确认。",
      ),
    };
  });
}

function collectReviewReportManualIssues(reviewReport: Record<string, unknown>): Record<string, unknown>[] {
  const manualItems = Array.isArray(reviewReport.manual_review)
    ? reviewReport.manual_review.filter(isRecord)
    : [];
  return manualItems.flatMap((item, index) => {
    const recordType = String(item.record_type ?? "review_reason");
    if (recordType === "unfinished_check") return [];
    const isFindingCandidate = recordType === "finding_review_candidate" || recordType === "ai_candidate";
    const candidateFinding = isRecord(item.finding) ? item.finding : {};
    const mergeSides = recordType === "merge_conflict"
      ? [
          { role: "AI", finding: isRecord(item.ai_finding) ? item.ai_finding : {} },
          { role: "规则", finding: isRecord(item.rule_finding) ? item.rule_finding : {} },
        ].filter(({ finding }) => Object.keys(finding).length > 0)
      : [];
    const sideEvidence: Array<Record<string, unknown>> = mergeSides.flatMap(({ role, finding }) =>
      Array.isArray(finding.evidence)
        ? finding.evidence.filter(isRecord).map((evidence, index) => ({
            ...evidence,
            source_side: role,
            source_side_index: index + 1,
          }))
        : [],
    );
    const candidateLocation = isRecord(candidateFinding.location)
      ? candidateFinding.location
      : mergeSides
          .map(({ finding }) => isRecord(finding.location) ? finding.location : null)
          .find((location) => location !== null) ?? {};
    const cells = Array.isArray(item.cells) ? item.cells.filter(isRecord) : [];
    const cellPage = cells.map((cell) => toNumber(cell.page)).find((value) => value > 0) ?? 0;
    const listPage = Array.isArray(item.pages)
      ? item.pages.map((value) => toNumber(value)).find((value) => value > 0) ?? 0
      : Array.isArray(item.page_numbers)
        ? item.page_numbers.map((value) => toNumber(value)).find((value) => value > 0) ?? 0
        : 0;
    const rawPage = toNumber(item.page ?? item.page_number ?? (listPage || cellPage));
    const candidatePage = toNumber(
      candidateFinding.page_number ?? candidateLocation.page,
    );
    const page = rawPage > 0 ? Math.floor(rawPage) : candidatePage > 0 ? Math.floor(candidatePage) : undefined;
    const code = String(item.code ?? "");
    const rawTableCode = String(item.table_code ?? candidateLocation.table ?? "").trim();
    const rawItemTitle = String(item.title ?? "").trim();
    let title: string;
    if (recordType === "review_reason") {
      title = REVIEW_REASON_TITLES[code]
        ?? (rawItemTitle && rawItemTitle !== code ? rawItemTitle : String(item.display_title ?? rawItemTitle ?? code));
    } else if (recordType === "structured_review") {
      if (rawItemTitle.startsWith("结构化识别待复核：") && rawTableCode) {
        title = `表格识别待复核：${displayTableName(rawTableCode)}`;
      } else {
        title = rawItemTitle || (rawTableCode ? `表格识别待复核：${displayTableName(rawTableCode)}` : "表格识别待复核");
      }
    } else {
      title = String(
        item.title ?? candidateFinding.title ?? item.code ?? item.obligation_id ?? "待人工复核事项",
      );
    }
    title = title.trim();
    const message = String(
      item.message ?? candidateFinding.message ?? item.detail ?? item.reason ?? "需人工复核后确认。",
    ).trim();
    const location: Record<string, unknown> = { ...candidateLocation };
    if (page) location.page = page;
    if (item.table_code) location.table = String(item.table_code);
    if (mergeSides.length > 0) {
      const tableRefs = sideEvidence.flatMap((evidence, index) => {
        const evidencePage = toNumber(evidence.page ?? evidence.physical_page);
        if (evidencePage <= 0) return [];
        const locationLevel = String(evidence.location_level ?? "unresolved");
        const verificationStatus = String(evidence.verification_status ?? "unverified");
        const bbox =
          ["exact_cell", "exact_span"].includes(locationLevel)
          && verificationStatus === "verified"
          && Array.isArray(evidence.bbox)
            ? evidence.bbox.map((value) => Number(value))
            : undefined;
        return [{
          role: `${String(evidence.source_side)} 证据 ${String(evidence.source_side_index)}`,
          page: Math.floor(evidencePage),
          table: String(evidence.table ?? ""),
          section: String(evidence.section ?? ""),
          location_level: locationLevel,
          verification_status: verificationStatus,
          bbox,
          index,
        }];
      });
      if (tableRefs.length > 0) location.table_refs = tableRefs;
    } else if (cells.length > 0 && !Array.isArray(location.table_refs)) {
      const cellRefs = cells.flatMap((cell, cellIndex) => {
        const refPage = toNumber(cell.page ?? page);
        if (refPage <= 0) return [];
        const bbox = Array.isArray(cell.bbox) && cell.bbox.length === 4 ? cell.bbox.map((v) => Number(v)) : undefined;
        return [{
          role: "待复核表格单元格",
          page: Math.floor(refPage),
          table: rawTableCode,
          value: cell.raw_text == null ? undefined : String(cell.raw_text),
          bbox,
          location_level: bbox ? "exact_cell" : "region",
          verification_status: bbox ? "verified" : "unverified",
          index: cellIndex,
        }];
      });
      if (cellRefs.length > 0) location.table_refs = cellRefs;
    }
    const id = String(item.id ?? `${recordType}:${item.code ?? item.obligation_id ?? index}`);
    const rawSuggestion = item.suggestion ?? candidateFinding.suggestion ?? item.recommended_action;
    const rawOriginalSeverity = isFindingCandidate ? candidateFinding.severity : undefined;
    return [{
      id,
      source: String(candidateFinding.source ?? (isFindingCandidate ? "ai" : "manual_review")),
      review_kind: isFindingCandidate ? "manual_review" : "review_notice",
      manual_review_type: recordType,
      rule_id: String(candidateFinding.rule_id ?? item.code ?? item.obligation_id ?? recordType.toUpperCase()),
      severity: "manual_review",
      ...(rawOriginalSeverity ? { original_severity: rawOriginalSeverity } : {}),
      title,
      message,
      location,
      page_number: candidateFinding.page_number ?? page,
      bbox: candidateFinding.bbox,
      location_level: candidateFinding.location_level,
      verification_status: candidateFinding.verification_status,
      evidence: Array.isArray(candidateFinding.evidence)
        ? candidateFinding.evidence.filter(isRecord)
        : sideEvidence,
      evidence_status: candidateFinding.evidence_status,
      source_binding_status: candidateFinding.source_binding_status,
      claimed_page_number: candidateFinding.claimed_page_number,
      evidence_missing: candidateFinding.evidence_missing,
      evidence_verification: candidateFinding.evidence_verification,
      // 解释字段必须随候选一起转交；否则复核报告里的 AI 候选会在页面上
      // 只剩一句 message，既看不到当前值/应为值，也丢了“模型声称”提示。
      expected: candidateFinding.expected,
      actual: candidateFinding.actual,
      difference: candidateFinding.difference,
      check: candidateFinding.check,
      table_or_section: candidateFinding.table_or_section,
      amounts_provenance: candidateFinding.amounts_provenance,
      calculation_basis: candidateFinding.calculation_basis,
      suggestion: displayRecommendedAction(rawSuggestion, "核对原始材料后确认。"),
    }];
  });
}

function annotateFindingSources(
  problems: Problem[],
  result: Record<string, unknown>,
): Problem[] {
  const aiFindings = Array.isArray(result.ai_findings) ? result.ai_findings.filter(isRecord) : [];
  const ruleFindings = Array.isArray(result.rule_findings) ? result.rule_findings.filter(isRecord) : [];
  const aiIds = new Set(aiFindings.map((item) => String(item.id ?? "").trim()).filter(Boolean));
  const ruleIds = new Set(ruleFindings.map((item) => String(item.id ?? "").trim()).filter(Boolean));
  const relationByIssueId = new Map<string, string>();
  const merged = isRecord(result.merged) ? result.merged : {};
  const relations = [
    ...(Array.isArray(merged.relations) ? merged.relations.filter(isRecord) : []),
    ...(Array.isArray(result.source_overlap_relations) ? result.source_overlap_relations.filter(isRecord) : []),
  ];
  for (const relation of relations) {
    const aiIssueIds = Array.isArray(relation.ai_issue_ids) ? relation.ai_issue_ids : [];
    const ruleIssueIds = Array.isArray(relation.rule_issue_ids) ? relation.rule_issue_ids : [];
    if (aiIssueIds.length === 0 || ruleIssueIds.length === 0) continue;
    const status = String(relation.status ?? "");
    const label = status === "same_occurrence" ? "共同发现 · 同一处重复用词" : status === "agreement"
      ? "共同发现 · 两侧一致"
      : status === "conflict"
        ? "共同发现 · 结论不一致"
        : status === "ambiguous"
          ? "共同发现 · 关系待核实"
          : status === "execution_error"
            ? "共同发现 · 对照失败"
            : "共同发现";
    for (const id of [...aiIssueIds, ...ruleIssueIds]) {
      const key = String(id ?? "").trim();
      if (key) relationByIssueId.set(key, label);
    }
  }

  return problems.map((problem) => {
    if (problem.commonSourceDetails?.length) {
      return { ...problem, findingSources: ["rule", "ai"], sourceRelationLabel: "共同发现" };
    }
    const relationLabel = relationByIssueId.get(problem.id);
    if (relationLabel) {
      return {
        ...problem,
        findingSources: ["ai", "rule"],
        sourceRelationLabel: relationLabel,
      };
    }
    if (aiIds.has(problem.id) || problem.source === "ai") {
      return { ...problem, findingSources: ["ai"] };
    }
    if (ruleIds.has(problem.id) || problem.source === "rule") {
      return { ...problem, findingSources: ["rule"] };
    }
    return problem;
  });
}

const MACHINE_CODE_AI_TITLE = /^(待人工复核：)?([A-Za-z][A-Za-z0-9_.-]*)$/;

const AI_CODE_TITLE_MAP: Record<string, string> = {
  direction_conflict: "预决算增减方向表述矛盾",
  duplicate_phrase: "重复表述或模板残句",
  duplicate_text: "重复表述或模板残句",
  duplicate_term: "重复表述或模板残句",
  fragment_sentence: "语句不完整或残句",
  sentence_residue: "语句连接异常",
  word_order_error: "语序或统计口径异常",
  wording_residue: "存在明显文字残留",
  performance_rating_sum: "绩效评级数量合计不一致",
  code_subject_consistency: "科目与金额表述一致性待核",
};

/**
 * 旧版 AI 结果里，问题类型不在中文对照表时标题落成了英文机器代码（如“待人工复核：generic”），
 * 并写进了 message 与 display.summary。有检查项名称时改用检查项名称展示；原始记录不改。
 */
function withReadableAiTitle(issue: Record<string, unknown>): Record<string, unknown> {
  if (String(issue.source ?? "") !== "ai") return issue;
  const title = String(issue.title ?? "").trim();
  const match = MACHINE_CODE_AI_TITLE.exec(title);
  const metrics = isRecord(issue.metrics) ? issue.metrics : {};
  const checkName = String(issue.check ?? metrics.check ?? "").trim() || (match ? (AI_CODE_TITLE_MAP[match[2]] ?? "") : "");
  if (!match || !checkName) return issue;
  const readable = `${match[1] ?? ""}${checkName}`;
  // 只有带“待人工复核：”前缀时才在长文本里替换，裸代码可能是别的词的一部分。
  const swap = (value: unknown) => typeof value !== "string" ? value
    : value.trim() === title ? readable
      : match[1] ? value.split(title).join(readable) : value;
  const display = isRecord(issue.display) ? { ...issue.display, summary: swap(issue.display.summary) } : issue.display;
  return { ...issue, title: readable, message: swap(issue.message), display };
}

function readExpenditureContext(value: unknown): Problem["expenditureContext"] {
  if (!isRecord(value) || value.verified !== true || !Array.isArray(value.rows) || !Array.isArray(value.columns)) return undefined;
  const rows = value.rows.filter(isRecord).map((row) => ({
    code: String(row.code ?? ""), name: String(row.name ?? ""),
    rowDifference: String(row.row_difference ?? ""), rowStatus: String(row.row_status ?? ""),
    cells: (Array.isArray(row.cells) ? row.cells.filter(isRecord) : []).map((cell) => ({
      key: String(cell.key ?? ""), indicator: String(cell.indicator ?? ""), value: String(cell.value ?? ""),
      page: Number(cell.page), bbox: Array.isArray(cell.bbox) ? cell.bbox.map(Number) : [],
      blankAsZero: cell.blank_as_zero === true,
    })),
  }));
  if (!rows.length || rows.some((row) => !row.code || row.cells.length < 3 || row.cells.some((cell) =>
    !cell.key || !Number.isInteger(cell.page) || cell.page < 1 || cell.bbox.length !== 4 || !Number.isFinite(Number(cell.value))))) return undefined;
  return { checkedIndicator: String(value.checked_indicator ?? ""), rows,
    columns: value.columns.filter(isRecord).map((column) => ({ indicator: String(column.indicator ?? ""),
      actual: String(column.actual ?? ""), computed: String(column.computed ?? ""),
      difference: String(column.difference ?? ""), status: String(column.status ?? ""),
    })) };
}

function readNarrativeSumGroup(
  loc: Record<string, unknown>,
  fallbackLabel?: string,
): NarrativeSumEvidence | null {
  const calc = isRecord(loc.calculation_evidence) ? loc.calculation_evidence : null;
  const rawList = Array.isArray(calc?.included) && calc.included.length > 0
    ? calc.included
    : Array.isArray(loc.included_items)
      ? loc.included_items
      : [];
  const items: NarrativeSumItemDetail[] = rawList
    .filter(isRecord)
    .map((entry, idx) => {
      const pageNum = toNumber(entry.page);
      const rawKind = String(entry.kind ?? "").trim();
      const kind: "budget" | "final" | undefined =
        rawKind === "budget" || rawKind === "final" ? rawKind : undefined;
      return {
        index: idx + 1,
        kind,
        page: Number.isFinite(pageNum) && pageNum > 0 ? pageNum : undefined,
        span: normalizeEvidenceQuoteText(entry.span ?? entry.quote),
        itemHead: normalizeEvidenceQuoteText(entry.item_head),
        raw: String(entry.raw ?? "").trim(),
        unit: String(entry.unit ?? "").trim() || undefined,
        unitOriginal: String(entry.unit_original ?? "").trim() || undefined,
        valueWan:
          entry.value_wan !== undefined && entry.value_wan !== null && String(entry.value_wan).trim()
            ? String(entry.value_wan).trim()
            : undefined,
      };
    });
  if (items.length === 0) return null;
  const checklist = String(loc.checklist_item ?? "").trim();
  const groupKind: "budget" | "final" | undefined =
    checklist === "C-11"
      ? "budget"
      : checklist === "C-12"
        ? "final"
        : items[0]?.kind;
  const label =
    fallbackLabel
    ?? (groupKind === "budget" ? "年初预算" : groupKind === "final" ? "支出决算" : undefined);
  const includedCountRaw = toNumber(calc?.included_count);
  return {
    kind: groupKind,
    label,
    includedCount:
      Number.isFinite(includedCountRaw) && includedCountRaw > 0
        ? includedCountRaw
        : items.length,
    items,
    subtotalWan: String(calc?.subtotal_wan ?? loc.included_subtotal_wan ?? "").trim() || undefined,
    statedTotalWan: String(calc?.stated_total_wan ?? loc.stated_total_wan ?? "").trim() || undefined,
    differenceWan: String(calc?.difference_wan ?? loc.difference_wan ?? "").trim() || undefined,
  };
}

function readNarrativeSumEvidences(rawLocation: Record<string, unknown>): NarrativeSumEvidence[] | undefined {
  const groups: NarrativeSumEvidence[] = [];
  if (Array.isArray(rawLocation.detail_sum_checks) && rawLocation.detail_sum_checks.length > 0) {
    for (const check of rawLocation.detail_sum_checks) {
      if (!isRecord(check)) continue;
      const parsed = readNarrativeSumGroup(check);
      if (parsed) groups.push(parsed);
    }
  } else {
    const parsed = readNarrativeSumGroup(rawLocation);
    if (parsed) groups.push(parsed);
  }
  return groups.length > 0 ? groups : undefined;
}

function normalizeEvidenceQuoteText(raw: unknown): string | undefined {
  const text = String(raw ?? "")
    .replace(
      /([\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s*\n+\s*([\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])/g,
      "$1$2",
    )
    .replace(/\s+/g, " ")
    .trim();
  return text || undefined;
}

export function toUiProblems(detail: JobDetailRecord, options: { includeEvidencePreview?: boolean } = {}): Problem[] {
  const result = isRecord(detail.result) ? detail.result : {};
  const meta = isRecord(result.meta) ? result.meta : {};
  const rawReportKind = String(
    detail.report_kind ?? result.report_kind ?? detail.doc_type ?? result.doc_type ?? meta.doc_type ?? "",
  ).trim().toLowerCase();
  const reportKind: "budget" | "final" | "unknown" = rawReportKind.includes("budget")
    ? "budget"
    : rawReportKind.includes("final")
      ? "final"
      : "unknown";
  const isDocBudget = reportKind === "budget";
  const reviewReport = isRecord(detail.review_report) ? detail.review_report : {};
  const canonicalIssues = Array.isArray(reviewReport.issues)
    ? dedupeIssuesById([
        ...reviewReport.issues.filter(isRecord),
        ...(Array.isArray(reviewReport.tips) ? reviewReport.tips.filter(isRecord) : []),
      ])
    : null;
  const issues = dedupeIssuesById([
    ...(canonicalIssues ?? collectDisplayIssues(result)),
    // v3：结构化识别项属于技术诊断，不再进入业务问题集合。
    ...(canonicalIssues ? collectReviewReportManualIssues(reviewReport) : []),
  ]);
  const includeEvidencePreview = options.includeEvidencePreview ?? true;

  const ignored = new Set(
    Array.isArray(detail.ignored_issue_ids)
      ? detail.ignored_issue_ids.map((item) => String(item))
      : [],
  );

  const mappedProblems: Problem[] = issues
    .filter((issue) => !ignored.has(String(issue.id ?? "")))
    .map((rawIssue, index) => {
      const issue = withReadableAiTitle(rawIssue);
      const anchor = resolveIssueAnchor(issue);
      const { page, evidence } = anchor;
      const rawLocation = isRecord(issue.location) ? issue.location : {};
      const expenditureContext = readExpenditureContext(rawLocation.expenditure_context);
      const narrativeSumEvidences = readNarrativeSumEvidences(rawLocation);
      const display = isRecord(issue.display) ? issue.display : {};
      const title = String(issue.title ?? issue.message ?? `问题 ${index + 1}`).trim();
      const rawDescription = String(issue.message ?? title);
      // 合并后的双口径事项以新标题为准，兼容已落库的成员旧 display.summary。
      const groupedDetailSums = Array.isArray(rawLocation.detail_sum_checks) && rawLocation.detail_sum_checks.length > 1;
      const baseTitle = groupedDetailSums ? title : String(display.summary ?? issue.rule_name ?? title).trim() || title;
      const snippet = String(evidence?.quote ?? evidence?.text_snippet ?? evidence?.text ?? issue.text_snippet ?? "").trim();
      const firstRefQuote = (Array.isArray(rawLocation.table_refs)
        ? rawLocation.table_refs.filter(isRecord).map((r) => String(r.quote ?? r.span ?? "").trim()).find(Boolean)
        : undefined) || (typeof rawLocation.summary_table_quote === "string" ? rawLocation.summary_table_quote : undefined);
      const issueRuleId = String(issue.rule_id ?? issue.rule ?? "");
      const issueTableCode = String(rawLocation.table_code ?? "").trim();
      const issueIsBudget = isDocBudget || /^BUD[-_]/i.test(issueRuleId) || /^BUD_/i.test(issueTableCode);
      const resolvedTitle = cleanReadableTitle(
        baseTitle,
        rawDescription,
        issueRuleId,
        firstRefQuote || snippet,
        issueIsBudget,
      );
      const location = resolveProblemLocation(issue, page);
      const relatedRuleIds = Array.from(new Set([
        ...(Array.isArray(issue.related_rule_ids) ? issue.related_rule_ids : []),
        ...(Array.isArray(rawLocation.related_rule_ids) ? rawLocation.related_rule_ids : []),
      ].map((item) => String(item ?? "").trim()).filter(Boolean)));
      const memberIssueIds = Array.from(new Set([
        ...(Array.isArray(issue.member_issue_ids) ? issue.member_issue_ids : []),
        ...(Array.isArray(issue.merged_issue_ids) ? issue.merged_issue_ids : []),
        ...(Array.isArray(rawLocation.merged_issue_ids) ? rawLocation.merged_issue_ids : []),
        ...(Array.isArray(rawLocation.member_issue_ids) ? rawLocation.member_issue_ids : []),
      ].map((item) => String(item ?? "").trim()).filter(Boolean)));
      const rawRefs = [
        ...(Array.isArray(rawLocation.table_refs) ? rawLocation.table_refs.filter(isRecord) : []),
        ...(Array.isArray(rawLocation.native_blank_calculation_refs)
          ? rawLocation.native_blank_calculation_refs.filter(isRecord).filter((ref) =>
              ref.blank_as_zero === true && ref.current_value === "0.00" && Boolean(ref.source_cell_id)
              && ref.verification_status === "verified" && ref.location_level === "exact_cell") : []),
      ];
      const evidenceRefs = rawRefs.flatMap((ref, refIndex) => {
        const refPage = toNumber(ref.physical_page ?? ref.page);
        if (!Number.isFinite(refPage) || refPage <= 0) return [];
        const locationLevel = String(ref.location_level ?? "unresolved");
        const verificationStatus = String(ref.verification_status ?? "unverified");
        const bbox =
          ["exact_cell", "exact_span"].includes(locationLevel) && verificationStatus === "verified" && Array.isArray(ref.bbox)
            ? ref.bbox.map((item) => Number(item))
            : undefined;
        const tableName = displayTableName(ref.table ?? ref.table_code);
        const measureCode = String(ref.field ?? ref.indicator ?? "").trim();
        const measureName = displayMeasureName(ref.field ?? ref.indicator);
        const subjectCode = String(ref.subject_code ?? ref.code ?? "").trim();
        const subjectName = normalizeEvidenceQuoteText(ref.subject_name ?? ref.subject ?? ref.row);
        const labels = [
          tableName,
          normalizeEvidenceQuoteText(ref.section),
          normalizeEvidenceQuoteText(ref.row),
          measureName,
          subjectCode,
          normalizeEvidenceQuoteText(ref.subject_name ?? ref.subject),
        ]
          .map((item) => String(item ?? "").trim())
          .filter((item, labelIndex, all) => Boolean(item) && all.indexOf(item) === labelIndex);
        const valueText = ref.current_value !== undefined && ref.current_value !== null
          ? String(ref.current_value)
          : ref.value === undefined || ref.value === null ? undefined : String(ref.value);
        const rawQuoteText = normalizeEvidenceQuoteText(ref.quote ?? ref.text_snippet ?? ref.text ?? ref.span);
        const quoteText = rawQuoteText && rawQuoteText !== valueText ? rawQuoteText : undefined;
        return [{
          key: `${String(ref.role ?? `定位 ${refIndex + 1}`)}|${refPage}|${refIndex}`,
          role: String(ref.role ?? `定位 ${refIndex + 1}`),
          ...(quoteText ? { quoteText } : {}),
          relationId: ref.relation_id == null ? undefined : String(ref.relation_id),
          operandId: ref.operand_id == null ? undefined : String(ref.operand_id),
          sourceCellId: ref.source_cell_id == null ? undefined : String(ref.source_cell_id),
          blankAsZero: ref.blank_as_zero === true && verificationStatus === "verified" && locationLevel === "exact_cell",
          ...(tableName ? { tableName } : {}),
          ...(measureCode ? { measureCode } : {}),
          ...(measureName ? { measureName } : {}),
          ...(subjectCode ? { subjectCode } : {}),
          ...(subjectName ? { subjectName } : {}),
          page: Math.floor(refPage),
          locationText: [`第 ${Math.floor(refPage)} 页`, ...labels].join(" · "),
          valueText,
          bbox,
          locationLevel,
          verificationStatus,
        }];
      });
      // 漏单位等问题已由同科目原表核对时，把原表侧凭证也作为可选证据：
      // 点它即可从第 26 页正文跳到第 16 页原表（不塞进 table_refs，避免
      // 多证据路径把整条正式问题误降级）。
      const verifiedBy = isRecord(rawLocation.verified_by) ? rawLocation.verified_by : null;
      const verifiedBasisPage = toNumber(verifiedBy?.table_page);
      if (verifiedBy && Number.isFinite(verifiedBasisPage) && verifiedBasisPage > 0) {
        const basisSubject = [verifiedBy.subject_name, verifiedBy.subject_code ? `科目 ${verifiedBy.subject_code}` : null]
          .map((item) => String(item ?? "").trim())
          .filter(Boolean)
          .join(" · ");
        const basisValue = verifiedBy.table_value == null ? undefined : String(verifiedBy.table_value);
        const basisQuote = normalizeEvidenceQuoteText(verifiedBy.table_quote ?? verifiedBy.table_value);
        evidenceRefs.push({
          key: `verified-basis|${Math.floor(verifiedBasisPage)}|${String(verifiedBy.sub_check_id ?? "")}`,
          role: "原表科目决算依据",
          ...(basisQuote && basisQuote !== basisValue ? { quoteText: basisQuote } : {}),
          relationId: undefined,
          operandId: undefined,
          sourceCellId: verifiedBy.table_source_cell_id == null
            ? undefined
            : String(verifiedBy.table_source_cell_id),
          blankAsZero: false,
          page: Math.floor(verifiedBasisPage),
          locationText: [`第 ${Math.floor(verifiedBasisPage)} 页`, basisSubject].filter(Boolean).join(" · "),
          valueText: basisValue,
          bbox: Array.isArray(verifiedBy.table_bbox)
            ? verifiedBy.table_bbox.map((item) => Number(item))
            : undefined,
          locationLevel: Array.isArray(verifiedBy.table_bbox) ? "exact_cell" : "region",
          verificationStatus: Array.isArray(verifiedBy.table_bbox) ? "verified" : "unverified",
        });
      }
      const factRefs = Array.isArray(rawLocation.fact_source_refs)
        ? rawLocation.fact_source_refs.filter(isRecord).flatMap((ref, refIndex) => {
            const refPage = toNumber(ref.physical_page ?? ref.page);
            if (!Number.isFinite(refPage) || refPage <= 0) return [];
            const spanText = String(ref.span ?? ref.value ?? "").trim();
            return [{
              key: `fact|${String(ref.role ?? "原始表格金额")}|${Math.floor(refPage)}|${String(ref.fact_uid ?? ref.evidence_id ?? refIndex)}`,
              role: String(ref.role ?? "原始表格金额"),
              page: Math.floor(refPage),
              locationText: [`第 ${Math.floor(refPage)} 页`, String(ref.role ?? "原始表格金额")].join(" · "),
              valueText: spanText || undefined,
              bbox: Array.isArray(ref.bbox) ? ref.bbox.map((item) => Number(item)) : undefined,
              locationLevel: String(ref.location_level ?? "region"),
              verificationStatus: String(ref.verification_status ?? "unverified"),
            }];
          })
        : [];
      const pairRefs = Array.isArray(rawLocation.evidence_pairs)
        ? rawLocation.evidence_pairs.filter(isRecord).flatMap((ref, refIndex) => {
            const refPage = toNumber(ref.page);
            if (!Number.isFinite(refPage) || refPage <= 0) return [];
            const quoteText = normalizeEvidenceQuoteText(ref.quote ?? ref.text_snippet ?? ref.text ?? ref.span);
            return [{
              key: `pair|${Math.floor(refPage)}|${refIndex}`,
              role: `跨段证据 ${refIndex + 1}`,
              ...(quoteText ? { quoteText } : {}),
              page: Math.floor(refPage),
              locationText: [`第 ${Math.floor(refPage)} 页`, String(ref.table_or_section ?? "").trim()].filter(Boolean).join(" · "),
              locationLevel: "region",
              verificationStatus: "unverified",
            }];
          })
        : [];
      const rejectedPairRefs = Array.isArray(rawLocation.evidence_pairs_rejected)
        ? rawLocation.evidence_pairs_rejected.filter(isRecord).flatMap((ref, refIndex) => {
            const refPage = toNumber(ref.page);
            if (!Number.isFinite(refPage) || refPage <= 0) return [];
            return [{
              key: `pair-rejected|${Math.floor(refPage)}|${refIndex}`,
              role: "模型声称证据（未通过逐字校验）",
              page: Math.floor(refPage),
              locationText: [`第 ${Math.floor(refPage)} 页`, String(ref.table_or_section ?? "").trim()].filter(Boolean).join(" · "),
              locationLevel: "region",
              verificationStatus: "unverified",
            }];
          })
        : [];
      const columnRefs = expenditureContext?.rows.flatMap((row) => row.cells.map((cell) => ({
        key: cell.key, role: "同一行列间对照", page: cell.page,
        locationText: `第 ${cell.page} 页 · ${row.name} · ${row.code} · ${displayMeasureName(cell.indicator)}`,
        valueText: cell.value, bbox: cell.bbox, blankAsZero: cell.blankAsZero,
        locationLevel: "exact_cell", verificationStatus: "verified",
      }))) ?? [];
      // 当 fact_source_refs 与 table_refs 指向完全同一单元格时，优先把可读角色赋予 table_refs 条目并跳过重复格。
      const evidenceBoxIndex = new Map<string, number>();
      evidenceRefs.forEach((ref, idx) => {
        if (ref.bbox && ref.bbox.length >= 4) {
          const boxKey = `${ref.page}|${ref.bbox.slice(0, 4).map((v) => v.toFixed(1)).join(",")}`;
          if (!evidenceBoxIndex.has(boxKey)) evidenceBoxIndex.set(boxKey, idx);
        }
      });
      const dedupedFactRefs = factRefs.filter((ref) => {
        if (!ref.bbox || ref.bbox.length < 4) return true;
        const boxKey = `${ref.page}|${ref.bbox.slice(0, 4).map((v) => v.toFixed(1)).join(",")}`;
        const matchIdx = evidenceBoxIndex.get(boxKey);
        if (matchIdx === undefined) return true;
        const existing = evidenceRefs[matchIdx];
        if (existing && /^(?:final_disclosure_amount|budget_disclosure_amount|narrative_amount)(?::\d+)?$/i.test(existing.role)) {
          evidenceRefs[matchIdx] = { ...existing, role: ref.role };
        }
        return false;
      });
      const allEvidenceRefs = [...evidenceRefs, ...dedupedFactRefs, ...pairRefs, ...rejectedPairRefs, ...columnRefs].filter(
        (ref, refIndex, all) => all.findIndex((item) => item.key === ref.key) === refIndex,
      );
      const roundingCases = Array.isArray(rawLocation.rounding_cases)
        ? rawLocation.rounding_cases.filter(isRecord).flatMap((item, caseIndex) => {
            const relationId = String(item.relation_id ?? "").trim();
            const summary = String(item.summary ?? "").trim();
            if (!summary) return [];
            return [{
              relationId: relationId || `rounding-case-${caseIndex + 1}`,
              summary,
              operandIds: Array.isArray(item.operand_ids)
                ? item.operand_ids.map((value) => String(value))
                : [],
            }];
          })
        : [];
      const rawColumnShift = isRecord(rawLocation.column_shift) ? rawLocation.column_shift : null;
      const columnShift: ColumnShiftContext | undefined =
        rawColumnShift && Array.isArray(rawColumnShift.pairs)
          ? {
              direction: rawColumnShift.direction === "right" ? "right" : "left",
              missingLabel: String(rawColumnShift.missing_label ?? "").trim() || undefined,
              blankLabel: String(rawColumnShift.blank_label ?? "").trim() || undefined,
              rowsChecked: toNumber(rawColumnShift.rows_checked) > 0 ? toNumber(rawColumnShift.rows_checked) : undefined,
              rowsMismatched:
                toNumber(rawColumnShift.rows_mismatched) > 0 ? toNumber(rawColumnShift.rows_mismatched) : undefined,
              pairs: rawColumnShift.pairs
                .filter(isRecord)
                .map((pair) => ({
                  detailRole: String(pair.detail_role ?? "").trim(),
                  detailLabel: String(pair.detail_label ?? "").trim(),
                  detailSum: String(pair.detail_sum ?? "").trim(),
                  totalRole: String(pair.total_role ?? "").trim(),
                  totalLabel: String(pair.total_label ?? "").trim(),
                  total: String(pair.total ?? "").trim(),
                }))
                .filter((pair) => pair.detailLabel && pair.totalLabel),
            }
          : undefined;
      return {
        id: String(issue.id ?? `${detail.job_id}-issue-${index + 1}`),
        ruleId: String(issue.rule_id ?? issue.rule ?? "UNKNOWN"),
        problemGroupId: String(rawLocation.problem_group_id ?? "").trim() || undefined,
        relatedRuleIds: relatedRuleIds.length ? relatedRuleIds : undefined,
        memberIssueIds: memberIssueIds.length ? memberIssueIds : undefined,
        reviewIssueNumber: String(issue.review_issue_number ?? "") || undefined,
        commonSourceDetails: Array.isArray(issue.common_source_details)
          ? issue.common_source_details.filter(isRecord).flatMap((source) => {
              if (source.source !== "ai" && source.source !== "rule") return [];
              return [{
                id: String(source.id ?? ""),
                source: source.source,
                ruleId: String(source.rule_id ?? ""),
                severity: String(source.severity ?? ""),
                title: String(source.title ?? ""),
                message: String(source.message ?? ""),
                suggestion: String(source.suggestion ?? ""),
                evidence: Array.isArray(source.evidence) ? source.evidence.filter(isRecord).map((ref) => ({
                  page: toNumber(ref.physical_page ?? ref.page),
                  quote: String(ref.quote ?? ref.text ?? ""),
                })) : [],
              }];
            })
          : undefined,
        title: resolvedTitle,
        severity: mapSeverity(issue.severity),
        severityLabel: String(issue.severity_label ?? getSeverityMeta(issue.severity).label),
        category: inferProblemCategory(issue),
        page,
        location,
        description: humanizeTechnicalText(rawDescription, issueIsBudget),
        reportKind: issueIsBudget ? "budget" : reportKind,
        suggestion: String(
          issue.suggestion ??
            issue.rule_suggestion ??
            display.suggestion ??
            "\u8bf7\u7ed3\u5408\u8868\u683c\u4e0e\u8bf4\u660e\u539f\u6587\u590d\u6838\u540e\u4fee\u6b63"
        ),
        snippet,
        evidenceImage: includeEvidencePreview ? createEvidencePreviewDataUrl(resolvedTitle, snippet, page, location) : "",
        status: "pending",
        source: String(issue.source ?? ""),
        manualReviewType: String(issue.manual_review_type ?? "").trim() || undefined,
        originalSeverity: issue.original_severity ? mapSeverity(issue.original_severity) : undefined,
        reviewKind: issue.review_kind === "review_notice" || issue.source === "structured_ingest"
          ? "review_notice"
          : issue.review_kind === "manual_review"
            || (mapSeverity(issue.severity) !== "info" && !hasVerifiedSourceIdentity(issue))
            ? "manual_review"
            : mapSeverity(issue.severity) === "info" ? "tip" : "issue",
        bbox: anchor.bbox,
        evidenceRefs: allEvidenceRefs,
        expenditureContext,
        ...(narrativeSumEvidences ? { narrativeSumEvidences } : {}),
        ...(columnShift && columnShift.pairs.length > 0 ? { columnShift } : {}),
        tableCode: String(rawLocation.table_code ?? "").trim() || undefined,
        columnIndicator: String(rawLocation.column ?? expenditureContext?.checkedIndicator ?? "").trim() || undefined,
        roundingCases,
        expectedName: String(issue.expected_name ?? rawLocation.expected_name ?? ""),
        actualName: String(issue.actual_name ?? rawLocation.actual_name ?? ""),
        codeLevel: String(issue.code_level ?? rawLocation.code_level ?? ""),
        sourceOfTruth: String(issue.source_of_truth ?? rawLocation.source_of_truth ?? ""),
        expected: String(issue.expected ?? "").trim() || undefined,
        actual: String(issue.actual ?? "").trim() || undefined,
        difference: String(issue.difference ?? "").trim() || undefined,
        check: String(issue.check ?? rawLocation.check ?? "").trim() || undefined,
        tableOrSection: String(issue.table_or_section ?? rawLocation.table_or_section ?? "").trim() || undefined,
        amountsProvenance: String(issue.amounts_provenance ?? "").trim() || undefined,
        calculationBasis: isRecord(issue.calculation_basis) ? issue.calculation_basis : undefined,
        evidenceStatus: issue.evidence_status ? String(issue.evidence_status) : undefined,
        usesManualFill: Array.isArray(issue.manual_fill_fact_ids) && issue.manual_fill_fact_ids.length > 0,
        claimedPage: toNumber(issue.claimed_page_number) > 0 ? toNumber(issue.claimed_page_number) : undefined,
        evidenceVerificationStatus: isRecord(issue.evidence_verification)
          ? String(issue.evidence_verification.status ?? "") || undefined
          : undefined,
        evidenceVerificationReasons: isRecord(issue.evidence_verification)
          && Array.isArray(issue.evidence_verification.reasons)
          ? issue.evidence_verification.reasons.map((reason) => String(reason)).filter(Boolean)
          : undefined,
        evidenceMissing: Array.isArray(issue.evidence_missing)
          ? issue.evidence_missing.map((reason) => String(reason)).filter(Boolean)
          : undefined,
        sourceIdentityVerified: hasVerifiedSourceIdentity(issue),
      };
    });
  return annotateFindingSources(mappedProblems, result);
}

/**
 * Convert one raw dual-mode source bucket into review-workbench cards.
 * The normal review list intentionally follows review_report/merged_ids. This
 * source-specific projection is for comparison views, so AI-only candidates
 * remain inspectable even when they are not part of the formal merged review set.
 */
export interface ReviewDiagnosticItem {
  id: string;
  recordType: "unfinished_check" | "structured_review" | "processing_notice" | string;
  title: string;
  message: string;
  suggestion?: string;
  page?: number;
  causeKind?: string;
  obligationId?: string;
  evidence?: { page: number; bbox?: number[] }[];
  rootIssueIds?: string[];
  hasMoreDetail?: boolean;
}

export interface UnfinishedCheckRelatedLocation {
  page: number;
  label?: string;
  evidence: { page: number; bbox?: number[] }[];
}

export interface UnfinishedCheckGroup {
  id: string;
  title: string;
  checkIds: string[];
  page?: number;
  tableName?: string;
  section?: string;
  subject?: string;
  locationLevel: "exact" | "table" | "page" | "unlocated";
  unlocatedReason?: string;
  evidence: { page: number; bbox?: number[] }[];
  relatedLocations?: UnfinishedCheckRelatedLocation[];
  blockingObligationIds?: string[];
  coveredObligationIds?: string[];
  obligationIds?: string[];
  handlingMode?: "manual_required" | "covered_by_issue" | "notice_only";
  blocksCompletion?: boolean;
  coveredByIssue?: boolean;
  relatedIssueIds?: string[];
  relatedIssueRules?: string[];
  affectedCheckCount?: number;
  relatedIssueCount?: number;
  /** R5：该分组稳定的表态范围键；同一义务多处阻塞按它分别表态。 */
  decisionScope?: string;
  analysisRevision?: string;
  plainReason?: string;
  actionHint?: string;
}

/**
 * P24（2026-11-21 第三轮复审）：同页两科目共享页码、规则甚至检查项时，
 * "去处理"必须逐笔对应本科目。绑定规则：
 * 1. 后端已按科目核证的 related_issue_ids 是完整约束（含核证为空的 []）：
 *    问题本体或聚合成员命中即采纳；列表外的一律不绑定，不走名称比对；
 * 2. 无该字段的历史快照（undefined）退回科目名称比对（问题科目名/标题/
 *    摘句须包含组科目）；
 * 3. 组没有科目锚点（如整节加总）不受科目约束；
 * 4. 没有可唯一对应的正式问题时返回 false——卡片不渲染错误的"去处理"入口。
 */
export function isProblemSubjectBound(
  group: Pick<UnfinishedCheckGroup, "subject" | "relatedIssueIds">,
  problem: {
    id: string;
    memberIssueIds?: string[];
    actualName?: string;
    title?: string;
    snippet?: string;
  },
): boolean {
  const compact = (value: string) => value.normalize("NFKC").replace(/\s+/g, "");
  const subject = compact(group.subject ?? "");
  if (!subject) return true;
  const related = group.relatedIssueIds;
  if (related) {
    // 后端已按科目核证的关联（含核证为空的 []）是**完整约束**：列表外的
    // 问题不得再经科目名比对放行——同页长句常同时含多个科目名，穿透会
    // 重新打开互跳。
    if (related.includes(problem.id)) return true;
    return problem.memberIssueIds?.some((id) => related.includes(id)) ?? false;
  }
  // 历史快照没有 related_issue_ids（undefined 才是缺字段）：退回科目名比对
  // （问题科目名/标题/摘句包含组科目才算对应）。
  const haystack = compact(
    `${problem.actualName ?? ""}|${problem.title ?? ""}|${problem.snippet ?? ""}`,
  );
  return haystack.includes(subject);
}

function parseUnfinishedEvidenceRefs(rawRefs: unknown, targetPage: number): { page: number; bbox?: number[] }[] {
  if (!Array.isArray(rawRefs) || targetPage <= 0) return [];
  return rawRefs.filter(isRecord).flatMap((ref) => {
    const bbox = ref.bbox;
    if (
      toNumber(ref.page) !== targetPage
      || !Array.isArray(bbox)
      || bbox.length !== 4
      || !bbox.every((value) => typeof value === "number" && Number.isFinite(value))
      || bbox[2] <= bbox[0]
      || bbox[3] <= bbox[1]
    ) {
      return [];
    }
    return [{ page: targetPage, bbox }];
  });
}

export function extractUnfinishedCheckGroups(
  detail: JobDetailRecord | null,
  checks: ReviewDiagnosticItem[],
): UnfinishedCheckGroup[] {
  const report = isRecord(detail?.review_report) ? detail.review_report : {};
  const groups = report.unfinished_check_groups;
  if (!Array.isArray(groups)) {
    return checks.map((check) => ({
      id: check.id, title: check.title, checkIds: [check.id], page: check.page,
      locationLevel: check.evidence?.some((ref) => ref.bbox && ref.page === check.page) ? "exact" : "unlocated",
      evidence: check.evidence ?? [],
    }));
  }
  const detailKind = resolveDetailReportKind(detail);
  const checkIds = new Set(checks.map((check) => check.id));
  return groups.filter(isRecord).flatMap((group) => {
    const groupKind = resolveDiagnosticShortTableKind(
      `${String(group.title ?? "")} ${String(group.plain_reason ?? "")} ${String(group.action_hint ?? "")}`,
      detailKind,
    );
    const ids = Array.isArray(group.check_ids) ? group.check_ids.map(String).filter((id) => checkIds.has(id)) : [];
    if (!ids.length) return [];
    const page = toNumber(group.page);
    const evidence = parseUnfinishedEvidenceRefs(group.evidence, page);
    const relatedLocations: UnfinishedCheckRelatedLocation[] = Array.isArray(group.related_locations)
      ? group.related_locations.filter(isRecord).flatMap((loc) => {
          const locPage = toNumber(loc.page);
          if (!Number.isInteger(locPage) || locPage <= 0) return [];
          const locLabel = typeof loc.label === "string" && loc.label.trim() ? loc.label.trim() : undefined;
          return [{
            page: locPage,
            ...(locLabel ? { label: locLabel } : {}),
            evidence: parseUnfinishedEvidenceRefs(loc.evidence, locPage),
          }];
        })
      : [];
    const rawLevel = String(group.location_level ?? "");
    const locationLevel: UnfinishedCheckGroup["locationLevel"] =
      rawLevel === "table" && page > 0 ? "table"
        : rawLevel === "page" && page > 0 ? "page"
        : page > 0 && evidence.length ? "exact"
        : page > 0 ? "page"
        : "unlocated";
    const blockingObligationIds = Array.isArray(group.blocking_obligation_ids)
      ? group.blocking_obligation_ids.map(String).filter(Boolean)
      : undefined;
    const coveredObligationIds = Array.isArray(group.covered_obligation_ids)
      ? group.covered_obligation_ids.map(String).filter(Boolean)
      : undefined;
    const obligationIds = Array.isArray(group.obligation_ids)
      ? group.obligation_ids.map(String).filter(Boolean)
      : undefined;
    const rawMode = String(group.handling_mode ?? "");
    const handlingMode: UnfinishedCheckGroup["handlingMode"] =
      rawMode === "manual_required" || rawMode === "covered_by_issue" || rawMode === "notice_only"
        ? rawMode
        : undefined;
    const blocksCompletion = typeof group.blocks_completion === "boolean" ? group.blocks_completion : undefined;
    const coveredByIssue = typeof group.covered_by_issue === "boolean" ? group.covered_by_issue : undefined;
    return [{
      id: String(group.id),
      title: humanizeDiagnosticMessage(String(group.title), groupKind),
      checkIds: ids,
      page: Number.isInteger(page) && page > 0 ? page : undefined,
      tableName: displayTableName(String(group.table_name ?? "")),
      section: String(group.section ?? ""),
      subject: String(group.subject ?? ""),
      locationLevel,
      unlocatedReason: typeof group.unlocated_reason === "string" && group.unlocated_reason ? group.unlocated_reason : undefined,
      evidence,
      ...(relatedLocations.length ? { relatedLocations } : {}),
      blockingObligationIds,
      coveredObligationIds,
      obligationIds,
      handlingMode,
      blocksCompletion,
      coveredByIssue,
      relatedIssueIds: Array.isArray(group.related_issue_ids)
        ? group.related_issue_ids.map(String).filter(Boolean)
        : undefined,
      relatedIssueRules: Array.isArray(group.related_issue_rules)
        ? group.related_issue_rules.map(String).filter(Boolean)
        : undefined,
      affectedCheckCount: toNumber(group.affected_check_count) > 0
        ? toNumber(group.affected_check_count) : undefined,
      relatedIssueCount: toNumber(group.related_issue_count) > 0
        ? toNumber(group.related_issue_count) : undefined,
      decisionScope: typeof group.decision_scope === "string" && group.decision_scope
        ? group.decision_scope : undefined,
      analysisRevision: typeof group.analysis_revision === "string" && group.analysis_revision
        ? group.analysis_revision : undefined,
      plainReason: typeof group.plain_reason === "string" && group.plain_reason
        ? humanizeDiagnosticMessage(group.plain_reason, groupKind) : undefined,
      actionHint: typeof group.action_hint === "string" && group.action_hint
        ? humanizeDiagnosticMessage(group.action_hint, groupKind) : undefined,
    }];
  });
}

function resolveDiagnosticPage(item: Record<string, unknown>, message: string): number | undefined {
  const location = isRecord(item.location) ? item.location : {};
  const listPage = Array.isArray(item.pages)
    ? item.pages.map((value) => toNumber(value)).find((value) => value > 0) ?? 0
    : Array.isArray(item.page_numbers)
      ? item.page_numbers.map((value) => toNumber(value)).find((value) => value > 0) ?? 0
      : 0;
  const cells = Array.isArray(item.cells) ? item.cells.filter(isRecord) : [];
  const cellPage = toNumber(item.first_cell_page) || (cells.map((cell) => toNumber(cell.page)).find((value) => value > 0) ?? 0);
  const direct = toNumber(location.page ?? item.page_number ?? item.page ?? (listPage || cellPage));
  if (direct > 0) return Math.floor(direct);
  const summaryBlockedPage = toNumber(item.blocked_page);
  if (summaryBlockedPage > 0) return Math.floor(summaryBlockedPage);
  const blockedBy = Array.isArray(item.blocked_by) ? item.blocked_by.filter(isRecord) : [];
  for (const blk of blockedBy) {
    const blkPage = toNumber(blk.page);
    if (blkPage > 0) return Math.floor(blkPage);
    const refMatch = /第\s*(\d+)\s*页/.exec(String(blk.ref ?? ""));
    if (refMatch) return Number(refMatch[1]);
  }
  const msgMatch = /第\s*(\d+)\s*页/.exec(message);
  if (msgMatch) return Number(msgMatch[1]);
  return undefined;
}

export function extractReviewDiagnostics(
  detail: JobDetailRecord | null | undefined,
  field: "diagnostics" | "unfinished_checks" = "diagnostics",
): ReviewDiagnosticItem[] {
  if (!detail || !isRecord(detail.review_report)) return [];
  const detailKind = resolveDetailReportKind(detail);
  const records = detail.review_report[field];
  const rawDiagnostics = Array.isArray(records) ? records.filter(isRecord) : [];
  return rawDiagnostics.map((item, index) => {
    const recordType = String(item.record_type ?? "diagnostic").trim();
    const location = isRecord(item.location) ? item.location : {};
    const tableCode = String(item.table_code ?? location.table ?? "").trim();
    const code = String(item.code ?? "").trim();
    let title = String(item.title ?? "").trim();
    if (recordType === "structured_review") {
      if (!title || title.startsWith("结构化识别待复核：") || title.startsWith("表格识别待复核：")) {
        title = tableCode ? `表格识别待复核：${displayTableName(tableCode)}` : "表格识别待复核";
      }
    } else if (recordType === "processing_notice") {
      title = title && title !== code ? title : displayReviewReasonTitle(code);
    } else if (recordType === "unfinished_check") {
      title = title || String(item.obligation_id ?? "未完成检查项").trim();
    } else {
      title = title || displayReviewReasonTitle(code);
    }

    const rawMessage = String(
      recordType === "unfinished_check"
        ? item.detail ?? item.message ?? item.reason ?? "本次未能自动完成该项核对。"
        : item.message ?? item.detail ?? item.reason ?? "该检查状态需要复核说明。",
    ).trim();
    const itemKind = resolveDiagnosticShortTableKind(
      `${String(item.obligation_id ?? "")} ${tableCode} ${title} ${rawMessage}`,
      detailKind,
    );
    const cleanTitle = humanizeDiagnosticMessage(title, itemKind) || title;
    const message = humanizeDiagnosticMessage(rawMessage, itemKind);

    const rawSuggestion = item.suggestion ?? item.recommended_action;
    const suggestion = rawSuggestion
      ? humanizeDiagnosticMessage(displayRecommendedAction(rawSuggestion), itemKind)
      : undefined;
    const page = resolveDiagnosticPage(item, rawMessage);
    const evidence: NonNullable<ReviewDiagnosticItem["evidence"]> = [];
    const evidenceFields = Array.isArray(item.summary_evidence) ? [item.summary_evidence] : [item.cells, item.missing_operands];
    for (const record of evidenceFields.flatMap((value) =>
      Array.isArray(value) ? value.filter(isRecord) : [])) {
      const physicalPage = toNumber(record.page ?? record.physical_page);
      if (!Number.isInteger(physicalPage) || physicalPage <= 0) continue;
      const bbox = record.bbox;
      evidence.push({ page: physicalPage, bbox: Array.isArray(bbox) && bbox.length === 4
        && bbox.every((value) => typeof value === "number" && Number.isFinite(value))
        && bbox[2] > bbox[0] && bbox[3] > bbox[1] ? bbox : undefined });
    }
    const pages = [page, ...Array.from(rawMessage.matchAll(/第\s*(\d+)\s*页/g), (match) => Number(match[1]))];
    for (const n of pages) {
      if (n && !evidence.some((ref) => ref.page === n)) evidence.push({ page: n });
    }
    const obligationId = item.obligation_id ? String(item.obligation_id) : undefined;
    const id = String(
      item.id
      ?? (obligationId ? `unfinished:${obligationId}` : `${recordType}:${code || tableCode || index}`),
    );
    return {
      id,
      recordType,
      title: cleanTitle,
      message,
      suggestion,
      page,
      causeKind: item.cause_kind ? String(item.cause_kind) : undefined,
      obligationId,
      ...(evidence.length ? { evidence } : {}),
      ...(Array.isArray(item.root_issue_ids) ? { rootIssueIds: item.root_issue_ids.map(String) } : {}),
      ...(item.has_more_detail === true ? { hasMoreDetail: true } : {}),
    };
  });
}

export function toUiSourceProblems(
  detail: JobDetailRecord,
  source: "ai" | "rule",
  options: { includeEvidencePreview?: boolean } = {},
): Problem[] {
  const result = isRecord(detail.result) ? detail.result : {};
  const field = source === "ai" ? "ai_findings" : "rule_findings";
  const sourceBucket = result[field];
  const findings: Record<string, unknown>[] = Array.isArray(sourceBucket) ? sourceBucket.filter(isRecord) : [];
  const sourceResult = {
    ai_findings: source === "ai" ? findings : [],
    rule_findings: source === "rule" ? findings : [],
    merged: {
      merge_policy_version: "fact-check-relation-v1",
      merged_ids: findings.map((item) => String(item.id ?? "").trim()).filter(Boolean),
    },
  };

  return toUiProblems(
    {
      ...detail,
      result: sourceResult,
      review_report: {},
      structured_ingest: {},
    } as JobDetailRecord,
    options,
  );
}
