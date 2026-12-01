from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("TESTING", "true")

from api import runtime
from api.main import app
from src.services import org_matcher as org_matcher_module
from src.services import org_storage as org_storage_module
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
    """建一个单位并挂在新建的部门下——目录校验要求 unit 必须有 department 父节点。"""
    storage = runtime.require_org_storage()
    department = runtime.Organization(
        id=runtime.Organization.generate_id(f"dept-{name}", "department", None),
        name=f"dept-{name}",
        level="department",
        keywords=[f"dept-{name}"],
    )
    storage.add(department)
    org = runtime.Organization(
        id=runtime.Organization.generate_id(name, "unit", department.id),
        name=name,
        level="unit",
        parent_id=department.id,
        keywords=[name],
    )
    return str(storage.add(org).id)


def _create_job(job_id: str, owner: str, org_id: str, issue_id: str) -> None:
    job_dir = runtime.UPLOAD_ROOT / job_id
    job_dir.mkdir(parents=True)
    runtime.write_json_file(
        job_dir / "status.json",
        {
            "job_id": job_id,
            "status": "done",
            "analysis_revision": f"rev-{job_id}",
            "created_by": owner,
            "organization_id": org_id,
            "organization_name": f"organization-{org_id}",
            "result": {
                "issues": {
                    "all": [
                        {
                            "id": issue_id,
                            "title": f"trusted-title-{issue_id}",
                            "severity": "high",
                            "page": 3,
                        }
                    ]
                }
            },
        },
    )
    runtime.require_org_storage().link_job(job_id, org_id, match_type="manual")


def _create_scoped_user(client: TestClient, username: str, org_id: str) -> str:
    admin_token = _login(client, "admin", ADMIN_PASSWORD)
    response = client.post(
        "/api/users",
        headers=_headers(admin_token),
        json={
            "username": username,
            "password": "UserPass123",
            "organization_ids": [org_id],
        },
    )
    assert response.status_code == 200, response.text
    return _login(client, username, "UserPass123")


def test_issue_update_enforces_org_scope_and_uses_server_metadata(client: TestClient):
    org_a = _create_org("unit-a")
    org_b = _create_org("unit-b")
    _create_job("job-a", "seed", org_a, "issue-a")
    _create_job("job-b", "seed", org_b, "issue-b")
    user_token = _create_scoped_user(client, "unit_a_user", org_a)

    denied = client.post(
        "/api/workflow",
        headers=_headers(user_token),
        json={
            "action": "update_issue",
            "job_id": "job-b",
            "issue_id": "issue-b",
            "status": "confirmed",
        },
    )
    assert denied.status_code == 403

    updated = client.post(
        "/api/workflow",
        headers=_headers(user_token),
        json={
            "action": "update_issue",
            "job_id": "job-a",
            "issue_id": "issue-a",
            "status": "confirmed",
            "organization_id": org_b,
            "title": "client-controlled title",
        },
    )
    assert updated.status_code == 200, updated.text
    record = updated.json()["issues"]["job-a::issue-a"]
    assert record["organization_id"] == org_a
    assert record["title"] == "trusted-title-issue-a"


def test_remediation_package_rejects_cross_org_jobs_and_is_not_leaked(client: TestClient):
    org_a = _create_org("unit-a")
    org_b = _create_org("unit-b")
    _create_job("job-a", "seed", org_a, "issue-a")
    _create_job("job-b", "seed", org_b, "issue-b")
    user_token = _create_scoped_user(client, "unit_a_user", org_a)

    denied = client.post(
        "/api/workflow",
        headers=_headers(user_token),
        json={
            "action": "create_package",
            "name": "cross-org",
            "job_ids": ["job-a", "job-b"],
            "issue_keys": ["job-a::issue-a", "job-b::issue-b"],
        },
    )
    assert denied.status_code == 403

    admin_token = _login(client, "admin", ADMIN_PASSWORD)
    for job_id, issue_id in (("job-a", "issue-a"), ("job-b", "issue-b")):
        confirmed = client.post(
            "/api/workflow", headers=_headers(admin_token),
            json={"action": "update_issue", "job_id": job_id, "issue_id": issue_id, "status": "confirmed"},
        )
        assert confirmed.status_code == 200, confirmed.text
    created = client.post(
        "/api/workflow",
        headers=_headers(admin_token),
        json={
            "action": "create_package",
            "name": "admin-cross-org",
            "job_ids": ["job-a", "job-b"],
            "issue_keys": ["job-a::issue-a", "job-b::issue-b"],
        },
    )
    assert created.status_code == 200, created.text

    visible = client.get("/api/workflow", headers=_headers(user_token))
    assert visible.status_code == 200
    assert visible.json()["packages"] == []
    assert set(visible.json()["issues"]) == {"job-a::issue-a"}


def test_system_review_reasons_are_diagnostics_not_workflow_issues(client: TestClient):
    """2026-11-16：系统处理原因进入 diagnostics，不再生成业务问题卡片。"""
    org_id = _create_org("system-review-unit")
    _create_job("job-system-review", "seed", org_id, "unused-finding")
    codes = [
        "evidence_incomplete_findings",
        "rule_evidence_incomplete",
        "rules_insufficient_data",
        "check_obligations_incomplete",
    ]
    runtime.merge_job_status(runtime.UPLOAD_ROOT / "job-system-review", {
        "result": {"issues": {"all": []}},
        "review_reasons": [{"code": code, "message": f"待人工复核：{code}"} for code in codes],
    })
    token = _login(client, "admin", ADMIN_PASSWORD)
    for code in codes:
        issue_id = f"review_reason:{code}"
        response = client.post("/api/workflow", headers=_headers(token), json={
            "action": "update_issue", "job_id": "job-system-review",
            "issue_id": issue_id, "status": "confirmed", "note": "系统提示不是业务问题",
        })
        assert response.status_code == 404, response.text

    visible = client.get("/api/workflow", headers=_headers(token)).json()["issues"]
    assert visible == {}
    report = runtime.get_job_status_payload("job-system-review")["review_report"]
    assert report["issues"] == []
    assert report["conclusion"]["review_issue_total"] == 0
    assert not [item for item in report["manual_review"]
                if item.get("record_type") == "review_reason"]
    notices = [item for item in report["diagnostics"]
               if item.get("record_type") == "processing_notice"]
    assert {item.get("code") for item in notices} == set(codes)


def test_system_review_lookup_rejects_unknown_ids_and_unfinished_checks(client: TestClient):
    org_id = _create_org("system-review-lookup-unit")
    _create_job("job-system-review-lookup", "seed", org_id, "known-issue")
    runtime.merge_job_status(runtime.UPLOAD_ROOT / "job-system-review-lookup", {
        "review_reasons": [{"code": "rules_insufficient_data", "message": "取数不足"}],
        "check_coverage": {"instances": [{
            "obligation_id": "OBL-TXT-T5", "status": "insufficient_data",
            "title": "表文一致性", "reason": "insufficient_data",
        }]},
    })
    token = _login(client, "admin", ADMIN_PASSWORD)
    for issue_id in ("review_reason:unknown", "unfinished_check:OBL-TXT-T5"):
        response = client.post("/api/workflow", headers=_headers(token), json={
            "action": "update_issue", "job_id": "job-system-review-lookup",
            "issue_id": issue_id, "status": "confirmed",
        })
        assert response.status_code == 404


def test_batch_update_issues_updates_multiple_findings_and_syncs_report(client: TestClient):
    org_id = _create_org("batch-update-unit")
    _create_job("job-batch-1", "seed", org_id, "issue-1")
    runtime.merge_job_status(runtime.UPLOAD_ROOT / "job-batch-1", {
        "result": {
            "issues": {
                "all": [
                    {"id": "issue-1", "rule_id": "CMM-024", "severity": "medium", "title": "问题1"},
                    {"id": "issue-2", "rule_id": "CMM-024", "severity": "high", "title": "问题2"},
                ]
            }
        }
    })
    token = _login(client, "admin", ADMIN_PASSWORD)
    response = client.post("/api/workflow", headers=_headers(token), json={
        "action": "batch_update_issues",
        "job_id": "job-batch-1",
        "issue_ids": ["issue-1", "issue-2"],
        "status": "confirmed",
    })
    assert response.status_code == 200, response.text
    issues = response.json()["issues"]
    assert issues["job-batch-1::issue-1"]["status"] == "confirmed"
    assert issues["job-batch-1::issue-2"]["status"] == "confirmed"
    report = runtime.get_job_status_payload("job-batch-1")["review_report"]
    by_id = {entry["issue_id"]: entry for entry in report["human_decisions"]}
    assert by_id["issue-1"]["status"] == "confirmed"
    assert by_id["issue-2"]["status"] == "confirmed"
    ignore_resp = client.post("/api/workflow", headers=_headers(token), json={
        "action": "batch_update_issues",
        "job_id": "job-batch-1",
        "issue_ids": ["issue-2"],
        "status": "no_issue",
        "note": "batch ignore reason",
    })
    assert ignore_resp.status_code == 200
    assert ignore_resp.json()["issues"]["job-batch-1::issue-2"]["status"] == "no_issue"
    synced_report = runtime.get_job_status_payload("job-batch-1")["review_report"]
    synced_by_id = {entry["issue_id"]: entry for entry in synced_report["human_decisions"]}
    assert synced_by_id["issue-2"]["status"] == "no_issue"




def test_same_issue_id_cannot_receive_a_decision_from_an_older_analysis(client: TestClient):
    job_id = "job-version-check"
    org = _create_org("version-check")
    _create_job(job_id, "seed", org, "shared-id")
    token = _create_scoped_user(client, "version_reviewer", org)
    status_file = runtime.UPLOAD_ROOT / job_id / "status.json"
    status = runtime.read_json_file(status_file)
    status["analysis_revision"] = "new-analysis"
    status["result"]["issues"]["all"][0]["title"] = "新版同 ID 问题"
    runtime.write_json_file(status_file, status)
    request = {
        "action": "update_issue", "job_id": job_id, "issue_id": "shared-id",
        "status": "confirmed", "note": "旧分析中的金额",
        "expected_analysis_revision": f"rev-{job_id}",
    }

    rejected = client.post("/api/workflow", headers=_headers(token), json=request)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["error"] == "analysis_basis_changed"
    rejected_batch = client.post("/api/workflow", headers=_headers(token), json={
        "action": "cross_job_batch_update", "status": "confirmed",
        "items": [{
            "job_id": job_id, "issue_id": "shared-id",
            "expected_analysis_revision": f"rev-{job_id}",
        }],
    })
    assert rejected_batch.status_code == 409, rejected_batch.text
    assert rejected_batch.json()["detail"]["error"] == "analysis_basis_changed"

    workflow = client.get(f"/api/workflow?job_id={job_id}", headers=_headers(token))
    assert workflow.json()["issues"] == {}

    request.update(expected_analysis_revision="new-analysis", note="核实新版金额")
    accepted = client.post("/api/workflow", headers=_headers(token), json=request)
    assert accepted.status_code == 200, accepted.text
    issue = accepted.json()["issues"][f"{job_id}::shared-id"]
    assert issue["status"] == "confirmed"
    assert issue["note"] == "核实新版金额"



def test_background_review_report_does_not_overwrite_a_new_analysis(client: TestClient, monkeypatch):
    from api.routes import workflow
    from src.schemas import review_report

    job_id = "job-report-sync"
    org = _create_org("report-sync")
    _create_job(job_id, "seed", org, "issue-shared")
    status_file = runtime.UPLOAD_ROOT / job_id / "status.json"
    old = runtime.read_json_file(status_file)
    new = {**old, "analysis_revision": "new-analysis", "review_report": {"analysis_revision": "new-analysis"}}
    old_report = {"analysis_revision": old["analysis_revision"]}

    def publish_while_report_builds(_payload):
        runtime.write_json_file(status_file, new)
        return old_report

    monkeypatch.setattr(review_report, "build_review_report", publish_while_report_builds)
    workflow._sync_job_review_report(job_id)
    persisted = runtime.read_json_file(status_file)
    assert persisted["analysis_revision"] == "new-analysis"
    assert persisted["review_report"] == {"analysis_revision": "new-analysis"}
