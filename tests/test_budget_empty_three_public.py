"""预算空表三公（T9 全空 + 表下明示空表）的认证与规则闭环。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.engine.budget_rules import (
    BUD104_T9Formula,
    BUD107_TextTableConsistency,
    BUD115_ThreePublicCountDisclosure,
)
from src.engine.common_rules import CMM001_ThreePublicNarrativeConsistency
from src.engine.fact_context import FactContext
from src.engine.native_no_activity import budget_empty_three_public_evidence
from src.engine.pipeline import build_document
from src.engine.rule_outcome import RuleDeferred, RuleNotApplicable
from src.schemas.parse_artifact import (
    LogicalTableInstance,
    ParseArtifact,
    ParsedCell,
    ParsedTable,
)
from src.services.pdf_parser import PDFParser

NOTE = "注:本单位2024年无“三公”经费和机关运行经费预算，故本表为空表。"
NARRATIVE = (
    "2024年“三公”经费预算数为0.00万元，比2023年预算持平。其中：\n"
    "（一）因公出国（境）费0.00万元，比2023年预算持平。\n"
    "（二）公务用车购置及运行费0.00万元，比2023年预算持平。其中："
    "公务用车购置费0.00万元，与2023年预算持平；公务用车运行费0.00万元，与2023年预算持平。\n"
    "（三）公务接待费0.00元，与2023年预算持平。"
)


def _budget_empty_t9(*, report_kind: str = "budget", note: str = NOTE, headers: int = 3):
    rows = [
        ["2024年“三公”经费预算数", None, None, None, None, None, "2024年机关运行经费预算数"],
        ["合计", "因公出国(境)费", "公务接待费", "公务用车购置及运行费", None, None, None],
        [None, None, None, "小计", "购置费", "运行费", None],
        [""] * 7,
    ]
    parser = PDFParser(None)
    cells = []
    for row_idx, row in enumerate(rows):
        for col_idx, value in enumerate(row):
            raw = str(value or "")
            cells.append(
                ParsedCell(
                    row_idx, col_idx, raw, raw, parser._parse_numeric(raw), 1,
                    (col_idx * 70, row_idx * 25 + 50, (col_idx + 1) * 70, row_idx * 25 + 75),
                    row_idx < headers,
                    .99, '万元', 'lines', native_blank_verified=not raw,
                )
            )
    table = ParsedTable(
        'FIN_07_three_public', '单位“三公”经费和机关运行经费预算表', 1, 0,
        (0, 50, len(rows[0]) * 70, len(rows) * 25 + 50), headers, .99, 'lines', '万元',
        rows, cells, 'fragment',
    )
    instance = LogicalTableInstance(
        'instance', 'FIN_07_three_public', table.title, ['fragment'], 1, 1,
        org_name='甲局', fiscal_year=2024,
    )
    artifact = ParseArtifact(
        source_file_hash='a' * 64, parse_run_uid='run',
        table_fragments=[table], physical_fragments=[table], logical_tables=[instance],
    )
    context = FactContext(
        [], 'a' * 64, 'run', org_name='甲局', fiscal_year=2024,
        report_kind=report_kind,
    )
    page_tables: list[list[list[Any]]] = [[rows], [[]]]
    doc = build_document(
        'native.pdf',
        [f"单位“三公”经费和机关运行经费预算表\n{note}", NARRATIVE],
        page_tables,
        0,
    )
    doc.report_kind = 'budget'
    doc.parse_artifact, doc.fact_context = artifact, context
    return doc


def test_budget_empty_t9_with_explicit_note_is_certified():
    proof = budget_empty_three_public_evidence(_budget_empty_t9())
    assert proof is not None
    terms, sources = proof
    assert terms == []
    assert sources and sources[0]['page'] == 1
    assert '本表为空表' in sources[0]['span']


def test_budget_empty_t9_accepts_no_data_wording():
    doc = _budget_empty_t9(note=NOTE.replace('故本表为空表', '故本表无数据'))
    assert budget_empty_three_public_evidence(doc) is not None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda doc: doc.page_texts.__setitem__(0, '单位“三公”经费和机关运行经费预算表'),
        lambda doc: doc.page_texts.__setitem__(0, doc.page_texts[0].replace('无“三公”', '并非无“三公”')),
        lambda doc: doc.parse_artifact.__setattr__('parse_run_uid', 'old'),
        lambda doc: doc.parse_artifact.table_fragments[0].cells[-1].__setattr__('native_blank_verified', False),
        lambda doc: doc.parse_artifact.table_fragments[0].cells[-1].__setattr__('raw_text', '1.00'),
    ],
)
def test_budget_empty_t9_rejects_unverified_sources(mutate):
    doc = _budget_empty_t9()
    mutate(doc)
    assert budget_empty_three_public_evidence(doc) is None


def test_budget_empty_t9_is_not_used_for_final_materials():
    doc = _budget_empty_t9(report_kind='final')
    assert budget_empty_three_public_evidence(doc) is None


def test_bud104_treats_certified_empty_t9_as_not_applicable():
    doc = _budget_empty_t9()
    with pytest.raises(RuleNotApplicable):
        BUD104_T9Formula().apply(doc)
    receipt = doc.fact_receipts[-1]
    assert receipt['status'] == 'not_applicable'
    assert '本表为空表' in receipt['disclosure_sources'][0]['span']


def test_bud115_empty_t9_still_checks_vehicle_stock():
    doc = _budget_empty_t9()
    issues = BUD115_ThreePublicCountDisclosure().apply(doc)
    messages = [str(getattr(issue, "message", "")) for issue in issues]
    assert any("保有量" in message for message in messages)
    assert not any("购置数量" in message for message in messages)


def test_bud115_empty_t9_passes_when_vehicle_stock_disclosed():
    doc = _budget_empty_t9()
    doc.page_texts[1] += "\n截至2023年8月31日，本单位共有车辆0辆。"
    assert BUD115_ThreePublicCountDisclosure().apply(doc) == []


def test_budget_empty_t9_accepts_blank_row_merged_into_header():
    # 真实解析里整表为空时末行空白会被并入表头（header_row_count=4）。
    doc = _budget_empty_t9(headers=4)
    assert budget_empty_three_public_evidence(doc) is not None


def test_bud107_skips_t9_relations_without_marking_unresolved():
    doc = _budget_empty_t9()
    with pytest.raises(RuleDeferred) as exc:
        BUD107_TextTableConsistency().apply(doc)
    # 本夹具没有 T1/T4，规则仍应如实报缺；但不得再把空 T9 记为未完成。
    assert "BUD_T9" not in str(exc.value.detail)
    t9_receipts = [r for r in doc.fact_receipts if str(r.get('sub_check_id', '')).startswith('T9:')]
    assert t9_receipts and all(r['status'] in {"pass", "not_applicable"} for r in t9_receipts)


def test_bud107_reports_nonzero_org_run_against_certified_empty_t9():
    doc = _budget_empty_t9()
    doc.page_texts[1] += "\n机关运行经费预算为12.50万元。"
    with pytest.raises(RuleDeferred) as exc:
        BUD107_TextTableConsistency().apply(doc)
    messages = [str(getattr(issue, "message", "")) for issue in exc.value.partial_issues]
    assert any("机关运行经费" in message and "不一致" in message for message in messages)


def test_bud107_reports_nonzero_total_against_certified_empty_t9():
    doc = _budget_empty_t9()
    doc.page_texts[1] = doc.page_texts[1].replace(
        "“三公”经费预算数为0.00万元", "“三公”经费预算数为3.00万元"
    )
    with pytest.raises(RuleDeferred) as exc:
        BUD107_TextTableConsistency().apply(doc)
    messages = [str(getattr(issue, "message", "")) for issue in exc.value.partial_issues]
    assert any("三公合计" in message and "不一致" in message for message in messages)


def test_cmm001_compares_zero_narrative_against_certified_empty_table():
    doc = _budget_empty_t9()
    assert CMM001_ThreePublicNarrativeConsistency().apply(doc) == []
    statuses = {r['sub_check_id']: r['status'] for r in doc.fact_receipts}
    assert statuses['san_gong:total:narrative_vs_table'] == 'pass'
    assert statuses['san_gong:abroad:narrative_vs_table'] == 'pass'
    assert statuses['san_gong:reception:narrative_vs_table'] == 'pass'


def test_certifier_does_not_mutate_facts_or_original_grid():
    doc = _budget_empty_t9()
    before_facts = doc.fact_context.to_dict()
    before_grid = doc.parse_artifact.to_dict()
    assert budget_empty_three_public_evidence(doc) is not None
    assert doc.fact_context.to_dict() == before_facts
    assert doc.parse_artifact.to_dict() == before_grid


def test_disclosed_empty_table_returns_literal_rows_for_budget():
    from src.engine.fact_table_projection import fact_bound_table_rows

    doc = _budget_empty_t9()
    rows = fact_bound_table_rows(doc, 'BUD_T9')
    assert rows is not None and rows[-1] == [''] * 7


def test_receipt_scope_requires_both_subjects():
    doc = _budget_empty_t9(note=NOTE.replace('和机关运行经费', ''))
    assert budget_empty_three_public_evidence(doc) is None
