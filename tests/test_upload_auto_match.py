from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("TESTING", "true")

from api.main import app
from api import runtime
from api.routes import upload as upload_route
from src.services import org_matcher as org_matcher_module
from src.services import org_storage as org_storage_module

API_KEY = os.getenv("GOVBUDGET_API_KEY", "change_me_to_a_strong_secret")


def _pdf_bytes() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj\n"
        b"xref\n0 4\n0000000000 65535 f \n"
        b"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n0\n%%EOF\n"
    )


def _patch_runtime_state(tmp_path: Path, monkeypatch) -> None:
    upload_root = tmp_path / "uploads"
    upload_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    runtime._JOB_SUMMARY_CACHE.clear()

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(org_storage_module, "DATA_DIR", data_dir)
    monkeypatch.setattr(org_storage_module, "ORG_FILE", data_dir / "organizations.json")
    monkeypatch.setattr(org_storage_module, "LINKS_FILE", data_dir / "job_org_links.json")
    monkeypatch.setattr(org_storage_module, "_storage_instance", None)
    monkeypatch.setattr(org_matcher_module, "_matcher_instance", None)


def _headers() -> dict[str, str]:
    return {"X-API-Key": API_KEY}


def _create_org(
    name: str,
    level: str = "department",
    parent_id: str | None = None,
    keywords: list[str] | None = None,
) -> dict:
    storage = runtime.require_org_storage()
    org = runtime.Organization(
        id=runtime.Organization.generate_id(name, level),
        name=name,
        level=level,
        parent_id=parent_id,
        keywords=keywords or [name],
    )
    created = storage.add(org)
    return runtime.to_dict(created)



def _seed_historical_auto_binding(monkeypatch, org_id):
    """手动纠正/候选展示测试使用旧自动关联夹具，不借空白 PDF 绕过新的原件门禁。"""
    monkeypatch.setattr(upload_route, "_auto_match_organization",
                        lambda job_id, filename, user=None, preflight=None: runtime.set_job_organization(
                            job_id, org_id, match_type="auto", confidence=0.96))

def test_upload_auto_matches_organization_from_filename(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    org_id = _create_org("上海市普陀区民政局")["id"]

    # 文件名负责候选召回，原件封面提供独立主体和口径证据。
    monkeypatch.setattr(runtime, "extract_pdf_page_texts", lambda path, max_pages=8: [
        "上海市普陀区民政局\n2025年度部门预算"])
    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "上海市普陀区民政局2025年预算公开.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )

    assert upload.status_code == 200
    payload = upload.json()
    assert payload["organization_id"] == org_id
    assert payload["organization_name"] == "上海市普陀区民政局"
    assert payload["organization_match_type"] == "auto"
    assert payload["organization_match_confidence"] >= 0.6

    status = runtime.get_job_status_payload(payload["job_id"])
    assert status["organization_id"] == org_id
    assert status["organization_name"] == "上海市普陀区民政局"
    assert status["organization_level"] == "department"
    assert status["organization_match_type"] == "auto"

    link = runtime.require_org_storage().get_job_org(payload["job_id"])
    assert link is not None
    assert link.org_id == org_id
    assert link.match_type == "auto"


def test_auto_bound_duplicate_upload_is_rejected(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    org_id = _create_org("上海市普陀区民政局")["id"]
    monkeypatch.setattr(
        runtime, "extract_pdf_page_texts",
        lambda path, max_pages=8: ["上海市普陀区民政局\n2025年度部门预算"],
    )
    request = dict(
        headers=_headers(),
        files={
            "file": (
                "上海市普陀区民政局2025年预算公开.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    first = client.post("/api/documents/upload", **request)
    assert first.status_code == 200, first.text
    assert first.json()["organization_id"] == org_id

    second = client.post("/api/documents/upload", **request)
    assert second.status_code == 409
    assert "重复上传" in str(second.json()["detail"])
    links = json.loads((tmp_path / "data" / "job_org_links.json").read_text(encoding="utf-8"))
    assert len(links["links"]) == 1


def test_manual_association_overrides_auto_match(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    matched_org_id = _create_org("上海市普陀区民政局")["id"]
    override_org_id = _create_org("上海市普陀区财政局")["id"]

    _seed_historical_auto_binding(monkeypatch, matched_org_id)
    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "上海市普陀区民政局2025年预算公开.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]
    assert upload.json()["organization_id"] == matched_org_id
    assert upload.json()["organization_match_type"] == "auto"

    associate = client.post(
        f"/api/jobs/{job_id}/associate",
        json={"org_id": override_org_id},
        headers=_headers(),
    )
    assert associate.status_code == 200
    associate_payload = associate.json()
    assert associate_payload["organization_id"] == override_org_id
    assert associate_payload["organization_name"] == "上海市普陀区财政局"
    assert associate_payload["organization_match_type"] == "manual"
    assert associate_payload["organization_match_confidence"] == 1.0

    status = runtime.get_job_status_payload(job_id)
    assert status["organization_id"] == override_org_id
    assert status["organization_name"] == "上海市普陀区财政局"
    assert status["organization_match_type"] == "manual"
    assert status["organization_match_confidence"] == 1.0

    link = runtime.require_org_storage().get_job_org(job_id)
    assert link is not None
    assert link.org_id == override_org_id
    assert link.match_type == "manual"


def test_manual_association_uses_status_selected_original_when_annotated_pdf_exists(
    tmp_path: Path, monkeypatch
):
    """关联接口与运行时 canonical PDF 选择器保持同一口径。"""
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)
    target_org_id = _create_org("上海市普陀区财政局")["id"]

    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "unidentified-document.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]
    job_dir = runtime.UPLOAD_ROOT / job_id
    (job_dir / "annotated.pdf").write_bytes(b"derived annotation")

    associate = client.post(
        f"/api/jobs/{job_id}/associate",
        json={"org_id": target_org_id},
        headers=_headers(),
    )
    assert associate.status_code == 200
    assert associate.json()["organization_id"] == target_org_id


def test_manual_association_moves_job_between_organization_job_lists(
    tmp_path: Path, monkeypatch
):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    original_org_id = _create_org("上海市普陀区民政局")["id"]
    target_org_id = _create_org("上海市普陀区财政局")["id"]

    _seed_historical_auto_binding(monkeypatch, original_org_id)
    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "上海市普陀区民政局2025年预算公开.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]
    assert upload.json()["organization_id"] == original_org_id

    original_jobs_before = client.get(f"/api/organizations/{original_org_id}/jobs")
    assert original_jobs_before.status_code == 200
    assert any(item["job_id"] == job_id for item in original_jobs_before.json()["jobs"])

    target_jobs_before = client.get(f"/api/organizations/{target_org_id}/jobs")
    assert target_jobs_before.status_code == 200
    assert all(item["job_id"] != job_id for item in target_jobs_before.json()["jobs"])

    associate = client.post(
        f"/api/jobs/{job_id}/associate",
        json={"org_id": target_org_id},
        headers=_headers(),
    )
    assert associate.status_code == 200

    original_jobs_after = client.get(f"/api/organizations/{original_org_id}/jobs")
    assert original_jobs_after.status_code == 200
    assert all(item["job_id"] != job_id for item in original_jobs_after.json()["jobs"])

    target_jobs_after = client.get(f"/api/organizations/{target_org_id}/jobs")
    assert target_jobs_after.status_code == 200
    moved_job = next(
        item for item in target_jobs_after.json()["jobs"] if item["job_id"] == job_id
    )
    assert moved_job["organization_id"] == target_org_id
    assert moved_job["organization_name"] == "上海市普陀区财政局"
    assert moved_job["organization_match_type"] == "manual"


def test_job_org_suggestions_returns_current_and_candidates(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    matched_org_id = _create_org("上海市普陀区民政局")["id"]
    _create_org("上海市普陀区财政局")
    _create_org("上海市普陀区教育局")

    _seed_historical_auto_binding(monkeypatch, matched_org_id)
    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "上海市普陀区民政局2025年预算公开.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]

    suggestions_resp = client.get(
        f"/api/jobs/{job_id}/org-suggestions?top_n=3",
        headers=_headers(),
    )
    assert suggestions_resp.status_code == 200
    payload = suggestions_resp.json()

    assert payload["job_id"] == job_id
    assert payload["current"] is not None
    assert payload["current"]["organization"]["id"] == matched_org_id
    assert payload["current"]["match_type"] == "auto"
    assert payload["current"]["confidence"] >= 0.6
    assert len(payload["suggestions"]) >= 1
    assert payload["suggestions"][0]["organization"]["id"] == matched_org_id


def test_batch_rematch_preview_and_apply_updates_auto_association(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    wrong_org_id = _create_org("涓婃捣甯傛櫘闄€鍖烘皯鏀垮眬")["id"]
    correct_org_id = _create_org("涓婃捣甯傛櫘闄€鍖鸿储鏀垮眬")["id"]

    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "涓婃捣甯傛櫘闄€鍖鸿储鏀垮眬2025骞撮绠楀叕寮€.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200
    job_id = upload.json()["job_id"]

    runtime.set_job_organization(job_id, wrong_org_id, match_type="auto", confidence=0.82)

    storage = runtime.require_org_storage()
    correct_org = storage.get_by_id(correct_org_id)
    assert correct_org is not None

    class _FakeMatcher:
        def match(self, filename: str, first_page_text: str = ""):
            _ = (filename, first_page_text)
            return correct_org, 0.96

        def suggest_matches(self, filename: str, first_page_text: str = "", top_n: int = 5, **kwargs):
            _ = (filename, first_page_text, top_n)
            return [(correct_org, 0.96)]

    monkeypatch.setattr(org_matcher_module, "_matcher_instance", _FakeMatcher())

    monkeypatch.setattr(runtime, "extract_pdf_page_texts", lambda path, max_pages=8: [
        correct_org.name + "\n2025年度部门决算"])
    preview = client.post(
        "/api/jobs/rematch-organizations",
        headers=_headers(),
        json={"dry_run": True, "minimum_confidence": 0.6},
    )
    assert preview.status_code == 200, preview.text
    preview_payload = preview.json()
    assert preview_payload["status"] == "preview"
    assert preview_payload["candidate_count"] == 1
    assert preview_payload["updated_count"] == 0
    candidate = preview_payload["matches"][0]
    assert candidate["job_id"] == job_id
    assert candidate["action"] == "reassociate"
    assert candidate["current"]["organization_id"] == wrong_org_id
    assert candidate["suggested"]["organization_id"] == correct_org_id
    assert candidate["suggested"]["confidence"] == 0.96

    apply_resp = client.post(
        "/api/jobs/rematch-organizations",
        headers=_headers(),
        json={"dry_run": False, "minimum_confidence": 0.6},
    )
    assert apply_resp.status_code == 200, apply_resp.text
    apply_payload = apply_resp.json()
    assert apply_payload["status"] == "applied"
    assert apply_payload["candidate_count"] == 1
    assert apply_payload["updated_count"] == 1

    status_payload = runtime.get_job_status_payload(job_id)
    assert status_payload["organization_id"] == correct_org_id
    assert status_payload["organization_match_type"] == "auto"
    assert status_payload["organization_match_confidence"] == 0.96

    link = runtime.require_org_storage().get_job_org(job_id)
    assert link is not None
    assert link.org_id == correct_org_id
    assert link.match_type == "auto"


def test_preflight_extracts_unit_budget_cover_metadata(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    department = _create_org("上海市普陀区人民政府石泉路街道办事处")
    unit = _create_org(
        "上海市普陀区人民政府石泉路街道办事处（本级）",
        level="unit",
        parent_id=department["id"],
        keywords=[
            "上海市普陀区人民政府石泉路街道办事处（本级）",
            "上海市普陀区人民政府石泉路街道办事处",
            "石泉路街道办事处本级",
        ],
    )

    monkeypatch.setattr(
        runtime,
        "extract_pdf_page_texts_from_bytes",
        lambda content, max_pages=3: [
            "\n".join(
                [
                    "上海市普陀区2026年区级单位预算",
                    "预算单位：上海市普陀区人民政府石泉路街道办事处（本级）",
                ]
            )
        ],
    )

    response = client.post(
        "/api/documents/preflight",
        headers=_headers(),
        files={
            "file": (
                "generic.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["report_year"] == 2026
    assert payload["doc_type"] == "dept_budget"
    assert payload["report_kind"] == "budget"
    assert payload["scope_hint"] == "unit"
    assert payload["cover_title"] == "上海市普陀区2026年区级单位预算"
    assert payload["cover_org_name"] == "上海市普陀区人民政府石泉路街道办事处（本级）"
    assert payload["cover_org_label"] == "预算单位"
    assert payload["current"]["organization_id"] == unit["id"]
    assert payload["current"]["organization_name"] == unit["name"]
    assert payload["current"]["level"] == "unit"
    assert payload["current"]["department_id"] == department["id"]
    assert payload["current"]["department_name"] == department["name"]
    assert payload["current"]["match_basis"] == "cover_field"


def test_preflight_extracts_department_budget_cover_metadata(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    department = _create_org("上海市普陀区人民政府石泉路街道办事处")
    _create_org(
        "上海市普陀区人民政府石泉路街道办事处（本级）",
        level="unit",
        parent_id=department["id"],
    )

    monkeypatch.setattr(
        runtime,
        "extract_pdf_page_texts_from_bytes",
        lambda content, max_pages=3: [
            "\n".join(
                [
                    "上海市普陀区2026年区级部门预算",
                    "预算主管部门：上海市普陀区人民政府石泉路街道办事处",
                ]
            )
        ],
    )

    response = client.post(
        "/api/documents/preflight",
        headers=_headers(),
        files={
            "file": (
                "generic.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["report_year"] == 2026
    assert payload["doc_type"] == "dept_budget"
    assert payload["report_kind"] == "budget"
    assert payload["scope_hint"] == "department"
    assert payload["cover_title"] == "上海市普陀区2026年区级部门预算"
    assert payload["cover_org_name"] == "上海市普陀区人民政府石泉路街道办事处"
    assert payload["cover_org_label"] == "预算主管部门"
    assert payload["current"]["organization_id"] == department["id"]
    assert payload["current"]["organization_name"] == department["name"]
    assert payload["current"]["level"] == "department"
    assert payload["current"]["department_id"] == department["id"]
    assert payload["current"]["department_name"] == department["name"]
    assert payload["current"]["match_basis"] == "cover_field"


def test_upload_backfills_preflight_metadata_and_rejects_conflicting_year(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)
    monkeypatch.setattr(
        runtime,
        "extract_pdf_page_texts_from_bytes",
        lambda content, max_pages=3: ["上海市普陀区人民政府办公室2024年度部门决算"],
    )

    uploaded = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={"file": ("report.pdf", io.BytesIO(_pdf_bytes()), "application/pdf")},
    )
    assert uploaded.status_code == 200, uploaded.text
    payload = uploaded.json()
    assert payload["fiscal_year"] == "2024"
    assert payload["doc_type"] == "dept_final"
    assert payload["report_kind"] == "final"

    conflict = client.post(
        "/api/documents/upload",
        headers=_headers(),
        data={"fiscal_year": "2025", "doc_type": "dept_final"},
        files={"file": ("another.pdf", io.BytesIO(_pdf_bytes()), "application/pdf")},
    )
    assert conflict.status_code == 422
    assert conflict.json()["detail"]["error"] == "report_year_conflict"


def test_upload_auto_match_prefers_cover_org_name_over_filename_only_match(tmp_path: Path, monkeypatch):
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    wrong_org = _create_org("上海市普陀区财政局")
    correct_org = _create_org("上海市普陀区人民政府石泉路街道办事处")
    storage = runtime.require_org_storage()
    correct_org_record = storage.get_by_id(correct_org["id"])
    wrong_org_record = storage.get_by_id(wrong_org["id"])
    assert correct_org_record is not None
    assert wrong_org_record is not None

    monkeypatch.setattr(
        runtime,
        "extract_pdf_page_texts",
        lambda pdf_path, max_pages=3: [
            "\n".join(
                [
                    "上海市普陀区2026年区级部门预算",
                    "预算主管部门：上海市普陀区人民政府石泉路街道办事处",
                ]
            )
        ],
    )

    class _FakeMatcher:
        def __init__(self):
            self.calls: list[tuple[str, str, int]] = []

        def suggest_matches(self, filename: str, first_page_text: str = "", top_n: int = 5, **kwargs):
            self.calls.append((filename, first_page_text, top_n))
            if filename == "上海市普陀区人民政府石泉路街道办事处":
                return [(correct_org_record, 0.97)]
            return [(wrong_org_record, 0.93)]

    fake_matcher = _FakeMatcher()
    monkeypatch.setattr(upload_route, "get_org_matcher", lambda: fake_matcher)

    response = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "2026年度预算公开.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["organization_id"] == correct_org["id"]
    assert payload["organization_name"] == correct_org["name"]
    assert fake_matcher.calls
    assert fake_matcher.calls[0][0] == "上海市普陀区人民政府石泉路街道办事处"


def test_preflight_rejects_oversized_upload_before_buffering(tmp_path: Path, monkeypatch):
    """Oversized bodies must be rejected with 413 while reading, before the
    full payload is buffered in memory for cover inspection."""
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    original_limit = runtime.MAX_UPLOAD_MB
    monkeypatch.setattr(runtime, "MAX_UPLOAD_MB", 1)
    try:
        oversize = b"%PDF-1.4\n" + b"x" * (2 * 1024 * 1024)
        response = client.post(
            "/api/documents/preflight",
            headers=_headers(),
            files={"file": ("oversize.pdf", io.BytesIO(oversize), "application/pdf")},
        )
        assert response.status_code == 413, response.text
        assert "1MB" in response.text
    finally:
        monkeypatch.setattr(runtime, "MAX_UPLOAD_MB", original_limit)


def test_upload_real_final_account_pdf_without_doc_type_succeeds(tmp_path: Path, monkeypatch):
    """修复 A 回归（真实材料实测）：决算 PDF 不携带 doc_type 上传必须成功。

    背景：上传中心旧实现把批量预设 docType 预填为 dept_budget，上传决算
    材料时前端会替用户提交"部门预算"。修复后前端在识别不到且未预设时整个
    不发送 doc_type，由后端按封面识别——本用例用仓库自带的真实决算样本
    （samples/good/上海市普陀区财政局2024年度部门决算.pdf，25 页）端到端
    验证这条链路：preflight 识别 + upload 落库均为 dept_final / final / 2024。
    """
    sample = (
        Path(__file__).resolve().parents[1]
        / "samples"
        / "good"
        / "上海市普陀区财政局2024年度部门决算.pdf"
    )
    if not sample.is_file():
        pytest.skip(f"real sample not available: {sample}")
    pdf_bytes = sample.read_bytes()

    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    # preflight（不传 doc_type，与前端 runPreflight 的请求形态一致）
    preflight = client.post(
        "/api/documents/preflight",
        headers=_headers(),
        files={"file": (sample.name, io.BytesIO(pdf_bytes), "application/pdf")},
    )
    assert preflight.status_code == 200, preflight.text
    preflight_payload = preflight.json()
    assert preflight_payload["doc_type"] == "dept_final"
    assert preflight_payload["report_kind"] == "final"
    assert preflight_payload["report_year"] == 2024

    # upload：不带 doc_type / fiscal_year 表单字段（前端 null 语义 = 不发送）
    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={"file": (sample.name, io.BytesIO(pdf_bytes), "application/pdf")},
    )
    assert upload.status_code == 200, upload.text
    uploaded = upload.json()
    assert uploaded["doc_type"] == "dept_final", uploaded
    assert uploaded["report_kind"] == "final", uploaded
    assert uploaded["fiscal_year"] == "2024", uploaded


def test_duplicate_check_uses_lightweight_job_meta_sidecar(tmp_path: Path, monkeypatch):
    """查重不得每次解析全部历史 status.json；sidecar 回填后应独立于大文件生效。"""
    _patch_runtime_state(tmp_path, monkeypatch)
    job_dir = runtime.UPLOAD_ROOT / "job-sidecar"
    job_dir.mkdir(parents=True)
    status = {
        "job_id": "job-sidecar",
        "status": "done",
        "checksum": "checksum-sidecar",
        "organization_id": "org-sidecar",
        "fiscal_year": "2025",
        "doc_type": "budget",
        "filename": "sidecar.pdf",
    }
    runtime.write_json_file(job_dir / "status.json", status)

    duplicate = runtime.find_duplicate_upload(
        checksum="checksum-sidecar",
        organization_id="org-sidecar",
        fiscal_year="2025",
        doc_type="budget",
    )
    assert duplicate is not None
    assert duplicate["job_id"] == "job-sidecar"
    meta_path = runtime.get_job_meta_path(job_dir)
    assert meta_path.exists()

    # 把 status.json 换成不再包含查重字段的内容；仍能命中说明读的是 sidecar。
    runtime.write_json_file(job_dir / "status.json", {"job_id": "job-sidecar", "status": "done"})
    duplicate = runtime.find_duplicate_upload(
        checksum="checksum-sidecar",
        organization_id="org-sidecar",
        fiscal_year="2025",
        doc_type="budget",
    )
    assert duplicate is not None
    assert duplicate["job_id"] == "job-sidecar"

    # 组织绑定变化时 sidecar 必须跟着更新，否则查重会漏掉新归属。
    runtime.merge_job_status(job_dir, {"organization_id": "org-sidecar-new"})
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["organization_id"] == "org-sidecar-new"


def test_upload_can_enqueue_analysis_in_same_request(tmp_path: Path, monkeypatch):
    """上传接口 enqueue=true 时应在返回前完成首次入队，前端无需再单独调 analyze。"""
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)
    calls: list[tuple[str, dict]] = []

    async def fake_start_analysis(job_id: str, body: dict | None = None):
        calls.append((job_id, dict(body or {})))
        return {"job_id": job_id, "status": "started", "dispatch": "test"}

    monkeypatch.setattr(runtime, "start_analysis", fake_start_analysis)

    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        data={"enqueue": "true", "use_ai_assist": "false"},
        files={
            "file": (
                "enqueue_budget_2025.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )

    assert upload.status_code == 200, upload.text
    payload = upload.json()
    assert payload["analysis"]["started"] is True
    assert payload["analysis"]["dispatch"] == "test"
    assert calls == [
        (
            payload["job_id"],
            {
                "mode": "dual",
                "use_local_rules": True,
                "use_ai_assist": "false",
            },
        )
    ]


def test_unknown_org_upload_auto_registers_and_binds_without_blocking(
    tmp_path: Path, monkeypatch
):
    """组织库未收录的新单位 PDF 上传时，直接按原件单位名建档绑定，不阻断入队。"""
    _patch_runtime_state(tmp_path, monkeypatch)
    client = TestClient(app)

    monkeypatch.setattr(
        runtime,
        "extract_pdf_page_texts",
        lambda path, max_pages=8: ["上海市普陀区新设测试中心\n2025年度单位预算"],
    )
    upload = client.post(
        "/api/documents/upload",
        headers=_headers(),
        files={
            "file": (
                "上海市普陀区新设测试中心2025年预算公开.pdf",
                io.BytesIO(_pdf_bytes()),
                "application/pdf",
            )
        },
    )
    assert upload.status_code == 200, upload.text
    payload = upload.json()
    org_id = payload["organization_id"]
    assert org_id
    assert payload["organization_name"] == "上海市普陀区新设测试中心（本级）"
    assert payload["organization_match_type"] == "auto_registered"

    storage = runtime.require_org_storage()
    created_org = storage.get_by_id(org_id)
    assert created_org is not None
    assert created_org.name == "上海市普陀区新设测试中心（本级）"
    assert created_org.level == "unit"

    # 详情与列表摘要都要带出层级，前端才能把文种写成“单位预算”而不是“部门预算”。
    status = runtime.get_job_status_payload(payload["job_id"])
    assert status["organization_level"] == "unit"
    summary = runtime.collect_job_summary(runtime.UPLOAD_ROOT / payload["job_id"])
    assert summary["organization_level"] == "unit"

