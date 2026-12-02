from src.engine.final_remediation_rules import (
    N01_ProcurementReserves,
    N02_ThreePublicChange,
    N03_ClassShares,
    N10_FunctionCodes,
    N11_CurrentAssetYear,
)
from src.engine.rule_registry import select_rules
from src.engine.rules_v33 import build_document


def document(*pages, tables=()):
    return build_document("甲单位2025年度单位决算.pdf", ["甲单位\n2025年度单位决算", *pages], [[], *tables], 1)


def test_final_rules_registered_only_in_final():
    final_rules = {rule.code for rule in select_rules("final")}
    budget_rules = {rule.code for rule in select_rules("budget")}
    assert {"N-01", "N-02", "N-03", "N-10", "N-11"} <= final_rules - budget_rules


def test_procurement_child_exceeds_parent_but_contract_is_not_the_budget():
    doc = document(
        "十一、政府采购支出情况。政府采购金额（以合同签订为准）为6.58万元。"
        "2025年度本部门面向中小企业预留政府采购项目预算金额0万元，"
        "面向小微企业预留政府采购项目预算金额10万元。"
    )
    [issue] = N01_ProcurementReserves().apply(doc)
    assert issue.severity == "high"
    assert issue.location["comparisons"] == [{"value": "小微", "limit": "中小", "difference_wan": "10.00"}]
    assert issue.location["missing_operands"] == ["总预算同口径金额"]


def test_procurement_accepts_exact_boundary_and_compares_scoped_total():
    body = (
        "十一、政府采购支出情况。政府采购预算总额为15万元。"
        "2025年度本部门面向中小企业预留政府采购项目预算金额15.01万元，"
        "面向小微企业预留政府采购项目预算金额{}万元。"
    )
    assert not N01_ProcurementReserves().apply(document(body.format("15.01")))
    [issue] = N01_ProcurementReserves().apply(document(body.format("15.02")))
    assert issue.location["comparisons"] == [{"value": "小微", "limit": "总预算", "difference_wan": "0.02"}]


def test_yoy_exact_tolerance_and_missing_prior_amount():
    prefix = "三公经费财政拨款支出决算数比2024年度减少3.59万元，下降15.31%，其中："
    tail = "公务用车购置及运行维护费支出决算减少3.59万元；公务接待费支出决算增加{}万元。"
    overseas = "因公出国（境）费支出决算与2024年度持平；"
    assert not N02_ThreePublicChange().apply(document(prefix + overseas + tail.format("0.02")))
    [issue] = N02_ThreePublicChange().apply(document(prefix + overseas + tail.format("0.03")))
    assert issue.severity == "high"
    [issue] = N02_ThreePublicChange().apply(document(prefix + tail.format("0.30")))
    assert issue.severity == "manual_review"
    assert issue.location["known_sum_wan"] == "-3.29"


def test_class_share_uses_table_amount_and_keeps_correct_percentage():
    table = [["功能分类科目编码", "科目名称", "合计"], ["221", "住房保障支出", "149.72"],
             ["合计", "", "4,006.83"]]
    table_text = "一般公共预算财政拨款支出决算表\n单位：万元\n221 住房保障支出 149.72\n合计 4,006.83"
    text = "（二）一般公共预算财政拨款支出决算结构情况\n一般公共预算财政拨款支出4,006.83万元，住房保障支出（类）194.50万元，占3.74%。"
    [issue] = N03_ClassShares().apply(document(table_text, text, tables=([table], [])))
    [component] = issue.location["components"]
    assert component["action"] == "correct_amount_keep_percent"
    assert component["table_amount_wan"] == "149.72"
    assert component["table_percent"] == "3.74"
    [manual] = N03_ClassShares().apply(document(text.replace("4,006.83", "0")))
    assert manual.severity == "manual_review"


def test_functional_code_check_excludes_same_row_in_economic_table():
    economic = [["经济分类科目编码", "科目名称", "决算数"], ["301", "工资福利支出", "17.00"]]
    functional = [["功能分类科目编码", "科目名称", "合计"], ["208", "", "", "教育支出", "17.00"],
                  ["208", "05", "02", "事业单位离退休", "17.00"]]
    doc = document("一般公共预算财政拨款基本支出决算表\n301 工资福利支出 17.00",
                   "支出决算表\n208 教育支出 17.00\n208 05 02 事业单位离退休 17.00",
                   tables=([economic], [functional]))
    [issue] = N10_FunctionCodes().apply(doc)
    assert issue.location["subject_code"] == "208"
    assert issue.location["expected_class_name"] == "社会保障和就业支出"


def test_current_asset_year_ignores_explicit_comparison():
    section = "七、财政拨款“三公”经费支出决算情况说明\n"
    comparison = "与2024年度相比，公务用车保有量为0辆。"
    claim = "2024年，甲单位开支财政拨款的公务用车保有量为0辆。"
    [issue] = N11_CurrentAssetYear().apply(document(section + comparison + claim))
    assert issue.location["reported_year"] == 2024
    assert comparison not in issue.evidence_text
