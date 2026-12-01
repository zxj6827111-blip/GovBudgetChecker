"use client";
import { useSearchParams } from "next/navigation";
import { ReviewListPage } from "./ReviewListPage";
import { ReviewWorkbenchPage } from "./ReviewWorkbenchPage";

export function ReviewEntryPage() {
  const params = useSearchParams();
  const job = params.get("job");
  const revision = params.get("analysis_revision")?.trim() ?? "";
  const summaryEnabled = params.get("review_read") !== "full";
  return job
    ? <ReviewWorkbenchPage key={`${job}:${revision}:${params.get("review_session_id") ?? ""}:${summaryEnabled}`} preferSummary={summaryEnabled} />
    : <ReviewListPage />;
}
