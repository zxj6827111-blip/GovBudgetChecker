"""File streaming and preview endpoints."""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
import threading
from typing import List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from starlette.concurrency import run_in_threadpool

from api import runtime
from api.auth_utils import require_job_access

router = APIRouter()

_PREVIEW_CACHE: OrderedDict[Tuple[object, ...], bytes] = OrderedDict()
_PREVIEW_CACHE_MAX_ENTRIES = 160
_PREVIEW_CACHE_MAX_BYTES = 24 * 1024 * 1024
_PREVIEW_CACHE_BYTES = 0
_PREVIEW_CACHE_LOCK = threading.Lock()

_PAGE_GEOMETRY_CACHE: OrderedDict[Tuple[str, int, int], dict] = OrderedDict()
_PAGE_GEOMETRY_CACHE_MAX_ENTRIES = 32
_PAGE_GEOMETRY_CACHE_LOCK = threading.Lock()


def _pdf_stat_sig(pdf_path: Path) -> Optional[Tuple[int, int]]:
    try:
        st = pdf_path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _resolve_source_pdf(job_id: str) -> Path:
    job_dir = runtime.UPLOAD_ROOT / job_id
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="job_id does not exist")
    try:
        return runtime.find_first_pdf(job_dir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="source pdf not found") from exc


def _parse_bbox_query(raw_bbox: Optional[str]) -> Optional[List[float]]:
    if not raw_bbox:
        return None
    parts = [item.strip() for item in raw_bbox.split(",")]
    if len(parts) != 4:
        return None
    try:
        bbox = [float(item) for item in parts]
    except Exception:
        return None
    if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
        return None
    return bbox


def _clamp_bbox(
    bbox: Optional[List[float]],
    *,
    page_width: float,
    page_height: float,
) -> Optional[List[float]]:
    if not bbox:
        return None
    x0 = min(max(float(bbox[0]), 0.0), page_width)
    y0 = min(max(float(bbox[1]), 0.0), page_height)
    x1 = min(max(float(bbox[2]), 0.0), page_width)
    y1 = min(max(float(bbox[3]), 0.0), page_height)
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1, y1]


def _expand_bbox(
    bbox: Optional[List[float]],
    *,
    page_width: float,
    page_height: float,
    padding: float,
) -> List[float]:
    if not bbox:
        return [0.0, 0.0, page_width, page_height]
    return [
        max(0.0, bbox[0] - padding),
        max(0.0, bbox[1] - padding),
        min(page_width, bbox[2] + padding),
        min(page_height, bbox[3] + padding),
    ]


def _native_to_viewport(page):
    """解析坐标（pdfplumber 的 MediaBox 顶部坐标）→ 预览图所用的可见页坐标。

    MediaBox 原点不是 (0, 0) 时两者相差一个平移；证据框按解析坐标存储，画框前必须换算。
    """
    from src.services.input_geometry import Affine, page_viewport_to_native

    try:
        transform = page_viewport_to_native(page).inverse()
    except ValueError:
        return None
    identity = Affine().values()
    return None if all(abs(v - i) < 1e-6 for v, i in zip(transform.values(), identity, strict=False)) else transform


def _page_geometry(pdf_path: Path) -> dict:
    sig = _pdf_stat_sig(pdf_path)
    cache_key = (str(pdf_path), sig[0], sig[1]) if sig is not None else None
    if cache_key is not None:
        with _PAGE_GEOMETRY_CACHE_LOCK:
            cached = _PAGE_GEOMETRY_CACHE.get(cache_key)
            if cached is not None:
                _PAGE_GEOMETRY_CACHE.move_to_end(cache_key)
                return cached

    try:
        import fitz  # PyMuPDF
    except Exception as exc:
        raise HTTPException(status_code=503, detail="PyMuPDF is not installed") from exc
    pages = {}
    with fitz.open(pdf_path) as document:
        for index, page in enumerate(document, start=1):
            transform = _native_to_viewport(page)
            if transform is not None:
                pages[str(index)] = transform.values()
    result = {"source_space": "native_rotated_mediabox_points", "target_space": "preview_page_points",
              "native_to_preview": pages}
    if cache_key is not None:
        with _PAGE_GEOMETRY_CACHE_LOCK:
            _PAGE_GEOMETRY_CACHE[cache_key] = result
            _PAGE_GEOMETRY_CACHE.move_to_end(cache_key)
            while len(_PAGE_GEOMETRY_CACHE) > _PAGE_GEOMETRY_CACHE_MAX_ENTRIES:
                _PAGE_GEOMETRY_CACHE.popitem(last=False)
    return result


def _render_preview_png(
    pdf_path: Path,
    *,
    page_number: int,
    bbox: Optional[List[float]],
    padding: float,
    scale: float,
) -> bytes:
    global _PREVIEW_CACHE_BYTES
    sig = _pdf_stat_sig(pdf_path)
    cache_key = (
        (
            str(pdf_path),
            sig[0],
            sig[1],
            int(page_number),
            tuple(round(float(v), 3) for v in bbox) if bbox else None,
            round(float(padding), 3),
            round(float(scale), 3),
        )
        if sig is not None
        else None
    )
    if cache_key is not None:
        with _PREVIEW_CACHE_LOCK:
            cached = _PREVIEW_CACHE.get(cache_key)
            if cached is not None:
                _PREVIEW_CACHE.move_to_end(cache_key)
                return cached

    try:
        import fitz  # PyMuPDF
    except Exception as exc:
        raise HTTPException(status_code=503, detail="PyMuPDF is not installed") from exc

    with fitz.open(pdf_path) as document:
        if page_number < 1 or page_number > document.page_count:
            raise HTTPException(status_code=404, detail="page out of range")

        page = document.load_page(page_number - 1)
        page_rect = page.rect
        transform = _native_to_viewport(page)
        if bbox and transform is not None:
            bbox = transform.box(bbox)
        clamped_bbox = _clamp_bbox(
            bbox,
            page_width=float(page_rect.width),
            page_height=float(page_rect.height),
        )
        clip_bbox = _expand_bbox(
            clamped_bbox,
            page_width=float(page_rect.width),
            page_height=float(page_rect.height),
            padding=padding,
        )

        if clamped_bbox:
            page.draw_rect(fitz.Rect(*clamped_bbox), color=(1, 0, 0), width=2.5, overlay=True)

        matrix = fitz.Matrix(scale, scale)
        pixmap = page.get_pixmap(matrix=matrix, clip=fitz.Rect(*clip_bbox), alpha=False)
        png_bytes = pixmap.tobytes("png")

    if cache_key is not None and len(png_bytes) <= _PREVIEW_CACHE_MAX_BYTES:
        with _PREVIEW_CACHE_LOCK:
            previous = _PREVIEW_CACHE.pop(cache_key, None)
            if previous is not None:
                _PREVIEW_CACHE_BYTES -= len(previous)
            _PREVIEW_CACHE[cache_key] = png_bytes
            _PREVIEW_CACHE_BYTES += len(png_bytes)
            while (
                len(_PREVIEW_CACHE) > _PREVIEW_CACHE_MAX_ENTRIES
                or _PREVIEW_CACHE_BYTES > _PREVIEW_CACHE_MAX_BYTES
            ) and _PREVIEW_CACHE:
                _, evicted = _PREVIEW_CACHE.popitem(last=False)
                _PREVIEW_CACHE_BYTES -= len(evicted)
    return png_bytes


@router.get("/api/files/{job_id}/source")
async def get_source_pdf(job_id: str, request: Request, checksum: Optional[str] = Query(None, pattern="^[a-f0-9]{64}$")):
    require_job_access(request, job_id, include_detail=False)
    pdf_path = _resolve_source_pdf(job_id)
    if checksum:
        import hashlib
        def digest():
            with pdf_path.open("rb") as handle:
                return hashlib.file_digest(handle, "sha256").hexdigest()
        if await run_in_threadpool(digest) != checksum:
            raise HTTPException(409, "原件与所选文件版本不一致，请刷新材料后重试")
    return FileResponse(str(pdf_path), media_type="application/pdf", filename=pdf_path.name)


@router.get("/api/files/{job_id}/preview")
async def get_source_preview(
    request: Request,
    job_id: str,
    page: int = Query(default=1, ge=1),
    bbox: Optional[str] = Query(default=None),
    padding: float = Query(default=24.0, ge=0.0, le=200.0),
    scale: float = Query(default=2.0, ge=0.5, le=4.0),
):
    require_job_access(request, job_id, include_detail=False)
    pdf_path = _resolve_source_pdf(job_id)
    parsed_bbox = _parse_bbox_query(bbox)
    png_bytes = await run_in_threadpool(_render_preview_png,
        pdf_path,
        page_number=page,
        bbox=parsed_bbox,
        padding=padding,
        scale=scale,
    )
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/api/files/{job_id}/page-geometry")
async def get_page_geometry(request: Request, job_id: str):
    """只列出解析坐标与预览坐标不一致的页；前端在预览图上画框前按此换算。"""
    require_job_access(request, job_id, include_detail=False)
    pdf_path = _resolve_source_pdf(job_id)
    return await run_in_threadpool(_page_geometry, pdf_path)
