import io
import os
import uuid
import json
from pathlib import Path

from fastapi.testclient import TestClient

os.environ.setdefault("TESTING", "true")

from api.main import app
from api import runtime
from api.routes import jobs as jobs_routes
from api.routes import organizations as organization_routes


def _pdf_bytes() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj\n"
        b"xref\n0 4\n0000000000 65535 f \n"
        b"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n0\n%%EOF\n"
    )


def test_health_and_ready_endpoints():
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] in {"ready", "not_ready"}
    assert "dependencies" in ready.json()
    assert "required" in ready.json()["dependencies"]
    assert "optional" in ready.json()["dependencies"]


def test_paginated_job_list_collects_each_summary_once(monkeypatch, tmp_path):
    job_dirs = []
    for job_id in ("job-old", "job-new", "job-middle"):
        job_dir = tmp_path / job_id
        job_dir.mkdir()
        job_dirs.append(job_dir)

    calls = []
    timestamps = {"job-old": 1, "job-middle": 2, "job-new": 3}

    monkeypatch.setattr(runtime, "iter_job_dirs", lambda: job_dirs)

    def _collect(job_dir):
        calls.append(job_dir.name)
        return {
            "job_id": job_dir.name,
            "created_by": "admin",
            "ts": timestamps[job_dir.name],
        }

    monkeypatch.setattr(runtime, "collect_job_summary", _collect)

    response = TestClient(app).get("/api/jobs?limit=1&offset=1")

    assert response.status_code == 200
    assert response.json()["items"][0]["job_id"] == "job-middle"
    assert response.json()["total"] == 3
    assert sorted(calls) == sorted(timestamps)


def test_ready_treats_ai_extractor_as_optional_by_default(monkeypatch):
    monkeypatch.setenv("AI_ASSIST_ENABLED", "true")
    monkeypatch.setenv("AI_EXTRACTOR_URL", "http://127.0.0.1:1/ai/extract/v1")
    monkeypatch.delenv("READY_REQUIRE_AI_EXTRACTOR", raising=False)

    client = TestClient(app)
    ready = client.get("/ready")

    assert ready.status_code == 200
    payload = ready.json()
    assert "ai_extractor_reachable" in payload["dependencies"]["optional"]
    assert "ai_extractor_reachable" not in payload["dependencies"]["required"]


def test_document_upload_and_job_alias_routes():
    client = TestClient(app)

    upload = client.post(
        "/api/documents/upload",
        files={
            "file": (
                "sample_budget_2025.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200
    payload = upload.json()
    job_id = payload["job_id"]

    report_pdf = client.get(f"/api/reports/download?job_id={job_id}")
    assert report_pdf.status_code == 200
    assert report_pdf.headers["content-type"].startswith("application/pdf")

    report_json = client.get(f"/api/reports/download?job_id={job_id}&format=json")
    assert report_json.status_code == 200
    assert report_json.json()["job_id"] == job_id

    report_csv = client.get(f"/api/reports/download?job_id={job_id}&format=csv")
    assert report_csv.status_code == 200
    assert report_csv.headers["content-type"].startswith("text/csv")

    jobs = client.get("/api/jobs")
    assert jobs.status_code == 200
    assert any(item["job_id"] == job_id for item in jobs.json())

    run = client.post(
        f"/api/documents/{job_id}/run",
        json={"mode": "legacy", "doc_type": "dept_budget", "fiscal_year": "2025"},
    )
    assert run.status_code == 200
    assert run.json()["status"] == "started"

    jobs_after_run = client.get("/api/jobs")
    assert jobs_after_run.status_code == 200
    uploaded_job = next(
        item for item in jobs_after_run.json() if item["job_id"] == job_id
    )
    assert uploaded_job["report_kind"] == "budget"
    assert uploaded_job["report_year"] == 2025

    status = client.get(f"/api/jobs/{job_id}/status")
    assert status.status_code == 200
    assert status.json()["status"] in {"queued", "processing", "done", "error"}


def test_local_rule_issue_can_be_ignored(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    runtime._JOB_SUMMARY_CACHE.clear()

    job_id = "job-local-ignore-001"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    issue_id = "rule:V33-001:abcd1234"
    status_payload = {
        "job_id": job_id,
        "analysis_revision": "ignore-rev-1",
        "status": "done",
        "progress": 100,
        "filename": "local-rule-ignore.pdf",
        "rule_findings": [
            {
                "id": issue_id,
                "source": "rule",
                "rule_id": "V33-001",
                "severity": "medium",
                "message": "本地规则命中",
                "location": {"page": 1},
            }
        ],
        "issues": {
            "error": [],
            "warn": [
                {
                    "id": issue_id,
                    "source": "rule",
                    "rule_id": "V33-001",
                    "severity": "medium",
                    "message": "本地规则命中",
                    "location": {"page": 1},
                }
            ],
            "info": [],
            "all": [
                {
                    "id": issue_id,
                    "source": "rule",
                    "rule_id": "V33-001",
                    "severity": "medium",
                    "message": "本地规则命中",
                    "location": {"page": 1},
                }
            ],
        },
    }
    (job_dir / "status.json").write_text(
        json.dumps(status_payload, ensure_ascii=False),
        encoding="utf-8",
    )

    client = TestClient(app)
    response = client.post(
        f"/api/jobs/{job_id}/issues/ignore",
        json={"issue_id": issue_id},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ignored_issue_id"] == issue_id
    assert payload["ignored_issue_count"] == 1
    assert payload["ignored_issue_ids"] == [issue_id]
    assert payload["rule_findings"] == []
    assert payload["issues"]["warn"] == []
    assert payload["issues"]["all"] == []


def test_job_status_endpoint_lifts_dual_mode_findings(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    runtime._JOB_SUMMARY_CACHE.clear()

    job_id = "job-dual-status-001"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    status_payload = {
        "job_id": job_id,
        "status": "done",
        "progress": 100,
        "mode": "dual",
        "dual_mode_enabled": True,
        "result": {
            "ai_findings": [
                {
                    "id": "ai:001",
                    "source": "ai",
                    "rule_id": "AI-001",
                    "severity": "medium",
                    "title": "AI finding",
                    "message": "AI finding",
                    "evidence": [{"page": 1, "text": "AI finding"}],
                    "location": {"page": 1},
                    "metrics": {},
                    "tags": [],
                    "created_at": 1.0,
                }
            ],
            "rule_findings": [
                {
                    "id": "rule:001",
                    "source": "rule",
                    "rule_id": "RULE-001",
                    "severity": "high",
                    "title": "Rule finding",
                    "message": "Rule finding",
                    "evidence": [{"page": 2, "text": "Rule finding"}],
                    "location": {"page": 2},
                    "metrics": {},
                    "tags": [],
                    "created_at": 1.0,
                }
            ],
            "merged": {
                "totals": {"ai": 1, "rule": 1, "merged": 2, "conflicts": 0, "agreements": 0},
                "conflicts": [],
                "agreements": [],
            },
            "meta": {"elapsed_ms": {"ai": 1000, "rule": 200, "merge": 5, "total": 1205}},
        },
    }
    (job_dir / "status.json").write_text(
        json.dumps(status_payload, ensure_ascii=False),
        encoding="utf-8",
    )

    client = TestClient(app)
    response = client.get(f"/api/jobs/{job_id}/status")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert [item["id"] for item in payload["ai_findings"]] == ["ai:001"]
    assert [item["id"] for item in payload["rule_findings"]] == ["rule:001"]
    assert payload["meta"]["elapsed_ms"]["ai"] == 1000


def _create_unit_with_department(client: TestClient, name: str) -> dict:
    """目录校验要求 unit 挂在 department 下，这里按前端真实流程先建部门再建单位。"""
    suffix = uuid.uuid4().hex[:8]
    create_dept = client.post(
        "/api/organizations",
        # 随机十六进制尾部可能恰好为 2052 等年份，不能随机触发组织名确认门禁。
        json={"name": f"归属部门-{suffix}-测试部门", "level": "department"},
    )
    assert create_dept.status_code == 200, create_dept.text
    create_unit = client.post(
        "/api/organizations",
        json={"name": f"{name}-测试单位", "level": "unit", "parent_id": create_dept.json()["id"]},
    )
    assert create_unit.status_code == 200, create_unit.text
    return create_unit.json()


def test_document_upload_rejects_duplicate_same_org_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)

    client = TestClient(app)
    create_org = _create_unit_with_department(client, f"重复检测单位-{uuid.uuid4().hex[:8]}")
    org_id = create_org["id"]

    upload_payload = {
        "org_unit_id": org_id,
        "fiscal_year": "2025",
        "doc_type": "dept_budget",
    }
    first_upload = client.post(
        "/api/documents/upload",
        data=upload_payload,
        files={
            "file": (
                "duplicate_budget_2025.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert first_upload.status_code == 200, first_upload.text

    duplicate_upload = client.post(
        "/api/documents/upload",
        data=upload_payload,
        files={
            "file": (
                "duplicate_budget_2025.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert duplicate_upload.status_code == 409
    assert "重复上传" in str(duplicate_upload.json()["detail"])


def test_document_upload_rejects_pdf_exceeding_page_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "MAX_UPLOAD_PAGES", 1)
    monkeypatch.setattr(runtime, "get_pdf_page_count", lambda _path: 2)
    tmp_path.mkdir(parents=True, exist_ok=True)

    client = TestClient(app)
    upload = client.post(
        "/api/documents/upload",
        files={
            "file": (
                "too_many_pages.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 413
    assert "页数超过限制" in str(upload.json()["detail"])


def test_organization_association_flow():
    client = TestClient(app)

    org = _create_unit_with_department(client, f"测试单位-{uuid.uuid4().hex[:8]}")
    org_id = org["id"]

    upload = client.post(
        "/api/documents/upload",
        data={"org_unit_id": org_id},
        files={
            "file": (
                "linked_final_2026.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]

    jobs = client.get(f"/api/organizations/{org_id}/jobs")
    assert jobs.status_code == 200
    jobs_payload = jobs.json()["jobs"]
    job_ids = [item["job_id"] for item in jobs_payload]
    assert job_id in job_ids

    linked_job = next(item for item in jobs_payload if item["job_id"] == job_id)
    assert "issue_total" in linked_job
    assert "merged_issue_total" in linked_job
    assert "issue_error" in linked_job
    assert "issue_warn" in linked_job
    assert "issue_info" in linked_job
    assert "has_issues" in linked_job
    assert "top_issue_rules" in linked_job
    assert "report_year" in linked_job
    assert linked_job["report_year"] == 2026
    assert "report_kind" in linked_job
    assert linked_job["report_kind"] == "final"


def test_department_stats_prefers_merged_issue_total(monkeypatch, tmp_path):
    client = TestClient(app)
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)

    create_dept = client.post(
        "/api/organizations",
        json={"name": f"merged-stats-dept-{uuid.uuid4().hex[:8]}", "level": "department"},
    )
    assert create_dept.status_code == 200
    dept_id = create_dept.json()["id"]

    create_unit = client.post(
        "/api/organizations",
        json={
            "name": f"merged-stats-unit-{uuid.uuid4().hex[:8]}",
            "level": "unit",
            "parent_id": dept_id,
        },
    )
    assert create_unit.status_code == 200
    unit_id = create_unit.json()["id"]

    storage = runtime.require_org_storage()
    job_id = f"job-{uuid.uuid4().hex[:8]}"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    storage.link_job(job_id, unit_id, match_type="manual", confidence=1.0)

    def _fake_collect_job_summary(_job_dir):
        return {
            "job_id": job_id,
            "issue_total": 3,
            "merged_issue_total": 5,
        }

    monkeypatch.setattr(runtime, "collect_job_summary", _fake_collect_job_summary)

    stats_resp = client.get(f"/api/departments/{dept_id}/stats")
    assert stats_resp.status_code == 200
    stats = stats_resp.json()["stats"]
    assert stats[unit_id]["job_count"] == 1
    assert stats[unit_id]["issue_total"] == 5
    assert stats[unit_id]["has_issues"] is True


def test_departments_list_and_tree_use_aggregated_merged_issue_total(monkeypatch, tmp_path):
    client = TestClient(app)
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)

    create_dept = client.post(
        "/api/organizations",
        json={"name": f"tree-dept-{uuid.uuid4().hex[:8]}", "level": "department"},
    )
    assert create_dept.status_code == 200
    dept_id = create_dept.json()["id"]

    create_unit = client.post(
        "/api/organizations",
        json={
            "name": f"tree-unit-{uuid.uuid4().hex[:8]}",
            "level": "unit",
            "parent_id": dept_id,
        },
    )
    assert create_unit.status_code == 200
    unit_id = create_unit.json()["id"]

    storage = runtime.require_org_storage()
    job_id = f"job-{uuid.uuid4().hex[:8]}"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    storage.link_job(job_id, unit_id, match_type="manual", confidence=1.0)

    def _fake_collect_job_summary(_job_dir):
        return {
            "job_id": job_id,
            "issue_total": 2,
            "merged_issue_total": 4,
        }

    monkeypatch.setattr(runtime, "collect_job_summary", _fake_collect_job_summary)
    organization_routes.clear_department_stats_cache()

    departments_resp = client.get("/api/departments")
    assert departments_resp.status_code == 200
    departments = departments_resp.json()["departments"]
    department_payload = next(item for item in departments if item["id"] == dept_id)
    assert department_payload["job_count"] == 1
    assert department_payload["issue_count"] == 4

    tree_resp = client.get("/api/organizations")
    assert tree_resp.status_code == 200
    tree = tree_resp.json()["tree"]
    department_node = next(item for item in tree if item["id"] == dept_id)
    unit_node = next(item for item in department_node["children"] if item["id"] == unit_id)
    assert department_node["job_count"] == 1
    assert department_node["issue_count"] == 4
    assert unit_node["job_count"] == 1
    assert unit_node["issue_count"] == 4


def test_organization_jobs_filters_stale_links_without_mutating_links():
    client = TestClient(app)

    org_id = _create_unit_with_department(client, f"stale-job-org-{uuid.uuid4().hex[:8]}")["id"]

    stale_job_id = f"missing-{uuid.uuid4().hex[:12]}"
    runtime.require_org_storage().link_job(stale_job_id, org_id)

    jobs = client.get(f"/api/organizations/{org_id}/jobs")
    assert jobs.status_code == 200
    payload = jobs.json()
    assert payload["jobs"] == []
    assert payload["total"] == 0
    assert runtime.require_org_storage().get_job_org(stale_job_id) is not None

    runtime.require_org_storage().unlink_job(stale_job_id)


def test_department_unit_endpoints_with_legacy_endpoints_compatible():
    client = TestClient(app)

    dept_name = f"测试部门-{uuid.uuid4().hex[:8]}"
    create_dept = client.post(
        "/api/organizations",
        json={"name": dept_name, "level": "department"},
    )
    assert create_dept.status_code == 200
    dept = create_dept.json()
    dept_id = dept["id"]

    create_unit = client.post(
        "/api/organizations",
        json={
            "name": f"测试单位-{uuid.uuid4().hex[:8]}",
            "level": "unit",
            "parent_id": dept_id,
        },
    )
    assert create_unit.status_code == 200
    unit = create_unit.json()

    departments_resp = client.get("/api/departments")
    assert departments_resp.status_code == 200
    departments = departments_resp.json()["departments"]
    assert any(item["id"] == dept_id for item in departments)

    units_resp = client.get(f"/api/departments/{dept_id}/units")
    assert units_resp.status_code == 200
    units = units_resp.json()["units"]
    assert any(item["id"] == unit["id"] for item in units)

    tree_resp = client.get("/api/organizations")
    assert tree_resp.status_code == 200
    assert tree_resp.json()["total"] >= 2

    list_resp = client.get("/api/organizations/list")
    assert list_resp.status_code == 200
    org_ids = [item["id"] for item in list_resp.json()["organizations"]]
    assert dept_id in org_ids
    assert unit["id"] in org_ids

    not_found_resp = client.get("/api/departments/not-exist-dept/units")
    assert not_found_resp.status_code == 404


def test_organization_jobs_scope_controls_child_inclusion():
    client = TestClient(app)

    # 随机串若恰好以 20xx 结束，会触发组织名称年度尾缀的确认门禁。
    # 本用例只验证组织查询范围，把固定名称类型放在随机串之后。
    create_dept = client.post(
        "/api/organizations",
        json={"name": f"范围测试-{uuid.uuid4().hex[:8]}-部门", "level": "department"},
    )
    assert create_dept.status_code == 200
    dept_id = create_dept.json()["id"]

    create_unit = client.post(
        "/api/organizations",
        json={
            "name": f"范围测试-{uuid.uuid4().hex[:8]}-单位",
            "level": "unit",
            "parent_id": dept_id,
        },
    )
    assert create_unit.status_code == 200
    unit_id = create_unit.json()["id"]

    upload = client.post(
        "/api/documents/upload",
        data={"org_unit_id": unit_id},
        files={"file": ("scope.pdf", io.BytesIO(_pdf_bytes()), "application/pdf")},
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]

    # Default scope should return only jobs directly linked to this organization.
    dept_direct = client.get(f"/api/organizations/{dept_id}/jobs")
    assert dept_direct.status_code == 200
    dept_direct_job_ids = [item["job_id"] for item in dept_direct.json()["jobs"]]
    assert job_id not in dept_direct_job_ids

    # Explicit subtree scope should include jobs linked to child units.
    dept_with_children = client.get(
        f"/api/organizations/{dept_id}/jobs?include_children=true"
    )
    assert dept_with_children.status_code == 200
    dept_with_children_job_ids = [
        item["job_id"] for item in dept_with_children.json()["jobs"]
    ]
    assert job_id in dept_with_children_job_ids


def test_department_stats_only_count_direct_jobs():
    client = TestClient(app)

    create_dept = client.post(
        "/api/organizations",
        json={"name": f"stats-dept-{uuid.uuid4().hex[:8]}", "level": "department"},
    )
    assert create_dept.status_code == 200
    dept_id = create_dept.json()["id"]

    create_unit = client.post(
        "/api/organizations",
        json={
            "name": f"stats-unit-{uuid.uuid4().hex[:8]}",
            "level": "unit",
            "parent_id": dept_id,
        },
    )
    assert create_unit.status_code == 200
    unit_id = create_unit.json()["id"]

    upload = client.post(
        "/api/documents/upload",
        data={"org_unit_id": unit_id},
        files={"file": ("stats.pdf", io.BytesIO(_pdf_bytes()), "application/pdf")},
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]

    stats_resp = client.get(f"/api/departments/{dept_id}/stats")
    assert stats_resp.status_code == 200
    stats = stats_resp.json()["stats"]
    assert stats[dept_id]["job_count"] == 0
    assert stats[unit_id]["job_count"] >= 1

    dept_jobs_resp = client.get(f"/api/organizations/{dept_id}/jobs?include_children=true")
    assert dept_jobs_resp.status_code == 200
    dept_job_ids = [item["job_id"] for item in dept_jobs_resp.json()["jobs"]]
    assert job_id in dept_job_ids


def test_job_reanalyze_endpoint_refreshes_existing_job(tmp_path, monkeypatch):
    class _DummyQueue:
        def __init__(self) -> None:
            self.enqueued: list[str] = []

        async def enqueue(self, job_id: str) -> None:
            self.enqueued.append(job_id)

    async def _dummy_runner(_job_dir):
        return None

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "ORG_AVAILABLE", False)
    monkeypatch.setattr(runtime, "_pipeline_runner", _dummy_runner)

    queue = _DummyQueue()
    monkeypatch.setattr(runtime, "_job_queue", queue)

    source_job_dir = tmp_path / "job-old"
    source_job_dir.mkdir(parents=True)
    (source_job_dir / "history_2025.pdf").write_bytes(_pdf_bytes())
    runtime.write_json_file(
        source_job_dir / "status.json",
        {
            "job_id": "job-old",
            "status": "done",
            "progress": 100,
            "filename": "history_2025.pdf",
            "size": len(_pdf_bytes()),
            "saved_path": "job-old/history_2025.pdf",
            "checksum": "checksum-old",
            "fiscal_year": "2025",
            "doc_type": "dept_budget",
            "report_year": 2025,
            "use_local_rules": True,
            "use_ai_assist": False,
            "mode": "legacy",
        },
    )

    client = TestClient(app)
    response = client.post("/api/jobs/job-old/reanalyze", json={})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "started"
    assert payload["source_job_id"] == "job-old"
    assert payload["job_id"] == "job-old"
    assert queue.enqueued == ["job-old"]

    detail = client.get("/api/jobs/job-old")
    assert detail.status_code == 200
    detail_payload = detail.json()
    assert detail_payload["status"] == "queued"
    assert detail_payload["filename"] == "history_2025.pdf"
    assert detail_payload["fiscal_year"] == "2025"
    assert detail_payload["doc_type"] == "dept_budget"


def test_job_reanalyze_all_endpoint_batches_jobs(tmp_path, monkeypatch):
    class _DummyQueue:
        def __init__(self) -> None:
            self.enqueued: list[str] = []

        async def enqueue(self, job_id: str) -> None:
            self.enqueued.append(job_id)

    async def _dummy_runner(_job_dir):
        return None

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "ORG_AVAILABLE", False)
    monkeypatch.setattr(runtime, "_pipeline_runner", _dummy_runner)

    queue = _DummyQueue()
    monkeypatch.setattr(runtime, "_job_queue", queue)

    done_job_dir = tmp_path / "job-done"
    done_job_dir.mkdir(parents=True)
    (done_job_dir / "done_2025.pdf").write_bytes(_pdf_bytes())
    runtime.write_json_file(
        done_job_dir / "status.json",
        {
            "job_id": "job-done",
            "status": "done",
            "progress": 100,
            "filename": "done_2025.pdf",
            "mode": "legacy",
            "use_local_rules": True,
            "use_ai_assist": False,
            "size": len(_pdf_bytes()),
            "saved_path": "job-done/done_2025.pdf",
            "checksum": "checksum-done",
            "fiscal_year": "2025",
            "doc_type": "dept_budget",
            "report_year": 2025,
        },
    )

    running_job_dir = tmp_path / "job-running"
    running_job_dir.mkdir(parents=True)
    (running_job_dir / "running_2025.pdf").write_bytes(_pdf_bytes())
    runtime.write_json_file(
        running_job_dir / "status.json",
        {
            "job_id": "job-running",
            "status": "running",
            "progress": 45,
            "filename": "running_2025.pdf",
        },
    )

    client = TestClient(app)
    response = client.post("/api/jobs/reanalyze-all", json={})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "started"
    assert payload["requested_count"] == 2
    assert payload["created_count"] == 1
    assert payload["skipped_count"] == 1
    assert payload["failed_count"] == 0
    assert len(queue.enqueued) == 1

    refreshed_job_id = payload["created"][0]["job_id"]
    detail = client.get(f"/api/jobs/{refreshed_job_id}")
    assert detail.status_code == 200
    detail_payload = detail.json()
    assert detail_payload["status"] == "queued"
    assert detail_payload["filename"] == "done_2025.pdf"


def test_structured_ingest_cleanup_endpoint_returns_runtime_payload(monkeypatch):
    client = TestClient(app)

    async def _fake_cleanup(body=None):
        assert body == {"dry_run": True}
        return {
            "status": "preview",
            "dry_run": True,
            "cleanup_document_version_count": 2,
            "cleanup_job_count": 3,
        }

    monkeypatch.setattr(runtime, "cleanup_structured_ingest_history", _fake_cleanup)

    response = client.post("/api/jobs/structured-ingest-cleanup", json={"dry_run": True})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "preview"
    assert payload["cleanup_document_version_count"] == 2
    assert payload["cleanup_job_count"] == 3


def test_batch_delete_endpoint_removes_jobs(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    runtime._JOB_SUMMARY_CACHE.clear()

    for job_id in ("job-delete-1", "job-delete-2"):
        job_dir = tmp_path / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "status.json").write_text(
            json.dumps({"job_id": job_id, "status": "done"}, ensure_ascii=False),
            encoding="utf-8",
        )

    client = TestClient(app)
    response = client.post(
        "/api/jobs/batch-delete",
        json={"job_ids": ["job-delete-1", "job-delete-2", "job-delete-1"]},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["requested_count"] == 2
    assert payload["deleted_count"] == 2
    assert payload["failed_count"] == 0
    assert set(payload["deleted_job_ids"]) == {"job-delete-1", "job-delete-2"}
    assert not (tmp_path / "job-delete-1").exists()
    assert not (tmp_path / "job-delete-2").exists()


def test_delete_job_retries_transient_directory_remove_failure(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    job_dir = tmp_path / "job-delete-retry"
    job_dir.mkdir(parents=True, exist_ok=True)
    runtime.write_json_file(job_dir / "status.json", {"job_id": "job-delete-retry", "status": "done"})
    calls = 0
    original_rmtree = runtime.shutil.rmtree

    def flaky_rmtree(path: Path):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("file handle still closing")
        original_rmtree(path)

    monkeypatch.setattr(runtime.shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(runtime.time, "sleep", lambda _seconds: None)

    result = runtime.delete_job("job-delete-retry")

    assert result["success"] is True
    assert calls == 2
    assert not job_dir.exists()


def test_job_issue_ignore_endpoint_returns_filtered_status(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    job_dir = tmp_path / "job-issue"
    job_dir.mkdir(parents=True, exist_ok=True)
    runtime.write_json_file(job_dir / "status.json", {"job_id": "job-issue", "status": "done"})
    client = TestClient(app)

    def _fake_ignore(job_id: str, issue_id: str, *, user=None, note=None, expected_analysis_revision=None):
        assert isinstance(user, dict)
        assert job_id == "job-issue"
        assert issue_id == "ai:001"
        return {
            "job_id": job_id,
            "status": "done",
            "ignored_issue_id": issue_id,
            "ignored_issue_ids": [issue_id],
            "result": {
                "ai_findings": [],
                "rule_findings": [],
                "merged": {
                    "totals": {"ai": 0, "rule": 0, "merged": 0, "conflicts": 0, "agreements": 0},
                    "conflicts": [],
                    "agreements": [],
                },
            },
        }

    monkeypatch.setattr(runtime, "ignore_job_issue", _fake_ignore)

    response = client.post("/api/jobs/job-issue/issues/ignore", json={"issue_id": "ai:001"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["ignored_issue_id"] == "ai:001"
    assert payload["ignored_issue_ids"] == ["ai:001"]
    assert payload["result"]["ai_findings"] == []


def test_admin_analysis_results_list_endpoint_returns_persisted_payload(monkeypatch):
    client = TestClient(app)

    async def _fake_list(**kwargs):
        assert kwargs == {
            "limit": 25,
            "offset": 0,
            "search": "budget",
            "status": "done",
            "mode": "dual",
        }
        return {
            "available": True,
            "total": 1,
            "limit": 25,
            "offset": 0,
            "summary": {
                "total": 1,
                "done": 1,
                "processing": 0,
                "queued": 0,
                "error": 0,
                "ai_findings_total": 6,
                "rule_findings_total": 16,
            },
            "items": [
                {
                    "job_uuid": "job-db-1",
                    "filename": "sample.pdf",
                    "status": "done",
                    "mode": "dual",
                    "ai_findings_count": 6,
                    "rule_findings_count": 16,
                    "merged_findings_count": 22,
                }
            ],
        }

    monkeypatch.setattr(jobs_routes, "list_persisted_analysis_jobs", _fake_list)

    response = client.get(
        "/api/admin/analysis-results",
        params={"limit": 25, "search": "budget", "status": "done", "mode": "dual"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["available"] is True
    assert payload["total"] == 1
    assert payload["items"][0]["job_uuid"] == "job-db-1"
    assert payload["summary"]["ai_findings_total"] == 6


def test_admin_analysis_results_detail_endpoint_returns_record(monkeypatch):
    client = TestClient(app)

    async def _fake_detail(job_uuid: str):
        assert job_uuid == "job-db-1"
        return {
            "available": True,
            "job_uuid": "job-db-1",
            "filename": "sample.pdf",
            "status": "done",
            "mode": "dual",
            "ai_findings_count": 6,
            "rule_findings_count": 16,
            "merged_findings_count": 22,
            "ai_findings": [{"id": "ai-1"}],
            "rule_findings": [{"id": "rule-1"}],
            "merged_result": {"totals": {"merged": 22}},
        }

    monkeypatch.setattr(jobs_routes, "get_persisted_analysis_job_detail", _fake_detail)

    response = client.get("/api/admin/analysis-results/job-db-1")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["job_uuid"] == "job-db-1"
    assert payload["ai_findings"][0]["id"] == "ai-1"
    assert payload["rule_findings"][0]["id"] == "rule-1"
