"""Wave 2 高频错漏与格式规范补充回归测试（2026-12-07）。"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.engine.rules_v33 import Rule, build_document  # noqa: E402
from src.engine.checklist_identity_rules import CMM017_OrgNameConsistency  # noqa: E402
from src.engine.checklist_text_rules import (  # noqa: E402
    CMM008_TemplateResidue,
    CMM010_AmountFormat,
    CMM012_YearExpression,
    checklist_text_anomaly_issues,
)
from src.engine.final_text_remediation import N09_TemplateResidue  # noqa: E402


class _TextRule(Rule):
    code, severity = "CMM-002", "warn"


def test_cmm008_catches_org_suffix_wrapped_prompts_direction_pairs_and_keeps_clean_counterexamples():
    p1 = "上海市农业农村委员会\n2025 年度部门决算\n上海市水务局（上海市海洋局）"
    p2 = (
        "二、部门决算单位构成（仅有一个单位的部门，本部分内容\n为“机构设置”）\n"
        "截至 2025 年 12 月 31 日，上海市农业农村委员会部门共有车辆 5 辆。\n"
        "上海市农业农村委员会单位设 10 个内设机构。\n"
        "（无事业收入的单位保留事业收入的名词解释，但不列举主要\n内容，以下同）\n"
        "（制度名称）（不涉及的不列）\n"
        "决算数大于小于年初预算，列明公务接待 3 批次。\n"
        "反例：上海市农业农村委员会本年度共有车辆 5 辆；上海市财政局所属部门预算。"
    )
    doc = build_document("final.pdf", [p1, p2], [[], []], 0)
    doc.page_texts[0] = "上海市农业农村委员会\n2025 年度部门决算"
    msgs = [i.message for i in CMM008_TemplateResidue().apply(doc)]
    assert any("部门" in m for m in msgs)
    assert any("单位" in m for m in msgs)
    assert any("仅有一个单位" in m for m in msgs)
    assert any("无事业收入的单位" in m for m in msgs)
    assert any("制度名称" in m for m in msgs)
    assert any("不涉及" in m for m in msgs)
    assert any("大于小于" in m for m in msgs)
    assert any("列明公务接待" in m for m in msgs)
    assert not any("上海市财政局" in m for m in msgs)


def test_cmm017_catches_note_shorthand_wrapped_assets_and_dual_org_typo():
    cover = "上海市农业农村委员会 2025 年度部门决算"
    p2 = (
        "第三部分 上海市农业农村委员会 2025 年度部门决算情况说明\n"
        "说明：上海市农业农村委本年度没有国有资本经营预算财政拨款收入和支出。\n"
        "截至 2025 年 12 月 31 日，上海市农业农\n村委员共有车辆 2 辆（正常：上海市财政局共有车辆）。"
    )
    doc = build_document("final.pdf", [cover, p2], [[], []], 0)
    msgs = [i.message for i in CMM017_OrgNameConsistency().apply(doc)]
    assert any("上海市农业农村委" in m and "漏字" in m for m in msgs)
    assert any("上海市农业农村委员" in m and "漏字" in m for m in msgs)
    assert not any("上海市财政局" in m for m in msgs)

    # 双挂牌名称缩写笔误（漏“会”）：上海市交通委员行政服务中心 vs 上海市交通委员会行政服务中心
    dual = build_document(
        "final.pdf",
        [
            "上海市交通委员会行政服务中心（上海市邮政业安全监管事务中心）\n2025 年度单位决算",
            "第三部分 上海市交通委员会行政服务中心（上海市邮政业安全监管事务中心）2025 年度决算情况说明\n"
            "建立了上海市交通委员行政服务中心的预算绩效管理工作机制。\n"
            "正常简称：上海市交通委员会行政服务中心 2025 年度共有车辆 3 辆。",
        ],
        [[], []],
        0,
    )
    dual_msgs = [i.message for i in CMM017_OrgNameConsistency().apply(dual)]
    assert len(dual_msgs) == 1 and "上海市交通委员行政服务中心" in dual_msgs[0]


def test_cmm002_cross_line_and_fixed_doubles_and_n09_single_unit_suoshu():
    p1 = "上海某中心\n2025 年度单位决算"
    p2 = (
        "第三部分 上海某中心 2025 年度决算情况说明\n"
        "二、机构设置\n设办公室。贯彻 贯彻落实中央部署。\n"
        "七、三公经费说明\n公务接待费支出决\n算决算与上年持平。无超标准、无无预算开支。\n"
        "2025 年，上海某中心所属各预算单位开支财政拨款的公务用车保有量为 1 辆。\n"
        "正常：收入入账、分权、财政预算管理。"
    )
    doc = build_document("final.pdf", [p1, p2], [[], []], 0)
    dbl_msgs = [i.message for i in checklist_text_anomaly_issues(_TextRule(), doc)]
    assert any("贯彻" in m for m in dbl_msgs)
    assert any("决算" in m for m in dbl_msgs)
    assert any("无" in m for m in dbl_msgs)
    assert not any("收入入账" in m for m in dbl_msgs)

    n09_msgs = [i.message for i in N09_TemplateResidue().apply(doc)]
    assert any("所属各预算单位" in m for m in n09_msgs)


def test_cmm012_missing_year_char_and_zero_three_public_and_eval_year():
    cover = "甲中心\n2025 年度单位决算"
    p2 = (
        "第三部分 甲中心 2025 年度决算情况说明\n"
        "主要原因是 2025度 公务用车燃油费减少。\n"
        "甲中心 2024 年度无财政拨款“三公”经费支出。\n"
        "八、预算绩效管理情况\n"
        "编报绩效目标的 2025 年度项目 5 个；绩效跟踪评价的 2023 年度项目 5 个；"
        "绩效自评的 2024 年度项目 4 个（合法上年度自评，不得误报）；"
        "绩效自评的 2026 年度项目 1 个。\n"
        "正常：温度 25 度、满意度 98%。"
    )
    doc = build_document("final.pdf", [cover, p2], [[], []], 0)
    msgs = [i.message for i in CMM012_YearExpression().apply(doc)]
    assert any("2025度" in m for m in msgs)
    assert any("2024 年度无财政拨款" in m or "2024年度无财政拨款" in m for m in msgs)
    assert any("2023年度" in m for m in msgs)
    assert any("2026年度" in m for m in msgs)
    assert not any("2024 年度项目 4 个" in m or "2024年度项目4个" in m for m in msgs)
    assert not any("温度" in m or "满意度" in m for m in msgs)


def test_cmm010_table_misgrouped_thousands_decimal_only():
    doc = build_document("final.pdf", ["甲中心\n2025年度决算", "支出决算表"], [[], []], 0)
    doc.parse_artifact = SimpleNamespace(
        table_fragments=[
            SimpleNamespace(
                table_code="FIN_03_expenditure",
                fragment_uid="f1",
                cells=[
                    SimpleNamespace(is_header=False, raw_text="1,1565.11", page_number=2, row_idx=1, col_idx=2, bbox=[0, 0, 10, 10]),
                    SimpleNamespace(is_header=False, raw_text="108,8", page_number=2, row_idx=2, col_idx=2, bbox=[0, 10, 10, 20]),
                ],
            )
        ],
        physical_fragments=[],
    )
    doc.fact_context = SimpleNamespace(facts=[])
    msgs = [i.message for i in CMM010_AmountFormat().apply(doc)]
    assert len(msgs) == 1 and "1,1565.11" in msgs[0]
