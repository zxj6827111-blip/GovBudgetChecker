"""Queue runtime policy helpers.

This module centralizes environment-driven queue behavior so API server and
worker process can share one consistent policy.
"""

from __future__ import annotations

import logging
import os
import json
import time
from pathlib import Path
from typing import Tuple

logger = logging.getLogger(__name__)

_VALID_QUEUE_ROLES = {"all", "api", "worker"}


def env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def get_queue_role(default: str = "all") -> str:
    role = (os.getenv("JOB_QUEUE_ROLE") or default).strip().lower()
    if role not in _VALID_QUEUE_ROLES:
        logger.warning(
            "Invalid JOB_QUEUE_ROLE=%s, fallback to %s", role or "<empty>", default
        )
        return default
    return role


def queue_enabled(testing_mode: bool | None = None) -> bool:
    if testing_mode is None:
        testing_mode = env_flag("TESTING", False)
    return env_flag("JOB_QUEUE_ENABLED", not testing_mode)


def allow_inline_fallback() -> bool:
    return env_flag("JOB_QUEUE_INLINE_FALLBACK", env_flag("TESTING", False))


def queue_resume_on_start() -> bool:
    return env_flag("JOB_QUEUE_RESUME_ON_START", True)


def has_recent_worker_heartbeat(upload_root: Path) -> bool:
    """Return whether a worker sharing this upload root has reported recently."""
    heartbeat_dir = upload_root / ".worker-heartbeats"
    try:
        max_age = max(5.0, float(os.getenv("JOB_QUEUE_HEARTBEAT_MAX_AGE_SECONDS", "15")))
    except (TypeError, ValueError):
        max_age = 15.0

    now = time.time()
    try:
        candidates = heartbeat_dir.glob("*.json")
        for path in candidates:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                heartbeat_ts = float(payload.get("ts") or path.stat().st_mtime)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            if now - heartbeat_ts <= max_age:
                return True
    except OSError:
        return False
    return False


def should_start_local_queue(testing_mode: bool | None = None) -> bool:
    if not queue_enabled(testing_mode):
        return False
    return get_queue_role() in {"all", "worker"}


def should_enqueue_only() -> bool:
    if not queue_enabled():
        return False
    if get_queue_role() == "api":
        return True
    return not allow_inline_fallback()


def compute_queue_workers() -> Tuple[int, bool]:
    ai_sequential_mode = env_flag("AI_SEQUENTIAL_MODE", True)
    default_workers = 2
    if ai_sequential_mode:
        # AI_SEQUENTIAL_MODE 只串行大模型调用，不是"可以无限并发解析"。
        # 旧默认 max(10, min(32, cpu*2)) 在 18 核机上直接开 32 个 worker，
        # 一次批量重跑 20 个任务就打穿数据库连接池并触发看门狗连环强杀
        # （2026-11-18 事故）。默认收敛到 4–6：PDF 解析是子进程、CPU 密集，
        # 超过核数 1/3 的并发只会互相争抢；要更高吞吐请显式设
        # JOB_QUEUE_WORKERS（并相应调大 GOVBUDGET_POOL_MAX_SIZE）。
        cpu_count = os.cpu_count() or 4
        default_workers = max(4, min(6, cpu_count // 3))

    workers_raw = os.getenv("JOB_QUEUE_WORKERS")
    try:
        max_workers = int(workers_raw) if workers_raw is not None else default_workers
    except Exception:
        max_workers = default_workers
    max_workers = max(1, max_workers)

    return max_workers, ai_sequential_mode


DEFAULT_PG_MAX_CONNECTIONS = 100
DEFAULT_PG_RESERVED_CONNECTIONS = 10
DEFAULT_API_PROCESSES = 1
DEFAULT_WORKER_PROCESSES = 0


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid connection budget env; fallback to default",
            extra={"env_name": name, "default": default},
        )
        return default
    return max(minimum, value)


def compute_connection_budget(
    *,
    role: str,
    api_processes: int,
    worker_processes: int,
    pool_max_size: int,
    queue_workers: int,
    pg_max_connections: int,
    reserved_connections: int,
) -> dict:
    """按进程数 × 池上限 + 运维预留，计算是否落在数据库实配额度内。

    API 与 Worker 可能分别部署：无论当前进程承担哪种角色，只要对端进程数
    被显式配置，就必须计入总预算，否则 worker 侧会把 API 池当成 0。
    """
    api_pool_total = api_processes * pool_max_size if api_processes > 0 else 0
    worker_pool_total = (
        worker_processes * pool_max_size if worker_processes > 0 else 0
    )
    total = api_pool_total + worker_pool_total + reserved_connections
    headroom = pg_max_connections - total
    queue_headroom = pool_max_size - queue_workers
    return {
        "role": role,
        "api_processes": api_processes,
        "worker_processes": worker_processes,
        "pool_max_size": pool_max_size,
        "queue_workers": queue_workers,
        "api_pool_total": api_pool_total,
        "worker_pool_total": worker_pool_total,
        "reserved_connections": reserved_connections,
        "pg_max_connections": pg_max_connections,
        "total_connections": total,
        "headroom": headroom,
        "within_limit": headroom >= 0,
        "queue_headroom": queue_headroom,
        "queue_comfortable": pool_max_size >= (queue_workers * 2 + 6),
    }


def validate_connection_budget(role: str | None = None) -> dict:
    """启动期校验连接总预算；超限直接拒绝启动，池偏小只告警。"""
    from src.db.connection import resolve_pool_max_size

    resolved_role = role or get_queue_role()
    api_processes = _int_env(
        "GOVBUDGET_API_PROCESSES",
        DEFAULT_API_PROCESSES if resolved_role in {"api", "all"} else 0,
    )
    worker_processes = _int_env(
        "GOVBUDGET_WORKER_PROCESSES",
        1 if resolved_role in {"api", "worker"} else DEFAULT_WORKER_PROCESSES,
    )
    pool_max_size = resolve_pool_max_size()
    queue_workers, _ = compute_queue_workers()
    pg_max_connections = _int_env(
        "GOVBUDGET_PG_MAX_CONNECTIONS", DEFAULT_PG_MAX_CONNECTIONS, minimum=1
    )
    reserved_connections = _int_env(
        "GOVBUDGET_PG_RESERVED_CONNECTIONS", DEFAULT_PG_RESERVED_CONNECTIONS
    )
    budget = compute_connection_budget(
        role=resolved_role,
        api_processes=api_processes,
        worker_processes=worker_processes,
        pool_max_size=pool_max_size,
        queue_workers=queue_workers,
        pg_max_connections=pg_max_connections,
        reserved_connections=reserved_connections,
    )
    if not budget["within_limit"]:
        raise RuntimeError(
            "database connection budget exceeded: "
            f"{budget['total_connections']} > {pg_max_connections} "
            f"(role={resolved_role}, api={api_processes}x{pool_max_size}, "
            f"worker={worker_processes}x{pool_max_size}, "
            f"reserved={reserved_connections}). "
            "Lower GOVBUDGET_POOL_MAX_SIZE / process counts or raise PG max_connections."
        )
    if resolved_role in {"worker", "all"} and budget["queue_headroom"] < queue_workers:
        logger.warning(
            "Connection pool is smaller than queue workers; workers will contend",
            extra={"pool_max_size": pool_max_size, "queue_workers": queue_workers},
        )
    elif resolved_role in {"worker", "all"} and not budget["queue_comfortable"]:
        logger.warning(
            "Connection pool leaves little headroom for queue workers",
            extra={"pool_max_size": pool_max_size, "queue_workers": queue_workers},
        )
    logger.info(
        "Database connection budget computed",
        extra={
            "total_connections": budget["total_connections"],
            "pg_max_connections": pg_max_connections,
            "headroom": budget["headroom"],
            "role": resolved_role,
            "api_processes": api_processes,
            "worker_processes": worker_processes,
            "pool_max_size": pool_max_size,
            "reserved_connections": reserved_connections,
        },
    )
    return budget

