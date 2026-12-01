import assert from "node:assert/strict";
import {
  buildLocalReviewWorklistPageView,
  fetchReviewWorklistCounts,
  fetchReviewWorklistPage,
  reviewWorklistPageSearchParams,
} from "../lib/reviewWorklistViews";
import { reviewListFilters, type ReviewListData, type ReviewListItem } from "../app/components/review-workbench/reviewListAdapters";

const makeItem = (job: string, year: number, status: ReviewListItem["review_status"] = "pending", orgId = "u1"): ReviewListItem => ({
  item_id: `slot:${job}`,
  slot_id: `slot-${job}`,
  job_id: job,
  document_version_id: 1,
  filename: `${year}-${job}.pdf`,
  organization_id: orgId,
  organization_name: `单位${orgId}`,
  department_name: "部门",
  fiscal_year: year,
  report_kind: "budget",
  review_status: status,
  pending_findings: 0,
  pending_checks: 1,
  reviewer: status === "in_progress" ? "alice" : null,
  reviewed_at: status === "in_progress" ? "2026-10-12T08:00:00Z" : null,
  updated_at: "2026-10-12T08:00:00Z",
});

async function main() {
  const filters = reviewListFilters(new URLSearchParams("status=todo&year=2026&q=a&page=3"));
  const qs = reviewWorklistPageSearchParams(filters, 20);
  assert.equal(qs.get("view"), "page");
  assert.equal(qs.get("status"), "todo");
  assert.equal(qs.get("year"), "2026");
  assert.equal(qs.get("q"), "a");
  assert.equal(qs.get("page"), "3");
  assert.equal(qs.get("page_size"), "20");

  const fullData: ReviewListData = {
    items: [
      makeItem("a", 2026, "in_progress", "u1"),
      makeItem("b", 2026, "pending", "u2"),
      makeItem("c", 2025, "completed", "u1"),
    ],
    counts: {
      pending: 1, in_progress: 1, invalidated: 0,
      completed: 1, waiting_analysis: 0, history_only: 0,
    },
    pending_total: 2,
    viewer: "alice",
  };
  const pageView = buildLocalReviewWorklistPageView(
    fullData,
    reviewListFilters(new URLSearchParams("status=todo&year=2026&page=9")),
    1,
  );
  assert.equal(pageView.total, 2);
  assert.equal(pageView.all_total, 3);
  assert.equal(pageView.page, 2);
  assert.equal(pageView.page_count, 2);
  assert.equal(pageView.items.length, 1);
  assert.equal(pageView.items[0].job_id, "a");
  assert.deepEqual(pageView.years, [2026, 2025]);
  assert.equal(pageView.organizations.length, 2);
  assert.equal(pageView.last_review?.job_id, "a");

  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = (async () =>
      new Response(JSON.stringify({ data: { counts: { pending: 4 }, pending_total: 4, total: 10 } }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })) as typeof fetch;
    const counts = await fetchReviewWorklistCounts();
    assert.equal(counts.pending_total, 4);

    // 兼容旧后端或只返回全量 items 的 mock。
    globalThis.fetch = (async () =>
      new Response(JSON.stringify({ data: fullData }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })) as typeof fetch;
    const legacyFallback = await fetchReviewWorklistPage(reviewListFilters(new URLSearchParams("status=todo")), 20);
    assert.equal(legacyFallback.total, 2);
    assert.equal(legacyFallback.page_count, 1);
    assert.equal(legacyFallback.items.length, 2);
  } finally {
    globalThis.fetch = originalFetch;
  }

  console.log("reviewWorklistViews.test.ts passed");
}

void main();
