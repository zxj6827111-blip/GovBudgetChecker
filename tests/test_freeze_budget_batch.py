"""WP-05 批次冻结脚本的单元测试（不连数据库）。"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from scripts.freeze_budget_batch import (
    CSV_COLUMNS,
    batch_fingerprint,
    build_freeze,
    collect_job,
    result_fingerprint,
    select_uploaded,
    write_outputs,
)


def _record(sha: str, job_id: str, status: str = "uploaded", **extra):
    row = {
        "sha": sha,
        "job_id": job_id,
        "path": f"预算上海市/{sha[:4]}.pdf",
        "year": "2022",
        "org_name": "测试单位",
        "org_id": "org-1",
        "status": status,
    }
    row.update(extra)
    return row


def _write_checkpoint(tmp_path: Path, records: list[dict]) -> Path:
    path = tmp_path / "checkpoint.jsonl"
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )
    return path


def _write_status(upload_root: Path, job_id: str, payload: dict) -> None:
    job_dir = upload_root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "status.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def test_select_uploaded_keeps_last_record_per_sha():
    records = [
        _record("a" * 64, "job-old", status="failed"),
        _record("a" * 64, "job-new", status="uploaded"),
        _record("b" * 64, "job-b", status="pending_org"),
        _record("c" * 64, "job-c", status="uploaded"),
    ]
    selected = select_uploaded(records)
    assert [item["job_id"] for item in selected] == ["job-new", "job-c"]


def test_batch_fingerprint_is_order_independent_and_matches_manual():
    first = [_record("a" * 64, "job-2"), _record("b" * 64, "job-1")]
    second = list(reversed(first))
    assert batch_fingerprint(first) == batch_fingerprint(second)
    manual = "a" * 64 + "\tjob-2\n" + "b" * 64 + "\tjob-1\n"
    import hashlib

    assert batch_fingerprint(first) == hashlib.sha256(manual.encode()).hexdigest()


def test_result_fingerprint_ignores_uuid_but_tracks_content():
    base = [
        {
            "id": "id-1",
            "rule_id": "BUD-107",
            "severity": "medium",
            "title": "标题",
            "message": "说明",
            "evidence": [{"page": 3}, {"page": 2}],
        }
    ]
    renamed = [{**base[0], "id": "id-2"}]
    assert result_fingerprint(base) == result_fingerprint(renamed)
    changed = [{**base[0], "message": "另一个说明"}]
    assert result_fingerprint(base) != result_fingerprint(changed)


def test_collect_job_marks_missing_status_json(tmp_path: Path):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    row = collect_job(upload_root, _record("a" * 64, "job-x"))
    assert row["status_json_present"] is False
    assert row["findings_count"] == 0
    assert row["result_fingerprint"] == ""


def test_collect_job_marks_revision_dir_and_pointer(tmp_path: Path):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    _write_status(
        upload_root,
        "job-a",
        {"status": "done", "report_kind": "budget", "analysis_revision": "rev-1"},
    )
    versions = upload_root / "job-a" / "analysis_versions"
    (versions / "rev-1").mkdir(parents=True)
    (versions / "rev-1" / "status.json").write_text("{}", encoding="utf-8")
    (versions / "current.json").write_text('{"revision_id": "rev-1"}', encoding="utf-8")
    row = collect_job(upload_root, _record("a" * 64, "job-a"))
    assert row["revision_dir_present"] == "yes"
    assert row["current_pointer_matches"] == "yes"


def test_build_freeze_flags_snapshot_and_db_mismatch(tmp_path: Path):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    _write_status(
        upload_root,
        "job-a",
        {
            "status": "review_required",
            "report_kind": "budget",
            "analysis_revision": "rev-1",
            "expected_current_fact_revision_id": "rev-1",
            "result": {
                "rule_findings": [
                    {
                        "id": "x",
                        "rule_id": "BUD-107",
                        "severity": "medium",
                        "title": "t",
                        "message": "m",
                        "evidence": [{"page": 1}],
                    }
                ]
            },
            "review_reasons": [
                {
                    "code": "rules_insufficient_data",
                    "unresolved_rules": [{"rule_id": "BUD-107"}, {"rule_id": "CMM-001"}],
                }
            ],
        },
    )
    checkpoint = _write_checkpoint(tmp_path, [_record("a" * 64, "job-a")])
    db_rows = {
        "job-a": {
            "status": "review_required",
            "analysis_revision": "rev-2",
            "current_fact_revision_id": "rev-2",
        }
    }
    summary, rows = build_freeze(checkpoint, upload_root, db_rows=db_rows)
    assert summary["selected_jobs"] == 1
    assert summary["fact_snapshot_missing"] == 1
    assert summary["version_fact_snapshot_missing"] == 1
    assert summary["revision_dir_missing"] == 1
    assert summary["current_pointer_mismatch"] == 1
    assert summary["db"]["status_mismatch"] == 0
    assert summary["db"]["fact_revision_mismatch"] == 1
    assert rows[0]["findings_count"] == 1
    assert rows[0]["unresolved_rule_ids"] == "BUD-107;CMM-001"
    assert rows[0]["review_reason_codes"] == "rules_insufficient_data"


def test_write_outputs_csv_has_expected_columns(tmp_path: Path):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    checkpoint = _write_checkpoint(tmp_path, [_record("a" * 64, "job-a")])
    summary, rows = build_freeze(checkpoint, upload_root)
    out = tmp_path / "out"
    write_outputs(out, summary, rows)
    assert (out / "wp05_batch_freeze.json").exists()
    with (out / "wp05_batch_selection.csv").open(encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert tuple(reader.fieldnames or ()) == CSV_COLUMNS
        assert len(list(reader)) == 1


def test_build_freeze_does_not_require_database(tmp_path: Path):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    checkpoint = _write_checkpoint(tmp_path, [_record("a" * 64, "job-a")])
    summary, _ = build_freeze(checkpoint, upload_root)
    assert summary["db"]["queried"] is False
    assert summary["db"]["missing_jobs"] is None


@pytest.mark.parametrize("status", ["failed", "pending_org", "duplicate"])
def test_non_uploaded_statuses_are_excluded(tmp_path: Path, status: str):
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    checkpoint = _write_checkpoint(tmp_path, [_record("a" * 64, "job-a", status=status)])
    summary, rows = build_freeze(checkpoint, upload_root)
    assert summary["selected_jobs"] == 0
    assert rows == []
