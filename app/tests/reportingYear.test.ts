import assert from "node:assert/strict";

import {
  MAX_FISCAL_YEAR,
  MAX_REPORTING_YEAR,
  MIN_FISCAL_YEAR,
  MIN_REPORTING_YEAR,
  coerceFiscalYear,
  expectedFiscalYearForKind,
  formatReportingYearComposition,
  matchesReportingYearFilter,
  reportingYearBucket,
  toReportingYear,
} from "../lib/reportingYear";

assert.equal(toReportingYear(2026, "budget"), 2026);
assert.equal(toReportingYear(2025, "final"), 2026);
assert.equal(toReportingYear("2025", "FINAL"), 2026);
assert.equal(toReportingYear(2025, "unknown"), null);
assert.equal(toReportingYear(2025, "unknown", { fallbackUnknownKind: true }), 2025);
assert.equal(toReportingYear(null, "budget", { fallbackUnknownKind: true }), null);

assert.equal(coerceFiscalYear(MIN_FISCAL_YEAR), MIN_FISCAL_YEAR);
assert.equal(coerceFiscalYear(MAX_FISCAL_YEAR), MAX_FISCAL_YEAR);
assert.equal(coerceFiscalYear(1999), null);
assert.equal(coerceFiscalYear(2100), null);
assert.equal(coerceFiscalYear(true), null);
assert.equal(coerceFiscalYear(2025.5), null);
assert.equal(coerceFiscalYear("2025"), 2025);
assert.equal(coerceFiscalYear("abc"), null);

assert.equal(reportingYearBucket(2025, "final"), "2026");
assert.equal(reportingYearBucket(2025, "unknown"), "unknown");
assert.equal(reportingYearBucket(2025, "unknown", { fallbackUnknownKind: true }), "2025");

assert.equal(expectedFiscalYearForKind("2026", "budget"), "2026");
assert.equal(expectedFiscalYearForKind("2026", "final"), "2025");
assert.equal(expectedFiscalYearForKind(MIN_REPORTING_YEAR, "final"), "unknown");
assert.equal(expectedFiscalYearForKind(MAX_REPORTING_YEAR, "budget"), "unknown");
assert.equal(expectedFiscalYearForKind("unknown", "budget"), "unknown");

assert.equal(formatReportingYearComposition(2026), "2026 年预算 + 2025 年决算");
assert.equal(formatReportingYearComposition("unknown"), "年度或文种待确认");

assert.equal(matchesReportingYearFilter(2025, "final", "2026"), true);
assert.equal(matchesReportingYearFilter(2025, "final", "2025"), false);
assert.equal(matchesReportingYearFilter(2025, "unknown", "unknown"), true);
assert.equal(matchesReportingYearFilter(2025, "unknown", "2025", { fallbackUnknownKind: true }), true);

console.log("reportingYear tests passed");
