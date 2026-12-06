#!/usr/bin/env python3
"""汇总预算导入与首轮检查结果，生成 Markdown + JSON 报告。

数据来源
--------
- ``outputs/budget_import_<日期>/checkpoint.jsonl``：逐文件导入状态
- ``outputs/budget_import_<日期>/pending_org.csv``：归属未决清单
- PostgreSQL ``analysis_jobs``：任务状态
- ``uploads/<job>/job_summary.json``：每份材料的检查结论（小文件）

用法::

    .venv/bin/python scripts/budget_analysis_report.py --output-dir outputs/budget_import_20261204
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def _db_counts() -> dict:
    import asyncpg

    async def _run():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            rows = await conn.fetch(
                "SELECT status, count(*) AS n FROM analysis_jobs "
                "WHERE summary_report_kind='budget' GROUP BY status"
            )
            total = await conn.fetchval(
                "SELECT count(*) FROM analysis_jobs WHERE summary_report_kind='budget'"
            )
            return {row["status"]: int(row["n"]) for row in rows}, int(total)
        finally:
            await conn.close()

    return asyncio.run(_run())


def _checkpoint_stats(path: Path) -> dict:
    latest: dict[str, dict] = {}
    if path.exists():
        for line in path.open("r", encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item.get("sha"):
                latest[item["sha"]] = item
    counts = collections.Counter(str(item.get("status") or "") for item in latest.values())
    return {"files": len(latest), "status": dict(counts)}


def _summary_stats(upload_root: Path, max_docs: int = 0) -> dict:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    status = collections.Counter()
    conclusion = collections.Counter()
    severity = collections.Counter()
    rules = collections.Counter()
    unresolved = collections.Counter()
    table_recognition = collections.Counter()
    docs = 0
    issue_total = 0
    paths = list(upload_root.glob("*/status.json"))
    if max_docs:
        paths = paths[:max_docs]

    def _one(path: Path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        if data.get("report_kind") != "budget":
            return None
        if str(data.get("organization_name") or "") == "fixture" or "fixture" in str(data.get("filename") or "").lower():
            return None
        findings = (data.get("result") or {}).get("rule_findings") or []
        unresolved_ids = [
            str(item.get("rule_id") or "")
            for reason in data.get("review_reasons") or []
            for item in reason.get("unresolved_rules") or []
        ]
        si = data.get("structured_ingest") or {}
        return {
            "status": str(data.get("status") or ""),
            "conclusion": str(data.get("analysis_conclusion") or ""),
            "findings": findings,
            "unresolved": unresolved_ids,
            "tables": (si.get("recognized_tables"), si.get("tables_count")),
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        for result in pool.map(_one, paths):
            if result is None:
                continue
            docs += 1
            status[result["status"]] += 1
            conclusion[result["conclusion"]] += 1
            for finding in result["findings"]:
                issue_total += 1
                severity[str(finding.get("severity") or "")] += 1
                rules[str(finding.get("rule_id") or "")] += 1
            for rule_id in result["unresolved"]:
                unresolved[rule_id] += 1
            table_recognition[result["tables"]] += 1
    return {
        "documents": docs,
        "issue_total": issue_total,
        "status": dict(status),
        "conclusion": dict(conclusion),
        "severity": dict(severity),
        "top_rules": rules.most_common(30),
        "unresolved_rules": unresolved.most_common(30),
        "table_recognition": {f"{k[0]}/{k[1]}": v for k, v in table_recognition.most_common(15)},
    }


def _render(report: dict) -> str:
    lines = [
        "# 预算材料导入与首轮检查报告",
        "",
        f"- 导入批次：{report['import_dir']}",
        f"- 扫描/登记：{report['checkpoint']['files']} 份",
        f"- 导入状态：{json.dumps(report['checkpoint']['status'], ensure_ascii=False)}",
        f"- 归属未决：{report['pending_org']} 份（见 pending_org.csv）",
        "",
        "## 分析任务状态",
        "",
        f"- 预算任务总数：{report['analysis_total']}",
    ]
    for key, value in sorted(report["analysis_db"].items(), key=lambda x: -x[1]):
        lines.append(f"- {key}: {value}")
    lines += [
        "",
        "## 已出结论材料",
        "",
        f"- 份数：{report['summary']['documents']}",
        f"- 正式问题合计：{report['summary']['issue_total']}",
        f"- 严重度：{json.dumps(report['summary']['severity'], ensure_ascii=False)}",
        f"- 结论：{json.dumps(report['summary']['conclusion'], ensure_ascii=False)}",
        f"- 表识别分布（识别数/表数）：{json.dumps(report['summary']['table_recognition'], ensure_ascii=False)}",
        "",
        "### 高频规则",
        "",
        "| 规则 | 问题数 |",
        "| --- | ---: |",
    ]
    for rule, count in report["summary"]["top_rules"]:
        lines.append(f"| {rule} | {count} |")
    lines += ["", "### 待核规则（unresolved）", "", "| 规则 | 材料数 |", "| --- | ---: |"]
    for rule, count in report["summary"]["unresolved_rules"]:
        lines.append(f"| {rule} | {count} |")
    lines += ["", "## 本轮规则补强", ""]
    lines += [f"- {item}" for item in report["fixes"]]
    lines += [
        "",
        "## 说明",
        "",
        "- 本报告统计 status.json 中已产出结论的预算材料，已排除 fixture 测试件。",
        "- 归属未决清单未自动猜组织，需按原件封面或主管部门人工确认后再导入。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="预算导入与检查汇总报告")
    parser.add_argument("--output-dir", default="outputs/budget_import_20261204")
    parser.add_argument("--upload-root", default="uploads")
    parser.add_argument("--max-docs", type=int, default=0, help="只统计前 N 份（调试用）")
    args = parser.parse_args()

    output_dir = (ROOT / args.output_dir).resolve()
    upload_root = (ROOT / args.upload_root).resolve()
    pending_path = output_dir / "pending_org_all.csv"
    if not pending_path.exists():
        pending_path = output_dir / "pending_org.csv"
    pending = 0
    if pending_path.exists():
        pending = max(0, sum(1 for _ in pending_path.open(encoding="utf-8-sig")) - 1)

    analysis_db, analysis_total = _db_counts()
    report = {
        "import_dir": str(output_dir.relative_to(ROOT)),
        "checkpoint": _checkpoint_stats(output_dir / "checkpoint.jsonl"),
        "pending_org": pending,
        "analysis_db": analysis_db,
        "analysis_total": analysis_total,
        "summary": _summary_stats(upload_root, max_docs=args.max_docs),
        "fixes": [
            "三公说明“无公务用车购置及运行费/无公务接待费”等明示零值纳入勾稽，CMM-001/BUD-104/BUD-107/BUD-115 不再整批转人工。",
            "预算说明只写到“类”的科目名称（“一般公共服务支出”科目157万元）可回查 T5 类级条目，BUD-109 不再整批取数不足。",
            "构成项“事业收入为0/政府性基金拨款支出预算为0”省略单位时按 0 参与加总，CMM-024 不再报金额格式无效。",
            "“0万元，比上年增加0万元”按零增长处理，CMM-005 不再记解析异常。",
            "CMM-006 支持“其中”分项绑定、内层分项展开和同资金范围一致候选，减少整批转人工。",
            "BUD-003 排除金额/小数位/政策引用误判，并优先采用材料画像确认的报告年度。",
            "批量导入改为“先登记、后定速入队”，上传阶段从每份约 15 秒降到不足 1 秒。",
            "uploads 历史副本按“当前+上一版”保留，2026-12-04 实测释放约 96 GiB。",
        ],
    }
    json_path = output_dir / "budget_analysis_report.json"
    md_path = output_dir / "预算导入与检查报告.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_render(report), encoding="utf-8")
    print(json.dumps({"json": str(json_path), "markdown": str(md_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
