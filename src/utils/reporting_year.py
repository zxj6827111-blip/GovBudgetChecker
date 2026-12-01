"""自然年度（工作/报送年度）与材料财政年度换算的唯一权威实现。

口径定义：
- 一个自然年度 Y（例如 2026 年度）包含当年预算（2026 年预算）和上年决算（2025 年决算）。
- 材料本身的 ``fiscal_year`` 永不改写；归类年度 ``reporting_year`` 由
  ``(fiscal_year, report_kind)`` 确定性推导：
  - ``budget`` -> ``fiscal_year``
  - ``final`` -> ``fiscal_year + 1``
  - 其余未知文种默认返回 ``None``（调用方按需要决定是否传 ``fallback_unknown_kind=True``）。
"""

from __future__ import annotations

import math
from typing import Any, Optional

MIN_FISCAL_YEAR = 2000
MAX_FISCAL_YEAR = 2099
MIN_REPORTING_YEAR = 2000
MAX_REPORTING_YEAR = 2100


def coerce_fiscal_year(value: Any) -> Optional[int]:
    """将输入归一为可信区间 [2000, 2099] 内的整数财政年度，否则返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        year = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        year = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or not text.isdigit():
            return None
        year = int(text)
    else:
        return None
    return year if MIN_FISCAL_YEAR <= year <= MAX_FISCAL_YEAR else None


def to_reporting_year(
    fiscal_year: Any,
    report_kind: Any,
    *,
    fallback_unknown_kind: bool = False,
) -> Optional[int]:
    """将材料财政年度换算为所属自然年度。"""
    year = coerce_fiscal_year(fiscal_year)
    if year is None:
        return None
    kind = str(report_kind or "").strip().lower()
    if kind == "budget":
        return year
    if kind == "final":
        return year + 1
    return year if fallback_unknown_kind else None


def expected_fiscal_year(reporting_year: int, report_kind: str) -> Optional[int]:
    """给定自然年度和文种，返回其对应材料应有的财政年度。"""
    if isinstance(reporting_year, bool) or not isinstance(reporting_year, int):
        return None
    if not MIN_REPORTING_YEAR <= reporting_year <= MAX_REPORTING_YEAR:
        return None
    kind = str(report_kind or "").strip().lower()
    if kind == "budget":
        return reporting_year if MIN_FISCAL_YEAR <= reporting_year <= MAX_FISCAL_YEAR else None
    if kind == "final":
        target = reporting_year - 1
        return target if MIN_FISCAL_YEAR <= target <= MAX_FISCAL_YEAR else None
    return None


def matches_reporting_year(
    fiscal_year: Any,
    report_kind: Any,
    year_filter: str,
    *,
    fallback_unknown_kind: bool = False,
) -> bool:
    """判断一条记录是否命中给定的自然年度筛选值（空/具体年份/unknown/unresolved）。"""
    target = str(year_filter or "").strip()
    if not target:
        return True
    ry = to_reporting_year(
        fiscal_year,
        report_kind,
        fallback_unknown_kind=fallback_unknown_kind,
    )
    if target in ("unknown", "unresolved"):
        return ry is None
    return ry is not None and str(ry) == target
