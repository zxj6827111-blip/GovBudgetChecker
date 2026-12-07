"""从已保存的决算结果恢复专业窗口续跑或保留 AI 规则重跑输入。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any


def _extract_valid_pdf_sha256(status: dict[str, Any], coverage: dict[str, Any]) -> str | None:
    digest = coverage.get("source_pdf_sha256") or status.get("checksum")
    text = str(digest or "")
    return text if re.fullmatch(r"[a-f0-9]{64}", text) else None


def saved_partial(status: dict[str, Any]) -> dict[str, Any] | None:
    result = status.get("result") or {}
    meta = result.get("meta") or {}
    coverage = meta.get("ai_coverage") or {}
    digest = _extract_valid_pdf_sha256(status, coverage if isinstance(coverage, dict) else {})
    findings = result.get("ai_findings")
    if (status.get("report_kind") != "final" or status.get("mode") != "dual"
            or status.get("use_ai_assist") is not True or not status.get("analysis_revision")
            or coverage.get("status") != "partial" or not coverage.get("failed_units")
            or not coverage.get("windows") or not isinstance(findings, list)
            or not digest):
        return None
    return {"pdf_sha256": digest, "coverage": coverage, "ai_issues": findings,
            "resumed_units": (meta.get("ai_resume") or {}).get("units") or [],
            "source_revision": status["analysis_revision"], "prior_execution": meta.get("ai_execution") or {}}


def saved_reusable_ai(status: dict[str, Any]) -> dict[str, Any] | None:
    """提取可无损复用的已保存大模型检查结果；纯规则、失败或无原件指纹时返回 None。"""
    if not isinstance(status, dict) or not status.get("analysis_revision"):
        return None
    result = status.get("result") or {}
    if not isinstance(result, dict):
        return None
    findings = result.get("ai_findings")
    if not isinstance(findings, list):
        return None
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    coverage = meta.get("ai_coverage") if isinstance(meta.get("ai_coverage"), dict) else {}
    digest = _extract_valid_pdf_sha256(status, coverage)
    if not digest:
        return None
    ai_exec = meta.get("ai_execution") if isinstance(meta.get("ai_execution"), dict) else {}
    ai_state = str(ai_exec.get("state") or "").strip().lower()
    has_usable_ai = (
        ai_state in {"succeeded", "degraded"}
        or (len(findings) > 0 and ai_state not in {"failed", "not_run"})
    )
    if not has_usable_ai:
        return None
    return {
        "mode": "reuse_only",
        "pdf_sha256": digest,
        "ai_issues": findings,
        "coverage": coverage or None,
        "source_revision": status["analysis_revision"],
        "prior_execution": ai_exec,
        "prior_provider_stats": list(meta.get("provider_stats") or []),
        "prior_ai_configuration": meta.get("ai_configuration") or status.get("ai_configuration"),
        "prior_ai_audit_diagnostics": meta.get("ai_audit_diagnostics"),
        "prior_ai_locator_outcomes": list(meta.get("ai_locator_outcomes") or []),
        "prior_ai_window_errors": list(meta.get("ai_window_errors") or []),
        "prior_tokens": dict(meta.get("tokens") or {}) if isinstance(meta.get("tokens"), dict) else {},
    }


def _read_verified_archive(job_dir: Path, archive: str, label: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if not re.fullmatch(r"[a-f0-9]{64}", str(archive or "")):
        raise ValueError(f"{label}归档身份无效")
    folder = job_dir / "preserved_analyses" / archive
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    stored = (folder / "status.json").read_bytes()
    files = manifest.get("files") or {}
    if (manifest.get("job_id") != job_dir.name or manifest.get("archive_sha256") != archive
            or hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() != archive
            or files.get("status.json") != hashlib.sha256(stored).hexdigest()):
        raise ValueError(f"{label}归档与旧版结果指纹不一致")
    return manifest, json.loads(stored)


def read_archived_partial(job_dir: Path, archive: str) -> dict[str, Any]:
    manifest, status = _read_verified_archive(job_dir, archive, "续跑")
    previous = saved_partial(status)
    if previous is None or previous["source_revision"] != manifest.get("source_revision"):
        raise ValueError("旧版本缺少相符的部分完成结果或续跑回执")
    return previous


def read_archived_reusable_ai(job_dir: Path, archive: str) -> dict[str, Any]:
    manifest, status = _read_verified_archive(job_dir, archive, "保留AI")
    previous = saved_reusable_ai(status)
    if previous is None or previous["source_revision"] != manifest.get("source_revision"):
        raise ValueError("旧版本缺少相符的可复用大模型检查结果")
    return previous
