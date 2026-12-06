"""WP-03：连接池耗尽专用异常、前台 503 与后台可重试状态。"""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from starlette.requests import Request

from api import runtime
from api.main import _handle_pool_exhausted, _schedule_pool_retry
from src.db.connection import DatabaseConnection, DatabasePoolExhaustedError


@pytest.mark.asyncio
async def test_acquire_raises_dedicated_pool_error(monkeypatch):
    class _SlowPool:
        def acquire(self):
            return asyncio.sleep(5)

    async def _fake_get_pool(_cls=None):
        return _SlowPool()

    monkeypatch.setattr(DatabaseConnection, "get_pool", classmethod(_fake_get_pool))
    monkeypatch.setenv("GOVBUDGET_POOL_ACQUIRE_TIMEOUT", "0.01")

    with pytest.raises(DatabasePoolExhaustedError):
        await DatabaseConnection.acquire()


@pytest.mark.asyncio
async def test_initialize_concurrent_creates_single_pool(monkeypatch):
    from src.db import connection as connection_module

    created = 0

    class _Conn:
        async def execute(self, *_args, **_kwargs):
            return None

    class _Acquire:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *_exc):
            return None

    class _Pool:
        def acquire(self):
            return _Acquire()

    async def _create_pool(_url, *, min_size, max_size, command_timeout):
        nonlocal created
        created += 1
        await asyncio.sleep(0.03)
        return _Pool()

    monkeypatch.setattr(connection_module.asyncpg, "create_pool", _create_pool)
    monkeypatch.setattr(connection_module.DatabaseConnection, "_pool", None)
    monkeypatch.setattr(connection_module.DatabaseConnection, "_init_lock", None)

    await asyncio.gather(
        *[
            connection_module.DatabaseConnection.initialize(
                "postgres://user:pass@localhost/db"
            )
            for _ in range(8)
        ]
    )

    assert created == 1


def test_pool_exhausted_handler_returns_503_with_retry_after():
    request = Request({"type": "http", "method": "GET", "path": "/api/jobs", "headers": []})

    response = asyncio.run(
        _handle_pool_exhausted(request, DatabasePoolExhaustedError("pool full"))
    )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "15"
    assert json.loads(response.body)["detail"] == "database_pool_exhausted"


def test_schedule_pool_retry_sets_queued_and_backoff(tmp_path):
    job_dir = tmp_path / "job-1"
    job_dir.mkdir()
    (job_dir / "status.json").write_text(
        json.dumps({"status": "processing", "fiscal_year": "2025"}),
        encoding="utf-8",
    )

    started = time.time()
    assert _schedule_pool_retry(job_dir, DatabasePoolExhaustedError("pool full"))

    payload = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
    assert payload["status"] == "queued"
    assert payload["fiscal_year"] == "2025"
    assert payload["pool_retry_count"] == 1
    assert payload["retry_not_before"] >= started + 29


def test_schedule_pool_retry_gives_up_after_three(tmp_path):
    job_dir = tmp_path / "job-2"
    job_dir.mkdir()
    (job_dir / "status.json").write_text(
        json.dumps({"status": "processing", "pool_retry_count": 3}),
        encoding="utf-8",
    )

    assert not _schedule_pool_retry(job_dir, DatabasePoolExhaustedError("pool full"))


def test_schedule_pool_retry_uses_upload_root_locks(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    job_dir = tmp_path / "job-3"
    job_dir.mkdir()
    (job_dir / "status.json").write_text("{}", encoding="utf-8")

    assert _schedule_pool_retry(job_dir, DatabasePoolExhaustedError("pool full"))
