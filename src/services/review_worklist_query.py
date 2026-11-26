"""人工复核清单的服务端筛选、排序、分页与计数视图。

口径与前端 ``app/app/components/review-workbench/reviewListAdapters.ts`` 逐条对齐：
- 状态筛选：``todo``（pending / in_progress / invalidated）、``all``、或具体状态；
- 排序优先级：``invalidated -> pending -> in_progress -> completed -> waiting_analysis -> history_only``，
  同状态按 ``updated_at`` 降序、再按 ``item_id`` 升序；
- ``years``、``organizations``、``last_review`` 与 ``counts`` 基于全部可见材料生成，不随筛选与分页变化。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.schemas.review_worklist import ReviewWorklistData, ReviewWorklistItem

WORKLIST_STATUS_FILTERS = frozenset(
    ("todo", "all", "pending", "in_progress", "invalidated", "completed", "waiting_analysis", "history_only")
)
WORKLIST_TODO_STATUSES = frozenset(("pending", "in_progress", "invalidated"))
WORKLIST_KIND_FILTERS = frozenset(("all", "budget", "final", "unknown"))
WORKLIST_PRIORITY: Dict[str, int] = {
    "invalidated": 0,
    "pending": 1,
    "in_progress": 2,
    "completed": 3,
    "waiting_analysis": 4,
    "history_only": 5,
}


@dataclass(frozen=True)
class ReviewWorklistFilters:
    status: str = "todo"
    keyword: str = ""
    year: str = ""
    organization: str = ""
    kind: str = "all"


def _parse_positive_int(raw: Any, default: int, *, maximum: int) -> int:
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    if value < 1:
        return default
    return min(value, maximum)


def parse_worklist_filters(params: Mapping[str, Any]) -> Tuple[ReviewWorklistFilters, int, int]:
    """解析复核清单的查询参数，非法枚举自动回落到默认值。"""
    status = str(params.get("status") or "todo").strip()
    if status not in WORKLIST_STATUS_FILTERS:
        status = "todo"
    kind = str(params.get("kind") or "all").strip()
    if kind not in WORKLIST_KIND_FILTERS:
        kind = "all"
    filters = ReviewWorklistFilters(
        status=status,
        keyword=str(params.get("q") or ""),
        year=str(params.get("year") or "").strip(),
        organization=str(params.get("org") or "").strip(),
        kind=kind,
    )
    page = _parse_positive_int(params.get("page"), 1, maximum=1_000_000)
    page_size = _parse_positive_int(params.get("page_size"), 20, maximum=200)
    return filters, page, page_size


def _parse_iso_ms(value: Optional[str]) -> float:
    if not value:
        return 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _matches_filters(item: ReviewWorklistItem, filters: ReviewWorklistFilters, keyword: str) -> bool:
    if filters.status == "todo":
        if item.review_status not in WORKLIST_TODO_STATUSES:
            return False
    elif filters.status != "all" and item.review_status != filters.status:
        return False

    if filters.year:
        if filters.year == "unknown":
            if item.fiscal_year is not None:
                return False
        elif item.fiscal_year is None or str(item.fiscal_year) != filters.year:
            return False

    if filters.organization and item.organization_id != filters.organization:
        return False

    if filters.kind != "all" and item.report_kind != filters.kind:
        return False

    if keyword:
        haystack = " ".join(
            "" if value is None else str(value)
            for value in (
                item.filename,
                item.organization_name,
                item.department_name,
                item.fiscal_year,
                item.job_id,
            )
        ).lower()
        if keyword not in haystack:
            return False

    return True


def filter_and_sort_worklist_items(
    items: Sequence[ReviewWorklistItem],
    filters: ReviewWorklistFilters,
) -> List[ReviewWorklistItem]:
    """按复核清单页同口径筛选并排序。"""
    keyword = filters.keyword.strip().lower()
    filtered = [item for item in items if _matches_filters(item, filters, keyword)]
    filtered.sort(
        key=lambda item: (
            WORKLIST_PRIORITY.get(item.review_status, 99),
            -_parse_iso_ms(item.updated_at),
            item.item_id,
        )
    )
    return filtered


def build_worklist_counts_view(data: ReviewWorklistData) -> Dict[str, Any]:
    """侧栏角标所需的轻量计数视图，不返回 items 列表。"""
    return {
        "counts": dict(data.counts),
        "pending_total": data.pending_total,
        "total": len(data.items),
        "viewer": data.viewer,
    }


def build_worklist_page_view(
    data: ReviewWorklistData,
    filters: ReviewWorklistFilters,
    *,
    page: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    """复核清单的服务端筛选、分页与全局筛选元数据视图。"""
    items = data.items
    filtered = filter_and_sort_worklist_items(items, filters)
    total = len(filtered)
    safe_page_size = max(1, min(int(page_size or 20), 200))
    page_count = max(1, math.ceil(total / safe_page_size))
    clamped_page = min(max(1, int(page or 1)), page_count)
    start = (clamped_page - 1) * safe_page_size
    visible = filtered[start : start + safe_page_size]

    years = sorted(
        {item.fiscal_year for item in items if item.fiscal_year is not None},
        reverse=True,
    )
    orgs_map: Dict[str, str] = {}
    for item in items:
        if item.organization_id and item.organization_id not in orgs_map:
            orgs_map[item.organization_id] = item.organization_name or "名称未识别到"
    organizations = [{"id": org_id, "name": name} for org_id, name in orgs_map.items()]

    in_progress_mine = [
        item
        for item in items
        if item.review_status == "in_progress" and item.reviewer == data.viewer
    ]
    last_review = max(
        in_progress_mine,
        key=lambda item: _parse_iso_ms(item.reviewed_at),
        default=None,
    )

    return {
        "items": [item.model_dump() for item in visible],
        "total": total,
        "all_total": len(items),
        "page": clamped_page,
        "page_size": safe_page_size,
        "page_count": page_count,
        "counts": dict(data.counts),
        "pending_total": data.pending_total,
        "years": years,
        "organizations": organizations,
        "last_review": last_review.model_dump() if last_review is not None else None,
        "viewer": data.viewer,
    }


__all__ = [
    "WORKLIST_STATUS_FILTERS",
    "WORKLIST_TODO_STATUSES",
    "WORKLIST_KIND_FILTERS",
    "WORKLIST_PRIORITY",
    "ReviewWorklistFilters",
    "parse_worklist_filters",
    "filter_and_sort_worklist_items",
    "build_worklist_counts_view",
    "build_worklist_page_view",
]
