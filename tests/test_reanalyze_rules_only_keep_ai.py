"""仅重跑规则并保留已保存大模型结果（check_method=rules_only_keep_ai）测试。"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fitz
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api import main as api_main
from api import runtime
from src.schemas.issues import AnalysisConfig, IssueItem, JobContext
from src.services import ai_model_settings as settings
from src.services import analyze_dual
from src.services import reanalyze_inheritance as inheritance
from src.services.ai_resume import read_archived_reusable_ai, saved_reusable_ai
from src.services.legacy_history_guard import archive_before_reanalysis


def _profile(profile_id: str = "model-a", **overrides) -> settings.ModelProfile:
    base = {
        "id": profile_id,
        "name": f"模型{profile_id}",
        "provider_type": "openai_compat",
        "base_url": "https://example.com/v1",
        "model": "test-model",
        "api_key": "sk-test",
    }
    base.update(overrides)
    return settings.ModelProfile.model_validate(base)


def _save_settings(tmp_path, monkeypatch, *, enabled=True, default_use_ai=False,
                   active="model-a", profiles=None) -> None:
    monkeypatch.setenv("AI_MODEL_SETTINGS_PATH", str(tmp_path / "ai-settings.json"))
    settings.save_settings(settings.ModelSettingsUpdate(
        enabled=enabled,
        default_use_ai=default_use_ai,
        active_profile_id=active if enabled else None,
        profiles=profiles if profiles is not None else [_profile()],
    ))


def _make_pdf_bytes(text: str = "Test Final Disclosure") -> tuple[bytes, str]:
    doc = fitz.open()
    try:
        p1 = doc.new_page()
        p1.insert_text((72, 72), f"{text} cover 2025")
        p2 = doc.new_page()
        p2.insert_text((72, 72), f"{text} section 5 details")
        raw = doc.tobytes()
    finally:
        doc.close()
    return raw, hashlib.sha256(raw).hexdigest()


def _sample_ai_finding(fid: str = "ai-1", page: int = 2) -> dict:
    return {
        "id": fid,
        "source": "ai",
        "rule_id": "AI-DESC-001",
        "severity": "medium",
        "title": "原因解释不充分",
        "message": "仅写按实支出，未说明具体变动项目",
        "suggestion": "补充具体增减项目明细原因",
        "page_number": page,
        "location": {"page": page},
        "evidence": [{"page": page, "text": "按实支出"}],
        "tags": ["AI-DESC", "explanation_insufficient"],
    }


def _make_dual_job(
    upload_root: Path,
    name: str = "job-1",
    *,
    ai_state: str = "succeeded",
    ai_findings: list | None = None,
    with_coverage: bool = True,
    review_status: str | None = None,
) -> Path:
    directory = upload_root / name
    directory.mkdir(parents=True, exist_ok=True)
    raw, pdf_sha = _make_pdf_bytes(name)
    (directory / "source.pdf").write_bytes(raw)
    findings = [_sample_ai_finding()] if ai_findings is None else ai_findings
    meta: dict = {
        "ai_execution": {
            "version": 1,
            "requested": True,
            "state": ai_state,
            "attempts": 2,
            "provider": "managed",
            "model": "deepseek-chat",
        },
        "provider_stats": [{"provider_used": "managed", "model_used": "deepseek-chat", "error": None}],
        "ai_configuration": {"id": "model-a", "name": "模型A", "model": "deepseek-chat", "revision": 1},
        "tokens": {"prompt": 1200, "completion": 300},
        "ai_window_errors": [],
    }
    if with_coverage:
        meta["ai_coverage"] = {
            "status": "partial" if ai_state == "degraded" else "complete",
            "source_pdf_sha256": pdf_sha,
            "planned_calls": 4,
            "succeeded_calls": 3 if ai_state == "degraded" else 4,
        }
    payload = {
        "job_id": name,
        "filename": "source.pdf",
        "checksum": pdf_sha,
        "status": "review_required",
        "analysis_revision": f"rev-{name}-1",
        "report_kind": "final",
        "mode": "dual",
        "use_local_rules": True,
        "use_ai_assist": True,
        "ai_profile_id": "model-a",
        "ai_configuration": meta["ai_configuration"],
        "result": {
            "summary": "",
            "ai_findings": findings,
            "rule_findings": [{"id": "old-rule-1", "source": "rule", "rule_id": "CMM-010", "severity": "warn",
                               "title": "旧规则", "message": "旧规则", "location": {"page": 2}, "evidence": []}],
            "merged": {"merged_ids": [], "candidate_issue_ids": [], "merge_policy_version": "v1", "relations": []},
            "meta": meta,
        },
    }
    if review_status is not None:
        payload["review_status"] = review_status
    (directory / "status.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return directory


# ---------------------------------------------------------------------------
# 1. saved_reusable_ai / read_archived_reusable_ai
# ---------------------------------------------------------------------------

def test_saved_reusable_ai_accepts_complete_degraded_and_zero_finding_succeeded(tmp_path):
    d1 = _make_dual_job(tmp_path, "j-complete", ai_state="succeeded")
    st1 = json.loads((d1 / "status.json").read_text())
    r1 = saved_reusable_ai(st1)
    assert r1 is not None
    assert r1["mode"] == "reuse_only"
    assert len(r1["ai_issues"]) == 1
    assert r1["source_revision"] == "rev-j-complete-1"
    assert r1["prior_tokens"] == {"prompt": 1200, "completion": 300}

    d2 = _make_dual_job(tmp_path, "j-degraded", ai_state="degraded")
    assert saved_reusable_ai(json.loads((d2 / "status.json").read_text())) is not None

    d3 = _make_dual_job(tmp_path, "j-zero", ai_state="succeeded", ai_findings=[])
    r3 = saved_reusable_ai(json.loads((d3 / "status.json").read_text()))
    assert r3 is not None and r3["ai_issues"] == []


def test_saved_reusable_ai_rejects_failed_or_rule_only_or_tampered_archive(tmp_path):
    d_fail = _make_dual_job(tmp_path, "j-fail", ai_state="failed", ai_findings=[])
    assert saved_reusable_ai(json.loads((d_fail / "status.json").read_text())) is None

    d_rule = _make_dual_job(tmp_path, "j-rule", ai_state="not_requested", ai_findings=[])
    assert saved_reusable_ai(json.loads((d_rule / "status.json").read_text())) is None

    d_good = _make_dual_job(tmp_path, "j-arch")
    arch = archive_before_reanalysis(d_good, set())
    loaded = read_archived_reusable_ai(d_good, arch["archive_sha256"])
    assert loaded["source_revision"] == "rev-j-arch-1"

    archived_status = d_good / "preserved_analyses" / arch["archive_sha256"] / "status.json"
    archived_status.write_text('{"tampered":true}', encoding="utf-8")
    with pytest.raises(ValueError, match="指纹不一致"):
        read_archived_reusable_ai(d_good, arch["archive_sha256"])


# ---------------------------------------------------------------------------
# 2. resolve_check_method / build_options_preview
# ---------------------------------------------------------------------------

def test_resolve_check_method_and_options_preview_keep_ai(tmp_path, monkeypatch):
    _save_settings(tmp_path, monkeypatch)
    d_good = _make_dual_job(tmp_path, "j-opt")
    resolved = inheritance.resolve_check_method(
        {"check_method": "rules_only_keep_ai"},
        json.loads((d_good / "status.json").read_text()),
        d_good,
    )
    assert resolved["check_method"] == "rules_only_keep_ai"
    assert resolved["mode"] == "dual"
    assert resolved["use_local_rules"] is True
    assert resolved["use_ai_assist"] is True

    with pytest.raises(inheritance.InheritanceError) as exc:
        inheritance.resolve_check_method(
            {"check_method": "rules_only_keep_ai", "use_ai_assist": False}, {}, d_good
        )
    assert exc.value.status_code == 422

    preview = inheritance.build_options_preview(d_good, json.loads((d_good / "status.json").read_text()))
    assert preview["keep_ai"]["available"] is True
    assert preview["keep_ai"]["ai_findings_count"] == 1
    assert preview["keep_ai"]["source_revision"] == "rev-j-opt-1"

    d_empty = _make_dual_job(tmp_path, "j-none", ai_state="not_requested", ai_findings=[])
    preview_empty = inheritance.build_options_preview(d_empty, json.loads((d_empty / "status.json").read_text()))
    assert preview_empty["keep_ai"]["available"] is False
    assert "没有可复用" in preview_empty["keep_ai"]["message"]


# ---------------------------------------------------------------------------
# 3. runtime.reanalyze_job / reanalyze_all_jobs
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reanalyze_job_rules_only_keep_ai_runs_without_llm_key(tmp_path, monkeypatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "_pipeline_runner", AsyncMock())
    monkeypatch.setenv("UPLOAD_DIR", str(upload_root))

    # 模型档案已停用/删除且无 LLM 密钥：仍可仅重跑规则并保留 AI！
    _save_settings(tmp_path, monkeypatch, enabled=False, active=None, profiles=[])
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))

    d = _make_dual_job(upload_root, "job-keep")
    (d / "annotated.pdf").write_bytes(b"stale")
    captured: list[tuple[str, dict, str | None]] = []

    async def fake_start(job_id, body=None, *, ai_resume_archive=None, ai_reuse_archive=None):
        captured.append((job_id, dict(body or {}), ai_reuse_archive))
        return {"job_id": job_id, "status": "started", "dispatch": "local_queue"}

    monkeypatch.setattr(runtime, "start_analysis", fake_start)
    result = await runtime.reanalyze_job("job-keep", {"check_method": "rules_only_keep_ai"})

    assert result["check_method"] == "rules_only_keep_ai"
    assert result["reuse_saved_ai"] is True
    assert result["preserved_ai_findings_count"] == 1
    assert result["source_revision"] == "rev-job-keep-1"
    assert not (d / "annotated.pdf").exists()
    assert len(captured) == 1
    assert captured[0][2] and len(captured[0][2]) == 64


@pytest.mark.asyncio
async def test_reanalyze_job_rules_only_keep_ai_rejects_missing_ai_or_pdf_change(tmp_path, monkeypatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    _save_settings(tmp_path, monkeypatch)

    _make_dual_job(upload_root, "job-noai", ai_state="not_requested", ai_findings=[])
    with pytest.raises(HTTPException) as exc1:
        await runtime.reanalyze_job("job-noai", {"check_method": "rules_only_keep_ai"})
    assert exc1.value.status_code == 409

    d_mismatch = _make_dual_job(upload_root, "job-changed-pdf")
    (d_mismatch / "source.pdf").write_bytes(b"%PDF-1.4 mutated")
    with pytest.raises(HTTPException) as exc2:
        await runtime.reanalyze_job("job-changed-pdf", {"check_method": "rules_only_keep_ai"})
    assert exc2.value.status_code == 409
    assert "指纹不一致" in str(exc2.value.detail)


@pytest.mark.asyncio
async def test_batch_reanalyze_targeted_job_ids_and_skip_completed_reviews(tmp_path, monkeypatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "_pipeline_runner", AsyncMock())
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    _save_settings(tmp_path, monkeypatch, enabled=False, active=None, profiles=[])

    _make_dual_job(upload_root, "job-a")
    _make_dual_job(upload_root, "job-completed", review_status="completed")
    d_unrel = _make_dual_job(upload_root, "job-unrelated")
    before_unrel = (d_unrel / "status.json").read_bytes()

    captured: list[str] = []

    async def fake_start(job_id, body=None, *, ai_resume_archive=None, ai_reuse_archive=None):
        captured.append(job_id)
        return {"job_id": job_id, "status": "started", "dispatch": "local_queue"}

    monkeypatch.setattr(runtime, "start_analysis", fake_start)
    result = await runtime.reanalyze_all_jobs({
        "job_ids": ["job-a", "job-completed", "job-missing", "job-a"],
        "check_method": "rules_only_keep_ai",
        "skip_completed_reviews": True,
    })

    assert result["requested_count"] == 3
    assert result["created_count"] == 1
    assert result["skipped_count"] == 1
    assert result["failed_count"] == 1
    assert captured == ["job-a"]
    assert result["skipped"][0] == {
        "source_job_id": "job-completed",
        "department_id": None,
        "department_name": None,
        "scope_id": None,
        "scope_name": None,
        "scope_level": None,
        "status": "review_required",
        "reason": "review_completed",
    }
    assert result["failed"][0]["source_job_id"] == "job-missing"
    assert (d_unrel / "status.json").read_bytes() == before_unrel


# ---------------------------------------------------------------------------
# 4. DualModeAnalyzer.analyze(..., ai_reuse=...) & api.main meta/execution
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dual_mode_analyzer_reuses_ai_without_calling_llm(tmp_path, monkeypatch):
    cls = analyze_dual.DualModeAnalyzer
    monkeypatch.setattr(cls, "_ai_wait_queue", [])
    monkeypatch.setattr(cls, "_ai_queue_guard", asyncio.Lock())
    monkeypatch.setattr(cls, "_ai_runner_lock", asyncio.Lock())

    d = _make_dual_job(tmp_path, "dual-reuse")
    reused = saved_reusable_ai(json.loads((d / "status.json").read_text()))
    assert reused is not None

    analyzer = cls()
    monkeypatch.setattr(analyzer, "_load_rules", AsyncMock(return_value=[{"id": "CMM-011", "rule_id": "CMM-011"}]))
    monkeypatch.setattr(
        analyzer,
        "_run_engine_analysis",
        AsyncMock(return_value=[
            IssueItem(
                id="new-rule-cmm011",
                source="rule",
                rule_id="CMM-011",
                severity="medium",
                title="金额单位漏写“元”字",
                message="金额单位漏写“元”字：“0.08 万”",
                page_number=2,
                location={"page": 2},
                evidence=[{"page": 2, "text": "0.08 万"}],
            )
        ]),
    )
    ai_run_spy = AsyncMock(side_effect=AssertionError("LLM _run_ai_analysis must not be called"))
    monkeypatch.setattr(analyzer, "_run_ai_analysis", ai_run_spy)

    # 故意把 ai_enabled=True 传入，验证 DualModeAnalyzer 仍严守不调用在线大模型且不报错
    cfg = AnalysisConfig(dual_mode=True, ai_enabled=True, rule_enabled=True, enable_ai_analysis=True, enable_ai_locator=True)
    ctx = JobContext(job_id="dual-reuse", pdf_path=str(d / "source.pdf"), page_texts=["封面", "国内公务接待支出 0.08 万；按实支出。"])

    resp = await analyzer.analyze(ctx, cfg, ai_reuse=reused)

    ai_run_spy.assert_not_called()
    assert [f.id for f in resp.rule_findings] == ["new-rule-cmm011"]
    assert [f.id for f in resp.ai_findings] == ["ai-1"]
    assert resp.meta["ai_reuse"] == {
        "mode": "rules_only_keep_ai",
        "source_revision": "rev-dual-reuse-1",
        "reused_findings_count": 1,
    }
    assert resp.meta["ai_coverage"]["source_pdf_sha256"] == reused["pdf_sha256"]


@pytest.mark.asyncio
async def test_api_main_active_status_write_preserves_ai_reuse_archive(tmp_path, monkeypatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    job_dir = _make_dual_job(upload_root, "job-safe")
    st_file = job_dir / "status.json"
    st = json.loads(st_file.read_text())
    st["status"] = "queued"
    st["ai_reuse_archive"] = "a" * 64
    st_file.write_text(json.dumps(st), encoding="utf-8")

    api_main._safe_write(job_dir, {"job_id": "job-safe", "status": "processing", "progress": 20})
    after = json.loads(st_file.read_text())
    assert after["ai_reuse_archive"] == "a" * 64


@pytest.mark.asyncio
async def test_end_to_end_reanalyze_job_and_pipeline_preserves_ai(tmp_path, monkeypatch):
    class _FakePdf:
        def __init__(self, count):
            self.pages = [object() for _ in range(count)]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "_pipeline_runner", api_main._run_pipeline)
    monkeypatch.setattr(runtime, "_job_queue", None)
    monkeypatch.setattr(runtime.queue_runtime, "allow_inline_fallback", lambda: False)
    monkeypatch.setenv("UPLOAD_DIR", str(upload_root))
    monkeypatch.setenv("PDF_PARSE_ISOLATION_ENABLED", "false")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AI_ASSIST_REQUIRED", raising=False)

    _save_settings(tmp_path, monkeypatch, enabled=False, active=None, profiles=[])
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    monkeypatch.setattr(api_main.settings, "is_dual_mode_enabled", lambda: True)
    monkeypatch.setattr(api_main, "pdf_parse_isolation_enabled", lambda: False)

    job_dir = _make_dual_job(upload_root, "job-e2e")
    (job_dir / "ai_config_snapshot.json").write_text('{"encrypted_config":"keep-me"}', encoding="utf-8")
    result = await runtime.reanalyze_job("job-e2e", {"check_method": "rules_only_keep_ai"})
    assert result["check_method"] == "rules_only_keep_ai"
    assert (job_dir / "ai_config_snapshot.json").read_text(encoding="utf-8") == '{"encrypted_config":"keep-me"}'

    cls = analyze_dual.DualModeAnalyzer
    monkeypatch.setattr(cls, "_ai_wait_queue", [])
    monkeypatch.setattr(cls, "_ai_queue_guard", asyncio.Lock())
    monkeypatch.setattr(cls, "_ai_runner_lock", asyncio.Lock())
    monkeypatch.setattr(api_main.pdfplumber, "open", lambda _p: _FakePdf(2))
    pages = iter([
        "某单位\n2025 年度单位决算",
        "五、一般公共预算财政拨款支出决算情况说明\n国内公务接待支出 0.08 万；按实支出。" * 3,
    ])
    monkeypatch.setattr(api_main, "_extract_visible_text_from_page", lambda _p: next(pages))
    monkeypatch.setattr(api_main, "_extract_tables_from_page", lambda _p: [])
    monkeypatch.setattr(api_main, "run_structured_ingest", AsyncMock(return_value={"status": "skipped", "review_item_count": 0, "review_items": []}))
    monkeypatch.setattr(api_main, "persist_analysis_job_snapshot", AsyncMock(return_value=True))
    monkeypatch.setattr(api_main.dual_analyzer, "_load_rules", AsyncMock(return_value=[{"id": "CMM-011", "rule_id": "CMM-011"}]))
    monkeypatch.setattr(
        api_main.dual_analyzer,
        "_run_engine_analysis",
        AsyncMock(return_value=[
            IssueItem(
                id="new-rule-cmm011",
                source="rule",
                rule_id="CMM-011",
                severity="medium",
                title="金额单位漏写“元”字",
                message="金额单位漏写“元”字：“0.08 万”",
                page_number=2,
                location={"page": 2},
                evidence=[{"page": 2, "text": "国内公务接待支出 0.08 万"}],
            )
        ]),
    )
    monkeypatch.setattr(
        api_main.dual_analyzer,
        "_run_ai_analysis",
        AsyncMock(side_effect=AssertionError("end-to-end pipeline must not call LLM when reusing AI")),
    )

    await api_main._run_pipeline_inner(job_dir)

    final_status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
    assert [f["id"] for f in final_status["result"]["rule_findings"]] == ["new-rule-cmm011"]
    assert [f["id"] for f in final_status["result"]["ai_findings"]] == ["ai-1"]
    assert final_status["result"]["meta"]["ai_execution"]["state"] == "succeeded"
    assert final_status["result"]["meta"]["ai_execution"]["reused"] is True
    assert final_status["result"]["meta"]["ai_execution"]["reused_from_revision"] == "rev-job-e2e-1"
    assert final_status["result"]["meta"]["ai_reuse"] == {
        "mode": "rules_only_keep_ai",
        "source_revision": "rev-job-e2e-1",
        "reused_findings_count": 1,
    }
    assert final_status["result"]["meta"]["tokens"] == {"prompt": 1200, "completion": 300}
    reason_codes = {r["code"] for r in final_status.get("review_reasons") or []}
    assert not (reason_codes & {"ai_not_run", "ai_failed", "ai_degraded"})
    # 支持在保留 AI 重跑之后继续二次重跑规则并保留同一份 AI
    reusable_again = saved_reusable_ai(final_status)
    assert reusable_again is not None and len(reusable_again["ai_issues"]) == 1
    assert (job_dir / "ai_config_snapshot.json").read_text(encoding="utf-8") == '{"encrypted_config":"keep-me"}'


def test_http_routes_reanalyze_options_keep_ai_and_targeted_batch(tmp_path, monkeypatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "_pipeline_runner", AsyncMock())
    monkeypatch.setattr(runtime, "_job_queue", None)
    monkeypatch.setattr(runtime.queue_runtime, "allow_inline_fallback", lambda: False)
    _save_settings(tmp_path, monkeypatch, enabled=False, active=None, profiles=[])
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    monkeypatch.setattr(api_main.settings, "is_dual_mode_enabled", lambda: True)

    _make_dual_job(upload_root, "http-ok", ai_state="succeeded")
    _make_dual_job(upload_root, "http-done-rev", ai_state="succeeded", review_status="completed")
    _make_dual_job(upload_root, "http-noai", ai_state="not_requested", ai_findings=[])

    client = TestClient(api_main.app)

    opt_ok = client.get("/api/jobs/http-ok/reanalyze-options")
    assert opt_ok.status_code == 200
    assert opt_ok.json()["keep_ai"]["available"] is True
    assert opt_ok.json()["keep_ai"]["ai_findings_count"] == 1

    opt_noai = client.get("/api/jobs/http-noai/reanalyze-options")
    assert opt_noai.status_code == 200
    assert opt_noai.json()["keep_ai"]["available"] is False

    err_noai = client.post("/api/jobs/http-noai/reanalyze", json={"check_method": "rules_only_keep_ai"})
    assert err_noai.status_code == 409

    err_resume = client.post(
        "/api/jobs/http-ok/reanalyze",
        json={"check_method": "rules_only_keep_ai", "resume_failed_ai": True},
    )
    assert err_resume.status_code == 422

    err_explicit = client.post(
        "/api/jobs/http-ok/reanalyze",
        json={"check_method": "rules_only_keep_ai", "use_ai_assist": False},
    )
    assert err_explicit.status_code == 422

    batch = client.post(
        "/api/jobs/reanalyze-all",
        json={
            "job_ids": ["http-ok", "http-done-rev", "http-noai", "http-missing"],
            "check_method": "rules_only_keep_ai",
            "skip_completed_reviews": True,
        },
    )
    assert batch.status_code == 200
    payload = batch.json()
    assert payload["requested_count"] == 4
    assert payload["created_count"] == 1
    assert payload["created"][0]["source_job_id"] == "http-ok"
    assert payload["skipped_count"] == 1
    assert payload["skipped"][0]["reason"] == "review_completed"
    assert payload["failed_count"] == 2
