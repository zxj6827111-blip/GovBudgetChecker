"""Regression tests for 2026-11-28 review false positives, stage anchors, and malformed numbers."""

from __future__ import annotations

import re
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from src.engine.checklist_content_rules import CMM020_ShareSum, CMM024_CompositionSum
from src.engine.checklist_final_rules import R33251_FunctionalDetailCompleteness
from src.engine.checklist_text_rules import CMM011_AmountUnitWan
from src.engine.fact_context import FactContext
from src.engine.native_issue_dedup import deduplicate_native_issues
from src.engine.native_narrative_checks import _NUMBER as NATIVE_NUMBER
from src.engine.rule_outcome import RuleDeferred
from src.engine.rules_v33 import (
    R33107_BasicExpense_Check,
    build_document,
    near_number,
    near_strict_number,
)
from src.engine.three_public_disclosure_policy import _NUMBER as POLICY_NUMBER
from src.schemas.parse_artifact import FiscalFact
from src.utils.narration import extract_amounts


def _doc(pages, kind="final", tables=None, path="/tmp/review_fixes.pdf"):
    doc = build_document(
        path,
        list(pages),
        tables if tables is not None else [[] for _ in pages],
        1000,
    )
    doc.report_kind = kind
    return doc


def test_v33251_anchor_tracks_budget_and_final_stage_and_preserves_dedup_key() -> None:
    # Case A: only final sum mismatches; highlight must land on 支出决算, not 年初预算
    page_final_only = (
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "一般公共预算财政拨款支出年初预算为 53,341.19 万元，支\n"
        "出决算为 130,544.80 万元，完成年初预算的 244.73%。其中：\n"
        "1、社会保障和就业支出（类）行政事业单位养老支出（款）行政单位离退休（项）。"
        "年初预算为 53,341.19 万元，支出决算为 130,547.41 万元。\n"
        "六、一般公共预算财政拨款基本支出决算情况说明"
    )
    doc_a = _doc([page_final_only])
    issues_a = R33251_FunctionalDetailCompleteness().apply(doc_a)
    sum_issues_a = [i for i in issues_a if "逐项列示的支出决算合计" in i.message]
    assert len(sum_issues_a) == 1
    ev_a = sum_issues_a[0].evidence_text or ""
    assert "130,544.80" in ev_a
    assert "53,341.19" not in ev_a
    assert sum_issues_a[0].location["pos"] > page_final_only.index("53,341.19")
    calc_inc = sum_issues_a[0].location["calculation_evidence"]["included"]
    assert calc_inc[0].get("item_head") == "1、行政单位离退休（项）"

    from src.services.engine_rule_runner import EngineRuleRunner

    expected, actual, diff, *_ = EngineRuleRunner._calculation_fields(
        sum_issues_a[0].location, "V33-251", "v3_3"
    )
    assert expected == "130544.80"
    assert actual == "130547.41"
    assert diff == "2.61"

    # Case B: both budget and final mismatch -> distinct anchors, but identical detail_section_anchor for dedup
    page_both = (
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "一般公共预算财政拨款支出年初预算为 20.00 万元，支出决算为 15.00 万元。其中：\n"
        "1、一般公共服务支出（类）财政事务（款）行政运行（项）。"
        "年初预算为 10.00 万元，支出决算为 10.00 万元。\n"
        "六、一般公共预算财政拨款基本支出决算情况说明"
    )
    doc_b = _doc([page_both])
    facts = [
        FiscalFact(
            fact_uid="f1",
            table_code="FIN_05_general_public_expenditure",
            indicator="total_actual",
            instance_uid="FIN_05_general_public_expenditure",
            subject_code="2010601",
            subject_name="行政运行",
            unit="万元",
            raw_value="10.00",
            normalized_value=Decimal("10.00"),
            org_name="甲局",
            fiscal_year=2025,
            period="本年",
            budget_stage="决算",
        )
    ]
    doc_b.fact_context = FactContext(
        facts, "b" * 64, "run", org_name="甲局", fiscal_year=2025, report_kind="final"
    )
    issues_b = R33251_FunctionalDetailCompleteness().apply(doc_b)
    sum_issues_b = [i for i in issues_b if "逐项列示的" in i.message]
    assert len(sum_issues_b) == 2
    budget_issue = next(i for i in sum_issues_b if i.location.get("checklist_item") == "C-11")
    final_issue = next(i for i in sum_issues_b if i.location.get("checklist_item") == "C-12")
    assert "20.00" in (budget_issue.evidence_text or "")
    assert "15.00" in (final_issue.evidence_text or "")
    assert "20.00" not in (final_issue.evidence_text or "")
    assert budget_issue.location["detail_section_anchor"] == final_issue.location["detail_section_anchor"]

    payloads = [
        {
            "id": f"v251-{idx}",
            "rule_id": item.rule,
            "severity": item.severity,
            "message": item.message,
            "location": item.location,
            "evidence_text": item.evidence_text,
        }
        for idx, item in enumerate(sum_issues_b)
    ]
    merged = deduplicate_native_issues(payloads, doc_b)
    assert len(merged) == 1
    assert len(merged[0]["location"]["detail_sum_checks"]) == 2

    # Case C: adjusted budget variant anchors final mismatch to 决算执行数
    page_adj = (
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "一般公共预算财政拨款支出年初预算为 100.00 万元，调整后预算为 120.00 万元，"
        "年终决算执行数为 110.00 万元。其中：\n"
        "1、一般公共服务支出（类）财政事务（款）行政运行（项）。"
        "年初预算为 100.00 万元，支出决算为 95.00 万元。\n"
        "六、一般公共预算财政拨款基本支出决算情况说明"
    )
    doc_c = _doc([page_adj])
    issues_c = R33251_FunctionalDetailCompleteness().apply(doc_c)
    sum_issues_c = [i for i in issues_c if "逐项列示的支出决算合计" in i.message]
    assert len(sum_issues_c) == 1
    assert "110.00" in (sum_issues_c[0].evidence_text or "")
    assert "100.00" not in (sum_issues_c[0].evidence_text or "")


def test_cmm011_cross_page_unit_split() -> None:
    # Split before 万元 across pages -> no false positive
    doc_split_wan = _doc([
        "封面",
        "地方政府其他一般债务还本支出。年初预算为0 万元，支出决算为26,000.00",
        "万元。决算数大于预算数的主要原因：年中增加了还本支出。",
    ])
    assert CMM011_AmountUnitWan().apply(doc_split_wan) == []

    # Split between 万 and 元 across pages -> no false positive
    doc_split_mid = _doc([
        "封面",
        "年初预算为 0 万元，支出决算为 145.32 万",
        "元。决算数大于预算数。",
    ])
    assert CMM011_AmountUnitWan().apply(doc_split_mid) == []

    # Genuine missing unit at end of page (followed by period) -> still flagged
    doc_real_missing = _doc([
        "封面",
        "地方政府其他一般债务还本支出。年初预算为0 万元，支出决算为26,000.00。",
        "万元。下一段。",
    ])
    issues = CMM011_AmountUnitWan().apply(doc_real_missing)
    assert len(issues) == 1
    assert "26,000.00" in issues[0].message


def test_cmm020_cross_page_share_sum_and_bad_grouping() -> None:
    doc_ok = _doc([
        "封面",
        "一般公共预算财政拨款支出100.00万元，主要用于以下方面：社会保障支出60.00万元，占60.00%；",
        "城乡社区支出40.00万元，占40.00%。",
    ])
    assert CMM020_ShareSum().apply(doc_ok) == []

    doc_bad = _doc([
        "封面",
        "一般公共预算财政拨款支出100.00万元，主要用于以下方面：社会保障支出60.00万元，占60.00%；",
        "城乡社区支出30.00万元，占30.00%。",
    ])
    issues_bad = CMM020_ShareSum().apply(doc_bad)
    assert len(issues_bad) == 1 and "90%" in issues_bad[0].message

    # _amount_share_issues flags 79,85.49 grouping error instead of miscomputing
    doc_group = _doc([
        "封面",
        "本年支出合计100.00万元，其中基本支出79,85.49万元，占50.00%。",
    ])
    issues_group = CMM020_ShareSum()._amount_share_issues(doc_group)
    assert len(issues_group) == 1
    assert "千分位错位" in issues_group[0].message


def test_cmm024_cross_page_composition_sum() -> None:
    doc_ok = _doc([
        "封面",
        "本年收入合计100.00万元，其中：财政拨款收入60.00万元，",
        "事业收入40.00万元。",
    ])
    assert CMM024_CompositionSum().apply(doc_ok) == []

    doc_bad = _doc([
        "封面",
        "本年收入合计100.00万元，其中：财政拨款收入60.00万元，",
        "事业收入30.00万元。",
    ])
    issues_bad = CMM024_CompositionSum().apply(doc_bad)
    assert len(issues_bad) == 1 and "收入构成" in issues_bad[0].message


@pytest.mark.parametrize("page_break", [False, True])
@pytest.mark.parametrize("first_amount", ["30.00", "40.00"])
def test_cmm024_independent_compositions_close_previous_list(page_break, first_amount) -> None:
    import pymupdf

    first = f"本年收入合计100.00万元，其中：财政拨款收入60.00万元，事业收入{first_amount}万元"
    second = ("本年收入合计", "80.00万元，其中：", "经营收入50.00万元，其他收入30.00万元。")
    pages = [("封面",), (first,), second] if page_break else [("封面",), (first, *second)]
    with pymupdf.open() as pdf:
        for lines in pages:
            page = pdf.new_page()
            for index, line in enumerate(lines):
                page.insert_text((48, 60 + 25 * index), line, fontname="china-s", fontsize=10)
        with pymupdf.open(stream=pdf.tobytes(), filetype="pdf") as source:
            texts = [page.get_text() for page in source]

    issues = CMM024_CompositionSum().apply(_doc(texts))
    if first_amount == "40.00":
        assert issues == []
    else:
        finding, = issues
        assert finding.location["page"] == 2
        assert finding.location["expected"] == "100.00"
        assert finding.location["actual"] == "90.00"
        assert {ref["page"] for ref in finding.location["table_refs"]} == {2}
        assert [ref["anchor_text"] for ref in finding.location["table_refs"]] == ["本年收入合计100.00万元"]


@pytest.mark.parametrize("first_part", [30, 40])
def test_cmm024_boundary_at_next_cross_page_total(first_part) -> None:
    doc = _doc([
        "封面",
        f"本年支出合计100.00万元，其中：基本支出60.00万元，项目支出{first_part}.00万元",
        "本年支出合计80.",
        "00万元，其中：经营支出50.00万元，上缴上级支出30.00万元。",
    ])
    issues = CMM024_CompositionSum().apply(doc)
    if first_part == 40:
        assert issues == []
    else:
        finding, = issues
        assert finding.location["page"] == 2
        assert finding.location["actual"] == "90.00"
        assert {ref["page"] for ref in finding.location["table_refs"]} == {2}


def test_cmm024_does_not_join_split_total_across_unreadable_page() -> None:
    doc = _doc([
        "封面",
        "本年支出合计100.",
        "第3页",
        "00万元，其中：基本支出60.00万元，项目支出30.00万元。",
    ])
    assert CMM024_CompositionSum().apply(doc) == []


def test_near_number_and_v33107_reject_malformed_comma_amounts() -> None:
    assert near_number("一般公共预算财政拨款基本支出 79,85.49 万元。", ["基本支出", "合计"]) is None
    sv1 = near_strict_number("一般公共预算财政拨款基本支出 79,85.49 万元。", ["基本支出", "合计"])
    assert sv1 is not None and sv1.status == "invalid" and sv1.raw_text == "79,85.49"

    assert near_number("基本支出 5,465.41.00 万元。", ["基本支出"]) is None
    sv2 = near_strict_number("基本支出 5,465.41.00 万元。", ["基本支出"])
    assert sv2 is not None and sv2.status == "invalid" and sv2.raw_text == "5,465.41.00"

    assert near_number("基本支出 79，85.49 万元。", ["基本支出"]) is None
    sv3 = near_strict_number("基本支出 79，85.49 万元。", ["基本支出"])
    assert sv3 is not None and sv3.status == "invalid" and sv3.raw_text == "79,85.49"

    # Must not fall through past invalid primary value to grab a later sentence
    cross_sent = "一般公共预算财政拨款基本支出 79,85.49 万元。\n其中基本支出 100.00 万元。"
    assert near_number(cross_sent, ["基本支出", "合计"]) is None
    sv_cross = near_strict_number(cross_sent, ["基本支出", "合计"])
    assert sv_cross is not None and sv_cross.status == "invalid"

    # Multi-year sentence must not split 7,985.49 at its thousands comma
    assert near_number(
        "2025年基本支出 7,985.49 万元，较2024年增加 100.00 万元。",
        ["基本支出"],
        target_year=2025,
    ) == 7985.49

    # V33-107 raises RuleDeferred instead of fabricating 79.0 mismatch
    page_sec6 = (
        "一般公共预算财政拨款基本支出决算表\n单位：万元\n"
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
        "一般公共预算财政拨款基本支出 79,85.49 万元。其中：人员经费 7,195.63 万元；"
        "公用经费 789.86 万元。"
    )
    t6_table = [
        ["经济分类科目名称", "决算数"],
        ["人员经费合计", "7,195.63"],
        ["公用经费合计", "789.86"],
    ]
    doc_107 = _doc([page_sec6], tables=[[t6_table]])
    with pytest.raises(RuleDeferred) as exc_info:
        R33107_BasicExpense_Check().apply(doc_107)
    assert "79,85.49" in exc_info.value.detail


def test_narration_and_native_number_regex_never_slice_malformed_comma() -> None:
    assert extract_amounts("支出决算为 79,85.49 万元") == []
    assert extract_amounts("支出决算为 5,465.41.00 万元") == []
    assert extract_amounts("支出决算为 7,985.49 万元") == [(7985.49, "万元")]
    assert extract_amounts("其中,100.00万元") == [(100.0, "万元")]

    for pat in (NATIVE_NUMBER, POLICY_NUMBER):
        assert re.findall(rf"{pat}(?=万元)", "79,85.49万元") == []
        assert re.findall(rf"{pat}(?=万元)", "5,465.41.00万元") == []
        assert re.findall(rf"{pat}(?=万元)", "7,985.49万元") == ["7,985.49"]
        assert re.findall(rf"{pat}(?=万元)", "其中,100.00万元") == ["100.00"]


def test_cmm020_four_page_share_sum_passes_and_truncated_defers() -> None:
    """[P1-4] 连续四页的完整占比分项应读取到句末通过；被表格打断或截断时应转待人工复核。"""
    doc_four_pages = _doc([
        "封面",
        "一般公共预算财政拨款支出100.00万元，主要用于以下方面：社会保障支出25.00万元，占25.00%；",
        "城乡社区支出25.00万元，占25.00%；",
        "卫生健康支出25.00万元，占25.00%；",
        "节能环保支出25.00万元，占25.00%。",
    ])
    assert CMM020_ShareSum().apply(doc_four_pages) == []

    doc_four_pages_bad = _doc([
        "封面",
        "一般公共预算财政拨款支出100.00万元，主要用于以下方面：社会保障支出25.00万元，占25.00%；",
        "城乡社区支出25.00万元，占25.00%；",
        "卫生健康支出25.00万元，占25.00%；",
        "节能环保支出15.00万元，占15.00%。",
    ])
    issues_bad = CMM020_ShareSum().apply(doc_four_pages_bad)
    assert len(issues_bad) == 1 and "90%" in issues_bad[0].message

    # 中间遇到表格页（打断跨页续文，未见句末），已读三项 75% 须转 RuleDeferred 而非误判“列示不全”
    doc_truncated_by_table = _doc(
        [
            "封面",
            "一般公共预算财政拨款支出100.00万元，主要用于以下方面：社会保障支出25.00万元，占25.00%；",
            "城乡社区支出25.00万元，占25.00%；",
            "卫生健康支出25.00万元，占25.00%；",
            "附表插页\n单位：万元",
            "节能环保支出25.00万元，占25.00%。",
        ],
        tables=[[], [], [], [], [[["项目", "金额"], ["合计", "100.00"]]], []],
    )
    with pytest.raises(RuleDeferred) as caught:
        CMM020_ShareSum().apply(doc_truncated_by_table)
    assert caught.value.partial_issues == []
    assert "75%" in caught.value.detail


def test_cmm020_and_cmm024_defer_when_truncated_at_exact_sum_and_emit_multipage_evidence() -> None:
    """[P1-2][P2-3] 截断前恰好读到 100%/总额时仍须转 RuleDeferred，完整跨页报错须携带 pages 与 table_refs。"""
    from src.engine.checklist_content_rules import CMM020_ShareSum, CMM024_CompositionSum
    from src.engine.rule_outcome import RuleDeferred

    # 1) CMM-020：截断前 4 项恰好合计 100%，中间插表格页且后续还有项目 -> 禁止静默通过，须转 RuleDeferred
    doc_share_100_truncated = _doc(
        [
            "封面",
            "一般公共预算财政拨款支出100.00万元，主要用于以下方面：社会保障支出25.00万元，占25.00%；",
            "城乡社区支出25.00万元，占25.00%；",
            "卫生健康支出25.00万元，占25.00%；",
            "住房保障支出25.00万元，占25.00%；",
            "附表插页\n单位：万元",
            "节能环保支出15.00万元，占15.00%。",
        ],
        tables=[[], [], [], [], [], [[["项目", "金额"], ["合计", "115.00"]]], []],
    )
    with pytest.raises(RuleDeferred) as caught_share:
        CMM020_ShareSum().apply(doc_share_100_truncated)
    assert caught_share.value.partial_issues == []
    assert "100%" in caught_share.value.detail

    # 2) CMM-020：完整 4 页合计数为 90% -> 报错且带齐 pages=[2, 3, 4, 5] 与跨页 table_refs
    doc_four_pages_bad = _doc([
        "封面",
        "一般公共预算财政拨款支出100.00万元，主要用于以下方面：社会保障支出25.00万元，占25.00%；",
        "城乡社区支出25.00万元，占25.00%；",
        "卫生健康支出25.00万元，占25.00%；",
        "节能环保支出15.00万元，占15.00%。",
    ])
    issues_share = CMM020_ShareSum().apply(doc_four_pages_bad)
    assert len(issues_share) == 1
    loc_share = issues_share[0].location
    assert loc_share["page"] == 2
    assert loc_share["pages"] == [2, 3, 4, 5]
    ref_pages = {r["page"] for r in loc_share["table_refs"]}
    assert {2, 3, 4, 5}.issubset(ref_pages)

    # 3) CMM-024：截断前构成项加总恰好等于总额但被表格中断 -> 须转 RuleDeferred
    doc_comp_truncated = _doc(
        [
            "封面",
            "本年支出合计为100.00万元，其中：基本支出60.00万元，",
            "项目支出40.00万元，",
            "附表插页\n单位：万元",
            "上缴上级支出10.00万元。",
        ],
        tables=[[], [], [], [[["科目", "金额"], ["合计", "110.00"]]], []],
    )
    with pytest.raises(RuleDeferred) as caught_comp:
        CMM024_CompositionSum().apply(doc_comp_truncated)
    assert caught_comp.value.partial_issues == []
    assert "100.00" in caught_comp.value.detail

    # 4) CMM-024：跨页构成项加总不一致 -> 报错且带齐多页 pages 与 table_refs
    doc_comp_bad = _doc([
        "封面",
        "本年支出合计为100.00万元，其中：基本支出60.00万元，",
        "项目支出30.00万元。",
    ])
    issues_comp = CMM024_CompositionSum().apply(doc_comp_bad)
    assert len(issues_comp) == 1
    loc_comp = issues_comp[0].location
    assert loc_comp["page"] == 2
    assert loc_comp["pages"] == [2, 3]
    comp_ref_pages = {r["page"] for r in loc_comp["table_refs"]}
    assert {2, 3}.issubset(comp_ref_pages)


@pytest.mark.parametrize("page_margin", ["none", "page-number", "repeated"])
@pytest.mark.parametrize(("rule_id", "first_item", "second_item", "last_item", "subtotal"), [
    ("CMM-020", "主要用于以下方面：基本支出60.00万元，占60.00%；",
     "项目支出30.00万元，占30.00%；", "其他支出10.00万元，占10.00%。", "90%"),
    ("CMM-024", "本年支出合计100.00万元，其中：基本支出60.00万元，",
     "项目支出30.00万元，", "上缴上级支出10.00万元。", "90.00万元"),
])
def test_list_continues_into_unreadable_final_page(
    rule_id, first_item, second_item, last_item, subtotal, page_margin,
) -> None:
    import pymupdf
    from src.engine.checklist_content_rules import CMM020_ShareSum, CMM024_CompositionSum
    from src.engine.rule_outcome import RuleDeferred

    rule = (CMM020_ShareSum if rule_id == "CMM-020" else CMM024_CompositionSum)()
    header = "上海市普陀区示例局2025年度部门决算"
    footer = "上海市普陀区示例局"

    def add_margins(page, number, *, top):
        if top and page_margin == "repeated":
            page.insert_text((72, 30), header, fontname="china-s")
        if not top:
            if page_margin == "repeated":
                page.insert_text((72, 774), footer, fontname="china-s")
            if page_margin in {"repeated", "page-number"}:
                page.insert_text((260, 800), f"第 {number} 页", fontname="china-s")

    with pymupdf.open() as source, pymupdf.open() as scanner:
        for number, line in enumerate(("封面", first_item, second_item), 1):
            page = source.new_page()
            add_margins(page, number, top=True)
            page.insert_text((72, 72), line, fontname="china-s")
            add_margins(page, number, top=False)
        scan_page = scanner.new_page()
        scan_page.insert_text((72, 72), last_item, fontname="china-s")
        last = source.new_page()
        last.insert_image(last.rect, pixmap=scan_page.get_pixmap())
        add_margins(last, 4, top=True)
        add_margins(last, 4, top=False)
        assert last.get_images()
        expected_margin = {
            "none": "",
            "page-number": "第4页",
            "repeated": f"{header}{footer}第4页",
        }
        assert re.sub(r"\s+", "", last.get_text()) == expected_margin[page_margin]
        pages = [page.get_text() for page in source]

    with pytest.raises(RuleDeferred) as deferred:
        rule.apply(_doc(pages))
    assert subtotal in deferred.value.detail
    assert deferred.value.partial_issues == []
    def readable_end(item):
        return f"{header}\n{item}\n{footer}\n第4页" if page_margin == "repeated" else item

    assert rule.apply(_doc([*pages[:-1], readable_end(last_item)])) == []
    finding, = rule.apply(_doc([*pages[:-1], readable_end(last_item.replace("10.00", "15.00"))]))
    assert finding.location["pages"] == [2, 3, 4]
    assert any(ref["page"] == 4 and "15.00" in ref["span"] for ref in finding.location["table_refs"])


@pytest.mark.parametrize("intro", [
    ("主要用于以下方面：",),
    ("主要用于以下", "方面："),
    ("主要用于", "以下几个", "方面："),
])
def test_repeated_list_introduction_remains_in_readable_body(intro) -> None:
    import pymupdf
    from src.engine.checklist_content_rules import CMM020_ShareSum

    with pymupdf.open() as pdf:
        for lines in (
            ("封面",),
            (*intro, "教育支出60.00万元，占60.00%；", "文化支出30.00万元，占30.00%。"),
            (*intro, "住房支出50.00万元，占50.00%；", "卫生支出50.00万元，占50.00%。"),
        ):
            page = pdf.new_page()
            for index, line in enumerate(lines):
                page.insert_text((72, 100 + index * 25), line, fontname="china-s")
        with pymupdf.open(stream=pdf.tobytes(), filetype="pdf") as source:
            texts = [page.get_text() for page in source]

    finding, = CMM020_ShareSum().apply(_doc(texts))
    assert finding.location["page"] == 2
    assert "合计为90%" in finding.message


@pytest.mark.parametrize("fold_unit", [False, True])
@pytest.mark.parametrize(("label", "bad", "good"), [
    ("本年支出合计", "基本支出60.00万元，项目支出30.00万元。", "基本支出60.00万元，项目支出40.00万元。"),
    ("本年收入合计", "财政拨款收入60.00万元，其他收入30.00万元。", "财政拨款收入60.00万元，其他收入40.00万元。"),
])
def test_repeated_composition_total_label_remains_in_readable_body(label, bad, good, fold_unit) -> None:
    import pymupdf
    from src.engine.checklist_content_rules import CMM024_CompositionSum

    def split_items(items):
        return (items.removesuffix("万元。"), "万元。") if fold_unit else (items,)

    with pymupdf.open() as pdf:
        for lines in (
            ("封面",),
            ("上海市普陀区示例局", label, "100.00万元，其中：", *split_items(bad)),
            ("上海市普陀区示例局", label, "100.00万元，其中：", *split_items(good)),
        ):
            page = pdf.new_page()
            for index, line in enumerate(lines):
                page.insert_text((72, 50 + index * 25), line, fontname="china-s")
        with pymupdf.open(stream=pdf.tobytes(), filetype="pdf") as source:
            texts = [page.get_text() for page in source]

    finding, = CMM024_CompositionSum().apply(_doc(texts))
    assert finding.location["page"] == 2
    assert finding.location["expected"] == "100.00"
    assert finding.location["actual"] == "90.00"
    assert "相差10.00万元" in finding.message


def test_v33107_invalid_literal_emits_structured_reason_and_cascades_under_cmm010() -> None:
    from src.engine.checklist_text_rules import CMM010_AmountFormat
    from src.engine.diagnostic_fields import lookup_failure
    from src.services.obligation_finding_coverage import cascade_root_issue_ids
    from src.services.review_lifecycle_service import blocking_coverage_obligations

    page_t6 = "一般公共预算财政拨款基本支出决算表\n单位：万元"
    t6_table = [
        ["经济分类科目名称", "决算数"],
        ["人员经费合计", "7,195.63"],
        ["公用经费合计", "789.86"],
    ]
    page_sec6 = (
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
        "一般公共预算财政拨款基本支出 79,85.49 万元。其中：人员经费 7,195.63 万元；"
        "公用经费 789.86 万元。"
    )
    doc = _doc([page_t6, page_sec6], tables=[[t6_table], []])

    cmm_issues = CMM010_AmountFormat().apply(doc)
    cmm_hit = next(i for i in cmm_issues if "79,85.49" in i.message)
    assert cmm_hit.location.get("defect_type") == "invalid_text_number_format"
    assert cmm_hit.location.get("raw_value") == "79,85.49万元"
    assert cmm_hit.location.get("page") == 2

    with pytest.raises(RuleDeferred) as exc_info:
        R33107_BasicExpense_Check().apply(doc)
    assert exc_info.value.reason_codes == ["text_statement_unparsed"]
    assert "第2页" in exc_info.value.detail
    assert "79,85.49" in exc_info.value.detail
    gap_entries = lookup_failure(doc, exc_info.value.detail)
    assert gap_entries and gap_entries[0]["reason_codes"] == ["text_statement_unparsed"]
    assert gap_entries[0]["missing_operands"][0]["page"] == 2

    new_finding = {
        "id": "cmm10-text-new",
        "rule_id": "CMM-010",
        "severity": "medium",
        "title": "金额数字格式不规范（千分位错位）",
        "message": cmm_hit.message,
        "location": cmm_hit.location,
        "evidence": [{"page": 2, "text": "79,85.49 万元"}],
    }
    ob_new = SimpleNamespace(
        obligation_id="OBL-TXT-T6",
        status="insufficient_data",
        blocks_gate=True,
        checkers=("V33-107",),
        reason_codes=("text_statement_unparsed",),
        detail=exc_info.value.detail,
        blocked_by=(),
        missing_operands=tuple(gap_entries[0]["missing_operands"]),
    )
    assert cascade_root_issue_ids(ob_new, {"rule_findings": [new_finding]}) == ["cmm10-text-new"]
    assert blocking_coverage_obligations(
        [ob_new],  # type: ignore[list-item]
        {"rule_findings": [new_finding]},
        visible_issue_ids={"cmm10-text-new"},
    ) == []

    # 兼容已落盘旧快照：CMM-010 无 defect_type，OBL-TXT-T6 无第N页、reason_codes=["rule_no_reason"]
    legacy_finding: dict[str, Any] = {
        "id": "cmm10-legacy",
        "rule_id": "CMM-010",
        "severity": "medium",
        "title": "金额数字格式不规范（千分位错位）",
        "message": "金额数字格式不规范（千分位错位）：“79,85.49万元”，应使用半角逗号作千分位、保留一个小数点（如 7,985.49万元）。",
        "location": {"page": 30, "checklist_item": "C-15"},
        "evidence": [{"page": 30, "text": "79,85.49 万元"}],
    }
    ob_legacy = SimpleNamespace(
        obligation_id="OBL-TXT-T6",
        status="insufficient_data",
        blocks_gate=True,
        checkers=("V33-107",),
        reason_codes=("rule_no_reason",),
        detail="说明文本中基本支出合计金额格式异常（“79,85.49”），无法可靠取数；结构：原因：规则未给出具体原因",
        blocked_by=(),
        missing_operands=(),
    )
    assert cascade_root_issue_ids(ob_legacy, {"rule_findings": [legacy_finding]}) == ["cmm10-legacy"]
    assert blocking_coverage_obligations(
        [ob_legacy],  # type: ignore[list-item]
        {"rule_findings": [legacy_finding]},
        visible_issue_ids={"cmm10-legacy"},
    ) == []

    repeated_literal = {
        **legacy_finding,
        "id": "cmm10-p7",
        "location": {**legacy_finding["location"], "page": 7},
        "evidence": [{"page": 7, "text": "79,85.49 万元"}],
    }
    for fixes in ([legacy_finding, repeated_literal], [repeated_literal, legacy_finding]):
        snapshot = {"rule_findings": fixes}
        assert cascade_root_issue_ids(ob_legacy, snapshot) == []
        assert blocking_coverage_obligations(
            [ob_legacy], snapshot, visible_issue_ids={item["id"] for item in fixes},  # type: ignore[list-item]
        ) == [ob_legacy]
        assert blocking_coverage_obligations(
            [ob_legacy], snapshot, visible_issue_ids={"cmm10-legacy"},  # type: ignore[list-item]
        ) == [ob_legacy]
        located = SimpleNamespace(
            **{**vars(ob_legacy), "detail": ob_legacy.detail.replace("“79,85.49”", "“79,85.49”，第30页")}
        )
        assert cascade_root_issue_ids(located, snapshot) == ["cmm10-legacy"]

    # 负控：缺少 CMM-010 / 非正式问题 / 字面量不一致 / 页码不一致 / 混合无关原因 -> 不得归并
    non_formal = {**new_finding, "severity": "manual_review"}
    assert cascade_root_issue_ids(ob_new, {"rule_findings": []}) == []
    assert cascade_root_issue_ids(ob_new, {"rule_findings": [non_formal]}) == []
    assert cascade_root_issue_ids(
        SimpleNamespace(
            obligation_id="OBL-TXT-T6",
            status="insufficient_data",
            reason_codes=("text_statement_unparsed",),
            detail="说明文本中基本支出合计金额格式异常（“12,34.56”，第2页），无法可靠取数",
            blocked_by=(),
            missing_operands=(),
        ),
        {"rule_findings": [new_finding]},
    ) == []
    assert cascade_root_issue_ids(
        SimpleNamespace(
            obligation_id="OBL-TXT-T6",
            status="insufficient_data",
            reason_codes=("text_statement_unparsed",),
            detail="说明文本中基本支出合计金额格式异常（“79,85.49”，第99页），无法可靠取数",
            blocked_by=(),
            missing_operands=(),
        ),
        {"rule_findings": [new_finding]},
    ) == []
    assert cascade_root_issue_ids(
        SimpleNamespace(
            obligation_id="OBL-TXT-T6",
            status="insufficient_data",
            reason_codes=("text_statement_unparsed",),
            detail=f"{exc_info.value.detail}；基本支出决算表缺少关键行: 公用经费",
            blocked_by=(),
            missing_operands=(),
        ),
        {"rule_findings": [new_finding]},
    ) == []
