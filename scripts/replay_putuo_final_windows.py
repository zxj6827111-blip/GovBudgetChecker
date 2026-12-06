#!/usr/bin/env python3
"""核对冻结专业回执和候选窗口。续跑验证通过本地模拟响应，不调用模型。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from collections import Counter
from pathlib import Path
import re
import sys
from unittest.mock import patch

from replay_putuo_final_remediation import fingerprint, read_json, revision, write_json

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.engine.final_sections import final_headings  # noqa: E402
from src.engine.ai.audit_contract import validate_audit_items  # noqa: E402
from src.engine.ai.extractor_client import AuditOutcome  # noqa: E402
from src.schemas.issues import AnalysisConfig, JobContext  # noqa: E402
from src.services.ai_findings import AIFindingsService  # noqa: E402
from src.services.ai_window_builder import final_audit_plan, uncovered_ranges  # noqa: E402
from src.services.pdf_page_extract import extract_visible_text_from_page  # noqa: E402

FINANCE = "6aee0b073d4f14d3549df36bea922ef9"
CONSTRUCTION = "4fe67b42d625dabc49412e57b6e9b2f4"
MISPLACED = "f11d1be735a6740ea9ceac382b8f2b70"
NORMAL = "ecc5782479c9d27ef0f58c29cad44572"


def texts(pdf):
    import pdfplumber

    with pdfplumber.open(pdf) as handle:
        return [extract_visible_text_from_page(page) for page in handle.pages]


def inspect_version(pdf, expected_hash, old=None):
    if fingerprint(pdf) != expected_hash:
        raise ValueError(f"输入 PDF 与冻结指纹不符 {pdf.name}")
    pages = texts(pdf)
    full, offsets, windows = final_audit_plan(pages)
    plan = {
        "file": str(pdf), "sha256": expected_hash, "physical_pages": len(pages),
        "chars": len(full), "windows": [window.to_dict(full) for window in windows],
        "uncovered_ranges": uncovered_ranges(windows, len(full)),
        "physical_pages_in_plan": sorted({p for window in windows for p in window.pages}),
    }
    if old:
        stored = old["coverage"]["windows"]
        plan["historical_window_hashes_matched"] = sum(
            window["text_sha1"] == hashlib.sha1(full[window["start"]:window["end"]].encode()).hexdigest()[:16]
            for window in stored
        )
        plan["historical_windows"] = len(stored)
        plan["historical_effective_specialty_calls"] = old["coverage"]["succeeded_calls"]
        plan["historical_planned_specialty_calls"] = old["coverage"]["planned_calls"]
    return pages, plan


async def replay_resume(pdf, pages, record, expected_hash):
    held = record["ai_issues"]
    original = held[7]
    # 带回一条已存结论，用于验证定向续跑不会把同一意见重复写入。
    replay_issue = {
        "problem_type": "grammar", "quote": original["evidence"][0]["quote"],
        "page": original["page_number"], "confidence": .95, "severity": "low",
        "suggestion": original["suggestion"],
    }
    requested = []

    async def fixture_once(text, context, specialty, *, attempt):
        requested.append({"specialty": specialty, "attempt": attempt,
                          "text_sha256": hashlib.sha256(text.encode()).hexdigest()})
        validated = validate_audit_items([replay_issue], window_text=text)
        return AuditOutcome(status=validated.status, issues=validated.accepted, specialty=specialty,
                            accepted_count=len(validated.accepted), rejected_count=len(validated.rejected),
                            rejection_reasons=validated.reasons, attempts=1)

    service = AIFindingsService(AnalysisConfig())
    context = JobContext(job_id=record["job_id"], pdf_path=str(pdf), page_texts=pages,
                         pages=len(pages), filesize=pdf.stat().st_size)
    with patch.object(service.ai_client, "audit_specialty_once", side_effect=fixture_once):
        replayed = await service.resume_failed_units(context, {**record, "pdf_sha256": expected_hash})
    if len(requested) != 1 or requested[0]["specialty"] != "narrative_consistency":
        raise AssertionError("续跑绕过了指定的未完成专业")
    return {
        "historical_status": record["coverage"]["status"], "source_note": "冻结原任务 + 模拟模型补跑响应",
        "actual_model_continuation": "未验证", "requested": requested,
        "original_retained_count": sum(item in replayed["ai_issues"] for item in held),
        "original_count": len(held), "duplicated_entries": len(replayed["ai_issues"]) - len(held),
        "after": replayed,
    }


def section_sample(root, identities):
    """用独立 PDF 文本提取对照标题页，保留未决边界供人工逐页复核。"""
    import pymupdf

    reference_labels = {
        "three_public": r"[“”\"]?三公[“”\"]?经费支出决算情况说明",
        "gov_fund": r"政府性基金预算财政拨款(?:收入)?支出决算情况说明",
        "capital": r"国有资本经营预算财政拨款(?:收入)?支出决算情况说明",
    }
    order = {MISPLACED: 0, NORMAL: 1}
    ordered = sorted(identities, key=lambda row: (order.get(row["job_id"], 2), row["job_id"]))
    results, excluded = [], []
    for row in ordered:
        pdf = root / row["pdf"]
        mirror = {}
        with pymupdf.open(pdf) as handle:
            for idx, page in enumerate(handle, 1):
                if idx <= 4:
                    continue
                compact = re.sub(r"\s+", "", page.get_text())
                for kind, label in reference_labels.items():
                    if re.search(label, compact):
                        mirror.setdefault(kind, []).append(idx)
        if len(mirror) != len(reference_labels):
            excluded.append({"job": row["job_id"], "organization": row["organization"],
                             "reference_extractor_pages": mirror})
            continue
        candidate = {heading.kind: heading for heading in final_headings(texts(pdf))}
        for kind, next_kind in [("three_public", "gov_fund"), ("gov_fund", "capital"),
                                ("capital", "performance")]:
            source = candidate.get(kind)
            next_source = candidate.get(next_kind)
            pages = mirror.get(kind) or []
            status = ("agreed" if len(pages) == 1 and source and source.page == pages[0] else "manual_review")
            results.append({
                "job": row["job_id"], "organization": row["organization"], "section": kind,
                "reference_extractor_pages": pages, "candidate_start_page": source.page if source else None,
                "candidate_end_at_next_heading": next_source.page if next_source else None,
                "candidate_range": [source.start, source.end] if source else None, "comparison": status,
            })
        if len(results) >= 30 * len(reference_labels):
            break
    return {"metric": "双 PDF 提取器标题页一致性，不代替人工标题与节末标注",
            "sample_documents": len({row["job"] for row in results}),
            "counts": dict(Counter(row["comparison"] for row in results)),
            "excluded_no_three_sections": excluded, "rows": results}


def run(root, frozen, output):
    identities = read_json(frozen / "identities.json")
    indexed = {item["job_id"]: item for item in identities}
    finance, construction = indexed[FINANCE], indexed[CONSTRUCTION]
    previous = read_json(frozen / "old" / f"{FINANCE}.json")
    _, historical = inspect_version(root / finance["historical_pdf"], finance["historical_pdf_sha256"], previous)
    _, public = inspect_version(root / finance["pdf"], finance["pdf_sha256"])
    construction_pdf = root / construction["pdf"]
    pages, construction_plan = inspect_version(construction_pdf, construction["pdf_sha256"])
    partial = read_json(frozen / "old" / f"{CONSTRUCTION}.json")
    receipt = asyncio.run(replay_resume(construction_pdf, pages, partial, construction["pdf_sha256"]))
    write_json(output / "finance_historical_125.json", historical)
    write_json(output / "finance_public_25.json", public)
    write_json(output / "construction_resume_27.json", {"window_plan": construction_plan, "replay": receipt})
    write_json(output / "section_sample_30.json", section_sample(root, identities))
    write_json(output / "run.json", {"revision": revision(), "provider_requests": 0,
                                    "historical_raw_rejected_quote_available": False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--frozen", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    run(args.root.resolve(), args.frozen.resolve(), args.output.resolve())


if __name__ == "__main__":
    main()
