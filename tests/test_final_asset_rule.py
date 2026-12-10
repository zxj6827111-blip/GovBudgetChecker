from src.engine.final_asset_rules import N13_VehicleTotalCategories
from src.engine.rule_registry import select_rules
from src.engine.rules_v33 import build_document


def document(*pages, tables=()):
    return build_document("甲单位2025年度单位决算.pdf", ["甲单位\n2025年度单位决算", *pages], [[], *tables], 1)


def _asset_section(total, counts, *, marker="其中", subject="甲单位", date="2025 年 12 月 31 日"):
    categories = "、".join(f"{name} {count} 辆" for name, count in counts.items())
    return ("十一、其他重要事项的情况说明\n（三）国有资产占有使用情况说明\n"
            f"截至 {date}，{subject}共有车辆 {total} 辆，{marker}：{categories}。")


def _vehicle_counts(**overrides):
    counts = {
        "部级领导干部用车": 0, "主要领导干部用车": 0, "机要通信用车": 0, "应急保障用车": 0,
        "执法执勤用车": 0, "特种专业技术用车": 0, "离退休干部用车": 0, "其他用车": 0,
    }
    counts.update(overrides)
    return counts


def test_asset_rule_registered_only_in_final():
    final_rules = {rule.code for rule in select_rules("final")}
    budget_rules = {rule.code for rule in select_rules("budget")}
    assert "N-13" in final_rules - budget_rules


def test_vehicle_total_and_complete_eight_category_sum_mismatch():
    [issue] = N13_VehicleTotalCategories().apply(document(_asset_section(3, _vehicle_counts())))
    assert issue.location["page"] == 2
    assert issue.location["total_vehicles"] == 3
    assert issue.location["category_sum"] == 0
    assert issue.location["difference"] == 3
    assert issue.location["as_of"] == "2025年12月31日"
    assert issue.location["subject"] == "甲单位"
    assert "总数3辆" in issue.message and "八类合计0辆" in issue.message
    assert "差额3辆" in issue.suggestion


def test_vehicle_total_accepts_correct_sum_partial_list_missing_and_duplicate_categories():
    correct = _vehicle_counts(其他用车=3)
    assert not N13_VehicleTotalCategories().apply(document(_asset_section(3, correct)))
    partial = _asset_section(3, _vehicle_counts(), marker="其中主要包括")
    assert not N13_VehicleTotalCategories().apply(document(partial))
    missing = _vehicle_counts()
    missing.pop("其他用车")
    assert not N13_VehicleTotalCategories().apply(document(_asset_section(3, missing)))
    duplicate = _asset_section(3, _vehicle_counts())
    duplicate = duplicate.replace("其他用车 0 辆。", "其他用车 0 辆、其他用车 0 辆。")
    assert not N13_VehicleTotalCategories().apply(document(duplicate))


def test_vehicle_totals_for_different_subjects_are_not_compared():
    first = _asset_section(8, _vehicle_counts(特种专业技术用车=8), subject="甲单位")
    second = _asset_section(1, _vehicle_counts(特种专业技术用车=1), subject="乙单位")
    assert not N13_VehicleTotalCategories().apply(document(first + "\n" + second))
