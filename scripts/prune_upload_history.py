#!/usr/bin/env python3
"""按保留策略裁剪 uploads/<job> 下的历史分析副本。

默认只做 dry-run，不删除任何文件。真正的删除需要显式传入 --apply。

保留对象：
- analysis_versions/current.json 指向的当前版本；
- 按 --keep 保留当前版本 + 最近的其他版本；
- 数据库 review_sessions（全部状态）与任务目录 confirm_reports.jsonl 引用的版本；
  代际无法映射到具体 rev 目录的任务整任务跳过；
- fact_snapshots 中与保留版本对应的快照；
- preserved_analyses 中 source_revision 属于保留版本的归档（没有 manifest 的归档不删）。

不会碰：PDF 原件、顶层 status.json、job_meta.json、structured_ingest.json、
analysis_versions/current.json，以及正在排队/处理中的任务。

用法：
    python scripts/prune_upload_history.py --keep 2
    python scripts/prune_upload_history.py --keep 2 --apply
    python scripts/prune_upload_history.py --keep 2 --no-db-guard --json-out /tmp/plan.json

注意：数据库引用读取失败时所有任务跳过删除；--apply 只在该保护可用时自动放行。
需要离线执行时，先人工核对计划清单，再显式附加 --i-have-verified-review-sessions。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Deletion:
    path: Path
    kind: str
    bytes: int


@dataclass
class JobPlan:
    job_id: str
    keep_revisions: list[str] = field(default_factory=list)
    delete_revisions: list[str] = field(default_factory=list)
    deletions: list[Deletion] = field(default_factory=list)
    skipped: str | None = None
    orphan_blob_count: int = 0
    orphan_blob_bytes: int = 0
    protected_revisions: list[str] = field(default_factory=list)
    reference_reasons: list[str] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        return sum(item.bytes for item in self.deletions)

    @property
    def actual_bytes(self) -> int:
        """预计真正从磁盘释放的字节数。

        preserved_analyses 的归档文件是指向 .blobs 的硬链接，删目录本身
        不会释放空间；真正释放的是不再被保留版本引用的 blob。
        """
        hardlink_kinds = {"preserved_analysis"}
        return (
            sum(item.bytes for item in self.deletions if item.kind not in hardlink_kinds)
            + self.orphan_blob_bytes
        )


@dataclass
class ReferenceGuard:
    """复核会话与签认记录引用的分析版本保护集合。

    status 语义：
    - ``complete``：数据库引用已读取并完成映射，可自动保护；
    - ``unverified``：未配置数据库（或显式 --no-db-guard），只能产出计划；
    - ``unavailable``：配置了数据库但读取失败，所有任务一律跳过删除。
    """

    status: str = "unverified"
    session_count: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    protected_revisions: dict[str, set[str]] = field(default_factory=dict)
    unmapped_jobs: dict[str, list[str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def build_reference_guard(
    session_rows: Iterable[dict[str, Any]],
    job_rows: dict[str, dict[str, Any]],
) -> ReferenceGuard:
    """把 review_sessions 行映射为“任务 → 受保护 rev 目录”。

    会话 token 形如 ``<job_uuid>:<int_generation>``，磁盘目录是 ``rev-...``。
    只有当代际与 analysis_jobs.analysis_revision 一致时，才能用
    current_fact_revision_id 精确映射；否则先看 review_result 里是否保存了
    rev id，仍拿不到就整任务跳过——宁可少删，不可错删。
    """
    guard = ReferenceGuard(status="complete")
    for row in session_rows:
        token = str(row.get("analysis_basis_token") or "").strip()
        job_id, _, generation_raw = token.partition(":")
        job_id = job_id.strip()
        status = str(row.get("status") or "unknown")
        guard.session_count += 1
        guard.status_counts[status] = guard.status_counts.get(status, 0) + 1
        if not job_id:
            continue

        job = job_rows.get(job_id) or {}
        revision = ""
        generation: int | None = None
        try:
            generation = int(generation_raw)
        except (TypeError, ValueError):
            generation = None
        current_generation = job.get("analysis_revision")
        current_revision = str(job.get("current_fact_revision_id") or "").strip()
        try:
            generation_matches = (
                generation is not None
                and current_generation is not None
                and int(current_generation) == generation
            )
        except (TypeError, ValueError):
            generation_matches = False
        if generation_matches and current_revision:
            revision = current_revision
        else:
            review_result = _json_mapping(row.get("review_result"))
            revision = str(review_result.get("analysis_revision") or "").strip()
            if not revision:
                # 共同发现会话把版本写在 review_source_grouping 内；
                # 与 reports.py 的历史导出回退保持同一口径。
                grouping = review_result.get("review_source_grouping")
                if isinstance(grouping, dict):
                    revision = str(grouping.get("analysis_revision") or "").strip()

        if revision:
            guard.protected_revisions.setdefault(job_id, set()).add(revision)
        else:
            guard.unmapped_jobs.setdefault(job_id, []).append(
                f"{status}:generation {generation_raw or '?'} not mapped to a rev directory"
            )
    return guard


async def _fetch_reference_rows(database_url: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        session_rows = await conn.fetch(
            "SELECT analysis_basis_token, status, review_result FROM review_sessions"
        )
        job_rows = await conn.fetch(
            "SELECT job_uuid, analysis_revision, current_fact_revision_id FROM analysis_jobs"
        )
    finally:
        await conn.close()
    return [dict(row) for row in session_rows], {str(row["job_uuid"]): dict(row) for row in job_rows}


def load_reference_guard() -> ReferenceGuard:
    """读取数据库引用；失败时返回 unavailable，让调用方跳过全部任务。"""
    database_url = str(os.getenv("DATABASE_URL") or "").strip()
    if not database_url:
        try:
            from dotenv import load_dotenv

            load_dotenv(_ROOT / ".env")
            database_url = str(os.getenv("DATABASE_URL") or "").strip()
        except Exception:
            database_url = ""
    if not database_url:
        return ReferenceGuard(status="unverified")
    try:
        session_rows, job_rows = asyncio.run(_fetch_reference_rows(database_url))
    except Exception as exc:  # noqa: BLE001 - 失败必须降级为“不删除”
        return ReferenceGuard(
            status="unavailable",
            errors=[f"{type(exc).__name__}: {exc}"],
        )
    return build_reference_guard(session_rows, job_rows)


def _confirm_references(job_dir: Path) -> set[str]:
    """整份报告签认记录（confirm_reports.jsonl）引用的分析版本。"""
    path = job_dir / "confirm_reports.jsonl"
    revisions: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return revisions
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        revision = str(record.get("analysis_revision") or "").strip()
        if revision:
            revisions.add(revision)
    return revisions


def _size_file(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _size_tree(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                total += _size_file(item)
    except OSError:
        pass
    return total


def _tree_inodes(path: Path) -> set[int]:
    inodes: set[int] = set()
    try:
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    inodes.add(item.stat().st_ino)
                except OSError:
                    continue
    except OSError:
        pass
    return inodes


def _estimate_orphan_blobs(job_dir: Path, plan: JobPlan, pa_dir: Path) -> None:
    blobs_dir = pa_dir / ".blobs"
    if not blobs_dir.is_dir():
        return
    deleted_paths = {item.path for item in plan.deletions}
    kept_inodes: set[int] = set()
    versions_dir = job_dir / "analysis_versions"
    for revision in plan.keep_revisions:
        kept_inodes |= _tree_inodes(versions_dir / revision)
    try:
        archives = [entry for entry in pa_dir.iterdir()
                    if entry.is_dir() and not entry.name.startswith(".")
                    and entry not in deleted_paths]
    except OSError:
        archives = []
    for archive in archives:
        kept_inodes |= _tree_inodes(archive)
    try:
        blobs = [entry for entry in blobs_dir.iterdir() if entry.is_file()]
    except OSError:
        return
    for blob in blobs:
        try:
            stat = blob.stat()
        except OSError:
            continue
        if stat.st_ino in kept_inodes:
            continue
        plan.orphan_blob_count += 1
        plan.orphan_blob_bytes += stat.st_size


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _revision_names(versions_dir: Path) -> list[str]:
    names: list[str] = []
    try:
        entries = list(versions_dir.iterdir())
    except OSError:
        return names
    for entry in entries:
        if entry.is_dir() and entry.name.startswith("rev-"):
            names.append(entry.name)
    return names


def _ordered_revisions(versions_dir: Path, current: str | None) -> list[str]:
    names = _revision_names(versions_dir)
    by_mtime = {name: (versions_dir / name).stat().st_mtime for name in names}
    ordered = sorted(names, key=lambda name: by_mtime.get(name, 0.0), reverse=True)
    if current and current in ordered:
        ordered = [current] + [name for name in ordered if name != current]
    return ordered


def _active_job(job_dir: Path) -> bool:
    """有 worker claim 或队列状态为处理中时不裁剪。"""
    if (job_dir / ".worker-claim.json").exists():
        return True
    for name in ("queue_status.json", "status.json"):
        data = _read_json(job_dir / name)
        if not data:
            continue
        status = str(data.get("status") or data.get("stage") or "").lower()
        if status in {"queued", "processing", "running", "claimed"}:
            return True
    return False


def _manifest_source_revision(archive: Path) -> str | None:
    manifest = _read_json(archive / "manifest.json")
    if not manifest:
        return None
    value = manifest.get("source_revision") or manifest.get("history_revision_id")
    return str(value) if value else None


def _preserved_archive_order(pa_dir: Path) -> list[Path]:
    archives: list[tuple[float, Path]] = []
    try:
        entries = list(pa_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.is_dir() and not entry.name.startswith("."):
            manifest = entry / "manifest.json"
            key = manifest.stat().st_mtime if manifest.exists() else entry.stat().st_mtime
            archives.append((key, entry))
    archives.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in archives]


def plan_job(job_dir: Path, keep: int, guard: ReferenceGuard | None = None) -> JobPlan:
    job_id = job_dir.name
    plan = JobPlan(job_id=job_id)
    versions_dir = job_dir / "analysis_versions"
    if not versions_dir.is_dir():
        plan.skipped = "no_analysis_versions"
        return plan
    if _active_job(job_dir):
        plan.skipped = "active_job"
        return plan

    if guard is not None:
        if guard.status == "unavailable":
            plan.skipped = "reference_guard_unavailable"
            return plan
        reasons = guard.unmapped_jobs.get(job_id)
        if reasons:
            plan.skipped = "reference_unmapped"
            plan.reference_reasons = list(reasons)
            return plan

    current_data = _read_json(versions_dir / "current.json") or {}
    current = str(current_data.get("revision_id") or "") or None
    ordered = _ordered_revisions(versions_dir, current)
    if not ordered:
        plan.skipped = "no_revisions"
        return plan

    protected: set[str] = _confirm_references(job_dir)
    if guard is not None:
        protected |= guard.protected_revisions.get(job_id, set())
    missing = sorted(revision for revision in protected if revision not in ordered)
    if missing:
        # 已经被删掉的引用无法恢复；继续裁剪只会扩大不可回放范围。
        plan.skipped = "reference_revision_missing"
        plan.reference_reasons = [f"referenced revision missing: {revision}" for revision in missing]
        return plan
    plan.protected_revisions = sorted(protected)

    keep_count = max(1, keep)
    legacy = [name for name in ordered if name.startswith("rev-legacy-")]
    kept = ordered[:keep_count]
    for name in legacy:
        if name not in kept:
            kept.append(name)
    for name in ordered:
        if name in protected and name not in kept:
            kept.append(name)
    dropped = [name for name in ordered if name not in set(kept)]
    plan.keep_revisions = kept
    plan.delete_revisions = dropped
    kept_set = set(kept)

    for revision in dropped:
        path = versions_dir / revision
        plan.deletions.append(Deletion(path, "analysis_version", _size_tree(path)))

    fact_dir = job_dir / "fact_snapshots"
    if fact_dir.is_dir():
        for path in fact_dir.glob("*.json"):
            if path.stem not in kept_set:
                plan.deletions.append(Deletion(path, "fact_snapshot", _size_file(path)))

    pa_dir = job_dir / "preserved_analyses"
    if pa_dir.is_dir():
        kept_archives: set[Path] = set()
        for archive in _preserved_archive_order(pa_dir):
            source = _manifest_source_revision(archive)
            if source is not None and source in kept_set:
                kept_archives.add(archive)
        # 没有 manifest 的目录不参与删除；仅删除能证明属于旧 revision 的归档。
        for archive in _preserved_archive_order(pa_dir):
            source = _manifest_source_revision(archive)
            if source is None or archive in kept_archives:
                continue
            if source not in kept_set:
                plan.deletions.append(Deletion(archive, "preserved_analysis", _size_tree(archive)))

    if pa_dir.is_dir() and any(item.kind == "preserved_analysis" for item in plan.deletions):
        _estimate_orphan_blobs(job_dir, plan, pa_dir)

    return plan


def _prune_orphan_blobs(pa_dir: Path) -> tuple[int, int]:
    blobs_dir = pa_dir / ".blobs"
    if not blobs_dir.is_dir():
        return 0, 0
    count = 0
    released = 0
    try:
        blobs = [entry for entry in blobs_dir.iterdir() if entry.is_file()]
    except OSError:
        return 0, 0
    for blob in blobs:
        try:
            stat = blob.stat()
        except OSError:
            continue
        if stat.st_nlink != 1:
            continue
        try:
            blob.unlink()
        except OSError:
            continue
        count += 1
        released += stat.st_size
    return count, released


def iter_jobs(root: Path, exclude_fixtures: bool) -> Iterable[Path]:
    for job_dir in sorted(root.iterdir()):
        if not job_dir.is_dir():
            continue
        if exclude_fixtures:
            status = _read_json(job_dir / "status.json") or {}
            org = str(status.get("organization_name") or "").strip().lower()
            filename = str(status.get("filename") or "").strip().lower()
            if org == "fixture" or "fixture" in filename:
                continue
        yield job_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="裁剪 uploads 下的历史分析副本（默认 dry-run）")
    parser.add_argument("--root", default="uploads", help="uploads 目录")
    parser.add_argument("--keep", type=int, default=2, help="每个任务保留的版本数（含当前版本）")
    parser.add_argument("--apply", action="store_true", help="实际删除；不加时只输出清单")
    parser.add_argument(
        "--i-have-verified-review-sessions",
        action="store_true",
        help="安全锁：数据库引用不可读时，确认已人工对账后才允许执行删除",
    )
    parser.add_argument(
        "--no-db-guard",
        action="store_true",
        help="不读取数据库引用（只用于离线计划；--apply 仍需安全锁）",
    )
    parser.add_argument("--include-fixtures", action="store_true", help="连 fixture 任务一起处理")
    parser.add_argument(
        "--json-out",
        default="outputs/upload_prune/plan.json",
        help="dry-run 计划输出路径",
    )
    args = parser.parse_args(argv)

    root = Path(args.root)
    if not root.is_dir():
        print(f"目录不存在: {root}", file=sys.stderr)
        return 2

    started = time.time()
    guard = ReferenceGuard(status="unverified") if args.no_db_guard else load_reference_guard()
    plans: list[JobPlan] = []
    for job_dir in iter_jobs(root, exclude_fixtures=not args.include_fixtures):
        plans.append(plan_job(job_dir, max(1, args.keep), guard))

    planned = [plan for plan in plans if plan.deletions]
    total_bytes = sum(plan.bytes for plan in planned)
    actual_bytes = sum(plan.actual_bytes for plan in planned)
    total_items = sum(len(plan.deletions) for plan in planned)
    by_kind: dict[str, int] = {}
    by_kind_bytes: dict[str, int] = {}
    for plan in planned:
        for item in plan.deletions:
            by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
            by_kind_bytes[item.kind] = by_kind_bytes.get(item.kind, 0) + item.bytes

    print(f"任务总数: {len(plans)}")
    print(f"有可裁剪内容的任务: {len(planned)}")
    print(f"计划删除条目: {total_items}")
    print(f"归档逻辑大小: {total_bytes / 2**30:.2f} GiB")
    print(f"预计实际释放: {actual_bytes / 2**30:.2f} GiB（含 .blobs 硬链接回收）")
    for kind in sorted(by_kind):
        print(f"  {kind}: {by_kind[kind]} 项, {by_kind_bytes[kind] / 2**30:.2f} GiB")
    orphan_count = sum(plan.orphan_blob_count for plan in planned)
    orphan_bytes = sum(plan.orphan_blob_bytes for plan in planned)
    if orphan_count:
        print(f"  .blobs 可回收: {orphan_count} 个, {orphan_bytes / 2**30:.2f} GiB")

    skipped: dict[str, int] = {}
    for plan in plans:
        if plan.skipped:
            skipped[plan.skipped] = skipped.get(plan.skipped, 0) + 1
    if skipped:
        print("跳过: " + ", ".join(f"{key}={value}" for key, value in sorted(skipped.items())))

    if guard.status != "unverified":
        protected_jobs = len(guard.protected_revisions)
        print(
            f"引用保护: status={guard.status}, 会话={guard.session_count}"
            f"{guard.status_counts}, 版本级保护任务={protected_jobs}, "
            f"代际无法映射任务={len(guard.unmapped_jobs)}"
        )
        if guard.errors:
            print("引用保护错误: " + "; ".join(guard.errors[:3]), file=sys.stderr)
    else:
        print("引用保护: unverified（未读取数据库；--apply 需安全锁）")

    sample = [
        {"job_id": plan.job_id, "path": str(item.path), "kind": item.kind, "bytes": item.bytes}
        for plan in planned[:5]
        for item in plan.deletions[:2]
    ]
    if sample:
        print("样例:")
        for item in sample:
            print(f"  {item['kind']}: {item['path']} ({item['bytes'] / 2**20:.1f} MiB)")

    out_path = Path(args.json_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "root": str(root.resolve()),
        "keep": args.keep,
        "apply": args.apply,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_seconds": round(time.time() - started, 2),
        "job_count": len(plans),
        "planned_job_count": len(planned),
        "planned_item_count": total_items,
        "planned_bytes": total_bytes,
        "estimated_actual_bytes": actual_bytes,
        "orphan_blob_count": sum(plan.orphan_blob_count for plan in planned),
        "orphan_blob_bytes": sum(plan.orphan_blob_bytes for plan in planned),
        "by_kind": by_kind,
        "by_kind_bytes": by_kind_bytes,
        "skipped": skipped,
        "reference_guard": {
            "status": guard.status,
            "session_count": guard.session_count,
            "status_counts": guard.status_counts,
            "protected_job_count": len(guard.protected_revisions),
            "unmapped_job_count": len(guard.unmapped_jobs),
            "errors": guard.errors,
            "unmapped_jobs": {
                job_id: reasons for job_id, reasons in sorted(guard.unmapped_jobs.items())
            },
        },
        "jobs": [
            {
                "job_id": plan.job_id,
                "keep_revisions": plan.keep_revisions,
                "delete_revisions": plan.delete_revisions,
                "protected_revisions": plan.protected_revisions,
                "reference_reasons": plan.reference_reasons,
                "skipped": plan.skipped,
                "bytes": plan.bytes,
                "deletions": [
                    {"path": str(item.path), "kind": item.kind, "bytes": item.bytes}
                    for item in plan.deletions
                ],
            }
            for plan in plans
            if plan.deletions or plan.skipped
        ],
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"计划清单: {out_path}")

    if not args.apply:
        print("dry-run 完成，未删除任何文件。确认后加 --apply 执行。")
        return 0

    if guard.status != "complete" and not args.i_have_verified_review_sessions:
        reason = (
            "数据库引用不可读"
            if guard.status == "unavailable"
            else "未读取数据库引用"
        )
        print(
            f"拒绝执行实际删除：{reason}，无法自动保护复核会话/签认报告引用版本。"
            "请先确认数据库可用后重跑，或人工核对计划清单后显式附加 "
            "--i-have-verified-review-sessions。",
            file=sys.stderr,
        )
        return 2

    deleted = 0
    released_blobs = 0
    released_blob_bytes = 0
    failed: list[str] = []
    for plan in planned:
        for item in plan.deletions:
            try:
                if item.path.is_dir():
                    shutil.rmtree(item.path)
                elif item.path.exists():
                    item.path.unlink()
                deleted += 1
            except OSError as exc:
                failed.append(f"{item.path}: {exc}")
        if any(item.kind == "preserved_analysis" for item in plan.deletions):
            pa_dir = root / plan.job_id / "preserved_analyses"
            count, size = _prune_orphan_blobs(pa_dir)
            released_blobs += count
            released_blob_bytes += size
    print(f"已删除条目: {deleted}")
    print(f"已回收 .blobs: {released_blobs} 个, {released_blob_bytes / 2**30:.2f} GiB")
    if failed:
        print(f"删除失败: {len(failed)}", file=sys.stderr)
        for line in failed[:20]:
            print(f"  {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
