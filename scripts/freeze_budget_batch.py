#!/usr/bin/env python3
"""冻结预算批次选集与逐份基线指纹（WP-05）。

目的
----
3,907 份预算材料的“整改前后差异”只有在同一选集、同一分析版本上比较才有意义。
本脚本只读 checkpoint、``uploads/<job>/status.json`` 与数据库，不改任何任务数据：

1. 按材料 SHA-256 取导入清单最后一条登记，筛出 ``status=uploaded``；
2. 复算选集指纹（``(sha, job_id)`` 升序、制表符分隔、行末 LF 的 SHA-256），
   与方案登记的基线指纹比对；
3. 逐份记录分析版本、事实快照版本、问题结果指纹与 status.json 字节指纹；
4. 与 ``analysis_jobs`` 当前发布版本比对，标出版本漂移与缺失项。

产物写到 ``--output-dir``（默认 ``outputs/v1.2_p1_<日期>``）：
``wp05_batch_freeze.json`` 汇总 + ``wp05_batch_selection.csv`` 逐份清单。
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_CHECKPOINT = ROOT / "outputs/budget_import_20261204/checkpoint.jsonl"
DEFAULT_UPLOAD_ROOT = ROOT / "uploads"
DEFAULT_OUTPUT_DIR = ROOT / "outputs/v1.2_p1_20261207"
EXPECTED_BATCH_FINGERPRINT = (
    "9e49258266de56243d4808aa163265a39a1bc495a4a79fc486d06ba43bb46777"
)

CSV_COLUMNS = (
    "sha",
    "job_id",
    "path",
    "year",
    "org_name",
    "org_id",
    "status",
    "report_kind",
    "analysis_revision",
    "revision_dir_present",
    "current_pointer_matches",
    "version_fact_snapshot_present",
    "input_fact_revision",
    "fact_snapshot_present",
    "db_status",
    "db_analysis_generation",
    "db_fact_revision",
    "db_fact_revision_matches_analysis",
    "findings_count",
    "result_fingerprint",
    "status_json_sha256",
    "unresolved_rule_ids",
    "review_reason_codes",
)


def load_checkpoint(path: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def select_uploaded(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按材料 SHA-256 取最后一条登记，只保留上传成功的任务。"""
    latest: Dict[str, Dict[str, Any]] = {}
    for record in records:
        sha = str(record.get("sha") or "").strip()
        if sha:
            latest[sha] = record
    selected = [
        record
        for record in latest.values()
        if str(record.get("status") or "") == "uploaded" and record.get("job_id")
    ]
    selected.sort(key=lambda item: (str(item["sha"]), str(item["job_id"])))
    return selected


def batch_fingerprint(selection: Iterable[Dict[str, Any]]) -> str:
    """方案第二节口径：按 (sha, job_id) 升序，制表符分隔，行末 LF。"""
    ordered = sorted(
        selection, key=lambda item: (str(item["sha"]), str(item["job_id"]))
    )
    payload = "".join(
        f"{record['sha']}\t{record['job_id']}\n" for record in ordered
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def result_fingerprint(findings: List[Dict[str, Any]]) -> str:
    """问题结果指纹：只取业务字段与证据页码，忽略每次运行都会变的 id。"""
    items = []
    for finding in findings or []:
        pages = sorted(
            {
                int(evidence.get("page") or 0)
                for evidence in finding.get("evidence") or []
                if isinstance(evidence, dict)
            }
        )
        items.append(
            {
                "rule_id": finding.get("rule_id"),
                "severity": finding.get("severity"),
                "title": finding.get("title"),
                "message": finding.get("message"),
                "pages": pages,
            }
        )
    items.sort(key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True))
    blob = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def summarize_unresolved(status: Dict[str, Any]) -> tuple[List[str], List[str]]:
    rule_ids: set[str] = set()
    reason_codes: set[str] = set()
    for reason in status.get("review_reasons") or []:
        code = str(reason.get("code") or "").strip()
        if code:
            reason_codes.add(code)
        for item in reason.get("unresolved_rules") or []:
            rule_id = str(item.get("rule_id") or "").strip()
            if rule_id:
                rule_ids.add(rule_id)
    return sorted(rule_ids), sorted(reason_codes)


def collect_job(upload_root: Path, record: Dict[str, Any]) -> Dict[str, Any]:
    job_dir = upload_root / str(record["job_id"])
    status_path = job_dir / "status.json"
    row: Dict[str, Any] = {
        "sha": record["sha"],
        "job_id": record["job_id"],
        "path": record.get("path") or "",
        "year": record.get("year") or "",
        "org_name": record.get("org_name") or "",
        "org_id": record.get("org_id") or "",
        "status": "",
        "report_kind": "",
        "analysis_revision": "",
        "revision_dir_present": "",
        "current_pointer_matches": "",
        "version_fact_snapshot_present": "",
        "input_fact_revision": "",
        "fact_snapshot_present": "",
        "findings_count": 0,
        "result_fingerprint": "",
        "status_json_sha256": "",
        "unresolved_rule_ids": "",
        "review_reason_codes": "",
        "status_json_present": False,
    }
    if not status_path.exists():
        return row
    raw = status_path.read_bytes()
    row["status_json_present"] = True
    row["status_json_sha256"] = hashlib.sha256(raw).hexdigest()
    try:
        status = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return row

    row["status"] = str(status.get("status") or "")
    row["report_kind"] = str(status.get("report_kind") or "")
    analysis_revision = str(status.get("analysis_revision") or "").strip()
    input_fact_revision = str(status.get("expected_current_fact_revision_id") or "").strip()
    row["analysis_revision"] = analysis_revision
    row["input_fact_revision"] = input_fact_revision
    if analysis_revision:
        versions_dir = job_dir / "analysis_versions"
        row["revision_dir_present"] = (
            "yes" if (versions_dir / analysis_revision / "status.json").exists() else "no"
        )
        row["version_fact_snapshot_present"] = (
            "yes" if (versions_dir / analysis_revision / "fact_snapshot.json").exists() else "no"
        )
        pointer_path = versions_dir / "current.json"
        try:
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pointer = {}
        row["current_pointer_matches"] = (
            "yes"
            if str(pointer.get("revision_id") or "") == analysis_revision
            else "no"
        )
        snapshot = job_dir / "fact_snapshots" / f"{analysis_revision}.json"
        row["fact_snapshot_present"] = "yes" if snapshot.exists() else "no"
    findings = (status.get("result") or {}).get("rule_findings") or []
    row["findings_count"] = len(findings)
    row["result_fingerprint"] = result_fingerprint(findings)
    unresolved, reason_codes = summarize_unresolved(status)
    row["unresolved_rule_ids"] = ";".join(unresolved)
    row["review_reason_codes"] = ";".join(reason_codes)
    return row


async def fetch_db_rows(job_ids: List[str], database_url: str) -> Dict[str, Dict[str, Any]]:
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        rows = await conn.fetch(
            "SELECT job_uuid, status, analysis_revision, current_fact_revision_id "
            "FROM analysis_jobs WHERE job_uuid::text = ANY($1::text[])",
            job_ids,
        )
    finally:
        await conn.close()
    return {str(row["job_uuid"]): dict(row) for row in rows}


def build_freeze(
    checkpoint_path: Path,
    upload_root: Path,
    db_rows: Optional[Dict[str, Dict[str, Any]]] = None,
    db_error: str = "",
) -> tuple[Dict[str, Any], List[Dict[str, Any]]]:
    records = load_checkpoint(checkpoint_path)
    selection = select_uploaded(records)
    actual_fingerprint = batch_fingerprint(selection)
    rows = [collect_job(upload_root, record) for record in selection]

    missing_status = sum(1 for row in rows if not row["status_json_present"])
    non_budget = sum(
        1 for row in rows if row["status_json_present"] and row["report_kind"] != "budget"
    )
    missing_snapshot = sum(
        1 for row in rows if row["analysis_revision"] and row["fact_snapshot_present"] == "no"
    )
    missing_version_snapshot = sum(
        1
        for row in rows
        if row["analysis_revision"] and row["version_fact_snapshot_present"] == "no"
    )
    unresolved_counter: collections.Counter[str] = collections.Counter()
    for row in rows:
        for rule_id in filter(None, row["unresolved_rule_ids"].split(";")):
            unresolved_counter[rule_id] += 1

    db_missing = 0
    status_mismatch = 0
    fact_mismatch = 0
    if db_rows is not None:
        for row in rows:
            db_row = db_rows.get(row["job_id"])
            if db_row is None:
                db_missing += 1
                row["db_status"] = ""
                row["db_analysis_generation"] = ""
                row["db_fact_revision"] = ""
                continue
            row["db_status"] = str(db_row.get("status") or "")
            generation = db_row.get("analysis_revision")
            row["db_analysis_generation"] = "" if generation is None else str(generation)
            row["db_fact_revision"] = str(db_row.get("current_fact_revision_id") or "")
            if row["status"] and row["db_status"] != row["status"]:
                status_mismatch += 1
            if (
                row["analysis_revision"]
                and row["db_fact_revision"]
                and row["db_fact_revision"] != row["analysis_revision"]
            ):
                fact_mismatch += 1

    revision_dir_missing = sum(
        1 for row in rows if row["analysis_revision"] and row["revision_dir_present"] == "no"
    )
    pointer_mismatch = sum(
        1 for row in rows if row["analysis_revision"] and row["current_pointer_matches"] == "no"
    )

    summary = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "checkpoint": str(checkpoint_path),
        "upload_root": str(upload_root),
        "checkpoint_records": len(records),
        "selected_jobs": len(selection),
        "batch_fingerprint": {
            "expected": EXPECTED_BATCH_FINGERPRINT,
            "actual": actual_fingerprint,
            "match": actual_fingerprint == EXPECTED_BATCH_FINGERPRINT,
        },
        "status_json_missing": missing_status,
        "non_budget_documents": non_budget,
        "fact_snapshot_missing": missing_snapshot,
        "version_fact_snapshot_missing": missing_version_snapshot,
        "revision_dir_missing": revision_dir_missing,
        "current_pointer_mismatch": pointer_mismatch,
        "db": {
            "queried": db_rows is not None,
            "error": db_error,
            "missing_jobs": db_missing if db_rows is not None else None,
            "status_mismatch": status_mismatch if db_rows is not None else None,
            "fact_revision_mismatch": fact_mismatch if db_rows is not None else None,
        },
        "documents_with_findings": sum(1 for row in rows if row["findings_count"] > 0),
        "findings_total": sum(row["findings_count"] for row in rows),
        "unresolved_rule_counts": [
            [rule_id, count] for rule_id, count in unresolved_counter.most_common(30)
        ],
    }
    return summary, rows


def write_outputs(output_dir: Path, summary: Dict[str, Any], rows: List[Dict[str, Any]]) -> None:
    import csv

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "wp05_batch_freeze.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with (output_dir / "wp05_batch_selection.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in CSV_COLUMNS})


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")

    parser = argparse.ArgumentParser(description="冻结预算批次选集与逐份基线指纹")
    parser.add_argument("--checkpoint", default=str(DEFAULT_CHECKPOINT))
    parser.add_argument("--upload-root", default=str(DEFAULT_UPLOAD_ROOT))
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--expected-fingerprint", default=EXPECTED_BATCH_FINGERPRINT)
    parser.add_argument("--skip-db", action="store_true", help="不比对 analysis_jobs")
    args = parser.parse_args()

    checkpoint_path = Path(args.checkpoint).resolve()
    upload_root = Path(args.upload_root).resolve()
    output_dir = Path(args.output_dir).resolve()

    records = load_checkpoint(checkpoint_path)
    selection = select_uploaded(records)
    actual = batch_fingerprint(selection)
    if actual != args.expected_fingerprint:
        raise SystemExit(
            "选集指纹不一致："
            f"expected={args.expected_fingerprint} actual={actual} jobs={len(selection)}"
        )

    db_rows = None
    db_error = ""
    if not args.skip_db:
        database_url = os.getenv("DATABASE_URL", "").strip()
        if not database_url:
            db_error = "DATABASE_URL 未设置"
        else:
            try:
                db_rows = asyncio.run(
                    fetch_db_rows([str(item["job_id"]) for item in selection], database_url)
                )
            except Exception as exc:  # noqa: BLE001 - 冻结不能因数据库不可用而丢产物
                db_error = f"{type(exc).__name__}: {exc}"

    summary, rows = build_freeze(checkpoint_path, upload_root, db_rows=db_rows, db_error=db_error)
    write_outputs(output_dir, summary, rows)
    print(
        json.dumps(
            {
                "selected_jobs": summary["selected_jobs"],
                "fingerprint_match": summary["batch_fingerprint"]["match"],
                "db_error": db_error,
                "output_dir": str(output_dir),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
