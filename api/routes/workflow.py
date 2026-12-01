"""Authenticated remediation workflow endpoints."""

from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from api import runtime
from api.auth_utils import require_login
from src.services.audit_log import append_audit_event
from src.services import issue_workflow_store


router = APIRouter()
logger = logging.getLogger(__name__)

_SYNC_LOCK = threading.Lock()
_SYNC_PENDING: set[str] = set()
_SYNC_ACTIVE: set[str] = set()


@router.get("/api/workflow")
async def get_workflow(request: Request, job_id: str | None = Query(default=None, min_length=1)):
    _, _, user = require_login(request)
    return await run_in_threadpool(issue_workflow_store.get_visible_state, user, job_id=job_id)


def _sync_job_review_report(normalized_job_id: str) -> None:
    try:
        status_payload = runtime.get_job_status_payload(
            normalized_job_id,
            apply_issue_filters=False,
            include_review_report=False,
            enrich_pdf=False,
            copy_result=False,
        )
    except TypeError:
        status_payload = runtime.get_job_status_payload(normalized_job_id, apply_issue_filters=False)
    status_payload["human_decisions"] = issue_workflow_store.project_job_issue_decisions(
        normalized_job_id, status_payload
    )
    from src.schemas.review_report import build_review_report

    status_payload["review_report"] = build_review_report(status_payload)
    runtime.merge_job_status(
        runtime.UPLOAD_ROOT / normalized_job_id,
        {
            "human_decisions": status_payload["human_decisions"],
            "review_report": status_payload["review_report"],
        },
        expected_analysis_revision=str(status_payload.get("analysis_revision") or ""),
    )


def _run_coalesced_sync(job_id: str) -> None:
    while True:
        with _SYNC_LOCK:
            if job_id not in _SYNC_PENDING:
                _SYNC_ACTIVE.discard(job_id)
                return
            _SYNC_PENDING.discard(job_id)
        try:
            _sync_job_review_report(job_id)
        except Exception:
            logger.exception("Background review_report sync failed for job %s", job_id)


def _schedule_sync_job_review_report(background_tasks: BackgroundTasks, job_id: str) -> None:
    normalized = str(job_id or "").strip()
    if not normalized:
        return
    should_schedule = False
    with _SYNC_LOCK:
        _SYNC_PENDING.add(normalized)
        if normalized not in _SYNC_ACTIVE:
            _SYNC_ACTIVE.add(normalized)
            should_schedule = True
    if should_schedule:
        background_tasks.add_task(_run_coalesced_sync, normalized)


@router.post("/api/workflow")
async def mutate_workflow(request: Request, background_tasks: BackgroundTasks):
    _, _, user = require_login(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid JSON body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON object required")

    action = str(body.get("action") or "").strip()
    actor = str(user.get("username") or "")
    if action == "update_issue":
        expected_revision = body.get("expected_analysis_revision")
        if expected_revision is not None and (not isinstance(expected_revision, str) or not expected_revision.strip()):
            raise HTTPException(status_code=400, detail="expected_analysis_revision must be a non-empty string")
        expected_decision_revision = body.get("expected_decision_revision")
        if expected_decision_revision is not None and (
            type(expected_decision_revision) is not int or expected_decision_revision < 0
        ):
            raise HTTPException(400, detail="expected_decision_revision must be a non-negative integer")
        _state = await issue_workflow_store.update_issue(
            user,
            job_id=str(body.get("job_id") or ""),
            issue_id=str(body.get("issue_id") or ""),
            status=str(body.get("status") or ""),
            note=body.get("note") if isinstance(body.get("note"), str) else None,
            reason_code=body.get("reason_code") if isinstance(body.get("reason_code"), str) else None,
            expected_analysis_revision=expected_revision,
            expected_decision_revision=expected_decision_revision,
        )
        normalized_job_id = str(body.get("job_id") or "").strip()
        _schedule_sync_job_review_report(background_tasks, normalized_job_id)

        def _audit_and_visible():
            append_audit_event(
                action="workflow.issue.update",
                actor=actor,
                result="success",
                resource_type="issue_workflow",
                resource_id=f"{body.get('job_id') or ''}::{body.get('issue_id') or ''}",
                details={"status": body.get("status"), "reason_code": body.get("reason_code")},
            )
            return issue_workflow_store.get_visible_state(user, job_id=normalized_job_id)

        return await run_in_threadpool(_audit_and_visible)

    if action == "cross_job_batch_update":
        result = await issue_workflow_store.cross_job_batch_update(
            user,
            items=body.get("items"),
            status=str(body.get("status") or ""),
            reason_code=body.get("reason_code") if isinstance(body.get("reason_code"), str) else None,
            note=body.get("note") if isinstance(body.get("note"), str) else None,
        )
        for job_id in result["affected_jobs"]:
            _schedule_sync_job_review_report(background_tasks, job_id)

        def _audit_and_visible_batch():
            append_audit_event(
                action="workflow.issue.batch_cross_job",
                actor=actor,
                result="success",
                resource_type="issue_workflow_batch",
                resource_id=result["batch_id"],
                details={
                    "status": body.get("status"),
                    "reason_code": body.get("reason_code"),
                    "updated_count": result["updated_count"],
                    "affected_jobs": result["affected_jobs"],
                },
            )
            return issue_workflow_store.get_visible_state(user)

        visible = await run_in_threadpool(_audit_and_visible_batch)
        return {
            **visible,
            "batch_id": result["batch_id"],
            "updated_count": result["updated_count"],
            "affected_jobs": result["affected_jobs"],
        }

    if action == "undo_batch":
        result = await issue_workflow_store.undo_batch(
            user,
            batch_id=str(body.get("batch_id") or ""),
        )
        for job_id in result["affected_jobs"]:
            _schedule_sync_job_review_report(background_tasks, job_id)

        def _audit_and_visible_undo():
            append_audit_event(
                action="workflow.issue.undo_batch",
                actor=actor,
                result="success",
                resource_type="issue_workflow_batch",
                resource_id=result["batch_id"],
                details={
                    "restored_count": result["restored_count"],
                    "skipped_count": result["skipped_count"],
                    "affected_jobs": result["affected_jobs"],
                },
            )
            return issue_workflow_store.get_visible_state(user)

        visible = await run_in_threadpool(_audit_and_visible_undo)
        return {
            **visible,
            "batch_id": result["batch_id"],
            "restored_count": result["restored_count"],
            "skipped_count": result["skipped_count"],
            "affected_jobs": result["affected_jobs"],
        }

    if action == "batch_update_issues":
        normalized_job_id = str(body.get("job_id") or "").strip()
        issue_ids = body.get("issue_ids")
        expected_revision = body.get("expected_analysis_revision")
        if expected_revision is not None and (not isinstance(expected_revision, str) or not expected_revision.strip()):
            raise HTTPException(400, detail="expected_analysis_revision must be a non-empty string")
        _state = await issue_workflow_store.batch_update_issues(
            user,
            job_id=normalized_job_id,
            issue_ids=issue_ids,
            expected_analysis_revision=expected_revision,
            status=str(body.get("status") or ""),
            note=body.get("note") if isinstance(body.get("note"), str) else None,
        )
        _schedule_sync_job_review_report(background_tasks, normalized_job_id)

        def _audit_and_visible_single_batch():
            append_audit_event(
                action="workflow.issue.batch_update",
                actor=actor,
                result="success",
                resource_type="issue_workflow",
                resource_id=normalized_job_id,
                details={"status": body.get("status"), "count": len(issue_ids or []) if isinstance(issue_ids, list) else 0},
            )
            return issue_workflow_store.get_visible_state(user, job_id=normalized_job_id)

        return await run_in_threadpool(_audit_and_visible_single_batch)

    if action == "create_package":
        result = await issue_workflow_store.create_package(
            user,
            name=body.get("name") if isinstance(body.get("name"), str) else None,
            job_ids=body.get("job_ids"),
            issue_keys=body.get("issue_keys"),
        )
        await run_in_threadpool(
            append_audit_event,
            action="workflow.package.create",
            actor=actor,
            result="success",
            resource_type="remediation_package",
            resource_id=str(result["package"]["id"]),
            resource_name=str(result["package"]["name"]),
            details={"job_count": len(result["package"]["job_ids"]), "issue_count": len(result["package"]["issue_keys"])},
        )
        return result

    raise HTTPException(status_code=400, detail="unsupported action")
