/** 文件侧分析版本与数据库整数代际是两种身份，不能互相转换。 */
export function fileAnalysisRevision(value: unknown): string | undefined {
  if (typeof value !== "string" || !value.trim()) return undefined;
  const revision = value.trim();
  if (revision.startsWith(".") || revision.includes("/") || revision.includes("\\")) {
    throw new Error("分析版本标识无效，请重新加载报告");
  }
  return revision;
}

export type ReportDownloadFormat =
  | "pdf"
  | "json"
  | "csv"
  | "docx"
  | "xlsx"
  | "clean_pdf"
  | "zip"
  | "bundle";

export function reportVersionTag(value: unknown): string | undefined {
  if (typeof value !== "string" || !value.trim()) return undefined;
  const tag = value.trim();
  if (!/^[A-Za-z0-9_-]{1,32}$/.test(tag)) {
    throw new Error("导出版本标识无效");
  }
  return tag;
}

export function reportDownloadUrl(
  jobId: string,
  format: ReportDownloadFormat | (string & {}),
  revision?: string,
  versionTag?: string,
  reviewSessionId?: string,
): string {
  const params = new URLSearchParams({ job_id: jobId, format });
  const bound = fileAnalysisRevision(revision);
  if (bound) params.set("analysis_revision", bound);
  if (bound && reviewSessionId) params.set("review_session_id", reviewSessionId);
  const tag = reportVersionTag(versionTag);
  if (tag) params.set("version_tag", tag);
  return `/api/reports/download?${params.toString()}`;
}

export function reviewedBundleDownloadUrl(
  jobId: string,
  revision?: string,
  versionTag?: string,
  reviewSessionId?: string,
): string {
  return reportDownloadUrl(jobId, "zip", revision, versionTag, reviewSessionId);
}

export function materialVersionsBundleDownloadUrl(slotId: string): string {
  const cleaned = slotId.trim();
  if (
    !cleaned ||
    cleaned.includes("/") ||
    cleaned.includes("\\") ||
    cleaned.includes("..") ||
    cleaned.includes("\0") ||
    cleaned.startsWith(".")
  ) {
    throw new Error("材料标识无效");
  }
  return `/api/reports/material-versions/download?${new URLSearchParams({ slot_id: cleaned }).toString()}`;
}

export function displayedAnalysisRevision(job: Record<string, unknown>): string | undefined {
  const snapshot = job.fact_snapshot;
  // 重分析进行中时仍可能显示上一版报告；以实际显示的事实快照为准。
  if (snapshot && typeof snapshot === "object" && "revision_id" in snapshot) {
    const revision = fileAnalysisRevision(snapshot.revision_id);
    if (revision) return revision;
  }
  return fileAnalysisRevision(job.analysis_revision);
}

export function recognitionStateLabel(value: unknown): string | undefined {
  if (!value || typeof value !== "object") return undefined;
  const state = value as Record<string, unknown>;
  const recovered = state.source_bound_cells;
  const pending = state.pending_adjudication_cells;
  const pages = state.pending_processing_pages;
  if (typeof recovered !== "number" || !Number.isSafeInteger(recovered) || recovered < 0
    || typeof pending !== "number" || !Number.isSafeInteger(pending) || pending < 0
    || !Array.isArray(pages)) return undefined;
  const storage = state.storage_consistent === true ? "存储一致" : "存储待核对";
  return `已恢复 ${recovered} 格 · 待裁定 ${pending} 格 · 待处理 ${pages.length} 页 · ${storage}`;
}
