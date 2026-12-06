"""Tests for POST /api/reports/batch-export and hierarchy-aware batch zip export."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from api import material_access, runtime
from api.main import app
from api.material_access import MaterialAccessScope
from src.services import disclosure_calendar, material_report_query
from src.services.customer_report_export import (
    build_batch_reviewed_zip_bytes,
    resolve_archive_folder_parts,
    sanitize_archive_segment,
)
from src.utils.reporting_year import to_reporting_year


def _create_sample_pdf(path: Path, pages_lines: List[List[str]]) -> None:
    fitz = pytest.importorskip("pymupdf")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        for lines in pages_lines:
            page = doc.new_page()
            y = 72
            for line in lines:
                page.insert_text((72, y), line, fontsize=11)
                y += 20
        doc.save(path)
    finally:
        doc.close()


def _org_catalog() -> List[SimpleNamespace]:
    return [
        SimpleNamespace(id="city-sh", name="上海市", level="city", parent_id=None),
        SimpleNamespace(id="dist-pt", name="普陀区", level="district", parent_id="city-sh"),
        SimpleNamespace(id="dist-other", name="静安区", level="district", parent_id="city-sh"),
        SimpleNamespace(id="dept-pt-a", name="普陀区财政局", level="department", parent_id="dist-pt"),
        SimpleNamespace(id="unit-pt-a1", name="普陀区财政局下属中心", level="unit", parent_id="dept-pt-a"),
        SimpleNamespace(id="unit-pt-a2", name="普陀区国库收付中心", level="unit", parent_id="dept-pt-a"),
        SimpleNamespace(id="dept-pt-b", name="普陀区教育局", level="department", parent_id="dist-pt"),
        SimpleNamespace(id="dept-other", name="静安区财政局", level="department", parent_id="dist-other"),
        SimpleNamespace(id="dept-city-a", name="上海市市级机关事务管理局", level="department", parent_id="city-sh"),
        SimpleNamespace(id="unit-city-a1", name="上海市市级机关事务中心", level="unit", parent_id="dept-city-a"),
    ]


def _seed_job(
    upload_root: Path,
    job_id: str,
    *,
    org_name: str,
    fiscal_year: Optional[int],
    report_kind: str,
    doc_type: str,
    review_status_on_disk: str = "completed",
    create_pdf: bool = True,
    issues: Optional[List[Dict[str, Any]]] = None,
    human_decisions: Optional[Dict[str, Any]] = None,
) -> None:
    job_dir = upload_root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    if create_pdf:
        _create_sample_pdf(
            job_dir / "source.pdf",
            [
                [f"{fiscal_year or ''}年度公开材料", org_name],
                ["收入支出表", f"{org_name} 测试数据 100.00 万元"],
            ],
        )
    payload: Dict[str, Any] = {
        "job_id": job_id,
        "status": "done",
        "analysis_revision": f"rev-{job_id}",
        "filename": f"{org_name}{fiscal_year or ''}年度{'预算' if report_kind == 'budget' else '决算'}.pdf",
        "organization_name": org_name,
        "fiscal_year": fiscal_year,
        "report_kind": report_kind,
        "doc_type": doc_type,
        "saved_path": f"{job_id}/source.pdf",
        "review_status": review_status_on_disk,
        "result": {
            "rule_findings": issues or [],
            "issues": issues or [],
        },
    }
    if human_decisions is not None:
        payload["human_decisions"] = human_decisions
    (job_dir / "status.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _make_item(
    *,
    slot_id: str,
    job_id: Optional[str],
    org_id: Optional[str],
    org_name: str,
    subject_kind: str,
    material_scope: str,
    fiscal_year: Optional[int],
    report_kind: str,
    review_status: str,
    mapping_required: bool = False,
) -> Dict[str, Any]:
    current_run = (
        {"job_id": job_id, "status": "done", "analysis_revision": f"rev-{job_id}"}
        if job_id
        else None
    )
    return {
        "item_id": f"slot:{slot_id}",
        "slot_id": slot_id,
        "organization_id": org_id,
        "organization_name": org_name,
        "subject_kind": subject_kind,
        "material_scope": material_scope,
        "fiscal_year": fiscal_year,
        "report_year": fiscal_year,
        "reporting_year": to_reporting_year(fiscal_year, report_kind),
        "report_kind": report_kind,
        "filename": f"{org_name}_{fiscal_year or 'unknown'}_{report_kind}.pdf",
        "mapping_required": mapping_required,
        "current_version": {
            "document_version_id": 1,
            "version_number": 1,
            "is_current": True,
            "source_job_id": job_id,
            "current_run": current_run,
            "review": {"status": review_status, "confirmed_count": 0},
        },
        "review": {"status": review_status, "confirmed_count": 0},
        "updated_at": "2026-08-10T00:00:00",
    }


@pytest.fixture
def batch_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(
        disclosure_calendar,
        "calendar_path",
        lambda: tmp_path / "empty-calendar.json",
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)

    catalog = _org_catalog()
    monkeypatch.setattr(
        runtime,
        "require_org_storage",
        lambda: SimpleNamespace(get_all=lambda: catalog, get_job_org=lambda _job_id: None),
    )

    state: Dict[str, Any] = {
        "user": {"username": "admin", "is_admin": True},
        "scope": MaterialAccessScope(visible_org_ids=None),
        "items": [],
        "slot_rows": [],
    }

    from api.routes import reports as reports_route

    monkeypatch.setattr(
        reports_route,
        "require_login",
        lambda _req: (None, "tok", state["user"]),
    )
    monkeypatch.setattr(
        material_access,
        "build_access_scope",
        lambda _user: state["scope"],
    )
    monkeypatch.setattr(
        reports_route,
        "_batch_job_is_accessible",
        lambda _user, _payload: True,
    )
    monkeypatch.setattr(
        reports_route,
        "user_can_access_job",
        lambda _user, _payload: True,
    )

    class FakeConn:
        async def fetch(self, _sql: str, slot_ids: List[str]):
            return [r for r in state["slot_rows"] if r["slot_id"] in set(slot_ids)]

    async def fake_with_connection(cb):
        return await cb(FakeConn())

    async def fake_load_report_rows(conn, *, visible_org_ids, job_accessible, slot_id=None):
        rows = list(state["items"])
        if visible_org_ids is not None:
            allowed = set(visible_org_ids)
            rows = [r for r in rows if r.get("organization_id") in allowed]
        return rows

    monkeypatch.setattr(material_access, "with_connection", fake_with_connection)
    monkeypatch.setattr(material_report_query, "load_report_rows", fake_load_report_rows)

    with TestClient(app) as client:
        yield client, upload_root, state


def test_batch_export_requires_login_when_auth_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TESTING", "false")
    monkeypatch.setenv("GOVBUDGET_AUTH_ENABLED", "true")
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)

    with TestClient(app) as client:
        resp = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp.status_code == 401


def test_batch_export_rbac_and_org_validation(batch_env) -> None:
    client, upload_root, state = batch_env

    _seed_job(
        upload_root,
        "job-u1",
        org_name="普陀区财政局下属中心",
        fiscal_year=2025,
        report_kind="final",
        doc_type="unit_final",
    )
    _seed_job(
        upload_root,
        "job-u2",
        org_name="普陀区国库收付中心",
        fiscal_year=2025,
        report_kind="final",
        doc_type="unit_final",
    )
    _seed_job(
        upload_root,
        "job-dept-a",
        org_name="普陀区财政局",
        fiscal_year=2025,
        report_kind="final",
        doc_type="dept_final",
    )
    state["items"] = [
        _make_item(
            slot_id="slot-u1",
            job_id="job-u1",
            org_id="unit-pt-a1",
            org_name="普陀区财政局下属中心",
            subject_kind="unit",
            material_scope="unit_self",
            fiscal_year=2025,
            report_kind="final",
            review_status="completed",
        ),
        _make_item(
            slot_id="slot-u2",
            job_id="job-u2",
            org_id="unit-pt-a2",
            org_name="普陀区国库收付中心",
            subject_kind="unit",
            material_scope="unit_self",
            fiscal_year=2025,
            report_kind="final",
            review_status="completed",
        ),
        _make_item(
            slot_id="slot-dept-a",
            job_id="job-dept-a",
            org_id="dept-pt-a",
            org_name="普陀区财政局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2025,
            report_kind="final",
            review_status="completed",
        ),
    ]

    # 1. 无任何组织权限 -> 403
    state["user"] = {"username": "empty_user", "is_admin": False}
    state["scope"] = MaterialAccessScope(visible_org_ids=[], container_org_ids=set())
    resp_empty = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp_empty.status_code == 403

    # 2. 仅授权 unit-pt-a1 -> 不可越权访问 sibling unit-pt-a2、dept-pt-b、other district
    state["user"] = {"username": "unit_user", "is_admin": False}
    state["scope"] = MaterialAccessScope(
        visible_org_ids=["unit-pt-a1"],
        container_org_ids={"city-sh", "dist-pt", "dept-pt-a", "unit-pt-a1"},
    )
    assert (
        client.post(
            "/api/reports/batch-export",
            json={"scope_type": "unit", "org_id": "unit-pt-a2"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/reports/batch-export",
            json={"scope_type": "department", "org_id": "dept-pt-b"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/reports/batch-export",
            json={"scope_type": "region", "management_scope": "all", "management_region": "dist-other"},
        ).status_code
        == 403
    )
    # 即使访问未知 org_id，非管理员也应先返回 403 防止枚举
    assert (
        client.post(
            "/api/reports/batch-export",
            json={"scope_type": "department", "org_id": "nonexistent-org"},
        ).status_code
        == 403
    )

    # 通过父容器 dept-pt-a 请求时，只能导出自己被授权的 unit-pt-a1
    resp_scoped = client.post(
        "/api/reports/batch-export",
        json={"scope_type": "department", "org_id": "dept-pt-a", "include_descendants": True},
    )
    assert resp_scoped.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_scoped.content)) as zf:
        names = zf.namelist()
        assert len(names) == 2
        assert all("普陀区财政局下属中心" in n for n in names)
        assert all("国库收付中心" not in n for n in names)

    # 3. 管理员请求未知 org_id / management_region -> 404
    state["user"] = {"username": "admin", "is_admin": True}
    state["scope"] = MaterialAccessScope(visible_org_ids=None)
    assert (
        client.post(
            "/api/reports/batch-export",
            json={"scope_type": "department", "org_id": "missing-org"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/reports/batch-export",
            json={"scope_type": "region", "management_region": "missing-region"},
        ).status_code
        == 404
    )


def test_batch_export_strict_completed_gate_and_review_status_bridge(batch_env) -> None:
    client, upload_root, state = batch_env

    # 仅 job-completed 为 completed；其余状态必须被严格排除
    _seed_job(
        upload_root,
        "job-completed",
        org_name="普陀区财政局",
        fiscal_year=2025,
        report_kind="final",
        doc_type="dept_final",
        # 模拟 PG 模式下 disk status.json 仍是 pending，但 ledger review.status == completed
        review_status_on_disk="pending",
        issues=[
            {
                "id": "ISS-KEEP",
                "rule_id": "V33-241",
                "severity": "high",
                "title": "需保留的已确认问题",
                "message": "确认问题说明",
                "page_number": 2,
                "evidence_status": "complete",
                "evidence_verification": {"status": "verified", "source_identity_complete": True},
            },
            {
                "id": "ISS-IGNORED",
                "rule_id": "CMM-008",
                "severity": "medium",
                "title": "已忽略误报",
                "message": "不应出现在导出文件",
                "page_number": 2,
                "evidence_status": "complete",
                "evidence_verification": {"status": "verified", "source_identity_complete": True},
            },
        ],
        human_decisions={
            "ISS-KEEP": {"issue_id": "ISS-KEEP", "status": "confirmed", "note": "已确认"},
            "ISS-IGNORED": {"issue_id": "ISS-IGNORED", "status": "no_issue", "note": "误报"},
        },
    )
    for iid, st_val, note in [
        ("ISS-KEEP", "confirmed", "已确认"),
        ("ISS-IGNORED", "no_issue", "误报"),
    ]:
        wf_resp = client.post(
            "/api/workflow",
            json={
                "action": "update_issue",
                "job_id": "job-completed",
                "issue_id": iid,
                "status": st_val,
                "note": note,
            },
        )
        assert wf_resp.status_code == 200, wf_resp.text
    for st in ("pending", "in_progress", "invalidated", "waiting_analysis", "history_only"):
        _seed_job(
            upload_root,
            f"job-{st}",
            org_name="普陀区教育局",
            fiscal_year=2025,
            report_kind="final",
            doc_type="dept_final",
        )

    state["items"] = [
        _make_item(
            slot_id="slot-ok",
            job_id="job-completed",
            org_id="dept-pt-a",
            org_name="普陀区财政局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2025,
            report_kind="final",
            review_status="completed",
        ),
        _make_item(
            slot_id="slot-no-run",
            job_id=None,
            org_id="dept-pt-b",
            org_name="普陀区教育局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2025,
            report_kind="final",
            review_status="completed",
        ),
    ] + [
        _make_item(
            slot_id=f"slot-{st}",
            job_id=f"job-{st}",
            org_id="dept-pt-b",
            org_name="普陀区教育局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2025,
            report_kind="final",
            review_status=st,
        )
        for st in ("pending", "in_progress", "invalidated", "waiting_analysis", "history_only")
    ]

    resp = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
        assert len(names) == 2
        assert set(names) == {
            "普陀区/普陀区财政局/普陀区财政局_2025年度部门决算公开检查报告.xlsx",
            "普陀区/普陀区财政局/普陀区财政局_2025年度部门决算_红框定位.pdf",
        }
        assert all("普陀区教育局" not in n for n in names)

        pdf_bytes = zf.read("普陀区/普陀区财政局/普陀区财政局_2025年度部门决算_红框定位.pdf")
        fitz = pytest.importorskip("pymupdf")
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            txt = "\n".join(doc[i].get_text("text") for i in range(doc.page_count))
            assert "需保留的已确认问题" in txt
            assert "已忽略误报" not in txt


def test_batch_export_filters_and_hierarchy_city_and_district(batch_env) -> None:
    client, upload_root, state = batch_env

    # 构造覆盖：区级部门(2026预算)、区级单位(2025决算 -> reporting_year=2026)、
    # 市级部门(2025预算 -> reporting_year=2025)、市级单位(2026决算 -> reporting_year=2027)、未知年度
    specs = [
        ("job-pt-dept-26b", "slot-1", "dept-pt-a", "普陀区财政局", "department", "department_summary", 2026, "budget", "dept_budget"),
        ("job-pt-unit-25f", "slot-2", "unit-pt-a1", "普陀区财政局下属中心", "unit", "unit_self", 2025, "final", "unit_final"),
        ("job-city-dept-25b", "slot-3", "dept-city-a", "上海市市级机关事务管理局", "department", "department_summary", 2025, "budget", "dept_budget"),
        ("job-city-unit-26f", "slot-4", "unit-city-a1", "上海市市级机关事务中心", "unit", "unit_self", 2026, "final", "unit_final"),
        ("job-unknown-yr", "slot-5", "dept-pt-b", "普陀区教育局", "department", "department_summary", None, "budget", "dept_budget"),
    ]
    for jid, _sid, _oid, oname, _sk, _ms, fy, rk, dt in specs:
        _seed_job(upload_root, jid, org_name=oname, fiscal_year=fy, report_kind=rk, doc_type=dt)

    state["items"] = [
        _make_item(
            slot_id=sid,
            job_id=jid,
            org_id=oid,
            org_name=oname,
            subject_kind=sk,
            material_scope=ms,
            fiscal_year=fy,
            report_kind=rk,
            review_status="completed",
        )
        for jid, sid, oid, oname, sk, ms, fy, rk, _dt in specs
    ]

    # 1. reporting_year = 2026 应命中 2026预算 + 2025决算
    resp_2026 = client.post(
        "/api/reports/batch-export",
        json={"scope_type": "all", "year": "2026"},
    )
    assert resp_2026.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_2026.content)) as zf:
        names = set(zf.namelist())
        assert names == {
            "普陀区/普陀区财政局/普陀区财政局_2026年度部门预算公开检查报告.xlsx",
            "普陀区/普陀区财政局/普陀区财政局_2026年度部门预算_红框定位.pdf",
            "普陀区/普陀区财政局/普陀区财政局下属中心/普陀区财政局下属中心_2025年度单位决算公开检查报告.xlsx",
            "普陀区/普陀区财政局/普陀区财政局下属中心/普陀区财政局下属中心_2025年度单位决算_红框定位.pdf",
        }
        assert all("清爽红框定位版" not in n for n in names)

    # 2. year="unknown"
    resp_unk = client.post("/api/reports/batch-export", json={"scope_type": "all", "year": "unknown"})
    assert resp_unk.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_unk.content)) as zf:
        assert len(zf.namelist()) == 2
        assert all("普陀区教育局" in n for n in zf.namelist())

    # 3. management_scope="city" 验证市级部门与下属单位目录结构（上海市/部门/...）
    resp_city = client.post(
        "/api/reports/batch-export",
        json={"scope_type": "region", "management_scope": "city"},
    )
    assert resp_city.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_city.content)) as zf:
        city_names = set(zf.namelist())
        assert city_names == {
            "上海市/上海市市级机关事务管理局/上海市市级机关事务管理局_2025年度部门预算公开检查报告.xlsx",
            "上海市/上海市市级机关事务管理局/上海市市级机关事务管理局_2025年度部门预算_红框定位.pdf",
            "上海市/上海市市级机关事务管理局/上海市市级机关事务中心/上海市市级机关事务中心_2026年度单位决算公开检查报告.xlsx",
            "上海市/上海市市级机关事务管理局/上海市市级机关事务中心/上海市市级机关事务中心_2026年度单位决算_红框定位.pdf",
        }

    # 4. include_descendants=False + report_category="department" vs "units"
    resp_dept_only = client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": "dept-pt-a",
            "include_descendants": False,
            "report_category": "department",
        },
    )
    assert resp_dept_only.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_dept_only.content)) as zf:
        assert len(zf.namelist()) == 2
        assert all("下属中心" not in n for n in zf.namelist())

    resp_units_only = client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": "dept-pt-a",
            "include_descendants": True,
            "report_category": "units",
        },
    )
    assert resp_units_only.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_units_only.content)) as zf:
        assert len(zf.namelist()) == 2
        assert all("下属中心" in n for n in zf.namelist())

    # 5. kind + keyword
    resp_kw = client.post(
        "/api/reports/batch-export",
        json={"scope_type": "all", "kind": "final", "keyword": "机关事务中心"},
    )
    assert resp_kw.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_kw.content)) as zf:
        assert len(zf.namelist()) == 2
        assert all("上海市市级机关事务中心" in n for n in zf.namelist())


def test_batch_export_distinguishes_no_exportable_material_from_render_failure(batch_env, monkeypatch) -> None:
    from src.services import customer_report_export

    client, upload_root, state = batch_env

    # 1 个有效，1 个缺失 source.pdf -> 仅导出有效项
    _seed_job(
        upload_root,
        "job-valid",
        org_name="普陀区财政局",
        fiscal_year=2026,
        report_kind="budget",
        doc_type="dept_budget",
        create_pdf=True,
    )
    _seed_job(
        upload_root,
        "job-missing-pdf",
        org_name="普陀区教育局",
        fiscal_year=2026,
        report_kind="budget",
        doc_type="dept_budget",
        create_pdf=False,
    )
    state["items"] = [
        _make_item(
            slot_id="slot-valid",
            job_id="job-valid",
            org_id="dept-pt-a",
            org_name="普陀区财政局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2026,
            report_kind="budget",
            review_status="completed",
        ),
        _make_item(
            slot_id="slot-missing-pdf",
            job_id="job-missing-pdf",
            org_id="dept-pt-b",
            org_name="普陀区教育局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2026,
            report_kind="budget",
            review_status="completed",
        ),
    ]

    resp_partial = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp_partial.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp_partial.content)) as zf:
        assert len(zf.namelist()) == 2
        assert all("普陀区财政局" in n for n in zf.namelist())

    # 所有匹配项均缺失 PDF -> 404 JSON，绝不返回空 zip
    resp_only_missing = client.post(
        "/api/reports/batch-export",
        json={"scope_type": "department", "org_id": "dept-pt-b"},
    )
    assert resp_only_missing.status_code == 404
    assert resp_only_missing.headers["content-type"].startswith("application/json")
    body = resp_only_missing.json()
    assert body["error"] == "no_completed_reports"
    assert body["detail"]
    assert body["message"]

    # 筛选条件无任何 completed 材料 -> 404 JSON
    resp_empty_filter = client.post(
        "/api/reports/batch-export",
        json={"scope_type": "all", "year": "2020"},
    )
    assert resp_empty_filter.status_code == 404
    assert resp_empty_filter.json()["error"] == "no_completed_reports"

    render = customer_report_export.build_customer_dual_artifacts

    def fail_render(*args, **kwargs):
        raise RuntimeError("测试用渲染异常内部细节")

    monkeypatch.setattr(customer_report_export, "build_customer_dual_artifacts", fail_render)
    resp_failed = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp_failed.status_code == 500
    assert resp_failed.json()["error"] == "batch_export_failed"
    assert "报告生成失败" in resp_failed.json()["message"]
    assert "测试用渲染异常内部细节" not in resp_failed.text

    _create_sample_pdf(upload_root / "job-missing-pdf" / "source.pdf", [["已复核材料"]])

    def render_one(job_id, *args, **kwargs):
        if job_id == "job-valid":
            return fail_render()
        return render(job_id, *args, **kwargs)

    monkeypatch.setattr(customer_report_export, "build_customer_dual_artifacts", render_one)
    resp_mixed = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp_mixed.status_code == 200
    assert resp_mixed.headers["x-exported-count"] == "1"
    with zipfile.ZipFile(io.BytesIO(resp_mixed.content)) as zf:
        assert len(zf.namelist()) == 2
        assert all("普陀区教育局" in name for name in zf.namelist())


def test_batch_export_unassigned_and_material_slots_fallback(batch_env) -> None:
    client, upload_root, state = batch_env

    _seed_job(
        upload_root,
        "job-deleted-org",
        org_name="已撤销测试单位",
        fiscal_year=2025,
        report_kind="final",
        doc_type="unit_final",
    )
    state["items"] = [
        _make_item(
            slot_id="slot-deleted-org",
            job_id="job-deleted-org",
            org_id="deleted-org-id",
            org_name="已撤销测试单位",
            subject_kind="unit",
            material_scope="unit_self",
            fiscal_year=2025,
            report_kind="final",
            review_status="completed",
        )
    ]
    state["slot_rows"] = [
        {
            "slot_id": "slot-deleted-org",
            "jurisdiction_name": "普陀区",
            "department_name": "原主管部门",
            "subject_org_name": "已撤销测试单位",
            "subject_kind": "unit",
            "material_scope": "unit_self",
        }
    ]

    resp = client.post(
        "/api/reports/batch-export",
        json={"scope_type": "all", "org_id": "unassigned"},
    )
    assert resp.status_code == 200
    assert "未归属材料" in unquote(resp.headers["content-disposition"])
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert set(zf.namelist()) == {
            "普陀区/原主管部门/已撤销测试单位/已撤销测试单位_2025年度单位决算公开检查报告.xlsx",
            "普陀区/原主管部门/已撤销测试单位/已撤销测试单位_2025年度单位决算_红框定位.pdf",
        }


def test_path_sanitization_and_collision_deduplication(tmp_path: Path) -> None:
    assert sanitize_archive_segment("../../etc/passwd") == "etc_passwd"
    assert sanitize_archive_segment("a:b*c?d<e>f|g\x00h") == "a_b_c_d_e_f_g_h"
    assert sanitize_archive_segment("...", fallback="默认") == "默认"

    weird_records = [
        SimpleNamespace(id="reg-1", name="../普陀区:测试*", level="district", parent_id=None),
        SimpleNamespace(id="dept-1", name="某\\部门/测试?", level="department", parent_id="reg-1"),
    ]
    org_by_id = {r.id: r for r in weird_records}
    parts = resolve_archive_folder_parts(
        {
            "organization_id": "dept-1",
            "organization_name": "某\\部门/测试?",
            "subject_kind": "department",
            "material_scope": "department_summary",
        },
        org_by_id,
    )
    assert len(parts) == 2
    assert all(".." not in p and "/" not in p and "\\" not in p for p in parts)

    pdf1 = tmp_path / "p1.pdf"
    pdf2 = tmp_path / "p2.pdf"
    _create_sample_pdf(pdf1, [["2025年度部门决算", "同目录单位1"]])
    _create_sample_pdf(pdf2, [["2025年度部门决算", "同目录单位2"]])

    common_payload = {
        "filename": "普陀区财政局2025年度部门决算.pdf",
        "organization_name": "普陀区财政局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "review_report": {"issues": [], "tips": [], "manual_review": []},
    }
    common_item = {
        "organization_id": "dept-1",
        "organization_name": "某\\部门/测试?",
        "subject_kind": "department",
        "material_scope": "department_summary",
    }

    zip_bytes, count = build_batch_reviewed_zip_bytes(
        [
            {"job_id": "11111111aaaa", "status_payload": common_payload, "source_pdf_path": pdf1, "item": common_item},
            {"job_id": "22222222bbbb", "status_payload": common_payload, "source_pdf_path": pdf2, "item": common_item},
        ],
        org_records=weird_records,
    )
    assert count == 2
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = sorted(zf.namelist())
        assert len(names) == 4
        assert len(set(names)) == 4
        assert any("_22222222公开检查报告.xlsx" in n for n in names)
        assert any("_22222222_红框定位.pdf" in n for n in names)
        assert all(n.endswith("公开检查报告.xlsx") or n.endswith("_红框定位.pdf") for n in names)
        assert all(".." not in n and not n.startswith("/") for n in names)


def test_batch_export_binds_fact_snapshot_and_skips_reanalyzed_unreviewed(
    batch_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.routes import reports as reports_route
    from src.services import analysis_fact_snapshot

    client, upload_root, state = batch_env

    # 1. Non-DB mode: disk status.json reanalyzed to rev-new after batch filter saw rev-old -> MUST skip
    _seed_job(
        upload_root,
        "job-stale-disk",
        org_name="普陀区财政局",
        fiscal_year=2025,
        report_kind="final",
        doc_type="dept_final",
        review_status_on_disk="pending",
    )
    stale_path = upload_root / "job-stale-disk" / "status.json"
    stale_doc = json.loads(stale_path.read_text(encoding="utf-8"))
    stale_doc["analysis_revision"] = "rev-new-reanalyzed"
    stale_path.write_text(json.dumps(stale_doc, ensure_ascii=False), encoding="utf-8")

    item_stale_disk = _make_item(
        slot_id="slot-stale-disk",
        job_id="job-stale-disk",
        org_id="dept-pt-a",
        org_name="普陀区财政局",
        subject_kind="department",
        material_scope="department_summary",
        fiscal_year=2025,
        report_kind="final",
        review_status="completed",
    )
    state["items"] = [item_stale_disk]
    resp_disk_stale = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp_disk_stale.status_code == 404
    assert resp_disk_stale.json()["error"] == "no_completed_reports"

    # 2. DB mode: integer analysis_revision (1) + current_fact_revision_id ("fact-rev-1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused-for-mock")
    _seed_job(
        upload_root,
        "job-db-ok",
        org_name="普陀区财政局",
        fiscal_year=2025,
        report_kind="final",
        doc_type="dept_final",
    )
    _seed_job(
        upload_root,
        "job-db-reanalyzed",
        org_name="普陀区教育局",
        fiscal_year=2025,
        report_kind="final",
        doc_type="dept_final",
    )

    read_calls: list[tuple[str, Optional[str]]] = []

    async def fake_read_db_result(job_uuid: str, revision_id: Optional[str] = None):
        read_calls.append((job_uuid, revision_id))
        if job_uuid == "job-db-ok" and revision_id == "fact-rev-1":
            return {
                "job_id": "job-db-ok",
                "status": "done",
                "analysis_revision": "fact-rev-1",
                "filename": "普陀区财政局2025年度决算.pdf",
                "organization_name": "普陀区财政局",
                "fiscal_year": 2025,
                "report_kind": "final",
                "doc_type": "dept_final",
                "saved_path": "job-db-ok/source.pdf",
                "result": {"rule_findings": [], "issues": []},
            }
        # Reanalyzed job no longer matches requested snapshot or falls back to newer revision
        return None

    async def fake_load_ob_review(job_id: str, payload: Dict[str, Any], user: Any):
        if job_id == "job-db-ok" and payload.get("analysis_revision") == "fact-rev-1":
            return {
                "available": True,
                "reason": None,
                "analysis_revision": "fact-rev-1",
                "analysis_basis_token": "job-db-ok:1",
                "session_status": "completed",
                "items": [],
            }
        return {"available": False, "reason": "historical_or_unbound_analysis"}

    async def fake_load_source(job_id: str, payload: Dict[str, Any]):
        return {"source_url": None, "published_at": None}

    monkeypatch.setattr(analysis_fact_snapshot, "read_database_result", fake_read_db_result)
    monkeypatch.setattr(reports_route, "_load_export_obligation_review", fake_load_ob_review)
    monkeypatch.setattr(reports_route, "_load_export_material_source", fake_load_source)

    item_ok = _make_item(
        slot_id="slot-db-ok",
        job_id="job-db-ok",
        org_id="dept-pt-a",
        org_name="普陀区财政局",
        subject_kind="department",
        material_scope="department_summary",
        fiscal_year=2025,
        report_kind="final",
        review_status="completed",
    )
    item_ok["current_version"]["current_run"] = {
        "job_id": "job-db-ok",
        "status": "done",
        "analysis_revision": 1,
        "current_fact_revision_id": "fact-rev-1",
    }

    # Reanalyzed item whose snapshot changed before export (fact-rev-missing not found -> must NOT fallback to latest!)
    item_reanalyzed = _make_item(
        slot_id="slot-db-reanalyzed",
        job_id="job-db-reanalyzed",
        org_id="dept-pt-b",
        org_name="普陀区教育局",
        subject_kind="department",
        material_scope="department_summary",
        fiscal_year=2025,
        report_kind="final",
        review_status="completed",
    )
    item_reanalyzed["current_version"]["current_run"] = {
        "job_id": "job-db-reanalyzed",
        "status": "done",
        "analysis_revision": 1,
        "current_fact_revision_id": "fact-rev-old-missing",
    }
    state["items"] = [item_ok, item_reanalyzed]

    resp_db = client.post("/api/reports/batch-export", json={"scope_type": "all"})
    assert resp_db.status_code == 200, resp_db.text
    assert resp_db.headers.get("x-exported-count") == "1"
    assert ("job-db-ok", "fact-rev-1") in read_calls
    assert ("job-db-reanalyzed", "fact-rev-old-missing") in read_calls
    assert ("job-db-reanalyzed", None) not in read_calls
    with zipfile.ZipFile(io.BytesIO(resp_db.content)) as zf:
        names = zf.namelist()
        assert len(names) == 2
        assert all("普陀区财政局" in n for n in names)
        assert all("普陀区教育局" not in n for n in names)


def test_batch_export_preview_filtering_counts_and_permissions(batch_env) -> None:
    client, upload_root, state = batch_env
    for job_id, name, year, kind, doc_type in (
        ("job-dept-26b", "普陀区财政局", 2026, "budget", "dept_budget"),
        ("job-unit-26b", "普陀区财政局下属中心", 2026, "budget", "unit_budget"),
        ("job-b-25f", "普陀区教育局", 2025, "final", "dept_final"),
    ):
        _seed_job(upload_root, job_id, org_name=name, fiscal_year=year, report_kind=kind, doc_type=doc_type)
    state["items"] = [
        _make_item(
            slot_id="slot-dept-26b",
            job_id="job-dept-26b",
            org_id="dept-pt-a",
            org_name="普陀区财政局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2026,
            report_kind="budget",
            review_status="completed",
        ),
        _make_item(
            slot_id="slot-unit-26b",
            job_id="job-unit-26b",
            org_id="unit-pt-a1",
            org_name="普陀区财政局下属中心",
            subject_kind="unit",
            material_scope="unit_self",
            fiscal_year=2026,
            report_kind="budget",
            review_status="completed",
        ),
        _make_item(
            slot_id="slot-dept-25f-pending",
            job_id="job-dept-25f-pending",
            org_id="dept-pt-a",
            org_name="普陀区财政局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2025,
            report_kind="final",
            review_status="pending",
        ),
        _make_item(
            slot_id="slot-b-25f",
            job_id="job-b-25f",
            org_id="dept-pt-b",
            org_name="普陀区教育局",
            subject_kind="department",
            material_scope="department_summary",
            fiscal_year=2025,
            report_kind="final",
            review_status="completed",
        ),
    ]

    # 1. 全区预览：2026 年度（2026 预算 + 2025 决算）共有 3 份完成、1 份未完成被排除
    resp_region = client.post(
        "/api/reports/batch-export/preview",
        json={
            "scope_type": "region",
            "org_id": "dist-pt",
            "include_descendants": True,
            "management_scope": "district",
            "management_region": "dist-pt",
            "year": "2026",
            "kind": "all",
        },
    )
    assert resp_region.status_code == 200, resp_region.text
    data_region = resp_region.json()
    assert data_region["ok"] is True
    assert data_region["total_completed"] == 3
    assert data_region["excluded_uncompleted"] == 1
    assert data_region["org_count"] == 3
    assert data_region["available_years"] == [2026]
    assert data_region["completed_years"] == [2026]
    assert len(data_region["items"]) == 3

    # 2. 指定单一部门 + 含下属单位（2 份）vs 仅本部门（1 份）
    resp_dept_all = client.post(
        "/api/reports/batch-export/preview",
        json={
            "scope_type": "department",
            "org_id": "dept-pt-a",
            "include_descendants": True,
            "management_scope": "district",
            "management_region": "dist-pt",
            "report_category": "all",
            "year": "2026",
            "kind": "budget",
        },
    )
    assert resp_dept_all.status_code == 200
    assert resp_dept_all.json()["total_completed"] == 2
    assert resp_dept_all.json()["org_count"] == 2

    resp_dept_self = client.post(
        "/api/reports/batch-export/preview",
        json={
            "scope_type": "department",
            "org_id": "dept-pt-a",
            "include_descendants": False,
            "management_scope": "district",
            "management_region": "dist-pt",
            "report_category": "department",
            "year": "2026",
            "kind": "budget",
        },
    )
    assert resp_dept_self.status_code == 200
    assert resp_dept_self.json()["total_completed"] == 1
    assert resp_dept_self.json()["items"][0]["organization_id"] == "dept-pt-a"

    # 3. 0 命中时返回 200 + total_completed=0 + excluded_uncompleted=1（供面板平稳禁用确认按钮）
    resp_empty = client.post(
        "/api/reports/batch-export/preview",
        json={
            "scope_type": "department",
            "org_id": "dept-pt-a",
            "include_descendants": False,
            "management_scope": "district",
            "management_region": "dist-pt",
            "report_category": "department",
            "year": "2026",
            "kind": "final",
        },
    )
    assert resp_empty.status_code == 200
    empty_data = resp_empty.json()
    assert empty_data["total_completed"] == 0
    assert empty_data["excluded_uncompleted"] == 1
    assert empty_data["items"] == []

    # 4. 越权组织 403，未知组织 404
    state["user"] = {"username": "dept-user", "is_admin": False}
    state["scope"] = MaterialAccessScope(
        visible_org_ids=["dept-pt-a", "unit-pt-a1"],
        container_org_ids={"dist-pt", "dept-pt-a", "unit-pt-a1"},
    )
    resp_forbidden = client.post(
        "/api/reports/batch-export/preview",
        json={"scope_type": "department", "org_id": "dept-other"},
    )
    assert resp_forbidden.status_code == 403

    state["user"] = {"username": "admin", "is_admin": True}
    state["scope"] = MaterialAccessScope(visible_org_ids=None)
    resp_missing_org = client.post(
        "/api/reports/batch-export/preview",
        json={"scope_type": "department", "org_id": "non-existent-org"},
    )
    assert resp_missing_org.status_code == 404


def test_batch_export_uses_catalog_kind_and_previews_only_exportable_materials(batch_env):
    from tests.test_customer_report_export import _read_xlsx_sheets

    fitz = pytest.importorskip("pymupdf")
    client, upload_root, state = batch_env
    for job_id, has_source in (("unknown-ready", True), ("unknown-missing-source", False)):
        # 旧分析里留下过决算推断，台账当前明确为类型待确认。
        _seed_job(upload_root, job_id, org_name="普陀区财政局", fiscal_year=None,
                  report_kind="final", doc_type="dept_final", create_pdf=has_source)
        state["items"].append(_make_item(
            slot_id=f"slot-{job_id}", job_id=job_id, org_id="dept-pt-a", org_name="普陀区财政局",
            subject_kind="department", material_scope="department_summary", fiscal_year=None,
            report_kind="unknown", review_status="completed",
        ))
    query = {"scope_type": "region", "org_id": "dist-pt", "year": "unknown", "kind": "unknown"}
    preview = client.post("/api/reports/batch-export/preview", json=query)
    assert preview.status_code == 200, preview.text
    assert preview.json()["total_completed"] == 1
    assert preview.json()["excluded_unexportable"] == 1
    assert [item["job_id"] for item in preview.json()["items"]] == ["unknown-ready"]

    download = client.post("/api/reports/batch-export", json=query)
    assert download.status_code == 200, download.text
    assert download.headers["x-exported-count"] == "1"
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert len(archive.namelist()) == 2
        for name in archive.namelist():
            assert "年度待确认材料（类型待确认）" in name
            if name.endswith(".xlsx"):
                parsed = _read_xlsx_sheets(archive.read(name))
                cells = parsed["sheets"]["公开情况检查表"]["cells"]
                assert cells["D6"] == "待复核"
                assert "材料类型待确认" in cells["A4"]
                assert "D7" not in cells
            else:
                with fitz.open(stream=archive.read(name), filetype="pdf") as pdf:
                    cover = pdf[0].get_text()
                    assert "类型待确认" in cover
                    assert "决算公开修改定位版" not in cover


def test_batch_export_checks_year_and_kind_against_the_same_analysis_snapshot(batch_env):
    from tests.test_customer_report_export import _read_xlsx_sheets

    client, upload_root, state = batch_env
    cases = (
        ("match", "budget", "budget", 2024, 2024),
        ("wrong-year", "budget", "budget", 2023, 2024),
        ("wrong-kind", "final", "budget", 2024, 2024),
        ("snapshot-unknown-kind", "unknown", "budget", 2024, 2024),
        ("catalog-unknown-year", "final", "final", 2023, None),
    )
    for job_id, snapshot_kind, catalog_kind, snapshot_year, catalog_year in cases:
        _seed_job(upload_root, job_id, org_name="复验" + job_id, fiscal_year=snapshot_year,
                  report_kind=snapshot_kind, doc_type="dept_" + snapshot_kind)
        state["items"].append(_make_item(
            slot_id=f"slot-{job_id}", job_id=job_id, org_id="dept-pt-a", org_name="复验" + job_id,
            subject_kind="department", material_scope="department_summary", fiscal_year=catalog_year,
            report_kind=catalog_kind, review_status="completed",
        ))
    scope = {"scope_type": "region", "org_id": "dist-pt"}
    for kind, year, expected_id, excluded, expected_title in (
        ("budget", "2024", "match", 3, "2024年度部门预算公开情况检查表"),
        ("final", "unknown", "catalog-unknown-year", 0, "年度待确认部门决算公开情况检查表"),
    ):
        query = {**scope, "kind": kind, "year": year}
        preview = client.post("/api/reports/batch-export/preview", json=query)
        assert preview.status_code == 200, preview.text
        assert [item["job_id"] for item in preview.json()["items"]] == [expected_id]
        assert preview.json()["excluded_unexportable"] == excluded
        response = client.post("/api/reports/batch-export", json=query)
        assert response.status_code == 200, response.text
        assert response.headers["x-exported-count"] == "1"
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert len(archive.namelist()) == 2
            name, = [name for name in archive.namelist() if name.endswith(".xlsx")]
            cells = _read_xlsx_sheets(archive.read(name))["sheets"]["公开情况检查表"]["cells"]
            assert expected_title in cells["A1"]


def test_batch_rechecks_independent_identity_sources_at_preview_and_download(batch_env):
    import pymupdf

    from tests.test_customer_report_export import _create_sample_pdf, _read_xlsx_sheets

    client, uploads, state = batch_env
    for job in ("match", "missing-profile", "profile-year", "profile-kind", "doc-type", "filename", "cover", "all-conflict"):
        _seed_job(uploads, job, org_name="复验单位", fiscal_year=2024, report_kind="budget", doc_type="dept_budget")
        folder = uploads / job
        payload = json.loads((folder / "status.json").read_text())
        if job != "missing-profile":
            payload["document_profile"] = {
                "report_year": {"value": 2023 if job in {"profile-year", "all-conflict"} else 2024},
                "report_kind": {"value": "final" if job in {"profile-kind", "all-conflict"} else "budget"},
            }
        if job in {"doc-type", "all-conflict"}:
            payload["doc_type"] = "dept_final"
        if job in {"filename", "all-conflict"}:
            payload["filename"] = "复验单位2023年度部门决算.pdf"
        cover = "2023年度部门决算" if job in {"cover", "all-conflict"} else "2024年度部门预算"
        _create_sample_pdf(folder / "source.pdf", [["复验单位" + cover]], fontname="china-s")
        (folder / "status.json").write_text(json.dumps(payload, ensure_ascii=False))
        state["items"].append(_make_item(slot_id="slot-" + job, job_id=job, org_id="dept-pt-a", org_name="复验单位",
            subject_kind="department", material_scope="department_summary", fiscal_year=2024, report_kind="budget",
            review_status="completed"))
    query = {"scope_type": "region", "org_id": "dist-pt", "year": "2024", "kind": "budget"}
    preview = client.post("/api/reports/batch-export/preview", json=query).json()
    assert {item["job_id"] for item in preview["items"]} == {"match", "missing-profile"}
    assert preview["excluded_unexportable"] == 6
    _create_sample_pdf(uploads / "match/source.pdf", [["复验单位2023年度部门决算"]], fontname="china-s")
    response = client.post("/api/reports/batch-export", json=query)
    assert response.status_code == 200 and response.headers["x-exported-count"] == "1"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert len(archive.namelist()) == 2
        xlsx, = (name for name in archive.namelist() if name.endswith(".xlsx"))
        cells = _read_xlsx_sheets(archive.read(xlsx))["sheets"]["公开情况检查表"]["cells"]
        assert "2024年度部门预算" in cells["A1"]
        pdf, = (name for name in archive.namelist() if name.endswith(".pdf"))
        with pymupdf.open(stream=archive.read(pdf), filetype="pdf") as doc:
            assert all("2024年度部门预算" in "".join(page.get_text().split()) for page in (doc[0], doc[1]))
    _create_sample_pdf(uploads / "missing-profile/source.pdf", [["复验单位2023年度部门决算"]], fontname="china-s")
    assert client.post("/api/reports/batch-export", json=query).status_code == 404


def test_batch_holds_completed_department_final_with_unconfirmed_recipient(batch_env):
    from tests.test_customer_report_export import _create_sample_pdf

    client, uploads, state = batch_env
    catalog = runtime.require_org_storage().get_all()
    brigade = SimpleNamespace(
        id="historical-recipient", name="普陀区城市管理局执法大队", level="department", parent_id="dist-pt",
        keywords=["普陀区城市管理局"],
    )
    catalog.append(brigade)
    candidates = (
        ("unconfirmed", "普陀区城市管理局", brigade.name, brigade.id),
        ("correct", "普陀区财政局", "普陀区财政局", "dept-pt-a"),
    )
    for job, cover_name, stored_name, org_id in candidates:
        _seed_job(uploads, job, org_name=stored_name, fiscal_year=2025, report_kind="final", doc_type="dept_final")
        _create_sample_pdf(uploads / job / "source.pdf", [[cover_name, "2025年度部门决算"]], fontname="china-s")
        state["items"].append(_make_item(
            slot_id=f"slot-{job}", job_id=job, org_id=org_id, org_name=stored_name, subject_kind="department",
            material_scope="department_summary", fiscal_year=2025, report_kind="final", review_status="completed",
        ))
    query = {"scope_type": "region", "org_id": "dist-pt", "kind": "final"}
    preview = client.post("/api/reports/batch-export/preview", json=query).json()
    assert [item["job_id"] for item in preview["items"]] == ["correct"]
    assert preview["excluded_organization_pending"] == preview["excluded_unexportable"] == 1
    assert preview["excluded_uncompleted"] == 0

    response = client.post("/api/reports/batch-export", json=query)
    assert response.status_code == 200 and response.headers["x-exported-count"] == "1"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert len(archive.namelist()) == 2
        assert all(name.startswith("普陀区/普陀区财政局/") for name in archive.namelist())

    # 即使新增了正确的部门档案，台账仍指向旧 ID 时也不能代为改派。
    catalog.append(SimpleNamespace(id="confirmed-recipient", name="普陀区城市管理局", level="department", parent_id="dist-pt"))
    assert client.post("/api/reports/batch-export/preview", json=query).json()["excluded_organization_pending"] == 1
    state["items"][0].update(organization_id="confirmed-recipient", organization_name="普陀区城市管理局")
    preview = client.post("/api/reports/batch-export/preview", json=query).json()
    assert {item["job_id"] for item in preview["items"]} == {"unconfirmed", "correct"}
    assert preview["excluded_organization_pending"] == 0


@pytest.mark.parametrize(("name_lines", "title_prefix", "full_name"), [
    (["甲市科学技术委", "员会"], "", "甲市科学技术委员会"),
    (["中共甲市委员会"], "党校", "中共甲市委员会党校"),
])
def test_department_dispatch_checks_the_whole_wrapped_cover(tmp_path, name_lines, title_prefix, full_name):
    from src.services.customer_report_export import resolve_batch_export_identity
    from tests.test_customer_report_export import _create_sample_pdf

    item = {"report_kind": "final", "fiscal_year": 2025}
    catalog = {
        "whole": SimpleNamespace(name=full_name, level="department"),
        "prefix": SimpleNamespace(name=name_lines[0], level="department"),
    }
    cover = [*name_lines, title_prefix + "2025年度部门决算"]
    for index, (other_pages, eligible) in enumerate([
        ([["第一部分 " + full_name + "概况"]], True),
        ([["目录"], ["续目录"], ["第一部分", full_name + "概况"]], True),
        ([], False),
        ([["本年度工作涉及" + full_name]], False),
        ([["第一部分 " + name_lines[0] + "概况"]], False),
    ]):
        path = tmp_path / f"case-{index}.pdf"
        _create_sample_pdf(path, [cover, *other_pages], fontname="china-s")
        for org_id in catalog:
            bound, reason = resolve_batch_export_identity(
                {}, {**item, "organization_id": org_id}, path, org_by_id=catalog,
            )
            if eligible and org_id == "whole":
                assert reason is None and bound["organization_name"] == full_name
            else:
                assert bound is None and reason == "organization_pending"
