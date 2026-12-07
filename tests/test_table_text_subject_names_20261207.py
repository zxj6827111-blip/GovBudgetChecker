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
