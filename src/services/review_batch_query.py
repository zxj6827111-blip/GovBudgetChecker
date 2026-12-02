"""跨材料同类待判定问题查询、清单右侧预览抽屉与规则误报反馈统计。"""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from api import runtime
from src.schemas.review_lifecycle import RESOLVED_ISSUE_STATUSES
from src.services import (
    issue_workflow_store,
    review_context_query,
    review_lifecycle_service,
    review_session_store,
)
from src.services.review_problem_set import (
    _display_issues,
    _dedupe_by_id,
    collect_review_problems,
    finding_rule_id,
    problem_status,
)
from src.services.review_worklist_service import PENDING_STATUSES, load_review_worklist

_SEVERITY_RANK: Dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
    "manual_review": 4,
}
_NO_BATCH_SEVERITIES = frozenset(("critical", "high"))
_UNIDENTIFIED_RULE = "UNKNOWN"


def _normalize_severity(raw: Any, *, is_manual_review: bool = False) -> str:
    value = str(raw or "").strip().lower()
    if value in {"critical", "fatal"}:
        return "critical"
    if value in {"high", "error"}:
        return "high"
    if value in {"medium", "warn", "warning"}:
        return "medium"
    if value == "manual_review" or is_manual_review:
        return "manual_review"
    if value == "low":
        return "low"
    return "low"


def _finding_page(item: Mapping[str, Any]) -> Optional[int]:
    loc = item.get("location") if isinstance(item.get("location"), Mapping) else {}
    for candidate in (item.get("page_number"), item.get("page"), loc.get("page"), loc.get("page_number")):
        if isinstance(candidate, bool):
            continue
        if isinstance(candidate, int) and candidate > 0:
            return candidate
        if isinstance(candidate, float) and candidate > 0:
            return int(candidate)
        if isinstance(candidate, str) and candidate.strip().isdigit():
            parsed = int(candidate.strip())
            if parsed > 0:
                return parsed
    evidence = item.get("evidence")
    if isinstance(evidence, list):
        for ev in evidence:
            if not isinstance(ev, Mapping):
                continue
            pg = ev.get("page") or ev.get("page_number")
            if isinstance(pg, int) and pg > 0:
                return pg
    return None


def _finding_quote(item: Mapping[str, Any]) -> str:
    evidence = item.get("evidence")
    if isinstance(evidence, list):
        for ev in evidence:
            if isinstance(ev, Mapping):
                text = str(ev.get("text") or ev.get("quote") or "").strip()
                if text:
                    return text[:180]
    for key in ("snippet", "quote", "message", "description"):
        text = str(item.get(key) or "").strip()
        if text:
            return text[:180]
    return ""


def _finding_rule_id(item: Mapping[str, Any]) -> str:
    return finding_rule_id(item) or _UNIDENTIFIED_RULE


def _raw_findings_by_id(
    *,
    ai_findings: Any = None,
    rule_findings: Any = None,
    merged_result: Any = None,
    result: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    display = _display_issues(
        ai_findings=ai_findings,
        rule_findings=rule_findings,
        merged_result=merged_result,
        result=result,
    )
    combined = _dedupe_by_id(display)
    mapped: Dict[str, Dict[str, Any]] = {}
    for idx, raw in enumerate(combined):
        issue_id = str(raw.get("id") or "").strip()
        if issue_id:
            mapped[issue_id] = raw
    return mapped


def _load_job_payload_best_effort(job_id: str) -> Optional[Dict[str, Any]]:
    try:
        return runtime.get_job_status_payload(job_id, apply_issue_filters=False)
    except HTTPException:
        return None


def _build_material_pending_findings(
    *,
    job_id: str,
    slot_id: Optional[str],
    organization_name: Optional[str],
    fiscal_year: Optional[int],
    report_kind: str,
    filename: Optional[str],
    result_row: Optional[Dict[str, Any]],
    snapshot: Dict[str, Any],
    decision_revisions: Optional[Mapping[str, int]] = None,
    include_details: bool = True,
) -> List[Dict[str, Any]]:
    has_db_result = isinstance(result_row, dict) and any(
        result_row.get(key) is not None
        for key in ("ai_findings", "rule_findings", "merged_result")
    )
    payload = {} if has_db_result else (_load_job_payload_best_effort(job_id) or {})
    payload_result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    effective_row = result_row if has_db_result else payload_result
    ai_findings = effective_row.get("ai_findings") if effective_row else payload_result.get("ai_findings")
    rule_findings = effective_row.get("rule_findings") if effective_row else payload_result.get("rule_findings")
    merged_result = effective_row.get("merged_result") if effective_row else payload_result.get("merged_result")

    grouping = snapshot.get("source_grouping")
    if grouping:
        # 按规则过滤的 SQL 可能已裁掉 AI 成员，归类任务须用当前分析的完整来源。
        grouped_payload = _load_job_payload_best_effort(job_id) or {}
        if grouped_payload.get("analysis_revision") == grouping.get("analysis_revision"):
            payload_result = grouped_payload.get("result") or {}
            ai_findings = payload_result.get("ai_findings")
            rule_findings = payload_result.get("rule_findings")
            merged_result = payload_result.get("merged")
        else:
            grouping = None
    ignored = list(snapshot.get("ignored_issue_ids") or [])
    decisions = dict(snapshot.get("decisions") or {})
    problems = collect_review_problems(
        job_uuid=job_id,
        ai_findings=ai_findings,
        rule_findings=rule_findings,
        merged_result=merged_result,
        result=payload_result or None,
        ignored_issue_ids=ignored,
        source_grouping=grouping,
    )
    raw_by_id = _raw_findings_by_id(
        ai_findings=ai_findings,
        rule_findings=rule_findings,
        merged_result=merged_result,
        result=payload_result or None,
    )
    if grouping:
        from src.services.review_source_grouping import group_findings

        raw_by_id.update(group_findings(payload_result, grouping))
    items: List[Dict[str, Any]] = []
    for problem in problems:
        if not problem.is_blocking_candidate:
            continue
        status = problem_status(problem, decisions)
        if status in RESOLVED_ISSUE_STATUSES:
            continue
        raw = raw_by_id.get(problem.issue_id) or {}
        rule_id = _finding_rule_id(raw)
        severity = _normalize_severity(
            problem.severity or raw.get("severity"),
            is_manual_review=(
                getattr(problem, "review_kind", "") == "manual_review"
                or str(raw.get("review_kind") or "").strip().lower() == "manual_review"
            ),
        )
        if not include_details:
            items.append({"job_id": job_id, "issue_id": problem.issue_id, "rule_id": rule_id, "severity": severity})
            continue
        title = problem.title or str(raw.get("message") or rule_id)
        brief = str(raw.get("message") or raw.get("description") or title).strip()
        items.append(
            {
                "job_id": job_id,
                "slot_id": slot_id,
                "issue_id": problem.issue_id,
                "rule_id": rule_id,
                "severity": severity,
                "organization_name": organization_name or filename or job_id,
                "fiscal_year": fiscal_year,
                "report_kind": report_kind or "unknown",
                "filename": filename,
                "page": _finding_page(raw),
                "title": title,
                "brief": brief,
                "quote": _finding_quote(raw),
                "fingerprint": issue_workflow_store.issue_identity_fingerprint(raw) if raw else None,
                "current_status": status,
                "decision_revision": int((decision_revisions or {}).get(problem.issue_id, 0) or 0),
            }
        )
    return items


async def _load_non_completed_analysis_rows(
    conn: Any,
    *,
    jobs: List[Dict[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    viewer: str,
) -> Tuple[List[Any], Dict[str, Dict[str, Any]]]:
    worklist = await load_review_worklist(
        conn,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
        viewer=viewer,
        include_summary_counts=False,
    )
    active_items = [
        item
        for item in worklist.items
        if item.review_status in PENDING_STATUSES and item.job_id
    ]
    job_uuids = [str(item.job_id) for item in active_items if item.job_id]
    results_by_job: Dict[str, Dict[str, Any]] = {}
    if job_uuids and hasattr(conn, "fetch"):
        rows = await conn.fetch(
            """
            SELECT j.job_uuid, r.ai_findings, r.rule_findings, r.merged_result
            FROM analysis_jobs j
            LEFT JOIN analysis_results r ON r.job_id = j.id
            WHERE j.job_uuid = ANY($1::text[])
            """,
            job_uuids,
        )
        for row in rows:
            results_by_job[str(row["job_uuid"])] = dict(row)
    return active_items, results_by_job


_FINDING_GROUPS_SUMMARY_CACHE_LOCK = threading.Lock()
_FINDING_GROUPS_SUMMARY_CACHE: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
_FINDING_GROUPS_SUMMARY_CACHE_MAX = 128


def _empty_summary_payload() -> Dict[str, Any]:
    return {
        "summary_only": True,
        "groups": [],
        "total_groups": 0,
        "multi_item_group_count": 0,
        "batchable_item_count": 0,
        "total_items": 0,
    }


def _coerce_summary_payload(data: Mapping[str, Any]) -> Dict[str, Any]:
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    multi = data.get("multi_item_group_count")
    if multi is None:
        multi = sum(
            1 for g in groups if isinstance(g, Mapping)
            and g.get("rule_id") != _UNIDENTIFIED_RULE and int(g.get("item_count") or 0) >= 2
        )
    total_items = data.get("total_items")
    if total_items is None:
        total_items = sum(
            int(g.get("item_count") or 0) for g in groups if isinstance(g, Mapping)
        )
    return {
        "summary_only": True,
        "groups": [],
        "total_groups": int(data.get("total_groups") or len(groups)),
        "multi_item_group_count": int(multi or 0),
        "batchable_item_count": int(data.get("batchable_item_count") or 0),
        "total_items": int(total_items or 0),
    }


def clear_finding_groups_summary_cache() -> None:
    with _FINDING_GROUPS_SUMMARY_CACHE_LOCK:
        _FINDING_GROUPS_SUMMARY_CACHE.clear()


def _summary_cache_get(key: Tuple[Any, ...]) -> Optional[Dict[str, Any]]:
    with _FINDING_GROUPS_SUMMARY_CACHE_LOCK:
        cached = _FINDING_GROUPS_SUMMARY_CACHE.get(key)
        return dict(cached) if cached is not None else None


def _summary_cache_put(key: Tuple[Any, ...], summary: Mapping[str, Any]) -> None:
    payload = _coerce_summary_payload(summary)
    with _FINDING_GROUPS_SUMMARY_CACHE_LOCK:
        if (
            key not in _FINDING_GROUPS_SUMMARY_CACHE
            and len(_FINDING_GROUPS_SUMMARY_CACHE) >= _FINDING_GROUPS_SUMMARY_CACHE_MAX
        ):
            oldest = next(iter(_FINDING_GROUPS_SUMMARY_CACHE))
            _FINDING_GROUPS_SUMMARY_CACHE.pop(oldest, None)
        _FINDING_GROUPS_SUMMARY_CACHE[key] = payload


def _runtime_cache_namespace() -> Tuple[str, str]:
    try:
        store_path = str(issue_workflow_store._store_path())
    except Exception:
        store_path = ""
    return (str(runtime.UPLOAD_ROOT), store_path)


def _active_items_summary_key(
    active_items: Sequence[Any],
    snapshots: Mapping[str, Mapping[str, Any]],
) -> Tuple[Any, ...]:
    item_sig = tuple(
        sorted(
            (
                str(getattr(it, "job_id", "") or ""),
                str(getattr(it, "document_version_id", "") or ""),
                str(getattr(it, "updated_at", "") or ""),
                str(getattr(it, "review_status", "") or ""),
                str((snapshots.get(str(getattr(it, "job_id", "") or "")) or {}).get("token") or ""),
            )
            for it in active_items
            if getattr(it, "job_id", None)
        )
    )
    return ("items_v1", _runtime_cache_namespace(), item_sig)


def _copy_snapshots(raw: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        str(k): dict(v) if isinstance(v, Mapping) else {}
        for k, v in (raw or {}).items()
    }


def _snapshot_tokens(
    job_ids: Sequence[str],
    snapshots: Mapping[str, Mapping[str, Any]],
) -> Dict[str, str]:
    return {
        str(jid): str((snapshots.get(str(jid)) or {}).get("token") or "")
        for jid in job_ids
        if str(jid)
    }


def _collect_finding_groups_job_ids(
    active_items: Sequence[Any],
    *,
    jobs: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_org_ids: Optional[Sequence[str]] = None,
    job_accessible: Optional[Callable[[str], bool]] = None,
) -> List[str]:
    job_ids: List[str] = [
        str(getattr(it, "job_id", "") or "")
        for it in active_items
        if getattr(it, "job_id", None)
    ]
    if jobs is not None and job_accessible is not None:
        visible_set = (
            {str(v or "").strip() for v in visible_org_ids if str(v or "").strip()}
            if visible_org_ids is not None
            else None
        )
        for job in jobs:
            if not isinstance(job, Mapping) or not job.get("job_id"):
                continue
            jid = str(job["job_id"]).strip()
            if not jid or not job_accessible(jid):
                continue
            if visible_set is not None:
                org = str(job.get("organization_id") or "").strip()
                if not org or org not in visible_set:
                    continue
            if jid not in job_ids:
                job_ids.append(jid)
    return job_ids


def load_finding_groups_snapshots(
    active_items: Sequence[Any],
    *,
    jobs: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_org_ids: Optional[Sequence[str]] = None,
    job_accessible: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Dict[str, Any]]:
    job_ids = _collect_finding_groups_job_ids(
        active_items,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
    )
    if not job_ids:
        return {}
    return _copy_snapshots(review_lifecycle_service.load_worklist_problem_snapshots(job_ids))


def _stub_summary_key(
    jobs: Sequence[Mapping[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    snapshots: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Tuple[Any, ...]:
    visible_set = (
        {str(v or "").strip() for v in visible_org_ids if str(v or "").strip()}
        if visible_org_ids is not None
        else None
    )
    scoped_jobs: List[Tuple[str, str, str, str]] = []
    for job in jobs or []:
        if not isinstance(job, Mapping):
            continue
        jid = str(job.get("job_id") or "").strip()
        if not jid or not job_accessible(jid):
            continue
        if visible_set is not None:
            org = str(job.get("organization_id") or "").strip()
            if not org or org not in visible_set:
                continue
        scoped_jobs.append(
            (
                jid,
                str(job.get("status") or ""),
                str(job.get("review_status") or ""),
                str(job.get("updated_at") or job.get("analysis_revision") or ""),
            )
        )
    scoped_jobs.sort()
    job_ids = [row[0] for row in scoped_jobs]
    snaps = (
        snapshots
        if snapshots is not None
        else _copy_snapshots(review_lifecycle_service.load_worklist_problem_snapshots(job_ids))
    )
    snap_sig = tuple((jid, str((snaps.get(jid) or {}).get("token") or "")) for jid in job_ids)
    vis_sig = None if visible_set is None else tuple(sorted(visible_set))
    return ("stub_v1", _runtime_cache_namespace(), vis_sig, tuple(scoped_jobs), snap_sig)


def store_finding_groups_summary_cache(
    active_items: Sequence[Any],
    data: Mapping[str, Any],
    *,
    jobs: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_org_ids: Optional[Sequence[str]] = None,
    job_accessible: Optional[Callable[[str], bool]] = None,
    snapshots: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> bool:
    """仅当聚合期间快照 token 未发生并发变更时写入摘要缓存，防止旧计数污染新版本缓存。"""
    if snapshots is None:
        return False
    job_ids = _collect_finding_groups_job_ids(
        active_items,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
    )
    if job_ids:
        latest_snaps = _copy_snapshots(review_lifecycle_service.load_worklist_problem_snapshots(job_ids))
        if _snapshot_tokens(job_ids, latest_snaps) != _snapshot_tokens(job_ids, snapshots):
            return False
    summary = _coerce_summary_payload(data)
    _summary_cache_put(_active_items_summary_key(active_items, snapshots), summary)
    if jobs is not None and job_accessible is not None:
        _summary_cache_put(
            _stub_summary_key(jobs, visible_org_ids, job_accessible, snapshots=snapshots),
            summary,
        )
    return True


async def _load_non_completed_summary_rows(
    conn: Any,
    job_uuids: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """仅投影分组计数所需的最小 finding 字段（id/rule_id/severity/evidence_status/evidence_verification/review_kind/member_ids 与 merged_ids），避免读取正文/证据/坐标明细。"""
    results_by_job: Dict[str, Dict[str, Any]] = {}
    if not job_uuids or not hasattr(conn, "fetch"):
        return results_by_job
    rows = await conn.fetch(
        """
        SELECT j.job_uuid,
               CASE
                 WHEN r.ai_findings IS NULL THEN NULL
                 ELSE (
                   SELECT COALESCE(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
                     'id', elem->>'id',
                     'rule_id', COALESCE(NULLIF(BTRIM(elem->>'rule_id'), ''), NULLIF(BTRIM(elem->>'rule'), ''), BTRIM(elem->>'code')),
                     'severity', elem->>'severity',
                     'evidence_status', elem->>'evidence_status',
                     'evidence_verification', elem->'evidence_verification',
                     'review_kind', elem->>'review_kind',
                     'merged_issue_ids', elem->'merged_issue_ids',
                     'member_issue_ids', elem->'member_issue_ids',
                     'location', CASE
                       WHEN (elem->'location'->'merged_issue_ids') IS NOT NULL
                         OR (elem->'location'->'member_issue_ids') IS NOT NULL
                       THEN jsonb_strip_nulls(jsonb_build_object(
                         'merged_issue_ids', elem->'location'->'merged_issue_ids',
                         'member_issue_ids', elem->'location'->'member_issue_ids'
                       ))
                       ELSE NULL
                     END
                   ))), '[]'::jsonb)
                   FROM jsonb_array_elements(
                     CASE WHEN jsonb_typeof(r.ai_findings) = 'array' THEN r.ai_findings ELSE '[]'::jsonb END
                   ) elem
                 )
               END AS ai_findings,
               CASE
                 WHEN r.rule_findings IS NULL THEN NULL
                 ELSE (
                   SELECT COALESCE(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
                     'id', elem->>'id',
                     'rule_id', COALESCE(NULLIF(BTRIM(elem->>'rule_id'), ''), NULLIF(BTRIM(elem->>'rule'), ''), BTRIM(elem->>'code')),
                     'severity', elem->>'severity',
                     'evidence_status', elem->>'evidence_status',
                     'evidence_verification', elem->'evidence_verification',
                     'review_kind', elem->>'review_kind',
                     'merged_issue_ids', elem->'merged_issue_ids',
                     'member_issue_ids', elem->'member_issue_ids',
                     'location', CASE
                       WHEN (elem->'location'->'merged_issue_ids') IS NOT NULL
                         OR (elem->'location'->'member_issue_ids') IS NOT NULL
                       THEN jsonb_strip_nulls(jsonb_build_object(
                         'merged_issue_ids', elem->'location'->'merged_issue_ids',
                         'member_issue_ids', elem->'location'->'member_issue_ids'
                       ))
                       ELSE NULL
                     END
                   ))), '[]'::jsonb)
                   FROM jsonb_array_elements(
                     CASE WHEN jsonb_typeof(r.rule_findings) = 'array' THEN r.rule_findings ELSE '[]'::jsonb END
                   ) elem
                 )
               END AS rule_findings,
               CASE
                 WHEN jsonb_typeof(r.merged_result) = 'object' THEN jsonb_strip_nulls(jsonb_build_object(
                   'merge_policy_version', r.merged_result->'merge_policy_version',
                   'merged_ids', r.merged_result->'merged_ids',
                   'candidate_issue_ids', r.merged_result->'candidate_issue_ids',
                   'manual_review_issue_ids', r.merged_result->'manual_review_issue_ids'
                 ))
                 ELSE r.merged_result
               END AS merged_result
        FROM analysis_jobs j
        LEFT JOIN analysis_results r ON r.job_id = j.id
        WHERE j.job_uuid = ANY($1::text[])
        """,
        list(job_uuids),
    )
    for row in rows:
        results_by_job[str(row["job_uuid"])] = dict(row)
    return results_by_job


async def load_non_completed_analysis_rows(
    conn: Any,
    *,
    jobs: List[Dict[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    viewer: str,
) -> Tuple[List[Any], Dict[str, Dict[str, Any]]]:
    return await _load_non_completed_analysis_rows(
        conn,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
        viewer=viewer,
    )


async def query_finding_groups_summary(
    conn: Any,
    *,
    jobs: List[Dict[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    viewer: str,
) -> Dict[str, Any]:
    """轻量获取待处理同类问题徽标计数：先查可失效摘要缓存，未命中时仅读取最小字段投影，不加载全量明细。"""
    if conn is not None and hasattr(conn, "fetch"):
        worklist = await load_review_worklist(
            conn,
            jobs=jobs,
            visible_org_ids=visible_org_ids,
            job_accessible=job_accessible,
            viewer=viewer,
            include_summary_counts=False,
        )
        active_items = [
            item
            for item in worklist.items
            if item.review_status in PENDING_STATUSES and item.job_id
        ]
        if not active_items:
            return _empty_summary_payload()
        job_ids = [str(item.job_id) for item in active_items if item.job_id]
        pre_snaps = await run_in_threadpool(
            load_finding_groups_snapshots, active_items
        )
        cache_key = _active_items_summary_key(active_items, pre_snaps)
        cached = _summary_cache_get(cache_key)
        if cached is not None:
            return cached
        results_by_job = await _load_non_completed_summary_rows(conn, job_ids)
        accessible_job_set = set(job_ids) | {
            str(job.get("job_id") or "")
            for job in jobs
            if job.get("job_id") and job_accessible(str(job.get("job_id") or ""))
        }
        summary = await run_in_threadpool(
            _call_aggregate_finding_groups,
            active_items,
            results_by_job,
            accessible_job_ids=accessible_job_set,
            summary_only=True,
            snapshots=pre_snaps,
        )
        await run_in_threadpool(
            store_finding_groups_summary_cache,
            active_items,
            summary,
            snapshots=pre_snaps,
        )
        return summary

    pre_stub_snaps = await run_in_threadpool(
        load_finding_groups_snapshots,
        (),
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
    )
    stub_key = _stub_summary_key(jobs, visible_org_ids, job_accessible, snapshots=pre_stub_snaps)
    cached_stub = _summary_cache_get(stub_key)
    if cached_stub is not None:
        return cached_stub
    active_items, results_by_job = await _load_non_completed_analysis_rows(
        conn,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
        viewer=viewer,
    )
    pre_snaps = dict(pre_stub_snaps)
    missing_job_ids = [
        str(item.job_id)
        for item in active_items
        if item.job_id and str(item.job_id) not in pre_snaps
    ]
    if missing_job_ids:
        extra_snaps = await run_in_threadpool(
            lambda jids: _copy_snapshots(review_lifecycle_service.load_worklist_problem_snapshots(jids)),
            missing_job_ids,
        )
        pre_snaps.update(extra_snaps)
    job_ids = [str(item.job_id) for item in active_items if item.job_id]
    accessible_job_set = set(job_ids) | {
        str(job.get("job_id") or "")
        for job in jobs
        if job.get("job_id") and job_accessible(str(job.get("job_id") or ""))
    }
    summary = await run_in_threadpool(
        _call_aggregate_finding_groups,
        active_items,
        results_by_job,
        accessible_job_ids=accessible_job_set,
        summary_only=True,
        snapshots=pre_snaps,
    )
    await run_in_threadpool(
        store_finding_groups_summary_cache,
        active_items,
        summary,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
        snapshots=pre_snaps,
    )
    return summary


async def load_similar_findings_rows(
    conn: Any,
    *,
    jobs: List[Dict[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    viewer: str,
    rule_id: str,
    exclude_job_id: Optional[str] = None,
    max_other_materials: int = 50,
) -> Tuple[List[Any], Dict[str, Dict[str, Any]]]:
    target_rule = str(rule_id or "").strip()
    if not target_rule or target_rule.upper() == _UNIDENTIFIED_RULE:
        return [], {}
    if conn is None or not hasattr(conn, "fetch"):
        return await _load_non_completed_analysis_rows(
            conn,
            jobs=jobs,
            visible_org_ids=visible_org_ids,
            job_accessible=job_accessible,
            viewer=viewer,
        )
    worklist = await load_review_worklist(
        conn,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
        viewer=viewer,
        include_summary_counts=False,
    )
    active_items = [
        item
        for item in worklist.items
        if item.review_status in PENDING_STATUSES and item.job_id
    ]
    job_uuids = [str(item.job_id) for item in active_items if item.job_id]
    if not job_uuids:
        return [], {}
    ex_job = str(exclude_job_id or "").strip()
    row_limit = max(1, int(max_other_materials)) + (1 if ex_job else 0)
    rows = await conn.fetch(
        """
        WITH matched AS (
            SELECT j.job_uuid,
                   (
                     SELECT jsonb_agg(elem)
                     FROM jsonb_array_elements(
                       CASE WHEN jsonb_typeof(r.rule_findings) = 'array' THEN r.rule_findings ELSE '[]'::jsonb END
                     ) elem
                     WHERE COALESCE(NULLIF(BTRIM(elem->>'rule_id'), ''), NULLIF(BTRIM(elem->>'rule'), ''), BTRIM(elem->>'code')) = $2
                   ) AS rule_findings,
                   (
                     SELECT jsonb_agg(elem)
                     FROM jsonb_array_elements(
                       CASE WHEN jsonb_typeof(r.ai_findings) = 'array' THEN r.ai_findings ELSE '[]'::jsonb END
                     ) elem
                     WHERE COALESCE(NULLIF(BTRIM(elem->>'rule_id'), ''), NULLIF(BTRIM(elem->>'rule'), ''), BTRIM(elem->>'code')) = $2
                   ) AS ai_findings,
                   r.merged_result
            FROM analysis_jobs j
            JOIN analysis_results r ON r.job_id = j.id
            WHERE j.job_uuid = ANY($1::text[])
        )
        SELECT job_uuid, ai_findings, rule_findings, merged_result
        FROM matched
        WHERE rule_findings IS NOT NULL OR ai_findings IS NOT NULL
        ORDER BY (job_uuid = $3) DESC
        LIMIT $4
        """,
        job_uuids,
        target_rule,
        ex_job,
        row_limit,
    )
    results_by_job: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        row_dict = dict(row)
        if row_dict.get("ai_findings") is None:
            row_dict["ai_findings"] = []
        if row_dict.get("rule_findings") is None:
            row_dict["rule_findings"] = []
        results_by_job[str(row_dict["job_uuid"])] = row_dict
    filtered_items = [
        item for item in active_items if str(item.job_id) in results_by_job
    ]
    return filtered_items, results_by_job


def collect_similar_findings(
    active_items: List[Any],
    results_by_job: Dict[str, Dict[str, Any]],
    *,
    rule_id: str,
    exclude_job_id: Optional[str] = None,
    exclude_issue_id: Optional[str] = None,
    max_other_items: Optional[int] = None,
) -> Dict[str, Any]:
    target_rule = str(rule_id or "").strip()
    ex_job = str(exclude_job_id or "").strip() or None
    ex_issue = str(exclude_issue_id or "").strip() or None
    if not target_rule or target_rule.upper() == _UNIDENTIFIED_RULE:
        return {
            "rule_id": "",
            "batch_allowed": False,
            "blocked_reason": "缺少检查规则编号",
            "same_material": [],
            "other_materials": [],
        }

    job_ids = [str(item.job_id) for item in active_items if item.job_id]
    snapshots = review_lifecycle_service.load_worklist_problem_snapshots(job_ids)
    revisions_by_job = issue_workflow_store.get_jobs_decision_revisions(job_ids)
    same_material: List[Dict[str, Any]] = []
    other_materials: List[Dict[str, Any]] = []
    severities_seen: Set[str] = set()

    for wl_item in active_items:
        jid = str(wl_item.job_id or "")
        findings = _build_material_pending_findings(
            job_id=jid,
            slot_id=wl_item.slot_id,
            organization_name=wl_item.organization_name,
            fiscal_year=wl_item.fiscal_year,
            report_kind=wl_item.report_kind,
            filename=wl_item.filename,
            result_row=results_by_job.get(jid),
            snapshot=snapshots.get(jid, {}),
            decision_revisions=revisions_by_job.get(jid),
        )
        for item in findings:
            if item["rule_id"] != target_rule:
                continue
            if ex_job and jid == ex_job and ex_issue and item["issue_id"] == ex_issue:
                continue
            severities_seen.add(item["severity"])
            if item["severity"] in _NO_BATCH_SEVERITIES:
                continue
            if ex_job and jid == ex_job:
                same_material.append(item)
            else:
                other_materials.append(item)

    if severities_seen & _NO_BATCH_SEVERITIES and not same_material and not other_materials:
        return {
            "rule_id": target_rule,
            "batch_allowed": False,
            "blocked_reason": "严重或较重问题不允许批量判为误报，需逐条对照原文核实。",
            "same_material": [],
            "other_materials": [],
        }

    same_material.sort(key=lambda x: (x.get("page") or 9999, str(x.get("issue_id"))))
    other_materials.sort(
        key=lambda x: (
            str(x.get("organization_name") or ""),
            -(int(x.get("fiscal_year") or 0)),
            x.get("page") or 9999,
        )
    )
    if max_other_items is not None and max_other_items >= 0 and len(other_materials) > max_other_items:
        other_materials = other_materials[:max_other_items]
    return {
        "rule_id": target_rule,
        "batch_allowed": True,
        "blocked_reason": None,
        "same_material": same_material,
        "other_materials": other_materials,
    }


async def query_similar_findings(
    conn: Any,
    *,
    jobs: List[Dict[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    viewer: str,
    rule_id: str,
    exclude_job_id: Optional[str] = None,
    exclude_issue_id: Optional[str] = None,
) -> Dict[str, Any]:
    target_rule = str(rule_id or "").strip()
    if not target_rule:
        return {
            "rule_id": "",
            "batch_allowed": False,
            "blocked_reason": "缺少检查规则编号",
            "same_material": [],
            "other_materials": [],
        }

    active_items, results_by_job = await _load_non_completed_analysis_rows(
        conn,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
        viewer=viewer,
    )
    return await run_in_threadpool(
        collect_similar_findings,
        active_items,
        results_by_job,
        rule_id=target_rule,
        exclude_job_id=exclude_job_id,
        exclude_issue_id=exclude_issue_id,
    )


def aggregate_finding_groups(
    active_items: List[Any],
    results_by_job: Dict[str, Dict[str, Any]],
    *,
    accessible_job_ids: Optional[Set[str]],
    summary_only: bool = False,
    snapshots: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    job_ids = [str(item.job_id) for item in active_items if item.job_id]
    if snapshots is None:
        snapshots = _copy_snapshots(review_lifecycle_service.load_worklist_problem_snapshots(job_ids))
    revisions_by_job = (
        {} if summary_only else issue_workflow_store.get_jobs_decision_revisions(job_ids)
    )
    history_stats = (
        {} if summary_only else issue_workflow_store.get_rule_false_positive_stats(accessible_job_ids)
    )
    groups_map: Dict[str, Dict[str, Any]] = {}

    for wl_item in active_items:
        jid = str(wl_item.job_id or "")
        findings = _build_material_pending_findings(
            job_id=jid,
            slot_id=wl_item.slot_id,
            organization_name=wl_item.organization_name,
            fiscal_year=wl_item.fiscal_year,
            report_kind=wl_item.report_kind,
            filename=wl_item.filename,
            result_row=results_by_job.get(jid),
            snapshot=snapshots.get(jid, {}),
            decision_revisions=revisions_by_job.get(jid),
            include_details=not summary_only,
        )
        for item in findings:
            rule_id = item["rule_id"]
            identified = rule_id != _UNIDENTIFIED_RULE
            group = groups_map.get(rule_id)
            if group is None:
                hist = (history_stats.get(rule_id) or {}) if identified else {}
                group = {
                    "rule_id": rule_id,
                    "rule_name": "" if summary_only else item["title"] if identified else "缺少规则编号",
                    "severity": item["severity"],
                    "batch_allowed": False,
                    "materials": set(),
                    "item_count": 0,
                    "items": [],
                    "history_total": int(hist.get("total_decided") or 0),
                    "history_false_positive": int(hist.get("false_positive_count") or 0),
                    "history_false_positive_rate": float(hist.get("false_positive_rate") or 0.0),
                }
                groups_map[rule_id] = group
            if _SEVERITY_RANK.get(item["severity"], 99) < _SEVERITY_RANK.get(group["severity"], 99):
                group["severity"] = item["severity"]
            group["batch_allowed"] = identified and group["severity"] not in _NO_BATCH_SEVERITIES
            group["materials"].add(jid)
            group["item_count"] += 1
            if not summary_only:
                group["items"].append(item)

    if summary_only:
        total_groups = len(groups_map)
        multi_item_group_count = sum(
            1 for g in groups_map.values() if g["rule_id"] != _UNIDENTIFIED_RULE and g["item_count"] >= 2
        )
        total_items = sum(g["item_count"] for g in groups_map.values())
        batchable_total = sum(g["item_count"] for g in groups_map.values() if g["batch_allowed"])
        return {
            "summary_only": True,
            "groups": [],
            "total_groups": total_groups,
            "multi_item_group_count": multi_item_group_count,
            "batchable_item_count": batchable_total,
            "total_items": total_items,
        }

    groups: List[Dict[str, Any]] = []
    batchable_total = 0
    total_items = 0
    for group in groups_map.values():
        items = sorted(
            group["items"],
            key=lambda x: (
                str(x.get("organization_name") or ""),
                -(int(x.get("fiscal_year") or 0)),
                x.get("page") or 9999,
            ),
        )
        item_count = len(items)
        total_items += item_count
        if group["batch_allowed"]:
            batchable_total += item_count
        groups.append(
            {
                "rule_id": group["rule_id"],
                "rule_name": group["rule_name"],
                "severity": group["severity"],
                "batch_allowed": group["batch_allowed"],
                "material_count": len(group["materials"]),
                "item_count": item_count,
                "history_total": group["history_total"],
                "history_false_positive": group["history_false_positive"],
                "history_false_positive_rate": group["history_false_positive_rate"],
                "items": items,
            }
        )
    groups.sort(
        key=lambda g: (
            0 if (g["batch_allowed"] and g["item_count"] >= 2) else (1 if g["batch_allowed"] else 2),
            -g["item_count"],
            _SEVERITY_RANK.get(g["severity"], 99),
            g["rule_id"],
        )
    )
    multi_item_group_count = sum(
        1 for g in groups if g["rule_id"] != _UNIDENTIFIED_RULE and g["item_count"] >= 2
    )
    return {
        "summary_only": False,
        "groups": groups,
        "total_groups": len(groups),
        "multi_item_group_count": multi_item_group_count,
        "batchable_item_count": batchable_total,
        "total_items": total_items,
    }


_DEFAULT_AGGREGATE_FINDING_GROUPS = aggregate_finding_groups


def _call_aggregate_finding_groups(
    active_items: List[Any],
    results_by_job: Dict[str, Dict[str, Any]],
    *,
    accessible_job_ids: Optional[Set[str]],
    summary_only: bool = False,
    snapshots: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """保持测试对 aggregate_finding_groups 的 3 参数 spy 兼容性，同时在未打桩时透传预采集 snapshots。"""
    if aggregate_finding_groups is _DEFAULT_AGGREGATE_FINDING_GROUPS:
        return aggregate_finding_groups(
            active_items,
            results_by_job,
            accessible_job_ids=accessible_job_ids,
            summary_only=summary_only,
            snapshots=snapshots,
        )
    if summary_only:
        return aggregate_finding_groups(
            active_items,
            results_by_job,
            accessible_job_ids=accessible_job_ids,
            summary_only=True,
        )
    return aggregate_finding_groups(
        active_items,
        results_by_job,
        accessible_job_ids=accessible_job_ids,
    )


async def query_finding_groups(
    conn: Any,
    *,
    jobs: List[Dict[str, Any]],
    visible_org_ids: Optional[Sequence[str]],
    job_accessible: Callable[[str], bool],
    viewer: str,
    summary_only: bool = False,
) -> Dict[str, Any]:
    active_items, results_by_job = await _load_non_completed_analysis_rows(
        conn,
        jobs=jobs,
        visible_org_ids=visible_org_ids,
        job_accessible=job_accessible,
        viewer=viewer,
    )
    job_ids = [str(item.job_id) for item in active_items if item.job_id]
    accessible_job_set = set(job_ids) | {
        str(job.get("job_id") or "")
        for job in jobs
        if job.get("job_id") and job_accessible(str(job.get("job_id") or ""))
    }
    return await run_in_threadpool(
        aggregate_finding_groups,
        active_items,
        results_by_job,
        accessible_job_ids=accessible_job_set,
        summary_only=summary_only,
    )


async def _resolve_slot_preview_review_status(
    conn: Any,
    slot_id: str,
    slot_row: Mapping[str, Any],
    analysis: review_context_query.ReviewAnalysis,
) -> str:
    job_uuid = str(analysis.job_uuid or "").strip()
    completed = bool(job_uuid and analysis.completed)
    if not completed:
        return "waiting_analysis"

    normalized_slot_row = {"slot_id": slot_row.get("slot_id") or slot_id, **dict(slot_row)}
    if conn is not None and hasattr(conn, "fetchrow") and hasattr(conn, "fetch"):
        active = await review_session_store.get_active_session(conn, slot_id)
        history = await review_session_store.list_history(conn, slot_id)
        sessions: List[Dict[str, Any]] = []
        if active is not None:
            sessions.append(active)
        if history:
            sessions.extend(history)
        state = review_lifecycle_service.resolve_worklist_session_state(
            normalized_slot_row,
            document_version_id=analysis.document_version_id,
            job_uuid=job_uuid,
            analysis_revision=analysis.analysis_revision,
            completed=True,
            history=sessions,
        )
        return str(state["review_status"])

    raw_history = slot_row.get("history")
    if isinstance(raw_history, list):
        sessions = [dict(item) for item in raw_history if isinstance(item, dict)]
        state = review_lifecycle_service.resolve_worklist_session_state(
            normalized_slot_row,
            document_version_id=analysis.document_version_id,
            job_uuid=job_uuid,
            analysis_revision=analysis.analysis_revision,
            completed=True,
            history=sessions,
        )
        return str(state["review_status"])

    slot_status = str(slot_row.get("status") or "").strip().lower()
    if slot_status == "completed":
        return "completed"
    if slot_status == "reviewing":
        return "in_progress"
    return "pending"


async def query_slot_preview(
    conn: Any,
    slot_id: str,
) -> Dict[str, Any]:
    slot_row = await review_context_query.load_slot_row_for_review(conn, slot_id)
    if slot_row is None:
        raise HTTPException(status_code=404, detail="material slot not found")
    analysis = await review_context_query.resolve_current_analysis(conn, slot_row)
    review_status = await _resolve_slot_preview_review_status(conn, slot_id, slot_row, analysis)
    job_uuid = str(analysis.job_uuid or "").strip()
    if not job_uuid or not analysis.completed:
        return {
            "slot_id": slot_id,
            "job_id": job_uuid or None,
            "review_status": review_status,
            "organization_name": slot_row.get("subject_org_name"),
            "fiscal_year": slot_row.get("fiscal_year"),
            "report_kind": slot_row.get("report_kind") or "unknown",
            "filename": slot_row.get("original_filename"),
            "pages": None,
            "problem_pages": [],
            "pending_by_severity": {},
            "total_findings": 0,
            "decided_findings": 0,
            "reference_count": 0,
            "items": [],
        }

    def _build_preview() -> Dict[str, Any]:
        has_db_result = isinstance(analysis.result_row, dict) and any(
            analysis.result_row.get(key) is not None
            for key in ("ai_findings", "rule_findings", "merged_result")
        )
        payload = {} if has_db_result else (_load_job_payload_best_effort(job_uuid) or {})
        payload_result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        result_row = analysis.result_row if has_db_result else payload_result
        ai_findings = result_row.get("ai_findings") if result_row else payload_result.get("ai_findings")
        rule_findings = result_row.get("rule_findings") if result_row else payload_result.get("rule_findings")
        merged_result = result_row.get("merged_result") if result_row else payload_result.get("merged_result")

        snapshot = issue_workflow_store.get_job_problem_snapshot(job_uuid)
        grouping = snapshot.get("source_grouping")
        if grouping and grouping.get("analysis_revision") != (
            result_row.get("current_fact_revision_id") or payload.get("analysis_revision")
        ):
            grouping = None
        ignored = list(snapshot.get("ignored_issue_ids") or [])
        decisions = dict(snapshot.get("decisions") or {})
        problems = collect_review_problems(
            job_uuid=job_uuid,
            ai_findings=ai_findings,
            rule_findings=rule_findings,
            merged_result=merged_result,
            result=payload_result or None,
            ignored_issue_ids=ignored,
            source_grouping=grouping,
        )
        raw_by_id = _raw_findings_by_id(
            ai_findings=ai_findings,
            rule_findings=rule_findings,
            merged_result=merged_result,
            result=payload_result or None,
        )

        if grouping:
            from src.services.review_problem_set import _json_list
            from src.services.review_source_grouping import group_findings

            raw_by_id.update(group_findings({"ai_findings": _json_list(ai_findings),
                                             "rule_findings": _json_list(rule_findings)}, grouping))
        blocking_items: List[Dict[str, Any]] = []
        reference_count = 0
        decided_count = 0
        pending_by_sev: Dict[str, int] = {"critical": 0, "high": 0, "medium": 0, "low": 0, "manual_review": 0}

        for problem in problems:
            if not problem.is_blocking_candidate:
                reference_count += 1
                continue
            raw = raw_by_id.get(problem.issue_id) or {}
            sev = _normalize_severity(
                problem.severity or raw.get("severity"),
                is_manual_review=(
                    getattr(problem, "review_kind", "") == "manual_review"
                    or str(raw.get("review_kind") or "").strip().lower() == "manual_review"
                ),
            )
            p_status = problem_status(problem, decisions)
            is_decided = p_status in RESOLVED_ISSUE_STATUSES
            if is_decided:
                decided_count += 1
            else:
                pending_by_sev[sev] = pending_by_sev.get(sev, 0) + 1
            blocking_items.append(
                {
                    "id": problem.issue_id,
                    "rule_id": _finding_rule_id(raw),
                    "severity": sev,
                    "page": _finding_page(raw),
                    "title": problem.title or str(raw.get("message") or "复核事项"),
                    "status": p_status,
                }
            )

        blocking_items.sort(
            key=lambda x: (
                _SEVERITY_RANK.get(x["severity"], 99),
                x.get("page") or 9999,
                str(x.get("id")),
            )
        )
        for idx, item in enumerate(blocking_items, start=1):
            item["num"] = idx

        pages = review_lifecycle_service._extract_worklist_pages(slot_row, result_row)
        problem_pages = sorted(
            {int(item["page"]) for item in blocking_items if isinstance(item.get("page"), int) and item["page"] > 0}
        )
        return {
            "slot_id": slot_id,
            "job_id": job_uuid,
            "review_status": review_status,
            "organization_name": slot_row.get("subject_org_name"),
            "fiscal_year": slot_row.get("fiscal_year"),
            "report_kind": slot_row.get("report_kind") or "unknown",
            "filename": slot_row.get("original_filename"),
            "pages": pages,
            "problem_pages": problem_pages,
            "pending_by_severity": {k: v for k, v in pending_by_sev.items() if v > 0},
            "total_findings": len(blocking_items),
            "decided_findings": decided_count,
            "reference_count": reference_count,
            "items": blocking_items,
        }

    return await run_in_threadpool(_build_preview)


def query_false_positive_stats(accessible_job_ids: Optional[Set[str]]) -> Dict[str, Any]:
    stats = issue_workflow_store.get_rule_false_positive_stats(accessible_job_ids)
    items = sorted(
        stats.values(),
        key=lambda row: (-int(row.get("false_positive_count") or 0), -int(row.get("total_decided") or 0), str(row.get("rule_id") or "")),
    )
    return {"items": items, "total_rules": len(items)}
