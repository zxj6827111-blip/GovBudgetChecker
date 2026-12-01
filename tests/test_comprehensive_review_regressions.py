"""固定复验的 119 场景：读取导出 Excel、重读生成 PDF，验证客户实际结果。"""
from __future__ import annotations

import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pymupdf
import pdfplumber
import pytest

from src.db.connection import DatabaseConnection
from src.engine.checklist_content_rules import CMM020_ShareSum, CMM024_CompositionSum
from src.engine.pipeline import build_issues_payload
from src.engine.rule_outcome import RuleDeferred
from src.engine.rules_v33 import build_document
from src.services.customer_report_export import build_customer_dual_artifacts, build_customer_xlsx_bytes
from src.services.evidence_guard import apply_evidence_completeness
from src.services.pdf_page_extract import extract_tables_from_page, extract_visible_text_from_page
from src.services.rule_source_binding import bind_rule_sources, verify_bound_rule_locations
from tests.test_customer_report_export import _read_xlsx_sheets


CASES = json.loads((Path(__file__).parent / "fixtures/comprehensive_review_cases.json").read_text())
FAMILIES = {
    "reception": (26, "公务接待批次及人数", "3批8人"),
    "overseas": (24, "因公出国团组数及人数", "2团7人"),
    "vehicle_purchase": (25, "公务用车购置数量及保有量", "购置3辆、保有量8辆"),
}


def _export_quantity_cells(case):
    row, subject, _ = FAMILIES[case["family"]]
    oid, scope = "OBL-SG-COUNTS", "grp:coverage"
    review = {
        "obligation_review": {"items": [{"obligation_id": oid, "scope_decisions": case.get("scope_decisions") or {scope: {
            "decision": "verified_ok", "note": case["note"], "evidence_reference": case["source"],
        }}}]},
        "unfinished_check_groups": [{"decision_scope": scope, "blocks_completion": True,
                                     "blocking_obligation_ids": [oid], "subject": subject}],
        "check_receipts": [{"obligation_id": oid, "rule_id": "V33-SG-COMPLETION",
                            "sub_check_id": "quantity:" + case["family"], "status": "insufficient_data"}],
    }
    if case.get("scope_decisions"):
        review["unfinished_check_groups"] = []
    data, *_ = build_customer_xlsx_bytes("comprehensive-review", {
        "status": "done", "review_status": "completed", "report_kind": "final", "review_report": review,
        "fiscal_year": case.get("fiscal_year"),
    })
    cells = _read_xlsx_sheets(data)["sheets"]["公开情况检查表"]["cells"]
    return cells[f"D{row}"], cells[f"E{row}"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: f'{case["family"]}-{case["case"]}')
def test_frozen_comprehensive_review_case(case, tmp_path):
    if case["type"] == "Excel":
        conclusion, explanation = _export_quantity_cells(case)
        assert conclusion in case["expected"], explanation
        if case["case"] == "later-correction":
            assert FAMILIES[case["family"]][2] in explanation
            assert "原件引文" in explanation  # 新备注与旧引文必须可区分来源。
        return

    # 用真实 PDF 文本提取结果检查分页与独立数字行，而非只测手写字符串。
    with pymupdf.open() as pdf:
        for lines in [["2025年度部门决算"], *case["pages"]]:
            page = pdf.new_page(width=920, height=650)
            for index, line in enumerate(lines):
                page.insert_text((44, 60 + index * 24), line, fontsize=10, fontname="china-s")
        data = pdf.tobytes()
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        texts = [page.get_text() for page in pdf]
    doc = build_document(str(tmp_path / "source.pdf"), texts, [[] for _ in texts], len(data))
    doc.report_kind = "final"
    rule = CMM024_CompositionSum() if case["family"].startswith("CMM024") else CMM020_ShareSum()
    issues = rule.apply(doc)
    actual = [Decimal(issue.location.get("actual", issue.location.get("share_total"))) for issue in issues]
    assert actual == [Decimal(value) for value in case["expected"]]


@pytest.mark.parametrize("family,cost", [("reception", "公务接待费"), ("overseas", "因公出国（境）费")])
@pytest.mark.parametrize("template", [
    "本年{cost}预算支出为0.00万元。",
    "上年{cost}决算支出为0.00万元。",
    "本年{cost}较上年减少0.00万元。",
    "本年{cost}决算支出为0.80万元。",
])
def test_zero_exemption_requires_current_actual_spending(family, cost, template):
    for slot in ("note", "source"):
        case = {"family": family, "note": "已核实。", "source": "第8页三公经费说明。"}
        case[slot] = template.format(cost=cost)
        conclusion, _ = _export_quantity_cells(case)
        assert conclusion == "待复核"


@pytest.mark.parametrize("fragment", ["25.00", "25"])
def test_repeated_standalone_share_numbers_are_not_repeated_headers(fragment):
    texts = ["封面", "支出主要用于以下方面：基本支出占25.00%；"]
    texts += [f"项目支出占\n{fragment}\n%；\n第{page}页" for page in (3, 4)]
    texts += [f"经营支出占\n{fragment}\n%。"]
    doc = build_document("/tmp/repeated-fragments.pdf", texts, [[] for _ in texts], 100)
    doc.report_kind = "final"
    assert CMM020_ShareSum().apply(doc) == []


@pytest.mark.parametrize("family,cost", [("reception", "公务接待费"), ("overseas", "因公出国（境）费")])
def test_zero_spending_does_not_hide_conflicting_positive_actuals(family, cost):
    case = {"family": family, "note": f"本年{cost}决算支出为0.00万元。",
            "source": f"本年{cost}决算支出为0.80万元。"}
    conclusion, explanation = _export_quantity_cells(case)
    assert conclusion == "待复核"
    assert "金额证据矛盾" in explanation


@pytest.mark.parametrize("family,text,expected", [
    ("vehicle_purchase", "购置数量已核实且保有量见附表。", "待复核"),
    ("vehicle_purchase", "上年公务用车购置费为0万元，保有量6辆。", "待复核"),
    ("vehicle_purchase", "公务用车购置2辆，预计保有量6辆。", "待复核"),
    ("vehicle_purchase", "本年公务用车购置2辆，现有公务用车6辆。", "是"),
    ("reception", "已核实原件公务接待批次及人数见附表。", "待复核"),
    ("reception", "上年公务接待2批6人。", "待复核"),
    ("reception", "公务接待2批，人数6.5人。", "待复核"),
    ("reception", "本年未发生公务接待费。", "是"),
    ("reception", "本年国内公务接待支出决算为0.00万元。", "是"),
    ("overseas", "本年度未发生因公出国（境）费。", "是"),
    ("overseas", "本年因公出国（境）费决算数为0元。", "是"),
])
@pytest.mark.parametrize("source_key", ["note", "source"])
def test_quantity_evidence_period_reference_and_no_expense(family, text, expected, source_key):
    case = {"family": family, "note": "已核实。", "source": "第8页三公经费说明。", source_key: text}
    conclusion, _ = _export_quantity_cells(case)
    assert conclusion == expected


def test_grouped_positive_expense_blocks_zero_exemption():
    case = {"family": "reception", "note": "本年公务接待费支出决算为0.00万元。",
            "source": "本年公务接待费支出决算为1,000.00万元。"}
    conclusion, explanation = _export_quantity_cells(case)
    assert conclusion == "待复核"
    assert "1,000.00" in explanation


@pytest.mark.parametrize("family,note,source,expected", [
    ("reception", "上年度，公务接待费决算支出为0.00万元。", "", "待复核"),
    ("reception", "本年度，公务接待费决算支出为0.00万元。", "", "是"),
    ("reception", "2024年度公务接待费决算支出为0.00万元。", "", "是"),
    ("reception", "本年公务接待费决算支出0.00万元。", "2024年度公务接待费决算支出0.80万元。", "待复核"),
    ("reception", "本年公务接待费决算支出0.00万元。", "2023年度公务接待费决算支出0.80万元。", "是"),
    ("reception", "本年公务接待12批、1,200人。", "", "是"),
    ("reception", "本年公务接待12批、1200人。", "", "是"),
    ("reception", "本年公务接待12批、1,20人。", "", "待复核"),
    ("reception", "本年公务接待12批、1,200.5人。", "", "待复核"),
    ("overseas", "2023年度：因公出国（境）费支出决算为0.00万元。", "", "待复核"),
    ("overseas", "2024年度，因公出国（境）费支出决算为0.00万元。", "", "是"),
    ("vehicle_purchase", "本年无公务用车购置费预算，保有量6辆。", "本年公务用车购置费决算支出18万元。", "待复核"),
    ("vehicle_purchase", "本年公务用车购置费决算支出为0元，保有量6辆。", "", "是"),
    ("vehicle_purchase", "本年公务用车购置费决算支出为18万元，保有量6辆。", "", "待复核"),
    ("reception", "据上年度台账，公务接待费决算支出为0.00万元。", "", "待复核"),
    ("reception", "本年公务接待费决算支出0.00万元。", "依据2023年度决算，公务接待费决算支出为0.80万元。", "是"),
    ("reception", "本年公务接待费决算支出0.00万元。", "本年公务接待费决算支出：0.8万元。", "待复核"),
    ("reception", "本年公务接待费决算支出0.00万元。", "公务接待费2024年度决算支出为0.8万元。", "待复核"),
    ("reception", "本年公务接待费决算支出0.00万元（仅指外宾接待）。", "", "待复核"),
    ("reception", "本年公务接待12批、-1,200人。", "", "待复核"),
    ("reception", "本年公务接待12批、人数为6—8人。", "", "待复核"),
    ("reception", "本年公务接待12批、人数为六至八人。", "", "待复核"),
    ("reception", "公务接待2023年度12批、1200人。", "", "待复核"),
    ("reception", "本年公务接待12批、约6人。", "", "待复核"),
    ("overseas", "本年因公出国1团5人，以上数量须进一步确认。", "", "待复核"),
    ("vehicle_purchase", "本年预算口径，公务用车购置费支出为0元，保有量6辆。", "", "待复核"),
    ("vehicle_purchase", "本年采购计划，公务用车购置2辆，保有量6辆。", "", "待复核"),
    ("vehicle_purchase", "本年并未购置2辆，保有量6辆。", "", "待复核"),
    ("vehicle_purchase", "本年公务用车购置0辆，本单位无公务用车。", "上年度本单位现有公务用车6辆。", "是"),
])
def test_quantity_export_respects_fiscal_year_actual_expense_and_integer_format(family, note, source, expected):
    conclusion, explanation = _export_quantity_cells({
        "family": family, "note": note, "source": source, "fiscal_year": 2024,
    })
    assert conclusion == expected, explanation
    if "2024年度" in source:
        assert "本年决算金额证据矛盾" in explanation


def test_actual_spending_conflict_blocks_exemption_across_review_scopes():
    conclusion, explanation = _export_quantity_cells({
        "family": "reception", "note": "", "source": "", "fiscal_year": 2024,
        "scope_decisions": {
            "quantity:reception_batches": {"decision": "verified_ok", "note": "本年公务接待费决算支出0万元。"},
            "quantity:reception_people": {"decision": "verified_ok", "note": "本年公务接待费决算支出0.80万元，接待6人。"},
        },
    })
    assert conclusion == "待复核"
    assert "本年决算金额证据矛盾" in explanation
    assert "0.80万元" in explanation


@pytest.mark.parametrize("family,note,source,expected", [
    ("reception", "本年公务接待计划2批6人。", "本年公务接待费决算支出0.80万元。", "待复核"),
    ("reception", "本年公务接待预算安排2批，6人。", "", "待复核"),
    ("reception", "本年公务接待计划2批，实际接待3批7人。", "", "是"),
    ("reception", "本年公务接待费决算支出0万元。", "本年公务接待费决算支出0.80万元（与上年持平）。", "待复核"),
    ("reception", "本年公务接待费决算支出0万元。", "本年一般公共预算财政拨款公务接待费决算支出0.80万元。", "待复核"),
    ("reception", "本年公务接待2批6人（与上年持平）。", "", "是"),
    ("reception", "本年公务接待费决算支出0万元，仅指外宾接待。", "", "待复核"),
    ("reception", "本年公务接待境外来宾2批6人（仅统计外宾）。", "", "待复核"),
    ("reception", "仅统计外宾，本年公务接待2批6人。", "", "待复核"),
    ("reception", "本年公务接待共3批7人，其中外宾接待2批6人。", "", "是"),
    ("reception", "本年公务接待12批，人数为6%。", "", "待复核"),
    ("reception", "本年公务接待12批，人数为百分之六。", "", "待复核"),
    ("reception", "本年公务接待12批，人数为6成。", "", "待复核"),
    ("reception", "本年公务接待12批，人数为6个。", "", "待复核"),
    ("reception", "本年公务接待12批，人数为六点五人。", "", "待复核"),
    ("reception", "本年公务接待12批，人数为一百百人。", "", "待复核"),
    ("reception", "本年公务接待十二批、一百人。", "", "是"),
    ("reception", "本年公务接待十二批、一百二十三人。", "", "是"),
    ("vehicle_purchase", "本年公务用车购置2辆，预算口径，保有量6辆。", "", "待复核"),
    ("vehicle_purchase", "本年公务用车购置2辆，保有量6辆（与上年持平）。", "", "是"),
])
def test_quantity_export_uses_actual_complete_count_evidence(family, note, source, expected):
    conclusion, explanation = _export_quantity_cells({
        "family": family, "note": note, "source": source, "fiscal_year": 2024,
    })
    assert conclusion == expected, explanation
    if "0.80" in source and "支出0万元" in note:
        assert "本年决算金额证据矛盾" in explanation
        assert source.rstrip("。") in explanation


@pytest.mark.parametrize("note,expected", [
    ("本年公务接待实际2批（计划接待6人）。", "待复核"),
    ("本年公务接待实际2批计划接待6人。", "待复核"),
    ("公务接待2批仅计划6人。", "待复核"),
    ("公务接待2批6人（上年度实绩）。", "待复核"),
    ("本年公务接待2批6人（均为计划数）。", "待复核"),
    ("本年公务接待2批6人（2023年度实绩）。", "待复核"),
    ("本年公务接待2批6人（2024年度实绩）。", "是"),
    ("本年公务接待2批（上年接待8人），实际接待6人。", "是"),
    ("本年公务接待2批（计划接待8人），6人。", "是"),
    ("本年公务接待2批6人（其中外宾1批2人）。", "是"),
    ("本年公务接待2批（其中外宾1批2人）。", "待复核"),
    ("本年公务接待2批，陪餐人员6人。", "待复核"),
    ("本年公务接待2批，6人陪餐。", "待复核"),
    ("本年公务接待2批，6人负责陪餐工作。", "待复核"),
    ("本年公务接待2批，6人参与陪同接待工作。", "待复核"),
    ("本年公务接待2批，6人陪同来宾调研。", "待复核"),
    ("本年公务接待2批，6人均为本单位陪餐人员。", "待复核"),
    ("本年公务接待2批，6人负责陪餐工作，实际接待来宾5人。", "是"),
    ("本年公务接待2批，接待来宾5人，另有6人负责陪餐工作。", "是"),
    ("本年公务接待2批，工作人员6人。", "待复核"),
    ("本年公务接待2批，接待6人（均为陪餐人员）。", "待复核"),
    ("本年公务接待2批，接待6人（不含陪餐人员）。", "是"),
    ("本年公务接待2批，6名来宾。", "是"),
    ("本年公务接待2批，来宾人数6人（上年度实绩），今年实际接待8人。", "是"),
    ("本年公务接待2批，陪餐人员2人，接待来宾6人。", "是"),
])
def test_reception_counts_follow_local_period_stage_and_recipient(note, expected):
    conclusion, evidence = _export_quantity_cells({
        "family": "reception", "note": note, "source": "本年公务接待费决算支出0.80万元。", "fiscal_year": 2024,
    })
    assert conclusion == expected, evidence
    assert ("待人工复核" in evidence) == (expected == "待复核")


def _native_list_document(path, pages):
    with pymupdf.open() as pdf:
        for lines in [["2025年度部门决算"], *pages]:
            page = pdf.new_page(width=600, height=820)
            for index, line in enumerate(lines):
                if isinstance(line, tuple):
                    text, x, y = line
                    page.insert_text((x, y), text, fontsize=10, fontname="china-s")
                    continue
                is_footer = line.startswith("@")
                page.insert_text((270, 794) if is_footer else (50, 80 + index * 24),
                                 line.lstrip("@"), fontsize=10, fontname="china-s")
        pdf.save(path)
    with pdfplumber.open(path) as pdf:
        texts = [extract_visible_text_from_page(page) for page in pdf.pages]
    doc = build_document(str(path), texts, [[] for _ in texts], path.stat().st_size)
    doc.report_kind = "final"
    return doc


@pytest.mark.parametrize("third,expected", [
    ("经营支出40%", None), ("经营支出30%（同比增长8%）", 90),
    ("经营支出百分之四十", None), ("经营支出比例为30%", 90),
    ("经营支出比例未披露", "待核"), ("经营支出—", "待核"), ("经营支出4?0%", "待核"),
    ("经营支出40万元", "待核"), ("经营支出同比增长40%", "待核"),
    ("经营支出40%，上年经营支出20%", None),
    ("经营支出为40%", None), ("经营支出为30%", 90), ("经营支出是30%", 90),
    ("经营支出为百分之四十", None), ("经营支出为待核", "待核"),
    ("经营支出为40万元", "待核"), ("经营支出为40万元，占40%", None),
    ("经营支出为上年的40%", "待核"), ("经营支出为预算数的40%", "待核"),
    ("经营支出占上年的40%", "待核"), ("经营支出占预算数的40%，占本年支出的30%", 90),
    ("经营支出为上年的40%，占本年支出的40%", None),
])
def test_named_share_with_implicit_marker(tmp_path, third, expected):
    doc = _native_list_document(tmp_path / "implicit.pdf", [
        ["支出主要用于以下方面：基本支出占30%；"], ["项目支出占30%；", third + "。"],
    ])
    if expected == "待核":
        with pytest.raises(RuleDeferred) as caught:
            CMM020_ShareSum().apply(doc)
        assert not caught.value.partial_issues
    else:
        actual = [Decimal(issue.location["share_total"]) for issue in CMM020_ShareSum().apply(doc)]
        assert actual == ([] if expected is None else [expected])


def test_expense_names_without_share_disclosure_are_an_ordinary_list(tmp_path):
    doc = _native_list_document(tmp_path / "names.pdf", [["其中：工会经费、其他交通费用、商品和服务支出。"]])
    assert CMM020_ShareSum().apply(doc) == []


def test_grouped_amount_before_explicit_share_is_one_list_item(tmp_path):
    doc = _native_list_document(tmp_path / "amounts-and-shares.pdf", [[
        "本年支出合计19,044.27万元，其中：基本支出14,206万元，占74.59%；",
        "项目支出4,838.27万元，占25.41%。",
    ]])
    assert CMM020_ShareSum().apply(doc) == []


@pytest.mark.parametrize("total,parts,expected", [
    (150, "财政拨款收入100万元（其中一般公共预算拨款收入100万元），事业收入50万元", []),
    (150, "财政拨款收入100万元，其中一般公共预算拨款收入90万元、政府性基金预算收入10万元；事业收入40万元", [140]),
    (150, "一般公共预算拨款收入90万元、政府性基金预算收入10万元，事业收入50万元", []),
    (150, "事业收入和经营收入合计100.00万元，财政拨款收入50.00万元", []),
    (160, "事业收入及经营收入共100万元，财政拨款收入50万元", [150]),
    (150, "事业收入和经营收入合计为100万元，财政拨款收入50万元", []),
    (160, "事业收入和经营收入合计为100万元，财政拨款收入50万元", [150]),
    (160, "事业收入与经营收入共计为人民币100万元，财政拨款收入50万元", [150]),
    (160, "事业收入与经营收入总计为100万元，财政拨款收入50万元", [150]),
    (160, "事业收入及经营收入合计为0.010000亿元，财政拨款收入50万元", [150]),
    (150, "事业收入及经营收入合计为0.01亿元，财政拨款收入50万元", []),
    (160, "事业收入、经营收入共计100万元（事业收入80万元、经营收入20万元），财政拨款收入50万元", [150]),
    (150, "财政拨款收入100万元（一般公共预算收入80万元、政府性基金预算收入10万元、国有资本经营预算收入5万元），事业收入50万元", [95]),
])
def test_cross_page_composition_uses_independent_subtotals(tmp_path, total, parts, expected):
    doc = _native_list_document(tmp_path / "subtotals.pdf", [[f"本年收入合计{total}万元，其中："], [parts + "。"]])
    issues = CMM024_CompositionSum().apply(doc)
    assert [Decimal(i.location["actual"]) for i in issues] == expected
    for issue in issues:
        assert issue.location["table_refs"]


def test_joint_income_with_missing_subtotal_stays_unresolved(tmp_path):
    doc = _native_list_document(tmp_path / "missing.pdf", [
        ["本年收入合计160万元，其中："], ["事业收入和经营收入合计为待核万元，财政拨款收入50万元。"],
    ])
    with pytest.raises(RuleDeferred) as caught:
        CMM024_CompositionSum().apply(doc)
    assert not caught.value.partial_issues


@pytest.mark.parametrize("total,parts", [
    (160, "事业收入及经营收入合计为0.01亿元，财政拨款收入50万元"),
    (150, "事业收入及经营收入合计为0.01亿元（事业收入70万元、经营收入20万元），财政拨款收入50万元"),
])
def test_mixed_units_defer_material_differences_explainable_by_rounding(tmp_path, total, parts):
    doc = _native_list_document(tmp_path / "rounded.pdf", [[f"本年收入合计{total}万元，其中："], [parts + "。"]])
    with pytest.raises(RuleDeferred, match="可能为取整误差") as caught:
        CMM024_CompositionSum().apply(doc)
    assert "0.01亿元" in caught.value.detail and "相差10" in caught.value.detail
    assert not caught.value.partial_issues


def _mixed_composition_document(path, placement, total, amount, *, stale=False):
    table_x, table_y = {"above": (45, 35), "side": (360, 150), "below": (45, 330),
                       "interrupting": (45, 170), "amount in table": (45, 170),
                       "single-column grid": (45, 170), "white-filled prose": (45, 120)}[placement]
    with pymupdf.open() as pdf:
        pdf.new_page(width=600, height=820).insert_text((50, 80), "2025年度部门决算",
                                                       fontname="china-s")
        page = pdf.new_page(width=600, height=820)
        if placement == "white-filled prose":
            # Word 导出的白色段落底纹会形成单列伪表，即使阅读器中没有网格。
            page.draw_rect((45, 120, 350, 144), color=None, fill=(1, 1, 1))
            background, = page.get_contents()
            rectangles = "\n".join(f"45 {820 - y - 24} 305 24 re f" for y in range(120, 241, 24))
            pdf.update_stream(background, f"q\n1 g\n{rectangles}\nQ".encode("ascii"))
        else:
            page.draw_rect((table_x, table_y, table_x + 170, table_y + 48))
            page.draw_line((table_x, table_y + 24), (table_x + 170, table_y + 24))
            labels = [(8, 16, "科目"), (8, 40, "50.00")]
            if placement != "single-column grid":
                page.draw_line((table_x + 85, table_y), (table_x + 85, table_y + 48))
                labels = [(8, 16, "科目"), (90, 16, "合计"), (8, 40, "收入"), (90, 40, "50.00")]
            for x, y, label in labels:
                page.insert_text((table_x + x, table_y + y), label, fontsize=10, fontname="china-s")
        lines = [(130, f"本年收入合计{total}万元，其中："), (150, "事业收入60.00万元，"),
                 (164, "财政拨款收入")]
        if placement != "amount in table":
            lines.append((235, amount))
        lines.append((255, "万元，其他收入40.00万元。"))
        for y, line in lines:
            page.insert_text((50, y), line, fontsize=10, fontname="china-s")
        pdf.save(path)
    with pdfplumber.open(path) as pdf:
        texts = [extract_visible_text_from_page(page) for page in pdf.pages]
        tables = [extract_tables_from_page(page) for page in pdf.pages]
    assert len(tables[1]) == 1
    # 分析任务通过 JSON 缓存来传递二维表格，重新分析时需要从原件恢复表格坐标。
    if stale:
        texts[1] = texts[1].replace("其他收入40.00", "其他收入41.00")
        assert "其他收入41.00" in texts[1]
    doc = build_document(str(path), texts, json.loads(json.dumps(tables)), path.stat().st_size)
    doc.report_kind = "final"
    return doc


@pytest.mark.parametrize("placement,total,amount,stale,status,subtotal", [
    ("below", "150.00", "50.00", False, "pass", None),
    ("above", "150.00", "50", False, "pass", None),
    ("side", "150.00", "50.00", False, "pass", None),
    ("side", "155.00", "50.00", False, "fail", 150),
    ("below", "150.00", "55.00", False, "fail", 155),
    ("below", "100.00", "0", False, "pass", None),
    ("interrupting", "150.00", "50.00", False, "insufficient_data", None),
    ("amount in table", "150.00", "", False, "insufficient_data", None),
    ("single-column grid", "150.00", "50.00", False, "insufficient_data", None),
    ("white-filled prose", "150.00", "50.00", False, "pass", None),
    ("white-filled prose", "160.00", "50.00", False, "fail", 150),
    ("below", "160.00", "50.00", True, "insufficient_data", None),
])
def test_same_page_table_and_prose_use_only_body_amounts(tmp_path, placement, total, amount, stale, status, subtotal):
    doc = _mixed_composition_document(tmp_path / "mixed.pdf", placement, total, amount, stale=stale)
    result = build_issues_payload(doc, report_kind="final", rules=[CMM024_CompositionSum()])
    assert result["rule_execution_summary"]["rule_statuses"]["CMM-024"] == status
    assert [Decimal(issue["location"]["actual"]) for issue in result["issues"]["all"]] == (
        [] if subtotal is None else [Decimal(subtotal)]
    )


@pytest.mark.parametrize("placement,total", [("below", "150.00"), ("below", "160.00"), ("side", "155.00")])
def test_same_page_table_and_prose_customer_exports(tmp_path, placement, total):
    path = tmp_path / "mixed.pdf"
    doc = _mixed_composition_document(path, placement, total, "50.00")
    result = build_issues_payload(doc, report_kind="final", rules=[CMM024_CompositionSum()])
    findings = result["issues"]["all"]
    with pdfplumber.open(path) as source:
        texts = [extract_visible_text_from_page(page) for page in source.pages]
    digest = sha256(path.read_bytes()).hexdigest()
    bind_rule_sources(result, page_texts=texts, source_file_hash=digest)
    verify_bound_rule_locations(result, source_pdf_path=str(path))
    completeness = apply_evidence_completeness(
        result, document_page_count=len(texts), page_texts=texts, source_file_hash=digest,
        source_pdf_path=str(path),
    )
    assert completeness["verified_count"] == len(findings), findings
    payload = {
        "filename": path.name, "status": "done", "report_kind": "final", "fiscal_year": 2025,
        "review_status": "completed", "human_decisions": {item["id"]: {"status": "confirmed"} for item in findings},
        "result": {"rule_findings": findings}, "review_report": {"issues": findings, "manual_review": [], "tips": []},
    }
    xlsx, _, pdf, _, _ = build_customer_dual_artifacts("mixed-amounts", payload, source_pdf_path=path)
    sheets = _read_xlsx_sheets(xlsx)["sheets"]
    workbook_text = "\n".join(str(value) for sheet in sheets.values() for value in sheet["cells"].values())
    assert "合计100.00万元" not in workbook_text
    with pymupdf.open(stream=pdf, filetype="pdf") as exported:
        if total == "150.00":
            assert not findings
            assert "加总不一致" not in workbook_text
            assert all("加总不一致" not in page.get_text() for page in exported)
            return
        # 同一个 50.00 分别出现在正文和表格，导出只能框正文参与勾稽的那个。
        source_page, = [page for page in exported if len(page.search_for("50.00")) == 2]
        body_amount, table_amount = sorted(
            source_page.search_for("50.00"), key=lambda box: box.x0 if placement == "side" else box.y0,
        )
        red_boxes = [drawing["rect"] for drawing in source_page.get_drawings() if drawing.get("color")
                     and drawing["color"][0] > 0.65 and max(drawing["color"][1:]) < 0.4]
    assert not any(box.intersects(table_amount) for box in red_boxes)
    assert "合计150.00万元" in workbook_text
    assert any(box.contains(body_amount) for box in red_boxes)


@pytest.mark.parametrize("continuation", [["财政拨款收入50"], ["财政拨款收入", "50"], ["财政拨款收入50.0"]])
@pytest.mark.parametrize("page_number,expected", [
    ("@2", []), ("@第2页", []), ("@002", []), ("@（2）", []), ("@２", []), ("2", "待核"),
])
def test_cross_page_amount_distinguishes_footer_from_numeric_continuation(tmp_path, continuation, page_number, expected):
    doc = _native_list_document(tmp_path / "cross-page.pdf", [
        ["本年收入合计150.00万元，其中：", "事业收入60.00万元，", *continuation, page_number],
        ["万元，其他收入40.00万元。"],
    ])
    if expected == "待核":
        with pytest.raises(RuleDeferred, match="可能为页码") as caught:
            CMM024_CompositionSum().apply(doc)
        assert caught.value.partial_issues == []
    else:
        assert CMM024_CompositionSum().apply(doc) == expected


def test_confirmed_footer_does_not_suppress_a_real_cross_page_amount_difference(tmp_path):
    doc = _native_list_document(tmp_path / "cross-page-difference.pdf", [
        ["本年收入合计160.00万元，其中：", "事业收入60.00万元，", "财政拨款收入50.0", "@2"],
        ["万元，其他收入40.00万元。"],
    ])
    issue, = CMM024_CompositionSum().apply(doc)
    assert Decimal(issue.location["actual"]) == Decimal(150)
    assert issue.location["pages"] == [2, 3]


def test_aligned_body_number_near_margin_survives_split_number_and_unit(tmp_path):
    doc = _native_list_document(tmp_path / "aligned-body.pdf", [
        ["本年收入合计630.00万元，其中：", "事业收入60万元，", ("财政拨款收入5", 70, 743), ("20", 70, 787)],
        ["万", "元，其他收入40万元。"],
    ])
    issue, = CMM024_CompositionSum().apply(doc)
    assert Decimal(issue.location["actual"]) == Decimal(620)
    assert issue.location["pages"] == [2, 3]


def test_out_of_range_edge_number_cannot_be_dropped_as_a_page_label(tmp_path):
    doc = _native_list_document(tmp_path / "ambiguous-number.pdf", [
        ["本年收入合计620万元，其中：", "事业收入60万元，", "财政拨款收入5", ("20", 480, 791)],
        ["万元，其他收入40万元。"],
    ])
    with pytest.raises(RuleDeferred, match="独立数字“20”") as caught:
        CMM024_CompositionSum().apply(doc)
    assert not caught.value.partial_issues


@pytest.mark.parametrize("amount", ["—万元", "", "30", "5O万元"])
def test_malformed_or_missing_composition_operand_does_not_become_a_partial_subtotal(tmp_path, amount):
    doc = _native_list_document(tmp_path / "incomplete-composition.pdf", [
        ["本年收入合计150万元，其中：", "事业收入60万元，"],
        [f"财政拨款收入{amount}，其他收入40万元。"],
    ])
    with pytest.raises(RuleDeferred, match="分项金额格式无效") as caught:
        CMM024_CompositionSum().apply(doc)
    assert not caught.value.partial_issues


@pytest.mark.parametrize("amount,total,expected", [
    ("：50万元", "150万元", None), ("为人民币50万元", "150万元", None),
    ("500000元", "150万元", None), ("500000元", "160万元", Decimal(150)),
    ("0.0050亿元", "1600000元", Decimal(150)), ("5?0万元", "150万元", "待核"),
    ("5□0万元", "150万元", "待核"), ("待核万元", "150万元", "待核"),
])
def test_cross_page_amount_labels_bind_before_validation_and_convert_units(tmp_path, amount, total, expected):
    doc = _native_list_document(tmp_path / "amount-units.pdf", [
        [f"本年收入合计{total}，其中：", "事业收入60万元，"],
        [f"财政拨款收入{amount}，其他收入40万元。"],
    ])
    if expected == "待核":
        with pytest.raises(RuleDeferred, match="分项金额格式无效") as caught:
            CMM024_CompositionSum().apply(doc)
        assert amount in caught.value.detail and not caught.value.partial_issues
    else:
        issues = CMM024_CompositionSum().apply(doc)
        assert [Decimal(i.location["actual"]) for i in issues] == ([] if expected is None else [expected])
        if issues:
            assert any(amount in ref["span"] for ref in issues[0].location["table_refs"])


@pytest.mark.parametrize("third,expected", [
    ("40.00.00", "待核"), ("40/00", "待核"), ("4O.00", "待核"), ("40-00", "待核"), ("4?0.00", "待核"),
    ("40.00", None), ("30.00", Decimal(90)),
])
def test_cross_page_share_sum_requires_all_amounts_to_be_readable(tmp_path, third, expected):
    doc = _native_list_document(tmp_path / "shares.pdf", [
        ["支出主要用于以下方面：", "基本支出占30.00%；"],
        ["项目支出占30.00%；", "经营支出占", third, "%。"],
    ])
    if expected == "待核":
        with pytest.raises(RuleDeferred, match="占比列表待核") as caught:
            CMM020_ShareSum().apply(doc)
        assert caught.value.partial_issues == []
        assert third + "%" in caught.value.detail
    else:
        actual = [Decimal(issue.location["share_total"]) for issue in CMM020_ShareSum().apply(doc)]
        assert actual == ([] if expected is None else [expected])


@pytest.mark.parametrize("third,expected", [
    ("百分之四十", None), ("本年支出的百分之三十", Decimal(90)),
    ("—", "待核"), ("未披露", "待核"), ("40.00", "待核"),
])
def test_cross_page_share_keeps_missing_and_chinese_operands(tmp_path, third, expected):
    doc = _native_list_document(tmp_path / "share-complete.pdf", [
        ["支出主要用于以下方面：", "基本支出占30%；"],
        ["项目支出占30%；", f"经营支出占{third}。"],
    ])
    if expected == "待核":
        with pytest.raises(RuleDeferred, match="缺少可核验的百分比") as caught:
            CMM020_ShareSum().apply(doc)
        assert third in caught.value.detail and not caught.value.partial_issues
    else:
        issues = CMM020_ShareSum().apply(doc)
        assert [Decimal(i.location["share_total"]) for i in issues] == ([] if expected is None else [expected])


@pytest.mark.parametrize("rule,head,continued,unit,tail,expected", [
    (CMM020_ShareSum, "基本支出占60.00%；", "项目支出占\n30", "%", "。", "90"),
    (CMM020_ShareSum, "基本支出占60.00%；", "项目支出占\n３０．００", "％", "。", "90"),
    (CMM024_CompositionSum, "事业收入60万元，", "财政拨款收入\n50", "万元，", "其他收入40万元。", "150"),
    (CMM024_CompositionSum, "事业收入60万元，", "财政拨款收入\n５０．００", "万元，", "其他收入40万元。", "150"),
])
def test_standalone_numeric_fragments_at_physical_page_edge(rule, head, continued, unit, tail, expected):
    intro = "本年收入合计160万元，其中：" if rule is CMM024_CompositionSum else "支出主要用于以下方面："
    texts = ["封面", intro + head, continued, unit, tail]
    doc = build_document("/tmp/page-edge-numeric-fragments.pdf", texts, [[] for _ in texts], 100)
    doc.report_kind = "final"
    issue, = rule().apply(doc)
    assert Decimal(issue.location.get("actual", issue.location.get("share_total"))) == Decimal(expected)
    assert 3 in issue.location["pages"] and 4 in issue.location["pages"]


@pytest.mark.parametrize("raw", ["5,00.00", "50.00.00", "50，00"])
@pytest.mark.parametrize("where", ["total", "component"])
def test_malformed_standalone_composition_amount_cannot_produce_a_false_subtotal(raw, where):
    total, component = (raw, "50.00") if where == "total" else ("150.00", raw)
    texts = ["封面", f"本年收入合计\n{total}\n万元，其中：事业收入60.00万元，",
             f"财政拨款收入\n{component}\n万元，其他收入40.00万元。"]
    doc = build_document("/tmp/malformed-fragments.pdf", texts, [[] for _ in texts], 100)
    doc.report_kind = "final"
    with pytest.raises(RuleDeferred) as caught:
        CMM024_CompositionSum().apply(doc)
    assert caught.value.partial_issues == []
    assert raw in caught.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", ["invalid", "inf", "nan", "-1", "0", "0.1"])
async def test_pool_close_releases_or_terminates_with_configured_timeout(configured, monkeypatch, caplog):
    pool = SimpleNamespace(close=AsyncMock(), terminate=Mock())
    monkeypatch.setattr(DatabaseConnection, "_pool", pool)
    monkeypatch.setenv("GOVBUDGET_POOL_CLOSE_TIMEOUT", configured)
    await DatabaseConnection.close()
    assert DatabaseConnection._pool is None
    assert ("using 5 seconds" in caplog.text) == (configured in {"invalid", "inf", "nan", "-1"})
    if configured == "0":
        pool.terminate.assert_called_once()
    else:
        pool.close.assert_awaited_once()
        pool.terminate.assert_not_called()
