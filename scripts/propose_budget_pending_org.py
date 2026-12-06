#!/usr/bin/env python3
"""为预算归属未决清单生成“建议组织”对照（只读，不导入）。

预检拿不到封面主体时（扫描件、封面只写“上海市”、单位别名），不自动猜；
本脚本按“文件名主体 + 主管部门目录 + 部门/单位预算口径”做**精确名称**
回查组织目录，只输出建议供人工确认。

用法::

    .venv/bin/python scripts/propose_budget_pending_org.py
    .venv/bin/python scripts/propose_budget_pending_org.py --input outputs/.../pending_org.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_YEAR_RE = re.compile(r"20\d{2}\s*年?度?")
_SUFFIXES = (
    "部门预算公开", "单位预算公开", "部门预算", "单位预算", "预算公开",
    "财政项目支出绩效目标", "项目绩效目标汇总表", "绩效目标汇总表", "预算",
)
_NOISE = re.compile(r"[（(](?:部门|单位|本级)[)）]")


def _norm(value: str) -> str:
    text = _NOISE.sub("", str(value or ""))
    return re.sub(r"[\s“”\"'‘’（）()、，,。.·]", "", text)


def _subject(filename: str) -> str:
    stem = Path(filename).stem
    stem = _YEAR_RE.sub("", stem)
    for suffix in _SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="预算归属未决建议对照（只读）")
    parser.add_argument("--input", default="outputs/budget_import_20261204/pending_org.csv")
    parser.add_argument("--output", default="outputs/budget_import_20261204/pending_org_建议.csv")
    args = parser.parse_args()

    input_path = (ROOT / args.input).resolve()
    output_path = (ROOT / args.output).resolve()
    data = json.loads((ROOT / "data" / "organizations.json").read_text(encoding="utf-8"))
    orgs = data.get("organizations") if isinstance(data, dict) else data
    by_name: dict[str, list[dict]] = {}
    for org in orgs:
        by_name.setdefault(_norm(org.get("name", "")), []).append(org)

    rows = list(csv.DictReader(input_path.open(encoding="utf-8-sig")))
    out = []
    for row in rows:
        rel = row.get("相对路径") or ""
        filename = Path(rel).name
        subject = _subject(filename)
        kind = "unit" if ("单位预算" in filename or "单位预算" in rel) else (
            "department" if ("部门预算" in filename or "部门预算" in rel) else ""
        )
        folder = Path(rel).parent.name
        candidates = by_name.get(_norm(subject), [])
        proposed = []
        basis = ""
        if len(candidates) == 1:
            proposed = candidates
            basis = "文件名主体精确匹配"
        elif candidates:
            if kind:
                narrowed = [o for o in candidates if o.get("level") == kind]
                if len(narrowed) == 1:
                    proposed = narrowed
                    basis = f"文件名主体精确匹配并限定{kind}"
            if not proposed:
                # 同名部门/单位：取与主管部门目录同名的本级单位，或取部门。
                dept = next((o for o in candidates if o.get("level") == "department" and _norm(o.get("name")) == _norm(folder)), None)
                if kind == "department" and dept:
                    proposed = [dept]
                    basis = "文件名与主管部门同名，按部门预算取部门"
                elif kind == "unit":
                    unit = next((o for o in candidates if o.get("level") == "unit"), None)
                    if unit:
                        proposed = [unit]
                        basis = "同名部门/单位并存，按单位预算取单位记录"
        if not proposed:
            # 文件名主体未直接命中时，尝试“主管部门目录 + 文件名主体”的父子关系。
            parent = next((o for o in orgs if o.get("level") == "department" and _norm(o.get("name")) == _norm(folder)), None)
            if parent:
                child = next(
                    (o for o in orgs if o.get("parent_id") == parent.get("id") and _norm(o.get("name")) == _norm(subject)),
                    None,
                )
                if child:
                    proposed = [child]
                    basis = "主管部门目录下精确同名子单位"
        if proposed:
            target = proposed[0]
            out.append({
                **row,
                "建议组织ID": target.get("id"),
                "建议组织": target.get("name"),
                "建议层级": target.get("level"),
                "建议依据": basis,
            })
        else:
            out.append({**row, "建议组织ID": "", "建议组织": "", "建议层级": "", "建议依据": "未命中，需人工确认"})

    columns = list(rows[0].keys()) + ["建议组织ID", "建议组织", "建议层级", "建议依据"]
    with output_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        writer.writerows(out)
    solved = sum(1 for item in out if item["建议组织ID"])
    print(json.dumps({"rows": len(out), "suggested": solved, "csv": str(output_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
