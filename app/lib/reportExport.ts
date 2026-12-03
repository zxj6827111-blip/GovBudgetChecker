import type { MaterialVersion } from "../app/components/reports/materialReportAdapters";

export const REVIEWED_BUNDLE_COPY = {
  redBoxLabel: "红框定位",
  bundleButtonLabel: "导出复核报告 (.zip)",
  bundleShortLabel: "导出(.zip)",
  bundleMenuLabel: "一键导出复核报告 (.zip)（含检查报告与红框定位）",
  bundleDialogHeading: "输出正式下发材料（打包下载）",
  bundleContentsHint: "内含：公开检查报告（.xlsx）与红框定位（.pdf）",
  emptyBatchMessage: "当前所选范围及筛选条件下暂无已完成人工复核的可导出材料",
} as const;

export type BatchExportScopeType = "region" | "department" | "unit" | "all";
export type BatchExportManagementScope = "all" | "city" | "district";
export type BatchExportReportCategory = "all" | "department" | "units";
export type BatchExportKind = "all" | "budget" | "final" | "unknown";

export interface BatchExportRequestPayload {
  scope_type: BatchExportScopeType;
  org_id: string | null;
  include_descendants: boolean;
  management_scope: BatchExportManagementScope;
  management_region: string;
  report_category: BatchExportReportCategory;
  year: string;
  kind: BatchExportKind;
  keyword: string;
}

export function buildBatchExportPayload(
  input: Partial<BatchExportRequestPayload> = {},
): BatchExportRequestPayload {
  const orgId = typeof input.org_id === "string" ? input.org_id.trim() : "";
  return {
    scope_type: input.scope_type ?? "all",
    org_id: orgId ? orgId : null,
    include_descendants: input.include_descendants ?? true,
    management_scope: input.management_scope ?? "all",
    management_region: (input.management_region ?? "").trim(),
    report_category: input.report_category ?? "all",
    year: (input.year ?? "").trim(),
    kind: input.kind ?? "all",
    keyword: (input.keyword ?? "").trim(),
  };
}

export function getDispositionFilename(
  disposition: string | null | undefined,
  fallback: string,
): string {
  if (!disposition) return fallback;
  const utf8Match = disposition.match(/filename\*=UTF-8'[^']*'([^;]+)/i);
  if (utf8Match?.[1]) {
    const raw = utf8Match[1].trim().replace(/^["']|["']$/g, "");
    try {
      const decoded = decodeURIComponent(raw).trim();
      if (decoded) return decoded;
    } catch {
      if (raw) return raw;
    }
  }
  const plainMatch = disposition.match(/filename="?([^";]+)"?/i);
  const plain = plainMatch?.[1]?.trim();
  return plain || fallback;
}

export function parseExportErrorMessage(status: number, bodyText: string): string {
  const trimmed = bodyText.trim();
  if (trimmed) {
    try {
      const payload = JSON.parse(trimmed) as {
        error?: unknown;
        detail?: unknown;
        message?: unknown;
      };
      if (payload && typeof payload === "object") {
        if (Array.isArray(payload.detail)) {
          const detailMessages = payload.detail
            .map((entry) => {
              if (typeof entry === "string") return entry.trim();
              if (entry && typeof entry === "object" && "msg" in entry) {
                const msg = (entry as { msg?: unknown }).msg;
                return typeof msg === "string" ? msg.trim() : "";
              }
              return "";
            })
            .filter(Boolean);
          if (detailMessages.length > 0) {
            return detailMessages.join("；");
          }
        }
        const detail = typeof payload.detail === "string" ? payload.detail.trim() : "";
        const message = typeof payload.message === "string" ? payload.message.trim() : "";
        const errorCode = typeof payload.error === "string" ? payload.error.trim() : "";
        if (detail && detail !== "no_completed_reports") return detail;
        if (message && message !== "no_completed_reports") return message;
        if (errorCode === "no_completed_reports" || detail === "no_completed_reports") {
          return REVIEWED_BUNDLE_COPY.emptyBatchMessage;
        }
        if (errorCode) return errorCode;
      }
    } catch {
      // 非 JSON 错误文本直接展示
    }
    return trimmed;
  }
  if (status === 404) {
    return REVIEWED_BUNDLE_COPY.emptyBatchMessage;
  }
  return `导出失败（HTTP ${status}）`;
}

export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  setTimeout(() => {
    URL.revokeObjectURL(url);
  }, 1000);
}

export type ExecuteZipDownloadResult =
  | { ok: true; filename: string; exportedCount?: number; failedVersions?: string[] }
  | { ok: false; status: number; message: string; isEmptyBatch: boolean; aborted?: boolean };

export function materialVersionsExportNotice(result: Extract<ExecuteZipDownloadResult, { ok: true }>): string | null {
  if (result.exportedCount === undefined) return null;
  const exported = `已导出 ${result.exportedCount} 份复核报告`;
  const failed = result.failedVersions?.map((tag) => tag.replace(/_\d{8}$/, ""));
  return failed?.length ? `${exported}。${failed.join("、")} 导出失败。` : `${exported}。`;
}

export async function executeZipDownload(input: {
  url: string;
  method?: "GET" | "POST";
  body?: unknown;
  fallbackFilename: string;
  signal?: AbortSignal;
  shouldAbort?: () => boolean;
}): Promise<ExecuteZipDownloadResult> {
  const isCancelled = () => Boolean(input.signal?.aborted || input.shouldAbort?.());
  if (isCancelled()) {
    return {
      ok: false,
      status: 0,
      message: "",
      isEmptyBatch: false,
      aborted: true,
    };
  }

  let response: Response;
  try {
    response = await fetch(input.url, {
      method: input.method ?? "GET",
      cache: "no-store",
      signal: input.signal,
      headers: input.body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: input.body !== undefined ? JSON.stringify(input.body) : undefined,
    });
  } catch (error: unknown) {
    if (isCancelled() || (error instanceof DOMException && error.name === "AbortError")) {
      return {
        ok: false,
        status: 0,
        message: "",
        isEmptyBatch: false,
        aborted: true,
      };
    }
    return {
      ok: false,
      status: 0,
      message:
        error instanceof Error && error.message
          ? error.message
          : "导出请求失败，请检查网络连接后重试",
      isEmptyBatch: false,
    };
  }

  if (isCancelled()) {
    return {
      ok: false,
      status: response.status,
      message: "",
      isEmptyBatch: false,
      aborted: true,
    };
  }

  if (!response.ok) {
    const bodyText = await response.text().catch(() => "");
    if (isCancelled()) {
      return {
        ok: false,
        status: response.status,
        message: "",
        isEmptyBatch: false,
        aborted: true,
      };
    }
    const isEmptyBatch =
      response.status === 404 || bodyText.includes("no_completed_reports");
    return {
      ok: false,
      status: response.status,
      message: parseExportErrorMessage(response.status, bodyText),
      isEmptyBatch,
    };
  }

  const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
  if (contentType.includes("application/json")) {
    const bodyText = await response.text().catch(() => "");
    if (isCancelled()) {
      return {
        ok: false,
        status: response.status,
        message: "",
        isEmptyBatch: false,
        aborted: true,
      };
    }
    const isEmptyBatch = bodyText.includes("no_completed_reports");
    return {
      ok: false,
      status: response.status,
      message: parseExportErrorMessage(response.status, bodyText),
      isEmptyBatch,
    };
  }

  if (
    contentType.includes("text/html") ||
    contentType.includes("text/plain") ||
    contentType.includes("application/xhtml+xml") ||
    contentType.includes("application/xml") ||
    contentType.includes("text/xml")
  ) {
    return {
      ok: false,
      status: response.status,
      message: "导出响应格式异常（非 ZIP 压缩包），请重试",
      isEmptyBatch: false,
    };
  }

  try {
    const blob = await response.blob();
    if (isCancelled()) {
      return {
        ok: false,
        status: response.status,
        message: "",
        isEmptyBatch: false,
        aborted: true,
      };
    }
    if (!blob || blob.size <= 0) {
      return {
        ok: false,
        status: response.status,
        message: REVIEWED_BUNDLE_COPY.emptyBatchMessage,
        isEmptyBatch: true,
      };
    }
    if (blob.size < 2) {
      return {
        ok: false,
        status: response.status,
        message: "导出文件内容无效（非 ZIP 压缩包），请重试",
        isEmptyBatch: false,
      };
    }
    if (typeof blob.slice === "function") {
      const slice = blob.slice(0, 2);
      if (typeof slice?.arrayBuffer === "function") {
        const magic = new Uint8Array(await slice.arrayBuffer());
        if (isCancelled()) {
          return {
            ok: false,
            status: response.status,
            message: "",
            isEmptyBatch: false,
            aborted: true,
          };
        }
        if (magic.length < 2 || magic[0] !== 0x50 || magic[1] !== 0x4b) {
          return {
            ok: false,
            status: response.status,
            message: "导出文件内容无效（非 ZIP 压缩包），请重试",
            isEmptyBatch: false,
          };
        }
      }
    }

    const filename = getDispositionFilename(
      response.headers.get("content-disposition"),
      input.fallbackFilename,
    );
    const rawCount = response.headers.get("x-exported-count");
    const parsedCount = rawCount ? Number(rawCount) : NaN;
    const exportedCount =
      Number.isInteger(parsedCount) && parsedCount > 0 ? parsedCount : undefined;
    const failedVersions = (response.headers.get("x-failed-versions") ?? "")
      .split(",")
      .map((version) => version.trim())
      .filter((version) => /^V[1-9]\d*(?:_\d{8})?$/.test(version));
    downloadBlob(blob, filename);
    return {
      ok: true,
      filename,
      ...(exportedCount !== undefined ? { exportedCount } : {}),
      ...(failedVersions.length > 0 ? { failedVersions } : {}),
    };
  } catch (error: unknown) {
    if (isCancelled() || (error instanceof DOMException && error.name === "AbortError")) {
      return {
        ok: false,
        status: response.status,
        message: "",
        isEmptyBatch: false,
        aborted: true,
      };
    }
    return {
      ok: false,
      status: response.status,
      message:
        error instanceof Error && error.message.trim()
          ? error.message
          : "导出文件读取失败，请稍后重试",
      isEmptyBatch: false,
    };
  }
}

export interface BatchExportPreviewItem {
  slot_id: string | null;
  job_id: string;
  organization_id: string | null;
  organization_name?: string | null;
  region_name?: string | null;
  department_name?: string | null;
  fiscal_year?: number | null;
  reporting_year?: number | null;
  report_kind?: string | null;
  material_scope?: string | null;
  filename?: string | null;
  version_number?: number | null;
  confirmed_count?: number | null;
  reviewed_at?: string | null;
}

export interface BatchExportPreviewData {
  total_completed: number;
  excluded_uncompleted: number;
  excluded_unexportable: number;
  excluded_organization_pending: number;
  org_count: number;
  available_years: number[];
  completed_years: number[];
  items: BatchExportPreviewItem[];
}

export type BatchExportPreviewResult =
  | ({ ok: true } & BatchExportPreviewData)
  | { ok: false; status: number; message: string; aborted?: boolean };

export async function fetchBatchExportPreview(
  input: Partial<BatchExportRequestPayload>,
  signal?: AbortSignal,
): Promise<BatchExportPreviewResult> {
  if (signal?.aborted) {
    return { ok: false, status: 0, message: "", aborted: true };
  }
  const payload = buildBatchExportPayload(input);
  let response: Response;
  try {
    response = await fetch("/api/reports/batch-export/preview", {
      method: "POST",
      cache: "no-store",
      signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (error: unknown) {
    if (signal?.aborted || (error instanceof DOMException && error.name === "AbortError")) {
      return { ok: false, status: 0, message: "", aborted: true };
    }
    return {
      ok: false,
      status: 0,
      message:
        error instanceof Error && error.message
          ? error.message
          : "导出预览请求失败，请检查网络连接",
    };
  }

  if (signal?.aborted) {
    return { ok: false, status: response.status, message: "", aborted: true };
  }

  const text = await response.text().catch(() => "");
  if (!response.ok) {
    return {
      ok: false,
      status: response.status,
      message: parseExportErrorMessage(response.status, text),
    };
  }

  try {
    const parsed = JSON.parse(text) as Partial<BatchExportPreviewData> & { ok?: boolean };
    return {
      ok: true,
      total_completed: typeof parsed.total_completed === "number" ? parsed.total_completed : 0,
      excluded_uncompleted:
        typeof parsed.excluded_uncompleted === "number" ? parsed.excluded_uncompleted : 0,
      excluded_unexportable:
        typeof parsed.excluded_unexportable === "number" ? parsed.excluded_unexportable : 0,
      excluded_organization_pending:
        typeof parsed.excluded_organization_pending === "number" ? parsed.excluded_organization_pending : 0,
      org_count: typeof parsed.org_count === "number" ? parsed.org_count : 0,
      available_years: Array.isArray(parsed.available_years) ? parsed.available_years : [],
      completed_years: Array.isArray(parsed.completed_years) ? parsed.completed_years : [],
      items: Array.isArray(parsed.items) ? parsed.items : [],
    };
  } catch {
    return {
      ok: false,
      status: response.status,
      message: "导出预览响应格式无效，请重试",
    };
  }
}

export function formatVersionTag(versionNumber: number, dateIso?: string | null): string {
  if (!Number.isInteger(versionNumber) || versionNumber <= 0) return "";
  const base = `V${versionNumber}`;
  const raw = String(dateIso ?? "").trim();
  if (!raw) return base;
  const match = raw.match(/(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})/);
  if (!match) return base;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (month < 1 || month > 12 || day < 1 || day > 31) return base;
  const mm = String(month).padStart(2, "0");
  const dd = String(day).padStart(2, "0");
  return `${base}_${year}${mm}${dd}`;
}

export interface CompletedVersionExport {
  documentVersionId: number;
  versionNumber: number;
  isCurrent: boolean;
  jobId: string;
  analysisRevision?: string;
  reviewSessionId?: string;
  reviewedAt: string | null;
  confirmedCount: number | null;
  filename: string | null;
  versionTag: string;
}

function resolveRunAnalysisRevision(run: {
  current_fact_revision_id?: string | null;
  analysis_revision?: number | string | null;
}): string | undefined {
  const factRev =
    typeof run.current_fact_revision_id === "string"
      ? run.current_fact_revision_id.trim()
      : "";
  if (factRev) return factRev;
  if (typeof run.analysis_revision === "string" && run.analysis_revision.trim()) {
    return run.analysis_revision.trim();
  }
  return undefined;
}

export function extractCompletedVersionExports(
  versions: MaterialVersion[],
): CompletedVersionExport[] {
  const results: CompletedVersionExport[] = [];
  for (const version of versions) {
    const versionNumber = Number(version.version_number);
    if (!Number.isInteger(versionNumber) || versionNumber <= 0) continue;

    const runs = [
      ...(version.current_run ? [version.current_run] : []),
      ...(version.runs ?? []),
    ].filter((run): run is NonNullable<MaterialVersion["current_run"]> =>
      Boolean(run && typeof run.job_id === "string" && run.job_id.trim()),
    );
    const runByJob = new Map(runs.map((run) => [run.job_id.trim(), run]));
    const reviews = version.reviews ?? [];
    const exact = reviews.filter((review) => review.completed_at && review.review_session_id);
    if (exact.length) {
      for (const review of exact) {
        const jobId = review.analysis_job_uuid;
        const run = runByJob.get(jobId);
        const isSameBasis = run && review.analysis_basis_token === `${jobId}:${run.analysis_revision}`;
        const analysisRevision = review.analysis_revision ?? (isSameBasis ? resolveRunAnalysisRevision(run) : undefined);
        if (!analysisRevision || !run) continue;
        const reviewedAt = review.completed_at ?? null;
        results.push({
          documentVersionId: version.document_version_id, versionNumber, jobId, analysisRevision, reviewedAt,
          reviewSessionId: review.review_session_id, filename: version.filename ?? null,
          isCurrent: Boolean(version.is_current && version.review?.status === "completed" && review.status === "completed"
            && version.current_run?.job_id === jobId && isSameBasis),
          confirmedCount: review.confirmed_count ?? null, versionTag: formatVersionTag(versionNumber, reviewedAt),
        });
      }
      continue;
    }

    let jobId = "";
    let analysisRevision: string | undefined;
    let reviewedAt: string | null = null;
    let confirmedCount: number | null = null;

    if (version.review?.status === "completed" && version.current_run?.job_id?.trim()) {
      jobId = version.current_run.job_id.trim();
      analysisRevision = resolveRunAnalysisRevision(version.current_run);
      const matchingRev = reviews.find(
        (rv) => Boolean(rv.completed_at) && rv.analysis_job_uuid === jobId,
      );
      reviewedAt = version.review.reviewed_at ?? matchingRev?.completed_at ?? null;
      confirmedCount =
        typeof version.review.confirmed_count === "number"
          ? version.review.confirmed_count
          : typeof matchingRev?.confirmed_count === "number"
            ? matchingRev.confirmed_count
            : null;
    } else {
      for (const rv of reviews) {
        if (!rv.completed_at) continue;
        const rvJob = String(rv.analysis_job_uuid ?? "").trim();
        if (!rvJob) continue;
        const matchedRun = runByJob.get(rvJob);
        if (!matchedRun) continue;
        if (
          rv.analysis_basis_token &&
          typeof matchedRun.analysis_revision === "number" &&
          rv.analysis_basis_token !== `${rvJob}:${matchedRun.analysis_revision}`
        ) {
          continue;
        }
        jobId = rvJob;
        analysisRevision = resolveRunAnalysisRevision(matchedRun);
        reviewedAt = rv.completed_at ?? null;
        confirmedCount = typeof rv.confirmed_count === "number" ? rv.confirmed_count : null;
        break;
      }
    }

    if (!jobId) continue;
    results.push({
      documentVersionId: version.document_version_id,
      versionNumber,
      isCurrent: Boolean(version.is_current),
      jobId,
      analysisRevision,
      reviewedAt,
      confirmedCount,
      filename: version.filename ?? null,
      versionTag: formatVersionTag(versionNumber, reviewedAt),
    });
  }

  return results.sort(
    (a, b) => b.versionNumber - a.versionNumber || b.documentVersionId - a.documentVersionId,
  );
}
