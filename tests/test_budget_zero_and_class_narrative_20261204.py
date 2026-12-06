"""预算检查口径补强（2026-12-04）：三公明示零、类级科目说明、构成项“为0”。

对应真实批量预算材料暴露的三类系统性问题：

- 上海/普陀预算三公说明常写“无公务用车购置及运行费”“无公务接待费”，
  表内对应格为空白；旧逻辑把空白记为取数不足，CMM-001/BUD-104/BUD-115
  几乎每份都转人工复核。
- 预算编制说明的“财政拨款支出主要内容”只写到类（“一般公共服务支出”科目
  157 万元），旧 BUD-109 只认类款项三级或带“（类）”的无编码写法。
- 说明里的“事业收入为0”“政府性基金拨款支出预算为0”省略“万元”，
  旧 CMM-024 当作金额格式无效。
"""

from __future__ import annotations

from decimal import Decimal

from src.engine.rules_v33 import Document  # noqa: F401  # 先初始化规则包，避免循环导入
from src.engine.checklist_content_rules import (
    _COMPOSITIONS,
    _composition_item_matches,
    _composition_scope,
    _ZeroAmountMatch,
)
from src.engine.three_public_zero import (
    derived_zero_components,
    explicit_zero_fields,
    zero_statement_evidence,
)


def test_three_public_explicit_zero_fields() -> None:
    text = (
        "2023年“三公”经费预算数为5.00万元。其中：\n"
        "（一）因公出国（境）费5.00万元。\n"
        "（二）无公务用车购置及运行费。\n"
        "（三）无公务接待费。"
    )
    fields = explicit_zero_fields(text)
    assert {"car_total", "car_buy", "car_run", "reception"} <= fields
    assert "abroad" not in fields


def test_three_public_explicit_zero_does_not_swallow_nonzero() -> None:
    assert explicit_zero_fields("公务接待费为0.50万元。") == set()
    assert explicit_zero_fields("公务用车运行费为12.00万元。") == set()


def test_zero_statement_evidence_points_to_page() -> None:
    pages = ["封面", "（二）无公务用车购置及运行费。"]
    evidence = zero_statement_evidence(pages, "car_buy")
    assert evidence and evidence["page"] == 2


def test_derived_zero_component_from_equal_total_and_run() -> None:
    # 小计 16.00、运行费 16.00、购置费空白 → 购置费按同表算术为 0。
    assert derived_zero_components(
        {"car_total": "16.00", "car_run": "16.00", "car_buy": None}
    ) == {"car_buy"}
    assert derived_zero_components(
        {"car_total": "16.00", "car_run": "12.00", "car_buy": None}
    ) == set()
    assert derived_zero_components(
        {"car_total": "16.00", "car_run": "16.00", "car_buy": "1.00"}
    ) == set()


def test_composition_item_accepts_explicit_zero_without_unit() -> None:
    segment = (
        "2025年，本单位收入预算206万元，其中：财政拨款收入206万元，"
        "事业收入为0；事业单位经营收入为0；其他收入为0。"
    )
    item_re = _COMPOSITIONS[0][1]
    invalid: list[str] = []
    items, _ = _composition_item_matches(segment, item_re, invalid)
    assert not invalid, invalid
    total = sum(value for _match, value in items)
    assert total == Decimal("206")


def test_zero_amount_match_behaves_like_match() -> None:
    shim = _ZeroAmountMatch("事业收入为0", "事业收入", "0", 3, 8)
    assert shim[0] == "事业收入为0"
    assert shim["label"] == "事业收入" and shim["number"] == "0" and shim["unit"] == "万元"
    assert _composition_scope(shim["label"]) == frozenset({"事业收入"})
