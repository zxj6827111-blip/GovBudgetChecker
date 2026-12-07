"""MR-1/MR-2/MR-3（2026-09-27「查得准」A 档）验收测试。

方案：车道 1（解析层止血 + V33-120 降噪 + 扫描件误报闸门）。

全部基于冻结页数据夹具离线重放（不解析 PDF、不调 AI），量化验收行：
- 4 份决算 unresolved 规则数 53 → ≤15（实测 14；快照双锁）
- V33-101~108 在 4/4 样张 unresolved 清零；V33-101 支出恒等式在
  golden 样张上可执行（insufficient → pass）
- 文旅局 1700.57 级联误报（V33-005×2 + V33-202 error）→ 0 条；
  解析结构性矛盾按 MR-1c 哨兵转 insufficient_data（人工复核）
- 宜川历史输出总数 34 → 12（当时容差）。按 portable 0.1pp 容差，
  车辆同比差 0.20pp 现另有 1 条有效提示，总数门槛更新为 ≤13。
  原 12 条构成：5 error + 1 medium +
  2 info 为各车道设计内真实发现（WP4-A 跨表三公 ×3、WP4-B 基金说明、
  WP4-D 零基数同比、WP4-G 三公细化、WP4-F 百分比单位、WP4-C 重复
  披露），1 warn 为 V33-227 命中的真实科目名不一致（说明"文化体育
  与传媒支出" vs 表格"文化旅游体育与传媒支出"，归一空白后核对原文
  确认），1 info 为 V33-243（表六 302 明细不平，文档自身不平），
  1 info 为 V33-120 聚类结果，1 info 为 V33-244 补0建议聚类
  （压减·限定版，2026-09-28 用户裁决：Case A/B 同科目两列提示合并
  为一条计数+明细提示；V33-243/227 真发现不压减）。
  MR-1 红线是不动这些车道的设计行为。
- V33-120 舍入聚类：宜川 23 条 info → 1 条（count 标注、明细保留）
- V33-244 补0建议聚类：宜川 2 条 info → 1 条（count=2、逐格明细）；
  石泉同款 2→1（其公务接待表文不符 error 为真发现，不参与合并）
- MR-3 扫描闸门：证据受限的错误逐项转人工；可读性正常时严格 no-op

夹具哈希沿用 WP4-H 的换行归一口径（autocrlf 双锁免疫，PR #40 教训）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from src.engine.pipeline import (  # noqa: E402
    apply_readability_gate,
    build_document,
    build_issues_payload,
    run_rules_with_outcomes,
)
from src.engine.rule_outcome import (  # noqa: E402
    UNRESOLVED_STATUSES,
    summarize_rule_outcomes,
)
from src.engine.rules_v33 import (  # noqa: E402
    _get_table_rows,
    _row_value_v2,
    _total_structural_contradiction,
)

ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# 冻结夹具与验收快照（换行归一 SHA，autocrlf 免疫）
# ---------------------------------------------------------------------------

REPLAY_FIXTURES = {
    "yichuan": "tests/fixtures/cross_san_gong_truth_page_data.json",
    "shiquan": "tests/fixtures/shiquan_narrative_truth_page_data.json",
    "wenlv": "tests/fixtures/wenlv_narrative_truth_page_data.json",
    "golden": "tests/fixtures/sample_page_data.json",
}

FIXTURE_SHAS = {
    "yichuan": "45d761f3e3b7dc2ac023f1224bf4f02f7496860cca33b9f925ac8da991dcab4c",
    "shiquan": "be8abd4685bc0de3fc2b87b91e0f3d32e79a50e369c9e4dc7aa3cfe5c28272d7",
    "wenlv": "07813ae61b04cf9f3afd2bf93c69b357ff9aeefee3ba6a893b34d77d956e8252",
    "golden": "2f862419dde3d04326125c9f4c45f9171c9c45af303c49a350b3be998ec31de1",
}

BEFORE_SNAPSHOT = ROOT / "tests/fixtures/engine_repair_estimate_before_20260927.json"
AFTER_SNAPSHOT = ROOT / "tests/fixtures/engine_repair_estimate_after_20260927.json"
BEFORE_SHA = "e447a31325ce88692d6cded6f86a3d591ad5c2c93c56a6b4c9d5c56ef8d61831"
AFTER_SHA = "f0d77580268fb64c75ba2297785e0c17ac2716b970bbb9de35ef6cac15871b41"

#: V33-101~108：本改造的核心取数修复面（4 份样张 unresolved 必须清零）
CORE_RULES = [f"V33-10{i}" for i in range(1, 9)]


def _norm_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _load_snapshot(path: Path, expected_sha: str) -> Dict[str, Any]:
    assert path.exists(), f"验收快照缺失: {path}"
    assert _norm_sha(path) == expected_sha, f"快照哈希不符（{path.name}）——需重新生成"
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 模块级一次性重放（4 份样张 × 全量规则）
# ---------------------------------------------------------------------------


def _replay(alias: str) -> Dict[str, Any]:
    fixture = ROOT / REPLAY_FIXTURES[alias]
    assert _norm_sha(fixture) == FIXTURE_SHAS[alias], f"冻结夹具哈希不符: {fixture.name}"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    doc = build_document(
        path=f"{payload.get('doc_id', alias)}.pdf",
        page_texts=list(payload["page_texts"]),
        page_tables=json.loads(json.dumps(payload["page_tables"])),
        filesize=0,
    )
    issues, outcomes = run_rules_with_outcomes(
        doc, use_ai_assist=False, report_kind="final"
    )
    summary = summarize_rule_outcomes(outcomes)
    unresolved = {
        item.get("rule_id"): item
        for item in summary["unresolved_rules"]
        if item.get("status") in UNRESOLVED_STATUSES
    }
    return {
        "doc": doc,
        "issues": issues,
        "summary": summary,
        "unresolved": unresolved,
    }


@pytest.fixture(scope="module")
def replays() -> Dict[str, Dict[str, Any]]:
    return {alias: _replay(alias) for alias in REPLAY_FIXTURES}


# ---------------------------------------------------------------------------
# 快照双锁
# ---------------------------------------------------------------------------


def test_acceptance_snapshots_pinned():
    """修复前=53、修复后快照入库且哈希锁定（验收基线可追溯）。"""
    before = _load_snapshot(BEFORE_SNAPSHOT, BEFORE_SHA)
    after = _load_snapshot(AFTER_SNAPSHOT, AFTER_SHA)
    assert before["totals"]["unresolved_total"] == 53
    assert after["totals"]["unresolved_total"] == 14


# ---------------------------------------------------------------------------
# MR-1 验收：unresolved 53 → ≤15；V33-101~108 清零；恒等式可执行
# ---------------------------------------------------------------------------


def test_unresolved_total_le_15(replays):
    assert len(CORE_RULES) == 8
    total = sum(len(r["unresolved"]) for r in replays.values())
    planned_missing = 0
    # 冻结原文的 76.23 缺百分号，整组留待核验。
    share_gap = replays["yichuan"]["unresolved"]["CMM-020"]
    assert share_gap["status"] == "insufficient_data"
    assert share_gap["detail"] == "第28页占比列表待核：占比原文“占76.23”缺少可核验的百分比。"
    planned_missing += 1
    for alias in ("golden", "yichuan", "wenlv", "shiquan"):
        item = replays[alias]["unresolved"]["V33-TREND-COMPLETION-RATE"]
        assert "预算分母" in item["detail"]
        if alias == "shiquan":
            # 原件30万元的“年\n初预算”已恢复；职业年金257.14/245.53冲突仍须保留。
            assert "公共法律服务" not in item["detail"]
            assert "机关事业单位职业年金缴费支出" in item["detail"]
            assert "本年支出决算存在多个不一致披露" in item["detail"]
        planned_missing += 1
    # New fact-bound checks cannot run from a frozen legacy page-data replay
    # which intentionally has no ParseArtifact/FactContext. Assert those exact
    # input gaps rather than increasing the existing regression threshold.
    for alias in ("golden", "yichuan", "wenlv", "shiquan"):
        # V33-252（2026-10-22 清单 C-04）同样只读当前统一事实。
        for rule in ("V33-248", "V33-249", "V33-252"):
            item = replays[alias]["unresolved"].get(rule)
            if item:
                assert item["detail"] == "缺少当前版本财政事实"
                planned_missing += 1
    # D0 RC-3a（2026-11-10 计划裁定）：部分列举按不等式校验即一致，
    # 不再把"53个自评/优50个"整段转人工复核。
    assert "V33-250" not in replays["yichuan"]["unresolved"]
    for alias in ('yichuan','shiquan'):
        item=replays[alias]['unresolved']['V33-224']
        assert item['status']=='insufficient_data' and item['detail']=='因公出国说明或表内决算金额未唯一识别'
        planned_missing+=1
    # 批次1 V33-251：原文确有未标单位的声明（yichuan“支出决算为4.19”、
    # shiquan 年初预算同类），按合同不得把该部分并入完整分项加总；规则保留
    # 已确认差额问题并转 insufficient_data，属于计划内取数不足。
    # 石泉原文同时写“年初预算为0”和“年初无预算”，该明确零声明现已纳入核对。
    # D0 RC-3b：缺单位金额按同条目唯一单位依据归一参与合计后，
    # V33-251 不再因单处缺单位阻断构成检查（漏单位由 CMM-011 独立交付）。
    assert "V33-251" not in replays["shiquan"]["unresolved"]
    assert "V33-251" not in replays["yichuan"]["unresolved"]
    # 2C：软换行断开的“主要原因”已可识别，312.55% 条目不再误报未说明原因。
    assert replays['shiquan']['summary']['rule_statuses']['V33-234'] == 'pass'
    assert not any(issue.rule == 'V33-234' and '312.55%' in issue.message
                   for issue in replays['shiquan']['issues'])
    # v3 封面不能用封面或未验收的标题风格自证；冻结夹具不带年度模板快照。
    # 2026-11-01：body_year 改为按页 ±20 字窗口识别标题，跨行的
    # “2025\n年度决算表”不再漏计；yichuan/shiquan 的年度锚点已能独立成立，
    # 只剩“封面文种缺少独立依据”这一项真实缺口。
    for alias in ('golden','yichuan','wenlv','shiquan'):
        item=replays[alias]['unresolved']['CMM-019']
        assert item['status']=='insufficient_data'
        assert item['detail']=='封面文种缺少独立依据'
        planned_missing+=1
    # R2.2 附页 A1：三公表空白格无独立零依据 → 保持未知（等式平衡只是
    # 一致性校验，不作零授权）。宜川的公务用车购置费、石泉的因公出国(境)费
    # 空白在冻结材料里没有说明零披露，按新契约登记为计划内取数不足。
    for alias, blank_item in (("yichuan", "公务用车购置费"), ("shiquan", "因公出国(境)费")):
        item = replays[alias]["unresolved"].get("V33-CROSS-SAN-GONG-ECON")
        if item:
            assert item["status"] == "insufficient_data", (alias, item["detail"])
            assert "无独立零依据" in item["detail"] and blank_item in item["detail"], item["detail"]
            planned_missing += 1
    # R2-01（第二轮复核 2026-11-07）：三公表该项 0（显式或说明授权）不得
    # 反推 FIN_06 空白为 0 再比较 0≤0——文旅的因公出国（境）费 FIN_06
    # 空白此前靠该同源推导自动通过，现按 A1 边界保持未知，属计划内契约
    # 收紧（+1）；三公侧零披露的披露判断由零台账另行呈现。
    wenlv_cross = replays["wenlv"]["unresolved"].get("V33-CROSS-SAN-GONG-ECON")
    if wenlv_cross:
        assert wenlv_cross["status"] == "insufficient_data", wenlv_cross["detail"]
        assert "因公出国（境）费" in wenlv_cross["detail"], wenlv_cross["detail"]
        assert "不得以三公表该项反推" in wenlv_cross["detail"], wenlv_cross["detail"]
        planned_missing += 1
    # Codex IR-08 返工第 8 项：规则没有正式 finding 时，数量关系回执
    # 未完成也必须让规则状态离开 pass（冻结 page-data 无统一财政事实，
    # 数量金额关系按 insufficient_data 记账；finding 不丢）。
    for alias in ('golden','yichuan','wenlv','shiquan'):
        item = replays[alias]['unresolved'].get('V33-SG-COMPLETION')
        assert item is not None, f"{alias}: 数量关系未完成必须进入未决"
        assert item['status'] == 'insufficient_data', (alias, item)
        assert '关系级回执未完成' in item['detail'] and 'quantity:' in item['detail'], item
        planned_missing += 1
    assert total - planned_missing <= 15, f"排除已核实缺分项预算后 unresolved {total} 超出验收线"
    # 2026-09-29 MR-B 批次计划内收敛：4 份决算 unresolved 14 → ≤10（实测 10），
    # 验收重走并固化于 tests/test_budget_intake_20260929.py（BUD-105/107/108/109
    # 全出真实判定，其余规则不得上升）。09-27 快照（14）保留为历史基线，其文件
    # 内容仍由 test_acceptance_snapshots_pinned 锁定。
    # 2026-10-03 RC-04 计划内回升：yichuan CMM-001 说明侧确实未提及公务用车
    # 购置费（真值锚=None），按"缺披露不得假通过"转 insufficient_data（+1）。
    # R17 重核原文后取消把空白结转当零的假通过。严格锁定这三项，
    # 其余 RC-04 基线仍不许回升；夹具与历史快照 SHA 保持原样。
    blank_carry = 0
    for alias in ['yichuan', 'shiquan', 'wenlv']:
        item = replays[alias]['unresolved']['V33-242']
        assert '空白或未绑定，不能当作零复算' in item['detail']
        rows = _get_table_rows(replays[alias]['doc'], '财政拨款收入支出决算总表')
        carry = next(row for row in rows if '年初财政拨款结转和结余' in str(row[0]))
        assert not str(carry[1] or '').strip()
        assert all(not str(v or '').strip() for v in carry[3:7])
        blank_carry += 1
    assert total - blank_carry - planned_missing <= 11, (
        f"除原文空白结转与缺分项预算外仍有计划外回升: {total} - {blank_carry} - {planned_missing} > 11"
    )


@pytest.mark.parametrize("alias", list(REPLAY_FIXTURES.keys()))
def test_core_rules_v33_101_to_108_resolved(replays, alias):
    """V33-101~105 在 4/4 样张清零；106/107/108 同样清零，唯一例外是
    文旅局的 V33-106——其 T5 解析结构性矛盾由 MR-1c 哨兵转人工，
    属于验收设计行为而非取数失败。"""
    unresolved = replays[alias]["unresolved"]
    leaked = [rule for rule in CORE_RULES if rule in unresolved]
    if alias == "wenlv":
        assert leaked == ["V33-106"]
        assert "疑似解析错位" in str(
            unresolved["V33-106"].get("unresolved_reasons") or ""
        )
    else:
        assert not leaked, f"{alias}: {leaked} 仍 unresolved"


def test_v33_101_identity_executes_on_golden(replays):
    """golden 样张上 V33-101 支出恒等式必须真实执行（不再是 insufficient）。"""
    unresolved = replays["golden"]["unresolved"]
    assert "V33-101" not in unresolved
    assert "V33-101" in replays["golden"]["summary"]["rule_statuses"]
    assert replays["golden"]["summary"]["rule_statuses"]["V33-101"] == "pass"


def test_v33_240_241_deferral_preserved_on_golden(replays):
    """方案红线：V33-240/241 的跨页列漂移拒答行为仍合法存在。"""
    unresolved = replays["golden"]["unresolved"]
    assert "V33-240" in unresolved and "V33-241" in unresolved


# ---------------------------------------------------------------------------
# MR-1 验收：文旅局 1700.57 级联误报清零
# ---------------------------------------------------------------------------


def test_wenlv_cascade_errors_zero(replays):
    issues = replays["wenlv"]["issues"]
    errors = [i for i in issues if str(getattr(i, "severity", "")).lower() == "error"]
    cascade = [
        i
        for i in errors
        if getattr(i, "rule", "") in {"V33-005", "V33-106", "V33-202", "V33-222"}
        or "1700.57" in str(getattr(i, "message", ""))
    ]
    assert not cascade, f"文旅局级联误报仍在: {[str(getattr(i, 'message', ''))[:60] for i in cascade]}"
    # 唯一保留的 error 是 CMM-007（WP4-D 设计内零基数同比真阳性）
    assert [getattr(i, "rule", "") for i in errors] == ["CMM-007"]
    # 哨兵路径：矛盾面转 insufficient_data 转人工，而非 error
    assert "V33-202" in replays["wenlv"]["unresolved"]


# ---------------------------------------------------------------------------
# MR-1 验收：宜川输出总数 34 → ≤12（压减·限定版 2026-09-28 裁决后达标）
# ---------------------------------------------------------------------------


def test_yichuan_output_budget(replays):
    # Portable percentage tolerance is 0.1pp: the 0.20pp vehicle delta is a
    # valid additional warning on top of the prior 12-item sample baseline.
    # 2026-10-22 检查点清单中，V33-251 具体情况差 4.20 万元仍报；D2（2026-11-03）
    # 起 2025 年部门决算照 2024 年模板，正文不写“第二部分”，CMM-013 不再报。
    issues = replays["yichuan"]["issues"]
    # D0 RC-3b：4.19 归一后分项加总与总额差 0.01 万元（舍入包络内），
    # V33-251 不再交付"未纳入/范围不一致"提示。
    checklist = [i for i in issues if getattr(i, "rule", "") in {"CMM-013", "V33-251"}]
    assert not checklist
    # 批次1 年份角色修复恢复了完成率复算：yichuan 声明 98%，按
    # 20707.11→20218.21 应为 97.64%，相差 0.36pp；这是真实新增发现，
    # 不是回归，也不能为了维持旧条数而删除检查。
    # 2D 格式穷尽：CMM-010/CMM-002 在宜川样张新增 4 条可见格式问题。
    # D0 批次C：V33-251 info 撤下、CMM-011 warn 接位，净条数不变（19）。
    # 2026-12-07 Stage 3 CMM-008 新增“（部门）/（单位）”模板残留检查，命中宜川第 38 页，由 19 增至 20。
    # 冻结旧规则数量守卫，新增检查单独按业务语义对账。
    original = [issue for issue in issues if not issue.rule.startswith("N-")]
    assert len(original) - len(checklist) <= 20
    added = [issue for issue in issues if issue.rule.startswith("N-")]
    assert [issue.rule for issue in added if issue.severity != "manual_review"] == ["N-09", "N-09"]
    assert {"N-01", "N-02"} <= {issue.rule for issue in added if issue.severity == "manual_review"}


# ---------------------------------------------------------------------------
# 压减·限定版（2026-09-28 裁决）：V33-244 补0建议聚类（2 条 info → 1 条）
# ---------------------------------------------------------------------------


def test_v33_244_blank_cell_advisories_clustered(replays):
    """Case A（说明为0）与 Case B（可推导闭合）是同一问题类：单元格留空
    未填 0.00，仅列不同。合并为一条计数+明细提示（MR-2 同款口径），
    且 Case C 的 error（说明非0表内空白/表文不符）不参与合并。"""
    issues = replays["yichuan"]["issues"]
    v244 = [i for i in issues if getattr(i, "rule", "") == "V33-244"]
    assert len(v244) == 1, f"宜川 V33-244 应聚类为 1 条，实际 {len(v244)}"
    finding = v244[0]
    assert finding.severity == "info"
    assert finding.location.get("count") == 2
    cells = finding.location.get("cells") or []
    assert {(c["item"], c["col"]) for c in cells} == {
        ("因公出国", "决算"), ("因公出国", "预算"),
    }
    assert {c["case"] for c in cells} == {"A", "B"}
    assert "补填'0.00'" in str(getattr(finding, "message", ""))
    # 逐格明细保留在证据（可追溯到列与归类原因）
    ev = str(getattr(finding, "evidence_text", ""))
    assert "决算因公出国" in ev and "预算因公出国" in ev
    # 石泉：2 条 info 聚合为 1 条；其公务接待表文不符 error 是真发现，保留
    s_issues = replays["shiquan"]["issues"]
    s_v244_info = [
        i for i in s_issues
        if getattr(i, "rule", "") == "V33-244"
        and str(getattr(i, "severity", "")).lower() == "info"
    ]
    assert len(s_v244_info) == 1 and s_v244_info[0].location.get("count") == 2
    s_errors = [
        i for i in s_issues
        if getattr(i, "rule", "") == "V33-244"
        and str(getattr(i, "severity", "")).lower() == "error"
    ]
    assert len(s_errors) == 1 and "公务接待" in str(getattr(s_errors[0], "message", ""))


# ---------------------------------------------------------------------------
# MR-2 验收：V33-120 舍入聚类（23 条 info → 1 条，明细保留）
# ---------------------------------------------------------------------------


def test_v33_120_rounding_clustered(replays):
    issues = replays["yichuan"]["issues"]
    v120 = [i for i in issues if getattr(i, "rule", "") == "V33-120"]
    assert len(v120) == 1, f"宜川 V33-120 应聚类为 1 条，实际 {len(v120)}"
    finding = v120[0]
    assert finding.location.get("count") == 23
    assert "明细" in str(getattr(finding, "message", ""))
    # 原始条目保留在证据明细（可追溯到表/科目）
    assert "收入决算表" in str(getattr(finding, "evidence_text", ""))
    assert "支出决算表" in str(getattr(finding, "evidence_text", ""))
    assert "一般公共预算财政拨款支出决算表" in str(getattr(finding, "evidence_text", ""))


def test_v33_120_mismatch_still_reported_on_wenlv(replays):
    """文旅 T5 层级/列合计检查随整表哨兵转人工，不产出 error/warn 假层级告警。"""
    issues = replays["wenlv"]["issues"]
    bad = [
        i
        for i in issues
        if getattr(i, "rule", "") == "V33-120"
        and str(getattr(i, "severity", "")).lower() in {"error", "warn"}
    ]
    assert not bad


# ---------------------------------------------------------------------------
# MR-1a/MR-1c 单元：_row_value_v2 三阶段兜底 + 结构矛盾哨兵
# ---------------------------------------------------------------------------


def test_row_value_v2_dual_side_same_half():
    """T6 表尾双侧行：row[0] 命中后必须取标签同侧值（旧 rightmost 交叉错配）。"""
    table = [
        ["301", "工资福利支出", "11,860.23", "302", "商品和服务支出", "1,844.57"],
        ["人员经费合计", "", "12,192.15", "公用经费合计", "", "1,915.30"],
    ]
    assert _row_value_v2(table, ("人员经费合计", "人员经费")) == 12192.15
    assert _row_value_v2(table, ("公用经费合计", "公用经费")) == 1915.30


def test_row_value_v2_right_side_label():
    """T1 收支总表：右半区标签（side="right"）取右半值，总计行取支出列总计。"""
    table = [
        ["收入", "", "支出", ""],
        ["项目", "决算数", "项目", "决算数"],
        ["本年收入合计", "26,538.47", "本年支出合计", "26,538.47"],
        ["使用非财政拨款结余", "", "结余分配", ""],
        ["年初结转和结余", "", "年末结转和结余", "52.61"],
        ["总计", "26,591.08", "总计", "26,591.08"],
    ]
    bn = _row_value_v2(table, ("本年支出合计", "本年支出", "本年合计"), side="right")
    jy = _row_value_v2(table, ("结余分配", "结余分配支出"), side="right", empty_as_zero=True)
    jz = _row_value_v2(
        table, ("年末结转和结余", "年末结转", "结转结余"), side="right", empty_as_zero=True
    )
    total = _row_value_v2(table, ("支出总计", "总计"), side="right")
    assert bn == 26538.47
    assert jy == 0.0  # 空白=0（empty_as_zero，恒等式自身兜底）
    assert jz == 52.61
    assert total == 26591.08
    # 文旅恒等式：本年支出 + 结余分配 + 年末结转 = 支出总计
    assert abs((bn + jy + jz) - total) < 0.01


def test_row_value_v2_header_column_fallback():
    """T2/T3 表头式布局：财政拨款收入/基本支出是列头，值在合计行与列的交点。"""
    income_table = [
        ["项目", "", "本年收入合计", "财政拨款收入", "上级补助收入"],
        ["功能分类科目编码", "科目名称", "", "", ""],
        ["合计", "", "20323.21", "20323.21", ""],
        ["201", "群众团体事务", "37.51", "37.51", ""],
    ]
    assert (
        _row_value_v2(
            income_table,
            ("本年收入合计", "本年合计", "合计"),
            prefer_cols=("本年收入合计", "本年合计"),
        )
        == 20323.21
    )
    assert _row_value_v2(income_table, ("财政拨款收入",)) == 20323.21

    expense_table = [
        ["项目", "", "本年支出合计", "基本支出", "项目支出"],
        ["功能分类科目编码", "科目名称", "", "", ""],
        ["合计", "", "20,323.21", "14,107.46", "6,215.76"],
        ["201", "一般公共服务支出", "207.40", "", "207.40"],
    ]
    assert _row_value_v2(expense_table, ("基本支出",)) == 14107.46
    assert _row_value_v2(expense_table, ("项目支出",)) == 6215.76


def test_row_value_v2_label_found_but_empty_without_zero_optin():
    """默认不把"标签命中但值空"当 0（防假勾稽纪律）；显式 opt-in 才返回 0。"""
    table = [
        ["本年收入合计", "100.00", "本年支出合计", "100.00"],
        ["使用非财政拨款结余", "", "结余分配", ""],
    ]
    assert _row_value_v2(table, ("结余分配",), side="right") is None
    assert _row_value_v2(table, ("结余分配",), side="right", empty_as_zero=True) == 0.0


def test_total_structural_contradiction_sentinel():
    """MR-1c：合计 < 表内最大分项 = 解析矛盾；科目编码列不计入分项。"""
    corrupted = [
        ["项目", "", "合计", "基本支出", "项目支出"],
        ["207", "文化旅游体育与传媒支出", "17,127.62", "7,374.19", "9,753.43"],
        ["合计", "", "1,700.57", "", "1,700.57"],
    ]
    assert _total_structural_contradiction(corrupted, 1700.57) is True

    healthy = [
        ["项目", "", "合计", "基本支出", "项目支出"],
        ["2010507", "专项普查活动", "39.99", "", "39.99"],
        ["合计", "", "20,218.21", "14,107.46", "6,110.76"],
    ]
    # 编码列（2010507）不得当成 201 万级分项
    assert _total_structural_contradiction(healthy, 20218.21) is False
    assert _total_structural_contradiction([], 100.0) is False
    assert _total_structural_contradiction(healthy, None) is False


# ---------------------------------------------------------------------------
# MR-1b 回归锁：anchor_extent 合并不得原地污染 doc.page_tables
# ---------------------------------------------------------------------------


def test_anchor_extent_does_not_mutate_doc_tables():
    """_largest_table_on_page 返回的就是 doc.page_tables 里的列表对象；
    合并必须构造新列表（全量回归时 T5 rows 翻三倍的实测教训）。"""
    doc_tables = [
        # 页 1（锚点页）：1 张表 × 1 行
        [[["208", "社会保障和就业支出", "1,972.20", "", "1,972.20"]]],
        # 页 2（续页）：1 张表 × 1 行
        [[["20805", "机关事业单位养老", "4.84", "", "4.84"]]],
    ]
    doc = SimpleNamespace(
        page_tables=doc_tables,
        page_texts=["一般公共预算财政拨款支出决算表", ""],
        anchors={"一般公共预算财政拨款支出决算表": [1]},
    )
    merged = _get_table_rows(doc, "一般公共预算财政拨款支出决算表", anchor_extent=True)
    assert len(merged) == 2
    # 关键断言：doc.page_tables 内的表对象行数不变
    assert len(doc.page_tables[0][0]) == 1
    assert len(doc.page_tables[1][0]) == 1
    # 再次调用结果一致（无累积污染）
    merged_again = _get_table_rows(
        doc, "一般公共预算财政拨款支出决算表", anchor_extent=True
    )
    assert len(merged_again) == 2


# ---------------------------------------------------------------------------
# MR-3 验收：扫描件可读性闸门
# ---------------------------------------------------------------------------


def _gated_error(rule: str, message: str) -> Dict[str, Any]:
    return {
        "id": f"{rule}-1",
        "source": "rule",
        "rule": rule,
        "rule_id": rule,
        "severity": "error",
        "title": message[:20],
        "message": message,
        "evidence": [],
        "location": {"page": 1, "pos": 0},
        "bbox": None,
        "suggestion": "",
        "tags": [rule],
        "metrics": {},
        "created_at": 0,
        "rule_version": "v33",
        "model_version": None,
        "prompt_version": None,
        "engine_version": "test",
    }


def test_scan_gate_converts_errors_to_manual_review():
    payload = {
        "issues": {
            "error": [
                _gated_error("V33-002", "缺少核心表：收入支出决算总表"),
                _gated_error("V33-101", "总表支出恒等式不成立"),
            ],
            "warn": [],
            "info": [],
        }
    }
    assessment = {"page_coverage": 0.0, "scanned_page_count": 10}
    out = apply_readability_gate(payload, assessment)
    assert out["issues"]["error"] == []
    assert [item["rule"] for item in out["issues"]["warn"]] == ["V33-002", "V33-101"]
    assert all(item["severity"] == "manual_review" for item in out["issues"]["warn"])
    assert len(out["readability_gate"]["suppressed"]) == 2
    assert out["readability_gate"]["suppressed"][0]["rule"] == "V33-002"


@pytest.mark.parametrize("dual", [False, True])
def test_scan_gate_keeps_verified_percent_after_unread_page(dual):
    evidence = {
        "page": 3, "source_method": "native_text", "source_identity_status": "verified",
        "verification_status": "verified", "location_level": "exact_cell",
    }
    later = {**_gated_error("V33-004", "121%"), "id": "later", "evidence": [evidence]}
    unread = {**_gated_error("V33-004", "111%"), "id": "unread",
              "evidence": [{**evidence, "page": 2}]}
    missing = {**_gated_error("V33-002", "缺表"), "evidence": [evidence]}
    findings = [later, unread, missing]
    if dual:
        payload = {"rule_findings": findings}
    else:
        payload = {"issues": {"all": findings, "error": list(findings), "warn": []}}
    apply_readability_gate(payload, {
        "page_coverage": .9, "scanned_page_count": 1, "scanned_pages": [2],
    })
    assert [item["severity"] for item in findings] == ["error", "manual_review", "manual_review"]
    if not dual:
        assert payload["issues"]["error"] == [later]
        assert payload["issues"]["warn"] == [unread, missing]


@pytest.mark.parametrize("gap_code,gap_cell,expected", [
    ("FIN_09_state_capital", None, "error"),
    ("FIN_04_fiscal_grant_total", "another-cell", "error"),
    ("FIN_04_fiscal_grant_total", "empty", "manual_review"),
    ("FIN_04_fiscal_grant_total", None, "manual_review"),
])
def test_scan_gate_checks_receipt_and_underlying_table_scope(gap_code, gap_cell, expected):
    table_code = "FIN_04_fiscal_grant_total"
    finding = {
        **_gated_error("V33-242", "财政拨款总计不平"),
        "source_binding_status": "bound",
        "location": {"table_code": table_code, "native_blank_sources": [
            {"physical_page": 3, "source_cell_id": "empty"},
        ]},
        "evidence": [{
            "page": 3, "source_method": "native_text", "source_identity_status": "verified",
            "verification_status": "verified", "location_level": "exact_cell", "fact_uid": "total",
        }],
    }
    receipt = {
        "rule_id": "V33-242", "status": "fail", "fact_migration_status": "complete",
        "evaluation_basis": "fiscal_fact", "issue_refs": [finding["id"]],
        "required_fact_ids": ["total"], "operand_fact_ids": ["total"],
        "cell_observations": [{"source_cell_id": "empty"}],
    }
    apply_readability_gate({"rule_findings": [finding]}, {
        "page_coverage": .9, "scanned_page_count": 1, "scanned_pages": [2],
        "table_reading": {"gaps": [{"page": 2, "table_code": gap_code, "source_cell_id": gap_cell}]},
    }, fact_receipts=[receipt])
    assert finding["severity"] == expected


def test_scan_gate_noop_for_readable_docs():
    """可读性正常（覆盖率达标且无扫描页）时严格 no-op——历史行为不变。"""
    payload = {
        "issues": {
            "error": [_gated_error("V33-101", "总表支出恒等式不成立")],
            "warn": [],
            "info": [],
        }
    }
    original = json.dumps(payload, ensure_ascii=False)
    out = apply_readability_gate(payload, {"page_coverage": 1.0, "scanned_page_count": 0})
    assert json.dumps(out, ensure_ascii=False) == original
    # 未提供 page_assessment 时同样 no-op
    out2 = apply_readability_gate(payload, None)
    assert out2["issues"]["error"]


# —— MR-3 端到端：真实版式派生的扫描件（非合成 payload）——

SCAN_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "scan_sim_mixed_page_data.json"


def _scan_assessment(page_texts: List[str], page_tables: List[Any]) -> Dict[str, Any]:
    """复刻 api/main.py 的页可读性评估口径（min_chars=80；有表格单元格不算低文本页）。"""
    min_chars = 80
    low_text_pages: List[int] = []
    scanned_pages: List[int] = []
    for index, text in enumerate(page_texts):
        char_count = len("".join(str(text or "").split()))
        rows = page_tables[index] if index < len(page_tables) else None
        cell_count = sum(
            1 for row in (rows or []) for cell in row if cell and str(cell).strip()
        )
        if char_count >= min_chars or cell_count > 0:
            continue
        low_text_pages.append(index + 1)
        if char_count == 0 and cell_count == 0:
            scanned_pages.append(index + 1)
    page_count = len(page_texts)
    return {
        "page_count": page_count,
        "low_text_pages": low_text_pages,
        "low_text_page_count": len(low_text_pages),
        "scanned_pages": scanned_pages,
        "scanned_page_count": len(scanned_pages),
        "page_coverage": round((page_count - len(low_text_pages)) / page_count, 4)
        if page_count
        else 0.0,
    }


def test_scan_sim_mixed_end_to_end_gate_zeroes_errors():
    """MR-3（真实版式派生夹具）：证据不足的错误转待复核。

    夹具 `fixtures/scan_sim_mixed_page_data.json` 派生自 corpus/DOC-B1-001/sample.pdf：
    前 8 页保留文本层、第 9 页起全部栅格化（无文本、无表格）。这条与前面两条合成
    payload 用例互补——它锁的是**真实场景**：文种识别成功、规则真的跑起来、并基于
    残缺数据报出 error 级假阳性；这正是方案 MR-3 所说「实测模拟扫描件 ~10 条 error」
    的形态（本夹具实测 9 条）。**MR-1 修不掉这个假阳性**（闸门前仍是 9 条），
    所以可读性闸门是必需的那一道，不是冗余。
    """
    fixture = json.loads(SCAN_FIXTURE.read_text(encoding="utf-8"))
    page_texts = fixture["page_texts"]
    page_tables = fixture["page_tables"]

    # 夹具形状：只有前 kept_text_pages 页有文本，其余为扫描页
    assert sum(1 for t in page_texts if (t or "").strip()) == fixture["kept_text_pages"]
    assert len(page_texts) == fixture["page_count"]

    doc = build_document(
        path="scan-sim-mixed.pdf",
        page_texts=page_texts,
        page_tables=json.loads(json.dumps(page_tables)),
        filesize=0,
    )
    # 前提 1：文种识别成功（否则决算规则根本不跑，用例就失去意义）。
    # 注意 report_kind 由**规则执行时**置位，build_document 之后仍为 None——
    # 这条断言必须放在 run_rules_with_outcomes 之后（首版放在前面，直接红了）。
    raw_issues, _outcomes = run_rules_with_outcomes(doc, use_ai_assist=False)
    assert getattr(doc, "report_kind", "") == "final"
    # 前提 2：确实报出 error 级假阳性（量级与方案记载的 ~10 条一致）
    errors = [
        issue for issue in raw_issues
        if str(getattr(issue, "severity", "")).lower() in ("error", "high", "critical")
    ]
    # 未读取页面不再制造“缺表”错误；保留三项可复现的实际问题验证降级门。
    assert len(errors) == 3
    assert all(issue.rule != "V33-002" for issue in errors)

    assessment = _scan_assessment(page_texts, page_tables)
    assert assessment["page_coverage"] < 0.8

    payload = build_issues_payload(doc, use_ai_assist=False)
    assert len(payload["issues"]["error"]) == len(errors)

    gated = apply_readability_gate(payload, assessment)
    assert gated["issues"]["error"] == []
    gate_items = [i for i in gated["issues"]["warn"] if "READABILITY-GATE" in i.get("tags", [])]
    assert len(gate_items) == len(errors)
    assert gate_items[0]["severity"] == "manual_review"
    assert len(gated["readability_gate"]["suppressed"]) == len(errors)
