"""复核清单的当前版本、代际、授权与未知计数边界。"""

import re
from datetime import datetime, timezone

import pytest

from src.db.migrations import MIGRATIONS
from src.services import review_lifecycle_service as lifecycle
from src.services.material_detail_query_service import (
    _NUMERIC_GUARD, _RUN_SUMMARY_METADATA_PROJECTION, _STRUCTURED_VERSION_JSON_PATH,
)
from src.services.review_context_query import ReviewAnalysis
from src.services.review_worklist_query import ReviewWorklistFilters
from src.services.review_worklist_service import (
    clear_worklist_summary_cache,
    load_review_worklist,
    load_review_worklist_page,
)


def analysis(**updates):
    values = dict(job_uuid="current", analysis_revision=2, document_version_id=12, completed=True,
                  result_row={"ai_findings": [], "rule_findings": [], "merged_result": {}},
                  result_meta={}, structured_ingest={})
    values.update(updates)
    return ReviewAnalysis(**values)


def session(**updates):
    values = dict(slot_id="slot", review_session_id="session", document_version_id=12,
                  analysis_job_uuid="current", analysis_basis_token="current:2", status="completed")
    values.update(updates)
    return values


@pytest.fixture(autouse=True)
def isolated_decisions(monkeypatch):
    monkeypatch.setattr(lifecycle, "_issue_decision_snapshot", lambda _: {"decisions": {}, "ignored_issue_ids": []})


@pytest.mark.parametrize("history,expected", [
    ([], "pending"), ([session()], "completed"), ([session(status="in_progress")], "in_progress"),
    ([session(analysis_basis_token="current:1")], "invalidated"),
    ([session(document_version_id=11)], "invalidated"),
    ([session(analysis_job_uuid="other")], "invalidated"),
    ([session(status="invalidated")], "invalidated"),
])
def test_current_review_status_is_bound_to_version_and_generation(history, expected):
    result = lifecycle.build_worklist_review_summary({"slot_id": "slot"}, analysis(), history, [])
    assert result["review_status"] == expected
    assert result["pending_checks"] is None


def test_unfinished_analysis_does_not_inherit_completed_review_or_zero_counts():
    result = lifecycle.build_worklist_review_summary({"slot_id": "slot"}, analysis(completed=False), [session()], [])
    assert result["review_status"] == "waiting_analysis"
    assert result["pending_findings"] is None
    assert result["pending_checks"] is None


@pytest.mark.asyncio
async def test_batch_worklist_deduplicates_runs_and_keeps_only_unlinked_history():
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    base = dict(slot_id="slot", current_document_version_id=12, document_version_id=12,
                subject_org_id="unit", subject_org_name="单位", department_name="部门", fiscal_year=2026,
                report_kind="budget", original_filename="预算.pdf", metadata={}, status="done", result_id=1,
                ai_findings=[], rule_findings=[], merged_result={}, history=[], started_at=now,
                completed_at=now, created_at=now, updated_at=now)
    calls = []
    light = {key: value for key, value in base.items()
             if key not in {"metadata", "ai_findings", "rule_findings", "merged_result"}}

    class Connection:
        async def fetch(self, sql, *params):
            calls.append((sql, params))
            if "WITH visible_slots" in sql:
                assert params == (["unit"],)
                assert "subject_org_id = ANY" in sql
                assert "current_document_version_id" in sql
                # 第一段只取挑选当前运行的轻量列，不碰 metadata 与结论。
                assert "metadata" not in sql and "findings" not in sql
                return [dict(light, id=1, job_uuid="old", analysis_revision=1), dict(light, id=2, job_uuid="current", analysis_revision=2)]
            if "WHERE j.id = ANY" in sql:
                assert params == ([2],), "只取当前运行的结论，非当前运行不传输"
                return [dict(id=2, status="done", analysis_revision=2, metadata={}, result_id=1,
                             ai_findings=[], rule_findings=[], merged_result={})]
            if "WHERE j.job_uuid = ANY" in sql:
                return [{"job_uuid": "old"}, {"job_uuid": "current"}]
            raise AssertionError("Unexpected query")

    data = await load_review_worklist(Connection(), jobs=[
        {"job_id": "old", "status": "done"}, {"job_id": "current", "status": "review_required"},
        {"job_id": "legacy", "status": "done"}, {"job_id": "failed", "status": "error"},
    ], visible_org_ids=["unit"], job_accessible=lambda _: True, viewer="reviewer")
    assert [(item.job_id, item.review_status) for item in data.items] == [("current", "pending"), ("legacy", "history_only")]
    assert data.pending_total == 1
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_job_denial_excludes_slot_even_when_material_is_visible():
    class Connection:
        async def fetch(self, sql, *params):
            return [dict(slot_id="slot", id=1, job_uuid="denied", history=[])]
    data = await load_review_worklist(Connection(), jobs=[], visible_org_ids=None,
                                    job_accessible=lambda _: False, viewer="reviewer")
    assert data.items == []
    assert data.pending_total == 0


@pytest.mark.asyncio
async def test_current_run_fields_come_from_one_statement_and_vanished_runs_are_skipped():
    """两段之间恰好重新分析：状态、代际与结论都取第二段，不拼出新旧混杂的一行。"""
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    light = dict(current_document_version_id=12, document_version_id=12, history=[], started_at=now,
                 completed_at=now, created_at=now, updated_at=now, result_id=None, status="processing",
                 analysis_revision=1)

    class Connection:
        async def fetch(self, sql, *params):
            if "WITH visible_slots" in sql:
                return [dict(light, slot_id="fresh", id=1, job_uuid="fresh"),
                        dict(light, slot_id="gone", id=2, job_uuid="gone")]
            if "WHERE j.id = ANY" in sql:
                assert sorted(params[0]) == [1, 2]
                return [dict(id=1, status="done", analysis_revision=2, metadata={}, result_id=7,
                             ai_findings=[], rule_findings=[], merged_result={})]
            raise AssertionError("Unexpected query")

    data = await load_review_worklist(Connection(), jobs=[], visible_org_ids=None,
                                      job_accessible=lambda _: True, viewer="reviewer")
    assert [(item.slot_id, item.review_status, item.pending_findings) for item in data.items] == [("fresh", "pending", 0)]


def test_lookup_columns_match_the_expressions_they_replace():
    """生成列与原关联表达式、清单投影键逐字一致；改其一必须同步改迁移。"""
    migration = next(item for item in MIGRATIONS if item["id"] == "2026-10-22_0038_analysis_job_lookup_columns")
    ddl = " ".join(" ".join(migration["sql"]).split())
    version_expr = f"CASE WHEN {_NUMERIC_GUARD} THEN {_STRUCTURED_VERSION_JSON_PATH}::numeric END".replace("j.metadata", "metadata")
    assert f"structured_document_version_id NUMERIC GENERATED ALWAYS AS ( {version_expr} ) STORED" in ddl
    assert "result_obligation_coverage JSONB GENERATED ALWAYS AS ( metadata -> 'result_meta' -> 'obligation_coverage' ) STORED" in ddl
    assert "structured_review_items JSONB GENERATED ALWAYS AS ( metadata -> 'structured_ingest' -> 'review_items' ) STORED" in ddl
    assert "ON analysis_jobs(structured_document_version_id)" in ddl
    projection = " ".join(_RUN_SUMMARY_METADATA_PROJECTION.split())
    assert "'obligation_coverage', j.result_obligation_coverage" in projection
    assert "'review_items', j.structured_review_items" in projection
    assert not re.search(r"j\.metadata\b", projection), "复核摘要不得再解开整列 metadata"


@pytest.mark.asyncio
async def test_worklist_summary_cache_hits_and_invalidates_on_fingerprint_or_session_change():
    clear_worklist_summary_cache()
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    fingerprint = "fp-1"
    history = []
    decisions = []
    q2_calls = 0

    class Connection:
        async def fetch(self, sql, *params):
            nonlocal q2_calls
            if "WITH visible_slots" in sql:
                return [dict(
                    slot_id="slot-1", current_document_version_id=12, document_version_id=12,
                    subject_org_id="unit", subject_org_name="单位", department_name="部门",
                    fiscal_year=2026, report_kind="budget", original_filename="预算.pdf",
                    id=2, job_uuid="current", status="done", analysis_revision=2,
                    analysis_result_fingerprint=fingerprint,
                    started_at=now, completed_at=now, created_at=now, updated_at=now,
                    result_id=10, history=list(history),
                )]
            if "FROM review_obligation_decisions" in sql:
                return list(decisions)
            if "WHERE j.id = ANY" in sql:
                q2_calls += 1
                return [dict(
                    id=2, status="done", analysis_revision=2,
                    analysis_result_fingerprint=fingerprint,
                    metadata={}, result_id=10, ai_findings=[], rule_findings=[], merged_result={},
                )]
            raise AssertionError(f"Unexpected query: {sql}")

    conn = Connection()
    first = await load_review_worklist(conn, jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert len(first.items) == 1 and q2_calls == 1

    # 同一连接第二次读取命中摘要缓存，不再查 Q2 大结果列。
    second = await load_review_worklist(conn, jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert len(second.items) == 1 and q2_calls == 1

    # 仅会话状态变化（如从 pending 进入 in_progress）不触发 Q2，review_status 立即刷新。
    history.append({
        "id": "sess-1", "slot_id": "slot-1", "document_version_id": 12,
        "analysis_job_uuid": "current", "analysis_basis_token": "current:2",
        "status": "in_progress", "started_by": "r", "started_at": now.isoformat(),
    })
    third = await load_review_worklist(conn, jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert third.items[0].review_status == "in_progress" and q2_calls == 1

    # 义务决定变化或结果指纹变化，均立即失效并重查 Q2。
    decisions.append({"review_session_id": "sess-1", "obligation_id": "OBL-1", "decision": "verified_ok"})
    await load_review_worklist(conn, jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert q2_calls == 2

    fingerprint = "fp-2"
    await load_review_worklist(conn, jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert q2_calls == 3


@pytest.mark.asyncio
async def test_worklist_counts_mode_skips_detail_and_decisions_queries():
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    queries = []

    class Connection:
        async def fetch(self, sql, *params):
            queries.append(sql)
            if "WITH visible_slots" in sql:
                return [
                    dict(
                        slot_id="s1", current_document_version_id=1, document_version_id=1,
                        subject_org_id="u1", subject_org_name="单位1", department_name="部门1",
                        fiscal_year=2026, report_kind="budget", original_filename="a.pdf",
                        id=1, job_uuid="j1", status="done", analysis_revision=1,
                        analysis_result_fingerprint="fp", started_at=now, completed_at=now,
                        created_at=now, updated_at=now, result_id=1, history=[],
                    ),
                    dict(
                        slot_id="s2", current_document_version_id=2, document_version_id=2,
                        subject_org_id="u2", subject_org_name="单位2", department_name="部门2",
                        fiscal_year=2025, report_kind="final", original_filename="b.pdf",
                        id=2, job_uuid="j2", status="processing", analysis_revision=1,
                        analysis_result_fingerprint=None, started_at=now, completed_at=None,
                        created_at=now, updated_at=now, result_id=None, history=[],
                    ),
                ]
            raise AssertionError(f"Unexpected query in counts mode: {sql}")

    data = await load_review_worklist(
        Connection(), jobs=[], visible_org_ids=None, job_accessible=lambda _: True,
        viewer="r", include_summary_counts=False,
    )
    assert len(queries) == 1
    assert data.pending_total == 1
    assert data.counts["pending"] == 1
    assert data.counts["waiting_analysis"] == 1


@pytest.mark.asyncio
async def test_worklist_page_hydrates_only_visible_page_rows():
    clear_worklist_summary_cache()
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    q2_requested_ids = []
    q1_rows = []
    for idx in range(30):
        q1_rows.append(dict(
            slot_id=f"slot-{idx:02d}",
            current_document_version_id=100 + idx,
            document_version_id=100 + idx,
            subject_org_id=f"org-{idx % 3}",
            subject_org_name=f"单位{idx % 3}",
            department_name="部门",
            fiscal_year=2026 if idx % 2 == 0 else 2025,
            report_kind="budget",
            original_filename=f"报告-{idx:02d}.pdf",
            id=1000 + idx,
            job_uuid=f"job-{idx:02d}",
            status="done",
            analysis_revision=1,
            analysis_result_fingerprint=f"fp-{idx}",
            started_at=now,
            completed_at=now,
            created_at=now,
            updated_at=now,
            result_id=2000 + idx,
            history=[{
                "id": f"sess-{idx:02d}", "slot_id": f"slot-{idx:02d}",
                "document_version_id": 100 + idx, "analysis_job_uuid": f"job-{idx:02d}",
                "analysis_basis_token": f"job-{idx:02d}:1",
                "status": "completed" if idx >= 20 else "in_progress" if idx == 0 else "pending",
                "started_by": "r", "started_at": now.isoformat(),
                "completed_by": "r" if idx >= 20 else None,
                "completed_at": now.isoformat() if idx >= 20 else None,
            }] if idx == 0 or idx >= 20 else [],
        ))

    class Connection:
        async def fetch(self, sql, *params):
            if "WITH visible_slots" in sql:
                return q1_rows
            if "FROM review_obligation_decisions" in sql:
                return []
            if "WHERE j.id = ANY" in sql:
                q2_requested_ids.extend(params[0])
                return [
                    dict(
                        id=jid, status="done", analysis_revision=1,
                        analysis_result_fingerprint=f"fp-{jid - 1000}",
                        metadata={}, result_id=jid + 1000,
                        ai_findings=[], rule_findings=[], merged_result={},
                    )
                    for jid in params[0]
                ]
            raise AssertionError(f"Unexpected query: {sql}")

    page_view = await load_review_worklist_page(
        Connection(), jobs=[], visible_org_ids=None, job_accessible=lambda _: True,
        viewer="r", filters=ReviewWorklistFilters(status="todo", year="2026"),
        page=1, page_size=5,
    )
    assert page_view["all_total"] == 30
    assert page_view["pending_total"] == 20
    assert page_view["total"] == 10  # 2026 年的待办条目共 10 条（idx 0,2,4,...,18）
    assert page_view["page_count"] == 2
    assert len(page_view["items"]) == 5
    assert len(q2_requested_ids) == 5, "只应为当前页 5 条回源 Q2 大字段"
    assert page_view["years"] == [2026, 2025]
    assert len(page_view["organizations"]) == 3
    assert page_view["last_review"]["job_id"] == "job-00"


@pytest.mark.asyncio
async def test_disk_cache_roundtrip_preserves_nested_signature_tuples(tmp_path, monkeypatch):
    from api import runtime
    from src.services import review_worklist_service as wsvc

    clear_worklist_summary_cache()
    disk_file = tmp_path / ".review_worklist_cache.json"
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(wsvc, "_disk_cache_path", lambda: disk_file)
    monkeypatch.setattr(wsvc, "_is_testing_env", lambda: False)
    monkeypatch.setattr(wsvc, "_cache_scope", lambda _conn: "pg")

    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    job_dir = tmp_path / "job-disk"
    job_dir.mkdir()
    (job_dir / "status.json").write_text("{}")
    (job_dir / "ignored_issues.json").write_text('{"issue_ids": []}')

    q2_calls = 0

    class Connection:
        async def fetch(self, sql, *params):
            nonlocal q2_calls
            if "WITH visible_slots" in sql:
                return [dict(
                    slot_id="slot-disk", current_document_version_id=12, document_version_id=12,
                    subject_org_id="unit", subject_org_name="单位", department_name="部门",
                    fiscal_year=2026, report_kind="budget", original_filename="预算.pdf",
                    id=2, job_uuid="job-disk", status="done", analysis_revision=2,
                    analysis_result_fingerprint="fp-disk",
                    started_at=now, completed_at=now, created_at=now, updated_at=now,
                    result_id=10, history=[{
                        "id": "sess-disk", "slot_id": "slot-disk", "document_version_id": 12,
                        "analysis_job_uuid": "job-disk", "analysis_basis_token": "job-disk:2",
                        "status": "in_progress", "started_by": "r", "started_at": now.isoformat(),
                    }],
                )]
            if "FROM review_obligation_decisions" in sql:
                return [{"review_session_id": "sess-disk", "obligation_id": "OBL-1", "decision": "verified_ok"}]
            if "WHERE j.id = ANY" in sql:
                q2_calls += 1
                return [dict(
                    id=2, status="done", analysis_revision=2,
                    analysis_result_fingerprint="fp-disk",
                    metadata={}, result_id=10, ai_findings=[], rule_findings=[], merged_result={},
                )]
            raise AssertionError(f"Unexpected query: {sql}")

    await load_review_worklist(Connection(), jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert q2_calls == 1 and disk_file.is_file()

    # 模拟进程重启：清空内存缓存，从磁盘 JSON 重载带嵌套 tuple 的签名后应 100% 命中缓存。
    clear_worklist_summary_cache()
    res = await load_review_worklist(Connection(), jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert len(res.items) == 1
    assert q2_calls == 1


@pytest.mark.asyncio
async def test_q1_processing_to_q2_done_caches_under_effective_post_merge_signature():
    clear_worklist_summary_cache()
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    q1_done = False
    q2_calls = 0

    class Connection:
        async def fetch(self, sql, *params):
            nonlocal q2_calls
            if "WITH visible_slots" in sql:
                return [dict(
                    slot_id="slot-trans", current_document_version_id=12, document_version_id=12,
                    subject_org_id="unit", subject_org_name="单位", department_name="部门",
                    fiscal_year=2026, report_kind="budget", original_filename="预算.pdf",
                    id=2, job_uuid="job-trans",
                    status="done" if q1_done else "processing",
                    analysis_revision=2,
                    analysis_result_fingerprint="fp-trans" if q1_done else None,
                    started_at=now, completed_at=now if q1_done else None,
                    created_at=now, updated_at=now,
                    result_id=10 if q1_done else None,
                    history=[{
                        "id": "sess-old", "slot_id": "slot-trans", "document_version_id": 12,
                        "analysis_job_uuid": "job-trans", "analysis_basis_token": "job-trans:1",
                        "status": "invalidated", "started_by": "r", "started_at": now.isoformat(),
                    }],
                )]
            if "FROM review_obligation_decisions" in sql:
                return [{"review_session_id": "sess-old", "obligation_id": "OBL-1", "decision": "verified_ok"}]
            if "WHERE j.id = ANY" in sql:
                q2_calls += 1
                return [dict(
                    id=2, status="done", analysis_revision=2,
                    analysis_result_fingerprint="fp-trans",
                    metadata={}, result_id=10, ai_findings=[], rule_findings=[], merged_result={},
                )]
            raise AssertionError(f"Unexpected query: {sql}")

    conn = Connection()
    first = await load_review_worklist(conn, jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert first.items[0].review_status == "invalidated" and q2_calls == 1

    # 下一轮 Q1 也已变成终态，必须直接命中上一步以合并后行写入的缓存（不重查 Q2）。
    q1_done = True
    second = await load_review_worklist(conn, jobs=[], visible_org_ids=None, job_accessible=lambda _: True, viewer="r")
    assert second.items[0].review_status == "invalidated" and q2_calls == 1


def test_review_worklist_filters_and_collects_by_natural_reporting_year():
    from src.schemas.review_worklist import ReviewWorklistData, ReviewWorklistItem
    from src.services.review_worklist_query import build_worklist_page_view

    items = [
        ReviewWorklistItem(
            item_id="slot:b26",
            slot_id="b26",
            job_id="jb26",
            fiscal_year=2026,
            reporting_year=2026,
            report_kind="budget",
            review_status="pending",
        ),
        ReviewWorklistItem(
            item_id="slot:f25",
            slot_id="f25",
            job_id="jf25",
            fiscal_year=2025,
            reporting_year=2026,
            report_kind="final",
            review_status="pending",
        ),
        ReviewWorklistItem(
            item_id="slot:f24",
            slot_id="f24",
            job_id="jf24",
            fiscal_year=2024,
            report_kind="final",
            review_status="pending",
        ),
    ]
    data = ReviewWorklistData(items=items, viewer="reviewer")
    view = build_worklist_page_view(data, ReviewWorklistFilters(status="todo", year="2026"))
    assert view["years"] == [2026, 2025]
    assert [item["job_id"] for item in view["items"]] == ["jb26", "jf25"]
    view_2025 = build_worklist_page_view(data, ReviewWorklistFilters(status="todo", year="2025"))
    assert [item["job_id"] for item in view_2025["items"]] == ["jf24"]
