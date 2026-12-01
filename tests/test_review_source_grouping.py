from __future__ import annotations

from contextlib import nullcontext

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
])
async def test_publish_discards_result_if_review_basis_changes(group_payload, tmp_path, monkeypatch, change, expected):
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

    def match(_payload, _pdf):
        if change == "decision":
            state["decision_events"].append({"job_id": payload["job_id"], "event_id": "new-event"})
        elif change == "version":
            payload["analysis_revision"] = "rev-2"
        else:
            state["review_locks"][payload["job_id"]] = {"analysis_revision": "rev-1"}
        return grouping

    monkeypatch.setattr("src.services.review_source_grouping.compile_grouping", match)
    assert (await prepare_current_grouping(payload["job_id"], publish=True))["status"] == expected
    assert not grouping_path(job_dir, "rev-1").exists()
