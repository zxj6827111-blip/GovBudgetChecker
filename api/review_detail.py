"""复核工作台的读取投影。分析产物、完整详情与下载契约各自保留。"""

import re
from collections.abc import Mapping
from hashlib import blake2s
from itertools import chain, islice
from math import isfinite

from src.schemas.review_report import review_queue_counts, review_report_counts


def valid_revision_reference(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def _object(value):
    return value if isinstance(value, Mapping) else {}


def _records(value):
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _pick(value, fields):
    value = _object(value)
    return {key: value[key] for key in fields.split() if key in value}


def _text(value, limit):
    return value if not isinstance(value, str) or len(value) <= limit else value[:limit] + "…"


def _limit_fields(value, fields, limit):
    for key in fields.split():
        if key in value:
            value[key] = _text(value[key], limit)
    return value


def _is_exact(ref):
    return (
        ref.get("location_level") in ("exact_cell", "exact_span")
        and ref.get("verification_status") == "verified"
        and isinstance(ref.get("bbox"), list)
        and len(ref["bbox"]) == 4
    )


def _page(ref):
    try:
        return float(ref.get("physical_page") or ref.get("page") or 0)
    except (TypeError, ValueError):
        return 0


def _anchor_candidates(issue, location):
    """保留旧界面选择主锚点所需的最小候选集，每个框仍与原页绑定。"""
    evidence = _records(issue.get("evidence"))
    if not evidence:
        return []
    root = {**location, **issue}
    for key in ("bbox", "location_level", "verification_status"):
        if root.get(key) is None:
            root[key] = location.get(key)
    root_page = _page({"page": issue.get("physical_page") or issue.get("page_number") or location.get("page") or issue.get("page")})
    selected = [evidence[0]]
    if _is_exact(root) and root_page > 0:
        match = next((ref for ref in evidence if _page(ref) == root_page and ref.get("bbox") == root["bbox"]), None)
        if match is not None:
            selected.append(match)
    else:
        first_page = next((ref for ref in evidence if _page(ref) > 0), None)
        first_exact = next((ref for ref in evidence if _page(ref) > 0 and _is_exact(ref)), None)
        for ref in (first_page, first_exact):
            if ref is not None and ref not in selected:
                selected.append(ref)
    return [
        _limit_fields(_pick(ref, "page physical_page bbox location_level verification_status quote text text_snippet"), "quote text text_snippet", 180)
        for ref in selected
    ]


def _issue_summary(issue):
    item = _pick(issue, """
        id source rule rule_id rule_name category severity severity_label tags
        title message suggestion rule_suggestion review_kind manual_review_type original_severity
        page page_number physical_page bbox location_level verification_status
        source_binding_status claimed_page_number evidence_status text_snippet
        related_rule_ids merged_issue_ids expected actual difference check table_or_section
        expected_name actual_name code_level source_of_truth amounts_provenance
    """)
    _limit_fields(item, "message suggestion rule_suggestion text_snippet expected actual difference", 320)
    location = _object(issue.get("location"))
    item["location"] = _pick(location, """
        page bbox location_level verification_status table table_name table_code table_or_section
        section section_name row column check problem_group_id related_rule_ids merged_issue_ids
        member_issue_ids expected_name actual_name code_level source_of_truth
    """)
    # 短定位可直接点击。长引文及其余坐标由单条问题资源返回。
    table_refs = _records(location.get("table_refs"))
    ref_fields = """
        role page physical_page bbox location_level verification_status
        table table_code section field indicator row code subject_code subject subject_name
        quote span text text_snippet current_value value
    """
    compact_refs = [
        _limit_fields(_pick(ref, ref_fields), "quote span text text_snippet", 180)
        for ref in table_refs[:4]
    ]
    if not any(ref.get("quote") or ref.get("span") for ref in compact_refs):
        quote = next((ref.get("quote") or ref.get("span") for ref in table_refs
                      if ref.get("quote") or ref.get("span")), None)
        if quote:
            # 长列表里保留第一条标题引文，但不把附加引文混成一个可定位证据。
            item["location"]["summary_table_quote"] = _text(quote, 180)
    item["location"]["table_refs"] = compact_refs
    # 原件空白格的框也是已核验证据；仅当表格引用未截断时追加，保持旧证据序号。
    if len(table_refs) <= 4:
        blank_refs = (
            ref for ref in _records(location.get("native_blank_calculation_refs"))
            if ref.get("blank_as_zero") is True and ref.get("current_value") == "0.00"
            and ref.get("source_cell_id") and ref.get("location_level") == "exact_cell"
            and ref.get("verification_status") == "verified"
        )
        item["location"]["native_blank_calculation_refs"] = [
            _limit_fields(_pick(ref, ref_fields + " blank_as_zero source_cell_id"), "quote span text text_snippet", 180)
            for ref in islice(blank_refs, 2)
        ]
    checks = location.get("detail_sum_checks")
    if isinstance(checks, list) and len(checks) > 1:
        item["location"]["detail_sum_checks"] = [{}, {}]
    item["evidence"] = _anchor_candidates(issue, location)
    item["display"] = _limit_fields(_pick(issue.get("display"), "summary suggestion"), "suggestion", 320)
    item["metrics"] = _pick(issue.get("metrics"), "check")
    item["evidence_verification"] = _pick(issue.get("evidence_verification"), "status source_identity_complete")
    if "manual_fill_fact_ids" in issue:
        item["manual_fill_fact_ids"] = list(issue.get("manual_fill_fact_ids") or [])[:1]
    if issue.get("common_source_details"):
        item["member_issue_ids"] = list(issue.get("member_issue_ids") or [])
        item["review_issue_number"] = issue.get("review_issue_number")
        item["common_source_details"] = []
        for source in _records(issue["common_source_details"]):
            summary = _limit_fields(_pick(source, "id source rule_id severity title message suggestion"),
                                    "message suggestion", 360)
            summary["evidence"] = [
                _limit_fields(_pick(ref, "page physical_page quote text"), "quote text", 280)
                for ref in _records(source.get("evidence"))[:4]
            ]
            item["common_source_details"].append(summary)
    return item


def _manual_summary(item):
    result = _limit_fields(_pick(item, """
        id record_type code title display_title message detail reason suggestion recommended_action
        obligation_id table_code page page_number pages page_numbers
    """), "message detail reason suggestion", 320)
    for key in ("finding", "ai_finding", "rule_finding"):
        if _object(item.get(key)):
            result[key] = _issue_summary(item[key])
    if isinstance(item.get("cells"), list):
        result["cells"] = [_pick(cell, "page bbox") for cell in _records(item["cells"])]
    return result


def _diagnostic_summary(item):
    result = _limit_fields(_pick(item, """
        id record_type code title message detail reason location table_code obligation_id
        page page_number pages page_numbers cause_kind root_issue_ids suggestion recommended_action
    """), "message detail reason suggestion", 500)
    if "location" in result:
        result["location"] = _pick(result["location"], "page table")
    for key in ("cells", "missing_operands", "blocked_by"):
        if isinstance(item.get(key), list):
            result[key] = [_pick(ref, "page physical_page bbox ref") for ref in _records(item[key])]
    return result


def _unfinished_check_summary(item, *, include_boxes=False):
    """提供分组、计数与关联所需的短记录，避免同一页的操作数反复出现在首屏。"""
    summary = _limit_fields(_pick(item, """
        id record_type code title message detail reason location table_code obligation_id
        page page_number pages page_numbers cause_kind root_issue_ids suggestion recommended_action
    """), "message detail reason suggestion", 500)
    if "location" in summary:
        summary["location"] = _pick(summary["location"], "page table")
    operands = _records(item.get("missing_operands"))
    cells = _records(item.get("cells"))
    # 主定位取首个 cell，先保留该位置，再压缩同页数量可能很大的操作数。
    first_cell = next((ref for ref in cells if _page({"page": ref.get("page")}) > 0), None)
    if first_cell is not None:
        summary["first_cell_page"] = first_cell["page"]
    pages = {}
    boxes = {}
    for ref in chain(cells, operands):
        raw_page = ref.get("page") if ref.get("page") is not None else ref.get("physical_page")
        page = _page({"page": raw_page})
        if page <= 0 or not page.is_integer():
            continue
        page = int(page)
        pages.setdefault(page, {"page": page})
        bbox = ref.get("bbox")
        if include_boxes and isinstance(bbox, list) and len(bbox) == 4 and all(
            type(coordinate) in (int, float) and isfinite(coordinate) for coordinate in bbox
        ) and bbox[2] > bbox[0] and bbox[3] > bbox[1]:
            boxes.setdefault((page, *bbox), {"page": page, "bbox": bbox})
    if pages:
        # 旧无分组的快照用这些框直接定位，保留该页原有的有效框。
        summary["summary_evidence"] = [*pages.values(), *boxes.values()]
    for ref in _records(item.get("blocked_by")):
        page = _page({"page": ref.get("page")})
        ref_page = re.search(r"第\s*(\d+)\s*页", str(ref.get("ref") or ""))
        if page > 0 or ref_page:
            summary["blocked_page"] = page if page > 0 else int(ref_page[1])
            break
    if item.get("id") and any(summary.get(key) != item.get(key) for key in ("detail", "message", "reason")):
        summary["has_more_detail"] = True
    return summary


def _decision_summary(item):
    return _pick(item, "issue_id status note actor updated_at decided_at analysis_revision decision_revision inherited reason_code member_decisions")


def _result(payload):
    return _object(payload.get("result"))


def _report(payload):
    return _object(payload.get("review_report"))


def _issue_buckets(payload):
    report = _report(payload)
    result = _result(payload)
    for container, keys in (("review_report", ("issues", "tips", "manual_review")),
                            ("result", ("ai_findings", "rule_findings", "issues", "findings"))):
        source = report if container == "review_report" else result
        for key in keys:
            records = source.get(key)
            if container == "result" and key == "issues" and isinstance(records, Mapping):
                records = records.get("all") if isinstance(records.get("all"), list) else [
                    item for bucket in ("error", "warn", "info") for item in _records(records.get(bucket))
                ]
            for item in _records(records):
                if key != "manual_review" or item.get("record_type") != "unfinished_check":
                    yield container, key, item


def legacy_issue_references(payload):
    # 规范报告优先。没有规范 ID 时，不能用相同 ID 的另一侧发现替用户选证据。
    canonical = set()
    seen_sources = set()
    for container, bucket, item in _issue_buckets(payload):
        identity = str(item.get("id") or "").strip()
        if not identity or len(identity) > 512:
            return True
        if container == "review_report":
            canonical.add(identity)
        elif bucket in {"ai_findings", "rule_findings"} and identity not in canonical:
            if identity in seen_sources:
                return True
            seen_sources.add(identity)
    return False


def issue_evidence(payload, issue_id):
    ignored = {str(value) for value in payload.get("ignored_issue_ids") or []}
    if issue_id in ignored:
        return None
    grouped = next((item for item in _records(_report(payload).get("issues"))
                    if issue_id in (item.get("member_issue_ids") or []) and item.get("common_source_details")), None)
    if grouped:
        if grouped["id"] in ignored:
            return None
        return {"container": "review_report", "bucket": "issues", "item": grouped}
    for container, key, item in _issue_buckets(payload):
        if str(item.get("id")) == issue_id:
            # 仍由原适配器映射人工候选和证据，不另造一套展示规则。
            return {"container": container, "bucket": key, "item": item}
    return None


def review_summary(payload, structured):
    if not valid_revision_reference(payload.get("analysis_revision")) or legacy_issue_references(payload):
        return {"review_view": "legacy", "reason": "stable_reference_unavailable",
                "job_id": payload["job_id"], "analysis_revision": payload.get("analysis_revision")}

    summary = _pick(payload, """
        job_id analysis_revision status stage progress filename original_filename doc_type
        page_count organization_id organization_name organization_level fiscal_year report_year
        report_kind structured_report_id quality_status analysis_conclusion conclusion_scope
        ignored_issue_ids scope_reanalysis stage_failed_at stage_progress
    """)
    summary["review_view"] = "summary"
    result = _result(payload)
    report = _report(payload)
    meta = _object(result.get("meta"))
    result_summary = _pick(result, "report_kind doc_type")
    meta_summary = _pick(meta, """
        pages doc_type report_kind ai_status versions check_subject
        document_scope_resolution document_scope_confirmation conclusion_scope
    """)
    if isinstance(meta.get("ai_execution"), Mapping):
        meta_summary["ai_execution"] = _pick(meta["ai_execution"], "requested state model")
    if isinstance(meta.get("quality_gate"), Mapping):
        meta_summary["quality_gate"] = _pick(meta["quality_gate"], "conclusion_scope")
    if isinstance(meta.get("ai_coverage"), Mapping):
        from src.services.ai_resume import saved_partial
        coverage = meta["ai_coverage"]
        coverage_summary = _limit_fields(_pick(coverage, """
            status planned_calls failed_calls finished_calls completed_calls
            succeeded_calls effective_completed_calls valid_finding_calls valid_empty_calls
            partial_calls unknown_calls retried_calls coverage_note
        """), "coverage_note", 500)
        # 现有覆盖适配器只读取这两个数组的长度。
        for key in ("specialties", "windows"):
            if isinstance(coverage.get(key), list):
                coverage_summary[key] = [None] * len(coverage[key])
        if isinstance(coverage.get("failed_units"), list):
            coverage_summary["failed_units"] = [
                _limit_fields(_pick(unit, "specialty status pages attempts error_type http_status error retryable"), "error", 240)
                for unit in _records(coverage["failed_units"])
            ]
        if isinstance(coverage.get("uncovered_ranges"), list):
            coverage_summary["uncovered_ranges"] = [_pick(item, "pages") for item in _records(coverage["uncovered_ranges"])]
        coverage_summary["can_resume_failed_ai"] = saved_partial(payload) is not None
        meta_summary["ai_coverage"] = coverage_summary
    review_meta = _pick(meta.get("structured_ingest"), "status document_version_id")
    if review_meta:
        meta_summary["structured_ingest"] = review_meta
    result_summary["meta"] = meta_summary
    merged = _object(result.get("merged"))
    result_summary["merged"] = _pick(merged, """
        totals merged_ids merge_policy_version candidate_issue_ids manual_review_issue_ids
    """)
    for source, target, field in (
        (merged, result_summary["merged"], "relations"),
        (result, result_summary, "source_overlap_relations"),
    ):
        if field in source:
            target[field] = [_pick(rel, "status ai_issue_ids rule_issue_ids") for rel in _records(source[field])]
    for field in ("ai_findings", "rule_findings", "issues", "findings"):
        if field in result:
            records = result[field]
            if field == "issues" and isinstance(records, Mapping):
                result_summary[field] = {
                    name: [_issue_summary(issue) for issue in _records(records[name])]
                    for name in ("all", "error", "warn", "info") if name in records
                }
            else:
                result_summary[field] = [_issue_summary(issue) for issue in _records(records)]

    report_summary = _pick(report, "schema_version analysis_revision processing_summary review_summary common_issue_total")
    for field in ("issues", "tips", "manual_review"):
        if field in report:
            project = _manual_summary if field == "manual_review" else _issue_summary
            report_summary[field] = [project(item) for item in _records(report[field])]
    groups = report.get("unfinished_check_groups")
    if "unfinished_checks" in report:
        report_summary["unfinished_checks"] = [
            _unfinished_check_summary(item, include_boxes=not isinstance(groups, list))
            for item in _records(report["unfinished_checks"])
        ]
    if isinstance(groups, list):
        report_summary["unfinished_check_groups"] = [_check_group(item) for item in _records(groups)]

    summary["result"] = result_summary
    summary["review_report"] = report_summary
    ignored = payload.get("ignored_issue_ids") or ()
    summary["review_counts"] = {**review_report_counts(report, ignored), **review_queue_counts(report, ignored)}
    summary["human_decisions"] = [_decision_summary(item) for item in _records(payload.get("human_decisions"))]
    summary["structured_ingest"] = structured_summary(structured)
    if payload.get("fact_snapshot"):
        summary["fact_snapshot"] = _pick(payload["fact_snapshot"], "revision_id snapshot_hash pdf_sha256")
    if not report:
        # 分析未完成时保留现有的进度面板。
        summary.update(_pick(payload, "check_progress"))
    return summary


def structured_summary(structured):
    summary = _pick(structured, """
        job_id status organization_name fiscal_year doc_type document_id document_version_id
        tables_count recognized_tables facts_count unified_facts_count review_item_count
        low_confidence_item_count
    """)
    if _object(structured).get("ps_sync"):
        summary["ps_sync"] = _pick(structured["ps_sync"], "report_id table_data_count line_item_count match_mode")
    if _object(structured).get("fact_snapshot"):
        summary["fact_snapshot"] = _pick(structured["fact_snapshot"], "revision_id snapshot_hash pdf_sha256")
    return summary


def _check_group(group):
    result = _pick(group, """
        id title page table_name section subject location_level unlocated_reason
        blocking_obligation_ids covered_obligation_ids obligation_ids check_ids handling_mode
        blocks_completion covered_by_issue related_issue_ids related_issue_rules affected_check_count
        related_issue_count decision_scope analysis_revision plain_reason action_hint
    """)
    result["evidence"] = [_pick(ref, "page bbox") for ref in _records(group.get("evidence"))]
    result["related_locations"] = [
        {**_pick(loc, "page label"), "evidence": [_pick(ref, "page bbox") for ref in _records(loc.get("evidence"))]}
        for loc in _records(group.get("related_locations"))
    ]
    return result


def unfinished_check_detail(payload, check_id):
    for item in _records(_report(payload).get("unfinished_checks")):
        if str(item.get("id") or "") == check_id:
            check = _pick(item, "id record_type code title detail message reason table_code obligation_id")
            if isinstance(item.get("location"), Mapping):
                check["location"] = _pick(item["location"], "table")
            return {"check": check}
    return None


def review_diagnostics(payload, cursor):
    """游标只用于实际浏览的诊断清单，固定为未完成/结构化优先、原顺序不变。"""
    items = _records(_report(payload).get("diagnostics"))
    priority = {"unfinished_check", "structured_review"}
    items.sort(key=lambda item: item.get("record_type") not in priority)
    identity = f'{payload["job_id"]}:{payload["analysis_revision"]}:diagnostics:priority-v1'
    token = blake2s(identity.encode(), digest_size=12).hexdigest()
    offset = 0
    if cursor:
        prefix, sep, position = cursor.partition(".")
        if prefix != token or not sep or not position.isascii() or not position.isdecimal() or len(position) > 9:
            raise ValueError("invalid diagnostics cursor")
        offset = int(position)
        if offset < 1 or offset >= len(items):
            raise ValueError("invalid diagnostics cursor")
    end = min(offset + 40, len(items))
    return {
        "diagnostics": [
            _unfinished_check_summary(item) if item.get("record_type") == "unfinished_check"
            else _diagnostic_summary(item) for item in items[offset:end]
        ],
        "diagnostic_total": len(items),
        "next_cursor": f"{token}.{end}" if end < len(items) else None,
    }
