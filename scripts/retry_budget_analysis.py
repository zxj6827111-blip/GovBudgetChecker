#!/usr/bin/env python3
"""重跑预算分析任务：只处理预算口径下 pipeline_cancelled / 解析失败的任务。

批量导入期间后端重启会把在跑的任务标记为 ``pipeline_cancelled``；原件和
槽位都已登记，只需要重新入队，不需要重新上传。脚本按数据库状态筛选预算任务，
逐条调用 ``/api/analyze/{job_id}``，默认最多 2 并发，避免再次把后端压垮。

用法::

    .venv/bin/python scripts/retry_budget_analysis.py --dry-run
    .venv/bin/python scripts/retry_budget_analysis.py --limit 50
    .venv/bin/python scripts/retry_budget_analysis.py            # 全部错误任务
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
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


def _fetch_errors(kinds: list[str]) -> list[dict]:
    dsn = str(os.getenv("DATABASE_URL") or "").strip()
    if not dsn:
        raise SystemExit("DATABASE_URL 未设置")
    import asyncpg

    async def _run() -> list[dict]:
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch(
                """
                SELECT job_uuid, filename, status, error_message, updated_at
                FROM analysis_jobs
                WHERE summary_report_kind = 'budget'
                  AND status = 'error'
                  AND (error_message = ANY($1::text[]) OR error_message LIKE 'pipeline_cancelled%')
                ORDER BY updated_at
                """,
                kinds,
            )
            return [dict(row) for row in rows]
        finally:
            await conn.close()

    return asyncio.run(_run())


def main() -> int:
    load_dotenv(ROOT / ".env")
    api_base = os.getenv("GOVBUDGET_API_BASE", "http://127.0.0.1:18743").rstrip("/")
    parser = argparse.ArgumentParser(description="重跑预算分析错误任务")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--error",
        action="append",
        default=None,
        help="额外匹配的 error_message，可重复；默认只处理 pipeline_cancelled 与已知解析故障",
    )
    args = parser.parse_args()

    kinds = args.error or [
        "pipeline_cancelled",
        "trusted_analysis_requires_source_bound_parse_artifact: pending_retry",
    ]
    rows = _fetch_errors(kinds)
    if args.limit:
        rows = rows[: args.limit]
    print(json.dumps({"待重跑": len(rows), "错误类型": kinds, "dry_run": args.dry_run}, ensure_ascii=False))
    if args.dry_run or not rows:
        for row in rows[:20]:
            print(row["job_uuid"], row["filename"], row["error_message"])
        return 0

    headers = {
        "X-API-Key": str(os.getenv("GOVBUDGET_API_KEY") or ""),
        "X-Session-Token": _token(),
        "Content-Type": "application/json",
    }

    def _retry(row: dict) -> tuple[str, int, str]:
        job_id = str(row["job_uuid"])
        try:
            resp = requests.post(
                f"{api_base}/api/analyze/{job_id}",
                headers=headers,
                json={"mode": "dual", "use_local_rules": True},
                timeout=120,
            )
            return job_id, resp.status_code, resp.text[:200]
        except Exception as exc:  # noqa: BLE001
            return job_id, 0, f"{type(exc).__name__}: {exc}"

    ok = failed = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(_retry, row) for row in rows]
        for index, future in enumerate(as_completed(futures), 1):
            job_id, code, text = future.result()
            if 200 <= code < 300:
                ok += 1
            else:
                failed += 1
                print(json.dumps({"job_id": job_id, "status": code, "detail": text}, ensure_ascii=False))
            if index % 10 == 0 or index == len(rows):
                print(f"[retry] {index}/{len(rows)} ok={ok} failed={failed}")
    print(json.dumps({"重跑提交成功": ok, "失败": failed}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
