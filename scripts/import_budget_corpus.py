#!/usr/bin/env python3
"""预算材料批量导入：预检归属 → 上传 → 入队分析（可断点续跑）。

背景
----
决算材料已经按“原件 → 预检 → 归属核对 → 上传 → 本地规则分析”的链路导入。
本脚本把同一套链路用于预算材料，材料根目录固定为
``~/Desktop/预决算信息收集``，默认覆盖：

- ``预算上海市``（2022–2026，市级部门/单位预算）
- ``普陀区/预算``（2022–2026，区级部门/单位预算）

纪律
----
1. 归属只认预检的 ``binding_decision == bound``；识别不到就记 ``pending_org``，
   不按文件名猜组织，避免把单位预算挂到同名部门。
2. 按原件 SHA256 与库内版本去重，重复文件不重复上传。
3. 每个文件的结论即时追加到 ``checkpoint.jsonl``，中断后重跑自动跳过已完成项。
4. 上传即入队（``enqueue=true``），与现有决算导入保持一致的分析口径。

用法
----
    .venv/bin/python scripts/import_budget_corpus.py --dry-run --limit 20
    .venv/bin/python scripts/import_budget_corpus.py --limit 200
    .venv/bin/python scripts/import_budget_corpus.py            # 全量，可反复续跑

产物（默认 ``outputs/budget_import_<日期>/``）
------------------------------------------------
- ``checkpoint.jsonl``：逐文件状态，续跑依据
- ``preflight.jsonl``：预检明细（含封面主体、候选、绑定决定）
- ``budget_import_result.csv``：给人看的汇总表
- ``pending_org.csv``：归属未决、尚未上传的文件
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _default_material_root() -> Path:
    """.env 加载后再解析；模块导入时求值会漏掉 GOVBUDGET_MATERIAL_ROOT。"""
    return Path(
        os.getenv("GOVBUDGET_MATERIAL_ROOT")
        or (Path.home() / "Desktop" / "预决算信息收集")
    )


CORPORA: List[Tuple[str, str]] = [
    ("上海预算", "预算上海市"),
    ("普陀预算", "普陀区/预算"),
]
_SESSION_TOKEN_CACHE: Optional[str] = None


def _api_base() -> str:
    return os.getenv("GOVBUDGET_API_BASE", "http://127.0.0.1:18743").rstrip("/")


def _now_tag() -> str:
    return datetime.now().strftime("%Y%m%d")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_env() -> None:
    load_dotenv(ROOT / ".env")


def _session_token() -> str:
    """本地管理员会话：与后端共用 USER_SESSION_SECRET，仅在当前进程内存签发复用。"""
    global _SESSION_TOKEN_CACHE
    from src.services.user_store import UserStore

    store = UserStore()
    if _SESSION_TOKEN_CACHE and store.get_user_by_token(_SESSION_TOKEN_CACHE):
        return _SESSION_TOKEN_CACHE
    user = getattr(store, "_users", {}).get("admin")
    if user is None:
        raise SystemExit("users.json 中没有 admin 用户，无法签发导入会话")
    _SESSION_TOKEN_CACHE = store._build_session_token_locked(user)
    return _SESSION_TOKEN_CACHE


def _api_key() -> str:
    key = str(os.getenv("GOVBUDGET_API_KEY") or "").strip()
    if not key:
        raise SystemExit("GOVBUDGET_API_KEY 未设置")
    return key


@dataclass
class FileTask:
    corpus: str
    path: Path
    year: str
    sha: str
    rel_path: str
    size: int


@dataclass
class Checkpoint:
    path: Path
    lock: threading.Lock = field(default_factory=threading.Lock)

    def load(self) -> Dict[str, Dict[str, Any]]:
        done: Dict[str, Dict[str, Any]] = {}
        if not self.path.exists():
            return done
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sha = str(item.get("sha") or "")
                if sha:
                    done[sha] = item
        return done

    def append(self, item: Dict[str, Any]) -> None:
        with self.lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")


def _iter_pdfs(root: Path, corpus_rel: str, years: Iterable[str]) -> Iterable[Tuple[str, Path, str]]:
    corpus_dir = root / corpus_rel
    if not corpus_dir.is_dir():
        return
    year_set = set(years)
    for path in sorted(corpus_dir.rglob("*.pdf")):
        rel = path.relative_to(root)
        parts = rel.parts
        year = next((p for p in parts if p.isdigit() and len(p) == 4), "")
        if year_set and year not in year_set:
            continue
        yield corpus_rel, path, year


def _db_existing_hashes() -> set[str]:
    """读取库内已有版本哈希；失败时返回空集合并提示，不阻断导入。"""
    dsn = str(os.getenv("DATABASE_URL") or "").strip()
    if not dsn:
        return set()
    import asyncio

    import asyncpg

    async def _fetch() -> set[str]:
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch("SELECT file_hash FROM fiscal_document_versions WHERE file_hash IS NOT NULL")
            return {str(row["file_hash"]) for row in rows}
        finally:
            await conn.close()

    try:
        return asyncio.run(_fetch())
    except Exception as exc:  # noqa: BLE001 - 只做去重优化，失败不阻断
        print(f"[warn] 读取库内哈希失败，将依赖上传端查重：{type(exc).__name__}", flush=True)
        return set()


def _with_retry(fn, attempts: int = 3, wait: float = 2.0):
    """后端热重载会瞬断连接；单次失败不应把一份材料判死。"""
    last: Optional[BaseException] = None
    for index in range(attempts):
        try:
            return fn()
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
            last = exc
            if index < attempts - 1:
                time.sleep(wait * (index + 1))
    raise last  # type: ignore[misc]


def _preflight(session: requests.Session, task: FileTask, doc_type: str) -> Dict[str, Any]:
    api_base = _api_base()

    def _do() -> requests.Response:
        with task.path.open("rb") as fh:
            return session.post(
                f"{api_base}/api/documents/preflight",
                files={"file": (task.path.name, fh, "application/pdf")},
                data={"doc_type": doc_type, "fiscal_year": task.year},
                timeout=90,
            )

    resp = _with_retry(_do)
    if resp.status_code != 200:
        return {"ok": False, "status_code": resp.status_code, "error": resp.text[:500]}
    data = resp.json()
    data["ok"] = True
    return data


def _upload(
    session: requests.Session,
    task: FileTask,
    org_id: str,
    doc_type: str,
    *,
    enqueue: bool,
    fiscal_year: str = "",
) -> Dict[str, Any]:
    api_base = _api_base()

    def _do() -> requests.Response:
        with task.path.open("rb") as fh:
            return session.post(
                f"{api_base}/api/documents/upload",
                files={"file": (task.path.name, fh, "application/pdf")},
                data={
                    "org_unit_id": org_id,
                    "fiscal_year": fiscal_year or task.year,
                    "doc_type": doc_type,
                    "enqueue": "true" if enqueue else "false",
                    "mode": "dual",
                    "use_local_rules": "true",
                },
                timeout=120,
            )

    resp = _with_retry(_do, attempts=2)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"raw": resp.text[:500]}
    return {"status_code": resp.status_code, "ok": resp.status_code == 200, "payload": payload}


def _write_csv(path: Path, rows: List[Dict[str, Any]], columns: List[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in columns})


RESULT_COLUMNS = [
    "批次", "相对路径", "年度", "文种", "SHA256", "封面主体", "封面层级",
    "绑定决定", "组织ID", "组织名称", "组织层级", "处理状态", "任务ID",
    "入库状态", "错误",
]


def main() -> int:
    # 先加载 .env，再构造参数默认值：--root 默认值依赖 GOVBUDGET_MATERIAL_ROOT。
    _read_env()
    parser = argparse.ArgumentParser(description="预算材料批量导入（预检→上传→入队）")
    parser.add_argument("--root", default=str(_default_material_root()), help="材料根目录")
    parser.add_argument("--corpus", action="append", choices=[c[0] for c in CORPORA],
                        help="只导入指定批次，可重复；默认全部")
    parser.add_argument("--years", default="2022,2023,2024,2025,2026", help="年度，逗号分隔")
    parser.add_argument("--doc-type", default="dept_budget")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少个文件（0=不限）")
    parser.add_argument("--dry-run", action="store_true", help="只预检，不上传")
    parser.add_argument("--allow-unresolved", action="store_true",
                        help="归属未决也上传（交服务端再次匹配），默认不上传")
    parser.add_argument("--enqueue", action="store_true",
                        help="上传后立即入队分析；默认只登记，由 enqueue_budget_analysis.py 统一排队")
    parser.add_argument("--preflight-workers", type=int, default=6)
    parser.add_argument("--upload-workers", type=int, default=6)
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--sleep-ms", type=int, default=0, help="每次上传后的间隔，缓解队列压力")
    args = parser.parse_args()

    key = _api_key()
    token = _session_token()
    headers = {"X-API-Key": key, "X-Session-Token": token}
    session = requests.Session()
    session.headers.update(headers)

    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print(f"材料目录不存在：{root}")
        return 2
    years = [y.strip() for y in str(args.years).split(",") if y.strip()]
    selected = {c[0] for c in CORPORA}
    if args.corpus:
        selected = set(args.corpus)

    out_dir = Path(args.output_dir) if args.output_dir else ROOT / "outputs" / f"budget_import_{_now_tag()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = Checkpoint(out_dir / "checkpoint.jsonl")
    done = checkpoint.load()
    preflight_path = out_dir / "preflight.jsonl"
    pending_path = out_dir / "pending_org.csv"

    existing_hashes = set() if args.dry_run else _db_existing_hashes()
    tasks: List[FileTask] = []
    seen_hashes: set[str] = set()
    for label, rel in CORPORA:
        if label not in selected:
            continue
        for corpus_rel, path, year in _iter_pdfs(root, rel, years):
            sha = _sha256(path)
            if sha in seen_hashes:
                continue
            seen_hashes.add(sha)
            tasks.append(FileTask(
                corpus=label, path=path, year=year, sha=sha,
                rel_path=str(path.relative_to(root)), size=path.stat().st_size,
            ))
    tasks.sort(key=lambda t: (t.corpus, t.year, t.rel_path))

    # 只有“已上传/已确认重复”才视为完成；失败与归属未决在下次运行时重试。
    finished_shas = {
        sha for sha, item in done.items()
        if str(item.get("status") or "") in {"uploaded", "duplicate"}
    }
    skip_done = sum(1 for t in tasks if t.sha in finished_shas)
    skip_existing = sum(1 for t in tasks if t.sha not in finished_shas and t.sha in existing_hashes)
    todo = [t for t in tasks if t.sha not in finished_shas and t.sha not in existing_hashes]
    if args.limit:
        todo = todo[: args.limit]

    print(json.dumps({
        "材料根目录": str(root),
        "批次": sorted(selected),
        "年度": years,
        "扫描文件": len(tasks),
        "续跑跳过": skip_done,
        "库内已存在": skip_existing,
        "本轮待处理": len(todo),
        "dry_run": args.dry_run,
    }, ensure_ascii=False, indent=2), flush=True)
    if not todo:
        return 0

    # 第一阶段：预检。并发执行，结果逐条落盘，中断可续。
    preflight_results: Dict[str, Dict[str, Any]] = {}
    pending_rows: List[Dict[str, Any]] = []
    preflight_done = 0

    def _pf(task: FileTask) -> Tuple[FileTask, Dict[str, Any]]:
        try:
            return task, _preflight(session, task, args.doc_type)
        except Exception as exc:  # noqa: BLE001
            return task, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    with ThreadPoolExecutor(max_workers=max(1, args.preflight_workers)) as pool:
        futures = [pool.submit(_pf, t) for t in todo]
        for future in as_completed(futures):
            task, result = future.result()
            preflight_results[task.sha] = result
            preflight_done += 1
            if preflight_done % 50 == 0 or preflight_done == len(todo):
                print(f"[preflight] {preflight_done}/{len(todo)}", flush=True)

    with preflight_path.open("a", encoding="utf-8") as fh:
        for task in todo:
            result = preflight_results.get(task.sha) or {}
            fh.write(json.dumps({
                "sha": task.sha,
                "path": task.rel_path,
                "year": task.year,
                "ok": result.get("ok"),
                "report_year": result.get("report_year"),
                "doc_type": result.get("doc_type"),
                "report_kind": result.get("report_kind"),
                "cover_org_name": result.get("cover_org_name"),
                "scope_hint": result.get("scope_hint"),
                "binding_decision": (result.get("binding_decision") or {}).get("decision"),
                "binding_org_id": (result.get("binding_decision") or {}).get("organization_id"),
                "binding_reasons": (result.get("binding_decision") or {}).get("reasons"),
                "current": result.get("current"),
                "error": result.get("error"),
            }, ensure_ascii=False) + "\n")

    # 第二阶段：按绑定决定上传。
    upload_todo: List[Tuple[FileTask, str, Dict[str, Any]]] = []
    for task in todo:
        result = preflight_results.get(task.sha) or {}
        decision = result.get("binding_decision") or {}
        org_id = str(decision.get("organization_id") or "")
        bound = decision.get("decision") == "bound" and bool(org_id)
        if result.get("ok") and (bound or args.allow_unresolved):
            upload_todo.append((task, org_id, result))
        else:
            if result.get("error"):
                reason = str(result.get("error"))
            elif not result.get("report_year"):
                reason = "report_year_missing"
            else:
                reason = " ".join(
                    str((r or {}).get("code") or "") for r in (decision.get("reasons") or [])
                ) or str(decision.get("decision") or "unresolved")
            pending_rows.append({
                "批次": task.corpus,
                "相对路径": task.rel_path,
                "年度": task.year,
                "SHA256": task.sha,
                "封面主体": result.get("cover_org_name") or "",
                "封面层级": result.get("scope_hint") or "",
                "绑定决定": decision.get("decision") or "",
                "未决原因": reason,
            })
            checkpoint.append({
                "sha": task.sha, "path": task.rel_path, "year": task.year,
                "status": "pending_org", "reason": reason,
                "cover_org_name": result.get("cover_org_name"),
            })

    print(json.dumps({
        "可上传": len(upload_todo),
        "归属未决": len(pending_rows),
    }, ensure_ascii=False), flush=True)
    if pending_rows:
        _write_csv(pending_path, pending_rows, [
            "批次", "相对路径", "年度", "SHA256", "封面主体", "封面层级", "绑定决定", "未决原因",
        ])

    if args.dry_run:
        for task, org_id, result in upload_todo:
            print(json.dumps({
                "path": task.rel_path,
                "year": task.year,
                "cover_org_name": result.get("cover_org_name"),
                "org_id": org_id,
                "decision": (result.get("binding_decision") or {}).get("decision"),
            }, ensure_ascii=False), flush=True)
        return 0

    results: List[Dict[str, Any]] = []
    up_lock = threading.Lock()
    uploaded = 0

    def _up(item: Tuple[FileTask, str, Dict[str, Any]]) -> Tuple[FileTask, str, Dict[str, Any]]:
        task, org_id, pre = item
        try:
            result = _upload(
                session, task, org_id, args.doc_type,
                enqueue=args.enqueue,
                fiscal_year=str(pre.get("report_year") or task.year),
            )
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "status_code": 0, "payload": {"error": f"{type(exc).__name__}: {exc}"}}
        return task, org_id, {**result, "_preflight": pre}

    with ThreadPoolExecutor(max_workers=max(1, args.upload_workers)) as pool:
        futures = [pool.submit(_up, item) for item in upload_todo]
        for future in as_completed(futures):
            task, org_id, result = future.result()
            payload = result.get("payload") or {}
            status_code = int(result.get("status_code") or 0)
            if result.get("ok"):
                state = "uploaded"
                job_id = str(payload.get("job_id") or "")
                registration = payload.get("material_registration") or {}
                reg_status = str(registration.get("status") or "")
                error = ""
            elif status_code == 409:
                state = "duplicate"
                job_id = ""
                reg_status = ""
                error = str(payload.get("detail") or payload.get("error") or "")[:300]
            else:
                state = "failed"
                job_id = ""
                reg_status = ""
                detail = payload.get("detail") if isinstance(payload, dict) else payload
                error = json.dumps(detail, ensure_ascii=False)[:500] if detail else str(payload)[:500]
            org_name = ""
            if result.get("ok"):
                org_name = str(payload.get("organization_name") or "")
            row = {
                "批次": task.corpus,
                "相对路径": task.rel_path,
                "年度": task.year,
                "文种": args.doc_type,
                "SHA256": task.sha,
                "封面主体": (result.get("_preflight") or {}).get("cover_org_name") or "",
                "封面层级": (result.get("_preflight") or {}).get("scope_hint") or "",
                "绑定决定": ((result.get("_preflight") or {}).get("binding_decision") or {}).get("decision") or "",
                "组织ID": org_id,
                "组织名称": org_name,
                "组织层级": "",
                "处理状态": state,
                "任务ID": job_id,
                "入库状态": reg_status,
                "错误": error,
            }
            checkpoint.append({
                "sha": task.sha, "path": task.rel_path, "year": task.year,
                "status": state, "job_id": job_id, "org_id": org_id,
                "org_name": org_name, "error": error,
            })
            with up_lock:
                results.append(row)
                uploaded += 1
                if uploaded % 10 == 0 or uploaded == len(upload_todo):
                    ok = sum(1 for r in results if r["处理状态"] == "uploaded")
                    print(f"[upload] {uploaded}/{len(upload_todo)} uploaded={ok}", flush=True)
            if args.sleep_ms:
                time.sleep(args.sleep_ms / 1000.0)

    _write_csv(out_dir / "budget_import_result.csv", results, RESULT_COLUMNS)
    summary = {
        "扫描文件": len(tasks),
        "库内已存在": skip_existing,
        "续跑跳过": skip_done,
        "本轮预检": len(todo),
        "可上传": len(upload_todo),
        "归属未决": len(pending_rows),
        "上传成功": sum(1 for r in results if r["处理状态"] == "uploaded"),
        "重复": sum(1 for r in results if r["处理状态"] == "duplicate"),
        "失败": sum(1 for r in results if r["处理状态"] == "failed"),
        "输出目录": str(out_dir),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
