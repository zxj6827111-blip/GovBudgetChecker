#!/usr/bin/env python3
"""预算任务统一定速入队：只把 ``uploaded`` 状态的预算任务送进分析队列。

为什么单独一步
--------------
上传接口在 ``enqueue=true`` 时会同步触发分析调度，队列忙时单份上传会被拖到
十几秒；批量导入 4000 份时这会把上传阶段变成整个流程的瓶颈。因此导入阶段
只登记（``enqueue=false``），本脚本再按“在途任务数上限”匀速入队：

- 在途 = ``queued + processing``；达到 ``--max-inflight`` 就等待；
- 每次提交 ``--submit-workers`` 个，避免瞬时打满；
- 默认只处理 ``uploaded``；``--retry-errors`` 额外重跑 ``pipeline_cancelled``。

用法::

    .venv/bin/python scripts/enqueue_budget_analysis.py --dry-run
    .venv/bin/python scripts/enqueue_budget_analysis.py --max-inflight 24
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _token() -> str:
    from src.services.user_store import UserStore

    store = UserStore()
    user = getattr(store, "_users", {}).get("admin")
    if user is None:
        raise SystemExit("users.json 中没有 admin 用户")
    return store._build_session_token_locked(user)


def _db():
    dsn = str(os.getenv("DATABASE_URL") or "").strip()
    if not dsn:
        raise SystemExit("DATABASE_URL 未设置")
    import asyncpg

    return asyncpg


async def _counts() -> dict:
    asyncpg = _db()
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        rows = await conn.fetch(
            "SELECT status, count(*) AS n FROM analysis_jobs "
            "WHERE summary_report_kind='budget' GROUP BY status"
        )
        return {row["status"]: int(row["n"]) for row in rows}
    finally:
        await conn.close()


async def _pending_uploaded(limit: int) -> list[dict]:
    asyncpg = _db()
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        rows = await conn.fetch(
            "SELECT job_uuid, filename FROM analysis_jobs "
            "WHERE summary_report_kind='budget' AND status='uploaded' "
            "ORDER BY created_at LIMIT $1",
            limit,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


async def _error_jobs(limit: int) -> list[dict]:
    asyncpg = _db()
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        rows = await conn.fetch(
            "SELECT job_uuid, filename FROM analysis_jobs "
            "WHERE summary_report_kind='budget' AND status='error' "
            "AND error_message LIKE 'pipeline_cancelled%' "
            "ORDER BY updated_at LIMIT $1",
            limit,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


def main() -> int:
    load_dotenv(ROOT / ".env")
    api_base = os.getenv("GOVBUDGET_API_BASE", "http://127.0.0.1:18743").rstrip("/")
    parser = argparse.ArgumentParser(description="预算任务定速入队")
    parser.add_argument("--max-inflight", type=int, default=24)
    parser.add_argument("--submit-workers", type=int, default=4)
    parser.add_argument("--retry-errors", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    parser.add_argument("--job-ids-file", default="",
                        help="只提交文件中列出的任务 ID（用于定向复跑）")
    args = parser.parse_args()

    headers = {
        "X-API-Key": str(os.getenv("GOVBUDGET_API_KEY") or ""),
        "X-Session-Token": _token(),
        "Content-Type": "application/json",
    }

    def _submit(row: dict) -> tuple[str, int, str]:
        try:
            resp = requests.post(
                f"{api_base}/api/analyze/{row['job_uuid']}",
                headers=headers,
                json={"mode": "dual", "use_local_rules": True},
                timeout=60,
            )
            return str(row["job_uuid"]), resp.status_code, resp.text[:200]
        except Exception as exc:  # noqa: BLE001
            return str(row["job_uuid"]), 0, f"{type(exc).__name__}: {exc}"

    submitted = failed = 0
    rounds = 0
    job_ids: list[str] = []
    submitted_ids: set[str] = set()
    if args.job_ids_file:
        job_ids = [
            line.strip() for line in Path(args.job_ids_file).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    while True:
        counts = asyncio.run(_counts())
        inflight = counts.get("queued", 0) + counts.get("processing", 0)
        uploaded = counts.get("uploaded", 0)
        errors = counts.get("error", 0)
        print(json.dumps({
            "round": rounds, "uploaded": uploaded, "queued": counts.get("queued", 0),
            "processing": counts.get("processing", 0), "done": counts.get("review_required", 0),
            "error": errors, "submitted": submitted, "failed": failed,
        }, ensure_ascii=False), flush=True)
        if args.dry_run:
            return 0
        if job_ids:
            remaining = [job_id for job_id in job_ids if job_id not in submitted_ids]
            if not remaining and inflight == 0:
                break
            capacity = max(0, args.max_inflight - inflight)
            if capacity <= 0:
                time.sleep(args.poll_seconds)
                rounds += 1
                continue
            batch = [{"job_uuid": job_id, "filename": ""} for job_id in remaining[: min(capacity, args.submit_workers * 2)]]
        else:
            if uploaded <= 0 and not (args.retry_errors and errors > 0):
                break
            capacity = max(0, args.max_inflight - inflight)
            if capacity <= 0:
                time.sleep(args.poll_seconds)
                rounds += 1
                continue
            batch = asyncio.run(_pending_uploaded(min(capacity, args.submit_workers * 2)))
            if not batch and args.retry_errors:
                batch = asyncio.run(_error_jobs(min(capacity, args.submit_workers * 2)))
        if not batch:
            time.sleep(args.poll_seconds)
            rounds += 1
            continue
        with ThreadPoolExecutor(max_workers=max(1, args.submit_workers)) as pool:
            futures = [pool.submit(_submit, row) for row in batch]
            for future in as_completed(futures):
                job_id, code, text = future.result()
                if job_ids:
                    submitted_ids.add(job_id)
                if 200 <= code < 300:
                    submitted += 1
                else:
                    failed += 1
                    print(json.dumps({"job_id": job_id, "status": code, "detail": text}, ensure_ascii=False), flush=True)
        rounds += 1
        time.sleep(0.2)

    print(json.dumps({"提交成功": submitted, "失败": failed}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
