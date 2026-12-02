from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api import review_detail, runtime
from src.schemas.review_report import build_review_report, review_queue_counts, review_report_counts
from src.services import issue_workflow_store as workflow
from src.services.review_problem_set import collect_review_problems
from src.services.review_source_grouping import MAP_KEY, POLICY, grouping_path, prepare_current_grouping


@pytest.fixture
def group_payload():
    proof = {"page": 6, "source_offset": 100, "suggestion": "核对材料年度及编制范围"}
    rule = {
        "id": "rule-year", "source": "rule", "title": "说明年度错误", "rule_id": "CMM-012",
        "severity": "medium", "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    candidate = {
        "id": "ai-year", "source": "ai", "title": "说明年度错误", "rule_id": "AI-DOC-001",
        "severity": "low", "evidence_status": "complete", "suggestion": "请改成 2025 年",
    }
    independent = {**candidate, "id": "ai-kind", "title": "文种错误"}
    return {
        "job_id": "test-group", "analysis_revision": "rev-1", "status": "done",
        MAP_KEY: {"policy": POLICY, "analysis_revision": "rev-1", "groups": [
            {"id": "review-group-1234567890", "rule_id": rule["id"], "ai_id": candidate["id"],
             "kind": "report_year", "proof": proof},
        ]},
        "result": {"ai_findings": [candidate, independent], "rule_findings": [rule], "merged": {
            "merge_policy_version": "fact-check-relation-v1", "merged_ids": [rule["id"]],
            "candidate_issue_ids": [candidate["id"], independent["id"]],
        }},
    }


def test_report_queue_and_evidence_share_group_identity(group_payload):
    report = build_review_report(group_payload, resolve_pdf_bboxes=False)
    assert review_report_counts(report)["review_issue_total"] == 1
    assert review_report_counts(report)["review_candidate_total"] == review_queue_counts(report)["queue_candidate_total"] == 1
    assert report["common_issue_total"] == 1
    assert report["issues"][0]["review_issue_number"] == "G-1234567890"
    assert report["manual_review"][0]["id"] == "ai-kind"
    result = group_payload["result"]
    problems = collect_review_problems(
        job_uuid=group_payload["job_id"], source_grouping=group_payload[MAP_KEY],
        ai_findings=result["ai_findings"], rule_findings=result["rule_findings"], merged_result=result["merged"],
    )
    assert [(p.issue_id, p.is_formal) for p in problems] == [
        ("review-group-1234567890", True), ("ai-kind", False),
    ]
    for source in ("rule-year", "ai-year"):
        assert workflow._find_issue(group_payload, source)["id"] == problems[0].issue_id
        assert review_detail.issue_evidence({**group_payload, "review_report": report}, source)["item"]["id"] == problems[0].issue_id
    assert result["ai_findings"][0]["id"] == "ai-year"


def test_group_requires_reconfirmation_when_old_source_decisions_conflict(group_payload):
    def event(issue_id, status, sequence):
        return workflow._decision_record(
            group_payload, workflow._find_issue(group_payload, issue_id, source_only=True),
            status=status, actor="reviewer", note=None,
        ) | {"event_sequence": sequence}

    events = [event("rule-year", "confirmed", 1), event("ai-year", "no_issue", 2)]
    [decision] = workflow.project_job_issue_decisions(group_payload["job_id"], group_payload, _state={"decision_events": events})
    assert decision["status"] == "needs_review"
    assert decision["decision_revision"] == "2"
    assert {item["issue_id"]: item["status"] for item in decision["member_decisions"]} == {
        "rule-year": "confirmed", "ai-year": "no_issue",
    }


def test_opposite_decision_from_old_link_loses_to_current_group_decision(group_payload, monkeypatch):
    state = workflow._normalize_state({})
    monkeypatch.setattr(workflow, "_state_lock", nullcontext)
    monkeypatch.setattr(workflow, "_read_state", lambda: state)
    monkeypatch.setattr(workflow, "_write_state", lambda value: value)
    monkeypatch.setattr(workflow, "_migrate_legacy_ignored_locked", lambda *_: False)
    monkeypatch.setattr(workflow, "_invalidate_job_summary_cache_workflow_only", lambda *_: None)
    monkeypatch.setattr(workflow, "_invalidate_worklist_cache_best_effort", lambda *_: None)
    monkeypatch.setattr(workflow, "_load_job_payload_lightweight", lambda *_: group_payload)
    monkeypatch.setattr(workflow, "user_can_access_job", lambda *_: True)

    def mark(issue_id, status, decision_revision):
        return workflow._update_issue_local(
            {"username": "reviewer"}, normalized_job_id=group_payload["job_id"],
            normalized_issue_id=issue_id, normalized_status=status, note=None, reason_code=None,
            expected_analysis_revision="rev-1", expected_decision_revision=decision_revision,
        )

    mark("rule-year", "confirmed", 0)
    mark("ai-year", "confirmed", 0)
    with pytest.raises(HTTPException) as caught:
        mark("ai-year", "no_issue", 0)
    assert caught.value.status_code == 409
    assert caught.value.detail["current_status"] == "confirmed"
    assert len(state["decision_events"]) == 1
    assert state["decision_events"][0]["resolved_from_issue_id"] == "rule-year"
    assert state["decision_events"][0]["source_issue_ids"] == ["rule-year", "ai-year"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected", [
    ("decision", "basis_changed"), ("version", "basis_changed"), ("completed", "review_completed"),
    ("read", "published"), ("edit", "basis_changed"),
])
async def test_publish_checks_review_basis_and_source_changes(group_payload, tmp_path, monkeypatch, change, expected):
    payload = dict(group_payload)
    grouping = payload.pop(MAP_KEY)
    state = workflow._normalize_state({})
    job_dir = tmp_path / payload["job_id"]
    job_dir.mkdir()
    original = job_dir / "source.pdf"
    original.write_bytes(b"original")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "get_job_status_payload", lambda *_, **__: dict(payload))
    monkeypatch.setattr(workflow, "_read_state", lambda: state)
    monkeypatch.setattr(workflow, "_state_lock", nullcontext)
    original_stat = Path.stat
    access_time_changed = False

    def stat(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        if path != original or not access_time_changed:
            return result
        return SimpleNamespace(
            st_atime=result.st_atime + 1, st_dev=result.st_dev, st_ino=result.st_ino,
            st_size=result.st_size, st_mtime_ns=result.st_mtime_ns, st_ctime_ns=result.st_ctime_ns,
        )

    monkeypatch.setattr(Path, "stat", stat)

    def match(_payload, _pdf):
        nonlocal access_time_changed
        if change == "decision":
            state["decision_events"].append({"job_id": payload["job_id"], "event_id": "new-event"})
        elif change == "version":
            payload["analysis_revision"] = "rev-2"
        elif change == "completed":
            state["review_locks"][payload["job_id"]] = {"analysis_revision": "rev-1"}
        elif change == "read":
            access_time_changed = True
        elif change == "edit":
            original.write_bytes(b"changed original")
        return grouping

    monkeypatch.setattr("src.services.review_source_grouping.compile_grouping", match)
    assert (await prepare_current_grouping(payload["job_id"], publish=True))["status"] == expected
    assert grouping_path(job_dir, "rev-1").exists() is (expected == "published")


@pytest.mark.asyncio
@pytest.mark.parametrize("with_new_group", [False, True])
async def test_upgrading_open_review_preserves_published_group_and_replaces_old_notes(
    group_payload, tmp_path, monkeypatch, with_new_group
):
    from src.services.review_source_grouping import MATCHER_VERSION

    payload = deepcopy(group_payload)
    existing = payload[MAP_KEY]
    existing.update(matcher_version=2, created_at="2026-11-01T00:00:00+00:00",
                    file_hash="1" * 64, unresolved={"ai-next": "旧提示"})
    proposal = deepcopy(existing)
    proposal["groups"][0]["id"] = "discard-recomputed-id"
    proposal.update(matcher_version=MATCHER_VERSION, unresolved={} if with_new_group else {"ai-next": "新提示"})
    if with_new_group:
        proposal["groups"].append({"id": "group-new", "rule_id": "rule-next", "ai_id": "ai-next"})
    job_dir = tmp_path / payload["job_id"]
    job_dir.mkdir()
    (job_dir / "source.pdf").write_bytes(b"unchanged")
    path = grouping_path(job_dir, payload["analysis_revision"])
    path.parent.mkdir()
    path.write_text(json.dumps(existing))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "get_job_status_payload", lambda *_, **__: {**payload, MAP_KEY: json.loads(path.read_text())})
    monkeypatch.setattr(workflow, "_state_lock", nullcontext)
    monkeypatch.setattr(workflow, "_read_state", lambda: workflow._normalize_state({}))
    monkeypatch.setattr("src.services.review_source_grouping.compile_grouping", lambda *_: proposal)
    published = await prepare_current_grouping(payload["job_id"], publish=True)
    assert published["status"] == "published"
    saved = json.loads(path.read_text())
    assert saved["groups"] == existing["groups"] + proposal["groups"][1:]
    assert saved["created_at"] == existing["created_at"] and saved["matcher_version"] == MATCHER_VERSION
    assert saved["unresolved"] == proposal["unresolved"]
    assert (await prepare_current_grouping(payload["job_id"], publish=True))["status"] == "already_published"


@pytest.mark.parametrize("identity", [
    {"check": "增长率复算"},
    {"check": "增减额与下降比例复算", "tags": ["ratio_recalc"]},
])
def test_yoy_rebuilds_split_rule_evidence_and_disambiguates_same_amounts(identity):
    from src.services.review_source_grouping import _ai_review_kind, _bound_quotes, _year_on_year
    from src.services.rule_source_binding import _native_span

    prior = "与2024年度相比，"
    intro = "收入支出总计913.26万元。"
    claim = "收入支出总计增加14.70万元，增长16.36%。"
    section = "一、总体说明。"
    page = f"{section}{intro}{prior}{claim}四、财政拨款情况。财政拨款{intro}{prior}财政拨款{claim}"
    digest = "a" * 64

    def evidence(quote):
        return {**_native_span(quote, 1, [page], digest),
                "verification_status": "verified", "location_level": "exact_span"}

    rule = {"location": {"fiscal_year": 2025, "indicator": "收入支出总计",
                         "direction": "增加", "current_amount": "913.26", "delta_amount": "14.70",
                         "declared_percent": "16.36", "unit": "万元", "delta_unit": "万元"},
            "evidence": [evidence(prior + claim), evidence(section + intro)]}
    ai = {**identity, "actual": "16.36%", "expected": "约1.64%（模型判断）",
          "evidence": [{"page": 1, "quote": claim.rstrip("。")}]}
    assert _ai_review_kind(ai) == "year_on_year"
    proof = _year_on_year(rule, ai, 2025, list(_bound_quotes(ai, [page], digest)), [page], digest)
    assert proof["source_offset"] == len(section + intro + prior)
    assert proof["recomputed_percent"] == "1.64"
    other_basis = {**ai, "check": "完成年初预算比例复算", "tags": ["ratio_recalc"]}
    assert _year_on_year(rule, other_basis, 2025, list(_bound_quotes(ai, [page], digest)), [page], digest) is None

    ai["evidence"][0]["quote"] = "财政拨款" + claim
    assert _year_on_year(rule, ai, 2025, list(_bound_quotes(ai, [page], digest)), [page], digest) is None


def test_year_groups_same_source_year_and_correction_with_different_check_names():
    from src.services.review_source_grouping import _ai_review_kind, _bound_quotes, _report_year
    from src.services.rule_source_binding import _native_span

    digest = "1" * 64
    statement = "2024年度部门决算编制范围"
    pages = ["2025年度部门决算", statement + "。比2024年度减少。"]
    rule = {"evidence": [{**_native_span(statement, 2, pages, digest),
                          "verification_status": "verified", "location_level": "exact_span"}]}
    ai = {"rule_id": "AI-DOC-000", "check": "年度表述一致性", "actual": "2024 年度", "expected": "2025 年度",
          "evidence": [{"page": 2, "quote": statement}]}
    assert _ai_review_kind(ai) == "report_year"
    assert _report_year(rule, ai, 2025, list(_bound_quotes(ai, pages, digest)), pages, digest)["page"] == 2
    ai["evidence"][0]["quote"] = "比2024年度减少。"
    assert _report_year(rule, ai, 2025, list(_bound_quotes(ai, pages, digest)), pages, digest) is None
    assert _ai_review_kind({**ai, "tags": ["missing_explanation"]}) is None


@pytest.fixture
def cross_table_document(tmp_path):
    import hashlib
    import pymupdf

    basic_title = "一般公共预算财政拨款基本支出决算表"
    three_title = "财政拨款“三公”经费支出决算表"
    with pymupdf.open() as pdf:
        for title in (basic_title, three_title):
            page = pdf.new_page()
            page.insert_text((20, 30), title, fontname="china-s")
            page.insert_text((260, 80), "决算数", fontname="china-s")
            if title == basic_title:
                page.insert_text((20, 120), "30212")
                page.insert_text((80, 120), "因公出国（境）费用", fontname="china-s")
                page.insert_text((260, 120), "54.14")
            else:
                page.insert_text((180, 80), "预算数", fontname="china-s")
                page.insert_text((253, 54), "因公出国", fontname="china-s")
                page.insert_text((253, 68), "（境）费", fontname="china-s")
                page.insert_text((180, 120), "0.00")
                page.insert_text((260, 120), "0.00")
        path = tmp_path / "tables.pdf"
        pdf.save(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    rule = {"id": "rule", "rule_id": "V33-CROSS-SAN-GONG-ECON", "severity": "high", "evidence_status": "complete",
            "evidence_verification": {"status": "verified", "source_identity_complete": True},
            "location": {"san_gong_item": "overseas", "fiscal_year": 2025, "unit": "万元", "code": "30212",
                         "basic_amount": "54.14", "three_public_amount": "0.00"}, "evidence": []}
    for page, table, subject, column, value in [(1, "FIN_06_basic_expenditure", "30212", "total_actual", "54.14"),
                                               (2, "FIN_07_three_public", "total", "overseas", "0.00")]:
        rule["evidence"].append({"table_code": table, "subject_code": subject, "indicator": column,
                                 "verification_status": "verified", "location_level": "exact_cell",
                                 "source_cell_id": f"c{page}", "file_hash": digest, "physical_page": page,
                                 "current_value": value, "bbox": [252, 102, 320, 129]})
    ai = {"id": "ai", "rule_id": "AI-XSEC-005", "check": "跨表金额核对",
          "table_or_section": f"{basic_title} / {three_title}",
          "location": {"evidence_pairs": [{"page": 1, "quote": "30212 因公出国（境）费用 54.14", "table_or_section": basic_title},
                                          {"page": 2, "quote": "0.00 0.00", "table_or_section": three_title}]}}
    payload = {"job_id": "new-job", "report_year": 2025, "report_kind": "final", "analysis_revision": "rev-1",
               "result": {"ai_findings": [ai], "rule_findings": [rule], "merged": {"merged_ids": ["rule"]}}}
    return path, ai, payload


@pytest.mark.parametrize("actual,expected,check,should_group", [
    ("54.14万元", "0.00万元", "跨表金额核对", True),
    ("30212因公出国（境）费用54.14万元", "三公表因公出国（境）费决算0.00万元", "跨表金额核对", True),
    ("54.14万元", "0.00万元", "三公预算数与基本支出核对", False),
    ("54.14万元", "0.00万元", "三公经费合计核对", False),
    ("54.14万元", "0.00万元", "跨表小计核对", False),
    ("54.14万元", "0.00万元", "公务用车购置跨表核对", False),
    ("54.14万元", "0.00万元", "公务接待费跨表核对", False),
    ("-54.14万元", "0.00万元", "跨表金额核对", False),
    ("54.14万元", "4.10万元", "跨表金额核对", False),
    ({"其他表": "54.14万元", "另一张表": "0.00万元"}, None, "跨表金额核对", False),
])
def test_cross_table_amount_claims_require_correct_subject_and_final_column(
    cross_table_document, actual, expected, check, should_group
):
    from src.services.review_source_grouping import compile_grouping

    path, ai, payload = cross_table_document
    ai.update(actual=actual, expected=expected, check=check)
    grouping = compile_grouping(payload, path) or {}
    assert bool(grouping.get("groups")) is should_group
    if should_group:
        assert [cell["indicator"] for cell in grouping["groups"][0]["proof"]["cells"]] == ["total_actual", "overseas"]
        ai["location"]["evidence_pairs"].pop()
        partial = compile_grouping(payload, path)
        assert not partial["groups"]
        assert "第 1 页" in partial["unresolved"]["ai"]


def test_merged_column_headers_distinguish_equal_actuals(tmp_path):
    import pdfplumber
    import pymupdf
    from src.services.review_source_grouping import _three_public_column_matches

    path = tmp_path / "three-public.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for y in (40, 65, 90, 115):
            page.draw_line((20, y), (380, y))
        for x in (20, 110, 200, 290, 380):
            page.draw_line((x, 65 if x in (110, 290) else 40), (x, 115))
        for x, subject in ((40, "因公出国（境）费"), (225, "公务接待费")):
            page.insert_text((x, 57), subject, fontname="china-s")
        for x, phase in ((30, "预算数"), (120, "决算数"), (210, "预算数"), (300, "决算数")):
            page.insert_text((x, 82), phase, fontname="china-s")
            page.insert_text((x, 106), "0.00")
        pdf.save(path)
    with pdfplumber.open(path) as pdf:
        page = pdf.pages[0]
        cells = page.find_tables()[0].rows[-1].cells
        for index, bbox in enumerate(cells):
            assert _three_public_column_matches(page, bbox, r"因公出国\(境\)费") is (index == 1)


@pytest.mark.parametrize("kind,check,actual,expected,rule_location,reference", [
    ("report_year", "年度表述一致性", "2024年度", "2025年度", {}, "编制范围"),
    ("year_on_year", "增减额与下降比例复算", "1.02%", "2.31%", {"declared_percent": "1.02"}, "本期数"),
])
def test_unresolved_sentence_points_to_cited_page(kind, check, actual, expected, rule_location, reference):
    from src.services.review_source_grouping import _unresolved_note

    ai = {"actual": actual, "expected": expected, "check": check, "evidence": [{"page": 3, "quote": "重复原句"}]}
    note = _unresolved_note(ai, kind, [{"location": rule_location}], set(), 2025, 5)
    assert "第 3 页" in note and reference in note


def test_recompute_old_note_only_map_with_no_remaining_candidate(cross_table_document):
    from src.services.review_source_grouping import compile_grouping

    path, ai, payload = cross_table_document
    ai.update(rule_id="AI-DESC-001", tags=["missing_explanation"])
    assert compile_grouping(payload, path) is None
    payload[MAP_KEY] = {"groups": [], "unresolved": {ai["id"]: "旧版待核提示"}}
    proposal = compile_grouping(payload, path)
    assert proposal["groups"] == [] and proposal["unresolved"] == {}


def test_old_source_update_needs_analysis_revision_after_grouping(group_payload, tmp_path, monkeypatch):
    from src.services.review_source_grouping import GROUP_DIRECTORY

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    old_job = group_payload["job_id"]
    (tmp_path / old_job / GROUP_DIRECTORY).mkdir(parents=True)
    new_payload = {"job_id": old_job, "analysis_revision": "rev-2", "result": {}}
    for token, code in [(None, "analysis_identity_required"), ("rev-1", "analysis_basis_changed")]:
        with pytest.raises(HTTPException) as caught:
            workflow._require_same_analysis(new_payload, token)
        assert caught.value.status_code == 409
        assert caught.value.detail["error"] == code
    workflow._require_same_analysis(new_payload, "rev-2")
