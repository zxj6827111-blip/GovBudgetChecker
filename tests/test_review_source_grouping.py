from __future__ import annotations

from contextlib import nullcontext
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


def test_yoy_rebuilds_split_rule_evidence_and_disambiguates_same_amounts():
    from src.services.review_source_grouping import _bound_quotes, _year_on_year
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
    ai = {"check": "增长率复算", "actual": "16.36%", "expected": "约1.64%（模型判断）",
          "evidence": [{"page": 1, "quote": claim.rstrip("。")}]}
    proof = _year_on_year(rule, ai, 2025, list(_bound_quotes(ai, [page], digest)), [page], digest)
    assert proof["source_offset"] == len(section + intro + prior)
    assert proof["recomputed_percent"] == "1.64"

    ai["evidence"][0]["quote"] = "财政拨款" + claim
    assert _year_on_year(rule, ai, 2025, list(_bound_quotes(ai, [page], digest)), [page], digest) is None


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
