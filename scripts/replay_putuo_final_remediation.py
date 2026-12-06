#!/usr/bin/env python3
"""仅在新目录中冻结并回放决算候选，读取原件前核对冻结指纹。"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fingerprint(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def revision():
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


def freeze(root, source, output):
    manifest = read_json(source / "manifest.json")
    if len(manifest) != 373 or len({item["job_id"] for item in manifest}) != len(manifest):
        raise ValueError("材料清单不是373个唯一任务")
    shutil.copy2(source / "manifest.json", output / "manifest.json")
    for name in ("rule_check_hits_final.csv", "ai_issues.csv", "ai_only.csv", "rule_issues.csv",
                 "term_variants_clean.json", "final_report.md", "verification_round1.md",
                 "verification_round2_and_rule_gap.md"):
        shutil.copy2(source / "analysis" / name, output / name)
    shutil.copytree(source / "analysis" / "整改方案_2026年12月", output / "plan")
    (output / "old").mkdir()
    (output / "text_cache").mkdir()
    identities = []
    for item in manifest:
        job = item["job_id"]
        receipt = output / "old" / f"{job}.json"
        cache = output / "text_cache" / f"{job}.json"
        shutil.copy2(source / f"{job}.json", receipt)
        shutil.copy2(source / "analysis" / "text_cache" / cache.name, cache)
        old = read_json(receipt)
        public_path = root / item["pdf"]
        historical_path = public_path.with_name(old["filename"])
        identities.append({
            **item,
            "pdf_sha256": fingerprint(public_path),
            "public_pages": len(read_json(cache)["pages"]),
            "historical_pdf": str(historical_path.relative_to(root)),
            "historical_pdf_sha256": fingerprint(historical_path),
            "historical_pages": old["pages"],
            "old_analysis_revision": old.get("analysis_revision"),
            "old_output_sha256": fingerprint(receipt),
            "page_cache_sha256": fingerprint(cache),
        })
    write_json(output / "identities.json", identities)
    with (output / "rule_check_hits_final.csv").open(encoding="utf-8-sig", newline="") as handle:
        hits = list(csv.DictReader(handle))
    write_json(output / "freeze.json", {
        "initial_branch_base": revision(),
        "documents": len(identities),
        "organizations": len({item["organization"] for item in identities}),
        "scan_rows": len(hits),
        "source_artifacts_sha256": {
            str(path.relative_to(output)): fingerprint(path)
            for path in [*output.glob("*.*"), *(output / "plan").glob("*.md")]
        },
    })


def replay(root, frozen, output, rules_only, targets, recorded_ai, compare, structured):
    import pdfplumber

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.engine.pipeline import build_document, build_issues_payload
    from src.engine.rule_registry import select_rules
    from src.services.pdf_page_extract import extract_tables_from_page, extract_visible_text_from_page

    from src.engine.fact_context import build_fact_context_from_artifact
    from src.services.document_profile_resolver import resolve_document_profile
    from src.services.evidence_guard import apply_evidence_completeness
    from src.services.pdf_parser import PDFParser
    from src.services.final_ai_noise import FinalNoiseReview
    from src.services.review_source_grouping import compile_grouping, grouped_result
    from src.services.rule_source_binding import (
        bind_ai_literal_sources, bind_rule_sources, verify_bound_ai_locations, verify_bound_rule_locations,
    )

    code_revision = revision()
    comparison_rules_only = bool(compare and read_json(compare / "run.json").get("rules_only"))
    counts = Counter()
    failures = []
    results = {}
    differences = []
    recorded_findings = {}
    fact_contexts = 0
    artifact_errors = []
    rules = [rule for rule in select_rules("final")
             if rule.code.startswith("N-") or rule.code in {"CMM-020", "CMM-022", "V33-005"}] if rules_only else None
    for item in read_json(frozen / "identities.json"):
        job = item["job_id"]
        if targets and job not in targets:
            continue
        start = time.monotonic()
        try:
            pdf_path = root / item["pdf"]
            if item["pdf_sha256"] != fingerprint(pdf_path):
                raise ValueError("原件指纹与冻结批次不一致")
            with pdfplumber.open(pdf_path) as pdf:
                pages = [extract_visible_text_from_page(page) for page in pdf.pages]
                tables = [extract_tables_from_page(page) for page in pdf.pages]
                artifact = None
                if structured:
                    try:
                        artifact = PDFParser(None).build_parse_artifact_from_handle(pdf, file_hash=item["pdf_sha256"])
                    except Exception as err:
                        artifact_errors.append({"job": job, "error": f"{type(err).__name__}: {err}"})
            document = build_document(str(pdf_path), pages, tables, pdf_path.stat().st_size)
            document.document_profile = resolve_document_profile(path=str(pdf_path), page_texts=pages)
            document.parse_artifact = artifact
            if artifact is not None:
                document.fact_context = build_fact_context_from_artifact(
                    artifact, org_name=item["organization"], fiscal_year=item["fiscal_year"],
                    report_kind="final", doc_type=item["doc_type"], require_complete_identity=True,
                )
                fact_contexts += bool(document.fact_context)
            result = build_issues_payload(document, report_kind="final", rules=rules)
            payload = {
                "job": job, "organization": item["organization"],
                "pdf_sha256": item["pdf_sha256"], "pages": len(pages),
                "elapsed_s": round(time.monotonic() - start, 3),
                "findings": result["issues"]["all"], "outcomes": result["rule_execution_summary"],
                "fact_context": bool(document.fact_context),
            }
            if recorded_ai:
                old = read_json(frozen / "old" / f"{job}.json")
                old_pages, old_tables = pages, tables
                if item["historical_pdf_sha256"] != item["pdf_sha256"]:
                    historical_path = root / item["historical_pdf"]
                    if fingerprint(historical_path) != item["historical_pdf_sha256"]:
                        raise ValueError("历史运行输入指纹不一致")
                    with pdfplumber.open(historical_path) as historical:
                        old_pages = [extract_visible_text_from_page(page) for page in historical.pages]
                    old_tables = []
                retained, decisions = FinalNoiseReview(old_pages, old_tables).apply(old["ai_issues"])
                payload["recorded_ai_changes"] = decisions
                payload["recorded_ai_retained"] = len(retained)
                recorded_findings[job] = (old["ai_issues"], decisions)
                compatible = item["historical_pdf_sha256"] == item["pdf_sha256"]
                payload["recorded_ai_compatible_with_public_pdf"] = compatible
                joined = {
                    "rule_findings": payload["findings"], "ai_findings": retained if compatible else [],
                    "merged": {"merged_ids": [row["id"] for row in payload["findings"]],
                               "candidate_issue_ids": [row["id"] for row in retained] if compatible else []},
                }
                bind_rule_sources(joined, page_texts=pages, source_file_hash=item["pdf_sha256"],
                                  artifact=artifact, fact_context=document.fact_context,
                                  consumption=result.get("structured_consumption") or [])
                bind_ai_literal_sources(joined, page_texts=pages, source_file_hash=item["pdf_sha256"])
                verify_bound_rule_locations(joined, source_pdf_path=str(pdf_path))
                verify_bound_ai_locations(joined, source_pdf_path=str(pdf_path))
                payload["evidence"] = apply_evidence_completeness(
                    joined, document_page_count=len(pages), page_texts=pages,
                    source_file_hash=item["pdf_sha256"], source_pdf_path=str(pdf_path),
                )
                grouping = compile_grouping({
                    "report_kind": "final", "fiscal_year": item["fiscal_year"], "result": joined,
                    "job_id": job, "analysis_revision": code_revision,
                }, pdf_path)
                projected = grouped_result(joined, grouping)
                payload["grouping"] = grouping
                payload["review_projection"] = projected if grouping else None
            if compare:
                before = read_json(compare / f"{job}.json")["findings"]
                def key(row):
                    return row["rule_id"], (row.get("location") or {}).get("page")

                comparable = [row for row in payload["findings"]
                              if not comparison_rules_only or row["rule_id"].startswith("N-")
                              or row["rule_id"] in {"CMM-020", "CMM-022", "V33-005"}]
                old_counts, new_counts = Counter(map(key, before)), Counter(map(key, comparable))
                additions = [(rid, page, count) for (rid, page), count in (new_counts - old_counts).items()]
                removed = [(rid, page, count) for (rid, page), count in (old_counts - new_counts).items()]
                if additions or removed:
                    differences.append({"job": job, "added": additions, "removed": removed})
            write_json(output / f"{job}.json", payload)
            results[job] = payload
            counts.update(row["rule_id"] for row in payload["findings"])
            if len(results) % 25 == 0:
                print(f"已回放 {len(results)} 份", flush=True)
        except Exception as err:
            failures.append({"job": job, "error": f"{type(err).__name__}: {err}"})
    with (frozen / "rule_check_hits_final.csv").open(encoding="utf-8-sig", newline="") as handle:
        scan = list(csv.DictReader(handle))
    comparisons = []
    for row in scan:
        if row["job"] not in results:
            continue
        rule = row["rule"].removesuffix("b")
        matches = [item for item in results[row["job"]]["findings"]
                   if item["rule_id"] == rule and int(row["page"]) in
                   {item.get("page"), (item.get("location") or {}).get("page")}]
        comparisons.append({"baseline_scan": row, "candidate": matches})
    write_json(output / "p0_comparisons.json", comparisons)
    if compare:
        write_json(output / "stage_diff.json", differences)
    if recorded_ai:
        write_cohort_replay(frozen, output, recorded_findings)
    write_json(output / "run.json", {
        "revision": code_revision, "entry": "src.engine.pipeline.build_issues_payload",
        "rules_only": rules_only, "recorded_ai_only": recorded_ai,
        "prior_replay_revision": read_json(compare / "run.json").get("revision") if compare else None,
        "prior_replay_rules_only": comparison_rules_only,
        "structured_fact_contexts": fact_contexts, "artifact_errors": artifact_errors,
        "documents_completed": len(results), "failures": failures,
        "rules": dict(counts), "scan_rows_matched": sum(bool(row["candidate"]) for row in comparisons),
        "scan_rows_attempted": len(comparisons),
        "sum_local_extraction_rules_s": round(sum(row["elapsed_s"] for row in results.values()), 3),
    })


def write_cohort_replay(frozen, output, by_job):
    from src.services.final_ai_noise import literal_evidence, normalized
    from src.services.ai_issue_interpreter import saved_problem_kind

    with (frozen / "ai_only.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    definitions, fragments = [], []
    for line, row in enumerate(rows, 2):
        quote = normalized(row["quote"])
        if row["rule_id"].startswith("AI-TEXT") and "专业活动及辅助活动之外" in quote:
            pool = definitions
        elif ("增减原因" not in row["check_item"] and "跨段" in (row["check_item"] + row["title"])
              and "。" not in row["quote"]):
            pool = fragments
        else:
            continue
        if row["job"] not in by_job:
            continue
        source, decisions = by_job[row["job"]]
        indexed = [item for item in source if item["rule_id"] == row["rule_id"]
                   and str(literal_evidence(item)[0]) == row["page"]
                   and normalized(literal_evidence(item)[1]) == quote]
        all_ids = {item["id"] for item in indexed}
        actions = [decision for decision in decisions if decision["id"] in all_ids]
        pool.append({"baseline_csv_row": line, **row, "source_ids": sorted(all_ids),
                     "source_category": [saved_problem_kind(item) for item in indexed], "decisions": actions})
    write_json(output / "p1_cohorts.json", {"standard_definitions": definitions, "fragment_candidates": fragments})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--frozen", type=Path)
    parser.add_argument("--p0-only", action="store_true")
    parser.add_argument("--job", action="append", default=[])
    parser.add_argument("--recorded-ai", action="store_true")
    parser.add_argument("--structured", action="store_true")
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if (args.source is None) == (args.frozen is None):
        parser.error("须指定 --source 或 --frozen")
    args.output.mkdir(parents=True, exist_ok=False)
    if args.source:
        freeze(args.root.resolve(), args.source.resolve(), args.output.resolve())
    else:
        replay(args.root.resolve(), args.frozen.resolve(), args.output.resolve(), args.p0_only, args.job, args.recorded_ai, args.compare, args.structured)


if __name__ == "__main__":
    main()
