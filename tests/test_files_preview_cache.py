from __future__ import annotations

import os
import time

import fitz
from fastapi.testclient import TestClient

os.environ.setdefault("TESTING", "true")

from api import runtime
from api.main import app
from api.routes import files as files_routes
from src.services.user_store import reset_user_store

API_KEY = os.getenv("GOVBUDGET_API_KEY", "change_me_to_a_strong_secret")
ADMIN_PASSWORD = "AdminPass123"


def _clear_preview_caches() -> None:
    with files_routes._PREVIEW_CACHE_LOCK:
        files_routes._PREVIEW_CACHE.clear()
        files_routes._PREVIEW_CACHE_BYTES = 0
    with files_routes._PAGE_GEOMETRY_CACHE_LOCK:
        files_routes._PAGE_GEOMETRY_CACHE.clear()


def test_render_preview_png_caches_and_invalidates_on_file_change(tmp_path, monkeypatch):
    _clear_preview_caches()
    pdf_path = tmp_path / "sample.pdf"
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_text((40, 60), "page one")
    doc.new_page(width=400, height=600).insert_text((40, 60), "page two")
    doc.save(pdf_path)
    doc.close()

    open_calls = 0
    real_open = fitz.open

    def counting_open(*args, **kwargs):
        nonlocal open_calls
        open_calls += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(fitz, "open", counting_open)

    first = files_routes._render_preview_png(pdf_path, page_number=1, bbox=None, padding=0.0, scale=1.6)
    second = files_routes._render_preview_png(pdf_path, page_number=1, bbox=None, padding=0.0, scale=1.6)
    assert first == second
    assert open_calls == 1

    # Touch / rewrite with extra text so mtime & size change -> cache must invalidate
    doc2 = real_open()
    doc2.new_page(width=400, height=600).insert_text((40, 60), "updated page one content")
    tmp_out = tmp_path / "sample_updated.pdf"
    doc2.save(tmp_out)
    doc2.close()
    tmp_out.replace(pdf_path)
    stat = pdf_path.stat()
    os.utime(pdf_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    third = files_routes._render_preview_png(pdf_path, page_number=1, bbox=None, padding=0.0, scale=1.6)
    assert open_calls == 2
    assert third


def test_preview_endpoint_returns_private_cache_header(tmp_path, monkeypatch):
    _clear_preview_caches()
    upload_root = tmp_path / "uploads"
    job_dir = upload_root / "job-preview-cache"
    job_dir.mkdir(parents=True)
    pdf_path = job_dir / "doc.pdf"
    doc = fitz.open()
    doc.new_page(width=400, height=600).insert_text((40, 60), "hello preview")
    doc.save(pdf_path)
    doc.close()

    runtime.write_json_file(
        job_dir / "status.json",
        {"job_id": "job-preview-cache", "status": "done", "created_by": "admin"},
    )
    monkeypatch.setenv("USER_FILE", str(tmp_path / "users.json"))
    monkeypatch.setenv("DEFAULT_ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setenv("JOB_QUEUE_ENABLED", "false")
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    reset_user_store()

    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            headers={"X-API-Key": API_KEY},
            json={"username": "admin", "password": ADMIN_PASSWORD},
        )
        assert login.status_code == 200
        token = login.json()["token"]
        resp = client.get(
            "/api/files/job-preview-cache/preview?page=1&scale=1.6&padding=0",
            headers={"X-API-Key": API_KEY, "X-Session-Token": token},
        )
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "private, max-age=300"
        assert resp.content.startswith(b"\x89PNG")
    reset_user_store()
