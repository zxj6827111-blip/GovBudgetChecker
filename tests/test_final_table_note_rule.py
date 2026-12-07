from src.engine.final_table_note_rules import N12_TableTitleNoteScope
from src.engine.rule_registry import select_rules
from src.engine.rules_v33 import build_document


def document(*pages, tables=()):
    return build_document("甲单位2025年度单位决算.pdf", ["甲单位\n2025年度单位决算", *pages], [[], *tables], 1)


def test_table_note_rule_registered_only_in_final():
    final_rules = {rule.code for rule in select_rules("final")}
    budget_rules = {rule.code for rule in select_rules("budget")}
    assert "N-12" in final_rules - budget_rules


def test_fund_table_note_scope_mismatch_is_one_issue_with_title_and_note():
    wrong = ("国有资本经营预算财政拨款收入支出决算表\n单位：万元\n"
             "注：本表反映单位本年度政府性基金预算财政拨款收入支出及结转和结余情况。\n"
             "说明：甲单位本年度没有国有资本经营预算财政拨款收入和支出，故本表无数据。")
    [issue] = N12_TableTitleNoteScope().apply(document(wrong))
    assert issue.location["page"] == 2
    assert issue.location["table_title"] == "国有资本经营预算财政拨款收入支出决算表"
    assert issue.location["expected_scope_word"] == "国有资本经营"
    assert issue.location["actual_scope_word"] == "政府性基金"
    assert issue.location["no_data_disclosed"] is True
    assert issue.location["remediation_edit"]["replacement"] == (
        "注：本表反映单位本年度国有资本经营预算财政拨款收入支出及结转和结余情况。")
    assert {ref["role"] for ref in issue.location["table_refs"]} == {"整改位置", "实体表题"}


def test_fund_table_note_scope_accepts_consistent_empty_and_two_tables_on_one_page():
    consistent = ("政府性基金预算财政拨款收入支出决算表\n单位：万元\n"
                  "注：本表反映单位本年度政府性基金预算财政拨款收入支出及结转和结余情况。")
    bare = "国有资本经营预算财政拨款收入支出决算表\n单位：万元\n注：本表无数据。"
    assert not N12_TableTitleNoteScope().apply(document(consistent, bare))
    both = ("政府性基金预算财政拨款收入支出决算表\n注：本表反映单位本年度政府性基金预算财政拨款收入支出及结转和结余情况。\n"
            "国有资本经营预算财政拨款收入支出决算表\n注：本表反映单位本年度国有资本经营预算财政拨款收入支出及结转和结余情况。")
    assert not N12_TableTitleNoteScope().apply(document(both))


def test_fund_table_note_scope_ignores_toc_and_cross_page_note():
    toc = "目 录\n政府性基金预算财政拨款收入支出决算表 ...... 3"
    assert not N12_TableTitleNoteScope().apply(document(toc))
    cross_page = ("政府性基金预算财政拨款收入支出决算表\n单位：万元",
                  "注：本表反映单位本年度国有资本经营预算财政拨款收入支出及结转和结余情况。")
    assert not N12_TableTitleNoteScope().apply(document(*cross_page))
