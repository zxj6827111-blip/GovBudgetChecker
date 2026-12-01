from types import SimpleNamespace

from src.engine.native_hierarchy_checks import _compare
from src.engine.native_issue_dedup import deduplicate_native_issues
from src.engine.native_table_arithmetic import _rounding_case
from src.engine.rules_v33 import Rule
from src.utils.rule_text import infer_rule_title


def test_infer_rule_title_prefers_colon_over_later_parentheses():
    msg = (
        "十八、经济分类303明细归集：表内合计33.43万元，分项之和33.28万元，差额0.15万元。"
        "超过金额容差。；以下原件空白格按0参与计算：第14页 科目30301 离休费/决算金额，"
        "依据约定U-5-verified-blank-zero-20261108；第14页 科目30303 退职（役）费/决算金额"
    )
    assert infer_rule_title("V33-243", msg) == "经济分类303明细归集"


def test_infer_rule_title_strips_confirmation_and_diff_tails():
    msg = "缺少经审核的模板要求标题：“第四部分名词解释”；依据：确认单34ace85c A3：两模板第四部分标题"
    assert infer_rule_title("CMM-023", msg) == "缺少经审核的模板要求标题"


def test_rule_issue_summarizes_verbose_blank_sources():
    class _DummyRule(Rule):
        code = "V33-243"
        severity = "error"
        desc = "dummy"

    blanks = [
        {
            "physical_page": 14,
            "subject_code": f"3030{i}",
            "subject_name": "测试项",
            "indicator": "total_actual",
            "convention": {"id": "U-5-verified-blank-zero-20261108"},
        }
        for i in range(1, 6)
    ]
    issue = _DummyRule()._issue("经济分类303明细归集：差额0.15万元", {"native_blank_sources": blanks})
    assert "另有5处原件空白格按0参与计算（详见计算明细）（依据约定U-5-verified-blank-zero-20261108）" in issue.message
    assert issue.message.count("U-5-verified-blank-zero-20261108") == 1


def test_dedup_merged_table_refs_and_operand_refs_do_not_duplicate_same_cell():
    fact = {
        "fact_uid": "f1",
        "table_code": "FIN_03_expenditure",
        "instance_uid": "inst1",
        "indicator": "total_actual",
        "budget_stage": "决算",
        "subject_code": "total",
        "value": "1641.81",
        "role": "parent",
    }
    child = {
        "fact_uid": "f2",
        "table_code": "FIN_03_expenditure",
        "instance_uid": "inst1",
        "indicator": "total_actual",
        "budget_stage": "决算",
        "subject_code": "201",
        "value": "1080.71",
        "role": "child",
    }
    ref_parent = {
        "role": "parent",
        "physical_page": 9,
        "page": 9,
        "bbox": [281.33, 188.09, 363.41, 211.61],
        "relation_id": "rel-a",
        "operand_id": "rel-a:0",
    }
    ref_child = {
        "role": "child",
        "physical_page": 9,
        "page": 9,
        "bbox": [281.33, 211.61, 363.41, 235.13],
        "relation_id": "rel-a",
        "operand_id": "rel-a:1",
    }
    issue_a = {
        "id": "a",
        "rule_id": "V33-005",
        "severity": "error",
        "message": "m1",
        "location": {
            "page": 9,
            "operand_refs": [{**fact, "relation_id": "rel-a"}, {**child, "relation_id": "rel-a"}],
            "table_refs": [ref_parent, ref_child],
        },
    }
    issue_b = {
        "id": "b",
        "rule_id": "V33-241",
        "severity": "error",
        "message": "m2",
        "location": {
            "page": 9,
            "operand_refs": [{**fact, "relation_id": "rel-b"}, {**child, "relation_id": "rel-b"}],
            "table_refs": [
                {**ref_parent, "relation_id": "rel-b", "operand_id": "rel-b:0"},
                {**ref_child, "relation_id": "rel-b", "operand_id": "rel-b:1"},
            ],
        },
    }
    merged = deduplicate_native_issues([issue_a, issue_b], doc=None)
    assert len(merged) == 1
    assert len(merged[0]["location"]["table_refs"]) == 2
    assert len(merged[0]["location"]["operand_refs"]) == 2


def test_dedup_yoy_merges_repeated_sentence_when_section_span_disambiguates():
    sec1 = "一、收入支出决算总体情况说明 收入支出总计1,641.81万元。与 2022 年度相比，收入支出总计增加 230 万元，增长 14.01%。"
    sec4 = "四、财政拨款收入支出决算总体情况说明 收入支出总计1,641.81万元。与 2022 年度相比，收入支出总计增加 230 万元，增长 14.01%。"
    page_text = sec1 + "\n" + sec4
    one = {
        "id": "y1",
        "rule_id": "V33-234",
        "severity": "error",
        "message": "yoy1",
        "location": {
            "page": 18,
            "table_refs": [{"page": 18, "role": "本年金额及同比声明", "span": sec1}],
            "current_year": 2023,
            "current_amount_wan": "1641.81",
            "change_amount_wan": "230",
            "declared_percent": "14.01",
            "direction": "增加",
        },
    }
    two = {
        "id": "y2",
        "rule_id": "CMM-007",
        "severity": "error",
        "message": "yoy2",
        "location": {
            "page": 18,
            "indicator": "收入支出总计",
            "fiscal_year": 2023,
            "current_amount": "1641.81",
            "delta_amount": "230",
            "unit": "万元",
            "delta_unit": "万元",
            "declared_percent": "14.01",
            "direction": "增加",
            "table_refs": [
                {"page": 18, "role": "本期披露", "span": "一、收入支出决算总体情况说明 收入支出总计1,641.81万元。"},
                {"page": 18, "role": "增减句", "span": "与 2022 年度相比，收入支出总计增加 230 万元，增长 14.01%。"},
            ],
        },
    }
    merged = deduplicate_native_issues([one, two], SimpleNamespace(page_texts=[""] * 17 + [page_text]))
    assert len(merged) == 1
    assert set(merged[0]["related_rule_ids"]) == {"V33-234", "CMM-007"}


def test_rounding_case_uses_chinese_table_name_and_no_double_total():
    fake_issue = SimpleNamespace(
        check_relation_id="FIN_03_expenditure:total:total_actual",
        location={
            "table_code": "FIN_03_expenditure",
            "pages": [9],
            "code": "total",
            "column": "total_actual",
            "operand_refs": [
                {"role": "parent", "subject_code": "total", "subject_name": "合计", "value": "1641.81"},
                {"role": "child", "subject_code": "201", "subject_name": "一般公共服务支出", "value": "1641.80"},
            ],
        },
    )
    case = _rounding_case(fake_issue, 1, "0.01")
    assert case is not None
    assert "FIN_03_expenditure" not in case["summary"]
    assert "合计合计" not in case["summary"]
    assert "支出决算表" in case["summary"]
