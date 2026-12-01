"""性能回归：减少详情读取时仍保持授权、决定指纹与 CAS 一致。"""
import hashlib
import json
from pathlib import Path

import pytest

from api import runtime
from api.routes import reviews
from src.services import issue_workflow_store as workflow


@pytest.fixture
def snapshot_state(monkeypatch):
    state = {"decision_events": []}
    monkeypatch.setattr(workflow, "_read_state", lambda: state)
    monkeypatch.setattr(workflow, "_migrate_legacy_ignored_locked", lambda *_: False)
    # 使用临时锁由 fixture 替换，避免测试碰真实上传目录。
    from contextlib import nullcontext
    monkeypatch.setattr(workflow, "_state_lock", nullcontext)
    return state


def test_no_decisions_snapshot_never_loads_pdf_or_detail(snapshot_state, monkeypatch):
    monkeypatch.setattr(runtime, "get_job_status_payload", lambda *_a, **_k: pytest.fail("unexpected detail read"))
    snapshot = workflow.get_job_problem_snapshot("job")
    expected = {"algorithm": workflow.PROBLEM_SNAPSHOT_ALGORITHM, "decisions": [], "ignored_issue_ids": []}
    token = hashlib.sha256(json.dumps(expected, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    assert snapshot == {"decisions": {}, "ignored_issue_ids": [], "token": token}


def test_snapshot_projects_detail_once_and_preserves_version_bound_hidden_decisions(snapshot_state, monkeypatch):
    issue = {"id": "issue", "title": "需复核", "severity": "high"}
    payload = {"job_id": "job", "analysis_revision": "2", "result": {"ai_findings": [issue], "rule_findings": []}}
    snapshot_state["decision_events"] = [{"job_id": "job", "issue_id": "issue", "status": "no_issue",
        "analysis_revision": "2", "identity_fingerprint": workflow.issue_identity_fingerprint(issue),
        "hide_from_results": True}]
    calls = []
    monkeypatch.setattr(runtime, "get_job_status_payload", lambda *_a, **_k: calls.append(1) or payload)
    first = workflow.get_job_problem_snapshot("job")
    assert len(calls) == 1
    assert first["decisions"] == {"issue": "no_issue"}
    assert first["ignored_issue_ids"] == ["issue"]
    assert first["token"] == workflow._problem_snapshot_token(snapshot_state, "job")
    # 同一 ID 换了分析代际不能继续继承“无问题”，也不能复用旧 CAS token。
    payload["analysis_revision"] = "3"
    changed = workflow.get_job_problem_snapshot("job")
    assert changed["decisions"] == {}
    assert changed["ignored_issue_ids"] == []
    assert changed["token"] != first["token"]


def test_review_authorization_uses_raw_owner_and_canonical_org_without_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    job = tmp_path / "job"
    job.mkdir()
    status = job / "status.json"
    status.write_text(json.dumps({"created_by": "owner", "organization_id": "old"}))
    monkeypatch.setattr(runtime, "_enrich_job_organization_context", lambda _id, payload: {**payload, "organization_id": "canonical"})
    monkeypatch.setattr(runtime, "get_job_status_payload", lambda *_a, **_k: pytest.fail("authorization loaded detail"))
    assert runtime.get_job_access_payload("job")["organization_id"] == "canonical"
    assert reviews._job_access_ok({"username": "owner"}, "job")
    assert not reviews._job_access_ok({"username": "other"}, "job")
    status.write_text("invalid json")
    assert not reviews._job_access_ok({"username": "admin", "is_admin": True}, "job")
    assert not reviews._job_access_ok({"username": "admin", "is_admin": True}, "missing")


@pytest.mark.asyncio
async def test_job_list_file_work_does_not_block_other_requests(tmp_path, monkeypatch):
    import asyncio
    import threading
    from api.routes import jobs

    released = threading.Event()
    monkeypatch.setattr(jobs, "require_login", lambda _: (None, "", {"is_admin": True}))
    monkeypatch.setattr(runtime, "iter_job_dirs", lambda: [tmp_path])
    monkeypatch.setattr(runtime, "collect_job_summary", lambda _: {"released_while_reading": released.wait(timeout=1)})
    task = asyncio.create_task(jobs.list_jobs(None, limit=None, offset=0))
    await asyncio.sleep(0.02)
    released.set()
    result = await task
    assert result[0]["released_while_reading"], "同步文件处理堵住了事件循环"


def test_cold_access_context_reuses_job_summary_without_reading_large_status(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "ORG_AVAILABLE", False)
    runtime._JOB_SUMMARY_CACHE.clear()
    runtime._JOB_ACCESS_FIELDS_CACHE.clear()

    job_dir = tmp_path / "job-cold"
    job_dir.mkdir()
    status_file = job_dir / "status.json"
    status_file.write_text(json.dumps({
        "job_id": "job-cold", "status": "done", "created_by": "owner-a",
        "organization_id": "org-1",
    }))
    runtime.collect_job_summary(job_dir)
    # 模拟进程刚重启：内存缓存已清空，但磁盘 job_summary.json 仍在。
    runtime._JOB_SUMMARY_CACHE.clear()
    runtime._JOB_ACCESS_FIELDS_CACHE.clear()

    reads = []
    original_read_text = type(tmp_path).read_text
    monkeypatch.setattr(
        type(tmp_path), "read_text",
        lambda self, *a, **k: reads.append(self.name) or original_read_text(self, *a, **k),
    )

    context = runtime.get_job_access_context("job-cold")
    assert context["created_by"] == "owner-a"
    assert context["organization_id"] == "org-1"
    assert "status.json" not in reads
    assert reads == [runtime.JOB_SUMMARY_FILENAME]

    # 一旦 status.json 变化，即使存在旧 summary 也必须重读 status.json 并在损坏时 fail-closed。
    status_file.write_text(json.dumps({"job_id": "job-cold", "created_by": "owner-b"}))
    assert runtime.get_job_access_context("job-cold")["created_by"] == "owner-b"
    assert "status.json" in reads

    status_file.write_text("not json")
    with pytest.raises(runtime.HTTPException):
        runtime.get_job_access_context("job-cold")


def test_job_cache_limit_prevents_thrashing_above_2048():
    assert runtime._JOB_SUMMARY_CACHE_MAX_SIZE >= 16384


def test_batch_workflow_snapshots_read_state_once(monkeypatch):
    read_calls = []
    state = {
        "decision_events": [
            {"job_id": "job-1", "issue_id": "i1", "status": "confirmed", "analysis_revision": "1"},
        ]
    }
    monkeypatch.setattr(workflow, "_read_state", lambda: read_calls.append(1) or state)
    monkeypatch.setattr(workflow, "_migrate_legacy_ignored_locked", lambda *_: False)
    monkeypatch.setattr(runtime, "get_job_status_payload", lambda *_a, **_k: {"job_id": "job-1", "analysis_revision": "1", "result": {"ai_findings": [{"id": "i1", "title": "t", "severity": "high"}], "rule_findings": []}})
    from contextlib import nullcontext
    monkeypatch.setattr(workflow, "_state_lock", nullcontext)

    snapshots = workflow.get_jobs_problem_snapshots(["job-1", "job-2", "job-3"])
    assert len(read_calls) == 1
    assert snapshots["job-1"]["decisions"] == {"i1": "confirmed"}
    assert snapshots["job-2"]["decisions"] == {}
    assert snapshots["job-3"]["decisions"] == {}


def test_job_cache_thread_safety_under_concurrent_reads(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(runtime, "ORG_AVAILABLE", False)
    runtime._JOB_SUMMARY_CACHE.clear()
    runtime._JOB_ACCESS_FIELDS_CACHE.clear()

    job_ids = []
    for i in range(40):
        jid = f"job-{i:02d}"
        job_ids.append(jid)
        d = tmp_path / jid
        d.mkdir()
        (d / "status.json").write_text(json.dumps({"job_id": jid, "status": "done", "created_by": f"u{i}"}))

    def worker(iteration: int) -> None:
        jid = job_ids[iteration % len(job_ids)]
        if iteration % 3 == 0:
            runtime.collect_job_summary(tmp_path / jid)
        else:
            ctx = runtime.get_job_access_context(jid)
            assert ctx["job_id"] == jid

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(400)))


@pytest.mark.asyncio
async def test_org_batch_read_and_workflow_update_do_not_deadlock_or_block_event_loop(
    tmp_path, monkeypatch
):
    import asyncio
    import time
    from concurrent.futures import ThreadPoolExecutor

    from src.schemas.organization import Organization, OrganizationLevel
    from src.services import org_storage

    org_dir = tmp_path / "org_data"
    org_dir.mkdir()
    monkeypatch.setattr(org_storage, "DATA_DIR", org_dir)
    monkeypatch.setattr(org_storage, "ORG_FILE", org_dir / "organizations.json")
    monkeypatch.setattr(org_storage, "LINKS_FILE", org_dir / "job_org_links.json")
    storage = org_storage.OrganizationStorage()
    storage.add(Organization(id="dept-1", name="Test Dept", level=OrganizationLevel.DEPARTMENT))
    storage.link_job("job-toggle", "dept-1")
    monkeypatch.setattr(org_storage, "_storage_instance", storage)
    monkeypatch.setattr(runtime, "ORG_AVAILABLE", True)

    uploads_root = tmp_path / "uploads"
    uploads_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", uploads_root)
    runtime._JOB_SUMMARY_CACHE.clear()
    runtime._JOB_ACCESS_FIELDS_CACHE.clear()
    runtime._WORKFLOW_PAYLOAD_CACHE.clear()

    async def _noop_mirror(_state):
        return True

    monkeypatch.setattr(workflow, "persist_workflow_state", _noop_mirror)

    issue = {
        "id": "V33-113-5",
        "rule_id": "V33-113",
        "title": "Test finding",
        "severity": "medium",
        "message": "Mismatch found",
        "evidence_status": "complete",
    }
    for jid in ("job-toggle", "job-other-1", "job-other-2"):
        job_dir = uploads_root / jid
        job_dir.mkdir()
        (job_dir / "status.json").write_text(
            json.dumps(
                {
                    "job_id": jid,
                    "status": "done",
                    "analysis_revision": "rev-1",
                    "created_by": "tester",
                    "organization_id": "dept-1",
                    "result": {
                        "ai_findings": [issue],
                        "rule_findings": [],
                        "issues": [issue],
                    },
                }
            ),
            encoding="utf-8",
        )

    admin_user = {"username": "admin", "is_admin": True}
    await workflow.update_issue(
        admin_user,
        job_id="job-toggle",
        issue_id="V33-113-5",
        status="no_issue",
        note="忽略理由：其他\n测试忽略",
        reason_code="other",
    )

    loop = asyncio.get_running_loop()
    stop_flag = False
    max_loop_lag = 0.0

    async def _probe_event_loop() -> None:
        nonlocal max_loop_lag
        while not stop_flag:
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            lag = time.perf_counter() - started - 0.01
            if lag > max_loop_lag:
                max_loop_lag = lag

    def _run_batch_list_reads() -> None:
        for _ in range(30):
            with runtime.org_batch_read():
                for jid in ("job-toggle", "job-other-1", "job-other-2"):
                    runtime.invalidate_job_summary_cache(jid, invalidate_workflow_payload=False)
                    runtime.collect_job_summary(uploads_root / jid)

    def _run_snapshot_and_visible_reads() -> None:
        for _ in range(30):
            workflow.get_job_problem_snapshot("job-toggle")
            workflow.get_visible_state(admin_user, job_id="job-toggle")

    async def _toggle_decisions() -> None:
        for idx in range(20):
            target_status = "confirmed" if idx % 2 == 0 else "no_issue"
            await workflow.update_issue(
                admin_user,
                job_id="job-toggle",
                issue_id="V33-113-5",
                status=target_status,
                note="confirm" if target_status == "confirmed" else "ignore",
                reason_code=None if target_status == "confirmed" else "other",
            )

    probe_task = asyncio.create_task(_probe_event_loop())
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list_future = loop.run_in_executor(pool, _run_batch_list_reads)
            snap_future = loop.run_in_executor(pool, _run_snapshot_and_visible_reads)
            await asyncio.wait_for(
                asyncio.gather(list_future, snap_future, _toggle_decisions()),
                timeout=10.0,
            )
    finally:
        stop_flag = True
        await probe_task

    assert max_loop_lag < 0.2, f"事件循环出现明显阻塞: {max_loop_lag:.3f}s"


@pytest.mark.asyncio
async def test_workflow_only_invalidation_keeps_raw_payload_cache(tmp_path, monkeypatch):
    uploads_root = tmp_path / "uploads"
    uploads_root.mkdir()
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", uploads_root)
    monkeypatch.setattr(runtime, "ORG_AVAILABLE", False)
    runtime._JOB_SUMMARY_CACHE.clear()
    runtime._JOB_ACCESS_FIELDS_CACHE.clear()
    runtime._WORKFLOW_PAYLOAD_CACHE.clear()

    async def _noop_mirror(_state):
        return True

    monkeypatch.setattr(workflow, "persist_workflow_state", _noop_mirror)

    job_dir = uploads_root / "job-cache"
    job_dir.mkdir()
    status_file = job_dir / "status.json"
    issue = {
        "id": "R-1",
        "rule_id": "R-1",
        "title": "Cache finding",
        "severity": "high",
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    status_file.write_text(
        json.dumps(
            {
                "job_id": "job-cache",
                "status": "done",
                "analysis_revision": "rev-cache",
                "created_by": "tester",
                "result": {"ai_findings": [issue], "rule_findings": [], "issues": [issue]},
            }
        ),
        encoding="utf-8",
    )

    runtime.get_job_status_payload(
        "job-cache",
        apply_issue_filters=False,
        include_review_report=False,
        enrich_pdf=False,
        copy_result=False,
    )
    assert "job-cache" in runtime._WORKFLOW_PAYLOAD_CACHE

    summary_before = runtime.collect_job_summary(job_dir)
    assert summary_before["issue_total"] == 1
    assert summary_before["review_issue_total"] == 1
    assert "job-cache" in runtime._JOB_SUMMARY_CACHE

    admin_user = {"username": "admin", "is_admin": True}
    await workflow.update_issue(
        admin_user,
        job_id="job-cache",
        issue_id="R-1",
        status="no_issue",
        note="忽略理由：其他\n误报",
        reason_code="other",
    )

    # 仅更新工作流决定时，摘要缓存必须失效，而未过滤的原始 _WORKFLOW_PAYLOAD_CACHE 应保留命中。
    assert "job-cache" not in runtime._JOB_SUMMARY_CACHE
    assert "job-cache" in runtime._WORKFLOW_PAYLOAD_CACHE

    reads = []
    original_read_text = type(tmp_path).read_text
    monkeypatch.setattr(
        type(tmp_path),
        "read_text",
        lambda self, *a, **k: reads.append(self.name) or original_read_text(self, *a, **k),
    )
    cached_payload = runtime.get_job_status_payload(
        "job-cache",
        apply_issue_filters=False,
        include_review_report=False,
        enrich_pdf=False,
        copy_result=False,
    )
    assert cached_payload["job_id"] == "job-cache"
    assert "status.json" not in reads

    # 兼容旧忽略 API（hide_from_results=True）同样应在保留 _WORKFLOW_PAYLOAD_CACHE 的同时刷新摘要计数。
    workflow.set_job_ignored_issue_ids("job-cache", {"R-1"}, user=admin_user, note="ignore")
    assert "job-cache" in runtime._WORKFLOW_PAYLOAD_CACHE
    summary_after = runtime.collect_job_summary(job_dir)
    assert summary_after["issue_total"] == 0
    assert summary_after["review_issue_total"] == 0


def test_workflow_cache_avoids_stale_write_on_concurrent_update_and_refreshes_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-D + P2-C] 并发更新 status.json 不得把旧内容写入新签名缓存；单独更新 check_progress.json 应立即生效。"""
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    runtime._WORKFLOW_PAYLOAD_CACHE.clear()

    job_id = "job-cache-race"
    job_dir = tmp_path / job_id
    job_dir.mkdir()
    status_file = job_dir / "status.json"
    progress_file = job_dir / "check_progress.json"

    status_file.write_text(
        json.dumps({"job_id": job_id, "status": "done", "analysis_revision": "rev-1", "result": {}}),
        encoding="utf-8",
    )
    progress_file.write_text(
        json.dumps({"local": {"state": "running", "percent": 10}}),
        encoding="utf-8",
    )

    # 1. [P2-C] 初次读取拿到 10%，仅更新 check_progress.json 到 70% 后，命中快缓存仍应返回 70% 且不重读 status.json
    first = runtime.get_job_status_payload(
        job_id,
        apply_issue_filters=False,
        include_review_report=False,
        enrich_pdf=False,
        copy_result=False,
    )
    assert first["check_progress"]["local"]["percent"] == 10

    progress_file.write_text(
        json.dumps({"local": {"state": "running", "percent": 70}}),
        encoding="utf-8",
    )
    reads: list[str] = []
    orig_read_text = type(tmp_path).read_text

    def _recording_read_text(self, *a, **k):
        reads.append(self.name)
        return orig_read_text(self, *a, **k)

    monkeypatch.setattr(type(tmp_path), "read_text", _recording_read_text)
    second = runtime.get_job_status_payload(
        job_id,
        apply_issue_filters=False,
        include_review_report=False,
        enrich_pdf=False,
        copy_result=False,
    )
    assert second["check_progress"]["local"]["percent"] == 70
    assert "status.json" not in reads

    # 2. [P1-D] 在读取 status.json 之后、写入缓存之前并发发布 rev-2（故意改大 size 确保持续变化的签名），下一次读取必须看到 rev-2
    runtime._WORKFLOW_PAYLOAD_CACHE.clear()
    injected = {"done": False}
    orig_read_progress = __import__("src.services.check_progress", fromlist=["read_progress"]).read_progress

    def _race_during_read(d: Path) -> dict:
        if d == job_dir and not injected["done"]:
            injected["done"] = True
            status_file.write_text(
                json.dumps(
                    {
                        "job_id": job_id,
                        "status": "done",
                        "analysis_revision": "rev-2-newer-and-longer",
                        "result": {"extra": "updated"},
                    }
                ),
                encoding="utf-8",
            )
        return orig_read_progress(d)

    import src.services.check_progress as cp_mod
    monkeypatch.setattr(cp_mod, "read_progress", _race_during_read)

    stale_view = runtime.get_job_status_payload(
        job_id,
        apply_issue_filters=False,
        include_review_report=False,
        enrich_pdf=False,
        copy_result=False,
    )
    assert stale_view["analysis_revision"] == "rev-1"

    fresh_view = runtime.get_job_status_payload(
        job_id,
        apply_issue_filters=False,
        include_review_report=False,
        enrich_pdf=False,
        copy_result=False,
    )
    assert fresh_view["analysis_revision"] == "rev-2-newer-and-longer"
