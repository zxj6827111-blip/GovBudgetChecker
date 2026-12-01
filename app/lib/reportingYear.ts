/**
 * 自然年度（工作/报送年度）与材料财政年度换算的唯一前端纯函数来源。
 *
 * 口径：自然年度 Y（如 2026 年度）= Y 年预算（2026 年预算）+ (Y - 1) 年决算（2025 年决算）。
 * 材料自身的 fiscal_year 永不改写，本模块仅用于归类、筛选与展示说明。
 *
 * 注意：不引入 `@/` 路径别名，供 jiti 单测直接引用。
 */

export const MIN_FISCAL_YEAR = 2000;
export const MAX_FISCAL_YEAR = 2099;
export const MIN_REPORTING_YEAR = 2000;
export const MAX_REPORTING_YEAR = 2100;

export function coerceFiscalYear(value: unknown): number | null {
  if (value === null || value === undefined || typeof value === "boolean") {
    return null;
  }
  let year: number;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || !Number.isInteger(value)) {
      return null;
    }
    year = value;
  } else if (typeof value === "string") {
    const text = value.trim();
    if (!/^\d{4}$/.test(text)) {
      return null;
    }
    year = Number(text);
  } else {
    return null;
  }
  return year >= MIN_FISCAL_YEAR && year <= MAX_FISCAL_YEAR ? year : null;
}

export function toReportingYear(
  fiscalYear: unknown,
  reportKind: unknown,
  options?: { fallbackUnknownKind?: boolean },
): number | null {
  const year = coerceFiscalYear(fiscalYear);
  if (year === null) {
    return null;
  }
  const kind = String(reportKind ?? "").trim().toLowerCase();
  if (kind === "budget") {
    return year;
  }
  if (kind === "final") {
    return year + 1;
  }
  return options?.fallbackUnknownKind ? year : null;
}

export function reportingYearBucket(
  fiscalYear: unknown,
  reportKind: unknown,
  options?: { fallbackUnknownKind?: boolean },
): string {
  const ry = toReportingYear(fiscalYear, reportKind, options);
  return ry === null ? "unknown" : String(ry);
}

export function expectedFiscalYearForKind(
  reportingYear: string | number,
  kind: "budget" | "final",
): string {
  const parsed =
    typeof reportingYear === "number"
      ? (Number.isInteger(reportingYear) ? reportingYear : null)
      : /^\d{4}$/.test(String(reportingYear ?? "").trim())
        ? Number(String(reportingYear).trim())
        : null;
  if (parsed === null || parsed < MIN_REPORTING_YEAR || parsed > MAX_REPORTING_YEAR) {
    return "unknown";
  }
  const target = kind === "final" ? parsed - 1 : parsed;
  if (target < MIN_FISCAL_YEAR || target > MAX_FISCAL_YEAR) {
    return "unknown";
  }
  return String(target);
}

export function formatReportingYearComposition(reportingYear: string | number): string {
  const budgetYear = expectedFiscalYearForKind(reportingYear, "budget");
  const finalYear = expectedFiscalYearForKind(reportingYear, "final");
  if (budgetYear === "unknown" || finalYear === "unknown") {
    return "年度或文种待确认";
  }
  return `${budgetYear} 年预算 + ${finalYear} 年决算`;
}

export function matchesReportingYearFilter(
  fiscalYear: unknown,
  reportKind: unknown,
  yearFilter: string,
  options?: { fallbackUnknownKind?: boolean },
): boolean {
  const target = String(yearFilter ?? "").trim();
  if (!target) {
    return true;
  }
  const ry = toReportingYear(fiscalYear, reportKind, options);
  if (target === "unknown" || target === "unresolved") {
    return ry === null;
  }
  return ry !== null && String(ry) === target;
}
