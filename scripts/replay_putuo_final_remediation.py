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


def replay(root, frozen, output, rules_only, targets):
    import pdfplumber

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.engine.pipeline import build_document, build_issues_payload
    from src.engine.rule_registry import select_rules
    from src.services.pdf_page_extract import extract_tables_from_page, extract_visible_text_from_page

    code_revision = revision()
    counts = Counter()
    failures = []
    results = {}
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
            document = build_document(str(pdf_path), pages, tables, pdf_path.stat().st_size)
            result = build_issues_payload(document, report_kind="final", rules=rules)
            payload = {
                "job": job, "organization": item["organization"],
                "pdf_sha256": item["pdf_sha256"], "pages": len(pages),
                "elapsed_s": round(time.monotonic() - start, 3),
                "findings": result["issues"]["all"], "outcomes": result["rule_execution_summary"],
            }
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
    write_json(output / "run.json", {
        "revision": code_revision, "entry": "src.engine.pipeline.build_issues_payload",
        "rules_only": rules_only, "documents_completed": len(results), "failures": failures,
        "rules": dict(counts), "scan_rows_matched": sum(bool(row["candidate"]) for row in comparisons),
        "scan_rows_attempted": len(comparisons),
        "sum_local_extraction_rules_s": round(sum(row["elapsed_s"] for row in results.values()), 3),
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--frozen", type=Path)
    parser.add_argument("--p0-only", action="store_true")
    parser.add_argument("--job", action="append", default=[])
    args = parser.parse_args()
    if (args.source is None) == (args.frozen is None):
        parser.error("须指定 --source 或 --frozen")
    args.output.mkdir(parents=True, exist_ok=False)
    if args.source:
        freeze(args.root.resolve(), args.source.resolve(), args.output.resolve())
    else:
        replay(args.root.resolve(), args.frozen.resolve(), args.output.resolve(), args.p0_only, args.job)


if __name__ == "__main__":
    main()
