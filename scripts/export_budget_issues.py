#!/usr/bin/env python3
"""导出预算材料首轮检查的正式问题明细 CSV。

与决算导入的“全批次正式问题明细.csv”对齐：每行一条规则问题，保留
组织、年度、规则、严重度、标题、说明、页码与证据片段，便于业务筛选。

用法::

    .venv/bin/python scripts/export_budget_issues.py --output outputs/budget_import_20261204/预算正式问题明细.csv
"""

from __future__ import annotations

import argparse
import csv
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COLUMNS = [
    "任务ID", "源文件", "组织", "年度", "文种", "规则", "严重度", "标题",
    "说明", "页码", "证据", "检查项",
]


def _page_of(finding: dict) -> str:
    location = finding.get("location") or {}
    if location.get("page"):
        return str(location.get("page"))
    for evidence in finding.get("evidence") or []:
        if evidence.get("page"):
            return str(evidence.get("page"))
    return ""


def _evidence_of(finding: dict) -> str:
    for evidence in finding.get("evidence") or []:
        text = evidence.get("text") or evidence.get("quote") or evidence.get("text_snippet")
        if text:
            return str(text).replace("\n", " ")[:300]
    return ""


def _one(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    if data.get("report_kind") != "budget":
        return []
    if str(data.get("organization_name") or "") == "fixture" or "fixture" in str(data.get("filename") or "").lower():
        return []
    si = data.get("structured_ingest") or {}
    rows = []
    for finding in (data.get("result") or {}).get("rule_findings") or []:
        rows.append({
            "任务ID": data.get("job_id") or path.parent.name,
            "源文件": data.get("filename") or "",
            "组织": data.get("organization_name") or si.get("organization_name") or "",
            "年度": data.get("fiscal_year") or data.get("report_year") or si.get("fiscal_year") or "",
            "文种": data.get("doc_type") or "dept_budget",
            "规则": finding.get("rule_id") or "",
            "严重度": finding.get("severity") or "",
            "标题": finding.get("title") or "",
            "说明": (finding.get("message") or "").replace("\n", " "),
            "页码": _page_of(finding),
            "证据": _evidence_of(finding),
            "检查项": (finding.get("location") or {}).get("checklist_item") or "",
        })
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="导出预算正式问题明细 CSV")
    parser.add_argument("--upload-root", default="uploads")
    parser.add_argument("--output", default="outputs/budget_import_20261204/预算正式问题明细.csv")
    args = parser.parse_args()

    upload_root = (ROOT / args.upload_root).resolve()
    output = (ROOT / args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    paths = list(upload_root.glob("*/status.json"))
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for part in pool.map(_one, paths):
            rows.extend(part)
    rows.sort(key=lambda item: (str(item["组织"]), str(item["年度"]), item["规则"], item["源文件"]))
    with output.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps({"csv": str(output), "rows": len(rows)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
