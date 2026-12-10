"""表文科目名称：N-07 经济分类近名与后缀差异。

验收口径：
- 同一份基本支出表内，正文列举的经济分类名称与表内规范名逐字比对；
- 漏“支出/费用”、多“费”、错字（保险/保障）可定位；
- 表行被抽断形成的短名、正文用途描述不作为改正文依据。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.engine.final_text_remediation import N07_SubjectSpelling  # noqa: E402
from src.engine.rules_v33 import build_document  # noqa: E402

_COVER = "甲单位\n2025年度单位决算"
_SECTION = (
    "第三部分 甲单位2025年度决算情况说明\n"
    "六、一般公共预算财政拨款基本支出决算情况说明\n"
    "一般公共预算财政拨款基本支出 100.00 万元。其中：人员经费 60.00 万元，主要包括："
    "基本工资、因公出国（境）费、办公设备购置费、其他社会保险缴费、职工基本医疗保障缴费。\n"
    "七、财政拨款“三公”经费支出决算情况说明"
)
_TABLE_PAGE = (
    "一般公共预算财政拨款基本支出决算表\n"
    "单位：万元\n"
    "经济分类科目编码 经济分类科目名称 决算数\n"
    "30101 基本工资 60.00\n"
    "30211 因公出国（境）费用 1.00\n"
    "30212 其他社会保障缴费 2.00\n"
    "30213 职工基本医疗保险缴费 3.00\n"
    "31002 办公设备购置 4.00"
)
_TABLE = [
    ["经济分类科目编码", "经济分类科目名称", "决算数"],
    ["30101", "基本工资", "60.00"],
    ["30211", "因公出国（境）费用", "1.00"],
    ["30212", "其他社会保障缴费", "2.00"],
    ["30213", "职工基本医疗保险缴费", "3.00"],
    ["31002", "办公设备购置", "4.00"],
]


def _doc(section=_SECTION, table_page=_TABLE_PAGE, table=_TABLE):
    return build_document(
        "甲单位2025年度单位决算.pdf",
        [_COVER, section, table_page],
        [[], [], [table]],
        1,
    )


def _messages(doc):
    return [str(issue.message) for issue in N07_SubjectSpelling().apply(doc)]


def test_economic_subject_name_variants_are_located():
    messages = _messages(_doc())
    assert any("因公出国" in message and "费用" in message for message in messages)
    assert any("办公设备购置费" in message and "办公设备购置" in message for message in messages)
    assert any("其他社会保险缴费" in message and "其他社会保障缴费" in message for message in messages)
    assert any("职工基本医疗保障缴费" in message and "职工基本医疗保险缴费" in message for message in messages)
    # 完全一致的“基本工资”不报。
    assert not any("基本工资" in message for message in messages)


def test_usage_description_outside_enumeration_is_not_reported():
    section = (
        "第三部分 甲单位2025年度决算情况说明\n"
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
        "一般公共预算财政拨款基本支出主要用于因公出国（境）费、办公设备购置费。\n"
        "七、财政拨款“三公”经费支出决算情况说明"
    )
    assert not _messages(_doc(section=section))


def test_truncated_table_name_does_not_rewrite_body_text():
    table_page = (
        "一般公共预算财政拨款基本支出决算表\n"
        "单位：万元\n"
        "经济分类科目编码 经济分类科目名称 决算数\n"
        "30231 公务用车运行维护 1.00"
    )
    table = [
        ["经济分类科目编码", "经济分类科目名称", "决算数"],
        ["30231", "公务用车运行维护", "1.00"],
    ]
    section = (
        "第三部分 甲单位2025年度决算情况说明\n"
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
        "一般公共预算财政拨款基本支出 1.00 万元。其中：公用经费 1.00 万元，主要包括："
        "公务用车运行维护费。\n"
        "七、财政拨款“三公”经费支出决算情况说明"
    )
    assert not _messages(_doc(section=section, table_page=table_page, table=table))


def test_long_amount_suffixed_enumeration_and_wrapped_t6_codes():
    filler = "、".join(["办公费 10.00 万元", "印刷费 5.00 万元"] * 28)
    section = (
        "第三部分 甲单位2025年度决算情况说明\n"
        "六、一般公共预算财政拨款基本支出决算情况说明\n"
        f"一般公共预算财政拨款基本支出 500.00 万元。其中：公用经费 500.00 万元，主要包括："
        f"{filler}、其他商品服务支出151.02万元；资本性支出 0.00 万元。\n"
        "七、财政拨款“三公”经费支出决算情况说明"
    )
    table_page = (
        "一般公共预算财政拨款基本支出决算表\n"
        "单位：万元\n"
        "经济分类科目编码 经济分类科目名称 决算数\n"
        "1\n30 01 基本工资 5.00 2\n30 40 其他商品和服务支出 151.02"
    )
    table = [
        ["经济分类科目编码", "经济分类科目名称", "决算数"],
        ["1\n30", "01", "基本工资", "5.00", "2\n30", "40", "其他商品和服务支出", "151.02"],
    ]
    msgs = _messages(_doc(section=section, table_page=table_page, table=table))
    assert any("其他商品服务支出" in m and "其他商品和服务支出" in m for m in msgs)


def test_t1_resource_exploration_short_name_reported_only_when_nonzero():
    from src.engine.pipeline import build_document
    from src.engine.final_text_remediation import N07_SubjectSpelling

    def make_doc(amount_str: str):
        p1 = f"收入支出决算总表\n单位：万元\n十二、资源勘探信息等支出 {amount_str}"
        p2 = "一般公共预算财政拨款支出决算表\n单位：万元\n215 资源勘探工业信息等支出 100.00"
        t2 = [["功能分类科目编码", "科目名称", "合计"], ["215", "资源勘探工业信息等支出", "100.00"]]
        return build_document("final.pdf", [p1, p2], [[], [t2]], 0)

    nonzero_msgs = [i.message for i in N07_SubjectSpelling().apply(make_doc("100.00"))]
    assert any("资源勘探信息等支出" in m and "资源勘探工业信息等支出" in m for m in nonzero_msgs)
    zero_msgs = [i.message for i in N07_SubjectSpelling().apply(make_doc("0.00"))]
    assert not any("资源勘探信息等支出" in m for m in zero_msgs)


def test_sec52_structure_class_name_near_mismatch_and_guards():
    from types import SimpleNamespace
    from decimal import Decimal
    from src.engine.pipeline import build_document
    from src.engine.rules_v33 import R33227_Narrative5_T5_NameConsistency, _structure_class_name_issues

    t5_page = (
        "一般公共预算财政拨款支出决算表\n单位：万元\n"
        "205 教育支出 100.00\n"
        "208 社会保障和就业支出 206.88\n"
        "210 卫生健康支出 43.04\n"
        "215 资源勘探工业信息等支出 1,683.64\n"
        "216 商业服务业等支出 4,140.63\n"
        "220 自然资源海洋气象等支出 669.35"
    )
    nar_page = (
        "五、一般公共预算财政拨款支出决算情况说明\n"
        "（二）一般公共预算财政拨款支出决算结构情况\n"
        "一般公共预算财政拨款支出 6,743.54 万元，主要用于以下方面："
        "社会和保障就业支出（类）206.88 万元，占 3.07%；"
        "医疗卫生与计划生育支出（类）43.04 万元，占 0.64%；"
        "资源勘探工业信息化等支出 1,683.64 万元，占 24.97%；"
        "商品和服务业支出（类）4,140.63 万元，占 61.40%；"
        "自然资源海洋气象支出（类）669.35 万元，占 9.93%；"
        "其他支出（类）100.00 万元，占 1.48%。\n"
        "（三）一般公共预算财政拨款支出决算具体情况\n"
        "支出决算为 6,743.54 万元。"
    )
    doc = build_document("final.pdf", [t5_page, nar_page], [[], []], 0)
    facts = [
        SimpleNamespace(table_code="FIN_05_general_public_expenditure", indicator="total_actual",
                        subject_code=c, subject_name=n, normalized_value=Decimal(v))
        for c, n, v in [
            ("205", "教育支出", "100.00"),
            ("208", "社会保障和就业支出", "206.88"),
            ("210", "卫生健康支出", "43.04"),
            ("215", "资源勘探工业信息等支出", "1683.64"),
            ("216", "商业服务业等支出", "4140.63"),
            ("220", "自然资源海洋气象等支出", "669.35"),
        ]
    ]
    doc.fact_context = SimpleNamespace(facts=facts)
    doc.parse_artifact = SimpleNamespace(table_fragments=[])
    issues = _structure_class_name_issues(R33227_Narrative5_T5_NameConsistency(), doc, {})
    by_code = {i.location["code"]: i for i in issues}
    assert set(by_code) == {"208", "210", "215", "216", "220"}
    assert "205" not in by_code  # 其他支出 vs 教育支出 不得因四字共享“支出”误配。

    # 决算数标签紧跟科目名后时（“社会保障和就业支出决算数 206.88 万元”），不得误报。
    ok_doc = build_document(
        "final.pdf",
        [t5_page, "五、一般公共预算财政拨款支出决算情况说明\n"
                  "（二）一般公共预算财政拨款支出决算结构情况\n"
                  "社会保障和就业支出决算数 206.88 万元，占 100.00%。\n"
                  "（三）一般公共预算财政拨款支出决算具体情况\n"],
        [[], []], 0,
    )
    ok_doc.fact_context = SimpleNamespace(facts=facts)
    ok_doc.parse_artifact = SimpleNamespace(table_fragments=[])
    assert _structure_class_name_issues(R33227_Narrative5_T5_NameConsistency(), ok_doc, {}) == []


def test_fund_detail_klass_mismatch_and_single_child_kuan_copy_and_parse_error_fallback():
    from src.engine.pipeline import build_document
    from src.engine.rules_v33 import R33TxtFundDetail, RuleDeferred
    from src.engine.final_text_remediation import N07_SubjectSpelling

    rows_good = [
        ["项目", "", "年初结转和结余", "本年收入", "本年支出", "", "", "年末结转和结余"],
        ["功能分类科目编码", "科目名称", "", "", "合计", "基本支出", "项目支出", ""],
        ["212", "城乡社区支出", "0.00", "200.00", "200.00", "0.00", "200.00", "0.00"],
        ["21214", "污水处理费安排的支出", "0.00", "100.00", "100.00", "0.00", "100.00", "0.00"],
        ["2121402", "代征手续费", "0.00", "100.00", "100.00", "0.00", "100.00", "0.00"],
        ["229", "其他支出", "0.00", "364.79", "364.79", "0.00", "364.79", "0.00"],
        ["22960", "彩票公益金安排的支出", "0.00", "364.79", "364.79", "0.00", "364.79", "0.00"],
        ["2296010", "用于文化事业的彩票公益金支出", "0.00", "364.79", "364.79", "0.00", "364.79", "0.00"],
    ]
    nar = (
        "八、政府性基金预算财政拨款收入支出决算情况说明\n"
        "政府性基金预算财政拨款收入 464.79 万元，支出 464.79 万元，支出具体情况如下：\n"
        "1、城乡社会支出（类）污水处理费安排的支出（款）代征手续费（项）。"
        "主要用于：代征费用。年初预算为 100.00 万元，支出决算为 100.00 万元。\n"
        "2、其他支出（类）彩票公益金安排的支出（款）彩票公益金安排的支出（项）。"
        "主要用于：场馆修缮。年初预算为 0 万元，支出决算为 364.79 万元。\n"
        "九、国有资本经营预算财政拨款收入支出决算情况说明\n"
    )
    doc = build_document(
        "final.pdf",
        ["某单位\n2025 年度单位决算", "政府性基金预算财政拨款收入支出决算表\n单位：万元\n212 城乡社区支出\n229 其他支出", nar],
        [[], [rows_good], []], 0,
    )
    fund_issues = R33TxtFundDetail().apply(doc)
    kinds = {i.location.get("name_kind") for i in fund_issues}
    assert "klass_name_difference" in kinds
    assert "xiang_name_difference" in kinds
    assert not N07_SubjectSpelling().apply(doc)  # V33 已正常完成核对时 N-07 不重报非后缀差。

    # 基金表结构化解析存在不确定（parse_errors 非空）时，N-07 退回原始网格补报款级差错。
    bad_rows = [
        ["功能分类科目编码", "科目名称", "本年支出合计", "基本支出", "项目支出"],
        ["211", "节能环保支出", "3,560.00", "0.00", "3,560.00"],
        ["21198", "超长期特别国债安排的支出", "3,560.00", "0.00", "3,560.00"],
        ["2119801", "水污染综合治理", "3,560.00", "0.00", "3,560.00"],
    ]
    bad_doc = build_document(
        "final.pdf",
        ["某部门\n2025 年度部门决算",
         "政府性基金预算财政拨款收入支出决算表\n单位：万元\n211 节能环保支出\n21198 超长期特别国债安排的支出\n2119801 水污染综合治理",
         "八、政府性基金预算财政拨款收入支出决算情况说明\n"
         "政府性基金预算财政拨款收入 3,560.00 万元，支出 3,560.00 万元，支出具体情况如下：\n"
         "1、节能环保支出（类）超长期特别国债安排的支持（款）水污染综合治理（项）。"
         "主要用于：水污染治理。年初预算为 0 万元，支出决算为 3,560.00 万元。\n"],
        [[], [bad_rows], []], 0,
    )
    from src.engine.rules_v33 import _ensure_parsed_tables
    _ensure_parsed_tables(bad_doc)
    for tbl in bad_doc.parsed_tables.values():
        if tbl.table_code == "FIN_08_gov_fund":
            tbl.parse_errors = ["来源表仍有未完成读取的区域"]
    try:
        R33TxtFundDetail().apply(bad_doc)
    except RuleDeferred:
        pass
    n07_msgs = [i.message for i in N07_SubjectSpelling().apply(bad_doc)]
    assert any("超长期特别国债安排的支持" in m and "超长期特别国债安排的支出" in m for m in n07_msgs)


def test_fund_detail_preserves_closed_kuan_when_other_table_proves_unique_child():
    """8ff8c793 回归锁：T8 7 位项误印款名但支出决算表已证明唯一子项即说明项时，保持金额对比告警。"""
    from src.engine.pipeline import build_document
    from src.engine.rules_v33 import R33TxtFundDetail

    fund_rows = [
        ["项目", "", "年初结转和结余", "本年收入", "本年支出", "", "", "年末结转和结余"],
        ["功能分类科目编码", "科目名称", "", "", "合计", "基本支出", "项目支出", ""],
        ["212", "城乡社区支出", "0.00", "21,093.38", "21,093.38", "0.00", "21,093.38", "0.00"],
        ["21208", "国有土地使用权出让收入安排的支出", "0.00", "21,093.38", "21,093.38", "0.00", "21,093.38", "0.00"],
        ["2120806", "国有土地使用权出让收入安排的支出", "0.00", "21,093.38", "21,093.38", "0.00", "21,093.38", "0.00"],
    ]
    support_rows = [
        ["功能分类科目编码", "科目名称", "本年支出合计", "基本支出", "项目支出"],
        ["21208", "国有土地使用权出让收入安排的支出", "21,093.38", "0.00", "21,093.38"],
        ["2120806", "土地出让业务支出", "21,093.38", "0.00", "21,093.38"],
    ]
    nar = (
        "八、政府性基金预算财政拨款收入支出决算情况说明\n"
        "政府性基金预算财政拨款收入 21,093.38 万元，支出 21,093.38 万元，支出具体情况如下：\n"
        "1、城乡社区支出-国有土地使用权出让收入安排的支出-土地出让业务支出。"
        "主要用于：土地出让管理支出。年初预算为 22,999.99 万元，支出决算为 21,093.88 万元。\n"
        "九、国有资本经营预算财政拨款收入支出决算情况说明\n"
    )
    doc = build_document(
        "final.pdf",
        [
            "某部门\n2025 年度部门决算",
            "支出决算表\n单位：万元",
            "政府性基金预算财政拨款收入支出决算表\n单位：万元\n212 城乡社区支出\n21208 国有土地使用权出让收入安排的支出",
            nar,
        ],
        [[], [support_rows], [fund_rows], []],
        0,
    )
    issues = R33TxtFundDetail().apply(doc)
    assert any(i.location.get("code") == "21208" and i.location.get("difference") == "0.50" for i in issues)
