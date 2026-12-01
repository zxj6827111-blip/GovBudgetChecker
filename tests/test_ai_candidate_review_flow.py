"""回归测试：方案 B 下大模型候选发现的后端归类、快照统计与导出收录闭环。"""

from __future__ import annotations

from types import SimpleNamespace

from src.schemas.review_report import build_review_report
from src.services.customer_report_export import ExportContext, collect_customer_cards
from src.services.material_report_query import frozen_confirmed_count
from src.services.review_problem_set import build_issue_counts, collect_review_problems
from src.services.supervision_query import confirmed_snapshot


def _build_sample_findings():
    rule_formal = {
        "id": "rule-1",
        "source": "rule",
        "rule_id": "V33-233",
        "severity": "high",
        "title": "一般公共预算财政拨款支出决算表多行勾稽不平",
        "message": "差额 0.02 万元。",
        "page_number": 16,
        "location": {"page": 16},
        "evidence": [{"page": 16, "text": "31287.24", "bbox": [10, 20, 30, 40], "location_level": "exact_cell", "verification_status": "verified"}],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    ai_high = {
        "id": "ai-1",
        "source": "ai",
        "rule_id": "AI-XSEC-004",
        "severity": "high",
        "title": "跨段同口径表述矛盾",
        "message": "国有资本经营预算基本支出与项目支出列示相反。",
        "page_number": 21,
        "location": {"page": 21},
        "evidence": [{"page": 21, "text": "国有资本经营预算 223", "bbox": [15, 25, 35, 45], "location_level": "exact_span", "verification_status": "verified"}],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    ai_low = {
        "id": "ai-2",
        "source": "ai",
        "rule_id": "AI-TEXT-002",
        "severity": "low",
        "title": "文字表述疑似错误",
        "message": "语句成分缺漏。",
        "page_number": 23,
        "location": {"page": 23},
        "evidence": [{"page": 23, "text": "预算数的主要原因：", "bbox": [12, 22, 32, 42], "location_level": "exact_span", "verification_status": "verified"}],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    ai_ignored = {
        "id": "ai-3",
        "source": "ai",
        "rule_id": "AI-DOC-001",
        "severity": "medium",
        "title": "部门/单位文种表述错误",
        "message": "示例误报项。",
        "page_number": 6,
        "location": {"page": 6},
        "evidence": [{"page": 6, "text": "部门预算", "bbox": [11, 21, 31, 41], "location_level": "exact_span", "verification_status": "verified"}],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    merged = {
        "merge_policy_version": "fact-check-relation-v1",
        "merged_ids": ["rule-1"],
        "candidate_issue_ids": ["ai-1", "ai-2", "ai-3"],
        "manual_review_issue_ids": [],
    }
    return rule_formal, [ai_high, ai_low, ai_ignored], merged


def test_ai_candidates_do_not_block_gate_but_enter_confirmed_snapshot() -> None:
    rule_formal, ai_items, merged = _build_sample_findings()
    problems = collect_review_problems(
        job_uuid="job-ai-flow",
        ai_findings=ai_items,
        rule_findings=[rule_formal],
        merged_result=merged,
    )
    by_id = {p.issue_id: p for p in problems}

    assert by_id["rule-1"].is_formal is True
    assert by_id["rule-1"].is_blocking_candidate is True
    assert by_id["rule-1"].is_ai_candidate is False

    for ai_id in ("ai-1", "ai-2", "ai-3"):
        assert by_id[ai_id].is_formal is False
        assert by_id[ai_id].is_blocking_candidate is False
        assert by_id[ai_id].is_ai_candidate is True
        assert by_id[ai_id].finding_source == "ai"

    # 门禁 5 桶计数只包含正式规则问题；AI 候选不阻塞完成复核。
    decisions = {
        "rule-1": "confirmed",
        "ai-1": "confirmed",
        "ai-2": "in_package",
        "ai-3": "no_issue",
    }
    counts = build_issue_counts(problems, decisions)
    assert counts == {
        "total": 1,
        "confirmed": 1,
        "no_issue": 0,
        "in_package": 0,
        "pending": 0,
        "needs_review": 0,
    }

    # confirmed_snapshot 必须收录人工显式确认/入包的 AI 候选（保留原严重度），排除误报与未处理项。
    snapshot = confirmed_snapshot(
        SimpleNamespace(problems=problems, decisions=decisions, obligation_decisions={})
    )
    snap_by_id = {item["issue_id"]: item for item in snapshot}
    assert set(snap_by_id.keys()) == {"rule-1", "ai-1", "ai-2"}
    assert snap_by_id["ai-1"]["severity"] == "high"
    assert snap_by_id["ai-2"]["severity"] == "low"


def test_frozen_confirmed_count_respects_confirmed_findings_length() -> None:
    assert frozen_confirmed_count({"confirmed": 2, "in_package": 1}) == 3
    assert frozen_confirmed_count({"confirmed": 1, "in_package": 0}, 3) == 3
    assert frozen_confirmed_count(None, 2) == 2
    assert frozen_confirmed_count({"confirmed": 2, "in_package": 0}, True) == 2  # type: ignore[arg-type]


def test_customer_export_includes_confirmed_ai_candidate_and_skips_unconfirmed() -> None:
    rule_formal, ai_items, merged = _build_sample_findings()
    payload = {
        "job_id": "job-ai-export",
        "status": "done",
        "review_status": "completed",
        "result": {
            "ai_findings": ai_items,
            "rule_findings": [rule_formal],
            "merged": merged,
        },
        "human_decisions": [
            {"issue_id": "rule-1", "status": "confirmed"},
            {"issue_id": "ai-1", "status": "confirmed", "note": "人工核对确系写反"},
            {"issue_id": "ai-3", "status": "no_issue"},
            # ai-2 保持未确认/未表态
        ],
    }
    payload["review_report"] = build_review_report(payload)
    ctx = ExportContext(
        job_id="job-ai-export",
        org_name="上海市普陀区人力资源和社会保障局",
        fiscal_year=2025,
        report_kind="final",
        subject_level="department",
        region_short="普陀区",
        filename="人社局2025决算.pdf",
    )
    cards = collect_customer_cards(payload, ctx)
    exported_ids = [(c["kind"], c["raw_issue"]["id"]) for c in cards]

    assert ("issue", "rule-1") in exported_ids
    assert ("issue", "ai-1") in exported_ids
    assert all(issue_id not in {"ai-2", "ai-3"} for _, issue_id in exported_ids)
    ai_card = next(c for c in cards if c["raw_issue"]["id"] == "ai-1")
    assert ai_card["raw_issue"]["severity"] == "high"
    assert "人工核对确系写反" in ai_card["advice"]
