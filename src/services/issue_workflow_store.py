"""Server-side persistence for issue remediation workflow state."""

from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from api import runtime
from api.auth_utils import user_can_access_job
from src.db.connection import DatabaseConnection
from src.services.analysis_result_store import ensure_analysis_persistence_ready
from src.services.decision_identity import decision_identity, valid_decision_identity
from src.services.review_problem_set import finding_rule_id


_LOCK = threading.RLock()
_LOCK_DEPTH = threading.local()
_VALID_STATUSES = {"pending", "confirmed", "no_issue", "needs_review", "in_package"}
logger = logging.getLogger(__name__)
_PERSISTENCE_FILENAME = ".issue_workflow_persistence.json"
# The JSON file is the durable source of truth; the database mirror must not
# stall a reviewer action when PostgreSQL is slow or unreachable.  A short
# bounded wait keeps the workflow endpoint responsive, and the failed mirror
# is retried by sync_workflow_recovery_state on the next opportunity.
_WORKFLOW_DB_TIMEOUT_SECONDS = float(os.getenv("WORKFLOW_DB_TIMEOUT_SECONDS", "3"))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _store_path() -> Path:
    # UPLOAD_DIR is a persisted backend volume in the supplied deployment topology.
    return runtime.UPLOAD_ROOT / ".issue_workflow.json"


def _persistence_path() -> Path:
    return runtime.UPLOAD_ROOT / _PERSISTENCE_FILENAME


def _record_persistence_state(status: str, error: str = "") -> None:
    """Leave a durable retry signal without changing reviewer-visible state."""
    try:
        runtime.write_json_file(
            _persistence_path(),
            {
                "status": status,
                "last_attempt_at": _now(),
                "error": error or None,
            },
        )
    except Exception:
        logger.exception("Failed to record workflow persistence state")


@contextmanager
def _state_lock():
    """Serialize read-modify-write operations across all backend workers."""
    with _LOCK:
        if getattr(_LOCK_DEPTH, "depth", 0):
            _LOCK_DEPTH.depth += 1
            try:
                yield
            finally:
                _LOCK_DEPTH.depth -= 1
            return
        lock_path = _store_path().with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            handle.seek(0)
            if handle.read(1) == b"":
                handle.seek(0)
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            _LOCK_DEPTH.depth = 1
            try:
                yield
            finally:
                _LOCK_DEPTH.depth = 0
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _workflow_key(job_id: str, issue_id: str) -> str:
    return f"{job_id}::{issue_id}"


def _strings(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    result: List[str] = []
    seen: Set[str] = set()
    for item in value:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def issue_identity_fingerprint(issue: Dict[str, Any]) -> str:
    """Stable semantic identity for deciding whether review can cross revisions."""
    location = issue.get("location") if isinstance(issue.get("location"), dict) else {}
    metrics = issue.get("metrics") if isinstance(issue.get("metrics"), dict) else {}
    payload = {
        "rule_id": str(issue.get("rule_id") or issue.get("rule") or ""),
        "title": str(issue.get("title") or ""),
        "severity": str(issue.get("severity") or ""),
        "message": str(issue.get("message") or ""),
        "page": issue.get("page_number") or issue.get("page") or location.get("page"),
        "bbox": issue.get("bbox") or location.get("bbox"),
        "check_relation_id": str(issue.get("check_relation_id") or ""),
        "fact_ids": sorted(_strings(issue.get("fact_ids"))),
        "evidence_ids": sorted(_strings(issue.get("evidence_ids"))),
        "metrics": metrics,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _normalize_state(value: Any) -> Dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    issues: Dict[str, Dict[str, Any]] = {}
    raw_issues = raw.get("issues")
    if isinstance(raw_issues, dict):
        for item in raw_issues.values():
            if not isinstance(item, dict):
                continue
            job_id = str(item.get("job_id") or "").strip()
            issue_id = str(item.get("issue_id") or "").strip()
            if not job_id or not issue_id:
                continue
            key = _workflow_key(job_id, issue_id)
            status = str(item.get("status") or "pending").strip()
            issues[key] = {
                "key": key,
                "job_id": job_id,
                "issue_id": issue_id,
                "status": status if status in _VALID_STATUSES else "pending",
                "title": str(item.get("title") or "").strip() or None,
                "severity": str(item.get("severity") or "").strip() or None,
                "page": item.get("page") if isinstance(item.get("page"), int) else None,
                "organization_id": str(item.get("organization_id") or "").strip() or None,
                "organization_name": str(item.get("organization_name") or "").strip() or None,
                "note": str(item.get("note") or "").strip() or None,
                "rule_id": str(item.get("rule_id") or "").strip() or None,
                "reason_code": str(item.get("reason_code") or "").strip() or None,
                "batch_id": str(item.get("batch_id") or "").strip() or None,
                "batch_size": item.get("batch_size") if isinstance(item.get("batch_size"), int) and item.get("batch_size") > 0 else None,
                "analysis_revision": str(item.get("analysis_revision") or "").strip() or None,
                "decision_revision": str(item.get("decision_revision") or "").strip() or None,
                "decision_actor": str(item.get("decision_actor") or "").strip() or None,
                "hide_from_results": bool(item.get("hide_from_results", False)),
                "decision_origin": str(item.get("decision_origin") or "workflow"),
                **({key: copy.deepcopy(item[key]) for key in ("source_issue_ids", "adopted_suggestion") if key in item}),
                "migration_id": item.get("migration_id"),
                "check_relation_id": str(item.get("check_relation_id") or "").strip() or None,
                "fact_ids": _strings(item.get("fact_ids")),
                "evidence_ids": _strings(item.get("evidence_ids")),
                "identity_fingerprint": str(item.get("identity_fingerprint") or "").strip() or None,
                "decision_identity": copy.deepcopy(item.get("decision_identity")) if valid_decision_identity(item.get("decision_identity")) else None,
                "resolved_from_issue_id": str(item.get("resolved_from_issue_id") or "").strip() or None,
                "updated_at": str(item.get("updated_at") or "").strip() or _now(),
            }

    packages: List[Dict[str, Any]] = []
    raw_packages = raw.get("packages")
    if isinstance(raw_packages, list):
        for item in raw_packages:
            if not isinstance(item, dict):
                continue
            package_id = str(item.get("id") or "").strip()
            if not package_id:
                continue
            status = str(item.get("status") or "draft").strip()
            packages.append(
                {
                    "id": package_id,
                    "name": str(item.get("name") or "Unnamed remediation package").strip() or "Unnamed remediation package",
                    "organization_id": str(item.get("organization_id") or "").strip() or None,
                    "organization_name": str(item.get("organization_name") or "").strip() or None,
                    "job_ids": _strings(item.get("job_ids")),
                    "issue_keys": _strings(item.get("issue_keys")),
                    "report_snapshots": copy.deepcopy(item.get("report_snapshots")) if isinstance(item.get("report_snapshots"), dict) else {},
                    "status": status if status in {"draft", "ready", "submitted"} else "draft",
                    "created_at": str(item.get("created_at") or "").strip() or _now(),
                    "updated_at": str(item.get("updated_at") or "").strip() or _now(),
                }
            )
    try:
        revision = max(0, int(raw.get("revision") or 0))
    except (TypeError, ValueError):
        revision = 0

    decision_events: List[Dict[str, Any]] = []
    raw_events = raw.get("decision_events")
    if isinstance(raw_events, list):
        for item in raw_events:
            if not isinstance(item, dict):
                continue
            job_id = str(item.get("job_id") or "").strip()
            issue_id = str(item.get("issue_id") or "").strip()
            status = str(item.get("status") or "pending").strip()
            if not job_id or not issue_id or status not in _VALID_STATUSES:
                continue
            event = dict(item)
            event["job_id"] = job_id
            event["issue_id"] = issue_id
            event["status"] = status
            event["decision_revision"] = str(item.get("decision_revision") or "1")
            event["fact_ids"] = _strings(item.get("fact_ids"))
            event["evidence_ids"] = _strings(item.get("evidence_ids"))
            decision_events.append(event)
    # Upgrade pre-event stores without discarding their latest decisions.
    event_keys = {
        (
            item["job_id"], item["issue_id"],
            str(item.get("analysis_revision") or ""),
            str(item.get("identity_fingerprint") or ""),
        )
        for item in decision_events
    }
    for record in issues.values():
        event_key = (
            record["job_id"], record["issue_id"],
            str(record.get("analysis_revision") or ""),
            str(record.get("identity_fingerprint") or ""),
        )
        if event_key in event_keys:
            continue
        event = copy.deepcopy(record)
        event["decision_revision"] = event.get("decision_revision") or "1"
        decision_events.append(event)
        event_keys.add(event_key)

    # 复核编辑锁（WP3-A）：{job_id: {...}}。
    #
    # 锁与"决定"放在**同一份文件、同一把文件锁**之下是有意的：复核完成与
    # 问题被修改之间不能有真实窗口。若把锁放进另一处存储（例如复核所在的
    # PostgreSQL），"复核刚完成、锁还没落下"的那一瞬间，一次 issue 修改会静默
    # 穿过去，而两边都以为自己是对的。跨存储做不到原子事务，所以让锁跟着
    # 它保护的数据走（§五十七）。
    review_locks: Dict[str, Dict[str, Any]] = {}
    raw_locks = raw.get("review_locks")
    if isinstance(raw_locks, dict):
        for job_id, item in raw_locks.items():
            normalized_job_id = str(job_id or "").strip()
            if not normalized_job_id or not isinstance(item, dict):
                continue
            review_locks[normalized_job_id] = {
                "job_id": normalized_job_id,
                "slot_id": str(item.get("slot_id") or "").strip() or None,
                "review_session_id": str(item.get("review_session_id") or "").strip() or None,
                "analysis_basis_token": str(item.get("analysis_basis_token") or "").strip() or None,
                "analysis_revision": str(item.get("analysis_revision") or "").strip() or None,
                "completed_by": str(item.get("completed_by") or "").strip() or None,
                "completed_at": str(item.get("completed_at") or "").strip() or _now(),
            }
            if item.get("problem_snapshot_token"):
                review_locks[normalized_job_id]["problem_snapshot_token"] = str(item["problem_snapshot_token"]).strip() or None

    batch_records: Dict[str, Dict[str, Any]] = {}
    raw_batches = raw.get("batch_records")
    if isinstance(raw_batches, dict):
        for b_id, batch in raw_batches.items():
            normalized_bid = str(b_id or "").strip()
            if normalized_bid and isinstance(batch, dict):
                batch_records[normalized_bid] = copy.deepcopy(batch)

    return {
        "issues": issues,
        "decision_events": decision_events,
        "packages": packages,
        "review_locks": review_locks,
        "batch_records": batch_records,
        "legacy_ignore_migrations": copy.deepcopy(raw.get("legacy_ignore_migrations")) if isinstance(raw.get("legacy_ignore_migrations"), dict) else {},
        "updated_at": raw.get("updated_at") or None,
        "revision": revision,
    }


def _read_state() -> Dict[str, Any]:
    return _normalize_state(runtime.read_json_file(_store_path(), default={}))


def _write_state(state: Dict[str, Any]) -> Dict[str, Any]:
    payload = {
        "issues": state["issues"],
        "decision_events": state.get("decision_events") or [],
        "packages": state["packages"],
        "review_locks": state.get("review_locks") or {},
        "batch_records": state.get("batch_records") or {},
        "legacy_ignore_migrations": state.get("legacy_ignore_migrations") or {},
        "updated_at": _now(),
        "revision": int(state.get("revision") or 0) + 1,
    }
    runtime.write_json_file(_store_path(), payload)
    return payload


async def persist_workflow_state(state: Dict[str, Any]) -> bool:
    """Mirror the file-backed workflow state into PostgreSQL when configured.

    The JSON file remains the local recovery source. Database failures must not
    discard a reviewer action that has already been atomically written to it.
    """
    if not (os.getenv("DATABASE_URL") or "").strip():
        _record_persistence_state("disabled", "DATABASE_URL is not configured")
        return False
    if not await _database_ready_within_budget():
        _record_persistence_state("pending_retry", "database is unavailable")
        return False
    try:
        return await asyncio.wait_for(
            _mirror_workflow_state(state),
            timeout=_WORKFLOW_DB_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Workflow state mirror to PostgreSQL timed out after %.1fs; "
            "keeping local file state",
            _WORKFLOW_DB_TIMEOUT_SECONDS,
        )
        _record_persistence_state("pending_retry", "database mirror timed out")
        return False


async def _database_ready_within_budget() -> bool:
    """Check database readiness without blocking the workflow endpoint."""
    try:
        return await asyncio.wait_for(
            ensure_analysis_persistence_ready(),
            timeout=_WORKFLOW_DB_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("Database readiness check for workflow mirror timed out")
        return False


async def _mirror_workflow_state(state: Dict[str, Any]) -> bool:
    normalized = _normalize_state(state)
    conn = None
    try:
        conn = await DatabaseConnection.acquire()
        async with conn.transaction():
            # A file write is serialized across workers. Persist its monotonic
            # revision as well, so an older asynchronous mirror cannot replace
            # a newer reviewer action after it acquires the database connection.
            await conn.execute(
                """
                INSERT INTO workflow_state_mirror (mirror_id, revision, updated_at)
                VALUES (TRUE, 0, NOW())
                ON CONFLICT (mirror_id) DO NOTHING
                """
            )
            mirrored_revision = await conn.fetchval(
                "SELECT revision FROM workflow_state_mirror WHERE mirror_id = TRUE FOR UPDATE"
            )
            # Pre-revision recovery files were written before the DB mirror
            # existed and therefore carry revision 0.  Treat their first
            # mirror as revision 1 instead of incorrectly considering an
            # empty DB row at revision 0 as already synchronized.
            source_revision = int(normalized["revision"] or 0)
            target_revision = max(1, source_revision)
            if source_revision > 0 and int(mirrored_revision or 0) >= target_revision:
                # The mirror revision already covers this snapshot.
                if int(mirrored_revision or 0) > source_revision:
                    # A strictly newer mirror must never be replaced by this
                    # older snapshot, even when the row content differs (the
                    # snapshot was captured before a concurrent update landed).
                    return True
                # Same revision: a local workflow file that was recreated from
                # scratch restarts its revision counter at 1, which can collide
                # with an older DB mirror that also holds revision 1. Compare
                # the mirrored rows instead of trusting the revision alone, so
                # a newer local state is never silently dropped.
                mirrored_keys = {
                    str(row["workflow_key"])
                    for row in await conn.fetch(
                        "SELECT workflow_key FROM workflow_issue_records"
                    )
                }
                mirrored_package_count = await conn.fetchval(
                    "SELECT COUNT(*) FROM workflow_remediation_packages"
                )
                if mirrored_keys == set(normalized["issues"].keys()) and (
                    int(mirrored_package_count or 0) == len(normalized["packages"])
                ):
                    return True
                logger.info(
                    "Workflow mirror revision %s equals local revision %s "
                    "but content differs; resyncing %d issues / %d packages",
                    mirrored_revision,
                    source_revision,
                    len(normalized["issues"]),
                    len(normalized["packages"]),
                )

            await conn.execute("DELETE FROM workflow_issue_records")
            issue_rows = [
                (
                    record["key"],
                    record["job_id"],
                    record["issue_id"],
                    record["status"],
                    record["title"],
                    record["severity"],
                    record["page"],
                    record["organization_id"],
                    record["organization_name"],
                    record["note"],
                    record["updated_at"],
                )
                for record in normalized["issues"].values()
            ]
            issue_insert_sql = """
                INSERT INTO workflow_issue_records (
                    workflow_key, job_uuid, issue_id, status, title, severity,
                    page_number, organization_id, organization_name, note, updated_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::text::timestamptz)
                ON CONFLICT (workflow_key)
                DO UPDATE SET
                    status = EXCLUDED.status,
                    title = EXCLUDED.title,
                    severity = EXCLUDED.severity,
                    page_number = EXCLUDED.page_number,
                    organization_id = EXCLUDED.organization_id,
                    organization_name = EXCLUDED.organization_name,
                    note = EXCLUDED.note,
                    updated_at = EXCLUDED.updated_at
            """
            if issue_rows:
                if hasattr(conn, "executemany"):
                    await conn.executemany(issue_insert_sql, issue_rows)
                else:
                    for row_args in issue_rows:
                        await conn.execute(issue_insert_sql, *row_args)

            await conn.execute("DELETE FROM workflow_remediation_packages")
            package_rows = [
                (
                    package["id"],
                    package["name"],
                    package["organization_id"],
                    package["organization_name"],
                    json.dumps(package["job_ids"], ensure_ascii=False),
                    json.dumps(package["issue_keys"], ensure_ascii=False),
                    package["status"],
                    package["created_at"],
                    package["updated_at"],
                )
                for package in normalized["packages"]
            ]
            package_insert_sql = """
                INSERT INTO workflow_remediation_packages (
                    package_id, name, organization_id, organization_name,
                    job_ids, issue_keys, status, created_at, updated_at
                )
                VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8::text::timestamptz, $9::text::timestamptz)
            """
            if package_rows:
                if hasattr(conn, "executemany"):
                    await conn.executemany(package_insert_sql, package_rows)
                else:
                    for row_args in package_rows:
                        await conn.execute(package_insert_sql, *row_args)
            await conn.execute(
                """
                UPDATE workflow_state_mirror
                SET revision = $1, updated_at = $2::text::timestamptz
                WHERE mirror_id = TRUE
                """,
                target_revision,
                normalized["updated_at"] or _now(),
            )
        _record_persistence_state("synced")
        return True
    except Exception as exc:
        logger.exception("Failed to mirror workflow state to PostgreSQL")
        _record_persistence_state("pending_retry", str(exc) or exc.__class__.__name__)
        return False
    finally:
        if conn is not None:
            await DatabaseConnection.release(conn)


def _sync_workflow_recovery_state_local() -> Optional[Dict[str, Any]]:
    if not _store_path().is_file():
        return None
    with _state_lock():
        state = _read_state()
        # Upgrade a pre-mirror file in place once.  Future restarts can then
        # use normal monotonic-revision semantics instead of repeatedly
        # replaying revision 0.
        if int(state.get("revision") or 0) <= 0:
            state = _write_state(state)
        return state


async def sync_workflow_recovery_state() -> bool:
    """Retry the latest recovery snapshot after a previous database outage."""
    state = await run_in_threadpool(_sync_workflow_recovery_state_local)
    if state is None:
        return False
    return await persist_workflow_state(state)


#: ``project_job_issue_decisions`` 读取的报告位置（``analysis_revision`` 与下面
#: ``_find_issue`` 及其两个子查找用到的全部容器）。主管端只把这些路径从
#: ``analysis_results.raw_response``（每行展开约 3MB）投影出来再交给它；
#: 查找位置有增减时必须同步改这里，tests/test_supervision_query.py 会比对两者结果。
DECISION_PAYLOAD_PATHS: Tuple[Tuple[str, ...], ...] = (
    ("analysis_revision",),
    ("job_id",),
    ("ai_findings",),
    ("rule_findings",),
    ("issues",),
    ("result", "ai_findings"),
    ("result", "rule_findings"),
    ("result", "issues"),
    ("structured_ingest", "review_items"),
    ("review_report", "manual_review"),
)


def _iter_finding_items(payload: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    containers: Iterable[Any] = (payload, payload.get("result"))
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("ai_findings", "rule_findings"):
            items = container.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        yield item
        issues = container.get("issues")
        if isinstance(issues, list):
            for item in issues:
                if isinstance(item, dict):
                    yield item
        elif isinstance(issues, dict):
            for key in ("all", "error", "warn", "info"):
                items = issues.get(key)
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            yield item


def _member_issue_ids(item: Dict[str, Any]) -> Set[str]:
    values: Set[str] = set()
    for container in (item, item.get("location") if isinstance(item.get("location"), dict) else {}):
        for key in ("merged_issue_ids", "member_issue_ids"):
            raw = container.get(key)
            if isinstance(raw, list):
                values.update(str(entry) for entry in raw if entry)
    values.discard(str(item.get("id") or ""))
    return values


def _grouped_issue(payload: Dict[str, Any], issue_id: str) -> Optional[Dict[str, Any]]:
    from src.services.review_source_grouping import MAP_KEY, group_findings

    grouping = payload.get(MAP_KEY)
    if not grouping:
        return None
    groups = group_findings(payload.get("result") or {}, grouping)
    if issue_id in groups:
        return groups[issue_id]
    matches = [item for item in groups.values() if issue_id in _member_issue_ids(item)]
    return matches[0] if len(matches) == 1 else None


def _find_issue(payload: Dict[str, Any], issue_id: str, *, source_only: bool = False) -> Optional[Dict[str, Any]]:
    if not source_only:
        group = _grouped_issue(payload, issue_id)
        if group is not None:
            return group
    # 规范 id 精确匹配优先；旧成员 id 只在当前分析的问题集合内解析，
    # 且必须唯一——歧义时不写任何决定（fail-closed）。
    exact = next((item for item in _iter_finding_items(payload)
                  if str(item.get("id") or "").strip() == issue_id), None)
    if exact is not None:
        return exact
    members = [item for item in _iter_finding_items(payload)
               if issue_id in _member_issue_ids(item)]
    unique = {str(item.get("id") or ""): item for item in members if str(item.get("id") or "")}
    if len(unique) == 1:
        return next(iter(unique.values()))
    if len(unique) > 1:
        return None
    return _find_structured_review_item(payload, issue_id) or _find_report_review_item(payload, issue_id)


def _load_job_payload_lightweight(job_id: str) -> Dict[str, Any]:
    try:
        return runtime.get_job_status_payload(
            job_id,
            apply_issue_filters=False,
            include_review_report=False,
            enrich_pdf=False,
            copy_result=False,
        )
    except TypeError:
        return runtime.get_job_status_payload(job_id, apply_issue_filters=False)


def _load_job_payload_raw(job_id: str) -> Dict[str, Any]:
    try:
        return runtime.get_job_status_payload(
            job_id,
            apply_issue_filters=False,
            include_review_report=False,
            enrich_pdf=False,
        )
    except TypeError:
        return runtime.get_job_status_payload(job_id, apply_issue_filters=False)


def _job_issue_and_alias(
    user: Dict[str, Any], job_id: str, issue_id: str
) -> tuple[Dict[str, Any], Dict[str, Any], Optional[str]]:
    payload = _load_job_payload_lightweight(job_id)
    if not user_can_access_job(user, payload):
        raise HTTPException(status_code=403, detail="job access denied")
    issue = _find_issue(payload, issue_id)
    if issue is None and not isinstance(payload.get("review_report"), dict):
        payload = _load_job_payload_raw(job_id)
        if not isinstance(payload.get("review_report"), dict) and (
            str(payload.get("status") or "").strip().lower() in runtime.TERMINAL_ANALYSIS_STATUSES
        ):
            from src.schemas.review_report import build_review_report

            payload["review_report"] = build_review_report(payload)
        issue = _find_issue(payload, issue_id)
    if issue is None:
        raise HTTPException(status_code=404, detail="issue_id does not exist")
    canonical = str(issue.get("id") or "")
    return payload, issue, (issue_id if canonical and canonical != issue_id else None)


def _find_report_review_item(payload: Dict[str, Any], issue_id: str) -> Optional[Dict[str, Any]]:
    """定位规范报告里的复核卡片，与前端 collectReviewReportManualIssues 同源。

    系统提示与合并冲突没有原始 finding，必须按当前报告中的真实条目定位，
    不能仅凭客户端提交了 review_reason 前缀就接受。未完成检查只允许走补核接口。
    """
    report = payload.get("review_report")
    if not isinstance(report, dict) or not isinstance(report.get("manual_review"), list):
        return None
    items = [item for item in report["manual_review"] if isinstance(item, dict)]
    reason_titles = {
        "org_scope_pending": "材料汇总口径待确认",
        "ai_failed": "大模型检查未完整完成",
        "evidence_incomplete_findings": "大模型发现证据不足",
        "rule_evidence_incomplete": "规则问题证据不足",
        "rules_insufficient_data": "部分规则检查数据不足",
        "check_obligations_incomplete": "仍有必查事项未完成",
    }
    for index, item in enumerate(items):
        record_type = str(item.get("record_type") or "review_reason")
        if record_type == "unfinished_check":
            continue
        identity = item.get("id")
        if identity is None:
            # 与前端 ?? 的兜底顺序一致；索引属于过滤后的完整 manual_review 列表，
            # 不能先排除 unfinished_check 再编号，否则历史卡片的 id 会发生偏移。
            key = item.get("code")
            if key is None:
                key = item.get("obligation_id")
            identity = f"{record_type}:{key if key is not None else index}"
        if str(identity).strip() != issue_id:
            continue
        finding: Dict[str, Any] = item.get("finding") if isinstance(item.get("finding"), dict) else {}
        title = item.get("title") or finding.get("title") or item.get("code") or "待人工复核事项"
        if record_type == "review_reason":
            title = reason_titles.get(str(item.get("code") or ""), title)
        return {
            **finding,
            "id": issue_id,
            "source": finding.get("source") or "manual_review",
            "rule_id": finding.get("rule_id") or item.get("code") or item.get("obligation_id") or record_type.upper(),
            "severity": "manual_review",
            "title": str(title),
            "message": str(item.get("message") or finding.get("message") or item.get("detail") or item.get("reason") or "需人工复核后确认。"),
            "location": item.get("location") or finding.get("location") or {},
        }
    return None


def _find_structured_review_item(
    payload: Dict[str, Any], issue_id: str
) -> Optional[Dict[str, Any]]:
    """在结构化待复核项里定位问题（WP3-A）。

    为什么必须补这一条：审核工作台会把 ``structured_ingest.review_items``
    渲染成问题卡片（"结构化识别待复核：T1"），用户点「确认/忽略」时提交的
    ``issue_id`` 就是这些条目的 id。而 ``ai_findings`` / ``rule_findings`` /
    ``issues`` 里**没有**这些 id，于是更新请求会以 404 结束、界面上什么也没发生：
    用户以为处理过了，实际状态仍是待处理。

    这条路径缺失时，完成门禁若要按"结构化待复核也必须有人表态"来判定，
    这份材料就永远完不成复核——前端挂着一条谁也处理不了的问题。
    因此定位与门禁必须同时覆盖同一批问题（``review_problem_set`` 是唯一权威）。

    id 的合成规则与 ``review_problem_set`` / 前端 ``toUiProblems`` 逐字同源：
    真数据里 ``review_items`` 都自带 id，合成只用于缺 id 的历史数据。
    """
    from src.services.review_problem_set import _structured_issues

    job_id = str(payload.get("job_id") or "").strip()
    # 结构化项已退出业务问题集合，但历史人工决定仍需可读回；
    # 定位直接扫描原始 review_items，不经过 collect_review_problems 的
    # 业务分类（否则旧决定会在投影/读回时消失）。
    for problem in _structured_issues(
        job_uuid=job_id, structured_ingest=payload.get("structured_ingest")
    ):
        if str(problem.get("id") or "") != issue_id:
            continue
        return {
            "id": str(problem.get("id") or ""),
            "source": str(problem.get("source") or "structured_ingest"),
            "rule_id": str(problem.get("rule_id") or "STRUCTURED-REVIEW"),
            "severity": str(problem.get("severity") or "manual_review"),
            "title": str(problem.get("title") or problem.get("message") or "结构化识别待复核"),
            "message": str(problem.get("message") or problem.get("title") or "结构化识别待复核"),
        }
    return None


def _job_and_issue(user: Dict[str, Any], job_id: str, issue_id: str) -> tuple[Dict[str, Any], Dict[str, Any]]:
    payload = _load_job_payload_lightweight(job_id)
    if not user_can_access_job(user, payload):
        raise HTTPException(status_code=403, detail="job access denied")
    issue = _find_issue(payload, issue_id)
    if issue is None and not isinstance(payload.get("review_report"), dict):
        payload = _load_job_payload_raw(job_id)
        if not isinstance(payload.get("review_report"), dict) and (
            str(payload.get("status") or "").strip().lower() in runtime.TERMINAL_ANALYSIS_STATUSES
        ):
            from src.schemas.review_report import build_review_report

            payload["review_report"] = build_review_report(payload)
        issue = _find_issue(payload, issue_id)
    if issue is None:
        raise HTTPException(status_code=404, detail="issue_id does not exist")
    return payload, issue


def _organization_context(payload: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    return (
        str(payload.get("organization_id") or "").strip() or None,
        str(payload.get("organization_name") or "").strip() or None,
    )


def _issue_page(issue: Dict[str, Any]) -> Optional[int]:
    page = issue.get("page")
    if isinstance(page, int):
        return page
    location = issue.get("location")
    if isinstance(location, dict) and isinstance(location.get("page"), int):
        return location["page"]
    return None


def get_visible_state(user: Dict[str, Any], *, job_id: Optional[str] = None) -> Dict[str, Any]:
    requested_job = str(job_id or "").strip() or None
    if job_id is not None and requested_job is None:
        raise HTTPException(status_code=400, detail="job_id must not be blank")
    if requested_job is not None:
        # 即使该任务尚无决定，也必须鉴权，不能把越权任务伪装成空工作流。
        if not user_can_access_job(user, runtime.get_job_access_payload(requested_job)):
            raise HTTPException(status_code=403, detail="job access denied")
    with _state_lock():
        state = _read_state()
        visible_issues: Dict[str, Dict[str, Any]] = {}
        prior_decisions: List[Dict[str, Any]] = []
        visible_job_ids: Set[str] = set()
        current_decisions: Dict[str, Dict[str, str]] = {}
        current_projections: Dict[str, List[Dict[str, Any]]] = {}
        job_payloads: Dict[str, Optional[Dict[str, Any]]] = {}
        for key, record in state["issues"].items():
            record_job = record["job_id"]
            if requested_job is not None and record_job != requested_job:
                continue
            if record_job not in job_payloads:
                try:
                    job_payloads[record_job] = _load_job_payload_lightweight(record_job)
                except HTTPException:
                    job_payloads[record_job] = None
            payload = job_payloads[record_job]
            if payload is None:
                continue
            if user_can_access_job(user, payload):
                if record_job not in current_projections:
                    current_projections[record_job] = project_job_issue_decisions(record_job, payload, _state=state)
                    current_decisions[record_job] = {
                        item['issue_id']: item['status'] for item in current_projections[record_job]
                    }
                canonical = _find_issue(payload, record["issue_id"])
                if canonical is None:
                    successors = [item for item in current_projections[record_job]
                                  if item.get('resolved_from_issue_id') == record['issue_id']
                                  or record['issue_id'] in (item.get('resolved_from_issue_ids') or [])]
                    if len(successors) == 1:
                        canonical = _find_issue(payload, successors[0]['issue_id'])
                if canonical is None:
                    prior_decisions.append({**copy.deepcopy(record), 'requires_reconfirmation': True})
                    continue
                canonical_id = str(canonical.get("id") or record["issue_id"])
                if record_job not in current_decisions:
                    # setdefault 的默认表达式也会每次执行；直接复用同一份详情投影。
                    current_decisions[record_job] = {
                        item["issue_id"]: item["status"]
                        for item in project_job_issue_decisions(record_job, payload, _state=state)
                    }
                visible = copy.deepcopy(record)
                visible["issue_id"] = canonical_id
                if canonical_id != record["issue_id"]:
                    visible["resolved_from_issue_id"] = record["issue_id"]
                visible["status"] = current_decisions[record_job].get(canonical_id, "pending")
                projected = next((item for item in current_projections[record_job]
                                  if item['issue_id'] == canonical_id), {})
                visible['inherited'] = bool(projected.get('inherited'))
                visible['inheritance_basis'] = projected.get('inheritance_basis')
                if projected:
                    # 同源后继的有效决定可能来自另一旧ID；不能让祖先较大的
                    # per-issue revision 把旧备注/隐藏标记重新盖回页面。
                    for field in ('note', 'reason_code', 'batch_id', 'batch_size', 'rule_id',
                                  'hide_from_results', 'analysis_revision', 'decision_revision', 'updated_at'):
                        visible[field] = projected.get(field)
                    visible['decision_actor'] = projected.get('actor')
                    if canonical.get("grouping_proof"):
                        visible["member_decisions"] = projected.get("member_decisions") or []
                if not projected and str(record.get('analysis_revision') or '') != str(payload.get('analysis_revision') or ''):
                    prior_decisions.append({**copy.deepcopy(record), 'requires_reconfirmation': True})
                    visible.pop('note', None)
                    visible['hide_from_results'] = False
                    visible['requires_reconfirmation'] = True
                visible_key = _workflow_key(record_job, canonical_id)
                existing = visible_issues.get(visible_key)
                if existing is None or int(str(visible.get("decision_revision") or "0") or 0) >= int(
                        str(existing.get("decision_revision") or "0") or 0):
                    visible_issues[visible_key] = visible
                visible_job_ids.add(record["job_id"])
        packages = [
            copy.deepcopy(package)
            for package in state["packages"]
            if package["job_ids"]
            and (requested_job is None or requested_job in package["job_ids"])
            and all(job_id in visible_job_ids or _can_read_job(user, job_id) for job_id in package["job_ids"])
        ]
        # The UI receives the immutable identity, not all archived report bodies.
        for package in packages:
            snapshots = package.pop("report_snapshots", {})
            package["analysis_revisions"] = {
                job_id: entry.get("payload", {}).get("analysis_revision")
                for job_id, entry in snapshots.items() if isinstance(entry, dict) and isinstance(entry.get("payload"), dict)
            }
        return {"issues": visible_issues, "packages": packages,
                "prior_decisions": prior_decisions, "updated_at": state.get("updated_at")}


def _package_payload_sha(payload: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def get_package_report_payloads(user: Dict[str, Any], package_id: str) -> Dict[str, Dict[str, Any]]:
    """Read frozen report bodies; never substitute a current analysis for an archive."""
    with _state_lock():
        state = _read_state()
    package = next((item for item in state["packages"] if item["id"] == package_id), None)
    if package is None:
        raise HTTPException(status_code=404, detail="package not found")
    for job_id in package["job_ids"]:
        if not _can_read_job(user, job_id):
            raise HTTPException(status_code=403, detail="job access denied")
    snapshots = package.get("report_snapshots") or {}
    if not snapshots:
        raise HTTPException(status_code=409, detail={"error": "package_snapshot_missing", "message": "旧整改包未记录冻结报告，请从已确认问题重新生成。"})
    if set(snapshots) != set(package["job_ids"]):
        raise HTTPException(status_code=409, detail={"error": "package_snapshot_invalid"})
    result = {}
    for job_id, entry in snapshots.items():
        payload = entry.get("payload") if isinstance(entry, dict) else None
        if not isinstance(payload, dict) or payload.get("job_id") != job_id or not payload.get("analysis_revision") or entry.get("sha256") != _package_payload_sha(payload):
            raise HTTPException(status_code=409, detail={"error": "package_snapshot_invalid"})
        result[job_id] = copy.deepcopy(payload)
    return result


def _can_read_job(user: Dict[str, Any], job_id: str) -> bool:
    try:
        return user_can_access_job(user, _load_job_payload_lightweight(job_id))
    except HTTPException:
        return False


# ---- 复核编辑锁（WP3-A） ----------------------------------------------------


def get_job_issue_decisions(job_id: str) -> Dict[str, str]:
    """返回仍绑定到当前问题身份的人工决定 ``{issue_id: status}``。

    复核完成门禁的输入之一。**不做权限过滤**：调用方（复核服务）已经完成授权
    （路由层先判槽位可访问再进来），在这里再判一次只会引入第二套授权语义。

    注意返回值里**只有表过态的条目**：没有出现的 issue_id 表示"没有人表过态"，
    调用方必须按 pending 处理，绝不能把"不在字典里"当成"已完成"。
    """
    normalized = str(job_id or "").strip()
    if not normalized:
        return {}
    with _state_lock():
        state = _read_state()
        return {
            issue_id: status
            for issue_id, status in _decision_pairs(state, normalized)
        }


def get_job_issue_decision_records(job_id: str) -> Dict[str, Dict[str, Any]]:
    """Return the persisted, version-bound decision records for one job."""
    normalized = str(job_id or "").strip()
    if not normalized:
        return {}
    with _state_lock():
        state = _read_state()
    result: Dict[str, Dict[str, Any]] = {}
    for record in state["issues"].values():
        if str(record.get("job_id") or "") != normalized:
            continue
        issue_id = str(record.get("issue_id") or "")
        if issue_id:
            result[issue_id] = copy.deepcopy(record)
    return result


def _event_revision(record: Dict[str, Any]) -> int:
    value = str(record.get("decision_revision") or "0")
    return int(value) if value.isdigit() else 0


def _pick_latest(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """按“当前分析 > 决定代数 > 时间”挑选一条；输入是同一身份的事件。"""
    return max(
        records,
        key=lambda item: (
            bool(item.get("same_revision")),
            _event_revision(item.get("record") or {}),
            str((item.get("record") or {}).get("updated_at") or ""),
        ),
    )


def _member_decision(item: Dict[str, Any]) -> Dict[str, Any]:
    record = item.get("record") or {}
    return {
        "issue_id": str(item.get("event_issue_id") or ""),
        "status": str(record.get("status") or "pending"),
        "decision_revision": str(record.get("decision_revision") or "1"),
        "analysis_revision": record.get("analysis_revision"),
        "inherited": not bool(item.get("same_revision")),
        "actor": record.get("decision_actor"),
        "updated_at": record.get("updated_at"),
        "note": record.get("note"),
    }


def _latest_source_generations(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一强原件判断身份上，新代用户决定替代祖先ID；旧数据无法定序则不猜。"""
    retained, by_source = [], {}
    for item in records:
        digest = item.get('source_identity_digest')
        if item.get('same_revision') or not digest:
            retained.append(item)
        else:
            by_source.setdefault(digest, []).append(item)
    for values in by_source.values():
        sequenced = [item for item in values
                     if str((item.get('record') or {}).get('event_sequence') or '').isdigit()
                     and int(item['record']['event_sequence']) > 0]
        if sequenced:
            newest = max(int(item['record']['event_sequence']) for item in sequenced)
            generations = {str(item['record'].get('analysis_revision') or '') for item in sequenced
                           if int(item['record']['event_sequence']) == newest}
        else:
            # 旧记录只在时间严格可比较时裁去更早代；同秒、缺时间的记录
            # 一起进入冲突判断，不能凭ID、每条问题的revision或数组顺序挑赢者。
            stamps = [str((item.get('record') or {}).get('updated_at') or '') for item in values]
            if not all(re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', stamp) for stamp in stamps):
                retained.extend(values)
                continue
            newest = max(stamps)
            generations = {str(item['record'].get('analysis_revision') or '') for item in values
                           if str(item['record'].get('updated_at') or '') == newest}
        if len(generations) == 1:
            generation = next(iter(generations))
            retained.extend(item for item in values
                            if str(item['record'].get('analysis_revision') or '') == generation)
        else:
            retained.extend(values)
    return retained


def _project_group(canonical_id: str, issue: Dict[str, Any], records: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把一个规范组上的全部事件聚合成一条投影。

    语义（批次 1 返工）：
    - 当前分析的**规范组决定**是显式重新确认，优先于成员决定；
    - 没有当前规范决定时，当前分析的成员决定参与聚合；成员结论不一致
      → ``needs_review``，不得挑一个放行；
    - 只有旧成员/旧规范决定时，同样按“一致才收敛，冲突必阻塞”处理；
    - 继承的旧成员决定不能与当前成员决定互相冲突，当前决定优先。
    """
    if not records:
        return None
    canonical_records = [item for item in records if item.get("event_issue_id") == canonical_id]
    member_records = [item for item in records if item.get("event_issue_id") != canonical_id]
    current_canonical = [item for item in canonical_records if item.get("same_revision")]
    current_members = [item for item in member_records if item.get("same_revision")]
    inherited_canonical = [item for item in canonical_records if not item.get("same_revision")]
    inherited_members = [item for item in member_records if not item.get("same_revision")]

    status = "pending"
    conflict = False
    inherited = False
    chosen: Optional[Dict[str, Any]] = None
    superseded: List[Dict[str, Any]] = []
    if current_canonical:
        chosen = _pick_latest(current_canonical)
        status = str((chosen.get("record") or {}).get("status") or "pending")
        superseded = [_member_decision(item) for item in member_records]
    elif current_members:
        chosen = _pick_latest(current_members)
        statuses = sorted({str((item.get("record") or {}).get("status") or "pending")
                           for item in current_members})
        if len(statuses) > 1:
            status, conflict = "needs_review", True
            chosen = _pick_latest(current_members)
        else:
            status = statuses[0]
        superseded = [_member_decision(item) for item in inherited_members]
    elif inherited_canonical or inherited_members:
        # 只有本代显式规范决定有优先权；继承ID碰巧等于当前ID，不能使
        # 同代其他继承成员的相反决定消失。
        inherited_records = inherited_canonical + inherited_members
        chosen = _pick_latest(inherited_records)
        statuses = sorted({str((item.get("record") or {}).get("status") or "pending")
                           for item in inherited_records})
        if len(statuses) > 1:
            status, conflict = "needs_review", True
        else:
            status = statuses[0]
        inherited = True
    else:
        return None

    record = chosen.get("record") or {}
    is_common = bool(issue.get("grouping_proof"))
    if is_common and not current_canonical and status in {"confirmed", "in_package", "no_issue"}:
        # 单侧误报不能否定整组。旧确认只沿用可证明采用的是同一整改意见的记录。
        notes = {str((item.get("record") or {}).get("note") or "").strip()
                 for item in (current_members or inherited_members)}
        expected = str(issue.get("suggestion") or "").strip()
        rule_ids = {str(source["id"]) for source in issue["common_source_details"] if source.get("source") == "rule"}
        from_rule_only = all(item.get("event_issue_id") in rule_ids for item in current_members)
        safe_confirmation = status == "confirmed" and (
            bool(expected and notes == {expected})
            or bool(current_members and from_rule_only and notes == {""}
                    and (issue.get("grouping_proof") or {}).get("kind") != "cross_table"))
        if not safe_confirmation:
            status, conflict = "needs_review", True
    if inherited and not conflict and status not in {'confirmed', 'no_issue'}:
        # 撤销/待复核/旧整改包仍是有效的阻断事件，但不伪装成本轮已处理。
        return None
    facts = sorted(_strings(issue.get("fact_ids")))
    evidence = sorted(_strings(issue.get("evidence_ids")))
    resolved_from_issue_id = (
        str(chosen.get("event_issue_id"))
        if str(chosen.get("event_issue_id")) != canonical_id
        else record.get("resolved_from_issue_id")
    )
    result = {
        "issue_id": canonical_id,
        "resolved_from_issue_id": resolved_from_issue_id,
        "resolved_from_issue_ids": sorted({
            str(item.get("event_issue_id")) for item in member_records
            if item.get("event_issue_id")
        }),
        "title": issue.get("title") or record.get("title"),
        "page": issue.get("page_number") if issue.get("page_number") is not None else _issue_page(issue),
        "status": status,
        "conflict": conflict,
        "member_decisions": [_member_decision(item) for item in member_records],
        **({"superseded_member_decisions": superseded} if superseded else {}),
        "note": (
            "原来源决定的结论或采用范围需要重新确认"
            if conflict
            else record.get("note")
        ),
        "analysis_revision": record.get("analysis_revision"),
        "decision_revision": str(record.get("decision_revision") or "1"),
        "inherited": inherited,
        "actor": record.get("decision_actor"),
        "reason_code": record.get("reason_code"),
        "batch_id": record.get("batch_id"),
        "batch_size": record.get("batch_size"),
        "rule_id": str(issue.get("rule_id") or issue.get("rule") or record.get("rule_id") or "").strip() or None,
        "updated_at": record.get("updated_at"),
        "hide_from_results": status == 'no_issue' and bool(record.get("hide_from_results", False)),
        "decision_origin": record.get("decision_origin") or "workflow",
        "migration_id": record.get("migration_id"),
        "check_relation_id": issue.get("check_relation_id"),
        "fact_ids": facts,
        "evidence_ids": evidence,
        "identity_fingerprint": issue_identity_fingerprint(issue),
    }
    if is_common:
        if status in {"confirmed", "in_package"}:
            result["adopted_suggestion"] = record.get("adopted_suggestion") or issue.get("suggestion")
        # 源决定和组决定使用不同的 ID；统一用审计事件顺序做组级乐观锁。
        result["decision_revision"] = str(max(
            (int((item.get("record") or {}).get("event_sequence") or 0) for item in records), default=0
        ) or max((_event_revision(item.get("record") or {}) for item in records), default=0))
    return result


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        dt = raw
    else:
        txt = str(raw or "").strip()
        if not txt:
            return None
        if txt.endswith("Z"):
            txt = f"{txt[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(txt)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def project_job_issue_decisions(
    job_id: str,
    payload: Dict[str, Any],
    *,
    _state: Optional[Dict[str, Any]] = None,
    as_of: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Project only decisions that still match this report revision or issue identity.

    投影在丢弃旧成员 ID 之前完成组级聚合：显式当前规范决定优先；没有时按
    当前成员决定聚合，成员结论冲突输出 ``needs_review``，不得挑一条放行。
    """
    revision = str(payload.get("analysis_revision") or "")
    normalized_job_id = str(job_id or "").strip()
    if not revision:
        return []
    as_of_dt = _parse_iso_utc(as_of) if as_of else None
    if _state is None:
        with _state_lock():
            state = _read_state()
            _migrate_legacy_ignored_locked(state, normalized_job_id)
    else:
        # The package writer already holds the inter-process file lock.
        state = _state
    events_by_issue: Dict[str, List[Dict[str, Any]]] = {}
    for event in state.get("decision_events", []):
        if str(event.get("job_id") or "") == normalized_job_id:
            if as_of_dt is not None:
                ev_dt = _parse_iso_utc(event.get("updated_at") or event.get("created_at"))
                if ev_dt is not None and ev_dt > as_of_dt:
                    continue
            events_by_issue.setdefault(str(event.get("issue_id") or ""), []).append(event)
    grouped: Dict[str, Dict[str, Any]] = {}
    identities: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for candidate in _iter_finding_items(payload):
        identity = decision_identity(payload, candidate)
        if identity and candidate.get('id'):
            identities.setdefault(identity['digest'], {})[str(candidate['id'])] = candidate
    archive_identities: Dict[Tuple[str, str, str], Optional[Dict[str, Any]]] = {}
    # 同一次投影的几十条旧决定常引用同一份大报告；快照完整性只验一次，
    # 下次请求重新读取并验哈希，不能用跨请求缓存掩盖原件/清单变化。
    archive_snapshots: Dict[str, Optional[Dict[str, Any]]] = {}
    for issue_id in sorted(events_by_issue):
        # 顺序ID可能在后来的分析里指向另一判断对象；按强身份分别保留末态，
        # 不能让对象Y的新决定吞掉对象X更早写在同一ID下的撤销。
        same_revision_events = [event for event in events_by_issue[issue_id]
                                if str(event.get('analysis_revision') or '') == revision]
        selected_events = []
        if same_revision_events:
            selected_events.append(max(same_revision_events, key=lambda event: (
                _event_revision(event), str(event.get('updated_at') or ''))))
        by_identity = {}
        for event in events_by_issue[issue_id]:
            if str(event.get('analysis_revision') or '') == revision:
                continue
            identity = _event_source_identity(normalized_job_id, event, archive_identities, archive_snapshots)
            if identity is not None:
                by_identity.setdefault(identity['digest'], []).append(event)
        for events in by_identity.values():
            # 同一旧ID下，后来迁入的历史记录不覆盖已存在的新用户决定。
            selected_events.append(max(events, key=lambda event: (
                int(str(event.get('event_sequence') or '0')) if str(event.get('event_sequence') or '0').isdigit() else 0,
                _event_revision(event), str(event.get('updated_at') or ''))))
        for event in selected_events:
            same_revision = bool(revision and str(event.get("analysis_revision") or "") == revision)
            issue = _find_issue(payload, issue_id)
            source_identity_match = False
            source_identity_digest = None
            if not same_revision and event.get('status') in _VALID_STATUSES:
                old_identity = _event_source_identity(normalized_job_id, event, archive_identities, archive_snapshots)
                successors = identities.get(old_identity['digest'], {}) if old_identity else {}
                if len(successors) == 1:
                    successor = next(iter(successors.values()))
                    issue = _grouped_issue(payload, str(successor["id"])) or successor
                    source_identity_match = True
                    source_identity_digest = old_identity['digest']
            if issue is None:
                continue
            original = _find_issue(payload, issue_id, source_only=True) if issue.get("grouping_proof") and issue_id != issue["id"] else None
            issue_fingerprint = issue_identity_fingerprint(original or issue)
            # An ignore is an explicit judgment for one analysis. Reusing an ID,
            # or even its evidence identity, cannot silently carry that judgment.
            if str(event.get("status")) == "no_issue":
                applies = source_identity_match or same_revision and (
                    not event.get("identity_fingerprint")
                    or event.get("identity_fingerprint") == issue_fingerprint
                )
            else:
                # 旧的 fact/evidence id 相等路径不含原件、年度和政策身份，
                # 不能绕过上方同源唯一匹配（例如同编号但规则口径已变化）。
                applies = same_revision or source_identity_match
            if applies:
                canonical_id = str(issue.get("id") or issue_id)
                bundle = grouped.setdefault(canonical_id, {"issue": issue, "records": []})
                bundle['records'].append({'event_issue_id': issue_id, 'record': event,
                                          'same_revision': same_revision,
                                          'source_identity_match': source_identity_match,
                                          'source_identity_digest': source_identity_digest})
    projected = []
    for canonical_id in sorted(grouped):
        bundle = grouped[canonical_id]
        # 同一旧条目的历史修订先取最新决定；不能把被后续决定替代的旧意见当成成员冲突。
        per_member: Dict[str, List[Dict[str, Any]]] = {}
        for record in bundle['records']:
            per_member.setdefault(record['event_issue_id'], []).append(record)
        records = [_pick_latest(values) for values in per_member.values()]
        records = _latest_source_generations(records)
        projected_item = _project_group(canonical_id, bundle["issue"], records)
        if projected_item and any(value.get('source_identity_match') for value in records):
            projected_item['inheritance_basis'] = 'verified_source_identity_v1'
        if projected_item is not None:
            projected.append(projected_item)
    return projected


def _event_source_identity(job_id, event, cache, snapshots=None):
    """旧决定只从带完整性清单的原分析快照恢复依据，不按当前措辞猜旧判断。"""
    stored = event.get('decision_identity')
    if valid_decision_identity(stored):
        return stored
    key = (str(event.get('analysis_revision') or ''), str(event.get('issue_id') or ''),
           str(event.get('identity_fingerprint') or ''))
    if key in cache:
        return cache[key]
    cache[key] = None
    if not all(key):
        return None
    root = runtime.UPLOAD_ROOT.resolve()
    folder = (root / job_id / 'preserved_analyses').resolve()
    if not folder.is_relative_to(root) or not folder.is_dir():
        return None
    if snapshots is None:
        snapshots = {}
    for manifest in sorted(folder.glob('*/manifest.json'), reverse=True):
        snapshot = manifest.parent / 'status.json'
        try:
            snapshot_key = str(manifest)
            if snapshot_key not in snapshots:
                snapshots[snapshot_key] = None
                expected = json.loads(manifest.read_text()).get('files', {}).get('status.json')
                content = snapshot.read_bytes()
                if expected and hashlib.sha256(content).hexdigest() == expected:
                    snapshots[snapshot_key] = json.loads(content)
            previous = snapshots[snapshot_key]
            if previous is None:
                continue
            if str(previous.get('analysis_revision') or '') != key[0] or previous.get('job_id') != job_id:
                continue
            issue = _find_issue(previous, key[1])
            if issue is not None and issue_identity_fingerprint(issue) == key[2]:
                cache[key] = decision_identity(previous, issue)
                return cache[key]
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None


def _append_decision_event(state: Dict[str, Any], record: Dict[str, Any]) -> Dict[str, Any]:
    """Append one immutable workflow decision and return it with a per-issue revision."""
    events = state.setdefault("decision_events", [])
    key = _workflow_key(str(record.get("job_id") or ""), str(record.get("issue_id") or ""))
    prior = [
        event for event in events
        if isinstance(event, dict)
        and str(event.get("job_id") or "") == str(record.get("job_id") or "")
        and str(event.get("issue_id") or "") == str(record.get("issue_id") or "")
    ]
    revisions = [
        int(str(event.get("decision_revision") or "0"))
        for event in prior if str(event.get("decision_revision") or "0").isdigit()
    ]
    event = copy.deepcopy(record)
    event["decision_revision"] = str(max(revisions, default=0) + 1)
    event["event_id"] = f"{key}::{event['decision_revision']}"
    if record.get('decision_origin') != 'legacy_migration':
        # 用户在锁内追加的决定使用全局顺序；不回填旧事件，也不给后来迁入的
        # 历史决定制造“比本代撤销更新”的权威。每个旧ID的revision不可跨ID比较。
        sequences = [int(str(item.get('event_sequence'))) for item in events
                     if isinstance(item, dict) and str(item.get('event_sequence') or '').isdigit()]
        event['event_sequence'] = max(sequences, default=0) + 1
    events.append(event)
    return event


#: 问题集合快照的算法版本。改变快照覆盖范围（例如新增一类来源）时必须改动它，
#: 否则老版本写下的 token 会被误判成"仍然匹配"。
PROBLEM_SNAPSHOT_ALGORITHM = "sha256(version_bound_workflow_decisions + hidden_no_issue_ids):v2"


def _problem_snapshot_components(state: Dict[str, Any], job_id: str) -> Dict[str, Any]:
    """在同一把锁内只投影一次，保持原报告的版本与问题指纹匹配规则。"""
    from src.services.review_source_grouping import GROUP_DIRECTORY, MAP_KEY

    has_events = any(str(event.get("job_id") or "") == job_id for event in state.get("decision_events", []))
    if not has_events and not (runtime.resolve_job_dir(job_id) / GROUP_DIRECTORY).is_dir():
        return {"decisions": [], "ignored_issue_ids": []}
    try:
        payload = _load_job_payload_lightweight(job_id)
    except HTTPException:
        return {"decisions": [], "ignored_issue_ids": []}
    projected = project_job_issue_decisions(job_id, payload, _state=state)
    return {
        **({"source_grouping": payload[MAP_KEY],
            "grouped_decisions": [item for item in projected if item["issue_id"].startswith("review-group-")]}
           if payload.get(MAP_KEY) else {}),
        "decisions": sorted([[item["issue_id"], item["status"]] for item in projected], key=lambda pair: pair[0]),
        "ignored_issue_ids": sorted(item["issue_id"] for item in projected
                                    if item["status"] == "no_issue" and item["hide_from_results"]),
    }


def _decision_pairs(state: Dict[str, Any], job_id: str) -> List[List[str]]:
    """Current-version decisions, using the raw report to retain hidden findings."""
    return _problem_snapshot_components(state, job_id)["decisions"]


def _ignored_issue_ids_for_job(state: Dict[str, Any], job_id: str) -> List[str]:
    return _problem_snapshot_components(state, job_id)["ignored_issue_ids"]


def _snapshot_token_from_components(components: Dict[str, Any]) -> str:
    payload = {"algorithm": PROBLEM_SNAPSHOT_ALGORITHM, **components}
    canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_EMPTY_PROBLEM_SNAPSHOT_COMPONENTS = {"decisions": [], "ignored_issue_ids": []}
_EMPTY_PROBLEM_SNAPSHOT_TOKEN = _snapshot_token_from_components(_EMPTY_PROBLEM_SNAPSHOT_COMPONENTS)


def _problem_snapshot_token(state: Dict[str, Any], job_id: str) -> str:
    """问题集合快照的指纹：**必须在 ``_state_lock()`` 之内调用。**

    覆盖两项，正是 Completion Gate 判定所消费的全部外部状态：

    - ``(issue_id, status)``：问题被怎么处理了（confirmed / no_issue / ...）；
    - ``ignored_issue_ids``：同一工作流中当前版本的隐藏决定。

    不含 ``revision``：那是全局的，别的任务的修改会让当前复核被无意义地打断
    （fail-closed 但噪声大）。按 job 计算即可表达"这个 job 的问题集合变没变"。
    """
    return _snapshot_token_from_components(_problem_snapshot_components(state, job_id))


def get_job_problem_snapshot(job_id: str) -> Dict[str, Any]:
    """读取"该任务当前的问题集合"及其指纹（同一把文件锁之下的**一致**快照）。

    复核服务用它做两件事：判定完成门禁、并在落编辑锁时用 ``token`` 做 CAS。
    分成两次独立读取就会重新引入 TOCTOU：门禁看到的是一份、落锁时写的是另一份。
    """
    normalized = str(job_id or "").strip()
    if not normalized:
        return {"decisions": {}, "ignored_issue_ids": [], "token": ""}
    with _state_lock():
        state = _read_state()
        _migrate_legacy_ignored_locked(state, normalized)
        components = _problem_snapshot_components(state, normalized)
        return {
            "decisions": dict(components["decisions"]),
            "ignored_issue_ids": components["ignored_issue_ids"],
            "token": _snapshot_token_from_components(components),
            **({key: components[key] for key in ("source_grouping", "grouped_decisions")}
                 if "source_grouping" in components else {}),
        }


def get_jobs_problem_snapshots(job_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """批量读取多个任务的问题集合快照，同一把文件锁内只读取一次状态文件。"""
    unique_ids: List[str] = []
    seen: Set[str] = set()
    for raw in job_ids:
        normalized = str(raw or "").strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            unique_ids.append(normalized)
    if not unique_ids:
        return {}
    with _state_lock():
        state = _read_state()
        jobs_with_events = {
            str(event.get("job_id") or "")
            for event in state.get("decision_events", [])
            if isinstance(event, dict) and event.get("job_id")
        }
        snapshots: Dict[str, Dict[str, Any]] = {}
        for normalized in unique_ids:
            ignored_path = runtime.get_ignored_issues_path(runtime.UPLOAD_ROOT / normalized)
            if ignored_path.is_file() and _migrate_legacy_ignored_locked(state, normalized):
                jobs_with_events.add(normalized)
            from src.services.review_source_grouping import GROUP_DIRECTORY

            if normalized not in jobs_with_events and not (runtime.resolve_job_dir(normalized) / GROUP_DIRECTORY).is_dir():
                snapshots[normalized] = {
                    "decisions": {},
                    "ignored_issue_ids": [],
                    "token": _EMPTY_PROBLEM_SNAPSHOT_TOKEN,
                }
                continue
            components = _problem_snapshot_components(state, normalized)
            snapshots[normalized] = {
                "decisions": dict(components["decisions"]),
                "ignored_issue_ids": components["ignored_issue_ids"],
                "token": _snapshot_token_from_components(components),
                **({key: components[key] for key in ("source_grouping", "grouped_decisions")}
                 if "source_grouping" in components else {}),
            }
        return snapshots


def get_jobs_decision_revisions(job_ids: Sequence[str]) -> Dict[str, Dict[str, int]]:
    """批量读取多个任务当前有效决定的 per-issue revision，供跨材料批量列表携带乐观锁版本号。"""
    unique_ids: List[str] = []
    seen: Set[str] = set()
    for raw in job_ids:
        normalized = str(raw or "").strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            unique_ids.append(normalized)
    if not unique_ids:
        return {}
    with _state_lock():
        state = _read_state()
        jobs_with_events = {
            str(event.get("job_id") or "")
            for event in state.get("decision_events", [])
            if isinstance(event, dict) and event.get("job_id")
        }
        revisions_by_job: Dict[str, Dict[str, int]] = {}
        for normalized in unique_ids:
            if normalized not in jobs_with_events:
                revisions_by_job[normalized] = {}
                continue
            try:
                payload = _load_job_payload_lightweight(normalized)
            except HTTPException:
                revisions_by_job[normalized] = {}
                continue
            projected = project_job_issue_decisions(normalized, payload, _state=state)
            revs: Dict[str, int] = {}
            for item in projected:
                iid = str(item.get("issue_id") or "").strip()
                if not iid:
                    continue
                raw_rev = item.get("decision_revision")
                try:
                    revs[iid] = int(str(raw_rev)) if raw_rev is not None else 0
                except (TypeError, ValueError):
                    revs[iid] = 0
            revisions_by_job[normalized] = revs
        return revisions_by_job


def set_review_lock_if_problem_snapshot_matches(
    job_id: str,
    *,
    expected_token: str,
    slot_id: Optional[str],
    review_session_id: Optional[str],
    analysis_basis_token: Optional[str],
    completed_by: Optional[str],
    analysis_revision: Optional[str] = None,
) -> Dict[str, Any]:
    """**比较后再落锁**：问题集合自门禁判定以来没变才写编辑锁。

    为什么不能"先 get 再 set"：两个操作之间有真实窗口。反例——

        T1 complete：读到 issue-1 = confirmed → 门禁 PASS
        T2 update_issue：把 issue-1 改回 pending（此刻还没有编辑锁，成功）
        T1 set_review_lock → 提交

    终态是"复核已完成，但它据以完成的那条问题已经被改回未处理"，
    而任务书要求复核完成时锁住的问题状态必须就是门禁判定时的那一份。

    比较与写入在**同一把 ``_state_lock()`` 之内**完成，因此窗口不存在：
    要么 T2 的写入发生在比较之前（token 不同 → 冲突，本次复核失败并回滚），
    要么发生在比较之后（那时锁已经在文件里，T2 会被 ``review_completed_locked`` 拒绝）。

    返回 ``{"status": "written" | "conflict", ...}``；冲突时**不写锁**。
    """
    normalized = str(job_id or "").strip()
    if not normalized:
        return {"status": "conflict", "reason": "job_id_required"}
    with _state_lock():
        state = _read_state()
        _migrate_legacy_ignored_locked(state, normalized)
        current_token = _problem_snapshot_token(state, normalized)
        if not expected_token or str(expected_token) != current_token:
            # fail-closed：不为"读不到期望 token"或"token 不同"做任何妥协。
            return {
                "status": "conflict",
                "expected_decision_token": str(expected_token or ""),
                "current_decision_token": current_token,
            }
        locks = dict(state.get("review_locks") or {})
        locks[normalized] = {
            "job_id": normalized,
            "slot_id": str(slot_id or "").strip() or None,
            "review_session_id": str(review_session_id or "").strip() or None,
            "analysis_basis_token": str(analysis_basis_token or "").strip() or None,
            "analysis_revision": str(analysis_revision or "").strip() or None,
            "completed_by": str(completed_by or "").strip() or None,
            "problem_snapshot_token": current_token,
            "completed_at": _now(),
        }
        state["review_locks"] = locks
        _write_state(state)
        return {"status": "written", "current_decision_token": current_token}


def _decision_record(
    payload: Dict[str, Any], issue: Dict[str, Any], *, status: str,
    actor: Optional[str], note: Optional[str], hide_from_results: bool = False,
    origin: str = "workflow", migration_id: Optional[str] = None,
    resolved_from_issue_id: Optional[str] = None,
    reason_code: Optional[str] = None,
    batch_id: Optional[str] = None,
    batch_size: Optional[int] = None,
) -> Dict[str, Any]:
    revision = str(payload.get("analysis_revision") or "").strip()
    if not revision:
        raise HTTPException(status_code=409, detail={"error": "analysis_identity_required", "message": "当前分析未记录版本，不能认定问题已处理"})
    job_id, issue_id = str(payload["job_id"]), str(issue["id"])
    org_id, org_name = _organization_context(payload)
    rule_id = str(issue.get("rule_id") or issue.get("rule") or "").strip() or None
    normalized_reason = str(reason_code or "").strip() or None if status == "no_issue" else None
    normalized_batch_id = str(batch_id or "").strip() or None
    normalized_batch_size = int(batch_size) if normalized_batch_id and batch_size and batch_size > 0 else None
    return {
        "key": _workflow_key(job_id, issue_id), "job_id": job_id, "issue_id": issue_id,
        "status": status, "title": str(issue.get("title") or issue.get("message") or "").strip() or None,
        "severity": str(issue.get("severity") or "").strip() or None, "page": _issue_page(issue),
        "organization_id": org_id, "organization_name": org_name, "note": str(note or "").strip() or None,
        "rule_id": rule_id, "reason_code": normalized_reason,
        "batch_id": normalized_batch_id, "batch_size": normalized_batch_size,
        "analysis_revision": revision, "decision_actor": actor,
        "check_relation_id": str(issue.get("check_relation_id") or "").strip() or None,
        "fact_ids": _strings(issue.get("fact_ids")), "evidence_ids": _strings(issue.get("evidence_ids")),
        "identity_fingerprint": issue_identity_fingerprint(issue), "hide_from_results": hide_from_results,
        "decision_identity": decision_identity(payload, issue),
        "decision_origin": origin, "migration_id": migration_id,
        **({"source_issue_ids": [source["id"] for source in issue["common_source_details"]],
            "adopted_suggestion": issue.get("suggestion") if status in {"confirmed", "in_package"} else None}
           if issue.get("grouping_proof") else {}),
        "resolved_from_issue_id": resolved_from_issue_id,
        "updated_at": _now(),
    }


def _record_decision(state: Dict[str, Any], record: Dict[str, Any]) -> None:
    event = _append_decision_event(state, record)
    record["decision_revision"] = event["decision_revision"]
    state["issues"][record["key"]] = record


def _migrate_legacy_ignored_locked(state: Dict[str, Any], job_id: str) -> bool:
    """Import explicitly version-bound legacy IDs once; quarantine unbound IDs.

    The hash receipt and original bytes survive the rename. A crash after the
    workflow commit simply retries the rename, without appending decisions twice.
    """
    path = runtime.get_ignored_issues_path(runtime.UPLOAD_ROOT / job_id)
    if not path.is_file():
        return False
    source = path.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    migration_id = f"{job_id}::{digest}"
    archive_path = path.with_name(f"ignored_issues.migrated.{digest}.json")
    receipts = state.setdefault("legacy_ignore_migrations", {})
    if migration_id not in receipts:
        try:
            legacy = json.loads(source)
        except (ValueError, UnicodeDecodeError):
            legacy = None
        revision = str(legacy.get("analysis_revision") or "").strip() if isinstance(legacy, dict) else ""
        raw_ids = _strings(legacy.get("issue_ids")) if isinstance(legacy, dict) else []
        bound = None
        if revision:
            try:
                current = _load_job_payload_raw(job_id)
            except HTTPException:
                current = {}
            if str(current.get("analysis_revision") or "") == revision:
                bound = current
            else:
                for snapshot in (runtime.UPLOAD_ROOT / job_id / "analysis_versions").glob("*/status.json"):
                    candidate = runtime.read_json_file(snapshot, default={})
                    if isinstance(candidate, dict) and candidate.get("job_id") == job_id and candidate.get("analysis_revision") == revision:
                        bound = candidate
                        break
        outcomes = []
        for issue_id in raw_ids:
            issue = _find_issue(bound, issue_id, source_only=True) if isinstance(bound, dict) else None
            reason = None
            if not revision:
                reason = "analysis_identity_missing"
            elif bound is None:
                reason = "analysis_snapshot_unavailable"
            elif issue is None:
                reason = "issue_not_in_bound_analysis"
            elif (state.get("review_locks") or {}).get(job_id):
                reason = "review_completed_locked"
            elif any(event.get("job_id") == job_id and event.get("issue_id") == issue_id and event.get("analysis_revision") == revision for event in state.get("decision_events", [])):
                reason = "authoritative_decision_already_present"
            if reason:
                outcomes.append({"issue_id": issue_id, "status": "retained_for_audit", "reason": reason})
                continue
            record = _decision_record(bound, issue, status="no_issue", actor=None,
                                      note=legacy.get("note"), hide_from_results=True,
                                      origin="legacy_migration", migration_id=migration_id)
            _record_decision(state, record)
            outcomes.append({"issue_id": issue_id, "status": "imported"})
        receipts[migration_id] = {"job_id": job_id, "source_path": str(path), "archive_path": str(archive_path),
                                  "sha256": digest, "analysis_revision": revision or None,
                                  "source_payload": legacy, "migrated_at": _now(), "outcomes": outcomes}
        written = _write_state(state)
        state.update(written)
        _invalidate_job_summary_cache_workflow_only(job_id)
        _record_persistence_state("pending_retry", "legacy workflow migration requires mirror sync")
    if archive_path.exists():
        if archive_path.read_bytes() != source:
            raise HTTPException(status_code=409, detail={"error": "legacy_ignore_archive_conflict"})
        path.unlink()
    else:
        path.rename(archive_path)
    return True


def get_job_ignored_issue_ids(job_id: str, *, payload: Optional[Dict[str, Any]] = None) -> Set[str]:
    normalized = str(job_id or "").strip()
    with _state_lock():
        state = _read_state()
        _migrate_legacy_ignored_locked(state, normalized)
        if payload is None:
            try:
                payload = runtime.get_job_status_payload(normalized, apply_issue_filters=False)
            except HTTPException:
                return set()
        return {item["issue_id"] for item in project_job_issue_decisions(normalized, payload, _state=state)
                if item["status"] == "no_issue" and item["hide_from_results"]}


def set_job_ignored_issue_ids(
    job_id: str, issue_ids: Set[str], *, user: Optional[Dict[str, Any]] = None,
    note: Optional[str] = None, append: bool = False,
    expected_analysis_revision: Optional[str] = None,
) -> Dict[str, Any]:
    """Compatibility mutation with one authority, version binding and completion lock."""
    normalized = str(job_id or "").strip()
    requested = {str(item).strip() for item in issue_ids if str(item).strip()}
    with _state_lock():
        state = _read_state()
        _require_issue_mutable(state, normalized)
        payload = _load_job_payload_raw(normalized)
        if user is not None and not user_can_access_job(user, payload):
            raise HTTPException(status_code=403, detail="job access denied")
        _require_same_analysis(payload, expected_analysis_revision)
        _migrate_legacy_ignored_locked(state, normalized)
        if not isinstance(payload.get("review_report"), dict) and (
            str(payload.get("status") or "").strip().lower() in runtime.TERMINAL_ANALYSIS_STATUSES
        ):
            from src.schemas.review_report import build_review_report

            payload["review_report"] = build_review_report(payload)
        current = {item["issue_id"] for item in project_job_issue_decisions(normalized, payload, _state=state)
                   if item["status"] == "no_issue" and item["hide_from_results"]}
        projected = {item["issue_id"]: item for item in project_job_issue_decisions(normalized, payload, _state=state)} if payload.get("review_source_grouping") else {}
        # Validate the whole batch before the first write.
        resolved = {}
        for issue_id in current | requested:
            issue = _find_issue(payload, issue_id)
            if issue is None:
                raise HTTPException(status_code=404, detail="issue_id does not exist")
            resolved[issue_id] = issue
        canonical_requested = {str(resolved[issue_id]["id"]) for issue_id in requested}
        target = current | canonical_requested if append else canonical_requested
        resolved_by_id = {str(issue["id"]): issue for issue in resolved.values()}
        for issue_id in current ^ target:
            if resolved_by_id[issue_id].get("grouping_proof") and issue_id in projected:
                raise HTTPException(409, detail={"error": "issue_decision_conflict",
                    "message": "该共同发现已有决定，请在复核工作台刷新后处理。"})
        actor = str((user or {}).get("username") or (user or {}).get("user_id") or "").strip() or None
        for issue_id in sorted((target - current) | (current - target)):
            record = _decision_record(payload, resolved_by_id[issue_id], status="no_issue" if issue_id in target else "pending",
                                      actor=actor, note=note, hide_from_results=issue_id in target, origin="legacy_api")
            _record_decision(state, record)
        if target != current:
            _write_state(state)
            _record_persistence_state("pending_retry", "workflow decision requires mirror sync")
            _invalidate_job_summary_cache_workflow_only(normalized)
        return {"issue_ids": sorted(target), "authority": "workflow", "updated_at": _now()}


def add_ignored_issue_id(
    job_id: str, issue_id: str, *, user: Optional[Dict[str, Any]] = None, note: Optional[str] = None,
    expected_analysis_revision: Optional[str] = None,
) -> Dict[str, Any]:
    normalized_issue = str(issue_id or "").strip()
    if not str(job_id or "").strip() or not normalized_issue:
        raise HTTPException(status_code=400, detail="job_id and issue_id are required")
    return set_job_ignored_issue_ids(
        job_id, {normalized_issue}, user=user, note=note, append=True,
        expected_analysis_revision=expected_analysis_revision,
    )


def get_review_lock(job_id: str) -> Optional[Dict[str, Any]]:
    """该任务当前的复核编辑锁（没有则 ``None``）。"""
    normalized = str(job_id or "").strip()
    if not normalized:
        return None
    with _state_lock():
        state = _read_state()
    lock = state.get("review_locks", {}).get(normalized)
    return copy.deepcopy(lock) if isinstance(lock, dict) else None


def set_review_lock(
    job_id: str,
    *,
    slot_id: Optional[str],
    review_session_id: Optional[str],
    analysis_basis_token: Optional[str],
    completed_by: Optional[str],
    analysis_revision: Optional[str] = None,
) -> Dict[str, Any]:
    """复核完成时落下编辑锁：该任务的问题在重新开始复核前不可再改。

    锁与 issue 决定写在**同一份文件、同一把文件锁**下，因此"写决定"与"判锁"
    之间不存在窗口——这正是把它放在这里而不是放到复核库里的原因（§五十七）。
    """
    normalized = str(job_id or "").strip()
    if not normalized:
        return {}
    with _state_lock():
        state = _read_state()
        locks = dict(state.get("review_locks") or {})
        locks[normalized] = {
            "job_id": normalized,
            "slot_id": str(slot_id or "").strip() or None,
            "review_session_id": str(review_session_id or "").strip() or None,
            "analysis_basis_token": str(analysis_basis_token or "").strip() or None,
            "analysis_revision": str(analysis_revision or "").strip() or None,
            "completed_by": str(completed_by or "").strip() or None,
            "completed_at": _now(),
        }
        state["review_locks"] = locks
        return _write_state(state)


def clear_review_lock(job_id: str) -> Dict[str, Any]:
    """解除编辑锁（重新开始复核 / 复核失效 / 重新分析时调用）。

    幂等：没有锁时也照样写回一次状态（revision 递增），调用方不需要先判断。
    """
    normalized = str(job_id or "").strip()
    if not normalized:
        return {}
    with _state_lock():
        state = _read_state()
        locks = dict(state.get("review_locks") or {})
        locks.pop(normalized, None)
        state["review_locks"] = locks
        return _write_state(state)


def clear_review_lock_if_matches(
    job_id: str,
    *,
    review_session_id: Optional[str],
    analysis_basis_token: Optional[str],
) -> bool:
    """**比较后再清**：只有当前锁确实是这条会话留下的才删除。

    存在的唯一理由是"PostgreSQL 提交失败后的补偿"：复核完成的顺序是
    "事务内写下编辑锁 → 提交"。提交失败时数据库已经回滚（会话不是 completed），
    那条文件锁就成了孤儿，必须清掉；但**不能无条件按 job_id 清**——
    并发下另一个会话可能已经写下它自己的锁，无条件清会把别人的安全约束一起删掉。

    比较键取 ``(job_id, review_session_id, analysis_basis_token)``：
    session id 唯一标识"哪一次复核"，basis token 额外确认"是哪一代分析"。
    两者都不匹配（或文件里已是别的会话）时**不动它**，返回 ``False``。

    整个判断与删除在 ``_state_lock()`` 之内完成，因此与并发写锁互斥——
    放到锁外做"先读、再比、后删"会留下"读完之后被别人换掉"的窗口。

    返回是否真的删除了锁。
    """
    normalized = str(job_id or "").strip()
    if not normalized:
        return False
    expected_session = str(review_session_id or "").strip()
    expected_basis = str(analysis_basis_token or "").strip()
    with _state_lock():
        state = _read_state()
        locks = dict(state.get("review_locks") or {})
        current = locks.get(normalized)
        if not isinstance(current, dict):
            return False
        if expected_session and str(current.get("review_session_id") or "").strip() != expected_session:
            # 文件里已经是别的会话的锁：不删。删了就等于把"复核已完成、问题不可改"
            # 这条安全约束从后来那次复核身上摘掉。
            return False
        if expected_basis and str(current.get("analysis_basis_token") or "").strip() != expected_basis:
            return False
        locks.pop(normalized, None)
        state["review_locks"] = locks
        _write_state(state)
        return True


def _require_issue_mutable(state: Dict[str, Any], job_id: str) -> None:
    """复核已完成的任务：拒绝静默修改问题（§五十五/§五十六）。

    为什么推荐"锁定"而不是"自动失效"：``issue_workflow_store`` 是文件存储、
    Review Session 是 PostgreSQL，一次 issue 更新同时写 JSON + 失效 DB 记录
    无法构成真正的跨存储原子事务；半成功时"复核说完成、问题却变了"没人能解释。
    因此这里只做一件事：**先显式重新开始复核，再允许改问题**。

    409 而不是 403：有权限，但当前业务状态不允许（§一百零六）。
    """
    lock = (state.get("review_locks") or {}).get(job_id)
    if not isinstance(lock, dict):
        return
    raise HTTPException(
        status_code=409,
        detail={
            "error": "review_completed_locked",
            "message": "该材料的复核已完成，请先重新开始复核再修改问题",
            "review_session_id": lock.get("review_session_id"),
            "completed_by": lock.get("completed_by"),
            "completed_at": lock.get("completed_at"),
        },
    )


_FORBIDDEN_BATCH_IGNORE_SEVERITIES = frozenset({"critical", "high"})


def _normalized_severity_bucket(issue: Mapping[str, Any]) -> str:
    value = str(issue.get("severity") or "").strip().lower()
    if value in {"critical", "fatal"}:
        return "critical"
    if value in {"high", "error"}:
        return "high"
    if value in {"medium", "warn", "warning"}:
        return "medium"
    if value == "manual_review":
        return "manual_review"
    if value == "low":
        return "low"
    return "info"


def _invalidate_worklist_cache_best_effort(job_ids: Sequence[str]) -> None:
    try:
        from src.services.review_worklist_service import invalidate_worklist_summary_cache

        invalidate_worklist_summary_cache(job_ids)
    except Exception:
        logger.debug("Worklist cache invalidation skipped", exc_info=True)


def _invalidate_job_summary_cache_workflow_only(job_id: str) -> None:
    try:
        runtime.invalidate_job_summary_cache(job_id, invalidate_workflow_payload=False)
    except TypeError:
        runtime.invalidate_job_summary_cache(job_id)


def _require_same_analysis(payload: Mapping[str, Any], expected_revision: Optional[str]) -> None:
    # 决算两侧的原始 ID 可跨分析重用，旧兼容写入也必须比较页面所见代际。
    from src.services.review_source_grouping import GROUP_DIRECTORY

    result = payload.get("result") or {}
    job_id = payload.get("job_id")
    grouped_history = bool(job_id and (runtime.resolve_job_dir(job_id) / GROUP_DIRECTORY).is_dir())
    dual_final = payload.get("report_kind") == "final" and result.get("ai_findings") and result.get("rule_findings")
    if expected_revision is None and (grouped_history or dual_final or payload.get("review_source_grouping")):
        raise HTTPException(409, detail={"error": "analysis_identity_required",
            "message": "该问题需要随分析版本提交，请刷新材料后重试。"})
    if expected_revision is not None and str(payload.get("analysis_revision") or "") != expected_revision:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "analysis_basis_changed",
                "message": "分析结果已更新，请重新加载本份材料后处理问题。",
            },
        )


def _update_issue_local(
    user: Dict[str, Any],
    *,
    normalized_job_id: str,
    normalized_issue_id: str,
    normalized_status: str,
    note: Optional[str],
    reason_code: Optional[str],
    expected_analysis_revision: Optional[str] = None,
    expected_decision_revision: Optional[int] = None,
) -> Dict[str, Any]:
    with _state_lock():
        state = _read_state()
        _require_issue_mutable(state, normalized_job_id)
        payload, issue, resolved_from = _job_issue_and_alias(user, normalized_job_id, normalized_issue_id)
        _require_same_analysis(payload, expected_analysis_revision)
        _migrate_legacy_ignored_locked(state, normalized_job_id)
        if issue.get("grouping_proof"):
            current = next((item for item in project_job_issue_decisions(normalized_job_id, payload, _state=state)
                            if item["issue_id"] == issue["id"]), {})
            current_revision = int(current.get("decision_revision") or 0)
            seen_revision = expected_decision_revision if expected_decision_revision is not None else 0
            if seen_revision != current_revision:
                if (current.get("status") == normalized_status
                        and current.get("note") == (str(note or "").strip() or None)
                        and current.get("reason_code") == reason_code):
                    return state
                raise HTTPException(409, detail={"error": "issue_decision_conflict",
                    "message": "该问题的决定已变更，请刷新查看当前决定。",
                    "issue_id": issue["id"], "current_status": current.get("status"),
                    "current_decision_revision": current_revision})
        record = _decision_record(payload, issue, status=normalized_status,
                                  actor=str(user.get("username") or user.get("user_id") or user.get("id") or "").strip() or None,
                                  note=note, resolved_from_issue_id=resolved_from,
                                  reason_code=reason_code)
        _record_decision(state, record)
        next_state = _write_state(state)
        _invalidate_job_summary_cache_workflow_only(normalized_job_id)
        _invalidate_worklist_cache_best_effort([normalized_job_id])
        return next_state


async def update_issue(
    user: Dict[str, Any],
    *,
    job_id: str,
    issue_id: str,
    status: str,
    note: Optional[str],
    reason_code: Optional[str] = None,
    expected_analysis_revision: Optional[str] = None,
    expected_decision_revision: Optional[int] = None,
) -> Dict[str, Any]:
    normalized_job_id = str(job_id or "").strip()
    normalized_issue_id = str(issue_id or "").strip()
    normalized_status = str(status or "").strip()
    if not normalized_job_id or not normalized_issue_id:
        raise HTTPException(status_code=400, detail="job_id and issue_id are required")
    if normalized_status not in _VALID_STATUSES:
        raise HTTPException(status_code=400, detail="invalid workflow status")

    next_state = await run_in_threadpool(
        _update_issue_local,
        user,
        normalized_job_id=normalized_job_id,
        normalized_issue_id=normalized_issue_id,
        normalized_status=normalized_status,
        note=note,
        reason_code=reason_code,
        expected_analysis_revision=expected_analysis_revision,
        expected_decision_revision=expected_decision_revision,
    )
    await persist_workflow_state(next_state)
    return next_state


def _require_batch_rule_id(issue: Mapping[str, Any], job_id: str, issue_id: str) -> None:
    if not finding_rule_id(issue):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "batch_rule_id_required",
                "message": "缺少检查规则编号，请逐条对照原文核实。",
                "job_id": job_id,
                "issue_id": issue_id,
            },
        )


def _cross_job_batch_update_local(
    user: Dict[str, Any],
    *,
    deduped_requests: List[Dict[str, Any]],
    normalized_status: str,
    normalized_reason: Optional[str],
    normalized_note: Optional[str],
    actor: Optional[str],
    batch_id: str,
) -> Tuple[Dict[str, Any], int, List[str]]:
    validated: List[Tuple[Dict[str, Any], Dict[str, Any], Optional[str], Optional[Dict[str, Any]]]] = []
    affected_jobs: Set[str] = set()
    seen_canonical = set()
    migrated_jobs: Set[str] = set()
    projected_by_job: Dict[str, Dict[str, Dict[str, Any]]] = {}

    with _state_lock():
        state = _read_state()
        for entry in deduped_requests:
            job_id = entry["job_id"]
            issue_id = entry["issue_id"]
            expected_fp = entry["fingerprint"]
            expected_rev = entry.get("expected_decision_revision")
            payload, issue, resolved_from = _job_issue_and_alias(user, job_id, issue_id)
            _require_issue_mutable(state, job_id)
            _require_same_analysis(payload, entry.get("expected_analysis_revision"))
            if not str(payload.get("analysis_revision") or "").strip():
                raise HTTPException(
                    status_code=409,
                    detail={"error": "analysis_identity_required", "message": "当前分析未记录版本，不能批量判定"},
                )
            _require_batch_rule_id(issue, job_id, issue_id)
            sev_bucket = _normalized_severity_bucket(issue)
            if normalized_status == "no_issue" and sev_bucket in _FORBIDDEN_BATCH_IGNORE_SEVERITIES:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "batch_ignore_high_severity_forbidden",
                        "message": "严重或较重问题不允许批量判为误报，请逐条对照原文核实。",
                        "job_id": job_id,
                        "issue_id": issue_id,
                    },
                )
            canonical_key = (job_id, issue["id"])
            if canonical_key in seen_canonical:
                continue
            seen_canonical.add(canonical_key)
            actual_fp = issue_identity_fingerprint(issue)
            original = _find_issue(payload, issue_id, source_only=True) if resolved_from and issue.get("grouping_proof") else None
            if expected_fp and expected_fp != actual_fp and (not original or expected_fp != issue_identity_fingerprint(original)):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "issue_fingerprint_mismatch",
                        "message": "部分问题内容已更新，请刷新后重试。",
                        "job_id": job_id,
                        "issue_id": issue_id,
                    },
                )
            if job_id not in migrated_jobs:
                _migrate_legacy_ignored_locked(state, job_id)
                migrated_jobs.add(job_id)
            if job_id not in projected_by_job:
                projected_by_job[job_id] = {
                    str(item.get("issue_id") or ""): item
                    for item in project_job_issue_decisions(job_id, payload, _state=state)
                    if item.get("issue_id")
                }
            canonical_id = str(issue["id"])
            current_dec = projected_by_job[job_id].get(canonical_id)
            current_status = str((current_dec or {}).get("status") or "pending")
            raw_current_rev = (current_dec or {}).get("decision_revision")
            try:
                current_dec_rev = int(str(raw_current_rev)) if raw_current_rev is not None else 0
            except (TypeError, ValueError):
                current_dec_rev = 0
            # 已明确完结的问题（已确认/已忽略误报/已入包）严禁通过跨材料批量覆盖，即使版本碰巧一致
            if current_status in {"confirmed", "no_issue", "in_package"}:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "issue_already_decided",
                        "message": "部分问题已被其他人判定，请刷新待办列表后重试。",
                        "job_id": job_id,
                        "issue_id": canonical_id,
                        "current_status": current_status,
                        "current_decision_revision": current_dec_rev,
                    },
                )
            if expected_rev is not None:
                if current_dec_rev != expected_rev:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "issue_decision_conflict",
                            "message": "部分问题的判定状态已变更，请刷新后重试。",
                            "job_id": job_id,
                            "issue_id": canonical_id,
                            "current_status": current_status,
                            "current_decision_revision": current_dec_rev,
                        },
                    )
            elif current_status != "pending":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "issue_already_decided",
                        "message": "部分问题已被其他人判定，请刷新待办列表后重试。",
                        "job_id": job_id,
                        "issue_id": canonical_id,
                        "current_status": current_status,
                    },
                )
            validated.append((payload, issue, resolved_from, current_dec))
            affected_jobs.add(job_id)

        batch_items_snapshot: List[Dict[str, Any]] = []
        batch_size = len(validated)
        for payload, issue, resolved_from, current_dec in validated:
            job_id = str(payload["job_id"])
            canonical_id = str(issue["id"])
            prev = current_dec or {}
            batch_items_snapshot.append(
                {
                    "job_id": job_id,
                    "issue_id": canonical_id,
                    "analysis_revision": str(payload.get("analysis_revision") or ""),
                    "fingerprint": issue_identity_fingerprint(issue),
                    "identity_digest": (decision_identity(payload, issue) or {}).get("digest"),
                    "previous_status": str(prev.get("status") or "pending"),
                    "previous_note": prev.get("note"),
                    "previous_reason_code": prev.get("reason_code"),
                    "previous_batch_id": prev.get("batch_id"),
                    "previous_batch_size": prev.get("batch_size"),
                }
            )
            record = _decision_record(
                payload,
                issue,
                status=normalized_status,
                actor=actor,
                note=normalized_note,
                reason_code=normalized_reason,
                batch_id=batch_id,
                batch_size=batch_size,
                resolved_from_issue_id=resolved_from,
            )
            _record_decision(state, record)

        batch_records = dict(state.get("batch_records") or {})
        batch_records[batch_id] = {
            "batch_id": batch_id,
            "actor": actor,
            "status": normalized_status,
            "reason_code": normalized_reason,
            "note": normalized_note,
            "created_at": _now(),
            "items": batch_items_snapshot,
        }
        while len(batch_records) > 500:
            batch_records.pop(next(iter(batch_records)))
        state["batch_records"] = batch_records

        next_state = _write_state(state)
        for job_id in affected_jobs:
            _invalidate_job_summary_cache_workflow_only(job_id)
        sorted_affected = sorted(affected_jobs)
        _invalidate_worklist_cache_best_effort(sorted_affected)
    return next_state, len(validated), sorted_affected


async def cross_job_batch_update(
    user: Dict[str, Any],
    *,
    items: Any,
    status: str,
    reason_code: Optional[str] = None,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """跨材料批量判定同类问题（仅允许 confirmed / no_issue，严重与较重禁止批量忽略）。"""
    normalized_status = str(status or "").strip()
    if normalized_status not in {"confirmed", "no_issue"}:
        raise HTTPException(status_code=400, detail="cross_job_batch_update status must be confirmed or no_issue")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="items must be a non-empty list")
    if len(items) > 500:
        raise HTTPException(status_code=400, detail="too many batch items (max 500)")

    normalized_reason = str(reason_code or "").strip() or None
    normalized_note = str(note or "").strip() or None
    if normalized_status == "no_issue":
        if not normalized_reason:
            raise HTTPException(status_code=400, detail="reason_code is required when marking false positive")
        if normalized_reason == "other":
            detail_body = normalized_note or ""
            for prefix in ("忽略理由：其他", "其他", "说明："):
                if detail_body.startswith(prefix):
                    detail_body = detail_body[len(prefix):].lstrip("：:\n ")
            if not detail_body.strip():
                raise HTTPException(status_code=400, detail="note is required when reason_code is other")

    deduped_requests: List[Dict[str, Any]] = []
    seen_pairs: Set[Tuple[str, str]] = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="each batch item must be an object")
        job_id = str(raw.get("job_id") or "").strip()
        issue_id = str(raw.get("issue_id") or "").strip()
        fingerprint = str(raw.get("fingerprint") or raw.get("expected_fingerprint") or "").strip()
        expected_analysis_revision = raw.get("expected_analysis_revision")
        if expected_analysis_revision is not None and (
            not isinstance(expected_analysis_revision, str) or not expected_analysis_revision.strip()
        ):
            raise HTTPException(status_code=400, detail="expected_analysis_revision must be a non-empty string")
        raw_expected_rev = raw.get("expected_decision_revision")
        if raw_expected_rev is None and "decision_revision" in raw:
            raw_expected_rev = raw.get("decision_revision")
        expected_decision_revision: Optional[int] = None
        if raw_expected_rev is not None and str(raw_expected_rev).strip() != "":
            try:
                expected_decision_revision = int(str(raw_expected_rev).strip())
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="expected_decision_revision must be an integer")
            if expected_decision_revision < 0:
                raise HTTPException(status_code=400, detail="expected_decision_revision must be non-negative")
        if not job_id or not issue_id:
            raise HTTPException(status_code=400, detail="each batch item requires job_id and issue_id")
        pair = (job_id, issue_id)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        deduped_requests.append(
            {
                "job_id": job_id,
                "issue_id": issue_id,
                "fingerprint": fingerprint,
                "expected_decision_revision": expected_decision_revision,
                "expected_analysis_revision": expected_analysis_revision,
            }
        )

    if not deduped_requests:
        raise HTTPException(status_code=400, detail="items must be non-empty")

    actor = str(user.get("username") or user.get("user_id") or user.get("id") or "").strip() or None
    batch_id = f"batch-{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    next_state, updated_count, affected_jobs = await run_in_threadpool(
        _cross_job_batch_update_local,
        user,
        deduped_requests=deduped_requests,
        normalized_status=normalized_status,
        normalized_reason=normalized_reason,
        normalized_note=normalized_note,
        actor=actor,
        batch_id=batch_id,
    )

    await persist_workflow_state(next_state)
    return {
        "state": next_state,
        "batch_id": batch_id,
        "updated_count": updated_count,
        "affected_jobs": affected_jobs,
    }


def _undo_batch_local(
    user: Dict[str, Any],
    *,
    normalized_bid: str,
    actor: Optional[str],
) -> Tuple[Dict[str, Any], int, int, List[str]]:
    restored_count = 0
    skipped_count = 0
    affected_jobs: Set[str] = set()

    with _state_lock():
        state = _read_state()
        batch = (state.get("batch_records") or {}).get(normalized_bid)
        if not isinstance(batch, dict):
            raise HTTPException(status_code=404, detail="batch_id not found")
        batch_items = [item for item in (batch.get("items") or []) if isinstance(item, dict)]

        candidates: List[Tuple[Dict[str, Any], Dict[str, Any], Optional[str], Dict[str, Any]]] = []
        for entry in batch_items:
            job_id = str(entry.get("job_id") or "").strip()
            issue_id = str(entry.get("issue_id") or "").strip()
            if not job_id or not issue_id:
                continue
            key = _workflow_key(job_id, issue_id)
            current = state.get("issues", {}).get(key) or {}
            if str(current.get("batch_id") or "") != normalized_bid:
                skipped_count += 1
                continue
            try:
                payload, issue, resolved_from = _job_issue_and_alias(user, job_id, issue_id)
            except HTTPException as exc:
                if exc.status_code == 404:
                    skipped_count += 1
                    continue
                raise
            expected_rev = str(entry.get("analysis_revision") or current.get("analysis_revision") or "").strip()
            actual_rev = str(payload.get("analysis_revision") or "").strip()
            if expected_rev and actual_rev != expected_rev:
                skipped_count += 1
                continue
            expected_fp = str(entry.get("fingerprint") or current.get("identity_fingerprint") or "").strip()
            if expected_fp and issue_identity_fingerprint(issue) != expected_fp:
                skipped_count += 1
                continue
            expected_digest = str(entry.get("identity_digest") or "").strip()
            if not expected_digest and isinstance(current.get("decision_identity"), dict):
                expected_digest = str(current["decision_identity"].get("digest") or "").strip()
            if expected_digest:
                actual_digest = str((decision_identity(payload, issue) or {}).get("digest") or "").strip()
                if actual_digest != expected_digest:
                    skipped_count += 1
                    continue
            _require_issue_mutable(state, job_id)
            candidates.append((payload, issue, resolved_from, entry))
            affected_jobs.add(job_id)

        for payload, issue, resolved_from, entry in candidates:
            prev_status = str(entry.get("previous_status") or "pending")
            if prev_status not in _VALID_STATUSES:
                prev_status = "pending"
            record = _decision_record(
                payload,
                issue,
                status=prev_status,
                actor=actor,
                note=entry.get("previous_note"),
                reason_code=entry.get("previous_reason_code"),
                batch_id=entry.get("previous_batch_id"),
                batch_size=entry.get("previous_batch_size"),
                resolved_from_issue_id=resolved_from,
            )
            _record_decision(state, record)
            restored_count += 1

        next_state = _write_state(state)
        for job_id in affected_jobs:
            _invalidate_job_summary_cache_workflow_only(job_id)
        sorted_affected = sorted(affected_jobs)
        if sorted_affected:
            _invalidate_worklist_cache_best_effort(sorted_affected)
    return next_state, restored_count, skipped_count, sorted_affected


async def undo_batch(user: Dict[str, Any], *, batch_id: str) -> Dict[str, Any]:
    """按 batch_id 整批撤销，仅恢复当前仍保持该批标记的条目。"""
    normalized_bid = str(batch_id or "").strip()
    if not normalized_bid:
        raise HTTPException(status_code=400, detail="batch_id is required")

    actor = str(user.get("username") or user.get("user_id") or user.get("id") or "").strip() or None
    next_state, restored_count, skipped_count, affected_jobs = await run_in_threadpool(
        _undo_batch_local,
        user,
        normalized_bid=normalized_bid,
        actor=actor,
    )

    if restored_count > 0:
        await persist_workflow_state(next_state)
    return {
        "state": next_state,
        "batch_id": normalized_bid,
        "restored_count": restored_count,
        "skipped_count": skipped_count,
        "affected_jobs": affected_jobs,
    }


def get_rule_false_positive_stats(
    accessible_job_ids: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """按 rule_id 汇总人工判定统计（已判定数、判为误报数、误报率、主要理由）。"""
    with _state_lock():
        state = _read_state()
        issues = state.get("issues") or {}

    latest_by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for record in issues.values():
        if not isinstance(record, dict):
            continue
        job_id = str(record.get("job_id") or "").strip()
        issue_id = str(record.get("issue_id") or "").strip()
        if not job_id or not issue_id:
            continue
        if accessible_job_ids is not None and job_id not in accessible_job_ids:
            continue
        latest_by_pair[(job_id, issue_id)] = record

    grouped: Dict[str, Dict[str, Any]] = {}
    for record in latest_by_pair.values():
        status = str(record.get("status") or "").strip()
        if status not in {"confirmed", "no_issue", "in_package"}:
            continue
        rule_id = str(record.get("rule_id") or "").strip()
        if not rule_id:
            continue
        bucket = grouped.setdefault(
            rule_id,
            {
                "rule_id": rule_id,
                "total_decided": 0,
                "false_positive_count": 0,
                "confirmed_count": 0,
                "reason_counts": {},
            },
        )
        bucket["total_decided"] += 1
        if status == "no_issue":
            bucket["false_positive_count"] += 1
            reason_code = str(record.get("reason_code") or "other").strip() or "other"
            reason_counts = bucket["reason_counts"]
            reason_counts[reason_code] = int(reason_counts.get(reason_code, 0)) + 1
        else:
            bucket["confirmed_count"] += 1

    for bucket in grouped.values():
        total = bucket["total_decided"]
        fp = bucket["false_positive_count"]
        bucket["false_positive_rate"] = round(fp / total, 4) if total > 0 else 0.0
    return grouped


def _batch_update_issues_local(
    user: Dict[str, Any],
    *,
    normalized_job_id: str,
    normalized_ids: List[str],
    normalized_status: str,
    note: Optional[str],
    actor: Optional[str],
    expected_analysis_revision: Optional[str] = None,
) -> Dict[str, Any]:
    with _state_lock():
        state = _read_state()
        _require_issue_mutable(state, normalized_job_id)
        _migrate_legacy_ignored_locked(state, normalized_job_id)
        seen_canonical = set()
        for issue_id in normalized_ids:
            payload, issue, resolved_from = _job_issue_and_alias(user, normalized_job_id, issue_id)
            _require_same_analysis(payload, expected_analysis_revision)
            if issue["id"] in seen_canonical:
                continue
            seen_canonical.add(issue["id"])
            if issue.get("grouping_proof") and any(
                item["issue_id"] == issue["id"] for item in project_job_issue_decisions(normalized_job_id, payload, _state=state)
            ):
                raise HTTPException(409, detail={"error": "issue_decision_conflict", "message": "请刷新后逐条核对已有决定。"})
            _require_batch_rule_id(issue, normalized_job_id, issue_id)
            record = _decision_record(
                payload,
                issue,
                status=normalized_status,
                actor=actor,
                note=note,
                resolved_from_issue_id=resolved_from,
            )
            _record_decision(state, record)
        next_state = _write_state(state)
        _invalidate_job_summary_cache_workflow_only(normalized_job_id)
        _invalidate_worklist_cache_best_effort([normalized_job_id])
        return next_state


async def batch_update_issues(
    user: Dict[str, Any],
    *,
    job_id: str,
    issue_ids: Any,
    status: str,
    note: Optional[str] = None,
    expected_analysis_revision: Optional[str] = None,
) -> Dict[str, Any]:
    """Batch update decisions for multiple issues on one job under a single lock."""
    normalized_job_id = str(job_id or "").strip()
    normalized_ids = list(dict.fromkeys(_strings(issue_ids)))
    normalized_status = str(status or "").strip()
    if not normalized_job_id or not normalized_ids:
        raise HTTPException(status_code=400, detail="job_id and issue_ids are required")
    if normalized_status not in _VALID_STATUSES:
        raise HTTPException(status_code=400, detail="invalid workflow status")

    actor = str(user.get("username") or user.get("user_id") or user.get("id") or "").strip() or None
    next_state = await run_in_threadpool(
        _batch_update_issues_local,
        user,
        normalized_job_id=normalized_job_id,
        normalized_ids=normalized_ids,
        normalized_status=normalized_status,
        note=note,
        actor=actor,
        expected_analysis_revision=expected_analysis_revision,
    )
    await persist_workflow_state(next_state)
    return next_state


def _create_package_local(
    user: Dict[str, Any],
    *,
    name: Optional[str],
    normalized_job_ids: List[str],
    normalized_issue_keys: List[str],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    job_payloads: Dict[str, Dict[str, Any]] = {}
    for job_id in normalized_job_ids:
        payload = runtime.get_job_status_payload(job_id, apply_issue_filters=False)
        if not user_can_access_job(user, payload):
            raise HTTPException(status_code=403, detail="job access denied")
        job_payloads[job_id] = payload

    resolved_issues: List[tuple[str, Dict[str, Any], Dict[str, Any]]] = []
    for key in normalized_issue_keys:
        job_id, separator, issue_id = key.partition("::")
        if not separator or not job_id or not issue_id or job_id not in job_payloads:
            raise HTTPException(status_code=400, detail="issue_keys must belong to requested job_ids")
        issue = _find_issue(job_payloads[job_id], issue_id)
        if issue is None:
            raise HTTPException(status_code=404, detail=f"issue_id does not exist: {issue_id}")
        canonical_id = str(issue.get("id") or issue_id)
        resolved_issues.append((f"{job_id}::{canonical_id}", job_payloads[job_id], issue))

    org_contexts = {_organization_context(payload) for payload in job_payloads.values()}
    organization_id, organization_name = next(iter(org_contexts)) if len(org_contexts) == 1 else (None, None)
    now = _now()
    package_id = f"pkg-{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    with _state_lock():
        state = _read_state()
        # 组包同样会改写问题的处理状态（→ in_package），因此受同一把编辑锁约束：
        # 复核完成后还能把问题改成"已进整改包"，等于"复核完成后问题不会被静默
        # 修改"这条规则只挡住了两条路径中的一条。归档/导出的业务逻辑本身不动
        # （§一百零三），这里只是要求"先重新开始复核"。
        for job_id in normalized_job_ids:
            _require_issue_mutable(state, job_id)
        snapshots = {}
        for job_id in normalized_job_ids:
            current = runtime.get_job_status_payload(job_id, apply_issue_filters=False)
            if not current.get("analysis_revision") or current.get("analysis_revision") != job_payloads[job_id].get("analysis_revision"):
                raise HTTPException(status_code=409, detail={"error": "package_revision_changed"})
            job_payloads[job_id] = current
        for key, old_payload, old_issue in resolved_issues:
            job_id, _, issue_id = key.partition("::")
            current_issue = _find_issue(job_payloads[job_id], issue_id)
            record = state["issues"].get(key, {})
            decisions = dict(_decision_pairs(state, job_id))
            if current_issue is None or issue_identity_fingerprint(current_issue) != issue_identity_fingerprint(old_issue) or decisions.get(issue_id) != "confirmed" or record.get("identity_fingerprint") != issue_identity_fingerprint(current_issue):
                raise HTTPException(status_code=409, detail={"error": "package_requires_confirmed_findings", "message": "仅可打包当前分析中已确认的问题。"})
        from src.schemas.review_report import build_review_report

        for job_id, payload in job_payloads.items():
            frozen = copy.deepcopy(payload)
            frozen["human_decisions"] = project_job_issue_decisions(job_id, frozen, _state=state)
            frozen["review_report"] = build_review_report(frozen)
            snapshots[job_id] = {"payload": frozen, "sha256": _package_payload_sha(frozen)}
        for key, payload, issue in resolved_issues:
            job_id, _, issue_id = key.partition("::")
            org_id, org_name = _organization_context(payload)
            record = {
                "key": key,
                "job_id": job_id,
                "issue_id": issue_id,
                "status": "in_package",
                "title": str(issue.get("title") or issue.get("message") or "").strip() or None,
                "severity": str(issue.get("severity") or "").strip() or None,
                "page": _issue_page(issue),
                "organization_id": org_id,
                "organization_name": org_name,
                "note": state["issues"].get(key, {}).get("note"),
                "analysis_revision": str(payload.get("analysis_revision") or "").strip() or None,
                "decision_actor": str(user.get("username") or user.get("user_id") or user.get("id") or "").strip() or None,
                "check_relation_id": str(issue.get("check_relation_id") or "").strip() or None,
                "fact_ids": _strings(issue.get("fact_ids")),
                "evidence_ids": _strings(issue.get("evidence_ids")),
                "identity_fingerprint": issue_identity_fingerprint(issue),
                "decision_identity": decision_identity(payload, issue),
                "updated_at": now,
            }
            event = _append_decision_event(state, record)
            record["decision_revision"] = event["decision_revision"]
            state["issues"][key] = record
        record = {
            "id": package_id,
            "name": str(name or "").strip() or "Remediation package",
            "organization_id": organization_id,
            "organization_name": organization_name,
            "job_ids": normalized_job_ids,
            "issue_keys": [key for key, _, _ in resolved_issues],
            "requested_issue_keys": normalized_issue_keys,
            "report_snapshots": snapshots,
            "status": "ready",
            "created_at": now,
            "updated_at": now,
        }
        state["packages"] = [record, *state["packages"]]
        next_state = _write_state(state)
    return next_state, record


async def create_package(
    user: Dict[str, Any],
    *,
    name: Optional[str],
    job_ids: Any,
    issue_keys: Any,
) -> Dict[str, Any]:
    normalized_job_ids = _strings(job_ids)
    normalized_issue_keys = _strings(issue_keys)
    if not normalized_job_ids or not normalized_issue_keys:
        raise HTTPException(status_code=400, detail="job_ids and issue_keys are required")

    next_state, record = await run_in_threadpool(
        _create_package_local,
        user,
        name=name,
        normalized_job_ids=normalized_job_ids,
        normalized_issue_keys=normalized_issue_keys,
    )
    await persist_workflow_state(next_state)
    return {"state": next_state, "package": record}


def _issue_key_belongs_to_jobs(issue_key: Any, target_job_ids: Set[str]) -> bool:
    text = str(issue_key or "").strip()
    job_id, separator, _ = text.partition("::")
    return bool(separator and job_id in target_job_ids)


def purge_workflow_records_for_jobs(
    job_ids: Sequence[str],
    *,
    slot_ids: Sequence[str] = (),
) -> Dict[str, Any]:
    """Remove persisted issue workflow records, locks, and package refs for deleted jobs/slots."""
    target_jobs = {str(item or "").strip() for item in job_ids if str(item or "").strip()}
    target_slots = {str(item or "").strip() for item in slot_ids if str(item or "").strip()}
    if not target_jobs and not target_slots:
        return {
            "changed": False,
            "removed_issues": 0,
            "removed_events": 0,
            "removed_locks": 0,
            "updated_packages": 0,
            "removed_packages": 0,
            "state": None,
        }

    with _state_lock():
        if not _store_path().is_file():
            return {
                "changed": False,
                "removed_issues": 0,
                "removed_events": 0,
                "removed_locks": 0,
                "updated_packages": 0,
                "removed_packages": 0,
                "state": None,
            }

        state = _read_state()
        issues = state.get("issues") or {}
        next_issues = {
            key: record
            for key, record in issues.items()
            if str((record or {}).get("job_id") or "").strip() not in target_jobs
        }
        removed_issues = len(issues) - len(next_issues)

        events = state.get("decision_events") or []
        next_events = [
            event
            for event in events
            if str((event or {}).get("job_id") or "").strip() not in target_jobs
        ]
        removed_events = len(events) - len(next_events)

        locks = state.get("review_locks") or {}
        next_locks = {}
        for lock_job_id, lock in locks.items():
            lock_slot_id = str((lock or {}).get("slot_id") or "").strip()
            if lock_job_id in target_jobs or (lock_slot_id and lock_slot_id in target_slots):
                continue
            next_locks[lock_job_id] = lock
        removed_locks = len(locks) - len(next_locks)

        migrations = state.get("legacy_ignore_migrations") or {}
        next_migrations = {
            mig_job_id: value
            for mig_job_id, value in migrations.items()
            if str(mig_job_id or "").strip() not in target_jobs
        }
        removed_migrations = len(migrations) - len(next_migrations)

        next_packages = []
        updated_packages = 0
        removed_packages = 0
        for package in state.get("packages") or []:
            pkg_jobs = [jid for jid in (package.get("job_ids") or []) if str(jid or "").strip() not in target_jobs]
            pkg_keys = [k for k in (package.get("issue_keys") or []) if not _issue_key_belongs_to_jobs(k, target_jobs)]
            pkg_req_keys = [
                k for k in (package.get("requested_issue_keys") or []) if not _issue_key_belongs_to_jobs(k, target_jobs)
            ]
            snapshots = package.get("report_snapshots")
            next_snapshots = (
                {
                    jid: snap
                    for jid, snap in snapshots.items()
                    if str(jid or "").strip() not in target_jobs
                }
                if isinstance(snapshots, dict)
                else {}
            )
            changed_pkg = (
                len(pkg_jobs) != len(package.get("job_ids") or [])
                or len(pkg_keys) != len(package.get("issue_keys") or [])
                or (isinstance(snapshots, dict) and len(next_snapshots) != len(snapshots))
                or (
                    isinstance(package.get("requested_issue_keys"), list)
                    and len(pkg_req_keys) != len(package.get("requested_issue_keys") or [])
                )
            )
            if not pkg_jobs:
                removed_packages += 1
                continue
            if changed_pkg:
                updated_packages += 1
                updated_pkg = copy.deepcopy(package)
                updated_pkg["job_ids"] = pkg_jobs
                updated_pkg["issue_keys"] = pkg_keys
                if isinstance(updated_pkg.get("requested_issue_keys"), list):
                    updated_pkg["requested_issue_keys"] = pkg_req_keys
                updated_pkg["report_snapshots"] = next_snapshots
                updated_pkg["updated_at"] = _now()
                next_packages.append(updated_pkg)
            else:
                next_packages.append(package)

        changed = bool(
            removed_issues
            or removed_events
            or removed_locks
            or removed_migrations
            or updated_packages
            or removed_packages
        )
        next_state = state
        if changed:
            state["issues"] = next_issues
            state["decision_events"] = next_events
            state["review_locks"] = next_locks
            state["legacy_ignore_migrations"] = next_migrations
            state["packages"] = next_packages
            next_state = _write_state(state)

    return {
        "changed": changed,
        "removed_issues": removed_issues,
        "removed_events": removed_events,
        "removed_locks": removed_locks,
        "updated_packages": updated_packages,
        "removed_packages": removed_packages,
        "state": next_state,
    }


async def purge_and_persist_workflow_records_for_jobs(
    job_ids: Sequence[str],
    *,
    slot_ids: Sequence[str] = (),
) -> Dict[str, Any]:
    """Purge local workflow state for deleted jobs/slots and mirror changes to PostgreSQL."""
    result = await run_in_threadpool(
        purge_workflow_records_for_jobs,
        job_ids,
        slot_ids=slot_ids,
    )
    next_state = result.get("state")
    if result.get("changed") and isinstance(next_state, dict):
        await persist_workflow_state(next_state)
    return result
