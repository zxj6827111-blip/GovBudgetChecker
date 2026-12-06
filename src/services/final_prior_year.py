"""跨年度同口径决算原件检索与基期索引。"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

import pymupdf

_INDEX_LOCK = Lock()
_INDEX_CACHE: dict[Path, tuple[int, dict[tuple[str, int], tuple["_MetaEntry", ...]]]] = {}


@dataclass(frozen=True)
class PriorFinalSource:
    job_id: str
    pdf_path: Path
    sha256: str
    organization_name: str
    fiscal_year: int
    cover_name: str = ""


@dataclass(frozen=True)
class PriorLookup:
    source: PriorFinalSource | None
    gap: str = ""


@dataclass(frozen=True)
class _MetaEntry:
    job_id: str
    organization_id: str
    organization_name: str
    fiscal_year: int
    filename: str
    checksum: str


def _compact(value: str | None) -> str:
    return "".join(unicodedata.normalize("NFKC", value or "").split())


def extract_cover_organization_name(first_page_text: str | None) -> str:
    """从封面第一页提取归一化后的单位名称，用于识别更名/合并前的旧名。"""
    text = _compact(first_page_text)
    if not text:
        return ""
    text = re.sub(r"20\d{2}年(?:度)?(?:部门|单位)?决算(?:公开)?.*$", "", text)
    return text.strip("：:")


def clear_prior_source_cache() -> None:
    """清空跨年元数据目录缓存（供测试或目录变更后重建）。"""
    with _INDEX_LOCK:
        _INDEX_CACHE.clear()


def _parse_fiscal_year(raw: object) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if text.isdigit():
        return int(text)
    return None


def _load_upload_index(upload_root: Path) -> dict[tuple[str, int], tuple[_MetaEntry, ...]]:
    resolved = upload_root.resolve()
    mtime_ns = resolved.stat().st_mtime_ns
    with _INDEX_LOCK:
        cached = _INDEX_CACHE.get(resolved)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]

    grouped: dict[tuple[str, int], list[_MetaEntry]] = {}
    for entry in resolved.iterdir():
        if not entry.is_dir():
            continue
        meta_path = entry / "job_meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        job_id = str(meta.get("job_id") or "").strip()
        if not job_id or job_id != entry.name:
            continue
        report_kind = str(meta.get("report_kind") or "").strip().lower()
        doc_type = str(meta.get("doc_type") or "").strip().lower()
        if report_kind != "final" and not doc_type.endswith("_final"):
            continue
        org_id = str(meta.get("organization_id") or "").strip()
        fiscal_year = _parse_fiscal_year(meta.get("fiscal_year"))
        filename = str(meta.get("filename") or "").strip()
        if not org_id or fiscal_year is None or not filename:
            continue
        grouped.setdefault((org_id, fiscal_year), []).append(
            _MetaEntry(
                job_id=job_id,
                organization_id=org_id,
                organization_name=str(meta.get("organization_name") or "").strip(),
                fiscal_year=fiscal_year,
                filename=filename,
                checksum=str(meta.get("checksum") or "").strip().lower(),
            )
        )

    frozen_index = {key: tuple(items) for key, items in grouped.items()}
    with _INDEX_LOCK:
        _INDEX_CACHE[resolved] = (mtime_ns, frozen_index)
    return frozen_index


def find_prior_final_source(
    upload_root: Path,
    *,
    current_job_id: str,
    organization_id: str | None,
    organization_name: str | None,
    fiscal_year: int | None,
    department: bool,
) -> PriorLookup:
    """按 organization_id、上年度、决算文种、SHA-256 与口径检索唯一可比上年原件。"""
    del organization_name  # 严禁按名称模糊匹配，仅用 organization_id 锁定主体。
    if fiscal_year is None:
        return PriorLookup(None, "缺少报告年度，无法匹配上年决算原件")
    org_id = str(organization_id or "").strip()
    if not org_id:
        return PriorLookup(None, "缺少单位标识，无法匹配上年决算原件")
    prior_year = fiscal_year - 1
    try:
        resolved_root = upload_root.resolve()
        if not resolved_root.is_dir():
            return PriorLookup(None, f"未匹配到同一单位{prior_year}年度决算原件")
        index = _load_upload_index(resolved_root)
    except OSError:
        return PriorLookup(None, "上年决算目录未能读取")

    candidates = index.get((org_id, prior_year), ())
    by_hash: dict[str, list[tuple[_MetaEntry, Path]]] = {}
    hash_mismatch = False
    for cand in candidates:
        if cand.job_id == current_job_id:
            continue
        job_dir = (resolved_root / cand.job_id).resolve()
        pdf_path = (job_dir / cand.filename).resolve()
        if not pdf_path.is_relative_to(job_dir) or not pdf_path.is_file():
            continue
        try:
            with pdf_path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest().lower()
        except OSError:
            continue
        if not cand.checksum or digest != cand.checksum:
            hash_mismatch = True
            continue
        by_hash.setdefault(digest, []).append((cand, pdf_path))

    if not by_hash:
        if hash_mismatch:
            return PriorLookup(None, "上年原件哈希与登记不一致")
        return PriorLookup(None, f"未匹配到同一单位{prior_year}年度决算原件")
    if len(by_hash) > 1:
        return PriorLookup(None, f"上年决算存在{len(by_hash)}个不同版本原件，未自动选用")

    digest, matches = next(iter(by_hash.items()))
    chosen, chosen_pdf = min(matches, key=lambda item: item[0].job_id)

    try:
        with pymupdf.open(chosen_pdf) as doc:
            head_pages = [doc[idx].get_text("text") or "" for idx in range(min(3, doc.page_count))]
    except (RuntimeError, ValueError, OSError):
        return PriorLookup(None, "上年原件未能读取")

    head = _compact("".join(head_pages))
    has_dept = "部门决算" in head
    has_unit = "单位决算" in head
    if department and has_unit and not has_dept:
        return PriorLookup(None, "上年原件为单位口径，与本年口径不一致")
    if not department and has_dept and not has_unit:
        return PriorLookup(None, "上年原件为部门口径，与本年口径不一致")

    cover_name = extract_cover_organization_name(head_pages[0] if head_pages else "")
    return PriorLookup(
        PriorFinalSource(
            job_id=chosen.job_id,
            pdf_path=chosen_pdf,
            sha256=digest,
            organization_name=chosen.organization_name,
            fiscal_year=prior_year,
            cover_name=cover_name,
        ),
        "",
    )
