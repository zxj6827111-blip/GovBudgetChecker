"""复核首屏投影与历史引用安全回归。"""

import copy
import gzip
from hashlib import sha256

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api import review_detail, runtime
from api.routes import jobs, reports


@pytest.fixture
def detail_versions():
    def result(revision, page):
        issue = {
            "id": "same-id",
            "source": "rule",
            "severity": "high",
            "title": "差额",
            "actual": str(page),
            "page_number": page,
            "bbox": [70, 80, 115, 104],
            "location_level": "exact_cell",
            "verification_status": "verified",
            "evidence_status": "complete",
            "evidence_verification": {"status": "verified", "source_identity_complete": True},
            "evidence": [
                {"page": page, "bbox": [70, 80, 115, 104], "location_level": "exact_cell",
                 "verification_status": "verified", "text": "原文" * 1000},
                {"page": page + 1, "bbox": [120, 20, 151, 45], "text": "跨页说明" * 1000},
            ],
        }
        findings = [issue]
        return {
            "job_id": "task",
            "analysis_revision": revision,
            "status": "done",
            "result": {
                "rule_findings": findings,
                "meta": {"pages": 41, "check_receipts": [{"long_check": "unused" * 1000}],
                         "fact_receipts": [{"private_fact": "unused" * 1000}]},
                "merged": {"merged_ids": ["same-id"], "totals": {"rule": 1},
                           "relations": [{"status": "agreement", "ai_issue_ids": ["ai"],
                                          "rule_issue_ids": ["same-id"], "large_detail": "unused" * 1000}]},
            },
            "structured_ingest": {"document_version_id": page, "fact_snapshot": {"revision_id": revision},
                                  "reading_import": {"values": ["internal cells"] * 1000}},
            "review_report": {"issues": findings, "check_receipts": [{"long_check": "unused" * 1000}]},
        }
    return result("revision-B", 24), result("revision-A", 8)


@pytest.fixture
def client(monkeypatch, tmp_path, detail_versions):
    current, history = detail_versions
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "get_job_status_payload", lambda *_args, **_kw: copy.deepcopy(current))
    monkeypatch.setattr(runtime, "get_job_access_context", lambda _job: {"job_id": "task"})

    def session(request):
        token = request.headers.get("X-Session-Token")
        if not token:
            raise HTTPException(401, "login required")
        return None, token, {"is_admin": token == "admin"}

    def archive(_job, revision):
        if revision != "revision-A":
            raise HTTPException(404, "archive missing")
        return copy.deepcopy(history)

    monkeypatch.setattr(jobs, "require_login", session)
    monkeypatch.setattr(jobs, "require_job_access", lambda request, *_args, **_kw: (*session(request), current))
    monkeypatch.setattr(reports, "_load_revision_payload", archive)
    from src.services import issue_workflow_store
    monkeypatch.setattr(issue_workflow_store, "project_job_issue_decisions", lambda *_args, **_kw: [])
    app = FastAPI()
    app.include_router(jobs.router)
    return TestClient(app)


def test_summary_white_list_and_full_contract(client, detail_versions):
    headers = {"X-Session-Token": "admin"}
    raw = client.get("/api/jobs/task", headers=headers)
    full = client.get("/api/jobs/task?view=full", headers=headers)
    light = client.get("/api/jobs/task?view=summary", headers=headers)
    assert raw.json() == full.json()
    assert full.json()["result"]["meta"]["fact_receipts"]
    assert full.json()["review_report"]["check_receipts"]
    data = light.json()
    assert data["review_view"] == "summary"
    assert data["review_counts"]["review_issue_total"] == 1
    assert data["review_report"]["issues"][0]["bbox"] == [70, 80, 115, 104]
    assert data["result"]["merged"]["relations"] == [
        {"status": "agreement", "ai_issue_ids": ["ai"], "rule_issue_ids": ["same-id"]}
    ]
    assert data["structured_ingest"]["document_version_id"] == 24
    assert set(data["result"]["meta"]) == {"pages"}
    assert "reading_import" not in light.text and "check_receipts" not in light.text
    assert len(gzip.compress(light.content)) < 1500
    assert light.headers["cache-control"] == "private, no-store"
    assert "encode;dur=" in light.headers["server-timing"]


def test_evidence_is_version_bound_and_protected(client):
    evidence = "/api/jobs/task?view=evidence&issue_id=same-id&expected_revision="
    admin = {"X-Session-Token": "admin"}
    assert client.get(evidence + "revision-A").status_code == 401
    assert client.get(evidence + "revision-A", headers={"X-Session-Token": "other"}).status_code == 403
    assert client.get(evidence + "revision-A", headers=admin).status_code == 409
    current = client.get(evidence + "revision-B", headers=admin).json()
    assert current["item"]["actual"] == "24"
    assert current["item"]["evidence"][1]["page"] == 25
    historical = client.get(evidence + "revision-A&analysis_revision=revision-A", headers=admin).json()
    assert historical["item"]["actual"] == "8"
    assert historical["item"]["evidence"][1]["bbox"] == [120, 20, 151, 45]
    assert client.get(evidence + "revision-C&analysis_revision=revision-C", headers=admin).status_code == 404
    assert client.get("/api/jobs/task?view=evidence&expected_revision=revision-B&issue_id=missing", headers=admin).status_code == 404


def test_diagnostic_cursor_and_legacy_projection(detail_versions):
    current, history = detail_versions
    current["review_report"]["diagnostics"] = [
        {"id": str(i), "record_type": "processing_notice" if i < 40 else "unfinished_check"}
        for i in range(45)
    ]
    first = review_detail.review_diagnostics(current, None)
    assert first["diagnostic_total"] == 45
    assert first["diagnostics"][0]["id"] == "40"
    second = review_detail.review_diagnostics(current, first["next_cursor"])
    assert len(second["diagnostics"]) == 5
    assert second["next_cursor"] is None
    assert len({item["id"] for page in (first, second) for item in page["diagnostics"]}) == 45
    with pytest.raises(ValueError):
        review_detail.review_diagnostics(history, first["next_cursor"])
    current["review_report"]["issues"][0].pop("id")
    assert review_detail.review_summary(current, {})["review_view"] == "legacy"


def test_current_sidecar_precedence_and_version_safety(client, detail_versions):
    current, _ = detail_versions
    current["structured_ingest"].pop("fact_snapshot")
    current["_review_structured_sidecar"] = {"document_version_id": 99}
    headers = {"X-Session-Token": "admin"}
    url = "/api/jobs/task?view=summary"
    assert client.get(url, headers=headers).json()["structured_ingest"]["document_version_id"] == 99
    current["_review_structured_sidecar"]["fact_snapshot"] = {"revision_id": "revision-A"}
    assert client.get(url, headers=headers).json()["structured_ingest"] == {}


def test_historical_original_checksum_conflict(client, detail_versions, monkeypatch, tmp_path):
    _, history = detail_versions
    history["checksum"] = sha256(b"archived original").hexdigest()
    source = tmp_path / "material.pdf"
    source.write_bytes(b"different file")
    monkeypatch.setattr(runtime, "find_first_pdf", lambda _path: source)
    url = "/api/jobs/task?view=summary&analysis_revision=revision-A"
    headers = {"X-Session-Token": "admin"}
    assert client.get(url, headers=headers).status_code == 409
    source.write_bytes(b"archived original")
    assert client.get(url, headers=headers).status_code == 200


def test_ambiguous_source_reference_uses_legacy(detail_versions):
    current, _ = detail_versions
    current["review_report"]["issues"] = []
    current["result"]["ai_findings"] = [{**current["result"]["rule_findings"][0], "source": "ai"}]
    assert review_detail.review_summary(current, {})["review_view"] == "legacy"



@pytest.mark.parametrize("revision", [10, "old.invalid", "x" * 129])
def test_unusable_revision_reference_uses_legacy(client, detail_versions, revision):
    current, _ = detail_versions
    current["analysis_revision"] = revision
    response = client.get("/api/jobs/task?view=summary", headers={"X-Session-Token": "admin"})
    assert response.status_code == 200
    assert response.json()["review_view"] == "legacy"


def test_short_evidence_keeps_its_own_value_and_excerpt(detail_versions):
    current, _ = detail_versions
    issue = current["result"]["rule_findings"][0]
    issue["location"] = {"table_refs": [
        {"page": 24, "current_value": "111.00", "text_snippet": "第一页"},
        {"page": 25, "value": "222.00", "text": "第二页"},
    ]}
    light = review_detail.review_summary(current, {})
    refs = light["result"]["rule_findings"][0]["location"]["table_refs"]
    assert [(r["page"], r.get("current_value") or r.get("value")) for r in refs] == [(24, "111.00"), (25, "222.00")]
    assert refs[0]["text_snippet"] == "第一页"
    assert refs[1]["text"] == "第二页"



def test_legacy_grouped_issues_are_resolved_for_evidence(detail_versions):
    current, _ = detail_versions
    issue = current["review_report"]["issues"][0]
    current["review_report"] = {}
    current["result"] = {"issues": {"error": [issue]}}
    assert review_detail.issue_evidence(current, "same-id")["item"] == issue
    assert review_detail.review_summary(current, {})["review_view"] == "summary"
    issue.pop("id")
    assert review_detail.review_summary(current, {})["review_view"] == "legacy"


def test_large_unfinished_operand_lists_stay_out_of_first_screen(client, detail_versions):
    current, _ = detail_versions
    check = {
        "id": "rule:large",
        "record_type": "unfinished_check",
        "detail": "材料未完成核对。" * 800,
        "root_issue_ids": ["same-id"],
        "cells": [{"page": 8, "bbox": [1, 2, 3, 4]}],
        "missing_operands": [
            {"physical_page": 9, "bbox": [index, 2, index + 1, 4], "raw_value": "内部原文"} for index in range(11000)
        ],
    }
    current["review_report"].update(
        unfinished_checks=[check],
        diagnostics=[check],
        unfinished_check_groups=[{
            "id": "group-1", "title": "核对材料", "page": 8,
            "check_ids": ["rule:large"], "blocking_obligation_ids": ["obligation-1"],
            "related_issue_ids": ["same-id"], "handling_mode": "manual_required",
            "evidence": [{"page": 8, "bbox": [1, 2, 3, 4]}],
            "related_locations": [{"page": 9, "evidence": [{"page": 9, "bbox": [5, 6, 7, 8]}]}],
        }],
    )
    headers = {"X-Session-Token": "admin"}
    compact = client.get("/api/jobs/task?view=summary", headers=headers)
    assert compact.status_code == 200
    assert len(compact.content) < 10_000
    report = compact.json()["review_report"]
    record = report["unfinished_checks"][0]
    assert record["id"] == "rule:large"
    assert record["root_issue_ids"] == ["same-id"]
    assert record["first_cell_page"] == 8
    assert record["summary_evidence"] == [{"page": 8}, {"page": 9}]
    assert "missing_operands" not in record
    assert record["has_more_detail"] is True
    group = report["unfinished_check_groups"][0]
    assert group["blocking_obligation_ids"] == ["obligation-1"]
    assert group["related_issue_ids"] == ["same-id"]
    assert group["evidence"] == [{"page": 8, "bbox": [1, 2, 3, 4]}]
    assert group["related_locations"][0]["evidence"] == [{"page": 9, "bbox": [5, 6, 7, 8]}]

    base = "/api/jobs/task?view=diagnostics&expected_revision=revision-B"
    diagnostics = client.get(base, headers=headers)
    assert len(diagnostics.content) < 8_000
    check_url = base + "&check_id=rule:large"
    response = client.get(check_url, headers=headers)
    assert response.status_code == 200
    assert response.json()["check"]["detail"] == check["detail"]
    assert "missing_operands" not in response.json()["check"]
    assert client.get(check_url).status_code == 401
    assert client.get(check_url, headers={"X-Session-Token": "other"}).status_code == 403
    assert client.get(base + "&check_id=absent", headers=headers).status_code == 404
    assert client.get(check_url.replace("revision-B", "revision-A"), headers=headers).status_code == 409
    assert client.get(check_url + "&cursor=another-list", headers=headers).status_code == 422

    full = client.get("/api/jobs/task?view=full", headers=headers)
    assert len(full.json()["review_report"]["unfinished_checks"][0]["missing_operands"]) == 11000


def test_ungrouped_legacy_checks_keep_all_distinct_original_boxes(detail_versions):
    current, _ = detail_versions
    references = [
        {"page": 8, "bbox": [1, 2, 3, 4]},
        {"page": 8, "bbox": [3, 4, 5, 6]},
        {"page": 9, "bbox": [5, 6, 7, 8]},
    ]
    current["review_report"]["unfinished_checks"] = [{
        "id": "legacy-check", "cells": [references[0]], "missing_operands": references + references,
    }]
    compact = review_detail.review_summary(current, {})["review_report"]["unfinished_checks"][0]
    assert [ref for ref in compact["summary_evidence"] if ref.get("bbox")] == references
