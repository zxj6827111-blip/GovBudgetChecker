"""任务级质量门禁（WP-09 从 api/main.py 拆出，行为等价）。

保留原导入契约：``api.main`` 继续重导出 ``_evaluate_quality_gate`` 等名字，
测试与脚本无需改 import；本模块不反向依赖 api.main。
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from src.engine.rule_outcome import (
    STATUS_INSUFFICIENT_DATA,
    business_review_from_outcome,
    business_review_obligation_ids,
)
from src.schemas.issues import AnalysisConclusion, AnalysisQualityStatus, JobStatus
from src.services.ai_execution import quality_gate_ai_reasons

_DOC_TYPE_FINAL = {
    "dept_final",
    "unit_final",
    "department_final",
    "final",
    "settlement",
    "accounts",
}
_DOC_TYPE_BUDGET = {
    "dept_budget",
    "unit_budget",
    "department_budget",
    "budget",
}


def _page_coverage_min_ratio() -> float:
    """质量门禁要求的最低页面文本覆盖率，低于该比例判定分析不完整。"""
    raw = os.getenv("PAGE_COVERAGE_MIN_RATIO", "0.8")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return 0.8
    if not 0.0 < value <= 1.0:
        return 0.8
    return value


def _ai_assist_required() -> bool:
    """AI 辅助是否为"必需能力"。必需时 AI 失败不能算降级完成，必须转人工复核。"""
    return str(os.getenv("AI_ASSIST_REQUIRED", "false")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _resolve_cascaded_quality_blockers(
    *,
    obligation_coverage: Optional[Dict[str, Any]],
    structured_ingest: Optional[Dict[str, Any]],
    result_row: Optional[Dict[str, Any]],
) -> tuple[Optional[List[Any]], set[str], set[str], set[str], set[str], set[str]]:
    """计算有效阻塞，以及可以由已交付根问题解释的义务。"""
    if (
        not isinstance(result_row, dict)
        or not isinstance(obligation_coverage, dict)
        or not isinstance(obligation_coverage.get("instances"), list)
    ):
        return None, set(), set(), set(), set(), set()

    from src.engine.check_obligations import UNRESOLVED_OBLIGATION_STATUSES
    from src.services.material_detail_query_service import build_coverage
    from src.services.obligation_finding_coverage import (
        TABLE_READING_CASCADE_CODES,
        _broken_table_roots,
        _three_public_budget_phase_cascade_roots,
    )
    from src.services.review_lifecycle_service import blocking_coverage_obligations
    from src.services.review_problem_set import collect_review_problems

    coverage = build_coverage(obligation_coverage)
    if not coverage.available:
        return None, set(), set(), set(), set(), set()

    problems = collect_review_problems(
        job_uuid=str(result_row.get("job_id") or "__quality_gate__"),
        ai_findings=result_row.get("ai_findings"),
        rule_findings=result_row.get("rule_findings"),
        merged_result=result_row.get("merged"),
        structured_ingest=structured_ingest,
        result=result_row,
        ignored_issue_ids=[],
    )
    visible_ids = {problem.issue_id for problem in problems}
    # 结构化诊断根仍是表格读取连带项的根问题；它们不是业务问题，
    # 但计算连带时必须在可见集合内，否则受影响的义务会被重新阻塞。
    if isinstance(structured_ingest, dict):
        for item in structured_ingest.get("review_items") or []:
            if isinstance(item, dict) and item.get("id"):
                visible_ids.add(str(item["id"]))
    all_items = list(coverage.items)
    raw_blocking = [
        item
        for item in all_items
        if item.blocks_gate and item.status in UNRESOLVED_OBLIGATION_STATUSES
    ]
    raw_blocking_ids = {item.obligation_id for item in raw_blocking}
    remaining_blocking = blocking_coverage_obligations(
        all_items,
        result_row,
        visible_issue_ids=visible_ids,
        structured_ingest=structured_ingest,
    )
    remaining_ids = {item.obligation_id for item in remaining_blocking}
    cascaded_name_mismatch_ids = {
        item.obligation_id
        for item in raw_blocking
        if item.obligation_id not in remaining_ids
        and not getattr(item, "blocked_by", None)
        and {
            str(code).strip()
            for code in (getattr(item, "reason_codes", None) or ())
            if str(code).strip()
        }
        == {"name_mismatch_confirmed"}
    }
    cascaded_table_reading_ids = {
        item.obligation_id
        for item in raw_blocking
        if item.obligation_id not in remaining_ids
        and item.obligation_id not in cascaded_name_mismatch_ids
        and (
            lambda codes: bool(codes) and codes <= TABLE_READING_CASCADE_CODES
        )(
            {
                str(code).strip()
                for code in (getattr(item, "reason_codes", None) or ())
                if str(code).strip()
            }
        )
    }
    broken_table_codes = set(
        _broken_table_roots(result_row, structured_ingest, visible_ids)
    )
    cascaded_budget_phase_ids = {
        item.obligation_id
        for item in raw_blocking
        if item.obligation_id not in remaining_ids
        and _three_public_budget_phase_cascade_roots(item, result_row, visible_ids)
    }
    return (
        remaining_blocking,
        cascaded_name_mismatch_ids,
        cascaded_table_reading_ids,
        raw_blocking_ids,
        broken_table_codes,
        cascaded_budget_phase_ids,
    )


def _is_cascaded_quality_rule(
    item: Any,
    cascaded_name_mismatch_ids: set[str],
    cascaded_table_reading_ids: set[str],
    raw_blocking_ids: set[str],
    broken_table_codes: set[str] = frozenset(),
    cascaded_budget_phase_ids: set[str] = frozenset(),
) -> bool:
    """该条 insufficient_data 规则仅因已上浮的同源名称差异或坏表读取/错列阻塞且无其他缺口。"""
    if (
        (
            not cascaded_name_mismatch_ids
            and not cascaded_table_reading_ids
            and not broken_table_codes
            and not cascaded_budget_phase_ids
        )
        or not isinstance(item, dict)
    ):
        return False
    if str(item.get("status") or "") != STATUS_INSUFFICIENT_DATA:
        return False
    rule_id = str(item.get("rule_id") or "").strip()
    if not rule_id:
        return False
    diags = [dg for dg in (item.get("diagnostics") or []) if isinstance(dg, dict)]
    codes = {
        str(code).strip()
        for code in (item.get("reason_codes") or [])
        if str(code).strip()
    }
    for dg in diags:
        codes.update(
            str(code).strip()
            for code in (dg.get("reason_codes") or [])
            if str(code).strip()
        )
    from src.engine.check_obligations import obligation_ids_for_rule
    from src.services.obligation_finding_coverage import (
        TABLE_READING_CASCADE_CODES,
        _table_codes_in,
    )

    linked_obs = [
        oid for oid in obligation_ids_for_rule(rule_id) if oid in raw_blocking_ids
    ]
    if not linked_obs:
        if not broken_table_codes or not codes or not (codes <= TABLE_READING_CASCADE_CODES):
            return False
        cited_tables: set[str] = set()
        for dg in diags:
            for blk in dg.get("blocked_by") or ():
                if isinstance(blk, dict):
                    ref = str(blk.get("ref") or "").strip()
                    if ref and not ref.startswith("规则级:"):
                        cited_tables.update(_table_codes_in(ref))
            for miss in dg.get("missing_operands") or ():
                if isinstance(miss, dict):
                    cited_tables.update(_table_codes_in(str(miss.get("table_code") or "")))
        return bool(cited_tables) and cited_tables <= broken_table_codes
    if (
        cascaded_name_mismatch_ids
        and not any(dg.get("blocked_by") for dg in diags)
        and codes == {"name_mismatch_confirmed"}
        and all(oid in cascaded_name_mismatch_ids for oid in linked_obs)
    ):
        return True
    if codes == {"scope_unconfirmed"} and all(oid in cascaded_budget_phase_ids for oid in linked_obs):
        blockers = [blocker for diagnostic in diags for blocker in diagnostic.get("blocked_by") or ()]
        return (
            bool(blockers)
            and all(isinstance(blocker, dict) and blocker.get("dimension") == "budget_stage"
                    for blocker in blockers)
            and not any(diagnostic.get("missing_operands") or diagnostic.get("candidates") for diagnostic in diags)
        )
    return (
        bool(cascaded_table_reading_ids)
        and bool(codes)
        and codes <= TABLE_READING_CASCADE_CODES
        and all(oid in cascaded_table_reading_ids for oid in linked_obs)
    )


def _invalid_amount_rule_covered_by_reading_gate(
    rule: Dict[str, Any], result_row: Optional[Dict[str, Any]], structured_ingest: Optional[Dict[str, Any]]
) -> bool:
    """金额格已经在读取门禁中阻断时，按原格去掉 V33-120 的重复提示。"""
    if rule.get("rule_id") != "V33-120" or not result_row or not structured_ingest:
        return False
    from src.services.obligation_finding_coverage import _extract_cell_ids, _invalid_table_number_cascade_roots

    reading = (structured_ingest.get("reading_import") or {}).get("reading_quality") or {}
    pending_cells = {
        str(cell["source_cell_id"])
        for cell in reading.get("unbound_money_cells") or ()
        if isinstance(cell, dict) and cell.get("source_cell_id") and cell.get("reason") == "fact_unbound"
    }
    diagnostics = rule.get("diagnostics") or []
    if not pending_cells or not diagnostics or set(rule.get("reason_codes") or ()) - {"cell_unbound"}:
        return False
    if not _extract_cell_ids(str(rule.get("detail") or "")) <= pending_cells:
        return False
    for diagnostic in diagnostics:
        if not isinstance(diagnostic, dict) or diagnostic.get("candidates"):
            return False
        if set(diagnostic.get("reason_codes") or ()) != {"cell_unbound"}:
            return False
        blockers = diagnostic.get("blocked_by") or []
        if not blockers:
            return False
        for blocker in blockers:
            if not isinstance(blocker, dict) or blocker.get("dimension") != "cell":
                return False
            cells = _extract_cell_ids(str(blocker.get("ref") or ""))
            if not cells or not cells <= pending_cells:
                return False
        for operand in diagnostic.get("missing_operands") or ():
            if not isinstance(operand, dict) or operand.get("source") != "table":
                return False
            cells = _extract_cell_ids(str(operand.get("source_cell_id") or operand.get("row_key") or ""))
            if not cells or not cells <= pending_cells:
                return False
        if not _invalid_table_number_cascade_roots(SimpleNamespace(**diagnostic), result_row, None, structured_ingest):
            return False
    return True


def _evaluate_quality_gate(
    page_assessment: Dict[str, Any],
    report_kind: Any,
    report_year: Any,
    ai_requested: bool,
    ai_degraded: bool,
    issue_total: int,
    evidence_degraded_count: int = 0,
    *,
    ai_execution: Optional[Dict[str, Any]] = None,
    structured_ingest: Optional[Dict[str, Any]] = None,
    evidence_completeness: Optional[Dict[str, Any]] = None,
    rule_execution_summary: Optional[Dict[str, Any]] = None,
    doc_type: Optional[str] = None,
    obligation_coverage: Optional[Dict[str, Any]] = None,
    fact_overlay_report: Optional[Dict[str, Any]] = None,
    result_row: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """任务级质量门禁：决定终态是 done / degraded / review_required。

    设计意图是把"分析跑完了"和"结论可信"分开：只有门禁全过才允许出 done，
    否则一律转 review_required + incomplete，避免"扫描件静默漏检却显示审核通过"。

    触发人工复核的条件（任一命中即转）：
      1. 页面文本覆盖率低于阈值；
      2. 存在疑似扫描页（OCR 未通过确定性使用校验，内容尚未参与规则）；
      3. 报告类型无法识别（unknown 只跑了通用规则，专项规则未覆盖）；
      4. 年度无法识别（同比/口径类判断失去基准）；
      5. AI 被配置为必需能力却失败（legacy 参数路径）；
      6. 存在因缺证据被降级的问题项（P0-07）。

    P0 假完成修复新增（docs/SYSTEM_ISSUES_HANDOFF_2026-09-05.md §3.6）：
      7. ``ai_not_run`` / ``ai_failed``：请求 AI 后只有 succeeded 可以通过
         质量门（not_run、超时、空响应、token 截断、全部 provider 失败均转）；
      8. ``missing_required_table``：结构化入库发现核心表缺失；
      9. ``ambiguous_table_schema``：表结构歧义（未知表/低置信度表）；
     10. ``rule_evidence_incomplete``：规则证据不完整（此前只有降级数进门禁，
         不完整数被丢弃）；
     11. ``rule_execution_error``：规则执行异常/解析失败（不再伪装成 hint finding）；
     12. ``report_type_mismatch``：报告类型冲突（doc_type 与内容判定不一致，
         或 ps_sync 因类型未知跳过/写错）；
      13. ``rules_not_executed``：无发现时所有适用规则必须已执行，
         否则不允许出 no_findings。
      14. ``check_obligations_incomplete``：存在"应执行但未完成"的检查义务
         （尚未实现 / 未执行 / 取数不足 / 解析歧义 / 执行异常 / 画像未确认）。
         这是本项目"漏查不得被当成通过"的核心闸门：规则注册数、规则执行数
         都不参与这里的判定，分母只由义务清单里"应检查的事项"决定，
         因此删规则、跳过输入、把缺失当零都无法让完成率变绿。

    ``degraded`` 保留原语义："部分能力降级但结论仍然有效"。

    注意 `issue_total` 必须传入"正式问题数"（不含降级项），否则会出现
    "问题全被降级却仍报 findings_detected"的口径矛盾。
    """
    coverage_threshold = _page_coverage_min_ratio()
    page_coverage = float(page_assessment.get("page_coverage") or 0.0)
    scanned_page_count = int(page_assessment.get("scanned_page_count") or 0)
    low_text_pages = page_assessment.get("low_text_pages")
    low_text_pages = low_text_pages if isinstance(low_text_pages, list) else []

    review_reasons: List[Dict[str, Any]] = []
    ocr_pending = page_assessment.get("ocr_recovery_pending")
    if isinstance(ocr_pending, dict):
        review_reasons.append({
            "code": "ocr_recovery_incomplete",
            "message": "已检查具备证据的内容，扫描或读取缺口所在页仍需补识别后复核。",
            "pages": ocr_pending.get("pages") or [],
            "ocr_status": ocr_pending.get("status"),
        })

    reading = ((structured_ingest or {}).get("reading_import") or {}).get("reading_quality")
    if not isinstance(reading, dict):
        reading = page_assessment.get("table_reading") or {}
    reading_gaps = reading.get("gaps") or []
    unbound = reading.get("unbound_money_cells") or []
    fiscal_coverage = reading.get("fiscal_coverage") or {}
    mapping_tables = reading.get("mapping_incomplete_tables") or []
    from src.services.document_scope import amount_dependent_rules
    if reading.get("org_scope_pending_count") and amount_dependent_rules(rule_execution_summary):
        review_reasons.append({
            "code": "org_scope_pending",
            "message": "材料汇总口径待确认；不影响无需该维度的表内勾稽。依赖口径的检查仍列为未完成。",
            "pending_fact_count": reading["org_scope_pending_count"],
        })
    if reading_gaps or unbound or mapping_tables:
        named = "、".join(f"第{t.get('page')}页《{t.get('title') or t.get('table_code')}》" for t in mapping_tables[:5])
        review_reasons.append({
            "code": "table_reading_incomplete",
            "message": (f"还有 {len(reading_gaps)} 处表格读取缺口、{len(unbound)} 个金额格待复核"
                        f"（缺少事实 {fiscal_coverage.get('fact_missing_count', len(unbound))}，"
                        f"列身份未确认 {fiscal_coverage.get('column_identity_unresolved_count', 0)}，"
                        f"合计与分项系统性对不上 {fiscal_coverage.get('column_arithmetic_conflict_count', 0)}，"
                        f"事实冲突 {fiscal_coverage.get('fact_conflict_count', 0)}，"
                        f"规则准入阻断 {fiscal_coverage.get('rule_blocked_count', 0)}）"
                        + (f"；映射不完整的表 {len(mapping_tables)} 张：{named}" if mapping_tables else "")
                        + "，相关检查不能视为已完成"),
            "pages": sorted({g.get("page") for g in [*reading_gaps, *unbound, *mapping_tables]
                             if type(g.get("page")) is int}),
            "reading_gap_count": len(reading_gaps), "unbound_money_cell_count": len(unbound),
            "mapping_incomplete_tables": mapping_tables,
            "fiscal_coverage": fiscal_coverage,
            "recovery": reading.get("recovery") or {},
        })
    identity_gaps = {k: v for k, v in (reading.get("fact_identity_gaps") or {}).items() if v}
    if identity_gaps:
        review_reasons.append({
            "code": "fact_identity_incomplete",
            "message": (f"已入库的财政数据身份不完整（主体为空 {identity_gaps.get('organization_missing', 0)} 条，"
                        f"科目名称只有编码 {identity_gaps.get('subject_name_is_code', 0)} 条），"
                        "这些数据不能计为已完成入库"),
            "fact_identity_gaps": identity_gaps,
        })

    if page_coverage < coverage_threshold:
        review_reasons.append(
            {
                "code": "low_page_coverage",
                "message": (
                    f"页面文本覆盖率 {page_coverage:.2%} 低于门禁阈值 "
                    f"{coverage_threshold:.2%}，可能存在未被审核的页面"
                ),
                "pages": low_text_pages[:50],
            }
        )
    if scanned_page_count > 0:
        review_reasons.append(
            {
                "code": "scanned_pages_detected",
                "message": (
                    f"检测到 {scanned_page_count} 页疑似扫描页/无文本层，"
                    "OCR结果尚未通过置信度、口径绑定及复识别校验，内容未参与确定性规则检查"
                ),
                "pages": (page_assessment.get("scanned_pages") or [])[:50],
            }
        )
    if str(report_kind or "").strip().lower() in {"", "unknown"}:
        review_reasons.append(
            {
                "code": "unknown_report_kind",
                "message": "未能识别材料是预算公开还是决算公开，仅执行了通用规则，专项规则未覆盖",
            }
        )
    if report_year is None:
        review_reasons.append(
            {
                "code": "unknown_report_year",
                "message": "未能识别报告年度，同比与口径类判断缺少基准",
            }
        )
    if ai_execution is not None:
        # 新契约：AI 执行状态机判定，请求后只有 succeeded 可通过
        review_reasons.extend(quality_gate_ai_reasons(ai_execution))
    elif ai_requested and ai_degraded and _ai_assist_required():
        # legacy 兼容路径：未提供 ai_execution 时沿用 AI_ASSIST_REQUIRED 语义
        review_reasons.append(
            {
                "code": "ai_assist_required_but_failed",
                "message": "AI 辅助被配置为必需能力但本次执行失败，结论覆盖面不完整",
            }
        )
    degraded_findings = max(0, int(evidence_degraded_count or 0))
    if degraded_findings > 0:
        review_reasons.append(
            {
                "code": "evidence_incomplete_findings",
                "message": (
                    f"有 {degraded_findings} 条 AI 问题缺少可复核证据，已降级为待复核，"
                    "不计入正式问题；需人工核对原文后再定性"
                ),
            }
        )

    # ---- RC-10：人工校正未完全生效时，结论必须亮出来而不是静默通过 ----
    if isinstance(fact_overlay_report, dict):
        overlay_status = str(fact_overlay_report.get("status") or "")
        unresolved_overlays = [
            item
            for item in (fact_overlay_report.get("unresolved") or [])
            if isinstance(item, dict)
        ]
        blocking_unsupported = [
            item
            for item in (fact_overlay_report.get("unsupported") or [])
            if isinstance(item, dict) and item.get("blocking")
        ]
        if overlay_status in {"failed", "partial"} or blocking_unsupported:
            parts: List[str] = []
            if unresolved_overlays:
                parts.append(
                    f"{len(unresolved_overlays)} 条校正目标无法映射到当前事实版本"
                )
            if blocking_unsupported:
                fields = sorted({str(item.get("field") or "unknown") for item in blocking_unsupported})
                parts.append(
                    f"{len(blocking_unsupported)} 条校正字段未自动生效（{', '.join(fields)}）"
                )
            review_reasons.append(
                {
                    "code": "correction_overlay_incomplete",
                    "message": (
                        "人工校正未完全生效："
                        + "；".join(parts)
                        + "。相关差异按未校正数据计算，请人工确认校正目标后重新分析"
                    ),
                }
            )

    # ---- 结构化入库信号（此前被丢弃，P0 §3.6） ----
    if isinstance(structured_ingest, dict) and (
        structured_ingest.get("status") == "error"
        or (structured_ingest.get("unified_storage") or {}).get("status") == "error"
    ):
        review_reasons.append({
            "code": "structured_ingest_failed",
            "message": "本次结构化事实或证据未成功保存，需修复保存失败后重新分析。",
            "failed_stage": structured_ingest.get("ingest_stage"),
        })
    ingest_review_items: List[Dict[str, Any]] = []
    if isinstance(structured_ingest, dict) and isinstance(
        structured_ingest.get("review_items"), list
    ):
        ingest_review_items = [
            item for item in structured_ingest["review_items"] if isinstance(item, dict)
        ]
    missing_core_tables = [
        str(item.get("table_code") or item.get("id") or "")
        for item in ingest_review_items
        if str(item.get("type") or "") == "missing_core_table"
    ]
    if missing_core_tables:
        review_reasons.append(
            {
                "code": "missing_required_table",
                "message": (
                    f"结构化入库未识别到 {len(missing_core_tables)} 张核心表，"
                    "对应检查项未实际覆盖，不能视为已完成审核"
                ),
                "table_codes": missing_core_tables[:20],
            }
        )
    ambiguous_tables = [
        str(item.get("table_code") or item.get("id") or "")
        for item in ingest_review_items
        if str(item.get("type") or "") in {"unknown_table", "low_confidence_table"}
    ]
    if ambiguous_tables:
        review_reasons.append(
            {
                "code": "ambiguous_table_schema",
                "message": (
                    f"有 {len(ambiguous_tables)} 张表结构识别存在歧义（未知表/低置信度），"
                    "基于这些表的勾稽结论不可信"
                ),
                "table_codes": ambiguous_tables[:20],
            }
        )
    # 已识别到表格却未生成任何结构化 facts：解析/列映射存在系统性问题，
    # 仅标 parser_quality=poor 不足以阻断"完成"态——必须转人工复核
    # （GPT5.6 P0-2：fact_materialization_empty 不得允许假绿完成）。
    facts_empty = any(
        str(item.get("type") or "") == "fact_materialization_empty"
        for item in ingest_review_items
    )
    if facts_empty:
        review_reasons.append(
            {
                "code": "fact_materialization_empty",
                "message": (
                    "已识别到表格但未成功生成结构化 facts（列映射或数值单元格"
                    "解析失败），基于表格的勾稽与入库未实际完成，需人工复核"
                ),
            }
        )

    # ---- 规则证据完整性（此前只有降级数进门禁，不完整数被丢弃） ----
    if isinstance(evidence_completeness, dict):
        # incomplete 含 AI 候选；这些项已在上方作为 AI 证据不足单独阻断。
        # info 级提示（非正式问题）缺失引文或定位框时不拖累整份材料进入待复核。
        if "formal_rule_warning_count" in evidence_completeness:
            incomplete_count = max(
                int(evidence_completeness.get("formal_rule_warning_count") or 0),
                0,
            )
        else:
            incomplete_count = max(
                int(evidence_completeness.get("rule_warning_count") or 0),
                int(evidence_completeness.get("incomplete") or 0) - degraded_findings,
                0,
            )
        if incomplete_count > 0:
            review_reasons.append(
                {
                    "code": "rule_evidence_incomplete",
                    "message": (
                        f"有 {incomplete_count} 条问题缺少页码等可定位证据，"
                        "证据完整率未达 100%，需人工复核"
                    ),
                }
            )

    (
        remaining_blocking_obligations,
        cascaded_name_mismatch_ids,
        cascaded_table_reading_ids,
        raw_blocking_ids,
        broken_table_codes,
        cascaded_budget_phase_ids,
    ) = _resolve_cascaded_quality_blockers(
        obligation_coverage=obligation_coverage,
        structured_ingest=structured_ingest,
        result_row=result_row,
    )

    # ---- 规则执行摘要（parse/execution 异常不再伪装成 hint finding） ----
    business_review_count = 0
    if isinstance(rule_execution_summary, dict) and rule_execution_summary:
        error_rules = int(rule_execution_summary.get("execution_error") or 0)
        parse_error_rules = int(rule_execution_summary.get("parse_error") or 0)
        # insufficient_data 同样属"未得出可信结论"：数据缺失的规则被
        # 静默记 pass 是假绿 no_findings 的来源之一（GPT5.6 P0-2）。
        raw_insufficient_rules = int(
            rule_execution_summary.get("insufficient_data") or 0
        )
        raw_insufficient_unresolved = [
            item
            for item in (rule_execution_summary.get("unresolved_rules") or [])
            if isinstance(item, dict)
            and str(item.get("status") or "") == STATUS_INSUFFICIENT_DATA
        ]
        technical_or_legacy_unresolved: List[Dict[str, Any]] = []
        for item in raw_insufficient_unresolved:
            business_review = business_review_from_outcome(item)
            if business_review is None:
                technical_or_legacy_unresolved.append(item)
                continue
            business_review_count += 1
            review_reasons.append({
                "code": "rule_business_review",
                "message": (
                    f"{item['rule_id']} 待业务裁定。{business_review['owner']}。"
                    f"待补依据为{business_review['missing_basis']}。{business_review['action']}"
                ),
                "unresolved_rules": [item],
            })
        reading_blocks = any(reason["code"] == "table_reading_incomplete" for reason in review_reasons)
        insufficient_unresolved = [
            item
            for item in technical_or_legacy_unresolved
            if not _is_cascaded_quality_rule(
                item,
                cascaded_name_mismatch_ids,
                cascaded_table_reading_ids,
                raw_blocking_ids,
                broken_table_codes,
                cascaded_budget_phase_ids,
            )
            and not (reading_blocks and _invalid_amount_rule_covered_by_reading_gate(item, result_row, structured_ingest))
        ]
        cascaded_rule_count = len(technical_or_legacy_unresolved) - len(
            insufficient_unresolved
        )
        insufficient_rules = max(
            raw_insufficient_rules - business_review_count - cascaded_rule_count,
            len(insufficient_unresolved),
        )
        if error_rules + parse_error_rules > 0:
            review_reasons.append(
                {
                    "code": "rule_execution_error",
                    "message": (
                        f"有 {error_rules} 条规则执行异常、{parse_error_rules} 条解析失败，"
                        "对应检查项未得出可信结论"
                    ),
                    "unresolved_rules": [
                        item for item in (rule_execution_summary.get("unresolved_rules") or [])
                        if not isinstance(item, dict) or business_review_from_outcome(item) is None
                    ][:20],
                }
            )
        if insufficient_rules > 0:
            rule_hints: List[str] = []
            for item in insufficient_unresolved[:3]:
                rid = str(item.get("rule_id") or "").strip()
                detail = str(item.get("detail") or "").strip().partition("\n")[0][:80]
                if rid and detail:
                    rule_hints.append(f"{rid}（{detail}）")
                elif rid:
                    rule_hints.append(rid)
            hint_suffix = f"；涉及：{'；'.join(rule_hints)}" if rule_hints else ""
            review_reasons.append(
                {
                    "code": "rules_insufficient_data",
                    "message": (
                        f"有 {insufficient_rules} 条规则因数据缺失/解析歧义无法得出结论"
                        f"（如表缺失、行宽无法对齐）{hint_suffix}，这些检查项未实际覆盖，需人工复核"
                    ),
                    "unresolved_rules": insufficient_unresolved[:20],
                }
            )

    # ---- 报告类型一致性 ----
    report_type_reason = _report_type_mismatch_reason(
        doc_type=doc_type,
        report_kind=report_kind,
        structured_ingest=structured_ingest,
    )
    if report_type_reason is not None:
        review_reasons.append(report_type_reason)

    # ---- 检查义务台账：应执行而未完成，一律不得算通过 ----
    # 与上面的规则执行摘要刻意分开：摘要回答"调度出去的规则跑成什么样"，
    # 台账回答"应该检查的事情完成了多少"。前者按实现方视角计数，后者按
    # 业务要求计数，因此"规则不存在"这类漏查只有台账能发现。
    obligation_blocking = 0
    if remaining_blocking_obligations is not None:
        business_obligations = business_review_obligation_ids(
            (obligation_coverage or {}).get("instances") or [],
            (rule_execution_summary or {}).get("unresolved_rules") or [],
        )
        remaining_blocking_obligations = [
            item for item in remaining_blocking_obligations if item.obligation_id not in business_obligations
        ]
        obligation_blocking = len(remaining_blocking_obligations)
        if obligation_blocking > 0:
            from collections import Counter

            labels = (
                obligation_coverage.get("by_reason_labels")
                if isinstance(obligation_coverage, dict)
                and isinstance(obligation_coverage.get("by_reason_labels"), dict)
                else {}
            )
            by_reason = Counter(
                str(getattr(item, "reason", None) or "unknown")
                for item in remaining_blocking_obligations
            )
            parts = [
                f"{labels.get(code, code)} {count} 项"
                for code, count in sorted(by_reason.items(), key=lambda kv: -kv[1])
            ]
            blocking_titles = [
                str(getattr(item, "title", None) or item.obligation_id)
                for item in remaining_blocking_obligations
            ]
            title_preview = "；".join(blocking_titles[:3])
            if len(blocking_titles) > 3:
                title_preview += f" 等 {len(blocking_titles)} 项"
            title_suffix = f"；涉及：{title_preview}" if title_preview else ""
            review_reasons.append(
                {
                    "code": "check_obligations_incomplete",
                    "message": (
                        f"应检查事项中有 {obligation_blocking} 项未完成"
                        f"（{'、'.join(parts)}）{title_suffix}，本次结论只覆盖已完成的检查范围，"
                        "不能视为已完整审核"
                    ),
                    "blocking_obligation_ids": [
                        item.obligation_id for item in remaining_blocking_obligations
                    ][:40],
                    "blocking_obligation_titles": blocking_titles[:40],
                    "catalog_version": (
                        obligation_coverage.get("catalog_version")
                        if isinstance(obligation_coverage, dict)
                        else None
                    ),
                }
            )
    elif isinstance(obligation_coverage, dict):
        try:
            obligation_blocking = int(obligation_coverage.get("blocking_total") or 0)
        except (TypeError, ValueError):
            obligation_blocking = 0
        if obligation_blocking > 0:
            by_reason = obligation_coverage.get("by_reason")
            by_reason = by_reason if isinstance(by_reason, dict) else {}
            labels = obligation_coverage.get("by_reason_labels")
            labels = labels if isinstance(labels, dict) else {}
            parts = [
                f"{labels.get(code, code)} {count} 项"
                for code, count in sorted(by_reason.items(), key=lambda kv: -kv[1])
            ]
            blocking_ids = [
                str(oid) for oid in (obligation_coverage.get("blocking_obligation_ids") or [])[:40]
                if str(oid)
            ]
            instances = obligation_coverage.get("instances")
            title_by_id = {
                str(inst.get("obligation_id") or ""): str(inst.get("title") or "")
                for inst in (instances if isinstance(instances, list) else [])
                if isinstance(inst, dict) and inst.get("obligation_id")
            }
            blocking_titles = [title_by_id.get(oid) or oid for oid in blocking_ids]
            title_preview = "；".join(blocking_titles[:3])
            if len(blocking_titles) > 3:
                title_preview += f" 等 {len(blocking_titles)} 项"
            title_suffix = f"；涉及：{title_preview}" if title_preview else ""
            review_reasons.append(
                {
                    "code": "check_obligations_incomplete",
                    "message": (
                        f"应检查事项中有 {obligation_blocking} 项未完成"
                        f"（{'、'.join(parts)}）{title_suffix}，本次结论只覆盖已完成的检查范围，"
                        "不能视为已完整审核"
                    ),
                    "blocking_obligation_ids": blocking_ids,
                    "blocking_obligation_titles": blocking_titles,
                    "catalog_version": obligation_coverage.get("catalog_version"),
                }
            )

    # ---- no_findings 门禁：无发现时要求规则全部执行 ----
    # 摘要缺失/为空同样是"证据不足"：规则执行摘要只要不是非空 dict，
    # 就无法证明规则真的执行过，不允许输出 no_findings（GPT5.6 P0-2）。
    if issue_total == 0:
        if not (isinstance(rule_execution_summary, dict) and rule_execution_summary):
            review_reasons.append(
                {
                    "code": "rules_not_executed",
                    "message": (
                        "无问题发现但缺少规则执行摘要，无法证明适用规则已执行，"
                        "不允许输出 no_findings"
                    ),
                }
            )
        else:
            total_rules = int(rule_execution_summary.get("total_rules") or 0)
            executed_rules = int(rule_execution_summary.get("executed") or 0)
            if total_rules > 0 and executed_rules + business_review_count < total_rules:
                unresolved_ids = [
                    str(item.get("rule_id") or "").strip()
                    for item in (rule_execution_summary.get("unresolved_rules") or [])
                    if isinstance(item, dict) and str(item.get("rule_id") or "").strip()
                    and business_review_from_outcome(item) is None
                ]
                rule_suffix = (
                    f"（未完成规则：{'、'.join(unresolved_ids[:5])}"
                    f"{'等' if len(unresolved_ids) > 5 else ''}）"
                    if unresolved_ids
                    else ""
                )
                reason_item: Dict[str, Any] = {
                    "code": "rules_not_executed",
                    "message": (
                        f"适用规则中仅 {executed_rules}/{total_rules} 条得出结论{rule_suffix}，"
                        "不允许在规则未执行完毕时输出 no_findings"
                    ),
                }
                if unresolved_ids:
                    reason_item["unresolved_rule_ids"] = unresolved_ids[:10]
                review_reasons.append(reason_item)

    if review_reasons:
        status = JobStatus.REVIEW_REQUIRED.value
        quality_status = AnalysisQualityStatus.REVIEW_REQUIRED.value
        analysis_conclusion = AnalysisConclusion.INCOMPLETE.value
        # "未发现问题"必须限定为"在本次已完成的检查范围内"（plan §3）。
        # 结论为 incomplete 时同样需要给出范围说明，否则前端只能显示
        # 一句"需人工复核"，读者无法判断到底哪些检查没做完。
        conclusion_scope = "incomplete_scope"
    else:
        status = JobStatus.DEGRADED.value if ai_degraded else JobStatus.DONE.value
        quality_status = (
            AnalysisQualityStatus.DEGRADED.value
            if ai_degraded
            else AnalysisQualityStatus.COMPLETE.value
        )
        analysis_conclusion = (
            AnalysisConclusion.FINDINGS_DETECTED.value
            if issue_total > 0
            else AnalysisConclusion.NO_FINDINGS.value
        )
        conclusion_scope = (
            "findings_within_covered_checks"
            if issue_total > 0
            else "no_findings_within_covered_checks"
        )

    coverage_snapshot: Optional[Dict[str, Any]] = None
    if isinstance(obligation_coverage, dict):
        coverage_snapshot = {
            key: obligation_coverage.get(key)
            for key in (
                "catalog_version",
                "applicable_total",
                "completed_total",
                "not_applicable_total",
                "unresolved_total",
                "blocking_total",
                "coverage_rate",
                "auto_completion_rate",
                "by_reason",
                "by_reason_labels",
                "by_group",
                "notes",
            )
        }

    return {
        "status": status,
        "quality_status": quality_status,
        "analysis_conclusion": analysis_conclusion,
        "review_reasons": review_reasons,
        "page_coverage": page_coverage,
        "scanned_page_count": scanned_page_count,
        "coverage_threshold": coverage_threshold,
        "issue_total": issue_total,
        "evidence_degraded_count": degraded_findings,
        "ai_degraded": bool(ai_degraded),
        "ai_required": _ai_assist_required(),
        "ai_execution": ai_execution,
        # 结论的作用域标签与覆盖摘要：页面对外展示"这是检查范围"，而不是
        # 让"未发现问题"看起来像"材料没问题"。
        "conclusion_scope": conclusion_scope,
        "obligation_coverage": coverage_snapshot,
        "obligation_blocking_total": obligation_blocking,
    }


def _report_type_mismatch_reason(
    doc_type: Any,
    report_kind: Any,
    structured_ingest: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """检查请求 doc_type、内容判定 report_kind、入库 report_type 三者是否一致。

    任何一处冲突（或入库因类型未知跳过）都返回 ``report_type_mismatch``
    原因，防止决算材料以预算身份入库后无人察觉。
    """

    doc_type_text = str(doc_type or "").strip().lower()
    kind_text = str(report_kind or "").strip().lower()
    doc_type_is_final = doc_type_text in _DOC_TYPE_FINAL
    doc_type_is_budget = doc_type_text in _DOC_TYPE_BUDGET

    if doc_type_is_final and kind_text and kind_text != "unknown" and kind_text != "final":
        return {
            "code": "report_type_mismatch",
            "message": (
                f"上传声明 doc_type={doc_type_text}（决算），但内容判定为 "
                f"report_kind={kind_text}，报告类型存在冲突，需人工确认"
            ),
        }
    if doc_type_is_budget and kind_text and kind_text != "unknown" and kind_text != "budget":
        return {
            "code": "report_type_mismatch",
            "message": (
                f"上传声明 doc_type={doc_type_text}（预算），但内容判定为 "
                f"report_kind={kind_text}，报告类型存在冲突，需人工确认"
            ),
        }

    if not isinstance(structured_ingest, dict):
        return None
    ps_sync = structured_ingest.get("ps_sync")
    if not isinstance(ps_sync, dict):
        return None
    ps_status = str(ps_sync.get("status") or "")
    if ps_status == "skipped" and str(ps_sync.get("reason") or "") == "unknown_report_type":
        return {
            "code": "report_type_mismatch",
            "message": (
                "结构化入库因报告类型无法识别而跳过，报告未以任何类型入库，需人工确认"
            ),
        }
    ps_report_type = str(ps_sync.get("report_type") or "").strip().upper()
    if doc_type_is_final and ps_report_type and ps_report_type != "FINAL":
        return {
            "code": "report_type_mismatch",
            "message": (
                f"doc_type={doc_type_text}（决算）但入库 report_type={ps_report_type}，"
                "报告类型归类错误，需人工确认"
            ),
        }
    if doc_type_is_budget and ps_report_type and ps_report_type != "BUDGET":
        return {
            "code": "report_type_mismatch",
            "message": (
                f"doc_type={doc_type_text}（预算）但入库 report_type={ps_report_type}，"
                "报告类型归类错误，需人工确认"
            ),
        }
    return None
