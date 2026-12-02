"""人工复核清单的批量只读查询；不按文件名猜材料归属，不在浏览时创建会话。"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import logging
import os
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
import weakref

from starlette.concurrency import run_in_threadpool

from api import runtime
from src.schemas.issues import COMPLETED_JOB_STATUSES, normalize_job_status
from src.schemas.review_worklist import ReviewWorklistData, ReviewWorklistItem
from src.utils.reporting_year import to_reporting_year
from src.services.material_detail_query_service import (
    _RUN_SUMMARY_METADATA_PROJECTION, _RUN_VERSION_JOIN, select_current_run,
)
from src.services.material_ledger_query_service import MaterialSlotFilters
from src.services.review_context_query import _json_value, analysis_from_run_row
from src.services.review_lifecycle_service import (
    build_worklist_review_summary,
    compute_worklist_signoff_only,
    load_worklist_problem_snapshots,
    resolve_worklist_session_state,
)
from src.services.review_worklist_query import ReviewWorklistFilters, build_worklist_page_view, sort_worklist_items

logger = logging.getLogger(__name__)

WORKLIST_STATUSES = ("pending", "in_progress", "invalidated", "completed", "waiting_analysis", "history_only")
PENDING_STATUSES = frozenset(("pending", "in_progress", "invalidated"))

_WORKLIST_SUMMARY_CACHE_SCHEMA_VERSION = 2
_WORKLIST_SUMMARY_CACHE_MAX_SIZE = max(
    2048,
    int(os.getenv("WORKLIST_SUMMARY_CACHE_MAX_SIZE", "16384") or 16384),
)
_WORKLIST_Q2_BATCH_SIZE = max(
    20,
    int(os.getenv("WORKLIST_Q2_BATCH_SIZE", "100") or 100),
)
_WORKLIST_SUMMARY_CACHE_FILENAME = ".review_worklist_cache.json"
_WORKLIST_SUMMARY_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}
_WORKLIST_CACHE_LOCK = threading.RLock()
_DISK_CACHE_LOADED = False
_FAKE_CONN_IDS: "weakref.WeakKeyDictionary[Any, int]" = weakref.WeakKeyDictionary()
_NEXT_CONN_ID = 0


def clear_worklist_summary_cache() -> None:
    """清空复核清单内存摘要缓存（主要供测试与重算后强制刷新使用）。"""
    global _DISK_CACHE_LOADED
    with _WORKLIST_CACHE_LOCK:
        _WORKLIST_SUMMARY_CACHE.clear()
        _DISK_CACHE_LOADED = False


def invalidate_worklist_summary_cache(job_ids: Optional[Sequence[str]] = None) -> None:
    """按任务或全量失效复核清单摘要缓存。"""
    targets = {str(item or "").strip() for item in (job_ids or ()) if str(item or "").strip()}
    if not targets:
        clear_worklist_summary_cache()
        return
    with _WORKLIST_CACHE_LOCK:
        stale_keys = [
            key
            for key, entry in _WORKLIST_SUMMARY_CACHE.items()
            if str((entry.get("sig") or ("",) * 5)[4] or "") in targets
        ]
        for key in stale_keys:
            _WORKLIST_SUMMARY_CACHE.pop(key, None)


def _is_testing_env() -> bool:
    return os.getenv("TESTING", "").strip().lower() in {"1", "true", "yes"}


def _cache_scope(conn: Any) -> str:
    global _NEXT_CONN_ID
    module = str(getattr(type(conn), "__module__", "") or "")
    if module.startswith("asyncpg"):
        return "pg"
    with _WORKLIST_CACHE_LOCK:
        token = _FAKE_CONN_IDS.get(conn)
        if token is None:
            _NEXT_CONN_ID += 1
            token = _NEXT_CONN_ID
            try:
                _FAKE_CONN_IDS[conn] = token
            except TypeError:
                return f"conn:{id(conn)}"
        return f"conn:{token}"


def _disk_cache_path() -> Any:
    return runtime.UPLOAD_ROOT / _WORKLIST_SUMMARY_CACHE_FILENAME


def _freeze_sig(value: Any) -> Any:
    """将磁盘反序列化后的嵌套 list 递归转为 tuple，保证与内存签名逐层可比。"""
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_sig(item) for item in value)
    return value


def _thaw_sig(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_thaw_sig(item) for item in value]
    return value


def _ensure_disk_cache_loaded(scope: str) -> None:
    global _DISK_CACHE_LOADED
    if scope != "pg" or _is_testing_env():
        return
    with _WORKLIST_CACHE_LOCK:
        if _DISK_CACHE_LOADED:
            return
        _DISK_CACHE_LOADED = True
    payload = runtime.read_json_file(_disk_cache_path(), default={})
    if not isinstance(payload, dict) or payload.get("version") != _WORKLIST_SUMMARY_CACHE_SCHEMA_VERSION:
        return
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return
    with _WORKLIST_CACHE_LOCK:
        for slot_id, entry in entries.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("sig"), list):
                continue
            key = (scope, str(slot_id))
            if key not in _WORKLIST_SUMMARY_CACHE:
                _WORKLIST_SUMMARY_CACHE[key] = {
                    "sig": _freeze_sig(entry["sig"]),
                    "pending_findings": entry.get("pending_findings"),
                    "pending_checks": entry.get("pending_checks"),
                    "total_findings": entry.get("total_findings"),
                    "decided_findings": entry.get("decided_findings"),
                    "pending_by_severity": entry.get("pending_by_severity") or {},
                    "pages": entry.get("pages"),
                }
                if len(_WORKLIST_SUMMARY_CACHE) >= _WORKLIST_SUMMARY_CACHE_MAX_SIZE:
                    break


def _persist_disk_cache(scope: str) -> None:
    if scope != "pg" or _is_testing_env():
        return
    with _WORKLIST_CACHE_LOCK:
        entries = {
            slot_id: {
                "sig": _thaw_sig(entry["sig"]),
                "pending_findings": entry.get("pending_findings"),
                "pending_checks": entry.get("pending_checks"),
                "total_findings": entry.get("total_findings"),
                "decided_findings": entry.get("decided_findings"),
                "pending_by_severity": entry.get("pending_by_severity") or {},
                "pages": entry.get("pages"),
            }
            for (entry_scope, slot_id), entry in _WORKLIST_SUMMARY_CACHE.items()
            if entry_scope == scope
        }
    try:
        runtime.write_json_file(
            _disk_cache_path(),
            {"version": _WORKLIST_SUMMARY_CACHE_SCHEMA_VERSION, "entries": entries},
        )
    except Exception:
        logger.warning("Failed to persist review worklist summary cache", exc_info=True)


def _remember_cached_summary(
    scope: str,
    slot_id: str,
    sig: Tuple[Any, ...],
    pending_findings: Optional[int],
    pending_checks: Optional[int],
    *,
    total_findings: Optional[int] = None,
    decided_findings: Optional[int] = None,
    pending_by_severity: Optional[Dict[str, int]] = None,
    pages: Optional[int] = None,
) -> None:
    key = (scope, slot_id)
    with _WORKLIST_CACHE_LOCK:
        _WORKLIST_SUMMARY_CACHE.pop(key, None)
        _WORKLIST_SUMMARY_CACHE[key] = {
            "sig": sig,
            "pending_findings": pending_findings,
            "pending_checks": pending_checks,
            "total_findings": total_findings,
            "decided_findings": decided_findings,
            "pending_by_severity": dict(pending_by_severity or {}),
            "pages": pages,
        }
        while len(_WORKLIST_SUMMARY_CACHE) > _WORKLIST_SUMMARY_CACHE_MAX_SIZE:
            _WORKLIST_SUMMARY_CACHE.pop(next(iter(_WORKLIST_SUMMARY_CACHE)))


def _get_cached_summary(scope: str, slot_id: str, sig: Tuple[Any, ...]) -> Optional[Dict[str, Any]]:
    key = (scope, slot_id)
    with _WORKLIST_CACHE_LOCK:
        entry = _WORKLIST_SUMMARY_CACHE.get(key)
        if entry is None or entry.get("sig") != sig:
            return None
        _WORKLIST_SUMMARY_CACHE.pop(key, None)
        _WORKLIST_SUMMARY_CACHE[key] = entry
        return entry


def _moment(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 1e12 else value, timezone.utc).isoformat()
        except (OverflowError, ValueError, OSError):
            return None
    return str(value)


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_history(raw_history: Any) -> Tuple[List[Dict[str, Any]], Set[str]]:
    history_raw = _json_value(raw_history)
    history: List[Dict[str, Any]] = []
    session_ids: Set[str] = set()
    for session in history_raw if isinstance(history_raw, list) else []:
        if not isinstance(session, dict):
            continue
        item = dict(session)
        item["review_session_id"] = str(item.get("id") or "")
        history.append(item)
        if item["review_session_id"]:
            session_ids.add(item["review_session_id"])
    return history, session_ids


def _is_run_cacheable(run: Dict[str, Any]) -> bool:
    return (
        run.get("result_id") is not None
        and normalize_job_status(run.get("status")) in COMPLETED_JOB_STATUSES
    )


def _stat_sig(path: Any) -> Optional[Tuple[int, int]]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _build_cache_signature(
    run: Dict[str, Any],
    effective_decisions: Sequence[Dict[str, Any]],
) -> Tuple[Any, ...]:
    job_uuid = str(run.get("job_uuid") or "")
    workflow_sig = runtime._workflow_job_signature(job_uuid) if job_uuid else ""
    ignored_sig = _stat_sig(runtime.get_ignored_issues_path(runtime.UPLOAD_ROOT / job_uuid)) if job_uuid else None
    # 仅在存在人工工作流判定或忽略清单时 status.json 才参与问题投影（无判定时从不读取 status.json）。
    status_sig = (
        _stat_sig(runtime.UPLOAD_ROOT / job_uuid / "status.json")
        if job_uuid and (workflow_sig or ignored_sig is not None)
        else None
    )
    decision_sig = tuple(
        sorted(
            (str(d.get("obligation_id") or ""), str(d.get("decision") or ""))
            for d in effective_decisions
        )
    )
    return (
        _WORKLIST_SUMMARY_CACHE_SCHEMA_VERSION,
        str(run.get("slot_id") or ""),
        int(run.get("current_document_version_id") or 0),
        int(run.get("id") or 0),
        job_uuid,
        str(run.get("status") or ""),
        run.get("analysis_revision"),
        str(run.get("analysis_result_fingerprint") or ""),
        _moment(run.get("updated_at")),
        int(run.get("result_id") or 0),
        workflow_sig,
        ignored_sig,
        runtime._review_group_directory_signature(runtime.UPLOAD_ROOT / job_uuid) if job_uuid else 0,
        status_sig,
        decision_sig,
    )


def _select_accessible_runs(
    grouped: Dict[str, List[Dict[str, Any]]],
    job_accessible: Callable[[str], bool],
) -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    with runtime.org_batch_read():
        for slot_rows in grouped.values():
            run = select_current_run([row for row in slot_rows if row.get("id") is not None])
            if run is not None and job_accessible(str(run.get("job_uuid") or "")):
                runs.append(run)
    return runs


def _lookup_cached_runs(
    scope: str,
    targets: Sequence[Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]],
    decisions_by_session: Dict[str, List[Dict[str, Any]]],
) -> Tuple[Dict[str, Dict[str, Any]], List[Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]]]:
    _ensure_disk_cache_loaded(scope)
    cached_hits: Dict[str, Dict[str, Any]] = {}
    misses: List[Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]] = []
    for run, history, session_state in targets:
        slot_id = str(run["slot_id"])
        if _is_run_cacheable(run):
            eff_id = session_state.get("effective_session_id")
            eff_decisions = decisions_by_session.get(eff_id, []) if eff_id else []
            sig = _build_cache_signature(run, eff_decisions)
            hit = _get_cached_summary(scope, slot_id, sig)
            if hit is not None:
                cached_hits[slot_id] = {
                    "pending_findings": hit.get("pending_findings"),
                    "pending_checks": hit.get("pending_checks"),
                    "total_findings": hit.get("total_findings"),
                    "decided_findings": hit.get("decided_findings"),
                    "pending_by_severity": dict(hit.get("pending_by_severity") or {}),
                    "pages": hit.get("pages"),
                }
                continue
        misses.append((run, history, session_state))
    return cached_hits, misses


def _compute_missed_summaries(
    scope: str,
    missed_candidates: Sequence[Tuple[Dict[str, Any], List[Dict[str, Any]]]],
    decisions_by_session: Dict[str, List[Dict[str, Any]]],
) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], bool]:
    """在单次线程池调用中批量装载工作流快照、预解码 JSON 并计算摘要。"""
    completed_job_ids = [
        str(row.get("job_uuid") or "")
        for row, _history in missed_candidates
        if row.get("job_uuid")
        and row.get("result_id") is not None
        and normalize_job_status(row.get("status")) in COMPLETED_JOB_STATUSES
    ]
    snapshots = load_worklist_problem_snapshots(completed_job_ids)
    computed: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    dirty_cache = False
    for row, history in missed_candidates:
        for field in ("metadata", "ai_findings", "rule_findings", "merged_result"):
            if field in row and isinstance(row[field], str):
                row[field] = _json_value(row[field])
        analysis = analysis_from_run_row(row, int(row["current_document_version_id"]))
        job_uuid = str(analysis.job_uuid or "")
        session_decisions = [
            decision
            for session in history
            for decision in decisions_by_session.get(session["review_session_id"], [])
        ]
        summary = build_worklist_review_summary(
            row,
            analysis,
            history,
            session_decisions,
            problem_snapshot=snapshots.get(job_uuid) if analysis.completed else None,
        )
        computed.append((row, summary))
        if analysis.completed and _is_run_cacheable(row):
            post_session_state = resolve_worklist_session_state(
                row,
                document_version_id=analysis.document_version_id,
                job_uuid=analysis.job_uuid,
                analysis_revision=analysis.analysis_revision,
                completed=analysis.completed,
                history=history,
            )
            eff_id = post_session_state.get("effective_session_id")
            eff_decisions = decisions_by_session.get(eff_id, []) if eff_id else []
            sig = _build_cache_signature(row, eff_decisions)
            _remember_cached_summary(
                scope,
                str(row["slot_id"]),
                sig,
                summary.get("pending_findings"),
                summary.get("pending_checks"),
                total_findings=summary.get("total_findings"),
                decided_findings=summary.get("decided_findings"),
                pending_by_severity=summary.get("pending_by_severity"),
                pages=summary.get("pages"),
            )
            dirty_cache = True
    return computed, dirty_cache


async def _fetch_visible_runs(
    conn: Any,
    *,
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
) -> List[Dict[str, Any]]:
    where, params = MaterialSlotFilters(visible_org_ids=visible_org_ids).where()
    # 第一段：当前文件上的全部运行与会话，只取挑选当前运行所需的轻量列。
    # 当前运行仍由详情页的排序函数选择（只看时间与 id）。
    rows = await conn.fetch(
        f"""
        WITH visible_slots AS (SELECT * FROM material_slots WHERE {where})
        SELECT s.id::text AS slot_id, s.current_document_version_id,
               s.subject_org_id, s.subject_org_name, s.department_name,
               s.subject_kind, s.material_scope, s.fiscal_year, s.report_kind,
               s.mapping_key, s.applicability_status, s.caliber_conflict_candidate,
               s.updated_at AS slot_updated_at,
               v.original_filename, v.id AS document_version_id,
               j.id, j.job_uuid, j.status, j.analysis_revision, j.current_fact_revision_id,
               j.analysis_result_fingerprint,
               j.started_at, j.completed_at, j.created_at, j.updated_at,
               r.id AS result_id,
               sessions.history
        FROM visible_slots s
        JOIN fiscal_document_versions v ON v.id = s.current_document_version_id AND v.slot_id = s.id
        LEFT JOIN analysis_jobs j ON {_RUN_VERSION_JOIN}
        LEFT JOIN analysis_results r ON r.job_id = j.id
        LEFT JOIN LATERAL (
            SELECT jsonb_agg(to_jsonb(rs) ORDER BY rs.created_at DESC, rs.id DESC) AS history
            FROM review_sessions rs WHERE rs.slot_id = s.id
        ) sessions ON TRUE
        """, *params,
    )
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["slot_id"]), []).append(dict(row))
    if not grouped:
        return []
    return await run_in_threadpool(_select_accessible_runs, grouped, job_accessible)


async def _fetch_history_only_items(
    conn: Any,
    jobs: Sequence[Dict[str, Any]],
) -> List[ReviewWorklistItem]:
    # 有精确关联的旧运行不能再次成为待办；无关联的历史结果保留只读入口。
    job_ids = [str(job.get("job_id")) for job in jobs if job.get("job_id")]
    links = await conn.fetch(
        f"""SELECT j.job_uuid FROM analysis_jobs j
            JOIN fiscal_document_versions v ON {_RUN_VERSION_JOIN}
            WHERE j.job_uuid = ANY($1::text[]) AND v.slot_id IS NOT NULL""", job_ids,
    ) if job_ids else []
    linked = {str(row["job_uuid"]) for row in links}
    items: List[ReviewWorklistItem] = []
    for job in jobs:
        job_id = str(job.get("job_id") or "")
        if not job_id or job_id in linked or normalize_job_status(job.get("status")) not in COMPLETED_JOB_STATUSES:
            continue
        report_kind = job.get("report_kind") or "unknown"
        fiscal_year = job.get("report_year")
        items.append(ReviewWorklistItem(
            item_id=f"history:{job_id}", job_id=job_id, review_status="history_only",
            filename=job.get("filename"), organization_id=job.get("organization_id"),
            organization_name=job.get("organization_name"), fiscal_year=fiscal_year,
            reporting_year=to_reporting_year(fiscal_year, report_kind),
            report_kind=report_kind, updated_at=_moment(job.get("updated_ts") or job.get("ts")),
        ))
    return items


def _build_shell_entry(run: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any], Set[str], ReviewWorklistItem]:
    history, session_ids = _parse_history(run.get("history"))
    completed = _is_run_cacheable(run)
    doc_version_id = _int_or_none(run.get("current_document_version_id"))
    session_state = resolve_worklist_session_state(
        run,
        document_version_id=doc_version_id,
        job_uuid=str(run.get("job_uuid") or "") or None,
        analysis_revision=_int_or_none(run.get("analysis_revision")),
        completed=completed,
        history=history,
    )
    item = ReviewWorklistItem(
        item_id=f"slot:{run['slot_id']}",
        slot_id=run["slot_id"],
        job_id=str(run.get("job_uuid") or "") or None,
        document_version_id=doc_version_id,
        filename=run.get("original_filename"),
        organization_id=run.get("subject_org_id"),
        organization_name=run.get("subject_org_name"),
        department_name=run.get("department_name"),
        fiscal_year=run.get("fiscal_year"),
        reporting_year=to_reporting_year(run.get("fiscal_year"), run.get("report_kind") or "unknown"),
        report_kind=run.get("report_kind") or "unknown",
        review_status=session_state["review_status"],
        signoff_only=False,
        pending_findings=None,
        pending_checks=None,
        reviewer=session_state["reviewer"],
        reviewed_at=session_state["reviewed_at"],
        updated_at=_moment(run.get("updated_at") or run.get("slot_updated_at")),
    )
    return run, history, session_state, session_ids, item


async def _hydrate_run_summaries(
    conn: Any,
    entries: Sequence[Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any], Set[str]]],
) -> Tuple[Dict[str, Dict[str, Any]], Set[str]]:
    """批量补齐复核摘要计数（优先命中缓存，未命中再回源 Q2 并单次线程池计算）。"""
    if not entries:
        return {}, set()
    scope = _cache_scope(conn)
    session_ids: Set[str] = set()
    targets: List[Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]] = []
    for run, history, session_state, run_session_ids in entries:
        session_ids.update(run_session_ids)
        targets.append((run, history, session_state))

    decisions = await conn.fetch(
        """SELECT review_session_id::text AS review_session_id, obligation_id, decision
           FROM review_obligation_decisions WHERE review_session_id::text = ANY($1::text[])""",
        list(session_ids),
    ) if session_ids else []
    decisions_by_session: Dict[str, List[Dict[str, Any]]] = {}
    for decision in decisions:
        decisions_by_session.setdefault(str(decision["review_session_id"]), []).append(dict(decision))

    cached_hits, misses = await run_in_threadpool(
        _lookup_cached_runs, scope, targets, decisions_by_session
    )
    summaries_by_slot: Dict[str, Dict[str, Any]] = {}
    for run, _history, session_state in targets:
        slot_id = str(run["slot_id"])
        hit = cached_hits.get(slot_id)
        if hit is not None:
            pending_findings = hit.get("pending_findings")
            summaries_by_slot[slot_id] = {
                "review_status": session_state["review_status"],
                "signoff_only": compute_worklist_signoff_only(
                    completed=True,
                    review_status=session_state["review_status"],
                    analysis_status=run.get("status"),
                    pending_findings=pending_findings,
                ),
                "pending_findings": pending_findings,
                "pending_checks": hit.get("pending_checks"),
                "total_findings": hit.get("total_findings"),
                "decided_findings": hit.get("decided_findings"),
                "pending_by_severity": dict(hit.get("pending_by_severity") or {}),
                "pages": hit.get("pages"),
                "reviewer": session_state["reviewer"],
                "reviewed_at": session_state["reviewed_at"],
                "_job_uuid": str(run.get("job_uuid") or "") or None,
                "_document_version_id": int(run["current_document_version_id"]),
                "_updated_at": _moment(run.get("updated_at") or run.get("slot_updated_at")),
            }

    vanished_slots: Set[str] = set()
    any_dirty = False
    for offset in range(0, len(misses), _WORKLIST_Q2_BATCH_SIZE):
        chunk = misses[offset : offset + _WORKLIST_Q2_BATCH_SIZE]
        missed_ids = [int(run["id"]) for run, _h, _s in chunk]
        # 第二段：分批为缓存未命中的当前运行取摘要要读的字段与分析结论，
        # 控制全量预热峰值内存；非当前运行与已缓存运行不再传输。
        details = await conn.fetch(
            f"""SELECT j.id, j.status, j.analysis_revision, j.current_fact_revision_id, j.analysis_result_fingerprint,
                       {_RUN_SUMMARY_METADATA_PROJECTION},
                       r.id AS result_id, r.ai_findings, r.rule_findings, r.merged_result
                FROM analysis_jobs j LEFT JOIN analysis_results r ON r.job_id = j.id
                WHERE j.id = ANY($1::bigint[])""",
            missed_ids,
        )
        details_by_job = {int(row["id"]): dict(row) for row in details}
        missed_candidates: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
        for run, history, _session_state in chunk:
            detail = details_by_job.get(int(run["id"]))
            if detail is None:
                vanished_slots.add(str(run["slot_id"]))
                continue
            merged_run = {**run, **detail}
            missed_candidates.append((merged_run, history))
        if missed_candidates:
            computed, dirty = await run_in_threadpool(
                _compute_missed_summaries, scope, missed_candidates, decisions_by_session
            )
            any_dirty = any_dirty or dirty
            for row, summary in computed:
                slot_id = str(row["slot_id"])
                summaries_by_slot[slot_id] = {
                    **summary,
                    "_job_uuid": str(row.get("job_uuid") or "") or None,
                    "_document_version_id": int(row["current_document_version_id"]),
                    "_updated_at": _moment(row.get("updated_at") or row.get("slot_updated_at")),
                }
    if any_dirty:
        await run_in_threadpool(_persist_disk_cache, scope)
    return summaries_by_slot, vanished_slots


async def load_review_worklist(
    conn: Any, *, jobs: List[Dict[str, Any]], visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool], viewer: str,
    include_summary_counts: bool = True,
    sort: Optional[str] = None,
) -> ReviewWorklistData:
    runs = await _fetch_visible_runs(
        conn, visible_org_ids=visible_org_ids, job_accessible=job_accessible
    )
    shells = [_build_shell_entry(run) for run in runs]

    items: List[ReviewWorklistItem] = []
    if include_summary_counts:
        summaries_by_slot, vanished_slots = await _hydrate_run_summaries(
            conn, [(run, history, session_state, sids) for run, history, session_state, sids, _item in shells]
        )
        for run, _history, _session_state, _sids, item in shells:
            slot_id = str(run["slot_id"])
            if slot_id in vanished_slots:
                continue
            summary = summaries_by_slot.get(slot_id)
            if summary is None:
                items.append(item)
                continue
            items.append(ReviewWorklistItem(
                item_id=item.item_id,
                slot_id=item.slot_id,
                job_id=summary.get("_job_uuid") or item.job_id,
                document_version_id=summary.get("_document_version_id") or item.document_version_id,
                filename=item.filename,
                organization_id=item.organization_id,
                organization_name=item.organization_name,
                department_name=item.department_name,
                fiscal_year=item.fiscal_year,
                report_kind=item.report_kind,
                updated_at=summary.get("_updated_at") or item.updated_at,
                review_status=summary["review_status"],
                signoff_only=bool(summary["signoff_only"]),
                pending_findings=summary["pending_findings"],
                pending_checks=summary["pending_checks"],
                total_findings=summary.get("total_findings"),
                decided_findings=summary.get("decided_findings"),
                pending_by_severity=dict(summary.get("pending_by_severity") or {}),
                pages=summary.get("pages"),
                reviewer=summary["reviewer"],
                reviewed_at=summary["reviewed_at"],
            ))
    else:
        items.extend(item for _run, _history, _session_state, _sids, item in shells)

    items.extend(await _fetch_history_only_items(conn, jobs))
    if sort == "severity":
        sort_worklist_items(items, "severity")
    counts = Counter(item.review_status for item in items)
    return ReviewWorklistData(
        items=items, counts={status: counts[status] for status in WORKLIST_STATUSES},
        pending_total=sum(counts[status] for status in PENDING_STATUSES), viewer=viewer,
    )


async def load_review_worklist_page(
    conn: Any,
    *,
    jobs: List[Dict[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    viewer: str,
    filters: ReviewWorklistFilters,
    page: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    """服务端筛选与分页：只为当前页（默认 20 条）回源/计算问题数与待核对检查数。"""
    runs = await _fetch_visible_runs(
        conn, visible_org_ids=visible_org_ids, job_accessible=job_accessible
    )
    shells = [_build_shell_entry(run) for run in runs]
    shell_by_slot: Dict[str, Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any], Set[str]]] = {
        str(run["slot_id"]): (run, history, session_state, sids)
        for run, history, session_state, sids, _item in shells
    }

    all_items: List[ReviewWorklistItem] = [item for _run, _h, _s, _sids, item in shells]
    all_items.extend(await _fetch_history_only_items(conn, jobs))

    pre_hydrated = False
    if filters.sort == "severity" and shells:
        all_slot_entries = [(run, history, session_state, sids) for run, history, session_state, sids, _item in shells]
        summaries_by_slot, vanished_slots = await _hydrate_run_summaries(conn, all_slot_entries)
        pre_hydrated = True
        hydrated_all: List[ReviewWorklistItem] = []
        for item in all_items:
            slot_id = item.slot_id
            if slot_id and slot_id in vanished_slots:
                continue
            summary = summaries_by_slot.get(slot_id) if slot_id else None
            if summary is not None:
                item = item.model_copy(
                    update={
                        "review_status": summary["review_status"],
                        "signoff_only": bool(summary["signoff_only"]),
                        "pending_findings": summary["pending_findings"],
                        "pending_checks": summary["pending_checks"],
                        "total_findings": summary.get("total_findings"),
                        "decided_findings": summary.get("decided_findings"),
                        "pending_by_severity": dict(summary.get("pending_by_severity") or {}),
                        "pages": summary.get("pages"),
                        "reviewer": summary["reviewer"],
                        "reviewed_at": summary["reviewed_at"],
                    }
                )
            hydrated_all.append(item)
        all_items = hydrated_all

    counts = Counter(item.review_status for item in all_items)
    data = ReviewWorklistData(
        items=all_items,
        counts={status: counts[status] for status in WORKLIST_STATUSES},
        pending_total=sum(counts[status] for status in PENDING_STATUSES),
        viewer=viewer,
    )
    page_view = build_worklist_page_view(data, filters, page=page, page_size=page_size)

    if not pre_hydrated:
        visible_slot_entries = [
            shell_by_slot[row["slot_id"]]
            for row in page_view["items"]
            if row.get("slot_id") and row["slot_id"] in shell_by_slot
        ]
        if visible_slot_entries:
            summaries_by_slot, vanished_slots = await _hydrate_run_summaries(conn, visible_slot_entries)
            hydrated_items = []
            for row in page_view["items"]:
                slot_id = row.get("slot_id")
                if slot_id and slot_id in vanished_slots:
                    continue
                summary = summaries_by_slot.get(slot_id) if slot_id else None
                if summary is not None:
                    row["review_status"] = summary["review_status"]
                    row["signoff_only"] = bool(summary["signoff_only"])
                    row["pending_findings"] = summary["pending_findings"]
                    row["pending_checks"] = summary["pending_checks"]
                    row["total_findings"] = summary.get("total_findings")
                    row["decided_findings"] = summary.get("decided_findings")
                    row["pending_by_severity"] = dict(summary.get("pending_by_severity") or {})
                    row["pages"] = summary.get("pages")
                    row["reviewer"] = summary["reviewer"]
                    row["reviewed_at"] = summary["reviewed_at"]
                hydrated_items.append(row)
            page_view["items"] = hydrated_items
    return page_view


async def warm_review_worklist_cache(conn: Any) -> int:
    """服务启动后在后台预热已完成材料的复核清单摘要缓存。"""
    data = await load_review_worklist(
        conn,
        jobs=[],
        visible_org_ids=None,
        job_accessible=lambda _job_id: True,
        viewer="system",
        include_summary_counts=True,
    )
    return len(data.items)
