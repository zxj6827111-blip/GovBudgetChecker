export const REVIEW_WORKLIST_UPDATED = "govbudgetchecker:review-worklist-updated";
export const REVIEW_WORKLIST_INVALIDATED = "govbudgetchecker:review-worklist-invalidated";

export function publishReviewPendingCount(count: number | null) {
  window.dispatchEvent(new CustomEvent(REVIEW_WORKLIST_UPDATED, { detail: count }));
}

/** 问题决策变动时仅重置列表正文缓存，不重拉全量计数与导航序。 */
export function resetReviewWorklistDataCache() {
  reviewWorklistRequest.reset();
}

/** 写动作成功后重新读取持久化状态，不在客户端自行扣减待办。 */
export function invalidateReviewWorklist() {
  // 写入后的刷新不能复用写入前仍未结束的读取。
  reviewWorklistRequest.reset();
  reviewWorklistCountsRequest.reset();
  reviewWorklistNavRequest.reset();
  window.dispatchEvent(new Event(REVIEW_WORKLIST_INVALIDATED));
}
import {
  reviewWorklistCountsRequest,
  reviewWorklistNavRequest,
  reviewWorklistRequest,
} from "./listRequests";

