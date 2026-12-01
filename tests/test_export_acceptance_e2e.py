"""Opaque-box 4-tier E2E acceptance tests for F1-F4 report export optimization."""

from __future__ import annotations

import io
import json
import os
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from api import material_access, runtime
from api.main import app
from src.schemas.organization import Organization
from src.services import disclosure_calendar, material_report_query
from src.services.user_store import reset_user_store

_XLSX_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_API_KEY = os.getenv("GOVBUDGET_API_KEY", "change_me_to_a_strong_secret")
_ADMIN_PASSWORD = "AdminPass123"
_FORBIDDEN_COPY = "清爽红框定位版"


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


def _decode_disposition_filename(header_value: str) -> str:
    marker = "filename*=UTF-8''"
    if marker in header_value:
        encoded = header_value.split(marker, 1)[1].split(";", 1)[0].strip().strip('"')
        return unquote(encoded)
    if 'filename="' in header_value:
        return header_value.split('filename="', 1)[1].split('"', 1)[0]
    return ""


def _read_xlsx_bytes(xlsx_bytes: bytes) -> Dict[str, Any]:
    assert len(xlsx_bytes) > 0
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert "xl/workbook.xml" in names
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheet_names = [el.attrib["name"] for el in wb_root.findall(".//x:sheet", _XLSX_NS)]
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si_el in ss_root.findall("x:si", _XLSX_NS):
                shared_strings.append(
                    "".join(t.text or "" for t in si_el.iter(f"{{{_XLSX_NS['x']}}}t"))
                )
        sheets: Dict[str, Dict[str, str]] = {}
        for idx, sheet_name in enumerate(sheet_names, start=1):
            ws_path = f"xl/worksheets/sheet{idx}.xml"
            assert ws_path in names
            ws_root = ET.fromstring(zf.read(ws_path))
            cells: Dict[str, str] = {}
            for cell_el in ws_root.findall(".//x:c", _XLSX_NS):
                ref = cell_el.attrib.get("r", "")
                cell_type = cell_el.attrib.get("t")
                val_el = cell_el.find("x:v", _XLSX_NS)
                if val_el is not None and val_el.text is not None:
                    cells[ref] = (
                        shared_strings[int(val_el.text)]
                        if cell_type == "s"
                        else val_el.text
                    )
            sheets[sheet_name] = cells
        return {
            "sheet_names": sheet_names,
            "shared_strings": shared_strings,
            "sheets": sheets,
            "media_files": [n for n in names if n.startswith("xl/media/")],
        }


def _read_pdf_bytes(pdf_bytes: bytes) -> Dict[str, Any]:
    fitz = pytest.importorskip("pymupdf")
    assert len(pdf_bytes) > 0
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        page_texts = [doc[i].get_text("text") for i in range(doc.page_count)]
        return {
            "page_count": doc.page_count,
            "text": "\n".join(page_texts),
            "page_texts": page_texts,
        }


def _assert_zip_pair_valid(
    zf: zipfile.ZipFile,
    xlsx_name: str,
    pdf_name: str,
    *,
    expected_snippets: Optional[List[str]] = None,
    forbidden_snippets: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    assert _FORBIDDEN_COPY not in xlsx_name
    assert _FORBIDDEN_COPY not in pdf_name
    assert xlsx_name.endswith("公开检查报告.xlsx")
    assert pdf_name.endswith("_红框定位.pdf")

    parsed_xlsx = _read_xlsx_bytes(zf.read(xlsx_name))
    assert parsed_xlsx["sheet_names"] == ["整改意见", "公开情况检查表"]
    all_xlsx_text = "\n".join(parsed_xlsx["shared_strings"])
    assert len(all_xlsx_text.strip()) > 0
    for snippet in expected_snippets or []:
        assert snippet in all_xlsx_text
    for snippet in forbidden_snippets or []:
        assert snippet not in all_xlsx_text

    parsed_pdf = _read_pdf_bytes(zf.read(pdf_name))
    assert parsed_pdf["page_count"] >= 2
    assert len(parsed_pdf["text"].strip()) > 0
    assert _FORBIDDEN_COPY not in parsed_pdf["text"]
    return parsed_xlsx, parsed_pdf


def _calc_reporting_year(fiscal_year: Optional[int], report_kind: str) -> Optional[int]:
    if fiscal_year is None:
        return None
    if report_kind == "budget":
        return fiscal_year
    if report_kind == "final":
        return fiscal_year + 1
    return None


@dataclass
class ExportHarness:
    """Isolated opaque-box test harness backed by real FastAPI app & disk artifacts."""

    client: TestClient
    upload_root: Path
    orgs: Dict[str, Organization] = field(default_factory=dict)
    rows: List[Dict[str, Any]] = field(default_factory=list)
    slot_meta: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _seq: int = 0

    def add_org(
        self,
        key: str,
        org_id: str,
        name: str,
        level: str,
        parent_id: Optional[str] = None,
    ) -> Organization:
        storage = runtime.require_org_storage()
        org = Organization(
            id=org_id,
            name=name,
            level=level,  # type: ignore[arg-type]
            parent_id=parent_id,
            keywords=[name],
        )
        added = storage.add(org)
        self.orgs[key] = added
        return added

    def auth_headers(self, token: Optional[str] = None) -> Dict[str, str]:
        headers: Dict[str, str] = {"X-API-Key": _API_KEY}
        if token is not None:
            headers["X-Session-Token"] = token
        return headers

    def login(self, username: str, password: str) -> str:
        resp = self.client.post(
            "/api/auth/login",
            json={"username": username, "password": password},
            headers=self.auth_headers(),
        )
        assert resp.status_code == 200, resp.text
        return str(resp.json()["token"])

    def create_scoped_user(
        self, username: str, password: str, organization_ids: List[str]
    ) -> str:
        admin_token = self.login("admin", _ADMIN_PASSWORD)
        resp = self.client.post(
            "/api/users",
            headers=self.auth_headers(admin_token),
            json={
                "username": username,
                "password": password,
                "organization_ids": organization_ids,
            },
        )
        assert resp.status_code == 200, resp.text
        return self.login(username, password)

    def seed_material(
        self,
        *,
        job_id: Optional[str],
        org_id: Optional[str],
        org_name: str,
        fiscal_year: Optional[int],
        report_kind: str,
        filename: str,
        subject_kind: str = "department",
        material_scope: str = "department_summary",
        review_status: str = "completed",
        with_pdf: bool = True,
        with_status_json: bool = True,
        apply_workflow: bool = True,
        confirmed_title: str = "支出表科目口径需核实",
        ignored_title: str = "模板误报忽略项",
        analysis_revision: str = "rev-e2e-1",
        jurisdiction_name: Optional[str] = None,
        department_name: Optional[str] = None,
        link_to_org: bool = True,
        slot_id: Optional[str] = None,
        write_revision_snapshot: bool = False,
        disk_review_status: Optional[str] = None,
        mapping_required: bool = False,
    ) -> Dict[str, Any]:
        self._seq += 1
        resolved_slot_id = slot_id or f"slot-{self._seq:04d}"
        effective_disk_review_status = (
            disk_review_status if disk_review_status is not None else review_status
        )
        doc_type = (
            f"{'unit' if subject_kind == 'unit' or material_scope == 'unit_self' else 'dept'}"
            f"_{'final' if report_kind == 'final' else 'budget'}"
        )
        year_label = f"{fiscal_year}年度" if fiscal_year is not None else "年度待确认"
        kind_label = "决算" if report_kind == "final" else "预算"

        if job_id and (with_pdf or with_status_json):
            job_dir = self.upload_root / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            if with_pdf:
                _create_sample_pdf(
                    job_dir / "source.pdf",
                    [
                        [f"{year_label}{kind_label}", org_name],
                        [
                            "一般公共预算支出功能分类表",
                            f"{org_name} 2012802 一般行政管理事务 321.96 万元",
                        ],
                        [
                            "三公经费说明",
                            "公务接待支出 0.23 万元。",
                        ],
                    ],
                )
            if with_status_json:
                issue_confirmed = {
                    "id": f"ISS-{job_id}-CONF",
                    "rule_id": "V33-241",
                    "severity": "high",
                    "title": confirmed_title,
                    "message": f"{org_name}第2页存在金额勾稽差异 321.96 万元。",
                    "suggestion": "请核实并补齐明细说明。",
                    "page_number": 2,
                    "bbox": [72, 85, 360, 105],
                    "evidence_status": "complete",
                    "evidence_verification": {
                        "status": "verified",
                        "source_identity_complete": True,
                    },
                    "evidence": [
                        {
                            "page": 2,
                            "bbox": [72, 85, 360, 105],
                            "text": f"{org_name} 2012802 一般行政管理事务 321.96 万元",
                        }
                    ],
                    "location": {"page": 2, "table": "一般公共预算支出功能分类表"},
                }
                issue_ignored = {
                    "id": f"ISS-{job_id}-IGN",
                    "rule_id": "CMM-008",
                    "severity": "medium",
                    "title": ignored_title,
                    "message": "人工复核判定为误报。",
                    "page_number": 3,
                    "evidence_status": "complete",
                    "evidence_verification": {
                        "status": "verified",
                        "source_identity_complete": True,
                    },
                    "evidence": [{"page": 3, "text": "公务接待支出 0.23 万元"}],
                    "location": {"page": 3},
                }
                status_payload: Dict[str, Any] = {
                    "job_id": job_id,
                    "status": "done",
                    "analysis_revision": analysis_revision,
                    "filename": filename,
                    "organization_name": org_name,
                    "organization_id": org_id,
                    "fiscal_year": fiscal_year,
                    "report_kind": report_kind,
                    "doc_type": doc_type,
                    "saved_path": f"{job_id}/source.pdf",
                    "source_url": f"https://example.gov.cn/reports/{job_id}.pdf",
                    "published_at": "2026-08-08",
                    "review_status": effective_disk_review_status,
                    "result": {
                        "rule_findings": [issue_confirmed, issue_ignored],
                        "issues": [issue_confirmed, issue_ignored],
                    },
                }
                (job_dir / "status.json").write_text(
                    json.dumps(status_payload, ensure_ascii=False),
                    encoding="utf-8",
                )
                if write_revision_snapshot and analysis_revision:
                    rev_dir = job_dir / "analysis_versions" / analysis_revision
                    rev_dir.mkdir(parents=True, exist_ok=True)
                    (rev_dir / "status.json").write_text(
                        json.dumps(status_payload, ensure_ascii=False),
                        encoding="utf-8",
                    )
                if apply_workflow and effective_disk_review_status == "completed":
                    wf_conf = self.client.post(
                        "/api/workflow",
                        json={
                            "action": "update_issue",
                            "job_id": job_id,
                            "issue_id": issue_confirmed["id"],
                            "status": "confirmed",
                            "note": "财务核实确认",
                        },
                    )
                    assert wf_conf.status_code == 200, wf_conf.text
                    wf_ign = self.client.post(
                        "/api/workflow",
                        json={
                            "action": "update_issue",
                            "job_id": job_id,
                            "issue_id": issue_ignored["id"],
                            "status": "no_issue",
                            "note": "误报忽略",
                        },
                    )
                    assert wf_ign.status_code == 200, wf_ign.text

            if link_to_org and org_id:
                storage = runtime.require_org_storage()
                if storage.get_by_id(org_id) is not None:
                    storage.link_job(job_id, org_id, match_type="manual")

        reporting_year = _calc_reporting_year(fiscal_year, report_kind)
        review_obj = {
            "status": review_status,
            "confirmed_count": 1 if review_status == "completed" else None,
            "reviewer": "admin" if review_status == "completed" else None,
            "reviewed_at": "2026-08-10T10:00:00+00:00"
            if review_status == "completed"
            else None,
        }
        current_version: Optional[Dict[str, Any]] = None
        if job_id is not None:
            current_version = {
                "document_version_id": self._seq,
                "version_number": 1,
                "is_current": True,
                "filename": filename,
                "source_job_id": job_id,
                "current_run": {
                    "job_id": job_id,
                    "status": "done",
                    "analysis_revision": analysis_revision,
                    "created_at": "2026-08-09T09:00:00+00:00",
                    "completed_at": "2026-08-09T09:05:00+00:00",
                },
                "review": review_obj,
            }
        row: Dict[str, Any] = {
            "item_id": f"slot:{resolved_slot_id}",
            "slot_id": resolved_slot_id if review_status != "history_only" else None,
            "organization_id": org_id,
            "organization_name": org_name,
            "subject_kind": subject_kind,
            "material_scope": material_scope,
            "fiscal_year": fiscal_year,
            "report_year": fiscal_year,
            "reporting_year": reporting_year,
            "report_kind": report_kind,
            "filename": filename,
            "slot_status": "active",
            "mapping_required": mapping_required,
            "review": review_obj,
            "current_version": current_version,
        }
        if row["slot_id"] is not None:
            self.slot_meta[str(row["slot_id"])] = {
                "slot_id": str(row["slot_id"]),
                "jurisdiction_name": jurisdiction_name,
                "department_name": department_name,
                "subject_org_name": org_name,
                "subject_kind": subject_kind,
                "material_scope": material_scope,
            }
        self.rows.append(row)
        return row


@pytest.fixture
def export_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir(parents=True, exist_ok=True)
    user_file = tmp_path / "users.json"

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(
        disclosure_calendar,
        "calendar_path",
        lambda: tmp_path / "empty-calendar.json",
    )
    monkeypatch.setenv("USER_FILE", str(user_file))
    monkeypatch.setenv("DEFAULT_ADMIN_PASSWORD", _ADMIN_PASSWORD)
    monkeypatch.setenv("JOB_QUEUE_ENABLED", "false")
    reset_user_store()

    rows_store: List[Dict[str, Any]] = []
    slot_meta_store: Dict[str, Dict[str, Any]] = {}

    class _FakeConn:
        def __init__(self, slot_meta_map: Dict[str, Dict[str, Any]]) -> None:
            self._slot_meta_map = slot_meta_map

        async def fetch(self, query: str, *args: Any) -> List[Dict[str, Any]]:
            if "FROM material_slots" in query and args:
                requested_ids = {str(x) for x in (args[0] or [])}
                return [
                    dict(meta)
                    for sid, meta in self._slot_meta_map.items()
                    if sid in requested_ids
                ]
            return []

    fake_conn = _FakeConn(slot_meta_store)

    async def fake_with_connection(callback: Callable[[Any], Any]) -> Any:
        return await callback(fake_conn)

    async def fake_load_report_rows(
        conn: Any,
        *,
        visible_org_ids: Optional[List[str]] = None,
        job_accessible: Optional[Callable[[Dict[str, Any]], bool]] = None,
        slot_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        allowed = set(visible_org_ids) if visible_org_ids is not None else None
        for item in rows_store:
            if slot_id is not None and item.get("slot_id") != slot_id:
                continue
            org_id = item.get("organization_id")
            if allowed is not None and org_id not in allowed:
                continue
            cur_ver = item.get("current_version")
            if isinstance(cur_ver, dict) and job_accessible is not None:
                cur_run = cur_ver.get("current_run")
                job_id = cur_run.get("job_id") if isinstance(cur_run, dict) else None
                if job_id and not job_accessible({"job_id": str(job_id), "organization_id": org_id}):
                    copied = dict(item)
                    copied_ver = dict(cur_ver)
                    copied_ver["current_run"] = None
                    copied_ver["analysis_unavailable"] = True
                    copied["current_version"] = copied_ver
                    result.append(copied)
                    continue
            result.append(item)
        return result

    monkeypatch.setattr(material_access, "with_connection", fake_with_connection)
    monkeypatch.setattr(material_report_query, "load_report_rows", fake_load_report_rows)

    with TestClient(app) as client:
        harness = ExportHarness(
            client=client,
            upload_root=upload_root,
            rows=rows_store,
            slot_meta=slot_meta_store,
        )
        city = harness.add_org("city", "city-sh", "上海市", "city", None)
        city_dept = harness.add_org(
            "city_dept", "dept-sh-edu", "上海市教育委员会", "department", city.id
        )
        harness.add_org(
            "city_unit", "unit-sh-exam", "上海市教育考试院", "unit", city_dept.id
        )

        dist_pt = harness.add_org(
            "dist_pt", "dist-pt", "普陀区", "district", city.id
        )
        pt_dept = harness.add_org(
            "pt_dept", "dept-pt-fin", "上海市普陀区财政局", "department", dist_pt.id
        )
        harness.add_org(
            "pt_unit", "unit-pt-treasury", "普陀区国库收付中心", "unit", pt_dept.id
        )
        harness.add_org(
            "pt_unit2", "unit-pt-perf", "普陀区绩效评价中心", "unit", pt_dept.id
        )

        dist_ja = harness.add_org(
            "dist_ja", "dist-ja", "静安区", "district", city.id
        )
        harness.add_org(
            "ja_dept", "dept-ja-fin", "上海市静安区财政局", "department", dist_ja.id
        )

        yield harness

    reset_user_store()


# =============================================================================
# Tier 1 — Feature Coverage (Happy Paths for F1–F4)
# =============================================================================


def test_tier1_single_download_zip_and_bundle_alias(export_env: ExportHarness) -> None:
    job_id = "job-t1-zip-1"
    export_env.seed_material(
        job_id=job_id,
        org_id=export_env.orgs["pt_dept"].id,
        org_name="上海市普陀区财政局",
        fiscal_year=2025,
        report_kind="final",
        filename="上海市普陀区财政局2025年度部门决算.pdf",
        confirmed_title="决算表项目支出漏填",
        ignored_title="误报应排除项",
    )

    for fmt in ("zip", "bundle"):
        resp = export_env.client.get(f"/api/reports/download?job_id={job_id}&format={fmt}")
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/zip")
        disp_name = _decode_disposition_filename(resp.headers["content-disposition"])
        assert disp_name.endswith(".zip")
        assert _FORBIDDEN_COPY not in disp_name

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            assert zf.testzip() is None
            names = zf.namelist()
            assert len(names) == 2
            assert all("/" not in name for name in names)
            xlsx_name = next(n for n in names if n.endswith("公开检查报告.xlsx"))
            pdf_name = next(n for n in names if n.endswith("_红框定位.pdf"))
            _assert_zip_pair_valid(
                zf,
                xlsx_name,
                pdf_name,
                expected_snippets=["上海市普陀区财政局", "决算表项目支出漏填"],
                forbidden_snippets=["误报应排除项"],
            )


def test_tier1_pdf_naming_unification_and_legacy_format_compat(
    export_env: ExportHarness,
) -> None:
    job_id = "job-t1-naming-1"
    export_env.seed_material(
        job_id=job_id,
        org_id=export_env.orgs["pt_dept"].id,
        org_name="上海市普陀区财政局",
        fiscal_year=2026,
        report_kind="budget",
        filename="上海市普陀区财政局2026年度部门预算.pdf",
        confirmed_title="预算表三公说明需补全",
    )

    pdf_resp = export_env.client.get(f"/api/reports/download?job_id={job_id}&format=clean_pdf")
    assert pdf_resp.status_code == 200, pdf_resp.text
    assert pdf_resp.headers["content-type"] == "application/pdf"
    pdf_filename = _decode_disposition_filename(pdf_resp.headers["content-disposition"])
    assert pdf_filename.endswith("_红框定位.pdf")
    assert _FORBIDDEN_COPY not in pdf_filename
    parsed_pdf = _read_pdf_bytes(pdf_resp.content)
    assert parsed_pdf["page_count"] >= 2
    assert _FORBIDDEN_COPY not in parsed_pdf["text"]

    xlsx_resp = export_env.client.get(f"/api/reports/download?job_id={job_id}&format=xlsx")
    assert xlsx_resp.status_code == 200, xlsx_resp.text
    parsed_xlsx = _read_xlsx_bytes(xlsx_resp.content)
    assert parsed_xlsx["sheet_names"] == ["整改意见", "公开情况检查表"]
    assert "预算表三公说明需补全" in "\n".join(parsed_xlsx["shared_strings"])


def test_tier1_batch_export_region_hierarchy_and_dual_files(
    export_env: ExportHarness,
) -> None:
    export_env.seed_material(
        job_id="job-pt-dept-done",
        org_id=export_env.orgs["pt_dept"].id,
        org_name="上海市普陀区财政局",
        fiscal_year=2026,
        report_kind="budget",
        filename="普陀财政局2026预算.pdf",
        subject_kind="department",
        material_scope="department_summary",
    )
    export_env.seed_material(
        job_id="job-pt-unit-done",
        org_id=export_env.orgs["pt_unit"].id,
        org_name="普陀区国库收付中心",
        fiscal_year=2025,
        report_kind="final",
        filename="国库收付中心2025决算.pdf",
        subject_kind="unit",
        material_scope="unit_self",
    )
    export_env.seed_material(
        job_id="job-ja-dept-done",
        org_id=export_env.orgs["ja_dept"].id,
        org_name="上海市静安区财政局",
        fiscal_year=2026,
        report_kind="budget",
        filename="静安财政局2026预算.pdf",
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "region",
            "org_id": export_env.orgs["dist_pt"].id,
            "include_descendants": True,
            "management_scope": "district",
            "management_region": export_env.orgs["dist_pt"].id,
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/zip")

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 4
        assert all(_FORBIDDEN_COPY not in name for name in names)
        assert not any("静安" in name for name in names)

        dept_xlsx = next(
            n for n in names
            if n.startswith("普陀区/上海市普陀区财政局/")
            and n.count("/") == 2
            and n.endswith("公开检查报告.xlsx")
        )
        dept_pdf = next(
            n for n in names
            if n.startswith("普陀区/上海市普陀区财政局/")
            and n.count("/") == 2
            and n.endswith("_红框定位.pdf")
        )
        unit_xlsx = next(
            n for n in names
            if n.startswith("普陀区/上海市普陀区财政局/普陀区国库收付中心/")
            and n.endswith("公开检查报告.xlsx")
        )
        unit_pdf = next(
            n for n in names
            if n.startswith("普陀区/上海市普陀区财政局/普陀区国库收付中心/")
            and n.endswith("_红框定位.pdf")
        )
        _assert_zip_pair_valid(zf, dept_xlsx, dept_pdf, expected_snippets=["上海市普陀区财政局"])
        _assert_zip_pair_valid(zf, unit_xlsx, unit_pdf, expected_snippets=["普陀区国库收付中心"])


def test_tier1_batch_export_department_self_vs_with_descendants(
    export_env: ExportHarness,
) -> None:
    pt_dept = export_env.orgs["pt_dept"]
    pt_unit = export_env.orgs["pt_unit"]
    export_env.seed_material(
        job_id="job-dept-self",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="dept-2026.pdf",
        subject_kind="department",
        material_scope="department_summary",
    )
    export_env.seed_material(
        job_id="job-unit-sub",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="unit-2026.pdf",
        subject_kind="unit",
        material_scope="unit_self",
    )

    self_resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": False,
            "management_scope": "all",
            "management_region": "",
            "report_category": "department",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert self_resp.status_code == 200, self_resp.text
    with zipfile.ZipFile(io.BytesIO(self_resp.content)) as zf:
        assert zf.testzip() is None
        assert len(zf.namelist()) == 2
        assert not any(pt_unit.name in n for n in zf.namelist())

    all_resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert all_resp.status_code == 200, all_resp.text
    with zipfile.ZipFile(io.BytesIO(all_resp.content)) as zf:
        assert zf.testzip() is None
        assert len(zf.namelist()) == 4
        assert any(pt_unit.name in n for n in zf.namelist())


def test_tier1_batch_export_single_unit_scope(export_env: ExportHarness) -> None:
    pt_unit = export_env.orgs["pt_unit"]
    export_env.seed_material(
        job_id="job-single-unit-1",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="unit-only.pdf",
        subject_kind="unit",
        material_scope="unit_self",
    )
    export_env.seed_material(
        job_id="job-other-unit-1",
        org_id=export_env.orgs["pt_unit2"].id,
        org_name=export_env.orgs["pt_unit2"].name,
        fiscal_year=2026,
        report_kind="budget",
        filename="unit-two.pdf",
        subject_kind="unit",
        material_scope="unit_self",
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "unit",
            "org_id": pt_unit.id,
            "include_descendants": False,
            "management_scope": "all",
            "management_region": "",
            "report_category": "units",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 2
        assert all(
            n.startswith("普陀区/上海市普陀区财政局/普陀区国库收付中心/") for n in names
        )
        assert not any("绩效评价中心" in n for n in names)


def test_tier1_workflow_review_decision_reflected_in_zip_and_batch(
    export_env: ExportHarness,
) -> None:
    job_id = "job-t1-wf-sync"
    pt_dept = export_env.orgs["pt_dept"]
    export_env.seed_material(
        job_id=job_id,
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="wf-sync-2026.pdf",
        apply_workflow=False,
        confirmed_title="人工确认应写入整改意见",
        ignored_title="人工忽略不应写入整改意见",
    )

    for issue_id, status, note in (
        (f"ISS-{job_id}-CONF", "confirmed", "已核对确认"),
        (f"ISS-{job_id}-IGN", "no_issue", "误报忽略"),
    ):
        wf_resp = export_env.client.post(
            "/api/workflow",
            json={
                "action": "update_issue",
                "job_id": job_id,
                "issue_id": issue_id,
                "status": status,
                "note": note,
            },
        )
        assert wf_resp.status_code == 200, wf_resp.text

    single_resp = export_env.client.get(f"/api/reports/download?job_id={job_id}&format=zip")
    assert single_resp.status_code == 200, single_resp.text
    with zipfile.ZipFile(io.BytesIO(single_resp.content)) as zf:
        _assert_zip_pair_valid(
            zf,
            next(n for n in zf.namelist() if n.endswith(".xlsx")),
            next(n for n in zf.namelist() if n.endswith("_红框定位.pdf")),
            expected_snippets=["人工确认应写入整改意见", "已核对确认"],
            forbidden_snippets=["人工忽略不应写入整改意见"],
        )

    batch_resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": False,
            "management_scope": "district",
            "management_region": export_env.orgs["dist_pt"].id,
            "report_category": "department",
            "year": "2026",
            "kind": "budget",
            "keyword": "",
        },
    )
    assert batch_resp.status_code == 200, batch_resp.text
    with zipfile.ZipFile(io.BytesIO(batch_resp.content)) as zf:
        _assert_zip_pair_valid(
            zf,
            next(n for n in zf.namelist() if n.endswith(".xlsx")),
            next(n for n in zf.namelist() if n.endswith("_红框定位.pdf")),
            expected_snippets=["人工确认应写入整改意见"],
            forbidden_snippets=["人工忽略不应写入整改意见"],
        )


# =============================================================================
# Tier 2 — Boundary & Corner Cases
# =============================================================================


def test_tier2_single_download_missing_source_pdf_returns_404(
    export_env: ExportHarness,
) -> None:
    job_id = "job-missing-pdf"
    export_env.seed_material(
        job_id=job_id,
        org_id=export_env.orgs["pt_dept"].id,
        org_name="上海市普陀区财政局",
        fiscal_year=2026,
        report_kind="budget",
        filename="missing.pdf",
        with_pdf=False,
        apply_workflow=False,
    )

    resp = export_env.client.get(f"/api/reports/download?job_id={job_id}&format=zip")
    assert resp.status_code == 404


def test_tier2_batch_export_excludes_all_non_completed_and_incomplete_materials(
    export_env: ExportHarness,
) -> None:
    pt_dept = export_env.orgs["pt_dept"]
    for idx, bad_status in enumerate(
        ["pending", "in_progress", "invalidated", "waiting_analysis", "history_only"],
        start=1,
    ):
        export_env.seed_material(
            job_id=f"job-bad-status-{idx}",
            org_id=pt_dept.id,
            org_name=pt_dept.name,
            fiscal_year=2026,
            report_kind="budget",
            filename=f"bad-{bad_status}.pdf",
            review_status=bad_status,
            apply_workflow=False,
            confirmed_title=f"不应导出的问题-{bad_status}",
        )

    export_env.seed_material(
        job_id=None,
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="no-job.pdf",
        review_status="completed",
        with_pdf=False,
        with_status_json=False,
        apply_workflow=False,
    )
    export_env.seed_material(
        job_id="job-completed-no-pdf",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="completed-no-pdf.pdf",
        review_status="completed",
        with_pdf=False,
        apply_workflow=False,
    )
    export_env.seed_material(
        job_id="job-only-valid-done",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="valid-done.pdf",
        review_status="completed",
        confirmed_title="唯一合法已复核问题",
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 2
        xlsx_name = next(n for n in names if n.endswith("公开检查报告.xlsx"))
        pdf_name = next(n for n in names if n.endswith("_红框定位.pdf"))
        _assert_zip_pair_valid(
            zf,
            xlsx_name,
            pdf_name,
            expected_snippets=["唯一合法已复核问题"],
            forbidden_snippets=["不应导出的问题-pending", "不应导出的问题-in_progress"],
        )


def test_tier2_batch_export_empty_result_returns_404_no_completed_reports(
    export_env: ExportHarness,
) -> None:
    ja_dept = export_env.orgs["ja_dept"]
    export_env.seed_material(
        job_id="job-ja-pending",
        org_id=ja_dept.id,
        org_name=ja_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="ja-pending.pdf",
        review_status="pending",
        apply_workflow=False,
    )
    export_env.seed_material(
        job_id="job-ja-invalidated",
        org_id=ja_dept.id,
        org_name=ja_dept.name,
        fiscal_year=2025,
        report_kind="final",
        filename="ja-invalidated.pdf",
        review_status="invalidated",
        apply_workflow=False,
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "region",
            "org_id": export_env.orgs["dist_ja"].id,
            "include_descendants": True,
            "management_scope": "district",
            "management_region": export_env.orgs["dist_ja"].id,
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp.status_code == 404, resp.text
    assert not resp.headers.get("content-type", "").startswith("application/zip")
    body = resp.json()
    assert body["error"] == "no_completed_reports"
    assert "暂无已完成人工复核" in body["detail"]
    assert body["message"] == body["detail"]


def test_tier2_batch_export_reporting_year_and_unknown_year_boundary(
    export_env: ExportHarness,
) -> None:
    pt_dept = export_env.orgs["pt_dept"]
    export_env.seed_material(
        job_id="job-2026-budget",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="2026预算.pdf",
        confirmed_title="问题-2026预算",
    )
    export_env.seed_material(
        job_id="job-2025-final",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2025,
        report_kind="final",
        filename="2025决算.pdf",
        confirmed_title="问题-2025决算",
    )
    export_env.seed_material(
        job_id="job-2025-budget",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2025,
        report_kind="budget",
        filename="2025预算.pdf",
        confirmed_title="问题-2025预算",
    )
    export_env.seed_material(
        job_id="job-unknown-year",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=None,
        report_kind="unknown",
        filename="年度待确认材料.pdf",
        confirmed_title="问题-年度待确认",
    )

    resp_2026 = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "2026",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp_2026.status_code == 200, resp_2026.text
    with zipfile.ZipFile(io.BytesIO(resp_2026.content)) as zf:
        names = zf.namelist()
        assert len(names) == 4
        combined = "\n".join(
            "\n".join(_read_xlsx_bytes(zf.read(n))["shared_strings"])
            for n in names
            if n.endswith(".xlsx")
        )
        assert "问题-2026预算" in combined
        assert "问题-2025决算" in combined
        assert "问题-2025预算" not in combined
        assert "问题-年度待确认" not in combined

    resp_unk = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "unknown",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp_unk.status_code == 200, resp_unk.text
    with zipfile.ZipFile(io.BytesIO(resp_unk.content)) as zf:
        names = zf.namelist()
        assert len(names) == 2
        xlsx_name = next(n for n in names if n.endswith(".xlsx"))
        assert "问题-年度待确认" in "\n".join(_read_xlsx_bytes(zf.read(xlsx_name))["shared_strings"])


def test_tier2_batch_export_city_level_and_missing_catalog_fallbacks(
    export_env: ExportHarness,
) -> None:
    city_dept = export_env.orgs["city_dept"]
    export_env.seed_material(
        job_id="job-city-dept",
        org_id=city_dept.id,
        org_name=city_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="市教委2026预算.pdf",
    )
    export_env.seed_material(
        job_id="job-slot-fallback",
        org_id="uncataloged-org-1",
        org_name="崇明区水务局",
        fiscal_year=2026,
        report_kind="budget",
        filename="崇明水务2026预算.pdf",
        jurisdiction_name="崇明区",
        department_name="崇明区水务局",
        link_to_org=False,
    )
    export_env.seed_material(
        job_id="job-default-fallback",
        org_id="uncataloged-org-2",
        org_name="",
        fiscal_year=2026,
        report_kind="budget",
        filename="无归属材料.pdf",
        link_to_org=False,
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "all",
            "org_id": None,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 6
        assert any(n.startswith("上海市/上海市教育委员会/") for n in names)
        assert any(n.startswith("崇明区/崇明区水务局/") for n in names)
        assert any(n.startswith("未分区域/未归属部门/") for n in names)


def test_tier2_batch_export_path_sanitization_and_collision_deduplication(
    export_env: ExportHarness,
) -> None:
    dist_pt = export_env.orgs["dist_pt"]
    dirty_dept = export_env.add_org(
        "dirty_dept",
        "dept-dirty",
        '../危险:部门*?"<>|名 称',
        "department",
        dist_pt.id,
    )
    export_env.seed_material(
        job_id="aaaa1111bbbb",
        org_id=dirty_dept.id,
        org_name=dirty_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="duplicate-1.pdf",
        confirmed_title="重名材料问题一",
    )
    export_env.seed_material(
        job_id="cccc2222dddd",
        org_id=dirty_dept.id,
        org_name=dirty_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="duplicate-2.pdf",
        confirmed_title="重名材料问题二",
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": dirty_dept.id,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 4
        assert len(set(names)) == 4
        for arcname in names:
            parts = arcname.split("/")
            assert ".." not in parts
            for bad_char in ("\\", ":", "*", "?", '"', "<", ">", "|"):
                assert bad_char not in arcname
        assert any("cccc2222" in n or "aaaa1111" in n for n in names)


def test_tier2_auth_401_403_404_and_422_error_contracts(
    export_env: ExportHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    pt_dept = export_env.orgs["pt_dept"]
    ja_dept = export_env.orgs["ja_dept"]
    dist_ja = export_env.orgs["dist_ja"]

    export_env.seed_material(
        job_id="job-ja-rbac",
        org_id=ja_dept.id,
        org_name=ja_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="ja-rbac.pdf",
    )

    # 401 when invalid session token provided
    resp_invalid_token = export_env.client.post(
        "/api/reports/batch-export",
        headers=export_env.auth_headers("invalid-token"),
        json={"scope_type": "all"},
    )
    assert resp_invalid_token.status_code == 401

    resp_dl_invalid_token = export_env.client.get(
        "/api/reports/download?job_id=job-ja-rbac&format=zip",
        headers=export_env.auth_headers("invalid-token"),
    )
    assert resp_dl_invalid_token.status_code == 401

    # 401 when TESTING=false and session token omitted
    with monkeypatch.context() as mp:
        mp.setenv("TESTING", "false")
        resp_no_token = export_env.client.post(
            "/api/reports/batch-export",
            json={"scope_type": "all"},
        )
        assert resp_no_token.status_code == 401

        resp_dl_no_token = export_env.client.get(
            "/api/reports/download?job_id=job-ja-rbac&format=zip",
        )
        assert resp_dl_no_token.status_code == 401

    # 403 for scoped non-admin user accessing out-of-scope org/region/job
    pt_token = export_env.create_scoped_user("pt_reviewer", "PtPass123!", [pt_dept.id])
    resp_403_org = export_env.client.post(
        "/api/reports/batch-export",
        headers=export_env.auth_headers(pt_token),
        json={"scope_type": "department", "org_id": ja_dept.id},
    )
    assert resp_403_org.status_code == 403

    resp_403_region = export_env.client.post(
        "/api/reports/batch-export",
        headers=export_env.auth_headers(pt_token),
        json={
            "scope_type": "all",
            "management_scope": "district",
            "management_region": dist_ja.id,
        },
    )
    assert resp_403_region.status_code == 403

    resp_403_job = export_env.client.get(
        "/api/reports/download?job_id=job-ja-rbac&format=zip",
        headers=export_env.auth_headers(pt_token),
    )
    assert resp_403_job.status_code == 403

    # 404 unknown org_id and unknown job_id
    resp_404_org = export_env.client.post(
        "/api/reports/batch-export",
        json={"scope_type": "department", "org_id": "non-existent-org"},
    )
    assert resp_404_org.status_code == 404

    resp_404_job = export_env.client.get(
        "/api/reports/download?job_id=non-existent-job-id&format=zip"
    )
    assert resp_404_job.status_code == 404

    # 422 invalid format & invalid batch-export enums
    resp_422_fmt = export_env.client.get("/api/reports/download?job_id=job-ja-rbac&format=rar")
    assert resp_422_fmt.status_code == 422

    for bad_body in (
        {"scope_type": "invalid_scope"},
        {"kind": "invalid_kind"},
        {"management_scope": "invalid_mgmt"},
        {"report_category": "invalid_cat"},
    ):
        resp_422_body = export_env.client.post("/api/reports/batch-export", json=bad_body)
        assert resp_422_body.status_code == 422


def test_tier2_batch_export_trusts_ledger_over_stale_disk_status_json(
    export_env: ExportHarness,
) -> None:
    """Batch gate must reject ledger-invalidated items even if disk status.json says completed."""
    pt_dept = export_env.orgs["pt_dept"]
    ja_dept = export_env.orgs["ja_dept"]

    export_env.seed_material(
        job_id="job-stale-disk-completed",
        org_id=ja_dept.id,
        org_name=ja_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="ja-stale-disk.pdf",
        review_status="invalidated",
        disk_review_status="completed",
        apply_workflow=True,
        confirmed_title="磁盘残留已完成但台账已作废问题",
    )

    only_stale = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "department",
            "org_id": ja_dept.id,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert only_stale.status_code == 404, only_stale.text
    assert only_stale.json()["error"] == "no_completed_reports"

    export_env.seed_material(
        job_id="job-ledger-truly-completed",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="pt-truly-completed.pdf",
        review_status="completed",
        confirmed_title="台账真实已完成问题",
    )
    mixed_resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "all",
            "org_id": None,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert mixed_resp.status_code == 200, mixed_resp.text
    with zipfile.ZipFile(io.BytesIO(mixed_resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 2
        xlsx_name = next(n for n in names if n.endswith(".xlsx"))
        xlsx_text = "\n".join(_read_xlsx_bytes(zf.read(xlsx_name))["shared_strings"])
        assert "台账真实已完成问题" in xlsx_text
        assert "磁盘残留已完成但台账已作废问题" not in xlsx_text


def test_tier2_batch_export_unassigned_org_id_filter(
    export_env: ExportHarness,
) -> None:
    """POST /api/reports/batch-export with org_id='unassigned' exports only unresolved completed."""
    pt_dept = export_env.orgs["pt_dept"]
    export_env.seed_material(
        job_id="job-assigned-cataloged",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="cataloged.pdf",
        confirmed_title="已归属部门不应混入未归属导出",
    )
    export_env.seed_material(
        job_id="job-unassigned-completed",
        org_id="uncataloged-unassigned",
        org_name="未确认归属单位",
        fiscal_year=2026,
        report_kind="budget",
        filename="unassigned-done.pdf",
        jurisdiction_name="虹口区",
        department_name="虹口区财政局",
        link_to_org=False,
        mapping_required=True,
        confirmed_title="待确认归属但已完成复核问题",
    )
    export_env.seed_material(
        job_id="job-unassigned-pending",
        org_id="uncataloged-unassigned",
        org_name="未确认归属单位",
        fiscal_year=2025,
        report_kind="final",
        filename="unassigned-pending.pdf",
        review_status="pending",
        apply_workflow=False,
        link_to_org=False,
        mapping_required=True,
        confirmed_title="待确认归属且未复核不得导出",
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "all",
            "org_id": "unassigned",
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "",
            "kind": "all",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 2
        assert all(n.startswith("虹口区/虹口区财政局/") for n in names)
        xlsx_name = next(n for n in names if n.endswith(".xlsx"))
        pdf_name = next(n for n in names if n.endswith("_红框定位.pdf"))
        _assert_zip_pair_valid(
            zf,
            xlsx_name,
            pdf_name,
            expected_snippets=["待确认归属但已完成复核问题"],
            forbidden_snippets=[
                "已归属部门不应混入未归属导出",
                "待确认归属且未复核不得导出",
            ],
        )


# =============================================================================
# Tier 3 — Cross-Feature Combinations
# =============================================================================


def test_tier3_pairwise_filters_year_kind_category_scope_keyword(
    export_env: ExportHarness,
) -> None:
    pt_dept = export_env.orgs["pt_dept"]
    pt_unit = export_env.orgs["pt_unit"]
    city_dept = export_env.orgs["city_dept"]
    dist_pt = export_env.orgs["dist_pt"]

    export_env.seed_material(
        job_id="job-c-pt-dept-26b",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="普陀财政专项预算2026.pdf",
        subject_kind="department",
        material_scope="department_summary",
        confirmed_title="组合命中-普陀部门预算2026",
    )
    export_env.seed_material(
        job_id="job-c-pt-unit-25f",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2025,
        report_kind="final",
        filename="国库中心重点决算2025.pdf",
        subject_kind="unit",
        material_scope="unit_self",
        confirmed_title="组合命中-普陀单位决算2025",
    )
    export_env.seed_material(
        job_id="job-c-city-dept-26b",
        org_id=city_dept.id,
        org_name=city_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="市教委专项预算2026.pdf",
        subject_kind="department",
        material_scope="department_summary",
        confirmed_title="组合命中-市级部门预算2026",
    )
    export_env.seed_material(
        job_id="job-c-pt-dept-pending",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="普陀财政专项预算待复核2026.pdf",
        review_status="pending",
        apply_workflow=False,
    )

    # Combo 1: district + year=2026 + kind=final + report_category=units
    r1 = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "region",
            "org_id": dist_pt.id,
            "include_descendants": True,
            "management_scope": "district",
            "management_region": dist_pt.id,
            "report_category": "units",
            "year": "2026",
            "kind": "final",
            "keyword": "重点决算",
        },
    )
    assert r1.status_code == 200, r1.text
    with zipfile.ZipFile(io.BytesIO(r1.content)) as zf:
        names = zf.namelist()
        assert len(names) == 2
        xlsx_name = next(n for n in names if n.endswith(".xlsx"))
        text = "\n".join(_read_xlsx_bytes(zf.read(xlsx_name))["shared_strings"])
        assert "组合命中-普陀单位决算2025" in text
        assert "组合命中-普陀部门预算2026" not in text

    # Combo 2: city + year=2026 + kind=budget + keyword="专项预算"
    r2 = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "all",
            "org_id": None,
            "include_descendants": True,
            "management_scope": "city",
            "management_region": "",
            "report_category": "department",
            "year": "2026",
            "kind": "budget",
            "keyword": "专项预算",
        },
    )
    assert r2.status_code == 200, r2.text
    with zipfile.ZipFile(io.BytesIO(r2.content)) as zf:
        names = zf.namelist()
        assert len(names) == 2
        assert all(n.startswith("上海市/上海市教育委员会/") for n in names)


def test_tier3_scoped_user_all_scope_filters_only_visible_orgs(
    export_env: ExportHarness,
) -> None:
    pt_dept = export_env.orgs["pt_dept"]
    pt_unit = export_env.orgs["pt_unit"]
    ja_dept = export_env.orgs["ja_dept"]
    city_dept = export_env.orgs["city_dept"]

    export_env.seed_material(
        job_id="job-rbac-pt-dept",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2025,
        report_kind="final",
        filename="pt-dept-2025f.pdf",
        subject_kind="department",
        material_scope="department_summary",
    )
    export_env.seed_material(
        job_id="job-rbac-pt-unit",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2025,
        report_kind="final",
        filename="pt-unit-2025f.pdf",
        subject_kind="unit",
        material_scope="unit_self",
    )
    export_env.seed_material(
        job_id="job-rbac-ja-dept",
        org_id=ja_dept.id,
        org_name=ja_dept.name,
        fiscal_year=2025,
        report_kind="final",
        filename="ja-dept-2025f.pdf",
    )
    export_env.seed_material(
        job_id="job-rbac-city-dept",
        org_id=city_dept.id,
        org_name=city_dept.name,
        fiscal_year=2025,
        report_kind="final",
        filename="city-dept-2025f.pdf",
    )

    pt_token = export_env.create_scoped_user("pt_only", "PtOnly123!", [pt_dept.id])
    resp = export_env.client.post(
        "/api/reports/batch-export",
        headers=export_env.auth_headers(pt_token),
        json={
            "scope_type": "all",
            "org_id": None,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "2026",
            "kind": "final",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
        assert len(names) == 4
        assert not any("静安" in n or "教育委员会" in n for n in names)
        assert any("上海市普陀区财政局/" in n for n in names)
        assert any("普陀区国库收付中心/" in n for n in names)


def test_tier3_analysis_revision_validation_in_single_zip_export(
    export_env: ExportHarness,
) -> None:
    job_id = "job-rev-check"
    export_env.seed_material(
        job_id=job_id,
        org_id=export_env.orgs["pt_dept"].id,
        org_name="上海市普陀区财政局",
        fiscal_year=2026,
        report_kind="budget",
        filename="rev-check.pdf",
        analysis_revision="rev-e2e-1",
        write_revision_snapshot=True,
        confirmed_title="指定分析版本快照问题",
    )

    bad_rev = export_env.client.get(
        f"/api/reports/download?job_id={job_id}&format=zip&analysis_revision=../escape"
    )
    assert bad_rev.status_code == 422

    missing_rev = export_env.client.get(
        f"/api/reports/download?job_id={job_id}&format=zip&analysis_revision=rev-nonexistent"
    )
    assert missing_rev.status_code == 404

    ok_rev = export_env.client.get(
        f"/api/reports/download?job_id={job_id}&format=zip&analysis_revision=rev-e2e-1"
    )
    assert ok_rev.status_code == 200, ok_rev.text
    with zipfile.ZipFile(io.BytesIO(ok_rev.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 2
        _assert_zip_pair_valid(
            zf,
            next(n for n in names if n.endswith("公开检查报告.xlsx")),
            next(n for n in names if n.endswith("_红框定位.pdf")),
            expected_snippets=["指定分析版本快照问题"],
        )


# =============================================================================
# Tier 4 — Real-World Application Scenarios
# =============================================================================


def test_tier4_real_world_annual_multi_region_audit_and_single_plus_batch_export(
    export_env: ExportHarness,
) -> None:
    """Simulate a full municipal + district 2026 audit cycle across single and batch exports."""
    city_dept = export_env.orgs["city_dept"]
    city_unit = export_env.orgs["city_unit"]
    pt_dept = export_env.orgs["pt_dept"]
    pt_unit = export_env.orgs["pt_unit"]
    dist_pt = export_env.orgs["dist_pt"]

    export_env.seed_material(
        job_id="rw-city-dept-26b",
        org_id=city_dept.id,
        org_name=city_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="市教委2026部门预算.pdf",
        subject_kind="department",
        material_scope="department_summary",
        confirmed_title="市教委基本支出勾稽差异",
    )
    export_env.seed_material(
        job_id="rw-city-unit-25f",
        org_id=city_unit.id,
        org_name=city_unit.name,
        fiscal_year=2025,
        report_kind="final",
        filename="教育考试院2025单位决算.pdf",
        subject_kind="unit",
        material_scope="unit_self",
        confirmed_title="考试院三公经费说明缺车辆保有量",
    )
    export_env.seed_material(
        job_id="rw-pt-dept-26b",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="普陀财政局2026部门预算.pdf",
        subject_kind="department",
        material_scope="department_summary",
        confirmed_title="普陀财政预算政府采购分项差额",
    )
    export_env.seed_material(
        job_id="rw-pt-unit-25f",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2025,
        report_kind="final",
        filename="国库中心2025单位决算.pdf",
        subject_kind="unit",
        material_scope="unit_self",
        confirmed_title="国库中心决算空表说明对象不符",
    )
    export_env.seed_material(
        job_id="rw-pt-unit-pending",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="国库中心2026单位预算未复核.pdf",
        subject_kind="unit",
        material_scope="unit_self",
        review_status="in_progress",
        apply_workflow=False,
        confirmed_title="未完成复核问题不得泄漏",
    )

    # Step 1: Single zip download for unit material
    single_resp = export_env.client.get("/api/reports/download?job_id=rw-pt-unit-25f&format=zip")
    assert single_resp.status_code == 200, single_resp.text
    with zipfile.ZipFile(io.BytesIO(single_resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 2
        _assert_zip_pair_valid(
            zf,
            next(n for n in names if n.endswith(".xlsx")),
            next(n for n in names if n.endswith("_红框定位.pdf")),
            expected_snippets=["国库中心决算空表说明对象不符"],
        )

    # Step 2: District-wide 2026 annual batch export (contains 2026 budget + 2025 final only)
    pt_resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "region",
            "org_id": dist_pt.id,
            "include_descendants": True,
            "management_scope": "district",
            "management_region": dist_pt.id,
            "report_category": "all",
            "year": "2026",
            "kind": "all",
            "keyword": "",
        },
    )
    assert pt_resp.status_code == 200, pt_resp.text
    with zipfile.ZipFile(io.BytesIO(pt_resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 4
        xlsx_texts = "\n".join(
            "\n".join(_read_xlsx_bytes(zf.read(n))["shared_strings"])
            for n in names
            if n.endswith(".xlsx")
        )
        assert "普陀财政预算政府采购分项差额" in xlsx_texts
        assert "国库中心决算空表说明对象不符" in xlsx_texts
        assert "未完成复核问题不得泄漏" not in xlsx_texts


def test_tier4_real_world_mixed_lifecycle_and_rbac_supervisor_audit(
    export_env: ExportHarness,
) -> None:
    """Realistic multi-role audit: admin vs scoped dept user vs empty-filter 404 gate."""
    pt_dept = export_env.orgs["pt_dept"]
    ja_dept = export_env.orgs["ja_dept"]
    dist_pt = export_env.orgs["dist_pt"]

    export_env.seed_material(
        job_id="rw2-pt-done",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="pt-done.pdf",
        review_status="completed",
        confirmed_title="普陀区确认整改问题",
    )
    export_env.seed_material(
        job_id="rw2-pt-reopened",
        org_id=pt_dept.id,
        org_name=pt_dept.name,
        fiscal_year=2025,
        report_kind="final",
        filename="pt-reopened.pdf",
        review_status="invalidated",
        apply_workflow=False,
    )
    export_env.seed_material(
        job_id="rw2-ja-done",
        org_id=ja_dept.id,
        org_name=ja_dept.name,
        fiscal_year=2026,
        report_kind="budget",
        filename="ja-done.pdf",
        review_status="completed",
        confirmed_title="静安区确认整改问题",
    )

    pt_token = export_env.create_scoped_user("pt_supervisor", "PtSup123!", [pt_dept.id])

    # Scoped user succeeds on own department
    ok_resp = export_env.client.post(
        "/api/reports/batch-export",
        headers=export_env.auth_headers(pt_token),
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": True,
            "management_scope": "district",
            "management_region": dist_pt.id,
            "report_category": "all",
            "year": "2026",
            "kind": "budget",
            "keyword": "",
        },
    )
    assert ok_resp.status_code == 200, ok_resp.text
    with zipfile.ZipFile(io.BytesIO(ok_resp.content)) as zf:
        assert len(zf.namelist()) == 2
        xlsx_name = next(n for n in zf.namelist() if n.endswith(".xlsx"))
        assert "普陀区确认整改问题" in "\n".join(
            _read_xlsx_bytes(zf.read(xlsx_name))["shared_strings"]
        )

    # Scoped user requesting final (only invalidated exists) gets 404 no_completed_reports
    empty_resp = export_env.client.post(
        "/api/reports/batch-export",
        headers=export_env.auth_headers(pt_token),
        json={
            "scope_type": "department",
            "org_id": pt_dept.id,
            "include_descendants": True,
            "management_scope": "district",
            "management_region": dist_pt.id,
            "report_category": "all",
            "year": "2026",
            "kind": "final",
            "keyword": "",
        },
    )
    assert empty_resp.status_code == 404
    assert empty_resp.json()["error"] == "no_completed_reports"

    # Admin exports across all regions -> gets both 普陀区 and 静安区
    admin_token = export_env.login("admin", _ADMIN_PASSWORD)
    admin_resp = export_env.client.post(
        "/api/reports/batch-export",
        headers=export_env.auth_headers(admin_token),
        json={
            "scope_type": "all",
            "org_id": None,
            "include_descendants": True,
            "management_scope": "district",
            "management_region": "",
            "report_category": "all",
            "year": "2026",
            "kind": "budget",
            "keyword": "",
        },
    )
    assert admin_resp.status_code == 200, admin_resp.text
    with zipfile.ZipFile(io.BytesIO(admin_resp.content)) as zf:
        names = zf.namelist()
        assert len(names) == 4
        assert any(n.startswith("普陀区/上海市普陀区财政局/") for n in names)
        assert any(n.startswith("静安区/上海市静安区财政局/") for n in names)


def test_tier4_real_world_uncataloged_and_duplicate_reports_archive_integrity(
    export_env: ExportHarness,
) -> None:
    """Realistic historical reconciliation mixing cataloged orgs, fallbacks, and duplicate slots."""
    pt_unit = export_env.orgs["pt_unit"]
    export_env.seed_material(
        job_id="rw3-unit-a1111111",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2025,
        report_kind="final",
        filename="国库中心2025决算正本.pdf",
        subject_kind="unit",
        material_scope="unit_self",
        confirmed_title="正本决算表问题",
    )
    export_env.seed_material(
        job_id="rw3-unit-b2222222",
        org_id=pt_unit.id,
        org_name=pt_unit.name,
        fiscal_year=2025,
        report_kind="final",
        filename="国库中心2025决算更正版.pdf",
        subject_kind="unit",
        material_scope="unit_self",
        confirmed_title="更正版决算表问题",
    )
    export_env.seed_material(
        job_id="rw3-orphan-done",
        org_id="ext-org-999",
        org_name="外区临时专班",
        fiscal_year=2025,
        report_kind="final",
        filename="专班决算.pdf",
        jurisdiction_name="长宁区",
        department_name="长宁区财政局",
        link_to_org=False,
        confirmed_title="临时专班核实问题",
    )

    resp = export_env.client.post(
        "/api/reports/batch-export",
        json={
            "scope_type": "all",
            "org_id": None,
            "include_descendants": True,
            "management_scope": "all",
            "management_region": "",
            "report_category": "all",
            "year": "2026",
            "kind": "final",
            "keyword": "",
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 6
        assert len(set(names)) == 6
        assert any(n.startswith("长宁区/长宁区财政局/") for n in names)
        for xlsx_name in [n for n in names if n.endswith("公开检查报告.xlsx")]:
            parsed = _read_xlsx_bytes(zf.read(xlsx_name))
            assert parsed["sheet_names"] == ["整改意见", "公开情况检查表"]
        for pdf_name in [n for n in names if n.endswith("_红框定位.pdf")]:
            assert _FORBIDDEN_COPY not in pdf_name
            parsed_pdf = _read_pdf_bytes(zf.read(pdf_name))
            assert parsed_pdf["page_count"] >= 2
