"""自然年度（reporting_year）与财政年度换算的单元测试。"""

from __future__ import annotations

import os

os.environ.setdefault("TESTING", "true")

from src.utils.reporting_year import (
    MAX_FISCAL_YEAR,
    MAX_REPORTING_YEAR,
    MIN_FISCAL_YEAR,
    MIN_REPORTING_YEAR,
    coerce_fiscal_year,
    expected_fiscal_year,
    matches_reporting_year,
    to_reporting_year,
)


def test_to_reporting_year_maps_budget_same_year_and_final_next_year():
    assert to_reporting_year(2026, "budget") == 2026
    assert to_reporting_year(2025, "final") == 2026
    assert to_reporting_year("2025", "FINAL") == 2026
    assert to_reporting_year(2025.0, " budget ") == 2025


def test_to_reporting_year_unknown_kind_behavior():
    assert to_reporting_year(2025, "unknown") is None
    assert to_reporting_year(2025, None) is None
    assert to_reporting_year(2025, "other") is None
    assert to_reporting_year(2025, "unknown", fallback_unknown_kind=True) == 2025
    assert to_reporting_year(None, "budget", fallback_unknown_kind=True) is None


def test_coerce_fiscal_year_boundaries_and_invalid_values():
    assert coerce_fiscal_year(MIN_FISCAL_YEAR) == MIN_FISCAL_YEAR
    assert coerce_fiscal_year(MAX_FISCAL_YEAR) == MAX_FISCAL_YEAR
    assert coerce_fiscal_year(1999) is None
    assert coerce_fiscal_year(2100) is None
    assert coerce_fiscal_year(True) is None
    assert coerce_fiscal_year(2025.5) is None
    assert coerce_fiscal_year("abc") is None
    assert coerce_fiscal_year("") is None


def test_expected_fiscal_year_maps_reporting_year_back_to_slot_fiscal_year():
    assert expected_fiscal_year(2026, "budget") == 2026
    assert expected_fiscal_year(2026, "final") == 2025
    assert expected_fiscal_year(MIN_REPORTING_YEAR, "budget") == 2000
    assert expected_fiscal_year(MIN_REPORTING_YEAR, "final") is None
    assert expected_fiscal_year(MAX_REPORTING_YEAR, "final") == 2099
    assert expected_fiscal_year(MAX_REPORTING_YEAR, "budget") is None
    assert expected_fiscal_year(2026, "unknown") is None


def test_matches_reporting_year_filters():
    assert matches_reporting_year(2025, "final", "") is True
    assert matches_reporting_year(2025, "final", "2026") is True
    assert matches_reporting_year(2026, "budget", "2026") is True
    assert matches_reporting_year(2025, "final", "2025") is False
    assert matches_reporting_year(2025, "unknown", "unknown") is True
    assert matches_reporting_year(None, "budget", "unresolved") is True
    assert matches_reporting_year(2025, "unknown", "2025", fallback_unknown_kind=True) is True
