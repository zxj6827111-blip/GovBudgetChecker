"""Wave 3 数值方向、追加矛盾与原因完全缺失回归测试（2026-12-07）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.engine.rules_v33 import R33110_BudgetVsFinal_TextConsistency, R33234_NarrativePercentConsistency, build_document  # noqa: E402
from src.engine.final_semantic_rules import N05_DirectionReason  # noqa: E402


def test_v33_110_fund_sections_dept_budget_mark_and_hold_flat_contradiction():
    nar = (
        "五、一般公共预算财政拨款支出决算情况说明\n"
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "1、社会保障和就业支出（类）行政事业单位养老支出（款）职业年金缴费支出（项）。"
        "年初预算为 95.28 万元，支出决算为\n95.28 万元。决算数大于预算数的主要原因：决算数与预算数持平。\n"
        "2、正常说明项：其他养老支出（项）。年初预算为 0 万元，支出决算为 20.00 万元。"
        "该专项资金项目支出纳入单位决算。\n"
        "八、政府性基金预算财政拨款收入支出决算情况说明\n"
        "政府性基金预算财政拨款收入 100.00 万元，支出 100.00 万元，支出具体情况如下：\n"
        "1、其他支出（类）基金（款）彩票市场调控资金支出（项）。"
        "年初部门预算为 0 万元，支出决算为 273.46 万元。决算数等于预算数的主要原因：按计划执行。\n"
        "2、其他支出（类）基金（款）体育公益金（项）。"
        "年初预算为 61,999.62 万元，支出决算为 65,094.35 万元。决算数小于预算数的主要原因：未全部执行。\n"
        "九、国有资本经营预算财政拨款收入支出决算情况说明\n"
        "无国有资本经营预算。"
    )
    doc = build_document("final.pdf", ["甲局\n2025 年度部门决算", nar], [[], []], 0)
    issues = R33110_BudgetVsFinal_TextConsistency().apply(doc)
    assert any("95.28" in i.message and "实际等于，但文本表述为大于" in i.message for i in issues)
    assert any("273.46" in i.message and "实际大于，但文本表述为等于" in i.message for i in issues)
    assert any("65094.35" in i.message and "实际大于，但文本表述为小于" in i.message for i in issues)
    # “纳入单位决算”独立成句说明原因（未写“原因”二字）不得误报原因缺失。
    assert not any("20.00" in i.message and "未说明原因" in i.message for i in issues)


def test_v33_110_empty_reason_colon_and_zero_reason_items():
    nar = (
        "第三部分 2025 年度单位决算情况说明\n"
        "五、一般公共预算财政拨款支出决算情况说明\n"
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "一般公共预算财政拨款支出年初预算为 6,657.11 万元，支出决算为 6,933.54 万元，完成年初预算的 104.15%。"
        "决算数大于预算数的主要原因：其中：\n"
        "1、社会保障和就业支出（类）养老支出（款）基本养老保险（项）。"
        "主要用于：养老保险。年初预算为 264.69 万元，支出决算为 270.08 万元。\n"
        "2、一般公共服务支出（类）行政事务（款）公用（项）。"
        "主要用于：公用经费。年初预算为 100.00 万元，支出决算为 90.00 万元，按实际发生据实列支。\n"
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
    )
    doc = build_document("final.pdf", ["甲单位\n2025 年度单位决算", nar], [[], []], 0)
    issues = R33110_BudgetVsFinal_TextConsistency().apply(doc)
    assert any("“主要原因：”后未填写具体原因" in i.message for i in issues)
    assert any("264.69" in i.message and "未说明原因" in i.message for i in issues)
    assert not any("90.00" in i.message for i in issues)


def test_n05_catches_zhuijia_direction_contradiction():
    nar = (
        "第三部分 2025 年度单位决算情况说明\n"
        "五、一般公共预算财政拨款支出决算情况说明\n"
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "1、一般公共服务支出（类）行政事务（款）项目支出（项）。"
        "年初预算为 100.00 万元，支出决算为 80.00 万元。决算数小于预算数的主要原因：人员经费年中追加预算。\n"
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
    )
    doc = build_document("final.pdf", ["甲单位\n2025 年度单位决算", nar], [[], []], 0)
    issues = N05_DirectionReason().apply(doc)
    assert len(issues) == 1 and issues[0].rule == "N-05"


def test_v33_234_does_not_treat_empty_reason_colon_as_explained():
    nar = (
        "五、一般公共预算财政拨款支出决算情况说明\n"
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "1、一般公共服务支出（类）行政事务（款）项目支出（项）。"
        "年初预算为 100.00 万元，支出决算为 120.00 万元，完成年初预算的 120.00%。决算数大于预算数的主要原因：\n"
        "2、第二项（项）。年初预算为 10.00 万元，支出决算为 10.00 万元，完成年初预算的 100.00%。\n"
    )
    doc = build_document("final.pdf", ["甲单位\n2025 年度单位决算", nar], [[], []], 0)
    issues = R33234_NarrativePercentConsistency().apply(doc)
    assert any("完成率偏离100%但未说明原因" in i.message for i in issues)


def test_numbered_reason_points_and_pagebreak_reason_not_flagged():
    p2 = (
        "第三部分 2025 年度单位决算情况说明\n"
        "五、一般公共预算财政拨款支出决算情况说明\n"
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "一般公共预算财政拨款支出年初预算为 22,832.63 万元，支出决算为 27,608.14 万元，完成年初预算的 120.92%。"
        "决算数大于预算数的主要原因：1.因编报口径因素，中央专项资金不纳入年初部门预算；2.财政应返还额度在本年执行。其中：\n"
        "1、社会保障和就业支出（类）行政事业单位养老支出（款）事业运行（项）。"
        "年初预算为 776.64 万元，支出决算为 714.66 万元，完成年初预算的 92.02%。决算数小于预算数的主要原因："
    )
    p3 = (
        "按实支出，经费结余。\n"
        "2、住房保障支出（类）住房改革支出（款）住房公积金（项）。"
        "年初预算为 10.00 万元，支出决算为 10.00 万元，完成年初预算的 100.00%。\n"
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
    )
    doc = build_document("final.pdf", ["甲单位\n2025 年度单位决算", p2, p3], [[], [], []], 0)
    assert not any(
        "“主要原因：”后未填写具体原因" in i.message or "未说明原因" in i.message
        for i in R33110_BudgetVsFinal_TextConsistency().apply(doc)
    )
    assert not any(
        "未说明原因" in i.message
        for i in R33234_NarrativePercentConsistency().apply(doc)
    )
