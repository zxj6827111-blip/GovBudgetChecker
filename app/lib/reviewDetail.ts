import { toUiProblems, toUiSourceProblems, type JobDetailRecord } from "./uiAdapters";

export type ReviewEvidence = {
  analysis_revision: string;
  container: "result" | "review_report";
  bucket: string;
  item: Record<string, unknown>;
};

export function reviewJobReadPath(
  jobId: string,
  revision?: string,
  view?: "summary" | "evidence" | "diagnostics",
  expectedRevision?: string,
  issueId?: string,
  cursor?: string,
  reviewSessionId?: string,
): string {
  const query = new URLSearchParams();
  if (revision) query.set("analysis_revision", revision);
  if (reviewSessionId) query.set("review_session_id", reviewSessionId);
  if (view) query.set("view", view);
  if (expectedRevision) query.set("expected_revision", expectedRevision);
  if (issueId) query.set("issue_id", issueId);
  if (cursor) query.set("cursor", cursor);
  return `/api/jobs/${encodeURIComponent(jobId)}${query.size ? `?${query}` : ""}`;
}

export function unfinishedCheckPath(jobId: string, historyRevision: string | undefined, revision: string, checkId: string, reviewSessionId?: string) {
  const path = reviewJobReadPath(jobId, historyRevision, "diagnostics", revision, undefined, undefined, reviewSessionId);
  return `${path}&${new URLSearchParams({ check_id: checkId })}`;
}

export function mapReviewEvidence(detail: JobDetailRecord, evidence: ReviewEvidence, issueId: string) {
  const { container, bucket, item } = evidence;
  if (evidence.analysis_revision !== detail.analysis_revision || String(item.id) !== issueId) {
    throw new Error("证据与当前分析版本不一致。");
  }
  const options = { includeEvidencePreview: false };
  const projected = {
    ...detail,
    result: { meta: detail.result?.meta },
    review_report: {},
  };
  if (container === "review_report") {
    projected.review_report = { issues: [], [bucket]: [item] };
    return toUiProblems(projected, options).find(problem => problem.id === issueId);
  }
  projected.result = { ...projected.result, [bucket]: [item] };
  if (bucket === "ai_findings" || bucket === "rule_findings") {
    return toUiSourceProblems(projected, bucket === "ai_findings" ? "ai" : "rule", options)
      .find(problem => problem.id === issueId);
  }
  return toUiProblems(projected, options).find(problem => problem.id === issueId);
}
