"""V33-227 双栏/折行交错取数的名称误报防护。

PDF 把“机关事业单位职业年金缴费支出”按行交错抽成
“缴机费关支事出业单位职业年金缴费”时，T5 不能拿该串当规范名改正文。
同码同级的支出决算表若明显更接近正文，应抑制该名称差异；真实缺“支出”
仍须报出。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.engine.rules_v33 import _cross_table_corroborates_narrative  # noqa: E402

_CORRUPTED = "缴机费关支事出业单位职业年金缴费"
_CLEAN = "机关事业单位职业年金缴费支出"


def _cross(name: str, level: str = "项"):
    return {"2080506": [{"name": name, "level": level}]}


def test_interleaved_t5_cell_name_is_suppressed_by_clean_same_code_row():
    assert _cross_table_corroborates_narrative(
        "2080506", "项", _CORRUPTED, _CLEAN, _cross(_CLEAN)
    )


def test_genuine_missing_suffix_is_not_suppressed():
    # T5 与支出决算表都是完整名称，只有正文少“支出”：同分，不得抑制。
    assert not _cross_table_corroborates_narrative(
        "2080506", "项", _CLEAN, "机关事业单位职业年金缴费", _cross(_CLEAN)
    )


def test_other_table_not_close_to_narrative_does_not_suppress():
    assert not _cross_table_corroborates_narrative(
        "2080506", "项", _CORRUPTED, _CLEAN, _cross("完全不同的其他名称")
    )


def test_same_name_at_different_level_does_not_suppress():
    # 同名但不同级不能作为同码同级证据。
    assert not _cross_table_corroborates_narrative(
        "2080506", "项", _CORRUPTED, _CLEAN, _cross(_CLEAN, level="款")
    )
