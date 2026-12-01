/**
 * 人工复核改版（方案 A）：5 档严重度与批量忽略规则的统一展示令牌。
 *
 * 所有类名严格使用设计系统语义色（danger / orange / warning / slate / info / primary / success），
 * 不包含任何硬编码十六进制色值或禁用调色板（blue / indigo / sky / cyan / violet / purple）。
 */

import {
  IGNORE_REASON_OPTIONS,
  ignoreReasonLabel as lookupIgnoreReasonLabel,
} from "./reviewDecisionNotes";

export type ReviewSeverityBucket = "critical" | "high" | "medium" | "low" | "manual_review";
export type ReviewSeverityOrRef = ReviewSeverityBucket | "info";

export const REVIEW_SEVERITY_ORDER: ReviewSeverityBucket[] = [
  "critical",
  "high",
  "medium",
  "low",
  "manual_review",
];

export const NO_BATCH_SEVERITIES = new Set<ReviewSeverityBucket>(["critical", "high"]);

export interface ReviewSeverityStyle {
  bucket: ReviewSeverityOrRef;
  label: string;
  /** 列表与弹窗彩色药丸 */
  pillClass: string;
  /** 6px/8px 状态圆点背景 */
  dotClass: string;
  /** 圆形序号徽章 */
  circleClass: string;
  /** 分组左竖条背景 */
  barClass: string;
  /** 分组标题文字色 */
  groupTextClass: string;
  /** 展开卡 4px 左边框 */
  cardBorderLeftClass: string;
  /** 原文 PDF 高亮框样式 */
  markerBorderClass: string;
  /** 原文 PDF 高亮框浅底 */
  markerBgClass: string;
}

const SEVERITY_STYLE_MAP: Record<ReviewSeverityOrRef, ReviewSeverityStyle> = {
  critical: {
    bucket: "critical",
    label: "严重",
    pillClass: "border-danger-200 bg-danger-100 text-danger-700",
    dotClass: "bg-danger-600",
    circleClass: "bg-danger-600 text-white",
    barClass: "bg-danger-600",
    groupTextClass: "text-danger-700",
    cardBorderLeftClass: "border-l-danger-600",
    markerBorderClass: "border-danger-600",
    markerBgClass: "bg-danger-600/10",
  },
  high: {
    bucket: "high",
    label: "较重",
    pillClass: "border-orange-200 bg-orange-100 text-orange-700",
    dotClass: "bg-orange-600",
    circleClass: "bg-orange-600 text-white",
    barClass: "bg-orange-600",
    groupTextClass: "text-orange-700",
    cardBorderLeftClass: "border-l-orange-600",
    markerBorderClass: "border-orange-600",
    markerBgClass: "bg-orange-600/10",
  },
  medium: {
    bucket: "medium",
    label: "一般",
    pillClass: "border-warning-200 bg-warning-100 text-warning-800",
    dotClass: "bg-warning-500",
    circleClass: "bg-warning-500 text-white",
    barClass: "bg-warning-500",
    groupTextClass: "text-warning-700",
    cardBorderLeftClass: "border-l-warning-500",
    markerBorderClass: "border-warning-500",
    markerBgClass: "bg-warning-500/10",
  },
  low: {
    bucket: "low",
    label: "轻微",
    pillClass: "border-slate-200 bg-slate-100 text-slate-600",
    dotClass: "bg-slate-400",
    circleClass: "bg-slate-400 text-white",
    barClass: "bg-slate-400",
    groupTextClass: "text-slate-600",
    cardBorderLeftClass: "border-l-slate-400",
    markerBorderClass: "border-slate-500",
    markerBgClass: "bg-slate-400/10",
  },
  manual_review: {
    bucket: "manual_review",
    label: "待核实",
    pillClass: "border-info-200 bg-info-100 text-info-700",
    dotClass: "bg-info-400",
    circleClass: "bg-info-400 text-white",
    barClass: "bg-info-400",
    groupTextClass: "text-info-700",
    cardBorderLeftClass: "border-l-info-600",
    markerBorderClass: "border-info-600",
    markerBgClass: "bg-info-500/10",
  },
  info: {
    bucket: "info",
    label: "仅供参考",
    pillClass: "border-slate-200 bg-slate-100 text-slate-500",
    dotClass: "bg-slate-300",
    circleClass: "bg-slate-300 text-slate-700",
    barClass: "bg-slate-300",
    groupTextClass: "text-slate-500",
    cardBorderLeftClass: "border-l-slate-300",
    markerBorderClass: "border-slate-400",
    markerBgClass: "bg-slate-200/20",
  },
};

export function toReviewSeverityBucket(
  rawSeverity: unknown,
  options: { isManualReviewKind?: boolean; isReference?: boolean } = {},
): ReviewSeverityOrRef {
  if (options.isReference) return "info";
  const normalized = String(rawSeverity ?? "").trim().toLowerCase();
  if (normalized === "critical" || normalized === "fatal") return "critical";
  if (normalized === "high" || normalized === "error") return "high";
  if (normalized === "medium" || normalized === "warn" || normalized === "warning") return "medium";
  if (normalized === "manual_review" || normalized === "review" || options.isManualReviewKind) {
    return "manual_review";
  }
  if (normalized === "low") return "low";
  return "low";
}

export function getReviewSeverityStyle(
  rawSeverity: unknown,
  options: { isManualReviewKind?: boolean; isReference?: boolean } = {},
): ReviewSeverityStyle {
  const bucket = toReviewSeverityBucket(rawSeverity, options);
  return SEVERITY_STYLE_MAP[bucket];
}

export function reviewSeverityRank(
  rawSeverity: unknown,
  options: { isManualReviewKind?: boolean } = {},
): number {
  const bucket = toReviewSeverityBucket(rawSeverity, { ...options, isReference: false });
  const idx = REVIEW_SEVERITY_ORDER.indexOf(bucket as ReviewSeverityBucket);
  return idx >= 0 ? idx : 3;
}

export function isBatchIgnoreAllowed(rawSeverity: unknown, isManualReviewKind = false): boolean {
  const bucket = toReviewSeverityBucket(rawSeverity, { isManualReviewKind, isReference: false });
  return !NO_BATCH_SEVERITIES.has(bucket as ReviewSeverityBucket);
}

export { IGNORE_REASON_OPTIONS };

export function ignoreReasonLabel(code: unknown): string {
  const value = String(code ?? "").trim();
  return lookupIgnoreReasonLabel(value) ?? (value || "误报");
}
