import assert from "node:assert/strict";

import {
  IGNORE_REASON_OPTIONS,
  NO_BATCH_SEVERITIES,
  REVIEW_SEVERITY_ORDER,
  getReviewSeverityStyle,
  ignoreReasonLabel,
  isBatchIgnoreAllowed,
  reviewSeverityRank,
  toReviewSeverityBucket,
} from "../app/components/review-workbench/reviewSeverityTokens";
import {
  filterReviewList,
  type ReviewListItem,
} from "../app/components/review-workbench/reviewListAdapters";

assert.deepEqual(REVIEW_SEVERITY_ORDER, [
  "critical",
  "high",
  "medium",
  "low",
  "manual_review",
]);

assert.equal(NO_BATCH_SEVERITIES.has("critical"), true);
assert.equal(NO_BATCH_SEVERITIES.has("high"), true);
assert.equal(NO_BATCH_SEVERITIES.has("medium"), false);

// critical and high MUST be forbidden from batch ignore, even if manual review flag is passed
assert.equal(isBatchIgnoreAllowed("critical"), false);
assert.equal(isBatchIgnoreAllowed("high"), false);
assert.equal(isBatchIgnoreAllowed("critical", true), false);
assert.equal(isBatchIgnoreAllowed("high", true), false);

assert.equal(isBatchIgnoreAllowed("medium"), true);
assert.equal(isBatchIgnoreAllowed("low"), true);
assert.equal(isBatchIgnoreAllowed("manual_review"), true);
assert.equal(isBatchIgnoreAllowed("info", true), true);

assert.equal(toReviewSeverityBucket("info", { isManualReviewKind: true }), "manual_review");
assert.equal(toReviewSeverityBucket("medium"), "medium");
assert.ok(reviewSeverityRank("critical") < reviewSeverityRank("high"));
assert.ok(reviewSeverityRank("high") < reviewSeverityRank("medium"));
assert.ok(reviewSeverityRank("medium") < reviewSeverityRank("low"));

assert.equal(getReviewSeverityStyle("critical").label, "严重");
assert.equal(getReviewSeverityStyle("high").label, "较重");
assert.equal(getReviewSeverityStyle("medium").label, "一般");
assert.equal(getReviewSeverityStyle("low").label, "轻微");
assert.equal(getReviewSeverityStyle("manual_review").label, "待核实");
assert.equal(getReviewSeverityStyle("info", { isReference: true }).label, "仅供参考");

assert.ok(IGNORE_REASON_OPTIONS.length >= 4);
assert.equal(ignoreReasonLabel("scope"), "口径不同");
assert.equal(ignoreReasonLabel("rounding"), "取整误差");
assert.equal(ignoreReasonLabel("false_positive"), "规则误报");

// Severity sort ordering check
const sampleItems: ReviewListItem[] = [
  {
    item_id: "item-low",
    slot_id: "slot-low",
    job_id: "job-low",
    document_version_id: 1,
    filename: "low.pdf",
    organization_id: "org-1",
    organization_name: "单位乙",
    department_name: "单位乙",
    fiscal_year: 2026,
    report_kind: "budget",
    review_status: "pending",
    pending_findings: 5,
    pending_checks: 5,
    pending_by_severity: { low: 5 },
    reviewer: null,
    reviewed_at: null,
    updated_at: "2026-11-20T00:00:00Z",
  },
  {
    item_id: "item-crit",
    slot_id: "slot-crit",
    job_id: "job-crit",
    document_version_id: 2,
    filename: "crit.pdf",
    organization_id: "org-2",
    organization_name: "单位甲",
    department_name: "单位甲",
    fiscal_year: 2026,
    report_kind: "budget",
    review_status: "pending",
    pending_findings: 1,
    pending_checks: 1,
    pending_by_severity: { critical: 1 },
    reviewer: null,
    reviewed_at: null,
    updated_at: "2026-11-10T00:00:00Z",
  },
];

const sorted = filterReviewList(sampleItems, {
  status: "todo",
  keyword: "",
  year: "",
  organization: "",
  kind: "all",
  page: 1,
  sort: "severity",
});
assert.deepEqual(
  sorted.map((item) => item.job_id),
  ["job-crit", "job-low"],
);

console.log("reviewSeverityTokens.test.ts passed");
