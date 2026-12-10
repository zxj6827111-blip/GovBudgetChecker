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


@pytest.mark.parametrize("terminal,summary,coverage,expected", [
    ("succeeded", {}, {}, "succeeded"),
    ("degraded", {}, {}, "degraded"),
    (None, {}, {}, None),
    (None, {"contract_ok": True}, {}, "succeeded"),
    (None, {}, {"status": "partial", "succeeded_calls": 1}, "degraded"),
    ("succeeded", {"model": "different"}, {}, None),
    ("succeeded", {"content_length": 0}, {}, None),
    ("succeeded", {"content_nonblank": False}, {"status": "complete", "succeeded_calls": 1}, None),
    ("succeeded", {"contract_ok": False}, {"status": "complete", "succeeded_calls": 1}, None),
    ("succeeded", {"finish_reason": "length"}, {"status": "complete", "succeeded_calls": 1}, None),
    ("succeeded", {"error": "timeout"}, {"status": "complete", "succeeded_calls": 1}, None),
    ("succeeded", {"contract_ok": True}, {"status": "partial", "succeeded_calls": 0}, None),
])
def test_legacy_summary_requires_corroboration(tmp_path, terminal, summary, coverage, expected):
    job = _make_dual_job(tmp_path, ai_findings=[], with_coverage=False)
    status = json.loads((job / "status.json").read_bytes())
    meta = status["result"]["meta"]
    meta["ai_execution"]["state"] = terminal
    meta["ai_coverage"] = coverage
    meta["ai_call_summary"] = [
        {"provider": "managed", "model": "deepseek-chat", "content_length": 3, **summary}
    ]
    actual = saved_reusable_ai(status)
    assert (actual["resolved_state"] if actual else None) == expected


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
    monkeypatch.setattr(runtime, "_job_queue", None)
    monkeypatch.setenv("JOB_QUEUE_INLINE_FALLBACK", "false")
    result = await runtime.reanalyze_job("job-keep", {"check_method": "rules_only_keep_ai"})

    assert result["check_method"] == "rules_only_keep_ai"
    assert result["reuse_saved_ai"] is True
    assert result["preserved_ai_findings_count"] == 1
    assert result["source_revision"] == "rev-job-keep-1"
    assert not (d / "annotated.pdf").exists()
    queued = json.loads((d / "status.json").read_bytes())
    assert queued["status"] == "queued"
    assert read_archived_reusable_ai(d, queued["ai_reuse_archive"])["source_revision"] == result["source_revision"]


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
async def test_other_valid_archive_rejected_before_clearing_files(tmp_path, monkeypatch):
    """归档与其正文自洽，仍须属于本次已选定的结果版本。"""
    from src.services import legacy_history_guard

    job = _make_dual_job(tmp_path)
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    archive = archive_before_reanalysis(job, runtime.REANALYZE_EPHEMERAL_FILES)
    status_path = job / "status.json"
    status = json.loads(status_path.read_bytes())
    status["analysis_revision"] = "rev-current"
    before = json.dumps(status).encode()
    status_path.write_bytes(before)
    (job / "annotated.pdf").write_bytes(b"original review marks")
    monkeypatch.setattr(legacy_history_guard, "archive_before_reanalysis", lambda *_: archive)
    with pytest.raises(HTTPException) as err:
        await runtime.reanalyze_job(job.name, {"check_method": "rules_only_keep_ai"})
    assert err.value.status_code == 409
    assert "来源版本" in err.value.detail
    assert status_path.read_bytes() == before
    assert (job / "annotated.pdf").read_bytes() == b"original review marks"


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

    async def fake_start(job_id, body=None, **archive_options):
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


# ---------------------------------------------------------------------------
# 5. Round-2 audit blockers & edge-case regressions
# ---------------------------------------------------------------------------

def test_saved_reusable_ai_rejects_unrequested_or_untraced_legacy_even_with_findings(tmp_path):
    d_legacy = _make_dual_job(tmp_path, "j-legacy-untraced", ai_state="succeeded", with_coverage=False)
    st_file = d_legacy / "status.json"
    st = json.loads(st_file.read_text(encoding="utf-8"))
    st["mode"] = "legacy"
    st["use_ai_assist"] = False
    st.pop("ai_configuration", None)
    st["result"]["meta"] = {}
    assert saved_reusable_ai(st) is None

    d_dual_untraced = _make_dual_job(tmp_path, "j-dual-untraced", ai_state="succeeded", with_coverage=False)
    st2 = json.loads((d_dual_untraced / "status.json").read_text(encoding="utf-8"))
    st2["result"]["meta"] = {}
    st2.pop("ai_configuration", None)
    assert saved_reusable_ai(st2) is None

    d_bad_issue = _make_dual_job(
        tmp_path,
        "j-bad-issue",
        ai_findings=[_sample_ai_finding("ok-1"), {"id": "bad-2", "source": "ai", "severity": "medium", "message": "missing title"}],
    )
    assert saved_reusable_ai(json.loads((d_bad_issue / "status.json").read_text(encoding="utf-8"))) is None

    # 正对照：真实成功记录、AI 意见数为 0 仍允许复用
    d_valid_zero = _make_dual_job(tmp_path, "j-valid-zero", ai_state="succeeded", ai_findings=[], with_coverage=False)
    r_zero = saved_reusable_ai(json.loads((d_valid_zero / "status.json").read_text(encoding="utf-8")))
    assert r_zero is not None and r_zero["ai_issues"] == []


@pytest.mark.asyncio
async def test_persisted_review_protection_edit_lock_race_and_db_failure_fail_closed(tmp_path, monkeypatch):
    from src.services import issue_workflow_store
    from src.services import review_lifecycle_service as rls

    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "_pipeline_runner", AsyncMock())
    monkeypatch.setattr(runtime, "_job_queue", None)
    monkeypatch.setattr(runtime.queue_runtime, "allow_inline_fallback", lambda: False)
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    _save_settings(tmp_path, monkeypatch, enabled=False, active=None, profiles=[])

    # 1. PostgreSQL 查询返回 completed（即使 status.json 未同步 review_status），必须跳过
    # 2. 筛选阶段通过但派发前人工完成（invalidate_reviews_for_analysis_restart(..., skip_if_completed=True) 返回 skipped_completed=True），必须跳过且不清除临时文件/不入队
    # 3. DB 查询抛异常时 fail-closed 保留原任务并写入 failed
    _make_dual_job(upload_root, "job-pg-done")
    _make_dual_job(upload_root, "job-race-done")
    _make_dual_job(upload_root, "job-db-err")
    _make_dual_job(upload_root, "job-normal")
    for jid in ("job-pg-done", "job-race-done", "job-db-err", "job-normal"):
        (upload_root / jid / "report.pdf").write_bytes(b"report-keep")

    async def fake_is_completed(job_id: str, *, status_payload=None) -> bool:
        if job_id == "job-pg-done":
            return True
        if job_id == "job-db-err":
            raise RuntimeError("pg_connection_lost")
        return False

    async def fake_invalidate(job_id: str, *, reason: str = "analysis_restarted", skip_if_completed: bool = False, dispatch_id=None):
        if job_id == "job-race-done" and skip_if_completed:
            return {"job_uuid": job_id, "slot_id": "slot-race", "sessions_invalidated": 0, "skipped_completed": True, "reason": "review_completed"}
        return {"job_uuid": job_id, "slot_id": None, "sessions_invalidated": 0}

    monkeypatch.setattr(rls, "is_job_review_completed", fake_is_completed)
    monkeypatch.setattr(rls, "invalidate_reviews_for_analysis_restart", fake_invalidate)
    monkeypatch.setattr(issue_workflow_store, "get_review_lock", lambda _jid: None)

    res = await runtime.reanalyze_all_jobs({
        "job_ids": ["job-pg-done", "job-race-done", "job-db-err", "job-normal"],
        "check_method": "rules_only_keep_ai",
        "skip_completed_reviews": True,
    })

    assert [item["source_job_id"] for item in res["created"]] == ["job-normal"]
    assert res["created_count"] == 1
    assert res["skipped_count"] == 2
    assert {item["source_job_id"] for item in res["skipped"]} == {"job-pg-done", "job-race-done"}
    assert all(item["reason"] == "review_completed" for item in res["skipped"])
    assert res["failed_count"] == 1
    assert res["failed"][0]["source_job_id"] == "job-db-err"
    assert res["failed"][0]["status_code"] == 503
    assert (upload_root / "job-pg-done" / "report.pdf").exists()
    assert (upload_root / "job-race-done" / "report.pdf").exists()
    assert (upload_root / "job-db-err" / "report.pdf").exists()


@pytest.mark.asyncio
async def test_reuse_runtime_exception_never_falls_back_to_empty_ai_and_prepublish_checks_ids(tmp_path, monkeypatch):
    cls = analyze_dual.DualModeAnalyzer
    monkeypatch.setattr(cls, "_ai_wait_queue", [])
    monkeypatch.setattr(cls, "_ai_queue_guard", asyncio.Lock())
    monkeypatch.setattr(cls, "_ai_runner_lock", asyncio.Lock())

    job_dir = _make_dual_job(
        tmp_path,
        "job-err-reuse",
        ai_findings=[_sample_ai_finding("old-a"), _sample_ai_finding("old-b")],
    )
    st = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
    reusable = saved_reusable_ai(st)
    assert reusable is not None

    analyzer = cls()
    monkeypatch.setattr(analyzer, "_load_rules", AsyncMock(return_value=[{"id": "R-1", "rule_id": "R-1"}]))
    monkeypatch.setattr(analyzer, "_run_engine_analysis", AsyncMock(return_value=[]))
    monkeypatch.setattr(analyze_dual, "save_snapshot", lambda *_a, **_kw: None)

    def broken_update_progress(_jid, _track, **kwargs):
        if kwargs.get("state") == "completed":
            raise RuntimeError("injected progress write failure")

    monkeypatch.setattr(analyze_dual, "update_progress", broken_update_progress)
    monkeypatch.setattr(analyze_dual, "finish_incomplete", lambda *_a, **_kw: None)

    job_context = JobContext(
        job_id="job-err-reuse",
        pdf_path=str(job_dir / "source.pdf"),
        page_texts=["封面", "正文"],
        page_tables=[[], []],
        filesize=100,
    )
    cfg = AnalysisConfig(
        dual_mode=True,
        ai_enabled=False,
        rule_enabled=True,
        merge_enabled=True,
        enable_ai_analysis=False,
        enable_ai_locator=False,
    )
    with pytest.raises(RuntimeError, match="injected progress write failure"):
        await analyzer.analyze(job_context, cfg, ai_reuse=reusable)


@pytest.mark.asyncio
async def test_pipeline_rejects_broken_reuse_receipt_and_keeps_degraded_diagnostics(tmp_path, monkeypatch):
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

    job_dir = _make_dual_job(upload_root, "job-deg-e2e", ai_state="degraded")
    st_deg = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
    st_deg["result"]["meta"]["ai_error"] = "window limit"
    st_deg["result"]["meta"]["ai_window_errors"] = [{"type": "audit_window_limit_reached"}]
    st_deg["result"]["meta"]["ai_call_summary"] = [{"provider": "managed", "model": "deepseek-chat", "content_length": 128}]
    (job_dir / "status.json").write_text(json.dumps(st_deg, ensure_ascii=False), encoding="utf-8")

    await runtime.reanalyze_job("job-deg-e2e", {"check_method": "rules_only_keep_ai"})

    cls = analyze_dual.DualModeAnalyzer
    monkeypatch.setattr(cls, "_ai_wait_queue", [])
    monkeypatch.setattr(cls, "_ai_queue_guard", asyncio.Lock())
    monkeypatch.setattr(cls, "_ai_runner_lock", asyncio.Lock())
    monkeypatch.setattr(api_main.pdfplumber, "open", lambda _p: _FakePdf(2))
    monkeypatch.setattr(
        api_main,
        "_extract_visible_text_from_page",
        lambda _p: "五、一般公共预算财政拨款支出决算情况说明\n某单位 2025 年度单位决算，国内公务接待支出 0.08 万；按实支出。" * 3,
    )
    monkeypatch.setattr(api_main, "_extract_tables_from_page", lambda _p: [])
    monkeypatch.setattr(api_main, "run_structured_ingest", AsyncMock(return_value={"status": "skipped", "review_item_count": 0, "review_items": []}))
    monkeypatch.setattr(api_main, "persist_analysis_job_snapshot", AsyncMock(return_value=True))
    monkeypatch.setattr(api_main.dual_analyzer, "_load_rules", AsyncMock(return_value=[{"id": "R-1", "rule_id": "R-1"}]))
    monkeypatch.setattr(api_main.dual_analyzer, "_run_engine_analysis", AsyncMock(return_value=[]))

    await api_main._run_pipeline_inner(job_dir)
    final_deg = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
    assert final_deg["result"]["meta"]["ai_execution"]["state"] == "degraded"
    assert final_deg["result"]["meta"]["ai_error"] == "window limit"
    assert final_deg["result"]["meta"]["ai_window_errors"] == [{"type": "audit_window_limit_reached"}]
    assert len(final_deg["result"]["meta"]["ai_call_summary"]) == 1
    from src.services.check_progress import read_progress
    assert read_progress(job_dir)["ai"]["state"] == "degraded"

    # 若 dual_analyzer.analyze 被篡改/降级返回空 AI 意见和空 ai_reuse，发布前强校验必须中断而不标 succeeded
    job_broken = _make_dual_job(upload_root, "job-broken-pub", ai_state="succeeded")
    await runtime.reanalyze_job("job-broken-pub", {"check_method": "rules_only_keep_ai"})
    fake_bad_response = analyze_dual.DualModeResponse(
        job_id="job-broken-pub",
        ai_findings=[],
        rule_findings=[],
        merged=analyze_dual.MergedSummary(totals={}, conflicts=[], agreements=[], merged_ids=[], candidate_issue_ids=[], merge_policy_version="v1"),
        meta={"elapsed_ms": {}, "fallback": "engine_only", "ai_error": "lost", "ai_reuse": None},
    )
    monkeypatch.setattr(api_main.dual_analyzer, "analyze", AsyncMock(return_value=fake_bad_response))
    await api_main._run_pipeline_inner(job_broken)
    broken_status = json.loads((job_broken / "status.json").read_text(encoding="utf-8"))
    assert broken_status["status"] == "error"
    assert "ai_reuse_integrity_failed" in str(broken_status.get("error") or "")
    assert "result" not in broken_status


@pytest.mark.asyncio
async def test_targeted_batch_org_filters_corrupt_status_isolation_cancel_retry_degraded_and_budget(tmp_path, monkeypatch):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "_pipeline_runner", AsyncMock())
    monkeypatch.setattr(runtime, "_job_queue", None)
    monkeypatch.setattr(runtime.queue_runtime, "allow_inline_fallback", lambda: False)
    monkeypatch.setenv("UPLOAD_DIR", str(upload_root))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    _save_settings(tmp_path, monkeypatch, enabled=True, active="model-a", profiles=[_profile()])
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    monkeypatch.setattr(api_main.settings, "is_dual_mode_enabled", lambda: True)

    # A) 损坏状态文件在批量中单条隔离，不影响正常任务
    _make_dual_job(upload_root, "good-1", ai_state="succeeded")
    bad_dir = upload_root / "corrupt-1"
    bad_dir.mkdir(parents=True)
    (bad_dir / "source.pdf").write_bytes(_make_pdf_bytes("corrupt")[0])
    (bad_dir / "status.json").write_text("{corrupt json", encoding="utf-8")

    # B) 定向 job_ids + direct_department_only + latest_per_department 与默认一致且过滤下属和旧版
    _make_dual_job(upload_root, "dept-old", ai_state="succeeded")
    _make_dual_job(upload_root, "dept-latest", ai_state="succeeded")
    _make_dual_job(upload_root, "sub-1", ai_state="succeeded")
    st_old = json.loads((upload_root / "dept-old" / "status.json").read_text())
    st_old["ts"] = 100.0
    (upload_root / "dept-old" / "status.json").write_text(json.dumps(st_old), encoding="utf-8")
    st_latest = json.loads((upload_root / "dept-latest" / "status.json").read_text())
    st_latest["ts"] = 200.0
    (upload_root / "dept-latest" / "status.json").write_text(json.dumps(st_latest), encoding="utf-8")

    scopes = {
        "dept-old": {"department_id": "d-1", "department_name": "机关事务局", "scope_id": "d-1", "scope_name": "机关事务局", "scope_level": "department"},
        "dept-latest": {"department_id": "d-1", "department_name": "机关事务局", "scope_id": "d-1", "scope_name": "机关事务局", "scope_level": "department"},
        "sub-1": {"department_id": "d-1", "department_name": "机关事务局", "scope_id": "u-1", "scope_name": "下属单位", "scope_level": "unit"},
        "good-1": {"department_id": "d-2", "department_name": "财政局", "scope_id": "d-2", "scope_name": "财政局", "scope_level": "department"},
    }
    monkeypatch.setattr(runtime, "ORG_AVAILABLE", True)
    monkeypatch.setattr(runtime, "resolve_job_selection_scope", lambda jid, status_payload=None: scopes.get(jid))

    org_batch = await runtime.reanalyze_all_jobs({
        "job_ids": ["dept-old", "dept-latest", "sub-1", "corrupt-1"],
        "latest_per_department": True,
        "direct_department_only": True,
        "check_method": "rules_only_keep_ai",
    })
    assert [c["source_job_id"] for c in org_batch["created"]] == ["dept-latest"]
    assert org_batch["created"][0]["department_id"] == "d-1"
    assert {s["reason"] for s in org_batch["skipped"]} == {"subordinate_unit_report", "not_latest_in_department"}
    assert [f["source_job_id"] for f in org_batch["failed"]] == ["corrupt-1"]

    # C) 取消后保留 ai_reuse_archive，同方式重试返回成功且 worker 预算不查模型配置
    cancel_dir = _make_dual_job(upload_root, "job-cancel", ai_state="degraded")
    st_cancel = json.loads((cancel_dir / "status.json").read_text())
    st_cancel["result"]["meta"]["ai_error"] = "window limit"
    st_cancel["result"]["meta"]["ai_window_errors"] = [{"type": "audit_window_limit_reached"}]
    st_cancel["result"]["meta"]["ai_call_summary"] = [{"provider": "managed", "model": "deepseek-chat", "content_length": 128}]
    (cancel_dir / "status.json").write_text(json.dumps(st_cancel), encoding="utf-8")

    started_cancel = await runtime.reanalyze_job("job-cancel", {"check_method": "rules_only_keep_ai"})
    assert started_cancel["reuse_saved_ai"] is True
    # 取消写入后仍须保留 ai_reuse_archive
    api_main._safe_write(cancel_dir, {"job_id": "job-cancel", "status": "cancelled", "progress": 10})
    cancelled_payload = json.loads((cancel_dir / "status.json").read_text())
    assert cancelled_payload.get("ai_reuse_archive")
    preview_after_cancel = inheritance.build_options_preview(cancel_dir, cancelled_payload)
    assert preview_after_cancel["keep_ai"]["available"] is True

    # 超时预算估算对复用任务不读模型配置且 ai_budget_seconds == 0
    monkeypatch.setattr(
        "src.services.ai_model_settings.resolve_job_runtime",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("reused job budget must not lookup model runtime")),
    )
    budget = api_main._resolve_pipeline_budget(cancel_dir)
    assert budget["ai_budget_seconds"] == 0

    retry_res = await runtime.reanalyze_job("job-cancel", {"check_method": "rules_only_keep_ai"})
    assert retry_res["reuse_saved_ai"] is True
    assert retry_res["preserved_ai_findings_count"] == 1
    from src.services.check_progress import read_progress
    assert read_progress(cancel_dir)["ai"]["state"] == "degraded"


@pytest.mark.asyncio
async def test_review_lifecycle_pg_session_guard_with_asyncpg_like_records(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from src.db.connection import DatabaseConnection
    from src.services import issue_workflow_store
    from src.services import review_lifecycle_service as rls

    class _AsyncpgLikeRecord:
        """故意不实现 .get()，仅支持 keys()/getitem，以复现真实 asyncpg.Record 行为。"""

        def __init__(self, data: dict):
            self._data = dict(data)

        def keys(self):
            return self._data.keys()

        def __getitem__(self, key):
            return self._data[key]

        def __iter__(self):
            return iter(self._data.keys())

    class _FakeConn:
        def __init__(self, mode: str):
            self.mode = mode
            self.invalidated_calls = 0
            self.queued_calls = 0
            self.fingerprint_clears = 0

        @asynccontextmanager
        async def transaction(self, **_kwargs):
            yield

        async def fetch(self, sql: str, *args):
            if "FROM review_sessions" in sql:
                status_val = "in_progress" if self.mode == "in_progress" else "completed"
                return [
                    _AsyncpgLikeRecord({
                        "review_session_id": "sess-1",
                        "slot_id": "slot-1",
                        "document_version_id": 10,
                        "analysis_job_uuid": args[0],
                        "analysis_basis_token": f"{args[0]}:1",
                        "status": status_val,
                    })
                ]
            return []

        async def fetchrow(self, sql: str, *args):
            if "FROM analysis_jobs" in sql and "fiscal_document_versions" not in sql:
                return _AsyncpgLikeRecord({"analysis_revision": 1})
            if "FROM material_slots" in sql:
                return _AsyncpgLikeRecord({"id": "slot-1", "current_document_version_id": 10})
            return None

        async def fetchval(self, sql: str, *args):
            assert "FROM analysis_jobs" in sql and "FOR UPDATE" in sql
            return "done"

    class _FakeStore:
        def __init__(self, conn: _FakeConn):
            self.conn = conn

        @staticmethod
        def build_analysis_basis_token(job_uuid: str, rev) -> str:
            return f"{job_uuid}:{rev}"

        @staticmethod
        async def lock_slot_row(conn, slot_id):
            return {"id": slot_id, "current_document_version_id": 10}

        async def invalidate_sessions_for_job(self, conn, job_uuid: str, *, reason: str):
            conn.invalidated_calls += 1
            return [{"review_session_id": "sess-1", "analysis_basis_token": f"{job_uuid}:1"}]

        async def clear_analysis_result_fingerprint(self, conn, job_uuid: str):
            conn.fingerprint_clears += 1
            return 1

        async def mark_analysis_job_queued(self, conn, job_uuid: str, *, dispatch_id=None):
            conn.queued_calls += 1
            return 1

    monkeypatch.setenv("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(issue_workflow_store, "get_review_lock", lambda _jid: {"review_session_id": "sess-1", "analysis_basis_token": "job-legacy:1", "analysis_revision": "1"} if _jid == "job-legacy" else None)

    for case in ("current", "legacy", "in_progress"):
        conn = _FakeConn(case)
        monkeypatch.setattr(DatabaseConnection, "acquire", AsyncMock(return_value=conn))
        monkeypatch.setattr(DatabaseConnection, "release", AsyncMock())
        fake_store = _FakeStore(conn)
        monkeypatch.setattr(rls, "review_session_store", fake_store)
        monkeypatch.setattr(
            rls.review_context_query,
            "resolve_slot_link_for_job",
            AsyncMock(
                return_value=None
                if case == "legacy"
                else rls.review_context_query.ReviewSlotLink(
                    slot_id="slot-1", document_version_id=10, job_uuid=f"job-{case}"
                )
            ),
        )
        monkeypatch.setattr(
            rls.review_context_query,
            "load_slot_row_for_review",
            AsyncMock(return_value={"slot_id": "slot-1", "current_document_version_id": 10}),
        )
        monkeypatch.setattr(
            rls,
            "MaterialSlotService",
            lambda _c: SimpleNamespace(refresh_status=AsyncMock()),
        )

        completed = await rls.is_job_review_completed(f"job-{case}")
        assert completed is (case != "in_progress")

        inv = await rls.invalidate_reviews_for_analysis_restart(f"job-{case}", skip_if_completed=True)
        if case in ("current", "legacy"):
            assert inv["skipped_completed"] is True
            assert conn.invalidated_calls == 0
            assert conn.fingerprint_clears == 0
            assert conn.queued_calls == 0
        else:
            assert inv.get("skipped_completed") is not True
            assert conn.invalidated_calls == 1
            assert conn.fingerprint_clears == 1
            assert conn.queued_calls == 1

    # DB 连接异常时 is_job_review_completed 必须向外抛错（fail-closed）
    monkeypatch.setattr(DatabaseConnection, "acquire", AsyncMock(side_effect=RuntimeError("db down")))
    with pytest.raises(RuntimeError, match="db down"):
        await rls.is_job_review_completed("job-err")


@pytest.mark.asyncio
async def test_round3_p1_guard_queued_sync_archive_order_and_single_invalidation(tmp_path, monkeypatch):
    from src.schemas.review_lifecycle import BLOCKER_ANALYSIS_NOT_COMPLETED
    from src.services import review_context_query, review_lifecycle_service as rls

    # 1. mark_analysis_job_queued 写入 status='queued' 后，复核完成门禁立刻阻断并发签核
    queued_analysis = review_context_query.analysis_from_run_row(
        {
            "job_uuid": "job-sync",
            "id": 1,
            "result_id": 10,
            "analysis_revision": 1,
            "status": "queued",
            "metadata": {},
            "ai_findings": [],
            "rule_findings": [],
        },
        current_pointer=10,
    )
    assert queued_analysis.completed is False
    queued_state = rls.ReviewState(
        slot_row={"slot_id": "slot-1", "current_document_version_id": 10},
        slot_id="slot-1",
        analysis=queued_analysis,
        basis_token="job-sync:1",
        active_session={"review_session_id": "s-1", "document_version_id": 10, "analysis_basis_token": "job-sync:1"},
    )
    start_gate = rls.evaluate_start_gate(queued_state)
    complete_gate = rls.evaluate_completion_gate(queued_state)
    assert start_gate.can_complete is False
    assert complete_gate.can_complete is False
    assert any(b.code == BLOCKER_ANALYSIS_NOT_COMPLETED for b in start_gate.blockers)
    assert any(b.code == BLOCKER_ANALYSIS_NOT_COMPLETED for b in complete_gate.blockers)

    # 2. 损坏的历史归档导致冻结失败时，不得在先触发数据库复核失效，且原 status.json 字节保持不变
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", upload_root)
    monkeypatch.setattr(runtime, "_pipeline_runner", AsyncMock())
    monkeypatch.setattr(runtime, "_job_queue", None)
    monkeypatch.setattr(runtime.queue_runtime, "allow_inline_fallback", lambda: False)
    monkeypatch.setattr(runtime, "get_settings", lambda: SimpleNamespace(is_dual_mode_enabled=lambda: True))
    _save_settings(tmp_path, monkeypatch, enabled=False, active=None, profiles=[])

    bad_arch_dir = _make_dual_job(upload_root, "job-bad-arch")
    orig_bytes = (bad_arch_dir / "status.json").read_bytes()
    corrupt_manifest = bad_arch_dir / "preserved_analyses" / "corrupt" / "manifest.json"
    corrupt_manifest.parent.mkdir(parents=True)
    corrupt_manifest.write_text("{corrupt manifest", encoding="utf-8")

    ok_dir = _make_dual_job(upload_root, "job-ok-order")

    invalidate_calls: list[tuple[str, bool]] = []

    async def tracking_is_completed(_job_id: str, *, status_payload=None) -> bool:
        return False

    async def tracking_invalidate(job_uuid: str, *, reason: str = "analysis_restarted", skip_if_completed: bool = False, dispatch_id=None):
        invalidate_calls.append((job_uuid, skip_if_completed))
        return {"job_uuid": job_uuid, "slot_id": "slot-1", "sessions_invalidated": 1}

    monkeypatch.setattr(rls, "is_job_review_completed", tracking_is_completed)
    monkeypatch.setattr(rls, "invalidate_reviews_for_analysis_restart", tracking_invalidate)
    monkeypatch.setattr(runtime, "persist_analysis_job_snapshot", AsyncMock(return_value=True))

    bad_batch = await runtime.reanalyze_all_jobs({
        "job_ids": ["job-bad-arch"],
        "check_method": "rules_only_keep_ai",
        "skip_completed_reviews": True,
    })
    assert bad_batch["created_count"] == 0
    assert bad_batch["failed_count"] == 1
    assert bad_batch["failed"][0]["status_code"] == 500
    assert invalidate_calls == [], "归档失败时绝不允许提前触发数据库会话失效"
    assert (bad_arch_dir / "status.json").read_bytes() == orig_bytes

    # 3. 正常带 skip_completed_reviews=True 重跑时只执行一次受保护失效，start_analysis 不得二次无条件失效
    ok_res = await runtime.reanalyze_job(
        "job-ok-order",
        {"check_method": "rules_only_keep_ai", "skip_completed_reviews": True},
    )
    assert ok_res["reuse_saved_ai"] is True
    assert invalidate_calls == [("job-ok-order", True)]
    assert (ok_dir / "status.json").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_round3_p1_rejects_unexecuted_legacy_ai_and_p2_allows_verified_zero_findings(tmp_path, monkeypatch):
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

    def _write_custom_job(name: str, findings: list, meta: dict) -> Path:
        job_dir = _make_dual_job(upload_root, name, ai_findings=findings, with_coverage=False)
        st = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        st.pop("ai_configuration", None)
        st["result"]["meta"] = meta
        (job_dir / "status.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        return job_dir

    # A) 缺历史终态的未运行/全失败/契约失败/截断：均拒绝预览与派发，原文件字节不变
    d_model_only = _write_custom_job(
        "job-model-only",
        [_sample_ai_finding("saved-1")],
        {"ai_execution": {"requested": True, "model": "configured-model", "attempts": 0}},
    )
    d_timeout = _write_custom_job(
        "job-all-failed",
        [_sample_ai_finding("saved-1")],
        {"ai_call_ledger": [{"provider": "local-fixture", "model": "mock-model", "finish_reason": None, "content": "", "error": "provider_timeout"}]},
    )
    d_bad_contract = _write_custom_job(
        "job-bad-contract",
        [_sample_ai_finding("saved-1")],
        {"ai_call_ledger": [{"provider": "local-fixture", "model": "mock-model", "finish_reason": "stop", "content": "not json", "contract_ok": False}]},
    )
    d_length = _write_custom_job(
        "job-length",
        [_sample_ai_finding("saved-1")],
        {"ai_call_ledger": [{"provider": "local-fixture", "model": "mock-model", "finish_reason": "length", "content": "partial"}]},
    )
    d_summary_whitespace = _write_custom_job(
        "job-summary-whitespace",
        [_sample_ai_finding("saved-1")],
        {"ai_call_summary": [{"provider": "local-fixture", "model": "mock-model", "content_length": 3}]},
    )
    d_coverage_without_valid_calls = _write_custom_job(
        "job-coverage-no-valid-calls",
        [_sample_ai_finding("saved-1")],
        {
            "ai_call_ledger": [{"provider": "local-fixture", "model": "mock-model", "content": "[]"}],
            "ai_coverage": {"status": "partial", "planned_calls": 1, "succeeded_calls": 0},
        },
    )
    # A2) 纵深防线：即使 ai_execution.state 被标为 succeeded，但 summary 全失败 / coverage=failed / coverage.succeeded_calls=0 / attempts=0（非 reused）也必须拒绝
    d_state_bad_summary = _write_custom_job(
        "job-state-bad-summary",
        [_sample_ai_finding("saved-1")],
        {
            "ai_execution": {"requested": True, "state": "succeeded", "model": "mock-model", "attempts": 1},
            "ai_call_summary": [{"provider": "local-fixture", "model": "mock-model", "finish_reason": "stop", "content_length": 0, "error": "provider_timeout"}],
        },
    )
    d_state_failed_cov = _write_custom_job(
        "job-state-failed-cov",
        [_sample_ai_finding("saved-1")],
        {
            "ai_execution": {"requested": True, "state": "succeeded", "model": "mock-model", "attempts": 1},
            "ai_coverage": {"status": "failed", "planned_calls": 1, "succeeded_calls": 0},
        },
    )
    d_state_zero_cov = _write_custom_job(
        "job-state-zero-cov",
        [_sample_ai_finding("saved-1")],
        {
            "ai_execution": {"requested": True, "state": "succeeded", "model": "mock-model", "attempts": 1},
            "ai_coverage": {"status": "complete", "planned_calls": 1, "succeeded_calls": 0},
        },
    )
    d_state_zero_attempts = _write_custom_job(
        "job-state-zero-attempts",
        [_sample_ai_finding("saved-1")],
        {
            "ai_execution": {"requested": True, "state": "succeeded", "model": "mock-model", "attempts": 0},
        },
    )

    for d_rej in (
        d_model_only,
        d_timeout,
        d_bad_contract,
        d_length,
        d_summary_whitespace,
        d_coverage_without_valid_calls,
        d_state_bad_summary,
        d_state_failed_cov,
        d_state_zero_cov,
        d_state_zero_attempts,
    ):
        raw_bytes = (d_rej / "status.json").read_bytes()
        st = json.loads(raw_bytes)
        assert saved_reusable_ai(st) is None
        prev = inheritance.build_options_preview(d_rej, st)
        assert prev["keep_ai"]["available"] is False
        with pytest.raises(HTTPException) as exc:
            await runtime.reanalyze_job(d_rej.name, {"check_method": "rules_only_keep_ai"})
        assert exc.value.status_code == 409
        assert (d_rej / "status.json").read_bytes() == raw_bytes

    # B) 正对照：缺历史终态但调用成功/业务校验通过/覆盖完整（含 0 意见、1 意见、partial degraded）均允许并发布正确终态
    d_empty_ok = _write_custom_job(
        "job-legacy-empty-ok",
        [],
        {"ai_call_ledger": [{"provider": "local-fixture", "model": "mock-model", "finish_reason": "stop", "content": "[]", "contract_ok": True}]},
    )
    d_one_ok = _write_custom_job(
        "job-legacy-one-ok",
        [_sample_ai_finding("saved-1")],
        {"ai_call_ledger": [{"provider": "local-fixture", "model": "mock-model", "finish_reason": "stop", "content": "valid finding", "contract_ok": True}]},
    )
    d_partial_ok = _write_custom_job(
        "job-legacy-partial-ok",
        [_sample_ai_finding("saved-1")],
        {
            "ai_call_ledger": [{"provider": "local-fixture", "model": "mock-model", "finish_reason": "stop", "content": "valid finding", "contract_ok": True}],
            "ai_window_errors": [{"type": "audit_window_limit_reached"}],
        },
    )
    d_summary_empty_ok = _write_custom_job(
        "job-legacy-summary-empty-ok",
        [],
        {
            "ai_call_summary": [{
                "provider": "local-fixture",
                "model": "mock-model",
                "finish_reason": "stop",
                "contract_ok": True,
                "content_length": 2,
                "content_nonblank": True,
            }]
        },
    )
    summary_empty_status = json.loads((d_summary_empty_ok / "status.json").read_text(encoding="utf-8"))
    summary_empty_reusable = saved_reusable_ai(summary_empty_status)
    assert summary_empty_reusable is not None
    assert summary_empty_reusable["resolved_state"] == "succeeded"
    assert summary_empty_reusable["ai_issues"] == []
    for d_cur, cov_extra in (
        (d_empty_ok, {"status": "complete", "planned_calls": 1, "succeeded_calls": 1}),
        (d_one_ok, {"status": "complete", "planned_calls": 1, "succeeded_calls": 1}),
        (d_partial_ok, {"status": "partial", "planned_calls": 2, "succeeded_calls": 1}),
        (d_summary_empty_ok, {"status": "complete", "planned_calls": 1, "succeeded_calls": 1}),
    ):
        cur_st = json.loads((d_cur / "status.json").read_text(encoding="utf-8"))
        cur_st["result"]["meta"]["ai_coverage"] = {"source_pdf_sha256": cur_st["checksum"], **cov_extra}
        (d_cur / "status.json").write_text(json.dumps(cur_st, ensure_ascii=False), encoding="utf-8")

    cls = analyze_dual.DualModeAnalyzer
    monkeypatch.setattr(cls, "_ai_wait_queue", [])
    monkeypatch.setattr(cls, "_ai_queue_guard", asyncio.Lock())
    monkeypatch.setattr(cls, "_ai_runner_lock", asyncio.Lock())
    monkeypatch.setattr(api_main.pdfplumber, "open", lambda _p: _FakePdf(2))
    monkeypatch.setattr(
        api_main,
        "_extract_visible_text_from_page",
        lambda _p: "五、一般公共预算财政拨款支出决算情况说明\n某单位 2025 年度单位决算，按实支出。" * 3,
    )
    monkeypatch.setattr(api_main, "_extract_tables_from_page", lambda _p: [])
    monkeypatch.setattr(api_main, "run_structured_ingest", AsyncMock(return_value={"status": "skipped", "review_item_count": 0, "review_items": []}))
    monkeypatch.setattr(api_main, "persist_analysis_job_snapshot", AsyncMock(return_value=True))
    monkeypatch.setattr(api_main.dual_analyzer, "_load_rules", AsyncMock(return_value=[{"id": "R-1", "rule_id": "R-1"}]))
    monkeypatch.setattr(api_main.dual_analyzer, "_run_engine_analysis", AsyncMock(return_value=[]))

    for d_ok, expected_state, expected_count in (
        (d_empty_ok, "succeeded", 0),
        (d_one_ok, "succeeded", 1),
        (d_partial_ok, "degraded", 1),
        (d_summary_empty_ok, "succeeded", 0),
    ):
        prev = inheritance.build_options_preview(d_ok, json.loads((d_ok / "status.json").read_text(encoding="utf-8")))
        assert prev["keep_ai"]["available"] is True
        assert prev["keep_ai"]["ai_state"] == expected_state
        assert prev["keep_ai"]["ai_findings_count"] == expected_count
        dispatched = await runtime.reanalyze_job(d_ok.name, {"check_method": "rules_only_keep_ai"})
        assert dispatched["reuse_saved_ai"] is True
        assert dispatched["preserved_ai_findings_count"] == expected_count
        await api_main._run_pipeline_inner(d_ok)
        published = json.loads((d_ok / "status.json").read_text(encoding="utf-8"))
        assert published["result"]["meta"]["ai_execution"]["state"] == expected_state
        assert published["result"]["meta"]["ai_execution"]["reused"] is True
        assert published["result"]["meta"]["ai_call_summary"][0]["contract_ok"] is True
        assert len(published["result"]["ai_findings"]) == expected_count
