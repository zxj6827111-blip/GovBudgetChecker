"""从已保存的决算结果恢复专业窗口续跑输入。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any


def saved_partial(status: dict[str, Any]) -> dict[str, Any] | None:
    result = status.get("result") or {}
    meta = result.get("meta") or {}
    coverage = meta.get("ai_coverage") or {}
    digest = coverage.get("source_pdf_sha256") or status.get("checksum")
    findings = result.get("ai_findings")
    if (status.get("report_kind") != "final" or status.get("mode") != "dual"
            or status.get("use_ai_assist") is not True or not status.get("analysis_revision")
            or coverage.get("status") != "partial" or not coverage.get("failed_units")
            or not coverage.get("windows") or not isinstance(findings, list)
            or not re.fullmatch(r"[a-f0-9]{64}", str(digest or ""))):
        return None
    return {"pdf_sha256": digest, "coverage": coverage, "ai_issues": findings,
            "resumed_units": (meta.get("ai_resume") or {}).get("units") or [],
            "source_revision": status["analysis_revision"], "prior_execution": meta.get("ai_execution") or {}}


def read_archived_partial(job_dir: Path, archive: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-f0-9]{64}", archive):
        raise ValueError("续跑归档身份无效")
    folder = job_dir / "preserved_analyses" / archive
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    stored = (folder / "status.json").read_bytes()
    files = manifest.get("files") or {}
    if (manifest.get("job_id") != job_dir.name or manifest.get("archive_sha256") != archive
            or hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() != archive
            or files.get("status.json") != hashlib.sha256(stored).hexdigest()):
        raise ValueError("续跑归档与旧版结果指纹不一致")
    previous = saved_partial(json.loads(stored))
    if previous is None or previous["source_revision"] != manifest.get("source_revision"):
        raise ValueError("旧版本缺少相符的部分完成结果或续跑回执")
    return previous
