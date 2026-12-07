"""upload 历史裁剪的引用保护：会话、签认记录与代际映射。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from scripts import prune_upload_history as prune


def _make_job(
    root: Path,
    job_id: str,
    revisions: list[str],
    *,
    current: str,
    confirm_revisions: list[str] | None = None,
) -> Path:
    job = root / job_id
    versions = job / "analysis_versions"
    versions.mkdir(parents=True)
    for index, revision in enumerate(revisions):
        version_dir = versions / revision
        version_dir.mkdir()
        (version_dir / "status.json").write_text(
            json.dumps({"analysis_revision": revision}), encoding="utf-8"
        )
        # mtime 递增保证“最新版本”顺序稳定，而不是依赖文件系统时间精度。
        stamp = 1_700_000_000 + index
        os.utime(version_dir, (stamp, stamp))
    (versions / "current.json").write_text(
        json.dumps({"revision_id": current}), encoding="utf-8"
    )
    for revision in revisions:
        snapshots = job / "fact_snapshots"
        snapshots.mkdir(exist_ok=True)
        (snapshots / f"{revision}.json").write_text("{}", encoding="utf-8")
    if confirm_revisions:
        lines = [
            json.dumps({"analysis_revision": revision, "idempotency_key": revision})
            for revision in confirm_revisions
        ]
        (job / "confirm_reports.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return job


def test_guard_protects_referenced_old_revision(tmp_path):
    job = _make_job(tmp_path, "job-a", ["rev-a", "rev-b", "rev-c"], current="rev-c")
    guard = prune.ReferenceGuard(
        status="complete", protected_revisions={"job-a": {"rev-a"}}
    )

    plan = prune.plan_job(job, keep=1, guard=guard)

    assert "rev-a" in plan.keep_revisions
    assert "rev-c" in plan.keep_revisions
    assert plan.delete_revisions == ["rev-b"]
    assert all(item.path.name != "rev-a.json" for item in plan.deletions)


def test_confirm_report_protects_revision(tmp_path):
    job = _make_job(
        tmp_path,
        "job-b",
        ["rev-a", "rev-b", "rev-c"],
        current="rev-c",
        confirm_revisions=["rev-b"],
    )

    plan = prune.plan_job(job, keep=1)

    assert "rev-b" in plan.keep_revisions
    assert plan.delete_revisions == ["rev-a"]


def test_unmapped_session_skips_whole_job(tmp_path):
    job = _make_job(tmp_path, "job-c", ["rev-a", "rev-b"], current="rev-b")
    guard = prune.ReferenceGuard(
        status="complete",
        unmapped_jobs={"job-c": ["completed:generation 1 not mapped"]},
    )

    plan = prune.plan_job(job, keep=1, guard=guard)

    assert plan.skipped == "reference_unmapped"
    assert plan.deletions == []
    assert plan.reference_reasons


def test_missing_referenced_revision_skips_whole_job(tmp_path):
    job = _make_job(tmp_path, "job-d", ["rev-a", "rev-b"], current="rev-b")
    guard = prune.ReferenceGuard(
        status="complete", protected_revisions={"job-d": {"rev-gone"}}
    )

    plan = prune.plan_job(job, keep=1, guard=guard)

    assert plan.skipped == "reference_revision_missing"
    assert plan.deletions == []


def test_unavailable_guard_skips_all_jobs(tmp_path):
    job = _make_job(tmp_path, "job-e", ["rev-a", "rev-b"], current="rev-b")
    guard = prune.ReferenceGuard(status="unavailable", errors=["boom"])

    plan = prune.plan_job(job, keep=1, guard=guard)

    assert plan.skipped == "reference_guard_unavailable"
    assert plan.deletions == []


def test_build_reference_guard_maps_by_generation_or_review_result():
    sessions = [
        {"analysis_basis_token": "job-1:3", "status": "completed", "review_result": {}},
        {
            "analysis_basis_token": "job-2:2",
            "status": "invalidated",
            "review_result": json.dumps({"analysis_revision": "rev-old"}),
        },
        {
            "analysis_basis_token": "job-3:1",
            "status": "invalidated",
            "review_result": {},
        },
    ]
    jobs = {
        "job-1": {"analysis_revision": 3, "current_fact_revision_id": "rev-current"},
        "job-2": {"analysis_revision": 5, "current_fact_revision_id": "rev-new"},
        "job-3": {"analysis_revision": 7, "current_fact_revision_id": "rev-newer"},
    }

    guard = prune.build_reference_guard(sessions, jobs)

    assert guard.status == "complete"
    assert guard.session_count == 3
    assert guard.status_counts == {"completed": 1, "invalidated": 2}
    assert guard.protected_revisions == {
        "job-1": {"rev-current"},
        "job-2": {"rev-old"},
    }
    assert list(guard.unmapped_jobs) == ["job-3"]


def test_build_reference_guard_falls_back_to_source_grouping_revision():
    sessions = [
        {
            "analysis_basis_token": "job-4:2",
            "status": "invalidated",
            "review_result": {
                "review_source_grouping": {"analysis_revision": "rev-group"},
            },
        },
    ]
    jobs = {"job-4": {"analysis_revision": 9, "current_fact_revision_id": "rev-new"}}

    guard = prune.build_reference_guard(sessions, jobs)

    assert guard.status == "complete"
    assert guard.protected_revisions == {"job-4": {"rev-group"}}
    assert not guard.unmapped_jobs


def test_load_reference_guard_marks_unavailable_on_db_error(monkeypatch):
    async def _boom(_url):
        raise RuntimeError("database down")

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/db")
    monkeypatch.setattr(prune, "_fetch_reference_rows", _boom)

    guard = prune.load_reference_guard()

    assert guard.status == "unavailable"
    assert guard.errors


def test_load_reference_guard_marks_complete_on_success(monkeypatch):
    async def _rows(_url):
        return (
            [{"analysis_basis_token": "job-1:1", "status": "completed", "review_result": {}}],
            {"job-1": {"analysis_revision": 1, "current_fact_revision_id": "rev-a"}},
        )

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/db")
    monkeypatch.setattr(prune, "_fetch_reference_rows", _rows)

    guard = prune.load_reference_guard()

    assert guard.status == "complete"
    assert guard.protected_revisions == {"job-1": {"rev-a"}}


def test_apply_refuses_when_guard_unavailable(tmp_path, monkeypatch):
    job = _make_job(tmp_path, "job-f", ["rev-a", "rev-b"], current="rev-b")
    monkeypatch.setattr(
        prune, "load_reference_guard", lambda: prune.ReferenceGuard(status="unavailable")
    )
    out = tmp_path / "plan.json"

    code = prune.main(["--root", str(tmp_path), "--keep", "1", "--apply", "--json-out", str(out)])

    assert code == 2
    assert (job / "analysis_versions" / "rev-a").is_dir()
    assert (job / "analysis_versions" / "rev-b").is_dir()


def test_apply_with_complete_guard_deletes_dropped_revision(tmp_path, monkeypatch):
    job = _make_job(tmp_path, "job-g", ["rev-a", "rev-b"], current="rev-b")
    monkeypatch.setattr(
        prune, "load_reference_guard", lambda: prune.ReferenceGuard(status="complete")
    )
    out = tmp_path / "plan.json"

    code = prune.main(["--root", str(tmp_path), "--keep", "1", "--apply", "--json-out", str(out)])

    assert code == 0
    assert not (job / "analysis_versions" / "rev-a").exists()
    assert (job / "analysis_versions" / "rev-b").is_dir()
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["reference_guard"]["status"] == "complete"


def test_apply_with_manual_flag_allows_offline_run(tmp_path, monkeypatch):
    job = _make_job(tmp_path, "job-h", ["rev-a", "rev-b"], current="rev-b")
    out = tmp_path / "plan.json"

    code = prune.main(
        [
            "--root",
            str(tmp_path),
            "--keep",
            "1",
            "--apply",
            "--no-db-guard",
            "--i-have-verified-review-sessions",
            "--json-out",
            str(out),
        ]
    )

    assert code == 0
    assert not (job / "analysis_versions" / "rev-a").exists()
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["reference_guard"]["status"] == "unverified"
