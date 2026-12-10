"""从已保存的决算结果恢复专业窗口续跑或保留 AI 规则重跑输入。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from src.services.ai_execution import summarize_ai_diagnostics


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


def _summary_call_succeeded(
    item: dict[str, Any], *, confirmed_call: bool = False, execution: dict[str, Any] | None = None
) -> bool:
    """旧摘要只存长度时，须由契约、有效调用记录或相符的成功终态佐证。"""
    if not isinstance(item, dict):
        return False
    if item.get("error") or item.get("contract_ok") is False:
        return False
    provider = str(item.get("provider") or "").strip()
    model = str(item.get("model") or "").strip()
    if not provider or not model:
        return False
    finish_reason = str(item.get("finish_reason") or "").strip().lower()
    if finish_reason in {"length", "max_tokens"}:
        return False
    if "content_nonblank" in item:
        return item["content_nonblank"] is True
    if "content" in item:
        return bool(str(item["content"] or "").strip())
    length = item.get("content_length")
    if type(length) is not int or length <= 0:
        return False
    if item.get("contract_ok") is True or confirmed_call:
        return True
    # build_ai_execution 将最后一次成功调用的供应商与模型写入终态。
    # 更早的摘要连 contract_ok 都没有，零意见的任务也可据此核对。
    return bool(
        execution
        and str(execution.get("state") or "").strip().lower() in {"succeeded", "degraded"}
        and type(execution.get("attempts")) is int and execution["attempts"] > 0
        and execution.get("provider") == provider and execution.get("model") == model
        and str(execution.get("finish_reason") or "").strip().lower() not in {"length", "max_tokens"}
    )


def _derive_legacy_ai_state(meta: dict[str, Any], coverage: dict[str, Any]) -> str | None:
    """缺少 ai_execution.state 时，按调用台账/摘要/覆盖回算真实执行状态。"""
    from src.services.ai_execution import AI_STATE_DEGRADED, AI_STATE_SUCCEEDED, build_ai_execution

    cov_status = str(coverage.get("status") or "").strip().lower() if coverage else ""
    if cov_status in {"failed", "not_run", "not_requested"}:
        return None
    planned_calls = coverage.get("planned_calls") if coverage else None
    succeeded_calls = coverage.get("succeeded_calls") if coverage else None
    count_known = isinstance(succeeded_calls, int) and not isinstance(succeeded_calls, bool)
    # 原始大模型响应可读，仍可能没有任何通过专业检查契约的调用。
    if cov_status in {"complete", "partial"} and count_known and succeeded_calls <= 0:
        return None
    has_gap = bool(
        meta.get("ai_error")
        or meta.get("fallback")
        or meta.get("ai_window_errors")
        or cov_status == "partial"
        or (coverage and (coverage.get("failed_units") or coverage.get("uncovered_ranges")))
        or (
            isinstance(planned_calls, int)
            and not isinstance(planned_calls, bool)
            and count_known
            and succeeded_calls < planned_calls
        )
    )

    raw_ledger = meta.get("ai_call_ledger")
    ledger = [item for item in raw_ledger if isinstance(item, dict)] if isinstance(raw_ledger, list) else []
    if ledger:
        derived = build_ai_execution(
            True,
            ai_error=str(meta.get("ai_error") or ""),
            fallback=meta.get("fallback"),
            call_ledger=ledger,
            provider_stats=meta.get("provider_stats") or [],
            window_errors=meta.get("ai_window_errors") or [],
            coverage=coverage or None,
        )
        state = str(derived.get("state") or "").strip().lower()
        if state not in {AI_STATE_SUCCEEDED, AI_STATE_DEGRADED}:
            return None
        return AI_STATE_DEGRADED if has_gap else state

    raw_summary = meta.get("ai_call_summary")
    call_summary = [item for item in raw_summary if isinstance(item, dict)] if isinstance(raw_summary, list) else []
    covered_call = cov_status in {"complete", "partial"} and count_known and succeeded_calls > 0
    if call_summary:
        if not any(_summary_call_succeeded(item, confirmed_call=covered_call) for item in call_summary):
            return None
        return AI_STATE_DEGRADED if has_gap else AI_STATE_SUCCEEDED

    if covered_call:
        return AI_STATE_DEGRADED if has_gap else AI_STATE_SUCCEEDED

    return None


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
    mode = str(status.get("mode") or meta.get("mode") or "").strip().lower()
    if mode in {"legacy", "structured"}:
        return None
    if status.get("use_ai_assist") is False or meta.get("use_ai_assist") is False:
        return None
    requested = ai_exec.get("requested")
    if requested is False or ai_state in {"not_requested", "not_run", "failed", "skipped", "disabled"}:
        return None

    has_ai_config = bool(meta.get("ai_configuration") or status.get("ai_configuration"))

    if ai_state in {"succeeded", "degraded"}:
        attempts = ai_exec.get("attempts")
        has_explicit_evidence = bool(
            requested is True
            or ai_exec.get("provider")
            or ai_exec.get("model")
            or (isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0)
            or has_ai_config
            or (coverage and coverage.get("status") in {"complete", "partial"})
        )
        if not has_explicit_evidence:
            return None
        raw_ledger = meta.get("ai_call_ledger")
        ledger = [item for item in raw_ledger if isinstance(item, dict)] if isinstance(raw_ledger, list) else []
        if ledger:
            from src.services.ai_execution import _call_succeeded

            if not any(_call_succeeded(item) for item in ledger):
                return None
        cov_status = str(coverage.get("status") or "").strip().lower() if coverage else ""
        if cov_status in {"failed", "not_run", "not_requested"}:
            return None
        cov_succeeded = coverage.get("succeeded_calls") if coverage else None
        if (
            cov_status in {"complete", "partial"}
            and isinstance(cov_succeeded, int)
            and not isinstance(cov_succeeded, bool)
            and cov_succeeded <= 0
        ):
            return None
        raw_summary = meta.get("ai_call_summary")
        call_summary = (
            [item for item in raw_summary if isinstance(item, dict)]
            if isinstance(raw_summary, list)
            else []
        )
        # 非空原始台账已在上方通过校验，覆盖计数只采信已完成或部分完成的专业检查。
        covered_call = cov_status in {"complete", "partial"} and type(cov_succeeded) is int and cov_succeeded > 0
        if call_summary and not any(
            _summary_call_succeeded(item, confirmed_call=bool(ledger) or covered_call, execution=ai_exec)
            for item in call_summary
        ):
            return None
        if (
            isinstance(attempts, int)
            and not isinstance(attempts, bool)
            and attempts <= 0
            and not ai_exec.get("reused")
            and not call_summary
            and not (
                isinstance(cov_succeeded, int)
                and not isinstance(cov_succeeded, bool)
                and cov_succeeded > 0
            )
        ):
            return None
        resolved_state = ai_state
    elif ai_state == "":
        # 缺少 ai_execution.state 时，必须以调用台账/摘要/覆盖回算真实执行成功（支持已证实成功的零意见结果）
        if mode != "dual" or status.get("use_ai_assist") is not True:
            return None
        resolved_state = _derive_legacy_ai_state(meta, coverage)
        if resolved_state is None:
            return None
    else:
        return None
    from src.schemas.issues import IssueItem
    try:
        for item in findings:
            IssueItem.model_validate(item)
    except Exception:
        return None
    raw_summary = meta.get("ai_call_summary")
    call_summary = list(raw_summary) if isinstance(raw_summary, list) else []
    if not call_summary and isinstance(meta.get("ai_call_ledger"), list):
        call_summary = summarize_ai_diagnostics(meta)["ai_call_summary"]
    return {
        "mode": "reuse_only",
        "pdf_sha256": digest,
        "ai_issues": findings,
        "coverage": coverage or None,
        "source_revision": status["analysis_revision"],
        "resolved_state": resolved_state,
        "prior_execution": ai_exec,
        "prior_provider_stats": list(meta.get("provider_stats") or []),
        "prior_ai_configuration": meta.get("ai_configuration") or status.get("ai_configuration"),
        "prior_ai_audit_diagnostics": meta.get("ai_audit_diagnostics"),
        "prior_ai_locator_outcomes": list(meta.get("ai_locator_outcomes") or []),
        "prior_ai_window_errors": list(meta.get("ai_window_errors") or []),
        "prior_ai_error": meta.get("ai_error"),
        "prior_ai_call_summary": call_summary,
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


def resolve_reusable_ai_for_job(
    job_dir: Path, status: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """解析任务当前可复用的大模型检查结果；若任务在复用执行中被取消/失败，回退验证其保留的归档。"""
    direct = saved_reusable_ai(status)
    if direct is not None:
        return direct, None
    if isinstance(status, dict):
        job_status = str(status.get("status") or "").strip().lower()
        archive = str(status.get("ai_reuse_archive") or "").strip()
        if job_status in {"error", "cancelled"} and archive:
            try:
                archived = read_archived_reusable_ai(job_dir, archive)
                return archived, archive
            except Exception:
                return None, None
    return None, None
