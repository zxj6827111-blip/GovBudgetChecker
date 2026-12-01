import { createSharedListRequest } from "./listRequests";

export class ReviewReadError extends Error {
  constructor(readonly status: number) {
    super(`复核数据读取失败（HTTP ${status}）`);
  }
}

export function describeReviewReadError(error: unknown): string {
  if (error instanceof ReviewReadError) {
    const messages: Record<number, string> = {
      401: "登录已失效，请重新登录。",
      403: "没有权限读取这项复核数据。",
      404: "任务、归档版本或对应记录不存在。",
      409: "分析版本已经变化或归档校验失败，请重新加载。",
      422: "分析版本或问题引用不正确。",
      504: "复核服务响应超时，请重试。",
    };
    return messages[error.status] ?? `复核数据暂时无法读取（HTTP ${error.status}）。`;
  }
  if (error instanceof Error && (error.name === "AbortError" || error.name === "TimeoutError")) {
    return "读取复核数据超时或已取消，请重试。";
  }
  return "无法连接复核服务，请检查网络后重试。";
}

async function fetchReviewJson<T>(url: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(url, { cache: "no-store", signal });
  if (!response.ok) throw new ReviewReadError(response.status);
  return response.json();
}

const pendingReads = new Map<string, { promise: Promise<unknown>; reset: () => void }>();

/** 严格模式/轮询同时读取同一资源时只发一次；响应结束即释放，不缓存复核状态。 */
export function readReviewJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  if (signal) {
    const controller = new AbortController();
    const cancel = () => controller.abort(signal.reason);
    if (signal.aborted) cancel();
    else signal.addEventListener("abort", cancel, { once: true });
    const timer = setTimeout(() => controller.abort(), 60_000);
    return fetchReviewJson<T>(url, controller.signal).finally(() => {
      clearTimeout(timer);
      signal.removeEventListener("abort", cancel);
    });
  }
  const pending = pendingReads.get(url);
  if (pending) return pending.promise as Promise<T>;
  const request = createSharedListRequest<unknown>(signal => fetchReviewJson(url, signal), 60_000);
  const entry = { promise: request.load().finally(() => {
    if (pendingReads.get(url) === entry) pendingReads.delete(url);
  }), reset: request.reset };
  pendingReads.set(url, entry);
  return entry.promise as Promise<T>;
}

/** 写入成功后取消此前尚未结束的读取，旧状态不能覆盖新决定。 */
export function invalidateReviewReads(jobId: string) {
  if (typeof window !== "undefined") window.dispatchEvent(new Event("govbudgetchecker:material-reports-changed"));
  const job = encodeURIComponent(jobId);
  for (const [url, entry] of Array.from(pendingReads)) {
    if (url === `/api/jobs/${job}` || url.startsWith(`/api/jobs/${job}?`) || url.startsWith(`/api/jobs/${job}/`)
      || url === `/api/reviews?job_uuid=${job}` || url === `/api/workflow?job_id=${job}`) {
      pendingReads.delete(url);
      entry.reset();
    }
  }
}
