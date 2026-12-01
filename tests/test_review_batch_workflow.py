from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("TESTING", "true")

from api import runtime
from api.main import app
from src.schemas.review_worklist import ReviewWorklistItem
from src.services import issue_workflow_store, org_matcher as org_matcher_module, org_storage as org_storage_module
from src.services import review_batch_query, review_lifecycle_service
from src.services.review_context_query import ReviewAnalysis
from src.services.review_worklist_query import ReviewWorklistFilters, sort_worklist_items
from src.services.user_store import reset_user_store

API_KEY = os.getenv("GOVBUDGET_API_KEY", "change_me_to_a_strong_secret")
ADMIN_PASSWORD = "AdminPass123"


@pytest.fixture
def client(tmp_path, monkeypatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("USER_FILE", str(tmp_path / "users.json"))
    monkeypatch.setenv("DEFAULT_ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setenv("JOB_QUEUE_ENABLED", "false")
    monkeypatch.setenv("AUDIT_LOG_PATH", str(data_dir / "audit.jsonl"))
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(org_storage_module, "DATA_DIR", data_dir)
    monkeypatch.setattr(org_storage_module, "ORG_FILE", data_dir / "organizations.json")
    monkeypatch.setattr(org_storage_module, "LINKS_FILE", data_dir / "job_org_links.json")
    monkeypatch.setattr(org_storage_module, "_storage_instance", None)
    monkeypatch.setattr(org_matcher_module, "_matcher_instance", None)
    reset_user_store()
    with TestClient(app) as test_client:
        yield test_client
    reset_user_store()


def _headers(session_token: str | None = None) -> dict[str, str]:
    headers = {"X-API-Key": API_KEY}
    if session_token:
        headers["X-Session-Token"] = session_token
    return headers


def _login(client: TestClient, username: str, password: str) -> str:
    response = client.post(
        "/api/auth/login",
        headers=_headers(),
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["token"])


def _create_org(name: str) -> str:
    storage = runtime.require_org_storage()
    dept = runtime.Organization(
        id=runtime.Organization.generate_id(f"dept-{name}", "department", None),
        name=f"dept-{name}",
        level="department",
        keywords=[f"dept-{name}"],
    )
    storage.add(dept)
    org = runtime.Organization(
        id=runtime.Organization.generate_id(name, "unit", dept.id),
        name=name,
        level="unit",
        parent_id=dept.id,
        keywords=[name],
    )
    return str(storage.add(org).id)


def _create_job(job_id: str, owner: str, org_id: str, issues: list[dict]) -> None:
    job_dir = runtime.UPLOAD_ROOT / job_id
    job_dir.mkdir(parents=True)
    runtime.write_json_file(
        job_dir / "status.json",
        {
            "job_id": job_id,
            "status": "done",
            "analysis_revision": 1,
            "created_by": owner,
            "organization_id": org_id,
            "organization_name": f"单位-{org_id}",
            "fiscal_year": 2026,
            "report_kind": "budget",
            "original_filename": f"{job_id}.pdf",
            "pages": 18,
            "result": {
                "rule_findings": issues,
                "issues": {"all": issues},
            },
        },
    )
    runtime.require_org_storage().link_job(job_id, org_id, match_type="manual")


def _create_scoped_user(client: TestClient, username: str, org_id: str) -> str:
    admin_token = _login(client, "admin", ADMIN_PASSWORD)
    response = client.post(
        "/api/users",
        headers=_headers(admin_token),
        json={"username": username, "password": "UserPass123", "organization_ids": [org_id]},
    )
    assert response.status_code == 200, response.text
    return _login(client, username, "UserPass123")


def test_findings_without_rule_identity_are_visible_for_individual_review(monkeypatch):
    jobs = [SimpleNamespace(job_id=job_id, slot_id=None, organization_name=job_id,
                            fiscal_year=2024, report_kind="final", filename=f"{job_id}.pdf")
            for job_id in ("m1", "m2")]
    metadata = {
        "source": "ai", "evidence_status": "complete", "severity": "medium",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    rows = {job.job_id: {"ai_findings": [{**metadata, "id": job.job_id, "rule_id": rule_id, "title": title}]}
            for job, rule_id, title in zip(jobs, (None, " unknown "), ("科目名称漏字", "支出金额不符"), strict=True)}
    monkeypatch.setattr(issue_workflow_store, "get_jobs_decision_revisions", lambda _: {})
    monkeypatch.setattr(issue_workflow_store, "get_rule_false_positive_stats", lambda _: {
        "UNKNOWN": {"total_decided": 3},
    })
    for summary_only in (False, True):
        result = review_batch_query.aggregate_finding_groups(
            jobs, rows, accessible_job_ids={"m1", "m2"}, snapshots={}, summary_only=summary_only,
        )
        assert result["total_items"] == 2
        assert result["batchable_item_count"] == result["multi_item_group_count"] == 0
        if not summary_only:
            group, = result["groups"]
            assert {item["title"] for item in group["items"]} == {"科目名称漏字", "支出金额不符"}
            assert group["batch_allowed"] is False
            assert group["history_total"] == 0
    similar = review_batch_query.collect_similar_findings(jobs, rows, rule_id="UNKNOWN")
    assert similar["batch_allowed"] is False
    assert similar["same_material"] == similar["other_materials"] == []


def test_batch_write_rejects_missing_rule_identity_without_losing_individual_action(client: TestClient):
    org = _create_org("unit-without-rule-id")
    _create_job("job-without-rule", "admin", org, [
        {"id": "known", "rule_id": "R003", "title": "缺少变动原因", "severity": "medium", "page": 2},
        {"id": "unknown", "title": "科目名称漏字", "severity": "medium", "page": 3},
    ])
    headers = _headers(_login(client, "admin", ADMIN_PASSWORD))
    for status in ("confirmed", "no_issue"):
        response = client.post("/api/workflow", headers=headers, json={
            "action": "cross_job_batch_update", "status": status, "reason_code": "false_positive",
            "items": [{"job_id": "job-without-rule", "issue_id": issue_id} for issue_id in ("known", "unknown")],
        })
        assert response.status_code == 400, response.text
        assert "batch_rule_id_required" in response.text
        same_job = client.post("/api/workflow", headers=headers, json={
            "action": "batch_update_issues", "status": status, "job_id": "job-without-rule",
            "issue_ids": ["known", "unknown"],
        })
        assert same_job.status_code == 400, same_job.text
        assert "batch_rule_id_required" in same_job.text
    assert issue_workflow_store.get_jobs_decision_revisions(["job-without-rule"]).get("job-without-rule", {}) == {}
    individual = client.post("/api/workflow", headers=headers, json={
        "action": "update_issue", "job_id": "job-without-rule", "issue_id": "unknown", "status": "confirmed",
    })
    assert individual.status_code == 200, individual.text


def test_cross_job_batch_update_and_undo_and_severity_block(client: TestClient):
    org_a = _create_org("unit-batch-a")
    org_b = _create_org("unit-batch-b")
    _create_job(
        "job-b1",
        "admin",
        org_a,
        [
            {"id": "crit-1", "rule_id": "R001", "title": "三公超支", "severity": "critical", "page": 2},
            {"id": "high-1", "rule_id": "R002", "title": "口径不一致", "severity": "high", "page": 4},
            {"id": "med-1", "rule_id": "R003", "title": "缺少变动原因", "severity": "medium", "page": 6},
        ],
    )
    _create_job(
        "job-b2",
        "admin",
        org_b,
        [
            {"id": "med-2", "rule_id": "R003", "title": "缺少变动原因", "severity": "medium", "page": 7},
            {"id": "low-2", "rule_id": "R004", "title": "重复词", "severity": "low", "page": 8},
        ],
    )
    admin_token = _login(client, "admin", ADMIN_PASSWORD)

    # 1. critical and high MUST be rejected with 400
    for issue_id in ("crit-1", "high-1"):
        blocked = client.post(
            "/api/workflow",
            headers=_headers(admin_token),
            json={
                "action": "cross_job_batch_update",
                "status": "no_issue",
                "reason_code": "false_positive",
                "items": [{"job_id": "job-b1", "issue_id": issue_id}],
            },
        )
        assert blocked.status_code == 400
        assert "batch_ignore_high_severity_forbidden" in blocked.text

    # 2. no_issue without reason/note MUST be rejected with 400
    no_reason = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "items": [{"job_id": "job-b1", "issue_id": "med-1"}],
        },
    )
    assert no_reason.status_code == 400

    # 3. Valid cross-job batch ignore on medium issues succeeds across job-b1 and job-b2
    ok = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "reason_code": "false_positive",
            "note": "规则误报：说明已解释",
            "items": [
                {"job_id": "job-b1", "issue_id": "med-1"},
                {"job_id": "job-b2", "issue_id": "med-2"},
            ],
        },
    )
    assert ok.status_code == 200, ok.text
    payload = ok.json()
    batch_id = payload["batch_id"]
    assert batch_id
    assert payload["updated_count"] == 2
    assert set(payload["affected_jobs"]) == {"job-b1", "job-b2"}

    admin_user = {"username": "admin", "is_admin": True}
    state1 = issue_workflow_store.get_visible_state(admin_user, job_id="job-b1")
    state2 = issue_workflow_store.get_visible_state(admin_user, job_id="job-b2")
    assert state1["issues"]["job-b1::med-1"]["status"] == "no_issue"
    assert state1["issues"]["job-b1::med-1"]["reason_code"] == "false_positive"
    assert state1["issues"]["job-b1::med-1"]["batch_id"] == batch_id
    assert state2["issues"]["job-b2::med-2"]["status"] == "no_issue"

    # Rule false positive stats reflect the batch update
    fp_stats = issue_workflow_store.get_rule_false_positive_stats({"job-b1", "job-b2"})
    assert fp_stats["R003"]["false_positive_count"] == 2
    assert fp_stats["R003"]["reason_counts"]["false_positive"] == 2

    # 4. undo_batch restores both issues back to pending
    undone = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={"action": "undo_batch", "batch_id": batch_id},
    )
    assert undone.status_code == 200, undone.text
    undo_payload = undone.json()
    assert undo_payload["restored_count"] == 2
    restored1 = issue_workflow_store.get_visible_state(admin_user, job_id="job-b1")["issues"]["job-b1::med-1"]
    restored2 = issue_workflow_store.get_visible_state(admin_user, job_id="job-b2")["issues"]["job-b2::med-2"]
    assert restored1["status"] == "pending"
    assert restored1["batch_id"] is None
    assert restored2["status"] == "pending"
    assert restored2["batch_id"] is None


def test_cross_job_batch_enforces_rbac_fingerprint_and_lock(client: TestClient):
    org_a = _create_org("unit-rbac-a")
    org_b = _create_org("unit-rbac-b")
    _create_job("job-ra", "seed", org_a, [{"id": "med-a", "rule_id": "R003", "title": "一般", "severity": "medium", "page": 1}])
    _create_job("job-rb", "seed", org_b, [{"id": "med-b", "rule_id": "R003", "title": "一般", "severity": "medium", "page": 1}])
    scoped_token = _create_scoped_user(client, "scoped_a", org_a)
    admin_token = _login(client, "admin", ADMIN_PASSWORD)

    # Scoped user cannot include job-rb
    denied = client.post(
        "/api/workflow",
        headers=_headers(scoped_token),
        json={
            "action": "cross_job_batch_update",
            "status": "confirmed",
            "items": [
                {"job_id": "job-ra", "issue_id": "med-a"},
                {"job_id": "job-rb", "issue_id": "med-b"},
            ],
        },
    )
    admin_user = {"username": "admin", "is_admin": True}
    assert denied.status_code == 403
    assert issue_workflow_store.get_visible_state(admin_user, job_id="job-ra")["issues"] == {}

    # Mismatched fingerprint aborts whole batch (all-or-nothing 409)
    stale_fp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "confirmed",
            "items": [
                {"job_id": "job-ra", "issue_id": "med-a"},
                {"job_id": "job-rb", "issue_id": "med-b", "fingerprint": "wrong-fp"},
            ],
        },
    )
    assert stale_fp.status_code == 409
    assert issue_workflow_store.get_visible_state(admin_user, job_id="job-ra")["issues"] == {}

    # Lock job-ra via set_review_lock -> batch update touching job-ra gets 409
    issue_workflow_store.set_review_lock(
        "job-ra",
        slot_id="slot-ra",
        review_session_id="sess-ra",
        analysis_basis_token="job-ra:1",
        completed_by="admin",
    )
    locked_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "confirmed",
            "items": [{"job_id": "job-ra", "issue_id": "med-a"}],
        },
    )
    assert locked_resp.status_code == 409


def _formal_meta() -> dict:
    return {
        "evidence_status": "complete",
        "evidence_verification": {
            "status": "verified",
            "source_identity_complete": True,
        },
    }


def test_worklist_summary_severity_counts_and_sort(monkeypatch):
    monkeypatch.setattr(
        review_lifecycle_service,
        "_issue_decision_snapshot",
        lambda _: {"decisions": {"i-low": "no_issue"}, "ignored_issue_ids": []},
    )
    analysis = ReviewAnalysis(
        job_uuid="job-sum",
        analysis_revision=1,
        document_version_id=1,
        completed=True,
        result_row={
            "metadata": {"pages": 24},
            "rule_findings": [
                {"id": "i-crit", "title": "严重", "severity": "critical", "page": 2, **_formal_meta()},
                {"id": "i-med", "title": "一般", "severity": "medium", "page": 5, **_formal_meta()},
                {"id": "i-low", "title": "轻微", "severity": "low", "page": 7, **_formal_meta()},
            ],
            "ai_findings": [],
            "merged_result": {},
        },
        result_meta={"pages": 24},
        structured_ingest={},
    )
    summary = review_lifecycle_service.build_worklist_review_summary({"slot_id": "slot-1"}, analysis, [], [])
    assert summary["total_findings"] == 3
    assert summary["decided_findings"] == 1
    assert summary["pending_findings"] == 2
    assert summary["pending_by_severity"] == {"critical": 1, "medium": 1}
    assert summary["pages"] == 24

    now = datetime(2026, 11, 1, tzinfo=timezone.utc).isoformat()
    item_low = ReviewWorklistItem(
        item_id="1",
        slot_id="s1",
        job_id="j1",
        report_kind="budget",
        review_status="pending",
        pending_findings=5,
        pending_by_severity={"low": 5},
        updated_at=now,
    )
    item_crit = ReviewWorklistItem(
        item_id="2",
        slot_id="s2",
        job_id="j2",
        report_kind="budget",
        review_status="pending",
        pending_findings=1,
        pending_by_severity={"critical": 1},
        updated_at=now,
    )
    ordered = sort_worklist_items([item_low, item_crit], "severity")
    assert [item.job_id for item in ordered] == ["j2", "j1"]


@pytest.mark.asyncio
async def test_query_finding_groups_and_similar_findings(monkeypatch):
    items = [
        ReviewWorklistItem(
            item_id="slot-1",
            slot_id="slot-1",
            job_id="job-1",
            organization_name="单位甲",
            fiscal_year=2026,
            report_kind="budget",
            filename="a.pdf",
            review_status="pending",
            pending_findings=2,
        ),
        ReviewWorklistItem(
            item_id="slot-2",
            slot_id="slot-2",
            job_id="job-2",
            organization_name="单位乙",
            fiscal_year=2026,
            report_kind="budget",
            filename="b.pdf",
            review_status="pending",
            pending_findings=1,
        ),
    ]

    async def fake_load_active(*args, **kwargs):
        return items, {
            "job-1": {
                "rule_findings": [
                    {"id": "j1-m1", "rule_id": "R003", "title": "变动未说明", "severity": "medium", "page": 5, "snippet": "比上年增长 10%", **_formal_meta()},
                    {"id": "j1-c1", "rule_id": "R001", "title": "三公超支", "severity": "critical", "page": 3, **_formal_meta()},
                ]
            },
            "job-2": {
                "rule_findings": [
                    {"id": "j2-m1", "rule_id": "R003", "title": "变动未说明", "severity": "medium", "page": 6, "snippet": "比上年下降 5%", **_formal_meta()},
                ]
            },
        }

    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", fake_load_active)
    monkeypatch.setattr(review_lifecycle_service, "load_worklist_problem_snapshots", lambda job_ids: {})
    monkeypatch.setattr(issue_workflow_store, "get_rule_false_positive_stats", lambda *a, **k: {})

    grouped = await review_batch_query.query_finding_groups(
        conn=None,
        jobs=[],
        visible_org_ids=None,
        job_accessible=lambda _: True,
        viewer="admin",
    )
    assert grouped["total_groups"] == 2
    assert grouped["batchable_item_count"] == 2
    by_rule = {g["rule_id"]: g for g in grouped["groups"]}
    assert by_rule["R003"]["batch_allowed"] is True
    assert by_rule["R003"]["material_count"] == 2
    assert by_rule["R001"]["batch_allowed"] is False

    similar_med = await review_batch_query.query_similar_findings(
        conn=None,
        rule_id="R003",
        exclude_job_id="job-1",
        exclude_issue_id="j1-m1",
        jobs=[],
        visible_org_ids=None,
        job_accessible=lambda _: True,
        viewer="admin",
    )
    assert similar_med["batch_allowed"] is True
    assert len(similar_med["other_materials"]) == 1
    assert similar_med["other_materials"][0]["job_id"] == "job-2"

    similar_crit = await review_batch_query.query_similar_findings(
        conn=None,
        rule_id="R001",
        exclude_job_id=None,
        exclude_issue_id=None,
        jobs=[],
        visible_org_ids=None,
        job_accessible=lambda _: True,
        viewer="admin",
    )
    assert similar_crit["batch_allowed"] is False
    assert similar_crit["other_materials"] == []


@pytest.mark.asyncio
async def test_query_similar_findings_skips_disk_status_when_db_result_present(monkeypatch):
    items = [
        ReviewWorklistItem(
            item_id="slot-db-1",
            slot_id="slot-db-1",
            job_id="job-db-1",
            organization_name="单位丙",
            fiscal_year=2026,
            report_kind="final",
            filename="c.pdf",
            review_status="pending",
            pending_findings=1,
        ),
    ]

    async def fake_load_active(*args, **kwargs):
        return items, {
            "job-db-1": {
                "rule_findings": [
                    {"id": "db-m1", "rule_id": "CMM-010", "title": "小数位不统一", "severity": "medium", "page": 31, **_formal_meta()},
                ]
            },
        }

    def fail_disk_read(job_id: str):
        raise AssertionError(f"should not read status.json from disk for {job_id}")

    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", fake_load_active)
    monkeypatch.setattr(review_batch_query, "_load_job_payload_best_effort", fail_disk_read)
    monkeypatch.setattr(review_lifecycle_service, "load_worklist_problem_snapshots", lambda job_ids: {})

    result = await review_batch_query.query_similar_findings(
        conn=None,
        rule_id="CMM-010",
        exclude_job_id="job-other",
        exclude_issue_id="other-1",
        jobs=[],
        visible_org_ids=None,
        job_accessible=lambda _: True,
        viewer="admin",
    )
    assert result["batch_allowed"] is True
    assert len(result["other_materials"]) == 1
    assert result["other_materials"][0]["issue_id"] == "db-m1"


@pytest.mark.asyncio
async def test_load_similar_findings_rows_filters_sql_and_caps_other_items(monkeypatch):
    items = [
        ReviewWorklistItem(
            item_id="slot-curr",
            slot_id="slot-curr",
            job_id="job-curr",
            organization_name="当前单位",
            fiscal_year=2026,
            report_kind="final",
            filename="curr.pdf",
            review_status="pending",
            pending_findings=2,
        ),
        ReviewWorklistItem(
            item_id="slot-other-1",
            slot_id="slot-other-1",
            job_id="job-other-1",
            organization_name="单位A",
            fiscal_year=2026,
            report_kind="final",
            filename="a.pdf",
            review_status="pending",
            pending_findings=1,
        ),
        ReviewWorklistItem(
            item_id="slot-other-2",
            slot_id="slot-other-2",
            job_id="job-other-2",
            organization_name="单位B",
            fiscal_year=2026,
            report_kind="final",
            filename="b.pdf",
            review_status="pending",
            pending_findings=1,
        ),
    ]

    async def fake_worklist(*args, **kwargs):
        from src.schemas.review_worklist import ReviewWorklistData
        return ReviewWorklistData(viewer="admin", items=items, total=len(items), pending_total=len(items))

    monkeypatch.setattr(review_batch_query, "load_review_worklist", fake_worklist)
    monkeypatch.setattr(review_lifecycle_service, "load_worklist_problem_snapshots", lambda job_ids: {})

    captured = {}

    class FakeConn:
        async def fetch(self, sql, *args):
            captured["sql"] = sql
            captured["args"] = args
            return [
                {
                    "job_uuid": "job-other-1",
                    "ai_findings": None,
                    "rule_findings": [{"id": "o1", "rule_id": "CMM-010", "title": "小数位", "severity": "medium", "page": 3, **_formal_meta()}],
                    "merged_result": None,
                },
                {
                    "job_uuid": "job-other-2",
                    "ai_findings": None,
                    "rule_findings": [{"id": "o2", "rule_id": "CMM-010", "title": "小数位", "severity": "medium", "page": 4, **_formal_meta()}],
                    "merged_result": None,
                },
            ]

    active_items, results_by_job = await review_batch_query.load_similar_findings_rows(
        FakeConn(),
        jobs=[],
        visible_org_ids=None,
        job_accessible=lambda _: True,
        viewer="admin",
        rule_id="CMM-010",
        exclude_job_id="job-curr",
        max_other_materials=50,
    )
    assert "LIMIT $4" in captured["sql"]
    assert captured["args"][1] == "CMM-010"
    assert captured["args"][2] == "job-curr"
    assert captured["args"][3] == 51
    assert [i.job_id for i in active_items] == ["job-other-1", "job-other-2"]
    assert results_by_job["job-other-1"]["ai_findings"] == []

    collected = review_batch_query.collect_similar_findings(
        active_items,
        results_by_job,
        rule_id="CMM-010",
        exclude_job_id="job-curr",
        exclude_issue_id="curr-1",
        max_other_items=1,
    )
    assert len(collected["other_materials"]) == 1


def test_cross_job_batch_other_requires_non_empty_detail(client: TestClient):
    org_a = _create_org("unit-other-note")
    _create_job(
        "job-other",
        "admin",
        org_a,
        [{"id": "low-1", "rule_id": "R009", "title": "重复词", "severity": "low", "page": 2}],
    )
    admin_token = _login(client, "admin", ADMIN_PASSWORD)

    for bare_note in ("", "其他", "忽略理由：其他"):
        rejected = client.post(
            "/api/workflow",
            headers=_headers(admin_token),
            json={
                "action": "cross_job_batch_update",
                "status": "no_issue",
                "reason_code": "other",
                "note": bare_note,
                "items": [{"job_id": "job-other", "issue_id": "low-1"}],
            },
        )
        assert rejected.status_code == 400

    accepted = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "reason_code": "other",
            "note": "忽略理由：其他\n说明：已电话核实单位确认无误",
            "items": [{"job_id": "job-other", "issue_id": "low-1"}],
        },
    )
    assert accepted.status_code == 200


@pytest.mark.asyncio
async def test_manual_review_kind_bucketing_and_slot_preview_pages(monkeypatch):
    finding = {
        "id": "mr-1",
        "rule_id": "OCR",
        "title": "跨页表格合计识别不稳定",
        "severity": "low",
        "review_kind": "manual_review",
        "page": 11,
        **_formal_meta(),
    }
    slot_row = {
        "slot_id": "slot-mr",
        "subject_org_name": "区财政局",
        "fiscal_year": 2026,
        "report_kind": "budget",
        "original_filename": "czj.pdf",
        "metadata": {"pages": 24},
        "current_document_version_id": 101,
    }
    analysis = ReviewAnalysis(
        document_version_id=101,
        job_uuid="job-mr",
        analysis_revision=1,
        status="done",
        completed=True,
        result_row={"rule_findings": [finding]},
    )

    monkeypatch.setattr(review_lifecycle_service, "_load_problem_set", lambda state, decision_snapshot=None: _setattr_problems(state, analysis))
    monkeypatch.setattr(review_lifecycle_service, "_load_coverage", lambda state: None)

    summary = review_lifecycle_service.build_worklist_review_summary(
        slot_row=slot_row,
        analysis=analysis,
        history=[],
        decisions=[],
        problem_snapshot={},
    )
    assert summary["pending_by_severity"] == {"manual_review": 1}

    async def fake_load_slot(conn, slot_id):
        return slot_row

    async def fake_resolve_analysis(conn, row):
        return analysis

    monkeypatch.setattr(review_batch_query.review_context_query, "load_slot_row_for_review", fake_load_slot)
    monkeypatch.setattr(review_batch_query.review_context_query, "resolve_current_analysis", fake_resolve_analysis)
    monkeypatch.setattr(review_batch_query, "_load_job_payload_best_effort", lambda jid: {})
    monkeypatch.setattr(review_batch_query.issue_workflow_store, "get_job_problem_snapshot", lambda jid: {})

    preview = await review_batch_query.query_slot_preview(conn=None, slot_id="slot-mr")
    assert preview["pages"] == 24
    assert preview["problem_pages"] == [11]
    assert preview["pending_by_severity"] == {"manual_review": 1}
    assert preview["items"][0]["severity"] == "manual_review"


def test_zero_visible_jobs_user_cannot_read_global_false_positive_stats(client: TestClient, monkeypatch):
    from api.routes import reviews as reviews_route

    org_other = _create_org("unit-fp-other")
    org_empty = _create_org("unit-fp-empty")
    _create_job(
        "job-fp-secret",
        "admin",
        org_other,
        [
            {"id": "med-sec-1", "rule_id": "R-SEC-01", "title": "他单位规则", "severity": "medium", "page": 1},
            {"id": "low-sec-2", "rule_id": "R-SEC-02", "title": "他单位规则2", "severity": "low", "page": 2},
        ],
    )
    admin_token = _login(client, "admin", ADMIN_PASSWORD)
    wf = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "reason_code": "false_positive",
            "note": "其他单位误报记录",
            "items": [
                {"job_id": "job-fp-secret", "issue_id": "med-sec-1"},
                {"job_id": "job-fp-secret", "issue_id": "low-sec-2"},
            ],
        },
    )
    assert wf.status_code == 200, wf.text

    # Admin sees global stats for the accessible job
    admin_stats = client.get("/api/reviews/false-positive-stats", headers=_headers(admin_token))
    assert admin_stats.status_code == 200
    assert admin_stats.json()["data"]["total_rules"] == 2

    # User bound to an org with zero jobs MUST NOT see other orgs' false positive stats
    empty_token = _create_scoped_user(client, "user_empty_org", org_empty)
    empty_stats = client.get("/api/reviews/false-positive-stats", headers=_headers(empty_token))
    assert empty_stats.status_code == 200
    assert empty_stats.json()["data"] == {"items": [], "total_rules": 0}

    # Same zero-visible-jobs protection on /api/reviews/finding-groups
    seen_accessible_ids: list[object] = []
    orig_aggregate = review_batch_query.aggregate_finding_groups

    def _spy_aggregate(active_items, results_by_job, *, accessible_job_ids):
        seen_accessible_ids.append(accessible_job_ids)
        return orig_aggregate(active_items, results_by_job, accessible_job_ids=accessible_job_ids)

    async def _fake_load_non_completed(*args, **kwargs):
        return [], {}

    async def _fake_open():
        return object()

    async def _fake_close(_conn):
        return None

    monkeypatch.setattr(reviews_route, "_open_connection", _fake_open)
    monkeypatch.setattr(reviews_route, "_close_connection", _fake_close)
    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", _fake_load_non_completed)
    monkeypatch.setattr(review_batch_query, "aggregate_finding_groups", _spy_aggregate)

    empty_groups = client.get("/api/reviews/finding-groups", headers=_headers(empty_token))
    assert empty_groups.status_code == 200, empty_groups.text
    assert empty_groups.json()["data"]["groups"] == []
    assert empty_groups.json()["data"]["total_groups"] == 0
    assert seen_accessible_ids == [set()]


def _setattr_problems(state, analysis):
    from src.services.review_problem_set import collect_review_problems

    state.problems = collect_review_problems(
        job_uuid=analysis.job_uuid,
        rule_findings=analysis.result_row["rule_findings"],
    )


def test_review_slot_preview_api_returns_review_status_for_lifecycle_states(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from api.routes import reviews as reviews_route

    org_id = _create_org("unit-preview-status")
    job_id = "job-preview-status"
    _create_job(
        job_id,
        "admin",
        org_id,
        [{"id": "iss-prev-1", "rule_id": "R003", "title": "变动未说明", "severity": "medium", "page": 3, **_formal_meta()}],
    )
    admin_token = _login(client, "admin", ADMIN_PASSWORD)

    slot_row = {
        "slot_id": "slot-prev-1",
        "id": "slot-prev-1",
        "current_document_version_id": 101,
        "subject_org_id": org_id,
        "subject_org_name": "区示例单位",
        "subject_kind": "unit",
        "material_scope": "unit_self",
        "fiscal_year": 2026,
        "report_kind": "budget",
        "original_filename": "preview.pdf",
        "mapping_key": None,
        "applicability_status": "applicable",
        "caliber_conflict_candidate": False,
        "status": "review_required",
        "status_reason": "findings_pending",
        "due_at": None,
        "metadata": {"pages": 12},
    }

    state_holder: dict = {
        "analysis": ReviewAnalysis(
            document_version_id=101,
            job_uuid=job_id,
            analysis_revision=2,
            status="done",
            completed=True,
            result_row={"metadata": {"pages": 12}, "rule_findings": []},
        ),
        "active": None,
        "history": [],
    }

    class FakePreviewConn:
        async def fetchrow(self, sql, *args):
            sql_text = str(sql)
            if "FROM material_slots" in sql_text:
                return slot_row
            if "FROM review_sessions" in sql_text and "status = 'in_progress'" in sql_text:
                return state_holder["active"]
            return None

        async def fetch(self, sql, *args):
            sql_text = str(sql)
            if "FROM material_slots" in sql_text:
                return [slot_row]
            if "FROM review_sessions" in sql_text:
                if "status <> 'in_progress'" in sql_text:
                    return [s for s in state_holder["history"] if s.get("status") != "in_progress"]
                return list(state_holder["history"])
            return []

    async def fake_open():
        return FakePreviewConn()

    async def fake_close(conn):
        return None

    async def fake_resolve_analysis(conn, row):
        return state_holder["analysis"]

    monkeypatch.setattr(reviews_route, "_open_connection", fake_open)
    monkeypatch.setattr(reviews_route, "_close_connection", fake_close)
    monkeypatch.setattr(review_batch_query.review_context_query, "resolve_current_analysis", fake_resolve_analysis)
    monkeypatch.setattr(review_batch_query, "_load_job_payload_best_effort", lambda jid: {})
    monkeypatch.setattr(review_batch_query.issue_workflow_store, "get_job_problem_snapshot", lambda jid: {})

    # 1. pending (no sessions yet)
    resp = client.get("/api/reviews/slot-prev-1/preview", headers=_headers(admin_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["review_status"] == "pending"

    # 2. in_progress (active matching session)
    state_holder["active"] = {
        "review_session_id": "sess-active-1",
        "slot_id": "slot-prev-1",
        "document_version_id": 101,
        "analysis_job_uuid": job_id,
        "analysis_basis_token": f"{job_id}:2",
        "status": "in_progress",
        "started_by": "admin",
        "review_result": {},
    }
    resp = client.get("/api/reviews/slot-prev-1/preview", headers=_headers(admin_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["review_status"] == "in_progress"

    # 3. completed (completed matching session)
    state_holder["active"] = None
    state_holder["history"] = [
        {
            "review_session_id": "sess-done-1",
            "slot_id": "slot-prev-1",
            "document_version_id": 101,
            "analysis_job_uuid": job_id,
            "analysis_basis_token": f"{job_id}:2",
            "status": "completed",
            "completed_by": "admin",
            "review_result": {},
        }
    ]
    resp = client.get("/api/reviews/slot-prev-1/preview", headers=_headers(admin_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["review_status"] == "completed"

    # 4. invalidated (stale/invalidated history only)
    state_holder["history"] = [
        {
            "review_session_id": "sess-old-1",
            "slot_id": "slot-prev-1",
            "document_version_id": 101,
            "analysis_job_uuid": job_id,
            "analysis_basis_token": f"{job_id}:1",
            "status": "invalidated",
            "review_result": {},
        }
    ]
    resp = client.get("/api/reviews/slot-prev-1/preview", headers=_headers(admin_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["review_status"] == "invalidated"

    # 5. waiting_analysis (pre-analysis / incomplete analysis branch)
    state_holder["analysis"] = ReviewAnalysis(
        document_version_id=101,
        job_uuid=job_id,
        analysis_revision=3,
        status="processing",
        completed=False,
        result_row=None,
    )
    resp = client.get("/api/reviews/slot-prev-1/preview", headers=_headers(admin_token))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["review_status"] == "waiting_analysis"
    assert data["items"] == []


def test_cross_job_batch_rejects_already_decided_or_stale_decision_revision(client: TestClient):
    org_a = _create_org("unit-conc-a")
    org_b = _create_org("unit-conc-b")
    issue_1 = {"id": "med-1", "rule_id": "R003", "title": "变动未说明", "severity": "medium", "page": 2}
    issue_2 = {"id": "med-2", "rule_id": "R003", "title": "变动未说明", "severity": "medium", "page": 3}
    _create_job("job-conc-1", "admin", org_a, [issue_1])
    _create_job("job-conc-2", "admin", org_b, [issue_2])
    admin_token = _login(client, "admin", ADMIN_PASSWORD)
    admin_user = {"username": "admin", "is_admin": True}

    # Reviewer A confirms med-1 individually
    confirm_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "update_issue",
            "job_id": "job-conc-1",
            "issue_id": "med-1",
            "status": "confirmed",
            "note": "人工确认真实问题",
        },
    )
    assert confirm_resp.status_code == 200, confirm_resp.text

    # Reviewer B submits batch ignore from stale pending list with matching fingerprint
    fp_1 = issue_workflow_store.issue_identity_fingerprint(issue_1)
    fp_2 = issue_workflow_store.issue_identity_fingerprint(issue_2)
    conflict_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "reason_code": "false_positive",
            "note": "规则误报：批量忽略",
            "items": [
                {"job_id": "job-conc-1", "issue_id": "med-1", "fingerprint": fp_1},
                {"job_id": "job-conc-2", "issue_id": "med-2", "fingerprint": fp_2},
            ],
        },
    )
    assert conflict_resp.status_code == 409, conflict_resp.text
    assert conflict_resp.json()["detail"]["error"] == "issue_already_decided"

    # All-or-nothing: med-1 stays confirmed, med-2 stays untouched
    state_1 = issue_workflow_store.get_visible_state(admin_user, job_id="job-conc-1")
    state_2 = issue_workflow_store.get_visible_state(admin_user, job_id="job-conc-2")
    assert state_1["issues"]["job-conc-1::med-1"]["status"] == "confirmed"
    assert state_2["issues"] == {}

    # Explicit stale expected_decision_revision also yields 409 even if reset to pending
    reset_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={"action": "update_issue", "job_id": "job-conc-1", "issue_id": "med-1", "status": "pending"},
    )
    assert reset_resp.status_code == 200
    stale_rev_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "confirmed",
            "items": [
                {"job_id": "job-conc-1", "issue_id": "med-1", "expected_decision_revision": 1},
            ],
        },
    )
    assert stale_rev_resp.status_code == 409
    assert stale_rev_resp.json()["detail"]["error"] == "issue_decision_conflict"


def test_undo_batch_skips_reanalyzed_or_missing_issue(client: TestClient):
    org_a = _create_org("unit-undo-a")
    org_b = _create_org("unit-undo-b")
    org_c = _create_org("unit-undo-c")
    _create_job(
        "job-undo-reanalyzed",
        "admin",
        org_a,
        [{"id": "med-1", "rule_id": "R003", "title": "旧版A问题", "severity": "medium", "page": 2}],
    )
    _create_job(
        "job-undo-removed",
        "admin",
        org_b,
        [{"id": "med-rm", "rule_id": "R003", "title": "将被移除的问题", "severity": "medium", "page": 3}],
    )
    _create_job(
        "job-undo-stable",
        "admin",
        org_c,
        [{"id": "med-ok", "rule_id": "R003", "title": "未重分析的问题", "severity": "medium", "page": 4}],
    )
    admin_token = _login(client, "admin", ADMIN_PASSWORD)
    admin_user = {"username": "admin", "is_admin": True}

    batch_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "confirmed",
            "note": "A版批量确认",
            "items": [
                {"job_id": "job-undo-reanalyzed", "issue_id": "med-1"},
                {"job_id": "job-undo-removed", "issue_id": "med-rm"},
                {"job_id": "job-undo-stable", "issue_id": "med-ok"},
            ],
        },
    )
    assert batch_resp.status_code == 200, batch_resp.text
    batch_id = batch_resp.json()["batch_id"]

    # Reanalyze job-undo-reanalyzed to rev-2 with same ID "med-1" but different issue
    reanalyzed_status_path = runtime.UPLOAD_ROOT / "job-undo-reanalyzed" / "status.json"
    reanalyzed_payload = runtime.read_json_file(reanalyzed_status_path)
    reanalyzed_payload["analysis_revision"] = 2
    new_issue = {"id": "med-1", "rule_id": "R099", "title": "新版B完全不同的问题", "severity": "medium", "page": 9}
    reanalyzed_payload["result"] = {"rule_findings": [new_issue], "issues": {"all": [new_issue]}}
    runtime.write_json_file(reanalyzed_status_path, reanalyzed_payload)

    # Reanalyze job-undo-removed to rev-2 with med-rm gone
    removed_status_path = runtime.UPLOAD_ROOT / "job-undo-removed" / "status.json"
    removed_payload = runtime.read_json_file(removed_status_path)
    removed_payload["analysis_revision"] = 2
    removed_payload["result"] = {"rule_findings": [], "issues": {"all": []}}
    runtime.write_json_file(removed_status_path, removed_payload)

    undo_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={"action": "undo_batch", "batch_id": batch_id},
    )
    assert undo_resp.status_code == 200, undo_resp.text
    undo_body = undo_resp.json()
    assert undo_body["restored_count"] == 1
    assert undo_body["skipped_count"] == 2
    assert undo_body["affected_jobs"] == ["job-undo-stable"]

    # job-undo-stable was restored to pending; rev-2 of job-undo-reanalyzed has no cross-version write
    stable_state = issue_workflow_store.get_visible_state(admin_user, job_id="job-undo-stable")
    assert stable_state["issues"]["job-undo-stable::med-ok"]["status"] == "pending"
    projected_rev2 = issue_workflow_store.project_job_issue_decisions(
        "job-undo-reanalyzed", runtime.get_job_status_payload("job-undo-reanalyzed", apply_issue_filters=False)
    )
    assert projected_rev2 == []


def test_finding_groups_exposes_needs_review_decision_revision_and_batch_succeeds_with_conflict_guard(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """[P2-E] 批量列表列出的 needs_review 问题须返回 decision_revision，携带匹配版本提交成功，并发改决后返回 409。"""
    from api.routes import reviews as reviews_route

    org_a = _create_org("unit-nr-a")
    org_b = _create_org("unit-nr-b")
    issue_a = {"id": "nr-1", "rule_id": "R003", "title": "变动原因待核", "severity": "medium", "page": 2, **_formal_meta()}
    issue_b = {"id": "nr-2", "rule_id": "R003", "title": "变动原因待核", "severity": "medium", "page": 4, **_formal_meta()}
    _create_job("job-nr-a", "admin", org_a, [issue_a])
    _create_job("job-nr-b", "admin", org_b, [issue_b])
    admin_token = _login(client, "admin", ADMIN_PASSWORD)

    items = [
        ReviewWorklistItem(
            item_id="slot-nr-a",
            slot_id="slot-nr-a",
            job_id="job-nr-a",
            organization_id=org_a,
            organization_name="unit-nr-a",
            fiscal_year=2026,
            report_kind="budget",
            filename="a.pdf",
            review_status="pending",
            pending_findings=1,
        ),
        ReviewWorklistItem(
            item_id="slot-nr-b",
            slot_id="slot-nr-b",
            job_id="job-nr-b",
            organization_id=org_b,
            organization_name="unit-nr-b",
            fiscal_year=2026,
            report_kind="budget",
            filename="b.pdf",
            review_status="pending",
            pending_findings=1,
        ),
    ]
    results_by_job = {
        "job-nr-a": {"rule_findings": [issue_a]},
        "job-nr-b": {"rule_findings": [issue_b]},
    }

    async def _fake_open():
        return object()

    async def _fake_close(_conn):
        return None

    async def _fake_load_non_completed(*args, **kwargs):
        return items, results_by_job

    monkeypatch.setattr(reviews_route, "_open_connection", _fake_open)
    monkeypatch.setattr(reviews_route, "_close_connection", _fake_close)
    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", _fake_load_non_completed)

    # 将 nr-1 标为 needs_review（rev=1），nr-2 保持 pending（rev=0）
    mark_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={"action": "update_issue", "job_id": "job-nr-a", "issue_id": "nr-1", "status": "needs_review", "note": "待与业务科室确认"},
    )
    assert mark_resp.status_code == 200, mark_resp.text

    grp_resp = client.get("/api/reviews/finding-groups", headers=_headers(admin_token))
    assert grp_resp.status_code == 200, grp_resp.text
    groups = grp_resp.json()["data"]["groups"]
    r3_group = next(g for g in groups if g["rule_id"] == "R003")
    by_pair = {(it["job_id"], it["issue_id"]): it for it in r3_group["items"]}
    assert ("job-nr-a", "nr-1") in by_pair
    assert by_pair[("job-nr-a", "nr-1")]["current_status"] == "needs_review"
    assert by_pair[("job-nr-a", "nr-1")]["decision_revision"] == 1
    assert by_pair[("job-nr-b", "nr-2")]["current_status"] == "pending"
    assert by_pair[("job-nr-b", "nr-2")]["decision_revision"] == 0

    # 1. 不带 expected_decision_revision 的旧客户端提交 needs_review 仍被 409 拒绝
    legacy_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "reason_code": "false_positive",
            "note": "规则误报：无版本",
            "items": [{"job_id": "job-nr-a", "issue_id": "nr-1", "fingerprint": by_pair[("job-nr-a", "nr-1")]["fingerprint"]}],
        },
    )
    assert legacy_resp.status_code == 409

    # 2. 并发改判：若期间他人已把 nr-1 改为 confirmed（rev=2），即使带旧 rev=1 也必须返回 409 不覆盖
    confirm_nr = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={"action": "update_issue", "job_id": "job-nr-a", "issue_id": "nr-1", "status": "confirmed"},
    )
    assert confirm_nr.status_code == 200
    stale_batch = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "reason_code": "false_positive",
            "note": "规则误报：并发冲突",
            "items": [
                {
                    "job_id": "job-nr-a",
                    "issue_id": "nr-1",
                    "fingerprint": by_pair[("job-nr-a", "nr-1")]["fingerprint"],
                    "expected_decision_revision": 1,
                }
            ],
        },
    )
    assert stale_batch.status_code == 409
    assert stale_batch.json()["detail"]["error"] == "issue_already_decided"

    # 3. 正常场景：对另一组 needs_review 问题携带匹配 expected_decision_revision 批量忽略成功
    mark_b = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={"action": "update_issue", "job_id": "job-nr-b", "issue_id": "nr-2", "status": "needs_review"},
    )
    assert mark_b.status_code == 200
    grp_resp2 = client.get("/api/reviews/finding-groups", headers=_headers(admin_token))
    item_b = next(
        it
        for g in grp_resp2.json()["data"]["groups"]
        for it in g["items"]
        if it["job_id"] == "job-nr-b"
    )
    assert item_b["decision_revision"] == 1
    ok_batch = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "cross_job_batch_update",
            "status": "no_issue",
            "reason_code": "false_positive",
            "note": "规则误报：核实无误",
            "items": [
                {
                    "job_id": item_b["job_id"],
                    "issue_id": item_b["issue_id"],
                    "fingerprint": item_b["fingerprint"],
                    "expected_decision_revision": item_b["decision_revision"],
                }
            ],
        },
    )
    assert ok_batch.status_code == 200, ok_batch.text
    assert ok_batch.json()["updated_count"] == 1


def test_finding_groups_summary_only_returns_badge_counts_without_items_or_fp_stats(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """[P2-F] summary_only=true 仅返回徽标所需轻量计数，不返回全部问题明细也不查询误报统计。"""
    from api.routes import reviews as reviews_route

    org_a = _create_org("unit-sum-a")
    org_b = _create_org("unit-sum-b")
    issues_a = [
        {"id": "s-1", "rule_id": "R003", "title": "同类规则1", "severity": "medium", "page": 2, **_formal_meta()},
        {"id": "s-solo", "rule_id": "R004", "title": "单条规则", "severity": "low", "page": 3, **_formal_meta()},
    ]
    issues_b = [
        {"id": "s-2", "rule_id": "R003", "title": "同类规则2", "severity": "medium", "page": 5, **_formal_meta()},
    ]
    _create_job("job-sum-a", "admin", org_a, issues_a)
    _create_job("job-sum-b", "admin", org_b, issues_b)
    admin_token = _login(client, "admin", ADMIN_PASSWORD)

    items = [
        ReviewWorklistItem(
            item_id="slot-sum-a",
            slot_id="slot-sum-a",
            job_id="job-sum-a",
            organization_id=org_a,
            organization_name="unit-sum-a",
            fiscal_year=2026,
            report_kind="budget",
            filename="sum-a.pdf",
            review_status="pending",
            pending_findings=2,
        ),
        ReviewWorklistItem(
            item_id="slot-sum-b",
            slot_id="slot-sum-b",
            job_id="job-sum-b",
            organization_id=org_b,
            organization_name="unit-sum-b",
            fiscal_year=2026,
            report_kind="budget",
            filename="sum-b.pdf",
            review_status="pending",
            pending_findings=1,
        ),
    ]
    results_by_job = {
        "job-sum-a": {"rule_findings": issues_a},
        "job-sum-b": {"rule_findings": issues_b},
    }

    async def _fake_open():
        return object()

    async def _fake_close(_conn):
        return None

    async def _fake_load_non_completed(*args, **kwargs):
        return items, results_by_job

    monkeypatch.setattr(reviews_route, "_open_connection", _fake_open)
    monkeypatch.setattr(reviews_route, "_close_connection", _fake_close)
    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", _fake_load_non_completed)

    review_batch_query.clear_finding_groups_summary_cache()
    full_resp = client.get("/api/reviews/finding-groups", headers=_headers(admin_token))
    assert full_resp.status_code == 200
    full_data = full_resp.json()["data"]
    assert full_data["total_groups"] == 2
    assert full_data["multi_item_group_count"] == 1
    assert full_data["batchable_item_count"] == 3
    assert len(full_data["groups"]) == 2

    def _forbid_fp_stats(*_args, **_kwargs):
        raise AssertionError("summary_only 不应查询全量误报统计")

    async def _forbid_full_analysis(*_args, **_kwargs):
        raise AssertionError("summary_only 分支命中摘要或提前分流时不应重读全量问题明细")

    monkeypatch.setattr(issue_workflow_store, "get_rule_false_positive_stats", _forbid_fp_stats)
    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", _forbid_full_analysis)
    monkeypatch.setattr(review_batch_query, "load_non_completed_analysis_rows", _forbid_full_analysis)
    summary_resp = client.get("/api/reviews/finding-groups?summary_only=true", headers=_headers(admin_token))
    assert summary_resp.status_code == 200, summary_resp.text
    summary_data = summary_resp.json()["data"]
    assert summary_data["summary_only"] is True
    assert summary_data["groups"] == []
    assert summary_data["total_groups"] == 2
    assert summary_data["multi_item_group_count"] == 1
    assert summary_data["batchable_item_count"] == 3
    assert summary_data["total_items"] == 3

    # 发生判定变更时（s-1 判为 no_issue），摘要缓存必须自动失效并重算出最新徽标计数
    dec_resp = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={"action": "update_issue", "job_id": "job-sum-a", "issue_id": "s-1", "status": "no_issue"},
    )
    assert dec_resp.status_code == 200, dec_resp.text
    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", _fake_load_non_completed)
    summary_resp2 = client.get("/api/reviews/finding-groups?summary_only=true", headers=_headers(admin_token))
    assert summary_resp2.status_code == 200, summary_resp2.text
    summary_data2 = summary_resp2.json()["data"]
    assert summary_data2["multi_item_group_count"] == 0
    assert summary_data2["total_items"] == 2


def test_query_finding_groups_summary_uses_lightweight_db_projection_and_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[P2-3] 数据库模式下 summary_only 先走轻量字段投影且支持可失效摘要缓存。"""
    import asyncio
    from types import SimpleNamespace
    from src.services import review_lifecycle_service

    review_batch_query.clear_finding_groups_summary_cache()
    worklist_items = [
        ReviewWorklistItem(
            item_id="slot-db-1",
            slot_id="slot-db-1",
            job_id="job-db-1",
            organization_id="org-db-1",
            organization_name="unit-db-1",
            fiscal_year=2026,
            report_kind="budget",
            filename="db1.pdf",
            review_status="pending",
            updated_at="2026-11-28T00:00:00Z",
            pending_findings=1,
        ),
        ReviewWorklistItem(
            item_id="slot-db-2",
            slot_id="slot-db-2",
            job_id="job-db-2",
            organization_id="org-db-2",
            organization_name="unit-db-2",
            fiscal_year=2026,
            report_kind="budget",
            filename="db2.pdf",
            review_status="pending",
            updated_at="2026-11-28T00:00:00Z",
            pending_findings=1,
        ),
    ]

    async def _fake_worklist(*_args, **_kwargs):
        return SimpleNamespace(items=worklist_items)

    snap_state = {
        "job-db-1": {"decisions": {}, "ignored_issue_ids": [], "token": "tok-1-a"},
        "job-db-2": {"decisions": {}, "ignored_issue_ids": [], "token": "tok-2-a"},
    }
    monkeypatch.setattr(review_batch_query, "load_review_worklist", _fake_worklist)
    monkeypatch.setattr(
        review_lifecycle_service,
        "load_worklist_problem_snapshots",
        lambda _job_ids: dict(snap_state),
    )

    def _forbid_full_rows(*_args, **_kwargs):
        raise AssertionError("summary_only 不应调用全量明细加载")

    monkeypatch.setattr(review_batch_query, "_load_non_completed_analysis_rows", _forbid_full_rows)

    class _FakeConn:
        def __init__(self) -> None:
            self.sqls: list[str] = []

        async def fetch(self, sql: str, *args):
            self.sqls.append(sql)
            return [
                {
                    "job_uuid": "job-db-1",
                    "ai_findings": [],
                    "rule_findings": [{"id": "d1", "rule_id": "R003", "severity": "medium", **_formal_meta()}],
                    "merged_result": None,
                },
                {
                    "job_uuid": "job-db-2",
                    "ai_findings": [],
                    "rule_findings": [{"id": "d2", "rule_id": "R003", "severity": "medium", **_formal_meta()}],
                    "merged_result": None,
                },
            ]

    conn = _FakeConn()
    res1 = asyncio.run(
        review_batch_query.query_finding_groups_summary(
            conn,
            jobs=[],
            visible_org_ids=None,
            job_accessible=lambda _jid: True,
            viewer="admin",
        )
    )
    assert res1["summary_only"] is True
    assert res1["multi_item_group_count"] == 1
    assert res1["total_items"] == 2
    assert len(conn.sqls) == 1
    assert "jsonb_build_object" in conn.sqls[0]

    # 第二次读取同签名命中缓存，不再查询 analysis_results
    res2 = asyncio.run(
        review_batch_query.query_finding_groups_summary(
            conn,
            jobs=[],
            visible_org_ids=None,
            job_accessible=lambda _jid: True,
            viewer="admin",
        )
    )
    assert res2 == res1
    assert len(conn.sqls) == 1

    # 快照 token 变化（如人工处理一条问题）后缓存失效并重查轻量 SQL
    snap_state["job-db-1"] = {
        "decisions": {"d1": "no_issue"},
        "ignored_issue_ids": [],
        "token": "tok-1-b",
    }
    res3 = asyncio.run(
        review_batch_query.query_finding_groups_summary(
            conn,
            jobs=[],
            visible_org_ids=None,
            job_accessible=lambda _jid: True,
            viewer="admin",
        )
    )
    assert res3["total_items"] == 1
    assert res3["multi_item_group_count"] == 0
    assert len(conn.sqls) == 2


def test_concurrent_review_during_finding_groups_aggregation_does_not_poison_summary_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[P2-2] 聚合期间若并发复核推进导致快照 token 变更，不得把旧计数写入新版本摘要缓存。"""
    import asyncio
    from types import SimpleNamespace
    from src.services import review_batch_query, review_lifecycle_service

    review_batch_query.clear_finding_groups_summary_cache()
    snap_state = {
        "job-race-1": {"decisions": {}, "ignored_issue_ids": [], "token": "tok-race-a"},
        "job-race-2": {"decisions": {}, "ignored_issue_ids": [], "token": "tok-race-2"},
    }
    monkeypatch.setattr(
        review_lifecycle_service,
        "load_worklist_problem_snapshots",
        lambda _job_ids: {k: dict(v) for k, v in snap_state.items()},
    )

    items = [
        SimpleNamespace(
            job_id="job-race-1",
            slot_id="slot-race-1",
            organization_name="单位甲",
            fiscal_year=2025,
            report_kind="final",
            filename="单位甲.pdf",
            document_version_id=1,
            updated_at="2026-11-29T00:00:00Z",
            review_status="pending",
        ),
        SimpleNamespace(
            job_id="job-race-2",
            slot_id="slot-race-2",
            organization_name="单位乙",
            fiscal_year=2025,
            report_kind="final",
            filename="单位乙.pdf",
            document_version_id=1,
            updated_at="2026-11-29T00:00:00Z",
            review_status="pending",
        ),
    ]

    async def _fake_load_worklist(*_args, **_kwargs):
        return SimpleNamespace(items=items)

    monkeypatch.setattr(review_batch_query, "load_review_worklist", _fake_load_worklist)

    race_triggered = False

    class _RaceConn:
        def __init__(self) -> None:
            self.sql_calls = 0

        async def fetch(self, _sql: str, *_args):
            nonlocal race_triggered
            self.sql_calls += 1
            if not race_triggered:
                race_triggered = True
                # 模拟聚合读取期间并发复核把 job-race-1 的 d1 改判为误报
                snap_state["job-race-1"] = {
                    "decisions": {"d1": "no_issue"},
                    "ignored_issue_ids": [],
                    "token": "tok-race-b",
                }
            return [
                {
                    "job_uuid": "job-race-1",
                    "ai_findings": [],
                    "rule_findings": [{"id": "d1", "rule_id": "R003", "severity": "medium", **_formal_meta()}],
                    "merged_result": None,
                },
                {
                    "job_uuid": "job-race-2",
                    "ai_findings": [],
                    "rule_findings": [{"id": "d2", "rule_id": "R003", "severity": "medium", **_formal_meta()}],
                    "merged_result": None,
                },
            ]

    conn = _RaceConn()
    res1 = asyncio.run(
        review_batch_query.query_finding_groups_summary(
            conn,
            jobs=[],
            visible_org_ids=None,
            job_accessible=lambda _jid: True,
            viewer="admin",
        )
    )
    assert res1["total_items"] == 2  # 本次基于 pre_snaps(tok-race-a) 的快照聚合

    # 由于聚合并发期 token 已变更为 tok-race-b，旧计数绝不得写入新/旧缓存；下一次查询必须重新计算得到 1
    res2 = asyncio.run(
        review_batch_query.query_finding_groups_summary(
            conn,
            jobs=[],
            visible_org_ids=None,
            job_accessible=lambda _jid: True,
            viewer="admin",
        )
    )
    assert res2["total_items"] == 1
    assert res2["multi_item_group_count"] == 0
    assert conn.sql_calls == 2

    # 直接验证 store_finding_groups_summary_cache 拒绝过期快照，仅当 token 一致才落缓存
    stale_snaps = {"job-race-1": {"token": "tok-race-a"}, "job-race-2": {"token": "tok-race-2"}}
    stored_stale = review_batch_query.store_finding_groups_summary_cache(
        items,
        {"total_groups": 1, "multi_item_group_count": 1, "batchable_item_count": 2, "total_items": 2},
        snapshots=stale_snaps,
    )
    assert stored_stale is False

    fresh_snaps = {k: dict(v) for k, v in snap_state.items()}
    stored_fresh = review_batch_query.store_finding_groups_summary_cache(
        items,
        {"total_groups": 1, "multi_item_group_count": 0, "batchable_item_count": 1, "total_items": 1},
        snapshots=fresh_snaps,
    )
    assert stored_fresh is True
