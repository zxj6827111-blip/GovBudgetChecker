"""Tests for V4 customer-facing xlsx & clean_pdf exports after human review."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from api import runtime
from api.main import app
from src.services import disclosure_calendar
from src.services.customer_report_export import (
    build_customer_bundle_zip_bytes,
    build_customer_clean_pdf_bytes,
    build_customer_xlsx_bytes,
)

_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _create_sample_pdf(path: Path, pages_lines: List[List[str]], *, fontname: str = "helv") -> None:
    fitz = pytest.importorskip("pymupdf")
    doc = fitz.open()
    try:
        for lines in pages_lines:
            page = doc.new_page()
            y = 72
            for line in lines:
                page.insert_text((72, y), line, fontsize=11, fontname=fontname)
                y += 20
        doc.save(path)
    finally:
        doc.close()


def _draw_sample_table(page: Any, rows: list[list[str]], *, top: int = 140, column_width: int = 76) -> None:
    fitz = pytest.importorskip("pymupdf")
    for row_index, row in enumerate(rows):
        for col_index, text in enumerate(row):
            x, y = 30 + col_index * column_width, top + row_index * 23
            page.draw_rect(fitz.Rect(x, y, x + column_width, y + 23), width=0.5)
            fontsize = min(6.2, (column_width - 6) / max(len(text), 1))
            page.insert_text((x + 3, y + 15), text, fontsize=fontsize, fontname="china-s")


def _read_xlsx_sheets(xlsx_bytes: bytes) -> Dict[str, object]:
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as z:
        names = z.namelist()
        styles_xml = z.read("xl/styles.xml").decode("utf-8")
        wb_xml = ET.fromstring(z.read("xl/workbook.xml"))
        sheet_names = [el.attrib["name"] for el in wb_xml.findall(".//x:sheet", _NS)]

        ss: List[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si_el in ss_root.findall("x:si", _NS):
                ss.append("".join(t.text or "" for t in si_el.iter(f"{{{_NS['x']}}}t")))

        sheets = {}
        for idx, sname in enumerate(sheet_names, start=1):
            w_root = ET.fromstring(z.read(f"xl/worksheets/sheet{idx}.xml"))
            view_el = w_root.find(".//x:sheetView", _NS)
            merges = [m.attrib["ref"] for m in w_root.findall(".//x:mergeCell", _NS)]
            hyperlinks = [
                {
                    "ref": h.attrib.get("ref"),
                    "location": h.attrib.get("location"),
                    "r_id": h.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"),
                }
                for h in w_root.findall(".//x:hyperlink", _NS)
            ]
            row_heights = {}
            cells = {}
            for r_el in w_root.findall(".//x:row", _NS):
                rn = int(r_el.attrib["r"])
                if "ht" in r_el.attrib:
                    row_heights[rn] = float(r_el.attrib["ht"])
                for c_el in r_el.findall("x:c", _NS):
                    cr = c_el.attrib["r"]
                    ct = c_el.attrib.get("t")
                    v_el = c_el.find("x:v", _NS)
                    if v_el is not None and v_el.text is not None:
                        cells[cr] = ss[int(v_el.text)] if ct == "s" else v_el.text
                    else:
                        cells[cr] = ""
            sheets[sname] = {
                "cells": cells,
                "row_heights": row_heights,
                "merges": merges,
                "hyperlinks": hyperlinks,
                "zoom_scale": view_el.attrib.get("zoomScale") if view_el is not None else None,
                "show_gridlines": view_el.attrib.get("showGridLines") if view_el is not None else None,
            }

        media_files = [n for n in names if n.startswith("xl/media/") and n.endswith(".png")]
        return {
            "styles_xml": styles_xml,
            "sheet_names": sheet_names,
            "shared_strings": ss,
            "sheets": sheets,
            "media_files": media_files,
        }


def test_download_xlsx_respects_human_decisions_and_v4_visual_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(
        disclosure_calendar,
        "calendar_path",
        lambda: tmp_path / "empty-calendar.json",
    )

    job_id = "job-v4-xlsx-test"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    _create_sample_pdf(
        job_dir / "source.pdf",
        [
            ["2025年度部门决算", "上海市普陀区工商业联合会"],
            ["支出决算表", "2012802 一般行政管理事务 本年支出 321.96 万元"],
            ["三、支出决算情况说明", "其中：人员经费 48 万元；国内公务接待支出 0.23 万。"],
        ],
    )

    issue_confirmed = {
        "id": "ISS-CONFIRMED-1",
        "rule_id": "V33-241",
        "severity": "high",
        "title": "《支出决算表》科目 2012802 漏填项目支出栏",
        "message": "第2页《支出决算表》2012802 本年支出 321.96 万元，项目支出栏空白。；以下原件空白格按0参与计算：第2页 依据约定U-5-verified-blank-zero-20261108",
        "suggestion": "请在《支出决算表》项目支出列补填 321.96 万元。",
        "page_number": 2,
        "bbox": [72, 85, 360, 105],
        "obligation_ids": ["OBL-INTERNAL-T3-TOTAL"],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
        "evidence": [{"page": 2, "bbox": [72, 85, 360, 105], "text": "2012802 一般行政管理事务 本年支出 321.96 万元"}],
        "location": {"page": 2, "table": "支出决算表"},
    }
    issue_ignored = {
        "id": "ISS-IGNORED-2",
        "rule_id": "CMM-008",
        "severity": "medium",
        "title": "误报的模板残留项",
        "message": "该项已被人工判定为误报。",
        "page_number": 3,
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
        "evidence": [{"page": 3, "text": "人员经费 48 万元"}],
        "location": {"page": 3},
    }
    issue_verify = {
        "id": "ISS-VERIFY-3",
        "rule_id": "CMM-011",
        "severity": "medium",
        "title": "国内公务接待支出金额“0.23 万”漏写“元”字",
        "message": "第3页出现“0.23 万”，漏写“元”字。",
        "page_number": 3,
        "bbox": [72, 85, 320, 105],
        "obligation_ids": ["OBL-TEXT-AMOUNT-UNIT"],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
        "evidence": [{"page": 3, "bbox": [72, 85, 320, 105], "text": "国内公务接待支出 0.23 万"}],
        "location": {"page": 3},
    }
    tip_unconfirmed = {
        "id": "TIP-ROUND-4",
        "rule_id": "CMM-010",
        "severity": "info",
        "title": "四舍五入提示：差额 0.01 万元（仅供参考）",
        "message": "可能为显示取整误差，仅供参考。",
        "page_number": 3,
        "location": {"page": 3},
    }

    (job_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "done",
                "analysis_revision": "rev-v4-xlsx-1",
                "filename": "上海市普陀区工商业联合会2025年度部门决算公开.pdf",
                "organization_name": "上海市普陀区工商业联合会",
                "fiscal_year": 2025,
                "report_kind": "final",
                "doc_type": "dept_final",
                "saved_path": f"{job_id}/source.pdf",
                "source_url": "https://www.shpt.gov.cn/demo/2025.pdf",
                "published_at": "2026-08-06",
                "review_status": "completed",
                "result": {
                    "rule_findings": [issue_confirmed, issue_ignored, issue_verify],
                    "issues": [issue_confirmed, issue_ignored, issue_verify, tip_unconfirmed],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    client = TestClient(app)
    for iid, st, note in [
        ("ISS-CONFIRMED-1", "confirmed", "已电话沟通财务科核实"),
        ("ISS-IGNORED-2", "no_issue", "忽略理由：规则误报\n说明：原文合法"),
        ("ISS-VERIFY-3", "needs_review", ""),
    ]:
        wf_resp = client.post(
            "/api/workflow",
            json={"action": "update_issue", "job_id": job_id, "issue_id": iid, "status": st, "note": note},
        )
        assert wf_resp.status_code == 200, wf_resp.text

    resp = client.get(f"/api/reports/download?job_id={job_id}&format=xlsx")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert "filename*=UTF-8''" in resp.headers["content-disposition"]

    parsed = _read_xlsx_sheets(resp.content)
    assert parsed["sheet_names"] == ["整改意见", "公开情况检查表"]
    # 全局零加粗 + 100% 缩放 + 隐藏网格线
    assert "<x:b/>" not in parsed["styles_xml"]
    assert "<x:b " not in parsed["styles_xml"]
    for sname in parsed["sheet_names"]:
        assert parsed["sheets"][sname]["zoom_scale"] == "100"
        assert parsed["sheets"][sname]["show_gridlines"] == "0"

    all_text = "\n".join(parsed["shared_strings"])
    assert "整改回执" not in all_text
    assert "误报的模板残留项" not in all_text
    assert "四舍五入提示" not in all_text
    assert "依据约定U-5" not in all_text
    assert "漏填项目支出栏" in all_text
    assert "已电话沟通财务科核实" in all_text
    assert "0.23 万" in all_text
    assert len(parsed["media_files"]) >= 2

    # 验证 C{r_anchor} 视口锚点规则：绝不指向合并从属行，且距离卡片首行 <= 485pt
    s1 = parsed["sheets"]["整改意见"]
    anchor_links = [
        hl for hl in s1["hyperlinks"]
        if (hl["location"] or "").startswith("'整改意见'!C")
    ]
    assert len(anchor_links) == 2
    for hl in anchor_links:
        target_row = int(hl["location"].split("!C")[1])
        assert target_row >= 10
        assert f"C{target_row}" in s1["cells"]

    # Sheet 2 验证：未配置日历时第 28 项 D33 留空，但保留公开日期提示和公开网址
    s2 = parsed["sheets"]["公开情况检查表"]
    assert s2["cells"]["A1"] == "2025年度普陀区部门决算公开情况检查表"
    assert "2026年8月6日" in s2["cells"]["A2"]
    assert "https://www.shpt.gov.cn/demo/2025.pdf" in s2["cells"]["A3"]
    # 金额栏漏填和金额单位错误仍出整改卡。缺少独立的存在性回执时，该表接受待复核。
    assert s2["cells"]["D12"] == "待复核"
    assert s2["cells"]["D26"] == "待复核"
    assert s2["cells"]["D32"] == "否"
    assert "漏填项目支出栏" in s2["cells"]["E32"]
    assert s2["cells"]["D33"] == ""
    assert "2026年8月6日" in s2["cells"]["E33"]


def test_subject_level_and_timeliness_calendar_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cal_file = tmp_path / "calendar.json"
    monkeypatch.setattr(disclosure_calendar, "calendar_path", lambda: cal_file)
    disclosure_calendar.upsert(
        disclosure_calendar.CalendarEntry(
            year=2025,
            kind="决算",
            level="单位",
            deadline="2026-08-28",
        ),
        path=cal_file,
    )
    disclosure_calendar.upsert(
        disclosure_calendar.CalendarEntry(
            year=2026,
            kind="预算",
            level="部门",
            deadline="2026-02-15",
        ),
        path=cal_file,
    )

    pdf_unit = tmp_path / "unit_final.pdf"
    _create_sample_pdf(pdf_unit, [["2025年度决算", "上海市普陀区残疾人综合服务中心"]])
    unit_payload = {
        "job_id": "job-unit-final",
        "filename": "上海市普陀区残疾人综合服务中心2025年度单位决算.pdf",
        "organization_name": "上海市普陀区残疾人综合服务中心",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "unit_final",
        "review_status": "completed",
        "human_decisions": {},
        "review_report": {"issues": [], "tips": [], "manual_review": []},
    }
    xlsx_unit, fname_unit, _, _ = build_customer_xlsx_bytes(
        "job-unit-final",
        unit_payload,
        source_pdf_path=pdf_unit,
        source_url="https://www.shpt.gov.cn/unit-2025.pdf",
        published_at="2026-08-20",
        calendar_path=cal_file,
    )
    assert "单位决算" in fname_unit
    parsed_unit = _read_xlsx_sheets(xlsx_unit)
    s2_unit = parsed_unit["sheets"]["公开情况检查表"]
    assert s2_unit["cells"]["A1"] == "2025年度普陀区单位决算公开情况检查表"
    assert s2_unit["cells"]["B6"] == "是否有单位主要职责介绍"
    assert s2_unit["cells"]["A2"].startswith("单位名称：")
    assert s2_unit["cells"]["D33"] == "是"
    # 复核会话已经完成，即使逐项检查表仍有待核实项。
    assert "复核完成" in "\n".join(parsed_unit["shared_strings"])

    # 验证部门预算 + 逾期未及时公开
    xlsx_bud, fname_bud, _, _ = build_customer_xlsx_bytes(
        "job-dept-budget",
        {
            "job_id": "job-dept-budget",
            "filename": "上海市普陀区财政局2026年度部门预算.pdf",
            "organization_name": "上海市普陀区财政局",
            "fiscal_year": 2026,
            "report_kind": "budget",
            "doc_type": "dept_budget",
            "review_status": "completed",
            "review_report": {"issues": [], "tips": [], "manual_review": []},
        },
        source_pdf_path=pdf_unit,
        published_at="2026-02-20",
        calendar_path=cal_file,
    )
    assert "部门预算" in fname_bud
    s2_bud = _read_xlsx_sheets(xlsx_bud)["sheets"]["公开情况检查表"]
    assert s2_bud["cells"]["A1"] == "2026年度普陀区部门预算公开情况检查表"
    assert "财务收支预算总表" in s2_bud["cells"]["B10"]
    assert s2_bud["cells"]["D33"] == "否"


def test_clean_pdf_has_cover_links_back_links_and_no_machine_appendix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fitz = pytest.importorskip("pymupdf")
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)

    job_id = "job-clean-pdf"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    _create_sample_pdf(
        job_dir / "source.pdf",
        [
            ["2025年度部门决算", "封面"],
            ["三、支出决算情况说明", "办公经费 48 万元，合计 1008.38 万元"],
        ],
    )
    (job_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "done",
                "analysis_revision": "rev-v4-cleanpdf-1",
                "filename": "示例局2025年度部门决算.pdf",
                "organization_name": "上海市普陀区示例局",
                "fiscal_year": 2025,
                "report_kind": "final",
                "saved_path": f"{job_id}/source.pdf",
                "review_status": "completed",
                "result": {
                    "rule_findings": [
                        {
                            "id": "I-KEEP",
                            "rule_id": "CMM-010",
                            "severity": "low",
                            "title": "小数位及千分位不统一",
                            "message": "第2页“48 万元”“1008.38 万元”格式需统一。",
                            "page_number": 2,
                            "bbox": [72, 85, 290, 105],
                            "evidence_status": "complete",
                            "evidence_verification": {"status": "verified", "source_identity_complete": True},
                        },
                        {
                            "id": "I-DROP",
                            "rule_id": "CMM-008",
                            "severity": "medium",
                            "title": "被忽略的假阳性条目",
                            "message": "不应出现在洁净版PDF中。",
                            "page_number": 2,
                            "evidence_status": "complete",
                            "evidence_verification": {"status": "verified", "source_identity_complete": True},
                        },
                    ]
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    client = TestClient(app)
    for iid, st in [("I-KEEP", "confirmed"), ("I-DROP", "no_issue")]:
        wf_resp = client.post(
            "/api/workflow",
            json={"action": "update_issue", "job_id": job_id, "issue_id": iid, "status": st},
        )
        assert wf_resp.status_code == 200, wf_resp.text

    resp = client.get(f"/api/reports/download?job_id={job_id}&format=clean_pdf")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"

    with fitz.open(stream=resp.content, filetype="pdf") as doc:
        # 1页导览 + 2页原件 = 3页，绝不追加百页附录
        assert doc.page_count == 3
        cover_links = [lnk for lnk in doc[0].get_links() if lnk.get("kind") == fitz.LINK_GOTO]
        assert len(cover_links) == 1
        assert cover_links[0]["page"] == 2  # 原件第2页在定位版中位于 index=2

        back_links = [lnk for lnk in doc[2].get_links() if lnk.get("kind") == fitz.LINK_GOTO]
        assert any(lnk["page"] == 0 for lnk in back_links)

        cover_txt = doc[0].get_text("text")
        full_txt = "\n".join(doc[i].get_text("text") for i in range(doc.page_count))
        assert "小数位及千分位不统一" in cover_txt
        assert "被忽略的假阳性条目" not in full_txt
        assert "SHA256" not in full_txt
        assert "原文绑定未完成" not in full_txt


def test_clean_pdf_filename_uses_red_box_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    job_id = "job-clean-pdf-name"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    pdf_path = job_dir / "source.pdf"
    _create_sample_pdf(pdf_path, [["2025年度部门决算", "上海市普陀区测试局"]])
    status_payload = {
        "job_id": job_id,
        "status": "done",
        "analysis_revision": "rev-name-1",
        "filename": "上海市普陀区测试局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区测试局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "saved_path": f"{job_id}/source.pdf",
        "review_status": "completed",
        "result": {"rule_findings": [], "issues": []},
    }
    (job_dir / "status.json").write_text(
        json.dumps(status_payload, ensure_ascii=False), encoding="utf-8"
    )

    _, direct_name = build_customer_clean_pdf_bytes(
        job_id,
        status_payload,
        source_pdf_path=pdf_path,
    )
    assert direct_name == "上海市普陀区测试局_2025年度部门决算_红框定位.pdf"
    assert "清爽红框定位版" not in direct_name

    client = TestClient(app)
    resp = client.get(f"/api/reports/download?job_id={job_id}&format=clean_pdf")
    assert resp.status_code == 200
    disposition = unquote(resp.headers["content-disposition"])
    assert "_红框定位.pdf" in disposition
    assert "清爽红框定位版" not in disposition


@pytest.mark.parametrize("fmt", ["zip", "bundle"])
def test_download_zip_and_bundle_contain_valid_xlsx_and_red_box_pdf(
    fmt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fitz = pytest.importorskip("pymupdf")
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(
        disclosure_calendar,
        "calendar_path",
        lambda: tmp_path / "empty-calendar.json",
    )

    job_id = f"job-bundle-{fmt}"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    pdf_path = job_dir / "source.pdf"
    _create_sample_pdf(
        pdf_path,
        [
            ["2025年度部门决算", "上海市普陀区工商业联合会"],
            ["支出决算表", "2012802 一般行政管理事务 本年支出 321.96 万元"],
            ["三、支出决算情况说明", "国内公务接待支出 0.23 万。"],
        ],
    )

    issue_confirmed = {
        "id": "ISS-ZIP-1",
        "rule_id": "V33-241",
        "severity": "high",
        "title": "《支出决算表》科目 2012802 漏填项目支出栏",
        "message": "第2页《支出决算表》2012802 本年支出 321.96 万元，项目支出栏空白。",
        "suggestion": "请补填 321.96 万元。",
        "page_number": 2,
        "bbox": [72, 85, 360, 105],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
        "evidence": [{"page": 2, "bbox": [72, 85, 360, 105], "text": "2012802 一般行政管理事务"}],
        "location": {"page": 2, "table": "支出决算表"},
    }
    issue_ignored = {
        "id": "ISS-ZIP-DROP",
        "rule_id": "CMM-008",
        "severity": "medium",
        "title": "被忽略的假阳性条目",
        "message": "不应出现在打包导出的报告中。",
        "page_number": 3,
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
        "location": {"page": 3},
    }
    issue_verify = {
        "id": "ISS-ZIP-VERIFY",
        "rule_id": "CMM-011",
        "severity": "medium",
        "title": "国内公务接待支出金额漏写元字",
        "message": "第3页出现“0.23 万”，漏写“元”字。",
        "page_number": 3,
        "bbox": [72, 85, 320, 105],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
        "location": {"page": 3},
    }

    payload = {
        "job_id": job_id,
        "status": "done",
        "analysis_revision": "rev-zip-1",
        "filename": "上海市普陀区工商业联合会2025年度部门决算公开.pdf",
        "organization_name": "上海市普陀区工商业联合会",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "saved_path": f"{job_id}/source.pdf",
        "source_url": "https://www.shpt.gov.cn/demo/zip-2025.pdf",
        "published_at": "2026-08-06",
        "review_status": "completed",
        "result": {
            "rule_findings": [issue_confirmed, issue_ignored, issue_verify],
            "issues": [issue_confirmed, issue_ignored, issue_verify],
        },
    }
    (job_dir / "status.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    rev_dir = job_dir / "analysis_versions" / "rev-zip-1"
    rev_dir.mkdir(parents=True)
    (rev_dir / "status.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    client = TestClient(app)
    for iid, st, note in [
        ("ISS-ZIP-1", "confirmed", "已核实确认"),
        ("ISS-ZIP-DROP", "no_issue", "忽略理由：误报"),
        ("ISS-ZIP-VERIFY", "needs_review", ""),
    ]:
        wf = client.post(
            "/api/workflow",
            json={"action": "update_issue", "job_id": job_id, "issue_id": iid, "status": st, "note": note},
        )
        assert wf.status_code == 200, wf.text

    resp = client.get(
        f"/api/reports/download?job_id={job_id}&format={fmt}&analysis_revision=rev-zip-1"
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    disp = resp.headers["content-disposition"]
    assert f'filename="{job_id}.zip"' in disp
    assert "filename*=UTF-8''" in disp
    assert "上海市普陀区工商业联合会_2025年度部门决算.zip" in unquote(disp)

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
        expected_xlsx = "上海市普陀区工商业联合会_2025年度部门决算公开检查报告.xlsx"
        expected_pdf = "上海市普陀区工商业联合会_2025年度部门决算_红框定位.pdf"
        assert set(names) == {expected_xlsx, expected_pdf}
        assert len(names) == 2
        assert all("/" not in n and "清爽红框定位版" not in n for n in names)

        xlsx_bytes = zf.read(expected_xlsx)
        pdf_bytes = zf.read(expected_pdf)
        assert len(xlsx_bytes) > 0
        assert len(pdf_bytes) > 0

        with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as workbook:
            content_types = ET.fromstring(workbook.read("[Content_Types].xml"))
            part = content_types.find("{*}Override[@PartName='/xl/workbook.xml']")
            assert part is not None
            assert part.get("ContentType") == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
            styles = ET.fromstring(workbook.read("xl/styles.xml"))
            normal_style = styles.find("x:cellStyles/x:cellStyle[@name='Normal']", _NS)
            assert normal_style is not None and normal_style.get("xfId") == "0"

        parsed_xlsx = _read_xlsx_sheets(xlsx_bytes)
        assert parsed_xlsx["sheet_names"] == ["整改意见", "公开情况检查表"]
        all_text = "\n".join(parsed_xlsx["shared_strings"])
        assert "漏填项目支出栏" in all_text
        assert "已核实确认" in all_text
        assert "被忽略的假阳性条目" not in all_text
        assert len(parsed_xlsx["media_files"]) >= 2

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            assert doc.page_count == 4
            cover_links = [lnk for lnk in doc[0].get_links() if lnk.get("kind") == fitz.LINK_GOTO]
            assert len(cover_links) == 2
            full_txt = "\n".join(doc[i].get_text("text") for i in range(doc.page_count))
            assert "漏填项目支出栏" in full_txt
            assert "被忽略的假阳性条目" not in full_txt
            assert "SHA256" not in full_txt

    # 零问题完成复核时直接调用 build_customer_bundle_zip_bytes 仍生成有效双文件 zip
    zero_zip, zero_name = build_customer_bundle_zip_bytes(
        "job-zero-bundle",
        {
            "job_id": "job-zero-bundle",
            "filename": "上海市普陀区示例单位2025年度单位决算.pdf",
            "organization_name": "上海市普陀区示例单位",
            "fiscal_year": 2025,
            "report_kind": "final",
            "doc_type": "unit_final",
            "review_status": "completed",
            "review_report": {"issues": [], "tips": [], "manual_review": []},
        },
        source_pdf_path=pdf_path,
    )
    assert zero_name == "上海市普陀区示例单位_2025年度单位决算.zip"
    with zipfile.ZipFile(io.BytesIO(zero_zip)) as zf:
        assert set(zf.namelist()) == {
            "上海市普陀区示例单位_2025年度单位决算公开检查报告.xlsx",
            "上海市普陀区示例单位_2025年度单位决算_红框定位.pdf",
        }
        zero_xlsx = _read_xlsx_sheets(zf.read("上海市普陀区示例单位_2025年度单位决算公开检查报告.xlsx"))
        assert zero_xlsx["sheets"]["公开情况检查表"]["cells"]["D32"] == "待复核"
        first_sheet = "\n".join(zero_xlsx["sheets"]["整改意见"]["cells"].values())
        assert "复核完成 · 0 项需整改" in first_sheet
        assert "待复核情况见《公开情况检查表》" in first_sheet
        assert "整体合规" not in first_sheet
        import pymupdf

        with pymupdf.open(
            stream=zf.read("上海市普陀区示例单位_2025年度单位决算_红框定位.pdf"), filetype="pdf",
        ) as exported:
            cover = exported[0].get_text()
            assert "复核通过" not in cover
            assert "逐项检查结果见配套《公开情况检查表》" in cover


def test_download_zip_returns_404_when_source_pdf_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(
        disclosure_calendar,
        "calendar_path",
        lambda: tmp_path / "empty-calendar.json",
    )

    job_id = "job-missing-source-zip"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "done",
                "analysis_revision": "rev-missing-1",
                "filename": "上海市普陀区财政局2026年度部门预算.pdf",
                "organization_name": "上海市普陀区财政局",
                "fiscal_year": 2026,
                "report_kind": "budget",
                "doc_type": "dept_budget",
                "review_status": "completed",
                "result": {"rule_findings": [], "issues": []},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(FileNotFoundError):
        build_customer_bundle_zip_bytes(
            job_id,
            {"organization_name": "上海市普陀区财政局", "fiscal_year": 2026, "report_kind": "budget"},
            source_pdf_path=job_dir / "source.pdf",
        )

    client = TestClient(app)
    for fmt in ("zip", "bundle"):
        resp = client.get(f"/api/reports/download?job_id={job_id}&format={fmt}")
        assert resp.status_code == 404
        assert "detail" in resp.json()

    # 向后兼容：xlsx 在缺原件 PDF 时仍可生成
    xlsx_resp = client.get(f"/api/reports/download?job_id={job_id}&format=xlsx")
    assert xlsx_resp.status_code == 200


def test_download_zip_enforces_job_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    from api.routes import reports as reports_route

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)

    def deny_access(request, job_id):
        raise HTTPException(status_code=403, detail="job access denied")

    monkeypatch.setattr(reports_route, "require_job_access", deny_access)
    client = TestClient(app)
    resp = client.get("/api/reports/download?job_id=secret-job&format=zip")
    assert resp.status_code == 403


def test_xlsx_xml_well_formed_with_quotes_and_control_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        disclosure_calendar,
        "calendar_path",
        lambda: tmp_path / "empty-calendar.json",
    )
    pdf_path = tmp_path / "adv.pdf"
    _create_sample_pdf(
        pdf_path,
        [
            ["2026年度部门预算", "普陀区示例局"],
            ["预算表", "第2页文本含换页符及引号测试"],
        ],
    )
    issue = {
        "id": "ISS-ADV-1",
        "rule_id": "V33-901",
        "severity": "high",
        "title": '"测试双引号"与\'单引号\'问题',
        "message": "第2页文本含换页符\x0c、空字节\x00、垂直制表符\x0b及引号\"'&<>测试",
        "suggestion": "请核对 \"预算表\" 并修正 '口径'。",
        "page_number": 2,
        "bbox": [72, 80, 320, 105],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
        "evidence": [{"page": 2, "bbox": [72, 80, 320, 105], "text": "第2页文本含换页符\x0c"}],
        "location": {"page": 2},
    }
    payload = {
        "job_id": "job-adv-xml",
        "filename": "普陀区示例局2026年度预算.pdf",
        "organization_name": "普陀区示例局",
        "fiscal_year": 2026,
        "report_kind": "budget",
        "doc_type": "dept_budget",
        "review_status": "completed",
        "human_decisions": {"ISS-ADV-1": {"status": "confirmed", "note": "含\"引号\"与\x0c控制符"}},
        "review_report": {"issues": [issue], "tips": [], "manual_review": []},
        "result": {"rule_findings": [issue], "issues": [issue]},
    }
    xlsx_bytes, _, _, _ = build_customer_xlsx_bytes(
        "job-adv-xml",
        payload,
        source_pdf_path=pdf_path,
        source_url='https://example.gov.cn/a?q="1"&b=\'2\'&c=\x0c',
        published_at="2026-02-10",
    )
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        assert zf.testzip() is None
        xml_names = [n for n in zf.namelist() if n.endswith(".xml") or n.endswith(".rels")]
        assert xml_names
        for entry_name in xml_names:
            ET.fromstring(zf.read(entry_name))

    parsed = _read_xlsx_sheets(xlsx_bytes)
    joined = "\n".join(parsed["shared_strings"])
    assert '"测试双引号"与\'单引号\'问题' in joined
    assert "第2页文本含换页符、空字节、垂直制表符及引号\"'&<>测试" in joined


def test_clean_pdf_multipage_cover_pagination_with_15_issues(tmp_path: Path) -> None:
    fitz = pytest.importorskip("pymupdf")
    pdf_path = tmp_path / "source_15.pdf"
    pages = [["2026年度部门预算", "普陀区示例局"]] + [[f"第{i}页正文内容", f"科目金额 {i * 10}.00 万元"] for i in range(2, 6)]
    _create_sample_pdf(pdf_path, pages)

    issues = [
        {
            "id": f"ISS-PAGE-{idx}",
            "rule_id": f"V33-{100 + idx}",
            "severity": "high" if idx % 2 else "medium",
            "title": f"第{idx}项核查问题：一般公共预算科目口径差异说明较长文本填充测试",
            "message": f"第{(idx % 4) + 2}页存在第{idx}项核查问题。",
            "page_number": (idx % 4) + 2,
            "bbox": [72, 72, 300, 100],
            "evidence_status": "complete",
            "evidence_verification": {"status": "verified", "source_identity_complete": True},
            "evidence": [{"page": (idx % 4) + 2, "bbox": [72, 72, 300, 100], "text": f"科目金额 {idx}"}],
            "location": {"page": (idx % 4) + 2},
        }
        for idx in range(1, 16)
    ]
    payload = {
        "job_id": "job-15-issues",
        "filename": "普陀区示例局2026年度预算.pdf",
        "organization_name": "普陀区示例局",
        "fiscal_year": 2026,
        "report_kind": "budget",
        "doc_type": "dept_budget",
        "review_status": "completed",
        "human_decisions": {f"ISS-PAGE-{idx}": {"status": "confirmed"} for idx in range(1, 16)},
        "review_report": {"issues": issues, "tips": [], "manual_review": []},
        "result": {"rule_findings": issues, "issues": issues},
    }
    pdf_bytes, out_name = build_customer_clean_pdf_bytes(
        "job-15-issues",
        payload,
        source_pdf_path=pdf_path,
    )
    assert out_name.endswith("_红框定位.pdf")
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        # 5 source pages + >= 2 cover pages when 15 items paginate
        assert doc.page_count >= 7
        cover_count = doc.page_count - 5
        assert cover_count >= 2
        cover_links = sum(
            len([lnk for lnk in doc[p].get_links() if lnk.get("kind") == fitz.LINK_GOTO])
            for p in range(cover_count)
        )
        assert cover_links == 15


def test_download_report_rejects_job_id_path_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir(parents=True)
    _create_sample_pdf(outside_dir / "source.pdf", [["CONFIDENTIAL OUTSIDE FILE"]])
    (outside_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": "../outside_secret",
                "status": "done",
                "organization_name": "Outside",
                "fiscal_year": 2026,
                "report_kind": "budget",
                "saved_path": str(outside_dir / "source.pdf"),
                "result": {"rule_findings": [], "issues": []},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", uploads_dir)
    client = TestClient(app)

    for bad_job_id in (
        "../outside_secret",
        "..\\outside_secret",
        "/etc/passwd",
        ".hidden-job",
        "   ",
        "a/b",
    ):
        resp = client.get(
            "/api/reports/download",
            params={"job_id": bad_job_id, "format": "zip"},
        )
        assert resp.status_code in (400, 422), (bad_job_id, resp.status_code, resp.text)

    # Frozen /api/jobs/* endpoint must also never serve outside_secret
    job_resp = client.get("/api/jobs/%2E%2E%2Foutside_secret")
    assert job_resp.status_code in (400, 404, 422)


def test_content_disposition_attachment_sanitizes_fallback_name() -> None:
    from api.routes.reports import _content_disposition_attachment

    header = _content_disposition_attachment('bad"name\r\n;\x00.zip', '正常"报告\r\n.zip')
    assert "\r" not in header
    assert "\n" not in header
    assert "\x00" not in header
    # filename="..." part must contain exactly two quotes (no injected quote)
    fallback_part = header.split(";", 1)[1].strip() if False else header.split("; filename*=")[0]
    assert fallback_part.count('"') == 2
    assert 'filename="badname.zip"' == fallback_part.removeprefix("attachment; ")
    assert "filename*=UTF-8''" in header


@pytest.mark.asyncio
async def test_download_report_rejects_invalid_analysis_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    from api.routes.reports import _load_customer_export_payload, _load_revision_payload

    uploads_dir = tmp_path / "uploads"
    job_id = "job-rev-validation"
    job_dir = uploads_dir / job_id
    job_dir.mkdir(parents=True)
    _create_sample_pdf(job_dir / "source.pdf", [["2026年度部门预算", "普陀区示例局"]])
    (job_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "done",
                "analysis_revision": "rev-1",
                "organization_name": "普陀区示例局",
                "fiscal_year": 2026,
                "report_kind": "budget",
                "saved_path": f"{job_id}/source.pdf",
                "result": {"rule_findings": [], "issues": []},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", uploads_dir)
    client = TestClient(app)

    invalid_revisions = (
        "rev\x00evil",
        "a..b",
        "..",
        "   ",
        "../outside",
        "rev\\evil",
        ".hidden",
    )
    for bad_rev in invalid_revisions:
        resp = client.get(
            "/api/reports/download",
            params={"job_id": job_id, "format": "zip", "analysis_revision": bad_rev},
        )
        assert resp.status_code == 422, (bad_rev, resp.status_code, resp.text)
        assert resp.json()["detail"] == "invalid analysis_revision"

        with pytest.raises(HTTPException) as exc_rev:
            _load_revision_payload(job_id, bad_rev)
        assert exc_rev.value.status_code == 422
        assert exc_rev.value.detail == "invalid analysis_revision"

        with pytest.raises(HTTPException) as exc_exp:
            await _load_customer_export_payload(
                job_id,
                {"username": "admin", "is_admin": True},
                analysis_revision=bad_rev,
            )
        assert exc_exp.value.status_code == 422
        assert exc_exp.value.detail == "invalid analysis_revision"


def test_single_formal_export_requires_completed_review_and_blocks_processing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.routes import reports as reports_route
    from src.services import analysis_fact_snapshot

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(
        disclosure_calendar,
        "calendar_path",
        lambda: tmp_path / "empty-calendar.json",
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)

    # 1. Processing job with 0 issues MUST return 409 for all formal formats AND never print "复核通过"
    proc_id = "job-processing-0-issues"
    proc_dir = tmp_path / proc_id
    proc_dir.mkdir(parents=True)
    proc_pdf = proc_dir / "source.pdf"
    _create_sample_pdf(proc_pdf, [["2026年度部门预算", "普陀区示例局"]])
    proc_payload = {
        "job_id": proc_id,
        "status": "processing",
        "analysis_revision": "rev-proc-1",
        "filename": "普陀区示例局2026年度预算.pdf",
        "organization_name": "普陀区示例局",
        "fiscal_year": 2026,
        "report_kind": "budget",
        "doc_type": "dept_budget",
        "saved_path": f"{proc_id}/source.pdf",
        "result": {"rule_findings": [], "issues": []},
    }
    (proc_dir / "status.json").write_text(json.dumps(proc_payload, ensure_ascii=False), encoding="utf-8")

    # Direct generator defense-in-depth
    xlsx_bytes, _, _, _ = build_customer_xlsx_bytes(proc_id, proc_payload, source_pdf_path=proc_pdf)
    parsed_xlsx = _read_xlsx_sheets(xlsx_bytes)
    joined_xlsx = "\n".join(parsed_xlsx["shared_strings"])
    assert "复核通过" not in joined_xlsx
    assert "复核未完成" in joined_xlsx

    pdf_bytes, _ = build_customer_clean_pdf_bytes(proc_id, proc_payload, source_pdf_path=proc_pdf)
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(stream=pdf_bytes, filetype="pdf") as pdf_doc:
        cover_txt = pdf_doc[0].get_text("text")
        assert "复核通过" not in cover_txt
        assert "尚未完成人工复核" in cover_txt

    client = TestClient(app)
    for fmt in ("xlsx", "clean_pdf", "zip", "bundle"):
        resp = client.get(f"/api/reports/download?job_id={proc_id}&format={fmt}")
        assert resp.status_code == 409, (fmt, resp.status_code, resp.text)
        assert resp.json()["detail"]["error"] == "review_not_completed"

    # 2. Done job with review_status=in_progress (or omitted) MUST also return 409
    inprog_id = "job-done-in-progress"
    inprog_dir = tmp_path / inprog_id
    inprog_dir.mkdir(parents=True)
    _create_sample_pdf(inprog_dir / "source.pdf", [["2026年度部门预算", "普陀区示例局"]])
    (inprog_dir / "status.json").write_text(
        json.dumps(
            {
                **proc_payload,
                "job_id": inprog_id,
                "status": "done",
                "saved_path": f"{inprog_id}/source.pdf",
                "review_status": "in_progress",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for fmt in ("xlsx", "clean_pdf", "zip", "bundle"):
        resp = client.get(f"/api/reports/download?job_id={inprog_id}&format={fmt}")
        assert resp.status_code == 409, (fmt, resp.status_code, resp.text)

    # 3. DB mode enforces obligation_review.available and session_status == "completed"
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused-for-mock")
    db_state = {"session_status": "in_progress", "available": True}

    async def fake_read_db_result(_job_id: str, _rev: str | None = None):
        return {
            **proc_payload,
            "job_id": inprog_id,
            "status": "done",
            "saved_path": f"{inprog_id}/source.pdf",
            "review_status": "completed",
        }

    async def fake_ob_review(_job_id: str, _payload: dict, _user: dict):
        return {
            "available": db_state["available"],
            "reason": None if db_state["available"] else "review_context_unavailable",
            "session_status": db_state["session_status"],
            "items": [],
        }

    async def fake_source(_job_id: str, _payload: dict):
        return {"source_url": None, "published_at": None}

    monkeypatch.setattr(analysis_fact_snapshot, "read_database_result", fake_read_db_result)
    monkeypatch.setattr(reports_route, "_load_export_obligation_review", fake_ob_review)
    monkeypatch.setattr(reports_route, "_load_export_material_source", fake_source)

    blocked_db = client.get(f"/api/reports/download?job_id={inprog_id}&format=xlsx")
    assert blocked_db.status_code == 409
    assert blocked_db.json()["detail"]["error"] == "review_not_completed"

    db_state["session_status"] = "completed"
    db_state["available"] = False
    blocked_unavail = client.get(f"/api/reports/download?job_id={inprog_id}&format=xlsx")
    assert blocked_unavail.status_code == 409

    db_state["available"] = True
    allowed_db = client.get(f"/api/reports/download?job_id={inprog_id}&format=xlsx")
    assert allowed_db.status_code == 200


def test_scoped_verified_issue_decisions_appear_in_customer_xlsx_and_pdf(tmp_path: Path) -> None:
    fitz = pytest.importorskip("pymupdf")
    pdf_path = tmp_path / "scoped_ob.pdf"
    _create_sample_pdf(
        pdf_path,
        [
            ["2025年度部门决算", "上海市普陀区示例局"],
            ["第二页封面目录"],
            ["第三页一般公共预算支出决算表", "2010101 行政运行 120.00 万元"],
            ["第四页说明"],
            ["第五页一般公共预算支出决算表", "2010201 一般行政管理事务 80.00 万元"],
        ],
    )
    payload = {
        "job_id": "job-scoped-ob",
        "status": "done",
        "analysis_revision": "rev-scoped-1",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "result": {"rule_findings": [], "issues": []},
        "review_report": {
            "issues": [],
            "tips": [],
            "manual_review": [],
            "unfinished_check_groups": [
                {
                    "decision_scope": "grp:p3",
                    "page": 3,
                    "subject": "2010101 行政运行",
                    "table_name": "一般公共预算财政拨款支出决算表",
                    "evidence": [{"page": 3, "bbox": [72, 85, 320, 105]}],
                },
                {
                    "decision_scope": "grp:p5",
                    "page": 5,
                    "subject": "2010201 一般行政管理事务",
                    "table_name": "一般公共预算财政拨款支出决算表",
                    "evidence": [{"page": 5, "bbox": [72, 85, 340, 105]}],
                },
                {
                    "decision_scope": "grp:p4-ok",
                    "page": 4,
                    "subject": "第四页说明",
                },
            ],
            "obligation_review": {
                "available": True,
                "session_status": "completed",
                "items": [
                    {
                        "obligation_id": "OBL-INTERNAL-DETAIL",
                        "title": "功能分类科目合计核对",
                        "decision": None,
                        "locations": [{"page": 3}, {"page": 4}, {"page": 5}],
                        "scope_decisions": {
                            "grp:p3": {
                                "decision": "verified_issue",
                                "note": "第3页行政运行分项相加少10万元",
                                "evidence_reference": "2010101 行政运行 120.00 万元",
                            },
                            "grp:p5": {
                                "decision": "verified_issue",
                                "note": "第5页一般行政管理事务缺项级明细",
                                "evidence_reference": "2010201 一般行政管理事务 80.00 万元",
                            },
                            "grp:p4-ok": {
                                "decision": "verified_ok",
                                "note": "第4页无需修改的正常项",
                                "evidence_reference": "第4页",
                            },
                        },
                    }
                ],
            },
        },
    }

    xlsx_bytes, _, _, cards = build_customer_xlsx_bytes(
        "job-scoped-ob", payload, source_pdf_path=pdf_path
    )
    assert len(cards) == 2
    assert [c["primary_page"] for c in cards] == [3, 5]

    parsed_xlsx = _read_xlsx_sheets(xlsx_bytes)
    joined_xlsx = "\n".join(parsed_xlsx["shared_strings"])
    assert "第3页行政运行分项相加少10万元" in joined_xlsx
    assert "第5页一般行政管理事务缺项级明细" in joined_xlsx
    assert "第4页无需修改的正常项" not in joined_xlsx
    assert "复核通过" not in joined_xlsx

    pdf_bytes, _ = build_customer_clean_pdf_bytes(
        "job-scoped-ob", payload, source_pdf_path=pdf_path
    )
    with fitz.open(stream=pdf_bytes, filetype="pdf") as pdf_doc:
        full_txt = "\n".join(pdf_doc[i].get_text("text") for i in range(pdf_doc.page_count))
        assert "2010101 行政运行" in full_txt
        assert "2010201 一般行政管理事务" in full_txt
        cover_links = [lnk for lnk in pdf_doc[0].get_links() if lnk.get("kind") == fitz.LINK_GOTO]
        assert len(cover_links) == 2
        assert {lnk["page"] for lnk in cover_links} == {3, 5}  # 1 cover + 0-indexed page 2->idx 3, page 4->idx 5


def test_checklist_marks_missing_evidence_or_uncovered_as_pending_and_na(tmp_path: Path) -> None:
    # 1. No source PDF -> 0 项达标, 27 项待复核, never "27 项达标" or "已列示《收入支出决算总表》"
    no_pdf_payload = {
        "job_id": "job-no-pdf-checklist",
        "status": "done",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "review_report": {"issues": [], "tips": [], "manual_review": []},
        "result": {"rule_findings": [], "issues": []},
    }
    no_pdf_xlsx, _, _, _ = build_customer_xlsx_bytes(
        "job-no-pdf-checklist",
        no_pdf_payload,
        source_pdf_path=None,
    )
    parsed_no_pdf = _read_xlsx_sheets(no_pdf_xlsx)
    assert "<x:b/>" not in parsed_no_pdf["styles_xml"]
    assert "<x:b " not in parsed_no_pdf["styles_xml"]
    s2_no_pdf = parsed_no_pdf["sheets"]["公开情况检查表"]
    assert s2_no_pdf["cells"]["E2"].startswith("汇总：0 项达标 ／ 0 项未达标 ／ 27 项待复核")
    for row_num in range(6, 33):
        assert s2_no_pdf["cells"][f"D{row_num}"] == "待复核"
    joined_no_pdf = "\n".join(parsed_no_pdf["shared_strings"])
    assert "27 项达标" not in joined_no_pdf
    assert "已列示《收入支出决算总表》" not in joined_no_pdf

    # 2. With partial PDF + unresolved coverage + not_applicable + verified_ok
    fitz = pytest.importorskip("pymupdf")
    pdf_path = tmp_path / "partial_evidence.pdf"
    doc = fitz.open()
    try:
        for lines in [
            ["2025年度部门决算", "上海市普陀区示例局", "主要职责"],
            ["收入支出决算总表", "收入决算表", "财政拨款“三公”经费支出决算表"],
        ]:
            page = doc.new_page()
            y = 72
            for line in lines:
                page.insert_text((72, y), line, fontsize=11, fontname="china-s")
                y += 20
        doc.save(pdf_path)
    finally:
        doc.close()
    mixed_payload = {
        "job_id": "job-mixed-checklist",
        "status": "done",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "result": {"rule_findings": [], "issues": []},
        "review_report": {
            "issues": [],
            "tips": [],
            "manual_review": [],
            "obligation_coverage": {
                "instances": [
                    {
                        "obligation_id": "OBL-STRUCT-SECTIONS",
                        "title": "主要职责介绍",
                        "status": "completed",
                        "blocking": False,
                    },
                    {
                        "obligation_id": "OBL-TXT-T1",
                        "title": "收支总表与说明一致",
                        "status": "completed",
                        "blocking": False,
                    },
                    {
                        "obligation_id": "OBL-TXT-T2",
                        "title": "收入决算表与收入决算情况说明一致",
                        "status": "insufficient_data",
                        "blocking": True,
                    },
                ]
            },
            "obligation_review": {
                "available": True,
                "session_status": "completed",
                "items": [
                    {
                        "obligation_id": "OBL-TXT-T2",
                        "title": "收入决算表与收入决算情况说明一致",
                        "decision": None,
                    },
                    {
                        "obligation_id": "OBL-SG-COUNTS",
                        "title": "公务用车购置数、保有量",
                        "decision": "not_applicable",
                        "note": "本部门无公车且无购置计划，不适用",
                    },
                    {
                        "obligation_id": "OBL-DISCLOSURE-PROCUREMENT",
                        "title": "政府采购执行情况说明",
                        "decision": "verified_ok",
                        "evidence_reference": "第8页补充披露无政府采购",
                    },
                ],
            },
        },
    }
    mixed_xlsx, _, _, _ = build_customer_xlsx_bytes(
        "job-mixed-checklist",
        mixed_payload,
        source_pdf_path=pdf_path,
    )
    parsed_mixed = _read_xlsx_sheets(mixed_xlsx)
    assert "<x:b/>" not in parsed_mixed["styles_xml"]
    s2_mixed = parsed_mixed["sheets"]["公开情况检查表"]
    # 主要职责只有标题，收支总表只有相关表文义务的完成状态。
    assert s2_mixed["cells"]["D6"] == "待复核"
    assert "具体职责内容" in s2_mixed["cells"]["E6"]
    assert s2_mixed["cells"]["D10"] == "待复核"
    assert "第 2 页" in s2_mixed["cells"]["E10"]
    # Row 5 (D11 收入决算表): PDF hit exists, BUT OBL-TXT-T2 is unresolved blocking -> "待复核"
    assert s2_mixed["cells"]["D11"] == "待复核"
    # Rows 14..18, 20 (D20..D24, D26): 仅第2页出现了“三公”表名、缺少对应检查回执或人工结论 -> "待复核"
    for san_gong_row in (20, 21, 22, 23, 24, 26):
        assert s2_mixed["cells"][f"D{san_gong_row}"] == "待复核"
    # Row 19 (D25 公务用车购置数、保有量): human decided not_applicable -> "不适用"
    assert s2_mixed["cells"]["D25"] == "不适用"
    assert "不适用" in s2_mixed["cells"]["E25"]
    # Row 23 (D29 政府采购执行情况): no PDF keyword hit, but verified_ok -> "是"
    assert s2_mixed["cells"]["D29"] == "是"
    assert "人工核对确认" in s2_mixed["cells"]["E29"]
    # Row 8 (D14 一般公共预算财政拨款支出决算表) & Row 25 (D31 国有资产占用情况): neither in PDF nor verified_ok -> "待复核"
    assert s2_mixed["cells"]["D14"] == "待复核"
    assert s2_mixed["cells"]["D31"] == "待复核"
    assert "待复核" in s2_mixed["cells"]["E2"]
    assert "不适用" in s2_mixed["cells"]["E2"]


def test_info_tip_does_not_swallow_human_verified_issue_on_same_obligation(tmp_path: Path) -> None:
    """[P1-A] 未进入整改卡片的 info 提示（或同义务不同子项）不得吞掉人工确认问题。"""
    pdf_path = tmp_path / "info_tip_vs_verified.pdf"
    doc = pytest.importorskip("pymupdf").open()
    try:
        for lines in [
            ["2025年度部门决算", "上海市普陀区示例局"],
            ["七、财政拨款“三公”经费支出决算情况说明", "公务接待费 0.30 万元，未列明接待批次和人数"],
        ]:
            page = doc.new_page()
            y = 72
            for line in lines:
                page.insert_text((72, y), line, fontsize=11, fontname="china-s")
                y += 20
        doc.save(pdf_path)
    finally:
        doc.close()

    # 1. 同义务（OBL-SG-COUNTS）存在未导出的 info 提示，同时存在顶层人工 verified_issue -> 必须保留 1 张问题卡
    payload: dict[str, Any] = {
        "job_id": "job-info-not-swallow",
        "status": "done",
        "analysis_revision": "rev-info-1",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "result": {"rule_findings": [], "issues": []},
        "review_report": {
            "issues": [],
            "manual_review": [],
            "tips": [
                {
                    "id": "TIP-SG-1",
                    "rule_id": "CMM-010",
                    "severity": "info",
                    "title": "四舍五入提示（仅供参考）",
                    "message": "因公出国（境）费 0.00 万元提示。",
                    "page_number": 2,
                    "obligation_ids": ["OBL-SG-COUNTS"],
                }
            ],
            "obligation_review": {
                "available": True,
                "session_status": "completed",
                "items": [
                    {
                        "obligation_id": "OBL-SG-COUNTS",
                        "title": "三公经费数量要素披露",
                        "decision": "verified_issue",
                        "note": "公务接待人数缺失",
                        "evidence_reference": "第2页 公务接待费 0.30 万元",
                        "locations": [{"page": 2}],
                    }
                ],
            },
        },
    }
    xlsx_bytes, _, _, cards = build_customer_xlsx_bytes(
        "job-info-not-swallow", payload, source_pdf_path=pdf_path
    )
    assert len(cards) == 1
    assert "公务接待人数缺失" in cards[0]["desc"]
    joined = "\n".join(_read_xlsx_sheets(xlsx_bytes)["shared_strings"])
    assert "公务接待人数缺失" in joined
    assert "复核完成 · 0 项需整改" not in joined

    # 2. 同义务即使另有一条真正导出的“因公出国团组”问题卡，独立人工确认“公务接待人数缺失”也必须保留
    auto_issue = {
        "id": "ISS-SG-OVERSEAS",
        "rule_id": "V33-SG-COMPLETION",
        "severity": "medium",
        "title": "因公出国（境）团组数、人数未说明",
        "message": "第2页未说明因公出国（境）团组数与人数。",
        "page_number": 2,
        "obligation_ids": ["OBL-SG-COUNTS"],
        "evidence_status": "complete",
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    payload_two = {
        **payload,
        "human_decisions": {"ISS-SG-OVERSEAS": {"status": "confirmed", "note": ""}},
        "review_report": {
            **payload["review_report"],
            "issues": [auto_issue],
        },
    }
    _, _, _, cards_two = build_customer_xlsx_bytes(
        "job-info-not-swallow", payload_two, source_pdf_path=pdf_path
    )
    assert len(cards_two) == 2
    all_desc = "\n".join(c["title"] + " " + c["desc"] for c in cards_two)
    assert "因公出国" in all_desc
    assert "公务接待人数缺失" in all_desc


def test_toc_and_table_name_mention_never_pass_san_gong_checklist_rows(tmp_path: Path) -> None:
    """[P1-B] 仅有目录、三公表名与两处金额的 PDF（无检查回执/人工结论）不得让检查表第 20–26 行全为“是”。"""
    fitz = pytest.importorskip("pymupdf")
    toc_pdf = tmp_path / "toc_only_sangong.pdf"
    doc = fitz.open()
    try:
        page = doc.new_page()
        lines = [
            "目  录",
            "一、财政拨款“三公”经费支出决算表…… 1",
            "合计 12.00 万元，公务接待费 1.20 万元",
        ]
        y = 72
        for line in lines:
            page.insert_text((72, y), line, fontsize=11, fontname="china-s")
            y += 20
        doc.save(toc_pdf)
    finally:
        doc.close()

    base_payload: dict[str, Any] = {
        "job_id": "job-toc-sangong",
        "status": "done",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "review_report": {"issues": [], "tips": [], "manual_review": []},
        "result": {"rule_findings": [], "issues": []},
    }
    xlsx_bytes, _, _, _ = build_customer_xlsx_bytes(
        "job-toc-sangong", base_payload, source_pdf_path=toc_pdf
    )
    s2 = _read_xlsx_sheets(xlsx_bytes)["sheets"]["公开情况检查表"]
    # Excel 行 20..26 对应 7 项“三公”检查项，全部不得误判为“是”
    for row_num in range(20, 27):
        assert s2["cells"][f"D{row_num}"] == "待复核", (row_num, s2["cells"][f"D{row_num}"], s2["cells"][f"E{row_num}"])
        assert "第 1 页" not in s2["cells"][f"E{row_num}"]

    # OBL-TXT-T7 整体通过回执也不能用目录内容证明表格是否列示。
    with_t7_receipt = {
        **base_payload,
        "review_report": {
            **base_payload["review_report"],
            "check_receipts": [
                {
                    "obligation_id": "OBL-TXT-T7",
                    "rule_id": "V33-108",
                    "status": "pass",
                    "title": "三公经费支出决算表与说明核对",
                }
            ],
        },
    }
    xlsx_t7, _, _, _ = build_customer_xlsx_bytes(
        "job-toc-sangong", with_t7_receipt, source_pdf_path=toc_pdf
    )
    s2_t7 = _read_xlsx_sheets(xlsx_t7)["sheets"]["公开情况检查表"]
    assert "实际表体" in s2_t7["cells"]["E20"]
    for row_num in range(20, 27):
        assert s2_t7["cells"][f"D{row_num}"] == "待复核", (row_num, s2_t7["cells"][f"D{row_num}"])


def test_duplicate_amount_on_same_page_requires_disambiguation_or_omits_red_box(tmp_path: Path) -> None:
    """[P2-A] 同页重复金额无消歧线索时不画误导红框但保留页码/原文片段；有同行科目时精准框选匹配行。"""
    fitz = pytest.importorskip("pymupdf")
    pdf_path = tmp_path / "dup_amount.pdf"
    doc = fitz.open()
    try:
        doc.new_page().insert_text((72, 72), "2025年度部门决算 上海市普陀区示例局", fontsize=11, fontname="china-s")
        p2 = doc.new_page()
        p2.insert_text((72, 90), "30201 办公费 210.25 万元", fontsize=11, fontname="china-s")
        p2.insert_text((72, 160), "30211 差旅费 210.25 万元", fontsize=11, fontname="china-s")
        doc.save(pdf_path)
    finally:
        doc.close()

    with fitz.open(str(pdf_path)) as opened:
        occ_rects = opened[1].search_for("210.25")
        assert len(occ_rects) == 2

    from src.services.customer_report_export import _collect_item_anchors

    # 1. 仅给页码和重复金额 "210.25"（无同行科目线索）-> 不生成错误红框，但导出卡片保留页码与原文片段
    ambiguous_issue = {
        "id": "ISS-DUP-AMBIG",
        "rule_id": "V33-235",
        "severity": "high",
        "title": "第2页金额 210.25 核对异常",
        "message": "第2页存在金额 210.25 万元与说明不一致。",
        "page_number": 2,
        "evidence": [{"page": 2, "text": "210.25"}],
        "location": {"page": 2, "table_refs": [{"page": 2, "quote": "210.25", "value": "210.25"}]},
    }
    with fitz.open(str(pdf_path)) as opened:
        assert _collect_item_anchors(opened, ambiguous_issue) == []

    payload_ambig = {
        "job_id": "job-dup-ambig",
        "status": "done",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "review_status": "completed",
        "human_decisions": {"ISS-DUP-AMBIG": {"status": "confirmed"}},
        "review_report": {"issues": [ambiguous_issue], "tips": [], "manual_review": []},
    }
    _, _, _, cards_ambig = build_customer_xlsx_bytes("job-dup-ambig", payload_ambig, source_pdf_path=pdf_path)
    assert len(cards_ambig) == 1
    assert cards_ambig[0]["anchors"] == []
    assert cards_ambig[0]["pages"] == [2]
    assert "第 2 页" in cards_ambig[0]["loc"]
    assert cards_ambig[0]["diff"] is not None and "210.25" in cards_ambig[0]["diff"][0]

    pdf_bytes_ambig, _ = build_customer_clean_pdf_bytes("job-dup-ambig", payload_ambig, source_pdf_path=pdf_path)
    with fitz.open(stream=pdf_bytes_ambig, filetype="pdf") as out_doc:
        # 无法唯一定位时保留页码跳转与导览，但不画红框（页面绘图仅有返回按钮）
        cover_links = [lnk for lnk in out_doc[0].get_links() if lnk.get("kind") == fitz.LINK_GOTO]
        assert len(cover_links) == 1 and cover_links[0]["page"] == 2
        red_drawings = [
            d for d in out_doc[2].get_drawings()
            if d.get("color") and d["color"][0] > 0.7 and d["color"][1] < 0.25
        ]
        assert red_drawings == []

    # 2. 带同行科目“差旅费” -> 必须精准落在第二处（y≈160）而非第一处（y≈90）
    disambig_issue = {
        **ambiguous_issue,
        "id": "ISS-DUP-DISAMBIG",
        "evidence": [{"page": 2, "text": "210.25", "subject": "差旅费"}],
        "location": {"page": 2, "table_refs": [{"page": 2, "quote": "210.25", "subject": "差旅费"}]},
    }
    with fitz.open(str(pdf_path)) as opened:
        resolved_anchors = _collect_item_anchors(opened, disambig_issue)
        assert len(resolved_anchors) == 1
        assert abs(resolved_anchors[0]["rect"].y0 - occ_rects[1].y0) < 5.0
        assert abs(resolved_anchors[0]["rect"].y0 - occ_rects[0].y0) > 40.0


def test_t4_checklist_mapping_beats_t1_substring() -> None:
    """[P2-B] T4 整改卡与义务映射不得因包含“收入支出决算总表”子串错挂到 T1 行。"""
    from src.services.customer_report_export import (
        _map_card_to_checklist_idx,
        _map_obligation_to_checklist_idx,
    )

    assert _map_obligation_to_checklist_idx("OBL-TXT-T4", "缺少财政拨款收入支出决算总表") == 7
    assert (
        _map_card_to_checklist_idx(
            {
                "title": "缺少财政拨款收入支出决算总表",
                "desc": "未找到财政拨款收入支出决算总表",
                "raw_issue": {"obligation_ids": ["OBL-TXT-T4"]},
            }
        )
        == 7
    )
    assert (
        _map_card_to_checklist_idx(
            {
                "title": "缺少财政拨款收入支出决算总表",
                "desc": "",
                "raw_issue": {"obligation_ids": ["OBL-STRUCT-NINE-TABLES"]},
            }
        )
        == 7
    )
    assert (
        _map_card_to_checklist_idx(
            {
                "title": "收入支出决算总表收支合计不一致",
                "desc": "",
                "raw_issue": {"obligation_ids": ["OBL-TXT-T1"]},
            }
        )
        == 26
    )


def test_final_checklist_answers_each_disclosure_question(tmp_path: Path) -> None:
    pdf_path = tmp_path / "disclosure.pdf"
    _create_sample_pdf(pdf_path, [
        ["一、收入支出决算总表", "三、支出决算表", "四、财政拨款收入支出决算总表"],
        ["支出决算表"],
        ["财政拨款收入支出决算总表"],
        ["财政拨款“三公”经费支出决算表"],
        ["三公经费情况说明", "公务用车运行维护费 12.77 万元。公务接待0批次、0人次。"],
    ], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf_path) as doc:
        _draw_sample_table(doc[1], [
            ["科目编码", "科目名称", "本年支出合计", "基本支出", "项目支出"],
            ["合计", "", "11.54", "11.54", ""],
            ["201", "一般公共服务支出", "11.54", "11.54", ""],
        ])
        _draw_sample_table(doc[2], [
            ["收入", "", "支出", "", "", "", ""],
            ["项目", "决算数", "项目", "合计", "一般公共预算财政拨款", "政府性基金预算财政拨款", "国有资本经营预算财政拨款"],
            ["财政拨款收入", "11.54", "本年支出", "11.54", "11.54", "", ""],
        ])
        _draw_sample_table(doc[3], [
            ["因公出国", "公务用车运行维护费", "公务接待费", "预算数", "决算数"],
            ["0.00", "11.54", "0.00", "11.54", "11.54"],
        ])
        doc.saveIncr()
    issues: list[dict[str, Any]] = [
        {"id": "amount", "rule_id": "V33-224", "title": "公务用车运行维护费表文不一致",
         "obligation_ids": ["OBL-TXT-T7", "OBL-SG-TABLE-TEXT"]},
        {"id": "format", "rule_id": "CMM-010", "title": "小数位不统一",
         "message": "公务接待费为0万元，接待0批次、0人次。",
         "obligation_ids": ["OBL-TEXT-AMOUNT-FORMAT"]},
        {"id": "fund", "rule_id": "CMM-026", "title": "政府性基金决算表有金额却写本表无数据",
         "obligation_ids": ["OBL-STRUCT-EMPTY-STATEMENT"]},
        {"id": "procurement", "rule_id": "BUD-121", "title": "政府采购金额分项之和不一致",
         "obligation_ids": ["OBL-DISCLOSURE-PROCUREMENT"]},
        {"id": "page-count", "rule_id": "V33-003", "title": "页数过少，疑似不完整",
         "obligation_ids": ["OBL-STRUCT-NINE-TABLES"]},
    ]
    for finding in issues:
        finding.update(page_number=5, severity="medium")
    receipts = [
        {"obligation_id": "OBL-STRUCT-NINE-TABLES", "rule_id": "V33-002", "status": "pass"},
        {"obligation_id": "OBL-STRUCT-NINE-TABLES", "rule_id": "V33-003", "status": "fail", "issue_refs": ["page-count"]},
        {"obligation_id": "OBL-TXT-T7", "rule_id": "V33-224", "status": "fail", "issue_refs": ["amount"]},
        {"obligation_id": "OBL-SG-YOY", "rule_id": "V33-245", "status": "pass"},
        {"obligation_id": "OBL-SG-COMPLETION", "rule_id": "V33-SG-COMPLETION", "status": "pass"},
        {"obligation_id": "OBL-SG-COUNTS", "rule_id": "V33-SG-COMPLETION", "status": "pass"},
        {"obligation_id": "OBL-SG-COUNTS", "rule_id": "V33-SG-COMPLETION", "sub_check_id": "quantity:vehicle_stock",
         "status": "pass"},
        {"obligation_id": "OBL-SG-COUNTS", "rule_id": "V33-SG-COMPLETION", "sub_check_id": "quantity:reception",
         "status": "not_applicable", "formula": "接待费决算数为0，视为已披露"},
    ]
    report = {
        "issues": issues, "check_receipts": receipts,
        "obligation_review": {"items": [{
            "obligation_id": "OBL-SG-COMPLETION",
            "title": "三公经费预算数与决算数对比及说明",
            "decision": "verified_issue",
            "note": "因公出国的零预算写成完成预算的100%。",
            "locations": [{"page": 5}],
        }]},
    }
    payload = {
        "report_kind": "final", "status": "done", "review_status": "completed", "review_report": report,
        "human_decisions": {item["id"]: {"status": "confirmed"} for item in issues},
    }

    def read_cells():
        xlsx, *_ = build_customer_xlsx_bytes("disclosure", payload, source_pdf_path=pdf_path)
        parsed = _read_xlsx_sheets(xlsx)
        return parsed["sheets"]["公开情况检查表"]["cells"]

    cells = read_cells()
    assert cells["D18"] == "待复核"
    assert cells["D20"] == cells["D26"] == "是"
    assert cells["D21"] == cells["D23"] == cells["D24"] == cells["D25"] == cells["D29"] == "待复核"
    assert cells["D32"] == "否"
    assert "第 2 页" in cells["E12"] and "第 1 页" not in cells["E12"] and "第 3 页" not in cells["E12"]
    assert "第 3 页" in cells["E13"] and "第 1 页" not in cells["E13"]
    assert "第 4 页" in cells["E20"] and "表文不一致" not in cells["E20"]
    assert "无发生依据" in cells["E26"] and "小数位" not in cells["E26"]

    report["obligation_review"]["items"].append({
        "obligation_id": "OBL-SG-COUNTS",
        "title": "三公经费数量要素披露（购置数、团组/人数、接待批次/人数、车辆保有量）",
        "scope_decisions": {"grp:whole": {
            "decision": "verified_ok", "evidence_reference": "第5页出国0团0人，接待0批0人，购车4辆保有41辆",
        }},
    })
    cells = read_cells()
    assert cells["D24"] == cells["D25"] == cells["D26"] == "是"
    assert "第5页" in cells["E26"]

    # 真正缺表、缺数量和缺少项级披露时，对应行仍判否。
    for issue_id, rule, title, location in (
        ("no-table", "V33-002", "缺失表：财政拨款“三公”经费支出决算表。", {}),
        ("no-count", "V33-SG-COMPLETION", "三公经费数量要素未披露：公务接待人数。", {"count_field": "reception_people"}),
        ("no-level", "V33-106", "一般公共预算未公开到功能分类项级。", {}),
    ):
        issues.append({
            "id": issue_id, "rule_id": rule, "title": title, "location": location,
            "page_number": 5, "severity": "medium",
        })
        payload["human_decisions"][issue_id] = {"status": "confirmed"}
    cells = read_cells()
    assert cells["D15"] == cells["D20"] == cells["D26"] == "否"
    assert "缺失表" in cells["E20"] and "表文不一致" not in cells["E20"]
    assert "公务接待人数" in cells["E26"] and "小数位" not in cells["E26"]


def test_local_export_rejects_stale_review_lock_from_previous_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1-C] 无 DATABASE_URL 时，第 1 版复核锁不得放行第 2 版 pending 材料的正式导出。"""
    from src.services import issue_workflow_store

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(disclosure_calendar, "calendar_path", lambda: tmp_path / "empty-cal.json")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    job_id = "job-stale-lock"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    _create_sample_pdf(job_dir / "source.pdf", [["2026年度部门预算", "普陀区示例局"]])

    status_v2 = {
        "job_id": job_id,
        "status": "done",
        "analysis_revision": "rev-2",
        "filename": "普陀区示例局2026年度预算.pdf",
        "organization_name": "普陀区示例局",
        "fiscal_year": 2026,
        "report_kind": "budget",
        "doc_type": "dept_budget",
        "saved_path": f"{job_id}/source.pdf",
        "review_status": "pending",
        "result": {"rule_findings": [], "issues": []},
    }
    (job_dir / "status.json").write_text(json.dumps(status_v2, ensure_ascii=False), encoding="utf-8")

    # 1. 第 1 版的复核锁（analysis_revision=rev-1）仍在，但当前已分析为 rev-2 且待复核 -> 必须返回 409
    issue_workflow_store.set_review_lock(
        job_id,
        slot_id="slot-1",
        review_session_id="sess-1",
        analysis_basis_token=f"{job_id}:1",
        completed_by="reviewer",
        analysis_revision="rev-1",
    )
    client = TestClient(app)
    for fmt in ("xlsx", "clean_pdf", "zip"):
        resp = client.get(f"/api/reports/download?job_id={job_id}&format={fmt}")
        assert resp.status_code == 409, (fmt, resp.status_code, resp.text)
        assert resp.json()["detail"]["error"] == "review_not_completed"

    # 2. 旧格式锁未带 analysis_revision，仅带不匹配/无法证明版本的 token -> 同样 409
    issue_workflow_store.set_review_lock(
        job_id,
        slot_id="slot-1",
        review_session_id="sess-1",
        analysis_basis_token="opaque-token-v1",
        completed_by="reviewer",
    )
    resp_opaque = client.get(f"/api/reports/download?job_id={job_id}&format=xlsx")
    assert resp_opaque.status_code == 409

    # 3. 绑定到当前 rev-2 的锁，且未被 invalidated -> 放行 200
    issue_workflow_store.set_review_lock(
        job_id,
        slot_id="slot-1",
        review_session_id="sess-2",
        analysis_basis_token=f"{job_id}:2",
        completed_by="reviewer",
        analysis_revision="rev-2",
    )
    resp_ok = client.get(f"/api/reports/download?job_id={job_id}&format=xlsx")
    assert resp_ok.status_code == 200

    # 4. 即便锁存在，若状态已明确标记 invalidated -> 仍返回 409
    status_v2["review_status"] = "invalidated"
    (job_dir / "status.json").write_text(json.dumps(status_v2, ensure_ascii=False), encoding="utf-8")
    resp_inv = client.get(f"/api/reports/download?job_id={job_id}&format=xlsx")
    assert resp_inv.status_code == 409


def test_single_customer_export_offloads_to_threadpool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-G] 单份正式导出（xlsx / clean_pdf / zip）须通过 run_in_threadpool 执行，避免阻塞事件循环。"""
    from api.routes import reports as reports_route

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(disclosure_calendar, "calendar_path", lambda: tmp_path / "empty-cal.json")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    job_id = "job-threadpool"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    _create_sample_pdf(job_dir / "source.pdf", [["2026年度部门预算", "普陀区示例局"]])
    (job_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "done",
                "analysis_revision": "rev-tp-1",
                "filename": "普陀区示例局2026年度预算.pdf",
                "organization_name": "普陀区示例局",
                "fiscal_year": 2026,
                "report_kind": "budget",
                "doc_type": "dept_budget",
                "saved_path": f"{job_id}/source.pdf",
                "review_status": "completed",
                "result": {"rule_findings": [], "issues": []},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    real_run_in_threadpool = reports_route.run_in_threadpool
    called_funcs: List[str] = []

    async def tracked_threadpool(func, *args, **kwargs):
        called_funcs.append(getattr(func, "__name__", repr(func)))
        return await real_run_in_threadpool(func, *args, **kwargs)

    monkeypatch.setattr(reports_route, "run_in_threadpool", tracked_threadpool)

    client = TestClient(app)
    for fmt, expected_fn in (
        ("xlsx", "build_customer_xlsx_bytes"),
        ("clean_pdf", "build_customer_clean_pdf_bytes"),
        ("zip", "build_customer_bundle_zip_bytes"),
    ):
        resp = client.get(f"/api/reports/download?job_id={job_id}&format={fmt}")
        assert resp.status_code == 200, (fmt, resp.status_code, resp.text)
        assert expected_fn in called_funcs


def test_version_tag_naming_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services.customer_report_export import format_version_tag

    assert format_version_tag(1, "2025-03-10T09:00:00Z") == "V1_20250310"
    assert format_version_tag(2, None) == "V2"
    assert format_version_tag(0, "2025-03-10") == ""
    assert format_version_tag(-1, "2025-03-10") == ""

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(disclosure_calendar, "calendar_path", lambda: tmp_path / "empty-cal.json")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    job_id = "job-ver-tag"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    _create_sample_pdf(job_dir / "source.pdf", [["2025年度部门预算", "普陀区财政局"]])
    (job_dir / "status.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "done",
                "analysis_revision": "rev-vt-1",
                "filename": "普陀区财政局2025年度预算.pdf",
                "organization_name": "普陀区财政局",
                "fiscal_year": 2025,
                "report_kind": "budget",
                "doc_type": "dept_budget",
                "saved_path": f"{job_id}/source.pdf",
                "review_status": "completed",
                "result": {"rule_findings": [], "issues": []},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    client = TestClient(app)
    bad = client.get(f"/api/reports/download?job_id={job_id}&format=zip&version_tag=../bad")
    assert bad.status_code == 422

    ok = client.get(f"/api/reports/download?job_id={job_id}&format=zip&version_tag=V1_20250310")
    assert ok.status_code == 200
    disp = unquote(ok.headers.get("content-disposition") or "")
    assert "V1_20250310.zip" in disp
    with zipfile.ZipFile(io.BytesIO(ok.content)) as zf:
        names = sorted(zf.namelist())
        assert len(names) == 2
        assert any(n.endswith("_V1_20250310公开检查报告.xlsx") for n in names)
        assert any(n.endswith("_V1_20250310_红框定位.pdf") for n in names)


def test_historical_completed_version_export_in_db_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上传 V2 后，已完成复核的历史 V1（会话已标记 invalidated 但保留 completed_at）仍可导出且不串 V2 结论。"""
    import asyncio
    from api import material_access
    from api.routes import reports as reports_route
    from src.services import analysis_fact_snapshot, review_lifecycle_service, review_obligation_store

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(disclosure_calendar, "calendar_path", lambda: tmp_path / "empty-cal.json")
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused-for-mock")
    monkeypatch.setattr(
        reports_route,
        "require_job_access",
        lambda _req, jid: (None, "tok", {"username": "reviewer", "is_admin": True}, {"job_id": jid}),
    )
    monkeypatch.setattr(
        material_access,
        "build_access_scope",
        lambda _user: material_access.MaterialAccessScope(visible_org_ids=None),
    )

    for jid, ver_label in (("job-hist-v1", "第一版"), ("job-cur-v2", "第二版")):
        jdir = tmp_path / jid
        jdir.mkdir(parents=True)
        _create_sample_pdf(jdir / "source.pdf", [[f"2025年度部门预算 {ver_label}", "普陀区财政局"]])

    async def fake_read_db(job_uuid: str, revision_id=None):
        doc_ver = 101 if job_uuid == "job-hist-v1" else 102
        return {
            "job_id": job_uuid,
            "status": "done",
            "analysis_revision": f"fact-{job_uuid}",
            "filename": f"普陀区财政局2025年度预算_{job_uuid}.pdf",
            "organization_name": "普陀区财政局",
            "fiscal_year": 2025,
            "report_kind": "budget",
            "doc_type": "dept_budget",
            "saved_path": f"{job_uuid}/source.pdf",
            "structured_ingest": {"document_version_id": doc_ver},
            "result": {"rule_findings": [], "issues": []},
        }

    class FakeConn:
        def transaction(self, **_kwargs):
            class _Tx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_args):
                    return False

            return _Tx()

        async def fetchrow(self, sql: str, *args):
            if "FROM analysis_jobs" in sql:
                jid = args[0]
                return {"current_fact_revision_id": f"fact-{jid}", "analysis_revision": 1}
            if "FROM fiscal_document_versions" in sql:
                ver_id = args[0]
                if ver_id == 101:
                    return {"id": 101, "version_number": 1, "slot_id": "slot-multi"}
                return None
            if "FROM review_sessions" in sql:
                jid = args[1]
                if jid == "job-hist-v1":
                    return {
                        "review_session_id": "sess-v1",
                        "slot_id": "slot-multi",
                        "document_version_id": 101,
                        "analysis_job_uuid": "job-hist-v1",
                        "analysis_basis_token": "job-hist-v1:1",
                        "status": "invalidated",
                        "completed_by": "reviewer1",
                        "completed_at": "2025-03-10T09:30:00Z",
                    }
                return None
            return None

    async def fake_with_conn(cb):
        return await cb(FakeConn())

    async def fake_load_review_by_job(_conn, _job_uuid):
        from types import SimpleNamespace

        return SimpleNamespace(
            review_context=SimpleNamespace(available=True),
            review=SimpleNamespace(
                model_dump=lambda **_kw: {
                    "slot_id": "slot-multi",
                    "current_analysis": {
                        "job_uuid": "job-cur-v2",
                        "analysis_revision": 1,
                        "document_version_id": 102,
                        "analysis_basis_token": "job-cur-v2:1",
                    },
                    "current_session": None,
                    "history": [],
                    "obligation_review": {"available": True, "items": []},
                }
            ),
        )

    from src.services.material_detail_query_service import MaterialDetailQueryService

    async def fake_load_slot_row(self, _slot_id):
        return {
            "slot_id": "slot-multi",
            "jurisdiction_org_id": "dist-pt",
            "department_org_id": "dept-pt",
            "subject_org_id": "dept-pt",
        }

    async def fake_list_decisions(_conn, session_id):
        if session_id == "sess-v1":
            return [
                {
                    "obligation_id": "OBL-DISCLOSURE-PROCUREMENT",
                    "scope_key": "",
                    "decision": "verified_ok",
                    "revision": 1,
                    "reviewer": "reviewer1",
                    "reviewed_at": "2025-03-10T09:20:00Z",
                    "note": "V1已人工核验",
                    "evidence_reference": "第2页",
                }
            ]
        return []

    async def fake_load_source(_jid, _payload):
        return {"source_url": None, "published_at": None}

    monkeypatch.setattr(analysis_fact_snapshot, "read_database_result", fake_read_db)
    monkeypatch.setattr(material_access, "with_connection", fake_with_conn)
    monkeypatch.setattr(review_lifecycle_service, "load_review_by_job", fake_load_review_by_job)
    monkeypatch.setattr(MaterialDetailQueryService, "load_slot_row", fake_load_slot_row)
    monkeypatch.setattr(review_obligation_store, "list_session_decisions", fake_list_decisions)
    monkeypatch.setattr(reports_route, "_load_export_material_source", fake_load_source)

    client = TestClient(app)
    resp_v1 = client.get("/api/reports/download?job_id=job-hist-v1&format=zip")
    assert resp_v1.status_code == 200, resp_v1.text
    disp = unquote(resp_v1.headers.get("content-disposition") or "")
    assert "V1_20250310.zip" in disp
    with zipfile.ZipFile(io.BytesIO(resp_v1.content)) as zf:
        names = zf.namelist()
        assert any(n.endswith("_V1_20250310公开检查报告.xlsx") for n in names)
        assert any(n.endswith("_V1_20250310_红框定位.pdf") for n in names)

    # 未完成复核的 V2 草稿依然必须 409 拦截
    resp_v2 = client.get("/api/reports/download?job_id=job-cur-v2&format=zip")
    assert resp_v2.status_code == 409


def test_material_versions_download_endpoint_packages_versions_and_handles_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api import material_access
    from api.routes import reports as reports_route
    from fastapi import HTTPException
    from src.services import customer_report_export, material_report_query

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(disclosure_calendar, "calendar_path", lambda: tmp_path / "empty-cal.json")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(
        reports_route,
        "require_login",
        lambda _req: (None, "tok", {"username": "admin", "is_admin": True}),
    )
    monkeypatch.setattr(
        material_access,
        "build_access_scope",
        lambda _user: material_access.MaterialAccessScope(visible_org_ids=None),
    )
    monkeypatch.setattr(reports_route, "_batch_job_is_accessible", lambda _u, _p: True)
    monkeypatch.setattr(reports_route, "user_can_access_job", lambda _u, _p: True)

    for jid, year_txt in (("job-mv-1", "V1"), ("job-mv-2", "V2"), ("job-mv-3", "V3pending")):
        jdir = tmp_path / jid
        jdir.mkdir(parents=True)
        _create_sample_pdf(jdir / "source.pdf", [[f"2025年度部门预算 {year_txt}", "普陀区财政局"]])
        (jdir / "status.json").write_text(
            json.dumps(
                {
                    "job_id": jid,
                    "status": "done",
                    "analysis_revision": f"rev-{jid}",
                    "filename": "普陀区财政局2025年度预算.pdf",
                    "organization_name": "普陀区财政局",
                    "fiscal_year": 2025,
                    "report_kind": "budget",
                    "doc_type": "dept_budget",
                    "saved_path": f"{jid}/source.pdf",
                    "review_status": "pending" if jid == "job-mv-3" else "completed",
                    "result": {"rule_findings": [], "issues": []},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    state = {"versions": []}

    class FakeConn:
        pass

    async def fake_with_conn(cb):
        return await cb(FakeConn())

    async def fake_load_rows(_conn, **_kwargs):
        return [
            {
                "slot_id": "slot-mv",
                "organization_id": "dept-pt",
                "versions": state["versions"],
            }
        ]

    monkeypatch.setattr(material_access, "with_connection", fake_with_conn)
    monkeypatch.setattr(material_report_query, "load_report_rows", fake_load_rows)

    state["versions"] = [
        {
            "document_version_id": 1,
            "version_number": 1,
            "is_current": False,
            "current_run": {"job_id": "job-mv-1", "status": "done", "analysis_revision": "rev-job-mv-1"},
            "runs": [{"job_id": "job-mv-1", "status": "done", "analysis_revision": "rev-job-mv-1"}],
            "review": {"status": "invalidated", "reviewed_at": None},
            "reviews": [
                {
                    "status": "invalidated",
                    "analysis_job_uuid": "job-mv-1",
                    "analysis_basis_token": "job-mv-1:1",
                    "completed_at": "2025-03-10T08:00:00Z",
                    "confirmed_count": 5,
                }
            ],
        },
        {
            "document_version_id": 2,
            "version_number": 2,
            "is_current": False,
            "current_run": {"job_id": "job-mv-2", "status": "done", "analysis_revision": "rev-job-mv-2"},
            "runs": [{"job_id": "job-mv-2", "status": "done", "analysis_revision": "rev-job-mv-2"}],
            "review": {"status": "completed", "reviewed_at": "2025-03-25T09:00:00Z"},
            "reviews": [],
        },
        {
            "document_version_id": 3,
            "version_number": 3,
            "is_current": True,
            "current_run": {"job_id": "job-mv-3", "status": "done", "analysis_revision": "rev-job-mv-3"},
            "runs": [{"job_id": "job-mv-3", "status": "done", "analysis_revision": "rev-job-mv-3"}],
            "review": {"status": "pending", "reviewed_at": None},
            "reviews": [],
        },
    ]

    client = TestClient(app)
    bad = client.get("/api/reports/material-versions/download?slot_id=../bad")
    assert bad.status_code == 422

    resp = client.get("/api/reports/material-versions/download?slot_id=slot-mv")
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("x-exported-count") == "2"
    disp = unquote(resp.headers.get("content-disposition") or "")
    assert "_历次版本.zip" in disp
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = sorted(zf.namelist())
        assert len(names) == 4
        assert any(n.startswith("V1_20250310/") and n.endswith("公开检查报告.xlsx") for n in names)
        assert any(n.startswith("V1_20250310/") and n.endswith("_红框定位.pdf") for n in names)
        assert any(n.startswith("V2_20250325/") and n.endswith("公开检查报告.xlsx") for n in names)
        assert any(n.startswith("V2_20250325/") and n.endswith("_红框定位.pdf") for n in names)
        assert all("job-mv-3" not in n and "V3" not in n for n in names)

    def fail_render(*args, **kwargs):
        raise RuntimeError("测试用版本渲染异常内部细节")

    render = customer_report_export.build_customer_dual_artifacts
    for failed, successful in ((1, 2), (2, 1)):
        def render_one(job_id, *args, _failed=failed, **kwargs):
            if job_id == f"job-mv-{_failed}":
                fail_render()
            return render(job_id, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(customer_report_export, "build_customer_dual_artifacts", render_one)
            partial_resp = client.get("/api/reports/material-versions/download?slot_id=slot-mv")
        assert partial_resp.status_code == 200
        assert partial_resp.headers["x-exported-count"] == "1"
        assert partial_resp.headers["x-failed-versions"].startswith(f"V{failed}_")
        with zipfile.ZipFile(io.BytesIO(partial_resp.content)) as archive:
            assert archive.testzip() is None
            assert len(archive.namelist()) == 2
            assert all(name.startswith(f"V{successful}_") for name in archive.namelist())

    with monkeypatch.context() as patch:
        patch.setattr(customer_report_export, "build_customer_dual_artifacts", fail_render)
        failed_resp = client.get("/api/reports/material-versions/download?slot_id=slot-mv")
        assert failed_resp.status_code == 500
        assert failed_resp.json()["error"] == "material_versions_export_failed"
        assert "报告生成失败" in failed_resp.json()["detail"]
        assert "测试用版本渲染异常内部细节" not in failed_resp.text

    load_payload = reports_route._load_customer_export_payload

    async def load_one(job_id, *args, **kwargs):
        if job_id == "job-mv-1":
            raise OSError("测试用快照读取异常内部细节")
        return await load_payload(job_id, *args, **kwargs)

    def missing_source(*_args):
        raise HTTPException(status_code=404)

    with monkeypatch.context() as patch:
        patch.setattr(reports_route, "_load_customer_export_payload", load_one)
        partial = client.get("/api/reports/material-versions/download?slot_id=slot-mv")
        assert partial.status_code == 200
        assert partial.headers["x-exported-count"] == "1"
        assert partial.headers["x-failed-versions"] == "V1_20250310"
        with zipfile.ZipFile(io.BytesIO(partial.content)) as archive:
            assert len(archive.namelist()) == 2
            assert all(name.startswith("V2_20250325/") for name in archive.namelist())

        patch.setattr(reports_route, "_resolve_source_pdf", missing_source)
        unavailable = client.get("/api/reports/material-versions/download?slot_id=slot-mv")
        assert unavailable.status_code == 500
        assert unavailable.json()["error"] == "material_versions_export_failed"
        assert "测试用快照读取异常内部细节" not in unavailable.text

    recovered = client.get("/api/reports/material-versions/download?slot_id=slot-mv")
    assert recovered.status_code == 200
    assert recovered.headers["x-exported-count"] == "2"
    assert "x-failed-versions" not in recovered.headers

    # 无任何已完成版本 -> 404 no_completed_reports
    state["versions"] = [state["versions"][2]]
    empty_resp = client.get("/api/reports/material-versions/download?slot_id=slot-mv")
    assert empty_resp.status_code == 404
    assert empty_resp.json()["error"] == "no_completed_reports"


def test_same_page_same_obligation_keeps_independent_human_element_issue(tmp_path: Path) -> None:
    """[P1-1] 同页已有同义务自动卡片时，页码与不同核查要素的人工确认问题不得被吞掉。"""
    fitz = pytest.importorskip("pymupdf")
    pdf_path = tmp_path / "same_page_sg_elements.pdf"
    doc = fitz.open()
    try:
        for idx in range(1, 13):
            page = doc.new_page()
            if idx == 12:
                lines = [
                    "七、财政拨款“三公”经费支出决算情况说明",
                    "公务接待费 0.80 万元。",
                ]
            else:
                lines = [f"第 {idx} 页正文内容"]
            y = 72
            for line in lines:
                page.insert_text((72, y), line, fontsize=11, fontname="china-s")
                y += 20
        doc.save(pdf_path)
    finally:
        doc.close()

    base_payload: dict[str, Any] = {
        "job_id": "job-same-page-sg",
        "status": "done",
        "analysis_revision": "rev-same-page-1",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "human_decisions": {"ISS-RECEPTION-BATCH": {"status": "confirmed", "note": ""}},
        "review_report": {
            "issues": [
                {
                    "id": "ISS-RECEPTION-BATCH",
                    "rule_id": "V33-SG-COMPLETION",
                    "severity": "medium",
                    "title": "公务接待批次缺失",
                    "message": "第12页公务接待费未说明接待批次。",
                    "page_number": 12,
                    "obligation_ids": ["OBL-SG-COUNTS"],
                    "evidence_status": "complete",
                    "evidence": [{"page": 12, "text": "第12页 公务接待费 0.80 万元"}],
                    "evidence_verification": {"status": "verified", "source_identity_complete": True},
                }
            ],
            "tips": [],
            "manual_review": [],
            "obligation_review": {
                "available": True,
                "session_status": "completed",
                "items": [
                    {
                        "obligation_id": "OBL-SG-COUNTS",
                        "title": "三公经费数量要素披露",
                        "decision": "verified_issue",
                        "note": "接待人数缺失",
                        "evidence_reference": "第12页",
                        "locations": [{"page": 12}],
                    }
                ],
            },
        },
    }
    _, _, _, cards = build_customer_xlsx_bytes(
        "job-same-page-sg", base_payload, source_pdf_path=pdf_path
    )
    assert len(cards) == 2
    combined = "\n".join(f"{c['title']} {c['desc']}" for c in cards)
    assert "接待批次" in combined
    assert "接待人数缺失" in combined

    # 反例对照：若人工 note 也指向同一要素（接待批次缺失），则去重为 1 张卡片
    dup_payload = {
        **base_payload,
        "review_report": {
            **base_payload["review_report"],
            "obligation_review": {
                "available": True,
                "session_status": "completed",
                "items": [
                    {
                        "obligation_id": "OBL-SG-COUNTS",
                        "title": "三公经费数量要素披露",
                        "decision": "verified_issue",
                        "note": "第12页公务接待费未说明接待批次",
                        "evidence_reference": "第12页",
                        "locations": [{"page": 12}],
                    }
                ],
            },
        },
    }
    _, _, _, cards_dup = build_customer_xlsx_bytes(
        "job-same-page-sg", dup_payload, source_pdf_path=pdf_path
    )
    assert len(cards_dup) == 1


def test_v33_003_pass_receipt_never_marks_nine_tables_passed_when_v33_002_fails(tmp_path: Path) -> None:
    """[P1-2] V33-003（页数检查）的通过回执不得让九张表显示达标，未排除的 V33-002 fail 须保留待复核。"""
    pdf_path = tmp_path / "v33_003_receipt.pdf"
    _create_sample_pdf(
        pdf_path,
        [
            ["上海市普陀区示例局2025年度部门决算"],
            ["收入支出决算总表", "财政拨款收入支出决算总表"],
        ],
    )
    payload = {
        "job_id": "job-v33-003-vs-002",
        "status": "done",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "review_report": {
            "issues": [],
            "tips": [],
            "manual_review": [],
            "check_receipts": [
                {
                    "obligation_id": "OBL-STRUCT-NINE-TABLES",
                    "rule_id": "V33-002",
                    "title": "决算九张表完整性核查",
                    "status": "fail",
                },
                {
                    "obligation_id": "OBL-STRUCT-NINE-TABLES",
                    "rule_id": "V33-003",
                    "title": "文件页数与大小检查",
                    "status": "pass",
                },
            ],
        },
        "result": {"rule_findings": [], "issues": []},
    }
    xlsx_bytes, _, _, cards = build_customer_xlsx_bytes(
        "job-v33-003-vs-002", payload, source_pdf_path=pdf_path
    )
    assert cards == []
    s2 = _read_xlsx_sheets(xlsx_bytes)["sheets"]["公开情况检查表"]
    # row index 7（T4 财政拨款收入支出决算总表）对应 Excel 第 13 行，且所有九表行（Excel 第 10/11/12/13/14/16/18/19/20 行）均不得标“是”
    assert s2["cells"]["D13"] == "待复核", (s2["cells"]["D13"], s2["cells"]["E13"])
    for row_num in (10, 11, 12, 13, 14, 16, 18, 19, 20):
        assert s2["cells"][f"D{row_num}"] == "待复核", (row_num, s2["cells"][f"D{row_num}"], s2["cells"][f"E{row_num}"])


def test_amount_search_rejects_partial_substring_of_larger_number(tmp_path: Path) -> None:
    """[P2-2] 页上只有 1210.25 时搜索 210.25 不得误框后半段；独立出现 210.25 时仍正常定位。"""
    fitz = pytest.importorskip("pymupdf")
    from src.services.customer_report_export import _collect_item_anchors, _search_page_bbox

    pdf_path = tmp_path / "numeric_boundary.pdf"
    doc = fitz.open()
    try:
        p1 = doc.new_page()
        p1.insert_text((72, 100), "办公费支出 1210.25 万元", fontsize=11, fontname="china-s")
        p2 = doc.new_page()
        p2.insert_text((72, 100), "差旅费支出 210.25万元", fontsize=11, fontname="china-s")
        doc.save(pdf_path)
    finally:
        doc.close()

    with fitz.open(pdf_path) as check_doc:
        assert _search_page_bbox(check_doc[0], "210.25") is None
        hit_p2 = _search_page_bbox(check_doc[1], "210.25")
        assert hit_p2 is not None

        item = {
            "id": "iss-num-boundary",
            "title": "差旅费金额与表格不一致",
            "page_number": 1,
            "evidence": [{"page": 1, "text": "210.25"}],
        }
        assert _collect_item_anchors(check_doc, item) == []


@pytest.mark.parametrize("export_case", ["historical", "current", "current_without_workflow", "current_no_confirmed"])
def test_final_export_uses_completed_findings_without_a_grouping_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, export_case: str,
) -> None:
    """旧决算办结会话的确认清单应同时覆盖当前及历史下载，并允许恢复缺少工作流镜像的报告。"""
    import asyncio
    from api import material_access
    from api.routes import reports as reports_route
    from src.services import (
        analysis_fact_snapshot,
        issue_workflow_store,
        review_lifecycle_service,
        review_obligation_store,
        review_session_store,
    )
    from src.services.material_detail_query_service import MaterialDetailQueryService

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://mock/test")
    monkeypatch.setattr(
        issue_workflow_store,
        "_store_path",
        lambda: tmp_path / ".issue_workflow_persistence.json",
    )

    jdir = tmp_path / "job-hist-freeze"
    jdir.mkdir(parents=True)
    _create_sample_pdf(jdir / "source.pdf", [["封面", "第2页 支出合计 100.00 万元"]])

    finding = {
        "id": "f-hist-1",
        "rule_id": "V33-201",
        "severity": "high",
        "title": "表间支出合计不一致",
        "message": "第2页支出合计与总表不一致",
        "page_number": 2,
        "evidence_status": "complete",
        "evidence": [{"page": 2, "text": "第2页 支出合计 100.00 万元"}],
        "evidence_verification": {"status": "verified", "source_identity_complete": True},
    }
    base_result = {
        "job_id": "job-hist-freeze",
        "status": "done",
        "analysis_revision": "fact-hist-1",
        "filename": "普陀区示例局2025年度部门决算.pdf",
        "organization_name": "普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "saved_path": "job-hist-freeze/source.pdf",
        "structured_ingest": {"document_version_id": 201},
        "result": {"rule_findings": [finding], "issues": []},
    }
    (jdir / "status.json").write_text(json.dumps(base_result, ensure_ascii=False), encoding="utf-8")

    # T1（会话完成前）将问题确认；T2（重新复核后）将同一问题改为 no_issue
    with issue_workflow_store._state_lock():
        st = issue_workflow_store._read_state()
        st["decision_events"] = [
            {
                "event_id": "ev-t1",
                "job_id": "job-hist-freeze",
                "issue_id": "f-hist-1",
                "status": "confirmed",
                "note": "T1历史确认意见",
                "analysis_revision": "fact-hist-1",
                "updated_by": "reviewer1",
                "updated_at": "2026-11-01T10:00:00Z",
                "revision": 1,
            },
            {
                "event_id": "ev-t2",
                "job_id": "job-hist-freeze",
                "issue_id": "f-hist-1",
                "status": "no_issue",
                "note": "T2后续改为误报",
                "analysis_revision": "fact-hist-1",
                "updated_by": "reviewer2",
                "updated_at": "2026-11-02T10:00:00Z",
                "revision": 2,
            },
        ]
        if export_case == "current_without_workflow":
            st["decision_events"] = []
        issue_workflow_store._write_state(st)

    session = {
        "review_session_id": "sess-hist-1",
        "slot_id": "slot-hist",
        "document_version_id": 201,
        "analysis_job_uuid": "job-hist-freeze",
        "analysis_basis_token": "job-hist-freeze:1",
        "status": "invalidated" if export_case == "historical" else "completed",
        "completed_by": "reviewer1",
        "completed_at": "2026-11-01T10:30:00Z",
        "review_result": {
            "confirmed_findings": [] if export_case == "current_no_confirmed" else [
                {"issue_id": "f-hist-1", "title": "表间支出合计不一致", "severity": "high", "source": "rule"},
            ],
            "material_source": {"source_url": "https://example.org/v1.pdf", "published_at": "2026-08-10"},
        },
    }

    async def fake_read_db(job_uuid: str, revision_id=None):
        return dict(base_result)

    class FakeConn:
        def transaction(self, **_kwargs):
            class _Tx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_args):
                    return False

            return _Tx()

        async def fetchrow(self, sql: str, *args):
            if "FROM analysis_jobs" in sql:
                return {"current_fact_revision_id": "fact-hist-1", "analysis_revision": 1}
            if "FROM fiscal_document_versions" in sql:
                return {"id": 201, "version_number": 1, "slot_id": "slot-multi"}
            if "FROM review_sessions" in sql:
                return session
            return None

    async def fake_with_conn(cb):
        return await cb(FakeConn())

    async def fake_load_review_by_job(_conn, _job_uuid):
        from types import SimpleNamespace

        current = export_case != "historical"
        return SimpleNamespace(
            review_context=SimpleNamespace(available=True),
            review=SimpleNamespace(
                model_dump=lambda **_kw: {
                    "slot_id": "slot-hist",
                    "current_analysis": {
                        "job_uuid": "job-hist-freeze" if current else "job-hist-other",
                        "analysis_revision": 1 if current else 2,
                        "document_version_id": 201 if current else 202,
                        "analysis_basis_token": "job-hist-freeze:1" if current else "job-hist-other:2",
                    },
                    "current_session": session if current else None,
                    "history": [],
                    "obligation_review": {"available": True, "items": []},
                }
            ),
        )

    async def fake_load_slot_row(self, _slot_id):
        return {"slot_id": "slot-hist", "jurisdiction_org_id": "dist-pt"}

    async def fake_list_decisions(_conn, _session_id):
        return []

    monkeypatch.setattr(analysis_fact_snapshot, "read_database_result", fake_read_db)
    monkeypatch.setattr(material_access, "with_connection", fake_with_conn)
    monkeypatch.setattr(review_lifecycle_service, "load_review_by_job", fake_load_review_by_job)
    monkeypatch.setattr(MaterialDetailQueryService, "load_slot_row", fake_load_slot_row)
    monkeypatch.setattr(review_obligation_store, "list_session_decisions", fake_list_decisions)

    async def fake_get_session(_conn, _session_id):
        return session

    monkeypatch.setattr(review_session_store, "get_session_by_id", fake_get_session)

    hydrated = asyncio.run(
        reports_route._load_customer_export_payload("job-hist-freeze", {"username": "admin", "is_admin": True})
    )
    cal_file = tmp_path / "calendar.json"
    disclosure_calendar.upsert(
        disclosure_calendar.CalendarEntry(year=2025, kind="决算", level="部门", deadline="2026-08-13"),
        path=cal_file,
    )
    xlsx, _, _, cards = build_customer_xlsx_bytes(
        "job-hist-freeze", hydrated, source_pdf_path=jdir / "source.pdf", calendar_path=cal_file,
        source_url="https://example.org/v2.pdf", published_at="2026-08-31",
    )
    sheet = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]
    cells = sheet["cells"]
    if export_case == "current_no_confirmed":
        assert not cards and cells["D32"] != "否"
    else:
        assert len(cards) == 1 and cards[0]["title"] == "表间支出合计不一致"
        assert cells["D32"] == "否" and "表间支出合计不一致" in cells["E32"]
        assert any(link["ref"] == "E32" for link in sheet["hyperlinks"])
        if export_case != "current_without_workflow":
            assert "T1历史确认意见" in cards[0]["advice"]
    assert "2026年8月10日" in cells["A2"]
    assert "https://example.org/v1.pdf" in cells["A3"]
    assert cells["D33"] == "是"


def test_local_export_with_valid_review_lock_renders_completed_status_in_xlsx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P2-1] 本地模式有效复核锁放行后，报告正文不得仍显示“复核未完成”。"""
    from fastapi.testclient import TestClient
    from api.main import app
    from api.routes import reports as reports_route
    from src.services import issue_workflow_store

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(
        issue_workflow_store,
        "_store_path",
        lambda: tmp_path / ".issue_workflow_persistence.json",
    )
    monkeypatch.setattr(
        reports_route,
        "require_job_access",
        lambda _req, jid: (None, "tok", {"username": "reviewer", "is_admin": True}, {"job_id": jid}),
    )

    jdir = tmp_path / "job-local-lock-ok"
    jdir.mkdir(parents=True)
    _create_sample_pdf(jdir / "source.pdf", [["封面", "上海市普陀区示例局2025年度部门决算"]])
    (jdir / "status.json").write_text(
        json.dumps(
            {
                "job_id": "job-local-lock-ok",
                "status": "done",
                "review_status": "pending",
                "analysis_revision": "rev-2",
                "filename": "上海市普陀区示例局2025年度部门决算.pdf",
                "organization_name": "上海市普陀区示例局",
                "fiscal_year": 2025,
                "report_kind": "final",
                "doc_type": "dept_final",
                "saved_path": "job-local-lock-ok/source.pdf",
                "result": {"rule_findings": [], "issues": []},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with issue_workflow_store._state_lock():
        st = issue_workflow_store._read_state()
        st["review_locks"]["job-local-lock-ok"] = {
            "job_id": "job-local-lock-ok",
            "analysis_revision": "rev-2",
            "locked_by": "reviewer",
            "locked_at": "2026-11-28T12:00:00Z",
        }
        issue_workflow_store._write_state(st)

    client = TestClient(app)
    resp = client.get("/api/reports/download?job_id=job-local-lock-ok&format=xlsx")
    assert resp.status_code == 200, resp.text
    joined = "\n".join(_read_xlsx_sheets(resp.content)["shared_strings"])
    assert "复核未完成" not in joined
    assert "复核完成" in joined


def test_select_best_export_material_source_prefers_active_official_over_newer_manual() -> None:
    """[P2-4] 同槽位存在较新的手工无网址记录时，仍须优先取有效的官网公开网址与发布日期。"""
    from src.services.material_detail_query_service import select_best_publication_source

    sources = [
        {"source_kind": "manual_upload", "source_url": None, "published_at": None, "status": "active"},
        {
            "source_kind": "official_site",
            "source_url": "https://www.shpt.gov.cn/gk/retired.pdf",
            "published_at": "2026-01-01",
            "status": "retired",
        },
        {
            "source_kind": "official_site",
            "source_url": "https://www.shpt.gov.cn/gk/2026-02-10.pdf",
            "published_at": "2026-02-10T08:00:00Z",
            "status": "active",
        },
    ]
    assert select_best_publication_source(sources[:2]) == {"source_url": None, "published_at": None}
    picked = select_best_publication_source(sources)
    assert picked["source_url"] == "https://www.shpt.gov.cn/gk/2026-02-10.pdf"
    assert picked["published_at"] == "2026-02-10T08:00:00Z"


@pytest.mark.parametrize(("oid", "rule_id", "title"), [
    ("OBL-STRUCT-NINE-TABLES", "V33-003", "文件页数与大小检查"),
    ("OBL-STRUCT-COVER", "V33-001", "封面要素检查"),
    ("OBL-STRUCT-COVER", "CMM-019", "封面年度、单位名称与文种检查"),
    ("OBL-TEXT-AMOUNT-FORMAT", "CMM-010", "金额数字格式检查"),
])
def test_single_pass_receipt_cannot_mark_compilation_row_passed(
    tmp_path: Path, oid: str, rule_id: str, title: str,
) -> None:
    pdf_path = tmp_path / "missing_toc_8pages.pdf"
    _create_sample_pdf(
        pdf_path,
        [
            ["上海市普陀区示例局2025年度部门决算"],
            ["第一部分 部门概况", "一、主要职能", "二、机构设置"],
            ["第二部分 决算表", "收入支出决算总表"],
            ["第三部分 决算情况说明"],
            ["第四部分 名词解释"],
            ["附页一"],
            ["附页二"],
            ["附页三"],
        ],
        fontname="china-s",
    )
    payload = {
        "job_id": "job-v33-003-only-d32",
        "status": "done",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
        "review_status": "completed",
        "review_report": {
            "issues": [],
            "tips": [],
            "manual_review": [],
            "check_receipts": [
                {
                    "obligation_id": oid,
                    "rule_id": rule_id,
                    "title": title,
                    "status": "pass",
                },
            ],
        },
        "result": {"rule_findings": [], "issues": []},
    }
    xlsx_bytes, _, _, cards = build_customer_xlsx_bytes(
        "job-v33-003-only-d32", payload, source_pdf_path=pdf_path
    )
    assert cards == []
    s2 = _read_xlsx_sheets(xlsx_bytes)["sheets"]["公开情况检查表"]
    assert s2["cells"]["D32"] == "待复核", (s2["cells"]["D32"], s2["cells"]["E32"])
    assert "符合要求" not in s2["cells"]["E32"]
    assert f"已通过子项检查（{title}）" in s2["cells"]["E32"]


@pytest.mark.parametrize("kind", ["final", "budget"])
def test_compilation_row_accepts_complete_receipts_with_human_followup(tmp_path: Path, kind: str) -> None:
    from src.engine.check_obligations import get_obligation

    payload = {"status": "done", "review_status": "completed", "report_kind": kind}
    obligation_ids = (
        "OBL-STRUCT-COVER", "OBL-STRUCT-TOC-ALIGN", "OBL-STRUCT-SECTIONS",
        "OBL-STRUCT-NUMBERING", "OBL-STRUCT-PLACEHOLDER", "OBL-STRUCT-PUNCTUATION",
        "OBL-TEXT-TYPO", "OBL-TEXT-AMOUNT-FORMAT", "OBL-TEXT-AMOUNT-UNIT", "OBL-TEXT-YEAR",
    )
    receipts = [
        {"obligation_id": oid, "rule_id": rule, "sub_check_id": f"{oid}:{rule}", "status": "pass"}
        for oid in obligation_ids if oid != "OBL-STRUCT-TOC-ALIGN"
        for rule in get_obligation(oid).checkers_for(kind)
    ]
    pdf_path = tmp_path / "compilation.pdf"
    _create_sample_pdf(pdf_path, [["封面"], ["目录"], ["正文"]], fontname="china-s")
    review = {"check_receipts": receipts}

    def cells():
        xlsx, *_ = build_customer_xlsx_bytes(
            "full-compilation", {**payload, "review_report": review}, source_pdf_path=pdf_path,
        )
        return _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]

    assert cells()["D32"] == "待复核"
    review["obligation_review"] = {"items": [{
        "obligation_id": "OBL-STRUCT-TOC-ALIGN",
        "decision": "verified_ok",
        "evidence_reference": "逐项核对目录与正文标题",
    }]}
    assert cells()["D32"] == "是"
    if kind == "final":
        payload["use_ai_assist"] = False
        instance = {
            "obligation_id": "OBL-AI-SEMANTIC-REVIEW",
            "status": "ai_not_run",
            "detail": "本次未运行",
            "blocks_gate": False,
        }
        review["obligation_coverage"] = {"instances": [instance]}
        assert cells()["D32"] == "是"
        assert "未启用 AI 语义复核" in cells()["E32"]
        instance["blocks_gate"] = True
        payload["use_ai_assist"] = True
        assert cells()["D32"] == "待复核"
        assert "本次未运行" in cells()["E32"]
        review.pop("obligation_coverage")

    oid = "OBL-STRUCT-TOC-ALIGN"
    scoped = {"grp:contents-2": {"decision": "verified_ok", "evidence_reference": "第2页目录逐项核对通过"}}
    review["obligation_review"] = {"items": [{"obligation_id": oid, "scope_decisions": scoped}]}
    review["unfinished_check_groups"] = [
        {"decision_scope": key, "blocks_completion": True, "blocking_obligation_ids": [oid]}
        for key in ("grp:contents-2", "grp:contents-3")
    ]
    assert cells()["D32"] == "待复核"
    scoped["grp:contents-3"] = {"decision": "not_applicable", "note": "本范围人工判为不适用"}
    assert cells()["D32"] == "待复核"
    scoped["grp:contents-3"] = {"decision": "verified_ok", "evidence_reference": "第3页目录逐项核对通过"}
    assert cells()["D32"] == "是"


def test_final_disclosure_distinguishes_comparison_basis_and_certified_blank_cells(tmp_path: Path) -> None:
    import hashlib

    pdf = tmp_path / "declared_zero.pdf"
    _create_sample_pdf(pdf, [
        ["财政拨款“三公”经费支出决算表", "单位：万元"],
        ["七、财政拨款“三公”经费支出决算情况说明",
         "2025年度“三公”经费支出决算数与本年预算数持平。",
         "2025年度“三公”经费支出决算数与2023年度持平。",
         "本单位2025年度无“三公”经费财政拨款支出。"],
    ], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        page = doc[0]
        _draw_sample_table(page, [
            ["合计", "", "因公出国（境）费", "", "公务用车", "", "", "", "", "", "公务接待费", ""],
            ["", "", "", "", "小计", "", "公务用车购置费", "", "公务用车运行维护费", "", "", ""],
            ["预算数", "决算数"] * 6,
            [""] * 12,
        ], column_width=45)
        page.insert_text((30, 254), "说明：本表无数据。", fontname="china-s")
        doc.saveIncr()
    file_hash = hashlib.sha256(pdf.read_bytes()).hexdigest()
    observations = [
        {
            "indicator": field, "budget_stage": "决算", "physical_page": 1,
            "file_hash": file_hash, "presence": "blank", "raw_text": "",
            "table_code": "FIN_07_three_public", "subject_code": "total",
            "basis": "verified_native_grid_blank_with_scoped_convention",
            "convention": {"approved": True},
        }
        for field in ("vehicle_purchase", "vehicle_operation")
    ]
    payload = {
        "status": "done", "review_status": "completed", "report_kind": "final", "fiscal_year": 2025,
        "checksum": file_hash,
        "review_report": {"check_receipts": [
            {"obligation_id": "OBL-SG-YOY", "rule_id": "V33-245", "status": "pass"},
            {"obligation_id": "OBL-SG-TABLE-TEXT", "rule_id": "V33-108", "status": "not_applicable",
             "sub_check_id": "three_public:explicit_empty", "cell_observations": observations},
        ]},
    }

    def cells():
        xlsx, *_ = build_customer_xlsx_bytes("declared-zero", payload, source_pdf_path=pdf)
        return _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]

    checked = cells()
    assert checked["D21"] == "待复核"
    assert "本年预算" in checked["E21"] and "上年决算" in checked["E21"]
    assert checked["D23"] == "是"
    assert "第 1–2 页" in checked["E23"] and "无发生额" in checked["E23"]

    observations[1]["presence"] = "unobserved"
    checked = cells()
    assert checked["D23"] == "待复核"
    assert "运行维护费原表金额格未能确认" in checked["E23"]

    payload["checksum"] = "0" * 64
    checked = cells()
    assert checked["D23"] == "待复核"
    assert "版本的哈希不一致" in checked["E23"]


def test_final_checklist_requires_table_body_and_current_actual_evidence(tmp_path: Path) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [
        ["二、部门决算单位构成", "部门决算包括本级，但不包括所属单位决算。"],
        ["收入决算表", "说明中使用决算数与预算数进行比较。"],
        ["十、预算绩效管理情况", "编报绩效目标的2024年度项目3个，涉及预算金额20.00万元。",
         "十一、其他重要事项的情况说明",
         "（一）机关运行经费支出情况", "上年度无机关运行经费支出。本年度数据尚未核实。",
         "（二）政府采购支出情况", "本年政府采购支出预算为20.00万元，实际执行数据待核。",
         "（三）国有资产占有使用情况说明", "截至2024年12月31日，本单位共有车辆3辆。"],
    ], fontname="china-s")
    payload = {
        "status": "done", "report_kind": "final", "fiscal_year": 2025, "review_status": "completed",
        "review_report": {"check_receipts": [
            {"obligation_id": "OBL-STRUCT-NINE-TABLES", "rule_id": "V33-002", "status": "pass"},
        ]},
    }
    xlsx, *_ = build_customer_xlsx_bytes("current-actual", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert all(cells[f"D{row}"] == "待复核" for row in (8, 11, 28, 29, 30, 31))
    assert "实际表体" in cells["E11"]

    # 早期快照可能留有文字占位，须仍可输出并说明缺少核验回执。
    xlsx, *_ = build_customer_xlsx_bytes(
        "legacy-scalar", {**payload, "review_report": "旧版未记录", "result": {"meta": "旧版未记录"}},
        source_pdf_path=pdf,
    )
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D32"] == "待复核"


@pytest.mark.parametrize(("row", "heading", "lines", "state", "evidence", "exclude"), [
    (8, "二、部门决算单位构成", [
        "从单位构成看，部门决算包括测试局本级决算。",
        "纳入测试局2025年度部门决算编制范围的单位包括：",
        "序号 单位名称 备注", "1 测试局（本级）", "2 测试局执法大队 决算不单列，并入本级。",
    ], "是", "所属单位", ""),
    (8, "二、部门决算单位构成", [
        "本部门无所属单位，2025年度部门决算仅包括本级决算。",
    ], "是", "仅含本级", ""),
    (8, "二、部门决算单位构成", [
        "未纳入测试局2025年度部门决算编制范围的单位包括：",
        "序号 单位名称 备注", "1 测试局（本级）", "2 执法大队",
    ], "待复核", "缺少", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费财政拨款支出决算数比2024年度减少0.13万元，其中：",
        "因公出国（境）费决算减少0万元；公务用车购置及运行维护费支出决算减少0.13万元。",
        "因公出国（境）费减少的主要原因是区外办统筹。",
        "公务用车购置及运行维护费支出减少的主要原因是减少车辆维修支出。",
    ], "是", "减少车辆维修支出", "区外办"),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少0.13万元。",
        "本年“三公”经费支出决算数小于年初预算数的主要原因是压减了车辆支出。",
    ], "待复核", "缺少", "压减了车辆支出"),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少0.13万元。",
        "与2023年度相比，公务用车购置及运行维护费支出决算减少0.13万元。",
        "公务用车购置及运行维护费支出减少的主要原因是减少车辆维修支出。",
    ], "待复核", "缺少", "减少车辆维修支出"),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计1,421.19万元。",
        "与2024年度（1,368.37万元）相比，收入支出总计增加52.82万元，增长3.86%。",
        "主要原因：人员经费调整。",
    ], "是", "1,368.37", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入总计120.00万元，支出总计119.00万元。",
        "与2024年度相比，收入总计减少5.00万元，下降4.00%，支出总计减少1.00万元。",
        "主要原因：预算经费减少。",
    ], "是", "支出总计 119.00万元，较上年决算减少1.00万元", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计120万元。",
        "与2024年度相比，政府采购支出增加20万元。主要原因是购置设备。",
    ], "待复核", "收入支出总计", "购置设备"),
    (8, "二、部门决算单位构成", [
        "2025年度部门决算仅包括本级，本部门无所属单位。",
    ], "是", "仅含本级", "涵盖本级及所属单位"),
    (8, "二、部门决算单位构成", [
        "2024年度部门决算仅包括本级，本部门无所属单位。",
        "2025年度新增一家所属单位，本年度决算汇总范围待核实。",
    ], "待复核", "本年度决算编制范围尚待核实", ""),
    (8, "二、部门决算单位构成", [
        "部门决算包括：测试办公室本级决算。",
        "纳入测试办公室2025年度部门决算编制范围的单位包括：",
        "序号 单位名称 备注", "1 测试办公室",
    ], "是", "只有本级", "涵盖本级及所属单位"),
    (8, "二、部门决算单位构成", [
        "纳入测试办公室2024年度部门决算编制范围的单位包括：",
        "序号 单位名称 备注", "1 测试办公室（本级）", "2 测试局执法大队",
    ], "待复核", "缺少", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。",
        "公务用车购置及运行维护费比2024年度支出决算减少2万元。",
        "公务用车购置及运行维护费减少的主要原因是压减车辆维修费。",
    ], "待复核", "剩余 8 万元变动缺少对应原因", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。",
        "公务用车购置及运行维护费比2024年度支出决算减少12万元；",
        "公务接待费支出决算增加2万元。",
        "公务用车购置及运行维护费减少的主要原因是压减车辆维修费。",
        "公务接待费增加的主要原因是新增考察接待。",
    ], "是", "新增考察接待", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度增加2万元。",
        "主要原因尚待核实。",
    ], "待复核", "原文明示总额变动原因尚待核实", "原因：尚待核实"),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。",
        "主要原因是维修费减少。剩余8万元减支原因尚待核实。",
    ], "待复核", "缺少余下变动的原因", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计120万元。",
        "与2024年度相比，收入支出总计增加20万元。主要原因尚待核实。",
    ], "待复核", "原文明示原因尚待核实", "原因：尚待核实"),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计120万元。",
        "2024年度情况：本单位上年支出120万元。",
        "收入支出总计同比增加20万元。主要原因是续建工程支出。",
    ], "待复核", "本年度与上年决算", "续建工程支出"),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计120万元。2024年度收支总计100万元，",
        "2025年较上年增加20万元，增幅为20%。主要原因：增加项目经费。",
    ], "是", "2024年度收入支出总计 100万元", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计120万元。2024年度政府采购支出100万元，",
        "2025年较上年增加20万元，增幅为20%。主要原因：增加项目经费。",
    ], "待复核", "本年度与上年决算", "增加项目经费"),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入总计为120万元、支出总计为119万元。",
        "与2024年度相比，收入、支出总计各增加20万元。主要原因是增拨项目经费。",
    ], "是", "支出总计 119万元，较上年决算增加20万元", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入总计为120万元、支出总计为119万元。",
        "与2024年度相比，收入总计减少了20万元，降幅为14%；",
        "支出总计减少了20万元。主要原因是减少了项目经费。",
    ], "是", "收入总计 120万元，较上年决算减少20万元", ""),
    (8, "二、部门决算单位构成", [
        "2025年度部门决算仅包括本级。",
        "纳入2025年度部门决算编制范围的单位包括：",
        "1 测试局（本级）", "2 测试局执法大队。",
    ], "待复核", "编制范围清单另列所属单位", ""),
    (8, "二、部门决算单位构成", [
        "本年度纳入部门决算编制范围的单位包括：测试局本级、直属信息中心。",
    ], "是", "本级和所属单位", ""),
    (8, "二、部门决算单位构成", [
        "本年度拟纳入部门决算编制范围的单位包括：测试局本级、直属信息中心。",
    ], "待复核", "缺少", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。",
        "公务用车购置及运行维护费支出决算减少10万元。",
        "公务用车购置及运行维护费支出决算减少2万元。",
        "公务用车购置及运行维护费支出减少的主要原因是降低维修成本。",
    ], "待复核", "互相矛盾的同比变动", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。主要原因是降低维修成本。",
        "因公出国（境）费决算与上年持平；公务用车购置及运行维护费决算减少2万元；",
        "公务接待费决算与上年持平。",
    ], "待复核", "净变动相差 8 万元", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元，增长20%。",
        "主要原因是压减车辆维护费用。",
    ], "待复核", "变动方向不一致", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计120万元。",
        "与2024年度（100万元）相比，收入支出总计增加70万元。主要原因是新增专项支出。",
    ], "待复核", "所列同比增减额不一致", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2024年度收入支出总计100万元。",
        "2025年度收入支出总计120万元，同比增加20万元，增长70%。主要原因是新增专项支出。",
    ], "待复核", "所列同比增减比例不一致", ""),
    (28, "（一）机关运行经费支出情况", [
        "机关运行经费支出70.11万元。",
        "2024年机关运行经费68.38万元，2025年增加1.73万元，小幅增长2.53%。",
        "主要原因是办公设备维修支出增加。",
    ], "是", "增加1.73万元", ""),
    (28, "（一）机关运行经费支出情况", [
        "机关运行经费支出70.11万元。",
        "2024年机关运行经费2,268.38万元，2025年增加1.73万元，小幅增长2.53%。",
        "主要原因是办公设备维修支出增加。",
    ], "待复核", "所列同比增减额不一致", ""),
    (30, "十、预算绩效管理情况", [
        "2025年度无项目预算，故未开展项目绩效管理工作。",
    ], "是", "本年度无纳入预算绩效管理的项目", ""),
    (30, "十、预算绩效管理情况", [
        "2024年度无项目预算，故未开展项目绩效管理工作。2025年情况待核实。",
    ], "待复核", "缺少", ""),
    (8, "二、部门机构设置", [
        "测试局部门决算包括：测试局本级决算。",
        "纳入测试局2025年度部门决算编制范围的单位包括：", "序号 单位名称 备注", "1 测试局（本级）",
    ], "是", "只有本级", ""),
    (8, "二、部门决算单位构成（仅有一个单位的部门，本部分内容为“机", [
        "构设置”）", "纳入2025年度部门决算编制范围的单位包括：", "1 测试局（本级）", "2 测试局执法大队。",
    ], "是", "本级和所属单位", ""),
    (8, "二、部门机构设置", [
        "测试局设3个内设科室，包括办公室、财务科、档案科。",
    ], "待复核", "缺少本级决算与所属单位", ""),
    (21, "七、一般公共预算财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。主要原因是压减车辆维修费用。",
    ], "是", "压减车辆维修费用", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。主要原因是车辆维修费减少2万元。",
    ], "待复核", "剩余 8 万元", ""),
    (21, "七、财政拨款“三公”经费支出决算情况说明", [
        "2025年度“三公”经费支出决算数比2024年度减少10万元。主要原因是车辆维修费减少10万元。",
    ], "是", "车辆维修费减少10万元", ""),
    (27, "第三部分 测试局2025年度决算情", [
        "况说明", "2025年度收入支出总计120万元。与2024年度相比，收入支出总计增加20万元。",
        "主要原因是新增专项支出。", "二、收入决算情况说明", "本年收入合计100万元。",
    ], "是", "收入支出总计 120万元", ""),
    (27, "第三部分 测试局2025年度决算情况说明", [
        "2025年度政府采购支出120万元。与2024年度相比增加20万元。主要原因是购置设备。",
        "二、收入决算情况说明", "本年收入合计100万元。",
    ], "待复核", "缺少本年度收入支出总计", ""),
    (27, "一、收入支出决算总体情况说明", [
        "2025年度收入支出总计120万元，同比增加20万元。主要原因：按实际发生数列支。",
    ], "待复核", "缺少具体变动原因", ""),
    (28, "十一、其他重要事项的情况说明", [
        "测试局2025年度无机关运行经费支出。", "（二）政府采购支出情况", "政府采购支出100万元。",
    ], "是", "全年无机关运行经费支出", ""),
    (28, "十一、其他重要事项的情况说明", [
        "测试局2024年度无机关运行经费支出。", "（二）政府采购支出情况", "政府采购支出100万元。",
    ], "待复核", "缺少本年度", ""),
    (28, "（一）机关运行经费支出情况", [
        "机关运行经费支出70.11万元，比2024年增加1.73万元。主要原因：按实际情况支付。",
    ], "待复核", "缺少具体变动原因", ""),
])
def test_final_checklist_binds_disclosure_evidence_to_the_metric(
    tmp_path: Path, row: int, heading: str, lines: list[str], state: str, evidence: str, exclude: str,
) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [[heading, *lines]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("matched-disclosure", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells[f"D{row}"] == state
    assert evidence in cells[f"E{row}"]
    if exclude:
        assert exclude not in cells[f"E{row}"]


@pytest.mark.parametrize(("reason", "expected", "evidence"), [
    ("按实际情况支付", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("按实际业务开展情况发生", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("根据工作需要", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("据实列支", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("公务车运行维护费减少", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("本年公务车辆维修次数较上年减少", "是", "本年公务车辆维修次数较上年减少"),
    ("按实际报销，本年公务车辆维修次数较上年减少", "是", "本年公务车辆维修次数较上年减少"),
    ("按实际报销。具体而言，本年公务车辆维修次数较上年减少", "是", "本年公务车辆维修次数较上年减少"),
    ("原因尚待核实", "待复核", "原文明示原因尚待核实"),
    ("本年公务车辆维修次数比2021年减少", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("本年公务车辆维修次数比本年预算减少", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("本年因公出访任务较上年减少", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("本年公务车辆维修次数较上年增加", "待复核", "未说明导致该分项变动的具体业务变化"),
    ("本年公务车辆维修费减少1万元", "待复核", "已说明的金额与分项变动相差 1.32 万元"),
    ("本年公务车辆维修费减少1万元，燃油消耗也较上年下降", "是", "燃油消耗也较上年下降"),
    ("本年公务车辆维修费减少2.32万元", "是", "公务车辆维修费减少2.32万元"),
])
@pytest.mark.parametrize("reverse_parts", [False, True])
def test_d21_requires_a_reason_for_each_changed_part_across_pages(
    tmp_path: Path, reason: str, expected: str, evidence: str, reverse_parts: bool,
) -> None:
    # 金额及接待原因取自区卫健委原文。改变比较年度、分项顺序或单一原因，验证证据绑定。
    pdf = tmp_path / "部门决算.pdf"
    changes = [
        "公务用车购置及运行维护费支出决算减少2.32万元",
        "公务接待费支出决算减少0.32万元",
    ]
    if reverse_parts:
        changes.reverse()
    _create_sample_pdf(pdf, [
        ["七、财政拨款“三公”经费支出决算情况说明",
         "2023年度“三公”经费支出决算数比2022年度减少2.64万元，其中：",
         *(line + "；" for line in changes), "因公出国（境）费支出决算与上年度持平。",
         "公务用车购置及运行维护费支出减少的主要原因是"],
        [reason + "。", "公务接待费支出减少的主要原因是贯彻落实过“紧日子”有关要求，严格控制公务接待费支出。"],
    ], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2023, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-paired-dept", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected
    assert evidence in cells["E21"]
    assert "第 1–2 页" in cells["E21"]
    assert "公务用车购置及运行费同比减少2.32万元" in cells["E21"]
    assert "公务接待费同比减少0.32万元，原因：贯彻落实过“紧日子”" in cells["E21"]


@pytest.mark.parametrize(("line", "reason", "expected"), [
    ("因公出国（境）费", "对外交流、考察学习等出访任务较去年有所增加", "是"),
    ("公务接待费", "对外交流、考察学习等出访任务较去年有所增加", "待复核"),
    ("因公出国（境）费", "2024年因公出访任务增加", "待复核"),
    ("公务接待费", "本年新增对口协作考察接待", "是"),
    ("公务用车购置费", "本年新增对口协作考察接待", "待复核"),
    ("公务用车购置费", "本年新购置一部公务车", "是"),
    ("公务用车运行维护费", "本年新购置一部公务车", "待复核"),
    ("公务用车运行维护费", "本年新购置公务车。购车比年初预算减少", "待复核"),
])
def test_d21_binds_activities_to_unit_comparison_and_metric(
    tmp_path: Path, line: str, reason: str, expected: str,
) -> None:
    # 出访措辞取自区政府办。新增购车的措辞取自区疾控中心单位决算。
    pdf = tmp_path / "单位决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "2026年度“三公”经费支出决算数高于本年预算，主要原因是本年接待批次增加。",
        "2026年度“三公”经费支出决算数比2025年度增加5万元。",
        f"{line}支出决算同比增加5万元。",
        f"{line}支出增加的主要原因是",
        reason + "。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2026, "doc_type": "unit_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-paired-unit", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected
    assert f"{line}同比增加5万元" in cells["E21"]
    assert "本年接待批次增加" not in cells["E21"]


@pytest.mark.parametrize(("reception", "expected"), [
    ("本年跨区公务考察接待批次有所增加", "是"),
    ("按实际业务开展情况发生", "待复核"),
])
def test_d21_flat_total_checks_changes_that_cancel_out(
    tmp_path: Path, reception: str, expected: str,
) -> None:
    pdf = tmp_path / "单位决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "2024年度“三公”经费支出决算数与2023年度持平。",
        "公务接待费决算增加2万元；公务用车购置费决算减少2万元。",
        "公务用车购置费减少的主要原因是上年购车而本年未购置。",
        f"公务接待费增加的主要原因是{reception}。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2024, "doc_type": "unit_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-cancelled-total", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected
    assert "公务接待费同比增加2万元" in cells["E21"]
    assert "公务用车购置费同比减少2万元" in cells["E21"]


@pytest.mark.parametrize(("actual", "reason_year", "expected"), [
    ("0.76", 2026, "是"),
    ("0.85", 2026, "待复核"),
    ("0.76", 2025, "待复核"),
])
def test_d21_checks_prior_base_when_reception_is_reported_without_changed_activity(
    tmp_path: Path, actual: str, reason_year: int, expected: str,
) -> None:
    # 区体育局本级只写当年发生接待，且 0.85 万元的决算比上年增加 0.76 万元。
    pdf = tmp_path / "单位决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        f"公务接待费支出决算为{actual}万元。",
        "2026年度“三公”经费支出决算数比2025年度增加0.76万元。",
        "公务接待费支出决算增加0.76万元。",
        f"公务接待费支出增加的主要原因是{reason_year}年有公务接待事务发生。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2026, "doc_type": "unit_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-reception-base", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected
    assert ("上年无此项支出" in cells["E21"]) == (expected == "是")


@pytest.mark.parametrize(("budget", "car_reason", "expected"), [
    ("", "据实列支", "待复核"),
    ("“三公”经费支出决算数低于年初预算，主要原因是控制车辆支出。", "据实列支", "待复核"),
    ("“三公”经费支出决算数低于年初预算，主要原因是控制车辆支出。", "本年车辆维修次数减少", "是"),
])
def test_d21_preserves_explicit_yoy_comparisons_after_a_budget_clause(
    tmp_path: Path, budget: str, car_reason: str, expected: str,
) -> None:
    pdf = tmp_path / "决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "2026年度“三公”经费支出决算数与2025年度持平。",
        budget,
        "公务用车购置及运行维护费支出决算同比减少2万元。",
        f"公务用车购置及运行维护费支出减少的主要原因是{car_reason}。",
        "公务接待费支出决算同比增加2万元。主要原因是新增考察接待。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2026, "doc_type": "unit_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-interleaved", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected
    assert "公务用车购置及运行费同比减少2万元" in cells["E21"]
    assert "公务接待费同比增加2万元" in cells["E21"]
    assert "控制车辆支出" not in cells["E21"]


@pytest.mark.parametrize(("move", "state"), [("2", "待复核"), ("10", "是")])
def test_d21_total_reason_cannot_cover_more_than_its_known_part(
    tmp_path: Path, move: str, state: str,
) -> None:
    pdf = tmp_path / "决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "2025年度“三公”经费支出决算数比2024年度减少10万元。",
        "主要原因是公务接待批次较上年减少。",
        f"公务接待费支出决算同比减少{move}万元。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-total-coverage", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == state
    assert "公务接待批次较上年减少" in cells["E21"]
    assert ("剩余 8 万元" in cells["E21"]) == (state == "待复核")


@pytest.mark.parametrize(("actual", "batches", "state"), [
    ("0.07", "2", "是"),
    ("0.09", "2", "待复核"),
    ("0.07", "0", "待复核"),
])
def test_d21_binds_reception_activity_across_disclosure_subsections(
    tmp_path: Path, actual: str, batches: str, state: str,
) -> None:
    pdf = tmp_path / "决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        f"公务接待费支出决算为{actual}万元。",
        "2025年度“三公”经费支出决算数比2024年度增加0.07万元。",
        "公务接待费支出决算增加0.07万元。主要原因是根据工作需要支出。",
    ], [
        "（二）“三公”经费财政拨款支出决算具体情况说明。",
        f"3、公务接待费支出{actual}万元。其中：",
        f"主要用于公务接待批次{batches}次。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-reception-activity", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == state
    if state == "是":
        assert "第 1–2 页" in cells["E21"]
        assert "公务接待批次2次" in cells["E21"]
        assert "上年无此项支出" in cells["E21"]


@pytest.mark.parametrize(("cause", "expected", "citation"), [
    ("维护费减少", "待复核", "原文未说明"),
    ("按实支付。本年车辆维护次数较上年减少", "是", "维护次数较上年减少"),
    ("本年度未新购入公务用车，维护费用按实际发生数列支", "待复核", "本年未购置已有依据"),
])
def test_d21_vehicle_reason_distinguishes_a_repeat_from_an_activity_or_partial_proof(
    tmp_path: Path, cause: str, expected: str, citation: str,
) -> None:
    pdf = tmp_path / "决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "2025年度“三公”经费支出决算数比2024年度减少2万元。",
        "公务用车购置及运行维护费支出决算减少2万元。",
        "公务用车购置及运行维护费支出减少的主要原因是",
        cause + "。",
    ], [
        "（二）“三公”经费财政拨款支出决算具体情况说明。",
        "2、公务用车购置及运行维护费支出3万元。其中：",
        "公务用车购置支出为0万元。公务用车运行维护支出3万元。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "unit_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-vehicle-specific", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected
    assert citation in cells["E21"]
    if "本年未购置" in citation:
        assert "运行维护费仍缺少具体同比原因" in cells["E21"]
        assert "第 1–2 页" in cells["E21"]


@pytest.mark.parametrize(("total", "reception", "state", "evidence"), [
    ("与2024年度持平", "公务接待费支出决算持平。", "是", "同比持平"),
    ("不2024年度持平", "公务接待费支出决算减少0万元。", "待复核", "三个分项均列示为持平或零变动"),
    ("比2024年度减少0.03万元", "公务接待费支出决算增少0.03万元。", "待复核", "未发生正常公务接待"),
])
def test_d21_preserves_the_original_proof_when_movement_text_is_ambiguous(
    tmp_path: Path, total: str, reception: str, state: str, evidence: str,
) -> None:
    pdf = tmp_path / "决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        f"2025年度“三公”经费支出决算数{total}。",
        "因公出国（境）费支出决算持平；公务用车购置及运行维护费支出决算持平；",
        reception,
        "公务接待费支出减少的主要原因是未发生正常公务接待。",
    ]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("d21-ambiguous-source", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == state
    assert evidence in cells["E21"]
    assert "第 1 页" in cells["E21"]


@pytest.mark.parametrize(("description", "expected"), [
    ("本单位未设立内设机构。", "是"),
    ("本单位内设机构有办公室、业务一科和业务二科。", "是"),
    ("本单位设有三个执业点，分别位于长寿路、武宁路、石泉路。", "是"),
    ("本单位设3个参照公务员法管理的科室，即办公室、财务科和档案科。", "是"),
    ("无。", "是"),
    ("2024年度本单位未设立内设机构。2025年度设置情况待核实。", "待复核"),
])
def test_unit_final_scope_uses_current_organization_description(
    tmp_path: Path, description: str, expected: str,
) -> None:
    pdf = tmp_path / "2025年度决算.pdf"
    _create_sample_pdf(pdf, [["二、机构设置", description]], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "unit_final"}
    xlsx, *_ = build_customer_xlsx_bytes("unit-scope", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D8"] == expected
    if expected == "是":
        assert "第 1 页" in cells["E8"]


@pytest.mark.parametrize("printed_start", [1, 21])
def test_final_continuation_ignores_positioned_page_numbers(tmp_path: Path, printed_start: int) -> None:
    fitz = pytest.importorskip("pymupdf")
    path = tmp_path / "2025年度部门决算.pdf"
    with fitz.open() as doc:
        first = doc.new_page()
        first.insert_text((40, 70), "（一）机关运行经费支出情况", fontname="china-s")
        first.insert_text((40, 97), "机关运行经费支出70.11万元。2024年机关运行经费", fontname="china-s")
        first.insert_text((first.rect.width / 2, first.rect.height - 25), str(printed_start))
        second = doc.new_page()
        # 有的 PDF 文本层先返回页脚，随后才返回页顶的金额。
        second.insert_text((second.rect.width / 2, second.rect.height - 25), str(printed_start + 1))
        second.insert_text((40, 70), "68.38万元，2025年增加1.73万元，小幅增长2.53%。", fontname="china-s")
        second.insert_text((40, 97), "主要原因是办公设备维修支出增加。", fontname="china-s")
        doc.save(path)
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("printed-pages", payload, source_pdf_path=path)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D28"] == "是"
    assert "第 1–2 页" in cells["E28"]
    assert "增加1.73万元" in cells["E28"]


def test_final_checklist_requires_income_rows_under_the_income_heading(tmp_path: Path) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [["收入决算表", "本年支出 12.00 万元"]], fontname="china-s")
    payload = {
        "status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final",
        "review_report": {"check_receipts": [
            {"obligation_id": "OBL-STRUCT-NINE-TABLES", "rule_id": "V33-002", "status": "pass"},
        ]},
    }

    def status() -> str:
        xlsx, *_ = build_customer_xlsx_bytes("income-grid", payload, source_pdf_path=pdf)
        return _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]["D11"]

    assert status() == "待复核"
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["科目编码", "科目名称", "本年支出合计", "基本支出", "项目支出"],
            ["201", "一般公共服务支出", "12.00", "12.00", ""],
        ])
        doc.saveIncr()
    assert status() == "待复核"
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["科目编码", "科目名称", "本年收入合计", "财政拨款收入", "其他收入"],
            ["合计", "", "12.00", "12.00", ""],
            ["201", "一般公共服务支出", "12.00", "12.00", ""],
        ], top=260)
        doc.saveIncr()
    assert status() == "是"
    payload["review_report"]["check_receipts"].clear()
    assert status() == "是"


@pytest.mark.parametrize("conflicting_detail", [False, True])
def test_vehicle_disclosure_cites_where_the_amount_was_read(tmp_path: Path, conflicting_detail: bool) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [
        ["财政拨款“三公”经费支出决算表", "单位：万元"],
        ["七、财政拨款“三公”经费支出决算情况说明",
         "公务用车购置费决算为2.00万元。公务用车运行维护费决算为1.00万元。"],
        ["（二）三公经费财政拨款支出决算具体情况说明",
         "公务用车购置支出为3.00万元。" if conflicting_detail else "用于办理公务等实际支出。"],
    ], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["合计", "", "因公出国（境）费", "", "公务用车", "", "", "", "", "", "公务接待费", ""],
            ["", "", "", "", "小计", "", "公务用车购置费", "", "公务用车运行维护费", "", "", ""],
            ["预算数", "决算数"] * 6,
            ["3.00", "3.00", "", "", "3.00", "3.00", "2.00", "2.00", "1.00", "1.00", "", ""],
        ], column_width=45)
        doc.saveIncr()
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("vehicle-source-location", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    if conflicting_detail:
        assert cells["D23"] == "待复核"
        assert "冲突" in cells["E23"]
    else:
        assert cells["D23"] == "是"
        assert "第 1–2 页" in cells["E23"]


@pytest.mark.parametrize(("reception", "expected"), [
    ("公务接待费支出决算为0.00万元。", "是"),
    ("公务接待费支出决算为3.00万元。", "待复核"),
    ("公务接待的批次及人数尚待核实。", "待复核"),
])
def test_quantity_exemption_requires_support_from_the_same_material(
    tmp_path: Path, reception: str, expected: str,
) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [["七、财政拨款“三公”经费支出决算情况说明", reception]], fontname="china-s")
    payload = {
        "status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final",
        "review_report": {"check_receipts": [{
            "obligation_id": "OBL-SG-COUNTS", "rule_id": "V33-SG-COMPLETION",
            "sub_check_id": "quantity:reception", "status": "not_applicable",
        }]},
    }
    xlsx, *_ = build_customer_xlsx_bytes("quantity-applicability-proof", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D26"] == expected
    if expected == "是":
        assert "第 1 页" in cells["E26"] and "公务接待费支出决算为0.00万元" in cells["E26"]
    else:
        assert "接待批次、接待人数" in cells["E26"]


@pytest.mark.parametrize(("statement", "expected"), [
    ("主要用于公务接待，共13批次、176人次，其中接待外宾0人次。", "是"),
    ("主要用于公务接待，共13批次，接待人数尚待核实。", "待复核"),
])
def test_final_quantity_receipt_requires_both_fields_and_reports_actual_counts(
    tmp_path: Path, statement: str, expected: str,
) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [["七、财政拨款“三公”经费支出决算情况说明", statement]], fontname="china-s")
    payload = {
        "status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final",
        "review_report": {"check_receipts": [{
            "obligation_id": "OBL-SG-COUNTS", "rule_id": "V33-SG-COMPLETION",
            "sub_check_id": "quantity:reception", "status": "pass",
        }]},
    }
    xlsx, *_ = build_customer_xlsx_bytes("reception-source-proof", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D26"] == expected
    if expected == "是":
        assert "第 1 页" in cells["E26"] and "13批次、176人次" in cells["E26"]
    else:
        assert "接待人数" in cells["E26"]


@pytest.mark.parametrize(("disclosure", "expected"), [
    ("主要用于购买公务用车一辆。", "是"),
    ("主要用于购置公务车一辆。", "是"),
    ("主要用于购置大通皮卡1辆。", "是"),
    ("主要用于2025年新购置公车一台。", "是"),
    ("主要用于更新购置一部公务车。", "是"),
    ("主要用于更新公务用车4辆。", "是"),
    ("计划购买公务用车一辆。", "待复核"),
    ("计划更新购置一部公务车。", "待复核"),
])
def test_final_vehicle_quantity_reads_actual_purchase_wording(tmp_path: Path, disclosure: str, expected: str) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "公务用车购置支出为11.18万元。", disclosure, "本年度公务用车保有量为4辆。",
    ]], fontname="china-s")
    payload = {
        "status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final",
        "review_report": {"check_receipts": [
            {"obligation_id": "OBL-SG-COUNTS", "rule_id": "V33-SG-COMPLETION",
             "sub_check_id": f"quantity:{field}", "status": "pass"}
            for field in ("vehicle_purchase", "vehicle_stock")
        ]},
    }
    xlsx, *_ = build_customer_xlsx_bytes("vehicle-count-proof", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D25"] == expected
    if expected == "是":
        assert "第 1 页" in cells["E25"] and disclosure.rstrip("。") in cells["E25"] and "4辆" in cells["E25"]


@pytest.mark.parametrize(("issue_refs", "formula", "expected"), [
    ([], "公务用车购置费决算数=11.18 > 0 且说明未披露 公务用车购置数量", "是"),
    (["prior-confirmed-finding"], "公务用车购置费决算数=11.18 > 0 且说明未披露 公务用车购置数量", "待复核"),
    ([], "本年购置数量与车辆交付清单不一致", "待复核"),
])
def test_final_vehicle_quantity_source_can_resolve_a_specific_machine_omission(
    tmp_path: Path, issue_refs: list[str], formula: str, expected: str,
) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "公务用车购置支出为11.18万元。主要用于更新购置一部公务车。公务用车保有量为4辆。",
    ]], fontname="china-s")
    payload = {
        "status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final",
        "review_report": {"check_receipts": [{
            "obligation_id": "OBL-SG-COUNTS", "rule_id": "V33-SG-COMPLETION", "sub_check_id": "quantity:vehicle_purchase",
            "status": "fail", "issue_refs": issue_refs, "formula": formula,
        }]},
    }
    xlsx, *_ = build_customer_xlsx_bytes("vehicle-count-missing-receipt", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D25"] == expected
    if expected == "是":
        assert "第 1 页" in cells["E25"] and "购置一部公务车" in cells["E25"] and "4辆" in cells["E25"]


@pytest.mark.parametrize(("actual", "expected"), [("0.00", "是"), ("", "待复核"), ("2.00", "待复核")])
def test_three_public_no_activity_needs_original_total_and_subitems(
    tmp_path: Path, actual: str, expected: str,
) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [
        ["财政拨款“三公”经费支出决算表", "单位：万元"],
        ["七、财政拨款“三公”经费支出决算情况说明", "2025年度无财政拨款“三公”经费支出。"],
    ], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["合计", "", "因公出国（境）费", "", "公务用车购置及运行费", "", "", "", "", "", "公务接待费", ""],
            ["", "", "", "", "小计", "", "公务用车购置费", "", "公务用车运行维护费", "", "", ""],
            ["预算数", "决算数"] * 6,
            ["", "0.00", "", "0.00", "", "0.00", "", "0.00", "", "0.00", "", actual],
        ], column_width=45)
        doc.saveIncr()
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("zero-three-public", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D22"] == expected
    assert cells["D21"] == "待复核" and "上年决算" in cells["E21"]
    if expected == "是":
        assert "第 1–2 页" in cells["E22"]
        assert "公务接待费列为零" in cells["E22"]
    else:
        assert "公务接待费" in cells["E22"]


@pytest.mark.parametrize("budget_amount", ["--", "21.00"])
def test_final_three_public_dashes_prove_table_presence_only(tmp_path: Path, budget_amount: str) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [
        ["财政拨款“三公”经费支出决算表", "单位：万元"],
        ["七、财政拨款“三公”经费支出决算情况说明", "2025年度无财政拨款“三公”经费支出。"],
    ], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["合计", "", "因公出国（境）费", "", "公务用车购置及运行费", "", "", "", "", "", "公务接待费", ""],
            ["", "", "", "", "小计", "", "公务用车购置费", "", "公务用车运行维护费", "", "", ""],
            ["预算数", "决算数"] * 6,
            [budget_amount, "--"] * 6,
        ], column_width=45)
        doc.saveIncr()
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("dashed-three-public-table", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D20"] == "是" and "第 1 页" in cells["E20"]
    assert cells["D22"] == "待复核" and "公务接待费" in cells["E22"]
    assert cells["D23"] == "待复核"
    assert cells["D24"] == cells["D26"] == "是"
    assert "第 2 页" in cells["E24"] and "正文明确本年无三公经费支出" in cells["E24"]
    assert "第 2 页" in cells["E26"] and "正文明确本年无三公经费支出" in cells["E26"]


@pytest.mark.parametrize(("actual_amount", "expected"), [("18.00", "是"), ("", "待复核")])
def test_final_appropriation_table_requires_amount_in_an_actual_column(
    tmp_path: Path, actual_amount: str, expected: str,
) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [["财政拨款收入支出决算总表"]], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["收入决算数", "", "支出决算数", "", "", "", ""],
            ["项目", "决算数", "项目", "合计", "一般公共预算财政拨款", "政府性基金预算财政拨款", "国有资本经营预算财政拨款"],
            ["一般公共预算财政拨款", actual_amount, "205", actual_amount, actual_amount, "", ""],
        ], column_width=63)
        doc.saveIncr()
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("appropriation-columns", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D13"] == expected


def test_final_sections_use_row_evidence_despite_incomplete_overall_structure(tmp_path: Path) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [
        ["一、主要职能", "测试部门主要职能包括：校际体育竞赛交流。",
         "二、部门决算单位构成（仅有一个单位的部门，本部分内容",
         "为“机构设置”）",
         "本年度部门决算仅包括本级。"],
    ], fontname="china-s")
    payload = {
        "status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final",
        "review_report": {"check_receipts": [{
            "obligation_id": "OBL-STRUCT-SECTIONS", "rule_id": "CMM-023", "status": "insufficient_data",
            "title": "报告结构与章节模板齐全",
        }]},
    }
    xlsx, *_ = build_customer_xlsx_bytes("per-row-structure", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D6"] == cells["D8"] == "是"
    assert "仅含本级" in cells["E8"]
    assert cells["D32"] == "待复核"


def test_final_classes_accept_full_codes_below_hierarchical_column_labels(tmp_path: Path) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    _create_sample_pdf(pdf, [["一般公共预算财政拨款支出决算表"]], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["功能分类科目编码", "", "", "科目名称", "本年支出合计", "基本支出", "项目支出"],
            ["类", "款", "项", "", "", "", ""],
            ["201", "", "", "一般公共服务支出", "20.00", "20.00", ""],
            ["20101", "", "", "人大事务", "20.00", "20.00", ""],
            ["2010101", "", "", "行政运行", "20.00", "20.00", ""],
        ])
        doc.saveIncr()
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("full-hierarchy-code", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D14"] == cells["D15"] == "是"
    assert "2010101 行政运行" in cells["E15"]


@pytest.mark.parametrize(("heading", "expected"), [
    ("2025年度一般公共预算财政拨款基本支出决算表", "是"),
    ("2024年度一般公共预算财政拨款基本支出决算表", "待复核"),
])
def test_final_table_with_an_annual_heading_must_match_the_report_year(
    tmp_path: Path, heading: str, expected: str,
) -> None:
    pdf = tmp_path / "2025年度部门决算.pdf"
    # 本年表名可以出现在同页较靠前的位置。下方表体属于它自己的标题。
    _create_sample_pdf(pdf, [["一般公共预算财政拨款基本支出决算表", heading]], fontname="china-s")
    fitz = pytest.importorskip("pymupdf")
    with fitz.open(pdf) as doc:
        _draw_sample_table(doc[0], [
            ["经济分类科目编码", "科目名称", "决算数"],
            ["301", "工资福利支出", "20.00"],
            ["30101", "基本工资", "20.00"],
        ])
        doc.saveIncr()
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes("annual-table-title", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D16"] == cells["D17"] == expected


def test_current_final_download_rejects_a_pdf_from_another_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)
    job_id = "current-final-source-test"
    folder = tmp_path / job_id
    folder.mkdir()
    original = folder / "original.pdf"
    _create_sample_pdf(original, [["2025年度部门决算"]], fontname="china-s")
    checksum = hashlib.sha256(original.read_bytes()).hexdigest()
    _create_sample_pdf(folder / "wrong.pdf", [["2024年度部门决算"]], fontname="china-s")
    payload = {
        "job_id": job_id, "status": "done", "report_kind": "final", "fiscal_year": 2025,
        "filename": "2025年度部门决算.pdf", "review_status": "completed", "checksum": checksum,
        "saved_path": f"{job_id}/wrong.pdf",
    }
    status_file = folder / "status.json"
    status_file.write_text(json.dumps(payload), encoding="utf-8")
    client = TestClient(app)
    for format_name in ("pdf", "xlsx", "clean_pdf", "zip", "bundle"):
        response = client.get("/api/reports/download", params={"job_id": job_id, "format": format_name})
        assert response.status_code == 409, response.text
        assert "checksum mismatch" in response.json()["detail"]
    batch = client.post("/api/reports/download-batch", json={"job_ids": [job_id]})
    assert batch.json()["detail"]["failed"][0]["status_code"] == 409

    # 同一快照明确指向另一份可用的同哈希原件时，下载可以恢复。
    payload["result"] = {"saved_path": f"{job_id}/original.pdf"}
    status_file.write_text(json.dumps(payload), encoding="utf-8")
    response = client.get("/api/reports/download", params={"job_id": job_id, "format": "zip"})
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert sorted(Path(name).suffix for name in archive.namelist()) == [".pdf", ".xlsx"]


def test_scoped_counts_review_does_not_promote_other_quantity_rows() -> None:
    from src.engine.check_obligations import get_obligation

    oid = "OBL-SG-COUNTS"
    # 使用不含业务含义的 scope hash，具体范围由同版位置快照提供。
    scopes = {
        "grp:1da6": {
            "decision": "verified_ok",
            "note": "第8页公务接待2批、6人次。",
            "evidence_reference": "第8页公务接待2批、6人次。",
        },
        "grp:2db7": {"decision": "verified_ok", "evidence_reference": "第9页购置车辆4辆"},
    }
    review = {
        "check_receipts": [
            {"obligation_id": oid, "rule_id": "V33-SG-COMPLETION", "sub_check_id": "quantity:reception",
             "status": "insufficient_data"},
            {"obligation_id": oid, "rule_id": "V33-SG-COMPLETION", "sub_check_id": "quantity:vehicle_stock",
             "status": "insufficient_data"},
        ],
        "obligation_review": {"items": [{
            "obligation_id": oid, "title": get_obligation(oid).title, "scope_decisions": scopes,
        }]},
        "unfinished_check_groups": [
            {"decision_scope": key, "blocks_completion": True, "blocking_obligation_ids": [oid],
             "page": page, "title": get_obligation(oid).title, "subject": subject}
            for key, page, subject in [
                ("grp:1da6", 8, "公务接待批次及人数"),
                ("grp:2db7", 9, "公务用车购置数量"),
            ]
        ],
    }
    payload = {"status": "done", "review_status": "completed", "report_kind": "final", "review_report": review}

    def cells():
        xlsx = build_customer_xlsx_bytes("scoped-counts", payload)[0]
        return _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]

    actual = cells()
    assert actual["D24"] == actual["D25"] == "待复核"
    assert actual["D26"] == "是" and "公务接待2批" in actual["E26"]
    assert "公务接待2批" not in actual["E24"] and "公务接待2批" not in actual["E25"]

    # 核实接待允许解决对应回执，出国和车辆仍可由各自证据达标。
    review["check_receipts"][1]["status"] = "pass"
    review["check_receipts"].append({
        "obligation_id": oid, "rule_id": "V33-SG-COMPLETION", "sub_check_id": "quantity:overseas", "status": "pass",
    })
    actual = cells()
    assert actual["D24"] == actual["D25"] == actual["D26"] == "是"
    assert "第9页购置车辆4辆" in actual["E25"]


@pytest.mark.parametrize(("family", "row", "subject", "partial", "complete", "named_partial", "other_field"), [
    ("reception", 26, "公务接待批次及人数", "公务接待2批", "公务接待2批、6人次",
     "公务接待批次已核实，人数尚未核实", "reception_people"),
    ("overseas", 24, "因公出国团组数及人数", "因公出国1团", "因公出国1团、3人次",
     "因公出国团组数已核实，人数尚未核实", "overseas_people"),
    ("vehicle_purchase", 25, "公务用车购置数量及保有量", "公务用车购置4辆", "公务用车购置4辆、保有量41辆",
     "购置数量已核实，保有量尚未核实", "vehicle_stock"),
])
def test_checklist_requires_both_quantity_fields(family, row, subject, partial, complete, named_partial, other_field) -> None:
    oid = "OBL-SG-COUNTS"
    decision = {"decision": "verified_ok", "note": f"第8页核实{partial}。"}
    group = {
        "decision_scope": "grp:fa921", "blocks_completion": True, "blocking_obligation_ids": [oid],
        "subject": subject,
    }
    receipt = {"obligation_id": oid, "rule_id": "V33-SG-COMPLETION", "sub_check_id": f"quantity:{family}"}
    review = {
        "obligation_review": {"items": [{"obligation_id": oid, "scope_decisions": {"grp:fa921": decision}}]},
        "unfinished_check_groups": [group],
        "check_receipts": [{**receipt, "status": "insufficient_data"}],
    }
    payload = {"status": "done", "review_status": "completed", "report_kind": "final", "review_report": review}

    def cells():
        data, *_ = build_customer_xlsx_bytes("counts-pair", payload)
        return _read_xlsx_sheets(data)["sheets"]["公开情况检查表"]["cells"]

    # 原件引文中可能有两个字段，人工结论只核实一项时不得复制引文作为另一项的结论。
    decision["evidence_reference"] = f"第8页{complete}。"
    assert cells()[f"D{row}"] == "待复核"
    decision["note"] = named_partial
    assert cells()[f"D{row}"] == "待复核"
    pending_labels = {"reception": "公务接待人数", "overseas": "因公出国人数", "vehicle_purchase": "车辆保有量"}
    decision["note"] = f"第8页核实{partial}，尚未核实{pending_labels[family]}。"
    assert cells()[f"D{row}"] == "待复核"
    # 人工明确保留的待核结论优先于矛盾的自动通过回执。
    review["check_receipts"].append({**receipt, "sub_check_id": f"quantity:{other_field}", "status": "pass"})
    assert cells()[f"D{row}"] == "待复核"
    review["check_receipts"].pop()
    decision["note"] = f"{subject}尚未核实。"
    assert cells()[f"D{row}"] == "待复核"
    decision["note"] = f"第8页核实{partial}。"
    review["check_receipts"][0]["status"] = "fail"
    assert cells()[f"D{row}"] == "待复核"
    decision["note"] = f"第8页核实{complete}。"
    assert cells()[f"D{row}"] == "是"

    decision["note"] = f"第8页核实{partial}。"
    review["check_receipts"][0]["status"] = "insufficient_data"
    review["check_receipts"].append({**receipt, "sub_check_id": f"quantity:{other_field}", "status": "pass"})
    assert cells()[f"D{row}"] == "是"

    # 旧快照可把待核结论写在证据栏，备注或通过回执不能覆盖这段证据。
    pending_evidence = f"尚未核实{pending_labels[family]}"
    decision["evidence_reference"] = f"第8页{partial}，{pending_evidence}。"
    for note in ("", f"第8页核实{partial}。", f"第8页核实{complete}。"):
        decision["note"] = note
        actual = cells()
        assert actual[f"D{row}"] == "待复核"
        assert pending_evidence in actual[f"E{row}"]
    decision["evidence_reference"] = f"第8页{partial}，{pending_labels[family]}待人工复核。"
    actual = cells()
    assert actual[f"D{row}"] == "待复核"
    assert f"{pending_labels[family]}待人工复核" in actual[f"E{row}"]
    decision["evidence_reference"] = f"第8页{complete}。尚未核实。"
    actual = cells()
    assert actual[f"D{row}"] == "待复核"
    assert "尚未核实" in actual[f"E{row}"]
    decision["evidence_reference"] = f"第8页{complete}。"
    assert cells()[f"D{row}"] == "是"

    for field in ("note", "evidence_reference"):
        for pending in ("无法核实", "未能确认", "难以查证", "不详", "核实不了", "待查", "无法独立验证",
                        "待进一步核对", "无从核实", "尚未经人工查证", "仍需核实", "尚未统计", "须另行核对"):
            decision[field] = f"第8页{partial}，{pending_labels[family]}{pending}。"
            actual = cells()
            assert actual[f"D{row}"] == "待复核"
            assert pending_labels[family] + pending in actual[f"E{row}"]
        decision[field] = f"第8页{complete}。"
    assert cells()[f"D{row}"] == "是"

    decision["evidence_reference"] = ""
    decision["note"] = f"原无法核实{pending_labels[family]}，补件后已确认{complete}。"
    actual = cells()
    assert actual[f"D{row}"] == "是"
    assert "补件后已确认" in actual[f"E{row}"]
    assert "无法核实" not in actual[f"E{row}"]
    decision["evidence_reference"] = f"{pending_labels[family]}待查。"
    assert cells()[f"D{row}"] == "待复核"
    decision["evidence_reference"] = ""
    decision["note"] = f"{complete}。原因尚未披露。"
    actual = cells()
    assert actual[f"D{row}"] == "是"
    assert "尚未披露" not in actual[f"E{row}"]

    decision["note"] = f"{complete}。{pending_labels[family]}无需进一步核对。"
    assert cells()[f"D{row}"] == "是"

    # 历史快照中未按原文分组的局部补核同样不能提升整行。
    review["obligation_review"]["items"] = [{"obligation_id": oid, "decision": "verified_ok", "note": partial}]
    review["unfinished_check_groups"] = []
    review["check_receipts"] = []
    assert cells()[f"D{row}"] == "待复核"


@pytest.mark.parametrize(("note", "citation", "expected", "evidence"), [
    ("公务接待核实为2批6人。", "第8页三公经费说明。", "是", "公务接待核实为2批6人"),
    ("核实公务接待2批6人。", "第8页三公经费说明。", "是", "核实公务接待2批6人"),
    ("公务接待费已核实。", "公务接待2批6人。", "待复核", "待人工复核"),
    ("第8页。", "本次仅核实公务接待费金额。", "待复核", "待人工复核"),
    ("本次仅核实公务接待费金额，公务接待批次及人数见附表。", "", "待复核", "待人工复核"),
    ("已核实。", "公务接待费0.20万元，共接待2批6人。", "是", "2批6人"),
    ("公务接待费已核实，数量另行核实。", "公务接待2批6人。", "待复核", "数量另行核实"),
    ("公务接待2批6人，人数无需重新核对。", "", "是", "2批6人"),
    ("公务接待2批6人，人数无须另行复核。", "", "是", "2批6人"),
    ("已核实。", "第8页三公经费说明。", "是", "已核实"),
    ("已核实公务接待2批，接待人数暂无台账记录可核对。", "公务接待2批6人。", "待复核", "暂无台账"),
    ("已核实公务接待2批6人。", "公务接待人数暂缺佐证。", "待复核", "暂缺佐证"),
    ("公务接待批次已核实，人数须在台账补齐后核实。", "公务接待2批6人。", "待复核", "台账补齐"),
    ("公务接待批次已核实，接待人数见原件。", "", "待复核", "待人工复核"),
    ("原接待人数暂缺佐证，补充资料后确认公务接待2批6人。", "", "是", "补充资料后确认"),
])
def test_reception_decision_matches_exported_evidence(note, citation, expected, evidence) -> None:
    oid = "OBL-SG-COUNTS"
    scope = "grp:reception"
    decision = {"decision": "verified_ok", "note": note, "evidence_reference": citation}
    review = {
        "obligation_review": {"items": [{"obligation_id": oid, "scope_decisions": {scope: decision}}]},
        "unfinished_check_groups": [{
            "decision_scope": scope, "blocks_completion": True, "blocking_obligation_ids": [oid],
            "subject": "公务接待批次及人数",
        }],
        "check_receipts": [{"obligation_id": oid, "rule_id": "V33-SG-COMPLETION",
                            "sub_check_id": "quantity:reception", "status": "insufficient_data"}],
    }
    payload = {"status": "done", "review_status": "completed", "report_kind": "final", "review_report": review}
    xlsx, *_ = build_customer_xlsx_bytes("reception-evidence", payload)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D26"] == expected
    assert evidence in cells["E26"]


@pytest.mark.parametrize(("note", "expected"), [
    ("本部门无公务用车购置费。", "待复核"),
    ("本部门无公务用车运行费。", "待复核"),
    ("本部门无车辆保有量数据。", "待复核"),
    ("本部门共有车辆10辆。", "待复核"),
    ("本部门无公务用车。", "不适用"),
    ("车辆保有量为0辆。", "不适用"),
    ("本部门共有车辆0辆。", "不适用"),
    ("本单位现有公务车辆零辆。", "不适用"),
    ("本部门共有车辆0辆；同一时点资产台账记载本部门共有车辆3辆。", "待复核"),
])
def test_checklist_requires_explicit_zero_stock_for_vehicle_exemption(note: str, expected: str) -> None:
    oid = "OBL-SG-COUNTS"
    payload = {
        "status": "done", "review_status": "completed", "report_kind": "final",
        "review_report": {"obligation_review": {"items": [{
            "obligation_id": oid,
            "scope_decisions": {
                "quantity:vehicle_purchase": {"decision": "not_applicable", "note": "购置费为0。"},
                "quantity:vehicle_stock": {"decision": "not_applicable", "note": note},
            },
        }]}},
    }
    xlsx, *_ = build_customer_xlsx_bytes("vehicle-stock", payload)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D25"] == expected


@pytest.mark.parametrize(("kind", "table_rule", "table_obligation"), [
    ("final", "V33-002", "OBL-STRUCT-NINE-TABLES"),
    ("budget", "BUD-001", "OBL-STRUCT-BUDGET-TABLES"),
])
def test_empty_statement_cannot_mark_required_tables_present(
    tmp_path: Path, kind: str, table_rule: str, table_obligation: str,
) -> None:
    import pymupdf
    from src.engine.checklist_final_rules import CMM026_EmptyNoteOnDataTable
    from src.engine.rules_v33 import build_document

    pdf_path = tmp_path / "notes_without_tables.pdf"
    _create_sample_pdf(pdf_path, [
        ["公开材料"], ["无政府性基金支出。", "无国有资本经营预算。", "本单位无三公经费。"],
    ], fontname="china-s")
    with pymupdf.open(pdf_path) as original:
        doc = build_document(str(pdf_path), [page.get_text() for page in original], [[], []], pdf_path.stat().st_size)
    assert CMM026_EmptyNoteOnDataTable().apply(doc) == []

    empty_note_receipt = {
        "obligation_id": "OBL-STRUCT-EMPTY-STATEMENT", "rule_id": "CMM-026",
        "title": "空表说明检查", "status": "pass",
    }
    payload = {
        "status": "done", "review_status": "completed", "report_kind": kind,
        "review_report": {"check_receipts": [empty_note_receipt]},
    }
    xlsx, *_ = build_customer_xlsx_bytes("without-tables", payload, source_pdf_path=pdf_path)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    for row in (18, 19, 20):
        assert cells[f"D{row}"] == "待复核"
        assert "空表说明检查" in cells[f"E{row}"]
        assert "已列示" not in cells[f"E{row}"]
        assert "第 2 页" not in cells[f"E{row}"]

    payload["review_report"]["check_receipts"].append({
        "obligation_id": table_obligation, "rule_id": table_rule, "status": "pass",
    })
    xlsx, *_ = build_customer_xlsx_bytes("confirmed-tables", payload)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    for row in (18, 19, 20):
        assert cells[f"D{row}"] == ("待复核" if kind == "final" else "是")
        assert "空表说明检查" in cells[f"E{row}"]


def test_amount_search_allows_prose_punctuation_while_blocking_numeric_substrings(tmp_path: Path) -> None:
    """[P2-1] 紧邻中文/英文逗号、句点分隔的合法独立金额须正常框选，1210.25/1,210.25/1，210.25/210.250 仍被拒。"""
    fitz = pytest.importorskip("pymupdf")
    from src.services.customer_report_export import (
        _filter_rects_by_numeric_boundaries,
        _search_page_bbox,
    )

    pdf_path = tmp_path / "punctuation_numeric_boundary.pdf"
    doc = fitz.open()
    try:
        p1 = doc.new_page()
        p1.insert_text(
            (72, 100),
            "办公费1210.25万元，差旅费1,210.25万元，会议费1，210.25万元。",
            fontsize=11,
            fontname="china-s",
        )
        p2 = doc.new_page()
        p2.insert_text((72, 100), "其中，210.25万元用于办公。", fontsize=11, fontname="china-s")
        p3 = doc.new_page()
        p3.insert_text((72, 100), "办公费210.25，占50%。", fontsize=11, fontname="china-s")
        p4 = doc.new_page()
        p4.insert_text((72, 100), "合计210.25. 相关支出210.250万元。", fontsize=11, fontname="china-s")
        p5 = doc.new_page()
        p5.insert_text((72, 100), "差旅费1210.25万元，其中，210.25万元。", fontsize=11, fontname="china-s")
        doc.save(str(pdf_path))
    finally:
        doc.close()

    doc = fitz.open(str(pdf_path))
    try:
        assert _search_page_bbox(doc[0], "210.25") is None
        assert _filter_rects_by_numeric_boundaries(doc[0], doc[0].search_for("210.25"), "210.25") == []

        rect_p2 = _search_page_bbox(doc[1], "210.25")
        assert rect_p2 is not None

        rect_p3 = _search_page_bbox(doc[2], "210.25")
        assert rect_p3 is not None

        rect_p4 = _search_page_bbox(doc[3], "210.25")
        assert rect_p4 is not None
        assert len(_filter_rects_by_numeric_boundaries(doc[3], doc[3].search_for("210.25"), "210.25")) == 1

        rect_p5 = _search_page_bbox(doc[4], "210.25")
        assert rect_p5 is not None
        # p5 上同时存在 1210.25 与其中，210.25，只保留后者
        assert len(_filter_rects_by_numeric_boundaries(doc[4], doc[4].search_for("210.25"), "210.25")) == 1
        assert rect_p5.x0 > 180
    finally:
        doc.close()


def test_published_at_timezone_aware_converts_to_shanghai_date_before_timeliness(tmp_path: Path) -> None:
    """[P2-4] 带 Z/+HH:MM 的跨日时间戳须折算为北京时间自然日，纯日期与无时区时间保持字面日期。"""
    import datetime as dt
    import json
    from src.services.customer_report_export import _parse_iso_date, resolve_export_context

    assert _parse_iso_date("2026-08-13T16:00:00Z") == dt.date(2026, 8, 14)
    assert _parse_iso_date("2026-08-13T08:00:00Z") == dt.date(2026, 8, 13)
    assert _parse_iso_date("2026-08-13") == dt.date(2026, 8, 13)
    assert _parse_iso_date("2026-08-13 23:30:00") == dt.date(2026, 8, 13)
    assert _parse_iso_date(dt.datetime(2026, 8, 13, 16, 0, tzinfo=dt.timezone.utc)) == dt.date(2026, 8, 14)

    cal_path = tmp_path / "calendar.json"
    cal_path.write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "year": 2025,
                        "kind": "决算",
                        "level": "部门",
                        "deadline": "2026-08-13",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    payload = {
        "job_id": "job-tz-cross-day",
        "filename": "上海市普陀区示例局2025年度部门决算.pdf",
        "organization_name": "上海市普陀区示例局",
        "fiscal_year": 2025,
        "report_kind": "final",
        "doc_type": "dept_final",
    }
    ctx_ontime = resolve_export_context(
        "job-tz-cross-day",
        payload,
        published_at="2026-08-13T08:00:00Z",
        calendar_path=cal_path,
    )
    assert ctx_ontime.published_at == "2026年8月13日"
    assert ctx_ontime.timeliness_status == "是"

    ctx_late = resolve_export_context(
        "job-tz-cross-day",
        payload,
        published_at="2026-08-13T16:00:00Z",
        calendar_path=cal_path,
    )
    assert ctx_late.published_at == "2026年8月14日"
    assert ctx_late.timeliness_status == "否"


def test_amount_search_respects_spaces_and_fullwidth_signs(tmp_path: Path) -> None:
    import pymupdf
    from src.services.customer_report_export import _search_page_bbox

    pdf_path = tmp_path / "signed_and_separated.pdf"
    _create_sample_pdf(
        pdf_path,
        [["200.00 210.25"], ["－210.25万元"], ["－210.25万元", "独立金额210.25万元"]],
        fontname="china-s",
    )
    with pymupdf.open(pdf_path) as pdf:
        assert _search_page_bbox(pdf[0], "210.25") == pdf[0].search_for("210.25")[0]
        assert len(pdf[1].search_for("210.25")) == 1
        assert _search_page_bbox(pdf[1], "210.25") is None
        assert _search_page_bbox(pdf[1], "－210.25") is not None
        assert _search_page_bbox(pdf[2], "210.25") == pdf[2].search_for("210.25")[1]


@pytest.mark.parametrize("repeated_share_on_continuation", [False, True])
def test_cross_page_share_evidence_draws_red_boxes_on_both_original_pages(
    tmp_path: Path, repeated_share_on_continuation: bool,
) -> None:
    from dataclasses import asdict
    import pymupdf
    from src.engine.checklist_content_rules import CMM020_ShareSum
    from src.engine.rules_v33 import build_document

    pdf_path = tmp_path / "cross_page_share.pdf"
    continuation = ["项目支出30.00万元，占30.00%。"]
    if repeated_share_on_continuation:
        continuation.append("另一统计口径为12.35万元，占30.00%。")
    _create_sample_pdf(pdf_path, [
        ["上海市普陀区示例局2025年度部门决算"],
        ["支出主要用于以下方面：基本支出60.00万元，占60.00%；"],
        continuation,
    ], fontname="china-s")
    with pymupdf.open(pdf_path) as source:
        doc = build_document(str(pdf_path), [page.get_text() for page in source], [[], [], []], pdf_path.stat().st_size)
    doc.report_kind = "final"
    issue, = CMM020_ShareSum().apply(doc)
    assert issue.location["pages"] == [2, 3]
    refs = issue.location["table_refs"]
    assert "30.00万元" in refs[1]["span"]
    assert "占30.00%" in refs[1]["span"]

    finding = {**asdict(issue), "id": "share-sum", "rule_id": issue.rule, "title": issue.message}
    payload = {
        "filename": pdf_path.name, "report_kind": "final", "status": "done", "review_status": "completed",
        "human_decisions": {"share-sum": {"status": "confirmed"}},
        "result": {"rule_findings": [finding]},
        "review_report": {"issues": [finding], "tips": [], "manual_review": []},
    }
    xlsx, _, _, cards = build_customer_xlsx_bytes("cross-page-share", payload, source_pdf_path=pdf_path)
    assert len(cards) == 1
    assert cards[0]["pages"] == [2, 3]
    assert len(_read_xlsx_sheets(xlsx)["media_files"]) == 2

    pdf_bytes, pdf_filename = build_customer_clean_pdf_bytes("cross-page-share", payload, source_pdf_path=pdf_path)
    assert pdf_filename.endswith("_红框定位.pdf")
    (tmp_path / pdf_filename).write_bytes(pdf_bytes)
    (tmp_path / "cross_page_share_report.xlsx").write_bytes(xlsx)

    def check_boxes(exported_pdf):
        with pymupdf.open(stream=exported_pdf, filetype="pdf") as exported:
            assert exported.page_count == 4
            for page_number, amount in [(2, "60.00%"), (3, "30.00%")]:
                page = exported[page_number]  # 正好加了一页导览，导出索引与原件页码相同。
                red_boxes = [
                    drawing["rect"] for drawing in page.get_drawings()
                    if drawing.get("color") and drawing["color"][0] > 0.7 and drawing["color"][1] < 0.25
                    and drawing.get("fill_opacity") == pytest.approx(0.10)
                ]
                assert len(red_boxes) == 1
                match, *other_matches = page.search_for(amount)
                assert match.intersects(red_boxes[0])
                assert all(not other.intersects(red_boxes[0]) for other in other_matches)

    check_boxes(pdf_bytes)
    # 已归档的报告含旧引文时也可直接重导并定位，无须重跑历史分析。
    finding["location"]["table_refs"][1]["span"] = "0万元，占30.00%。"
    legacy_pdf, _ = build_customer_clean_pdf_bytes("cross-page-share", payload, source_pdf_path=pdf_path)
    check_boxes(legacy_pdf)

    if repeated_share_on_continuation:
        # 若旧记录只保留了两个位置都出现的短语，继续保留页码但不任意画框。
        finding["location"]["table_refs"][1]["span"] = "占30.00%"
        ambiguous_pdf, _ = build_customer_clean_pdf_bytes("cross-page-share", payload, source_pdf_path=pdf_path)
        with pymupdf.open(stream=ambiguous_pdf, filetype="pdf") as exported:
            assert not any(d.get("fill_opacity") == pytest.approx(0.10) for d in exported[3].get_drawings())


@pytest.mark.parametrize(("rotation", "full_bleed"), [(0, False), (90, False), (0, True)])
def test_locator_pdf_labels_stay_off_original_ink(tmp_path: Path, rotation: int, full_bleed: bool) -> None:
    import pymupdf

    pdf_path = tmp_path / "dense_evidence.pdf"
    with pymupdf.open() as original:
        page = original.new_page(width=390, height=330)
        if full_bleed:
            page.draw_rect(page.rect, color=None, fill=(0.9, 0.9, 0.9))
        # 原版会将第一个编号放到下一项数字上。
        page.insert_text((66, 110), "69.35%", fontsize=14)
        page.insert_text((120, 110), "9.34%", fontsize=14)
        boxes = [tuple(page.search_for(value)[0]) for value in ("69.35%", "9.34%")]
        page.set_rotation(rotation)
        original.save(pdf_path)

    findings = [
        {"id": str(index), "rule_id": "CMM-020", "title": f"占比核对 {index}", "severity": "medium",
         "page_number": 1, "bbox": bbox}
        for index, bbox in enumerate(boxes)
    ]
    payload = {
        "report_kind": "final", "status": "done", "review_status": "completed",
        "review_report": {"issues": findings},
        "human_decisions": {item["id"]: {"status": "confirmed"} for item in findings},
    }
    pdf_bytes, _ = build_customer_clean_pdf_bytes("dense-evidence", payload, source_pdf_path=pdf_path)
    with pymupdf.open(pdf_path) as original, pymupdf.open(stream=pdf_bytes) as output:
        page = output[1]
        assert page.rect == original[0].rect
        assert page.rotation == rotation
        red = [
            item for item in page.get_drawings()
            if item.get("color") and item["color"] == pytest.approx((0.82, 0.14, 0.14))
        ]
        frames = [item["rect"] for item in red if item.get("fill_opacity") == pytest.approx(0.10)]
        assert len(frames) == 2
        assert all(any(rect.contains(pymupdf.Rect(bbox)) for rect in frames) for bbox in boxes)
        badges = [item["rect"] for item in red if item.get("fill_opacity") == pytest.approx(1.0)]
        assert len(badges) == (0 if full_bleed else 2)
        for rect in badges:
            pix = original[0].get_pixmap(colorspace=pymupdf.csGRAY, clip=rect * page.rotation_matrix)
            assert pix.width > 0 and pix.height > 0 and set(pix.samples) == {255}
            assert not any(rect.intersects(frame) for frame in frames)
        assert any(link["page"] == 0 for link in page.get_links())


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_xlsx_embedded_screenshot_keeps_amount_on_rotated_source(tmp_path: Path, rotation: int) -> None:
    import pymupdf

    source_path = tmp_path / "rotated-source.pdf"
    with pymupdf.open() as source:
        page = source.new_page(width=612, height=792)
        page.insert_text((430, 130), "210.25", fontsize=14)
        page.set_rotation(rotation)
        source.save(source_path)
    finding = {
        "id": "amount", "rule_id": "CMM-010", "title": "金额核对", "severity": "medium",
        "page_number": 1, "evidence": [{"page": 1, "quote": "210.25"}],
    }
    payload = {
        "report_kind": "final", "status": "done", "review_status": "completed",
        "review_report": {"issues": [finding]},
        "human_decisions": {"amount": {"status": "confirmed"}},
    }
    data, *_ = build_customer_xlsx_bytes("rotated", payload, source_pdf_path=source_path)
    with zipfile.ZipFile(io.BytesIO(data)) as workbook:
        name, = [n for n in workbook.namelist() if n.startswith("xl/media/") and n.endswith(".png")]
        image = pymupdf.Pixmap(workbook.read(name))
    assert image.n == 3
    rgb = list(zip(*[iter(image.samples)] * image.n, strict=True))
    # 页面唯一深色正文是目标金额，红框边缘则有独立的饱和红像素。
    assert sum(max(pixel) < 90 for pixel in rgb) > 60
    assert sum(r > g + 60 and r > b + 60 and g < 140 for r, g, b in rgb) > 60


@pytest.mark.parametrize(("rule_id", "body", "expected_amounts"), [
    (
        "CMM-020",
        [
            ["支出主要用于以下方面：", "机关事业单位基本养老保险缴费支出60.00万元，占60.00%；"],
            ["项目支出15.00万元，占15.00%；", "办公支出5.00万元，占5.00%；"],
            ["其他支出10.00万元，占10.00%。", "不在本列表的支出2.00万元，占2.00%。"],
        ],
        [("占60.00%",), ("占15.00%", "占5.00%"), ("占10.00%",)],
    ),
    (
        "CMM-024",
        [
            ["本年支出合计", "100.00万元，其中：", "基本支出60.00万元，"],
            ["项目支出20.00万元，", "上缴上级支出10.00万元。", "其他支出5.00万元。"],
            ["本年支出合计", "100.00万元，其中：基本支出60.00万元，项目支出40.00万元。"],
        ],
        [("100.00万元", "60.00万元"), ("20.00万元", "10.00万元")],
    ),
    (
        "CMM-024",
        [
            ["本年支出合计100.00万元，其中：", "基本支出60.00万元，"],
            ["项目支出20.00万元，", "上缴上级支出10.00", "万元。"],
            ["本年支出合计100.00万元，其中：基本支出60.00万元，项目支出40.00", "万元。"],
        ],
        [("100.00万元", "60.00万元"), ("20.00万元", "10.00")],
    ),
    (
        "CMM-024",
        [
            ["本年支出合计100.00万元，其中：", "基本支出60.00万元，项目支出30.00"],
            ["万元。", "第3页"],
            ["本年支出合计100.00万元，其中：", "基本支出60.00万元，项目支出40.00"],
            ["万元。", "第5页"],
        ],
        [("100.00万元", "60.00万元", "30.00"), ("万元。",)],
    ),
    (
        "CMM-024",
        [
            ["本年支出合计100.00万元，其中：", "基本支出60.00万元，项目支出30."],
            ["00万元。", "第3页"],
        ],
        [("100.00万元", "60.00万元", "30."), ("00万元。",)],
    ),
    (
        "CMM-024",
        [["本年支出合计100.00万元，其中：基本支出60.00万元，", "项目支出30.00万元。"]],
        [("本年支出合计100.00万元",)],
    ),
    (
        "CMM-024",
        [
            ["本年收入合计100.00万元，其中：", "财政拨款收入60.00万元，事业收入30.00"],
            ["万元", "本年收入合计80.00万元，其中：", "经营收入50.00万元，其他收入30.00万元。"],
        ],
        [("100.00万元", "60.00万元", "30.00"), ("万元",)],
    ),
    (
        "CMM-024",
        [
            ["本年支出合计100."],
            ["01万元，其中：", "基本支出60.00万元，", "项目支出30.00万元。", "旁证105.00万元。"],
        ],
        [("100.",), ("01万元", "60.00万元", "30.00万元")],
    ),
    (
        "CMM-024",
        [
            ["本年支出合计1，"],
            ["000.01万元，其中：", "基本支出60.00万元，项目支出30．"],
            ["00万元。"],
        ],
        [("1，",), ("000.01万元", "60.00万元", "30．"), ("00万元。",)],
    ),
], ids=["share", "composition", "composition-unit-on-last-line", "repeating-unit-next-page", "decimal-next-page",
        "single-page-total", "cross-page-before-independent-composition", "split-total-on-next-page",
        "split-fullwidth-punctuation"])
def test_cross_page_pdf_marks_every_operand_within_the_list(tmp_path: Path, rule_id, body, expected_amounts) -> None:
    from hashlib import sha256
    import pymupdf
    from src.engine.checklist_content_rules import CMM020_ShareSum, CMM024_CompositionSum
    from src.engine.rules_v33 import build_document
    from src.schemas.review_report import build_review_report
    from src.services.engine_rule_runner import EngineRuleRunner
    from src.services.rule_source_binding import bind_rule_sources

    pdf_path = tmp_path / "cross-page-multiple-operands.pdf"
    _create_sample_pdf(pdf_path, [["2025年度部门决算"], *body], fontname="china-s")
    with pymupdf.open(pdf_path) as source:
        doc = build_document(
            str(pdf_path), [page.get_text() for page in source], [[] for _ in source], pdf_path.stat().st_size,
        )
    doc.report_kind = "final"
    rule = (CMM020_ShareSum if rule_id == "CMM-020" else CMM024_CompositionSum)()
    issue, = rule.apply(doc)
    assert issue.location.get("share_total", issue.location.get("actual")) == "90.00"
    finding = EngineRuleRunner()._issue_to_finding(issue, document=doc).model_dump(mode="json")
    assert len(finding["evidence"]) == sum(map(len, expected_amounts))
    result = {"rule_findings": [finding]}
    bind_rule_sources(result, page_texts=doc.page_texts, source_file_hash=sha256(pdf_path.read_bytes()).hexdigest())
    payload = {
        "filename": "2025年度部门决算.pdf", "report_kind": "final", "status": "done", "review_status": "completed",
        "human_decisions": {finding["id"]: {"status": "confirmed"}},
        "result": result,
    }
    payload["review_report"] = build_review_report(payload)
    xlsx, _, _, cards = build_customer_xlsx_bytes("cross-page-list-operands", payload, source_pdf_path=pdf_path)
    (tmp_path / "customer-annotation.xlsx").write_bytes(xlsx)
    parsed_xlsx = _read_xlsx_sheets(xlsx)
    assert len(cards) == 1
    assert len(parsed_xlsx["media_files"]) == len(expected_amounts)
    for page_number in range(2, len(expected_amounts) + 2):
        assert f"第 {page_number} 页" in "\n".join(parsed_xlsx["shared_strings"])

    pdf_bytes, _ = build_customer_clean_pdf_bytes("cross-page-share-operands", payload, source_pdf_path=pdf_path)
    (tmp_path / "customer-annotation.pdf").write_bytes(pdf_bytes)
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as exported:
        assert exported.page_count == len(body) + 2
        for page_number, amounts in enumerate(expected_amounts, start=2):
            page = exported[page_number]
            boxes = [d["rect"] for d in page.get_drawings() if d.get("fill_opacity") == pytest.approx(0.10)]
            assert len(boxes) == len(amounts)
            for amount in amounts:
                hit, *other_hits = page.search_for(amount)
                if amount == "万元":
                    assert other_hits and not any(box.intersects(other) for other in other_hits for box in boxes)
                else:
                    assert not other_hits
                assert any(box.contains(hit) for box in boxes)
        for page in list(exported)[len(expected_amounts) + 2:]:
            assert not [d for d in page.get_drawings() if d.get("fill_opacity") == pytest.approx(0.10)]


@pytest.mark.parametrize("ambiguous_quote", [False, True])
def test_wrapped_quote_highlights_only_the_anchored_operand(tmp_path: Path, ambiguous_quote: bool) -> None:
    import pymupdf
    from src.services.customer_report_export import _collect_item_anchors

    path = tmp_path / "line-context.pdf"
    _create_sample_pdf(path, [["万元，占2.33%。", "其他对照数字15万元，占2.33%。"]], fontname="china-s")
    ref = {"page": 1, "role": "跨页构成项", "anchor_text": "万元，", "anchor_offset": 0,
           "span": "万元，占2.33%。" if ambiguous_quote else "万元，占2.33%。\n其他对"}
    finding = {"rule_id": "CMM-024", "location": {"table_refs": [ref]},
               "evidence": [{"page": 1, "role": ref["role"], "quote": ref["span"]}]}
    with pymupdf.open(path) as pdf:
        anchors = _collect_item_anchors(pdf, finding)
        if ambiguous_quote:
            assert anchors == []
        else:
            anchor, = anchors
            source, decoy = pdf[0].search_for("万元，")
            assert anchor["rect"].contains(source)
            assert not anchor["rect"].intersects(decoy)
            assert not anchor["rect"].intersects(pdf[0].search_for("其他对照")[0])


def test_historical_share_quote_keeps_its_own_line_when_ratio_repeats(tmp_path: Path) -> None:
    import pymupdf
    from src.services.customer_report_export import _collect_item_anchors

    path = tmp_path / "legacy-share.pdf"
    _create_sample_pdf(path, [["项目支出11.00万元，占30.00%；", "另一段25.00万元，占30.00%。"]], fontname="china-s")
    ref = {"page": 1, "role": "跨页占比项", "span": "万元，占30.00%；\n另一段"}
    finding = {"rule_id": "CMM-020", "location": {"table_refs": [ref]}}
    with pymupdf.open(path) as pdf:
        anchor, = _collect_item_anchors(pdf, finding)
        source, decoy = pdf[0].search_for("占30.00%")
        assert anchor["rect"].contains(source)
        assert not anchor["rect"].intersects(decoy)


@pytest.mark.parametrize("selected_in_legacy_payload", [False, True])
def test_customer_export_does_not_pair_url_with_date_from_another_source(
    tmp_path: Path, selected_in_legacy_payload: bool,
) -> None:
    calendar = tmp_path / "calendar.json"
    disclosure_calendar.upsert(
        disclosure_calendar.CalendarEntry(year=2025, kind="决算", level="部门", deadline="2026-08-13"),
        path=calendar,
    )
    payload = {
        "filename": "2025年度部门决算.pdf", "report_kind": "final", "status": "done", "review_status": "completed",
        "source_url": "https://example.org/old.pdf", "published_at": "2026-08-10",
    }
    selected_url = "https://example.org/current.pdf"
    kwargs = {"source_url": selected_url}
    if selected_in_legacy_payload:
        from api.routes.reports import _extract_frozen_payload_source

        payload["review_report"] = {"obligation_review": {"is_historical": True, "source_url": selected_url}}
        kwargs = _extract_frozen_payload_source(payload)
    xlsx, *_ = build_customer_xlsx_bytes("publication-pair", payload, calendar_path=calendar, **kwargs)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert selected_url in cells["A3"]
    assert "2026年8月10日" not in cells["A2"]
    assert cells["D33"] == ""


def test_customer_export_loads_without_iana_timezone_data(monkeypatch: pytest.MonkeyPatch) -> None:
    import datetime as dt
    import runpy
    import zoneinfo
    from src.services import customer_report_export

    def missing_zone(_key):
        raise zoneinfo.ZoneInfoNotFoundError("Asia/Shanghai")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", missing_zone)
    module = runpy.run_path(customer_report_export.__file__)
    parse_date = module["_parse_iso_date"]
    assert parse_date("2026-08-13T16:00:00Z") == dt.date(2026, 8, 14)
    assert parse_date("2026-08-13") == dt.date(2026, 8, 13)
    assert parse_date(None) is None


def test_historical_export_source_does_not_leak_current_slot_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """[P1-3] 导出历史文档版本或 historical 会话时，不得回落到槽位当前版本的 material_sources。"""
    import asyncio
    from api import material_access
    from api.routes import reports as reports_route

    source_queries: list[tuple] = []

    class _FakeConn:
        async def fetch(self, sql: str, *args: object):
            assert "JOIN material_sources" in sql
            assert "s.current_document_version_id = v.id" in sql
            source_queries.append(args)
            if args[1:] != ("slot-1", 20, "rev-current"):
                return []
            return [{
                "source_kind": "official_site",
                "source_url": "https://www.shpt.gov.cn/v2-current.pdf",
                "published_at": "2026-08-20T08:00:00Z",
                "status": "active",
            }]

    async def _fake_with_conn(fn):
        return await fn(_FakeConn())

    monkeypatch.setattr(material_access, "with_connection", _fake_with_conn)

    # 1) 显式 is_historical 且无冻结官网网址的历史手工版本 -> 必须保持为空，不得继承 v2 网址
    hist_manual_payload = {
        "job_id": "job-v1-manual",
        "structured_ingest": {"material_slot": {"slot_id": "slot-1"}, "document_version_id": 10},
        "review_report": {"obligation_review": {"is_historical": True}},
    }
    res_hist = asyncio.run(reports_route._load_export_material_source("job-v1-manual", hist_manual_payload))
    assert res_hist == {"source_url": None, "published_at": None}
    assert source_queries == []

    # 2) 未传 is_historical，但 document_version_id (10) != slot.current_document_version_id (20) -> 仍只用自身冻结快照
    hist_ver_payload = {
        "job_id": "job-v1-ver",
        "source_url": "https://www.shpt.gov.cn/v1-frozen.pdf",
        "published_at": "2026-08-12T04:00:00Z",
        "structured_ingest": {"material_slot": {"slot_id": "slot-1"}, "document_version_id": 10},
    }
    res_ver = asyncio.run(reports_route._load_export_material_source("job-v1-ver", hist_ver_payload))
    assert res_ver == {
        "source_url": "https://www.shpt.gov.cn/v1-frozen.pdf",
        "published_at": "2026-08-12T04:00:00Z",
    }
    assert source_queries == [("job-v1-ver", "slot-1", 10, None)]

    # 3) 当前版本 (document_version_id == 20 且 revision 一致) -> 正常从槽位 material_sources 读取当前记录
    cur_payload = {
        "job_id": "job-v2-cur",
        "analysis_revision": "rev-current",
        "structured_ingest": {"material_slot": {"slot_id": "slot-1"}, "document_version_id": 20},
    }
    res_cur = asyncio.run(reports_route._load_export_material_source("job-v2-cur", cur_payload))
    assert res_cur == {
        "source_url": "https://www.shpt.gov.cn/v2-current.pdf",
        "published_at": "2026-08-20T08:00:00Z",
    }
    assert source_queries[-1] == ("job-v2-cur", "slot-1", 20, "rev-current")


def _write_upload_job(
    upload_root: Path,
    job_id: str,
    *,
    org_id: str,
    org_name: str,
    fiscal_year: int,
    doc_type: str,
    filename: str,
    pages_lines: List[List[str]],
    table_page_rows: list[list[str]] | None = None,
    checksum_override: str | None = None,
) -> Path:
    fitz = pytest.importorskip("pymupdf")
    job_dir = upload_root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = job_dir / filename
    doc = fitz.open()
    try:
        for idx, lines in enumerate(pages_lines):
            page = doc.new_page(width=960, height=720)
            y = 50
            for line in lines:
                page.insert_text((32, y), line, fontsize=11, fontname="china-s")
                y += 22
            if table_page_rows is not None and idx == 1:
                page.insert_text((32, y + 8), "财政拨款“三公”经费支出决算表", fontsize=11, fontname="china-s")
                page.insert_text((32, y + 26), "单位：万元", fontsize=10, fontname="china-s")
                _draw_sample_table(page, table_page_rows, top=y + 38, column_width=70)
        doc.save(pdf_path)
    finally:
        doc.close()
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    meta = {
        "job_id": job_id,
        "checksum": checksum_override or sha,
        "organization_id": org_id,
        "organization_name": org_name,
        "fiscal_year": str(fiscal_year),
        "doc_type": doc_type,
        "report_year": fiscal_year,
        "report_kind": "final",
        "filename": filename,
    }
    (job_dir / "job_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return pdf_path


def _three_public_table_grid(
    total: str, overseas: str, vehicle: str, purchase: str, operation: str, reception: str,
) -> list[list[str]]:
    return [
        ["财政拨款“三公”经费", "", "", "", "", "", "", "", "", "", "", ""],
        ["合计", "", "因公出国(境)费", "", "公务用车购置及运行维护费", "", "", "", "", "", "公务接待费", ""],
        ["", "", "", "", "小计", "", "公务用车购置费", "", "公务用车运行维护费", "", "", ""],
        ["预算数", "决算数"] * 6,
        ["0.00", total, "0.00", overseas, "0.00", vehicle, "0.00", purchase, "0.00", operation, "0.00", reception],
    ]


@pytest.mark.parametrize(("code", "expected", "lines", "must_contain"), [
    (
        "P01", "待复核",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加27万元。",
            "公务用车购置及运行维护费支出决算同比增加27万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年新购置1辆公务用车。",
            "（二）“三公”经费财政拨款支出决算具体情况说明。",
            "2、公务用车购置及运行维护费支出52万元，其中：",
            "公务用车购置支出为18万元。公务用车运行维护支出34万元。",
            "上年公务用车购置支出为0万元。上年公务用车运行维护支出25万元。",
        ],
        ("运行维护费", "缺少具体同比原因"),
    ),
    (
        "P02", "是",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加27万元。",
            "公务用车购置及运行维护费支出决算同比增加27万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年新购置1辆公务用车，",
            "本年公务车辆维修次数也较上年增加。",
            "（二）“三公”经费财政拨款支出决算具体情况说明。",
            "2、公务用车购置及运行维护费支出52万元，其中：",
            "公务用车购置支出为18万元。公务用车运行维护支出34万元。",
            "上年公务用车购置支出为0万元。上年公务用车运行维护支出25万元。",
        ],
        ("新购置1辆公务用车", "维修次数也较上年增加"),
    ),
    (
        "P03", "是",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加18万元。",
            "公务用车购置及运行维护费支出决算同比增加18万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年新购置1辆公务用车。",
            "（二）“三公”经费财政拨款支出决算具体情况说明。",
            "2、公务用车购置及运行维护费支出43万元，其中：",
            "公务用车购置支出为18万元。公务用车运行维护支出25万元。",
            "上年公务用车购置支出为0万元。上年公务用车运行维护支出25万元。",
        ],
        ("购置费变动原因", "运行维护费同比无变动"),
    ),
    (
        "P04", "待复核",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度减少2万元。",
            "公务用车购置及运行维护费支出决算同比减少2万元。",
            "公务用车购置及运行维护费支出减少的主要原因是本年未购置公务用车。",
            "（二）“三公”经费财政拨款支出决算具体情况说明。",
            "2、公务用车购置及运行维护费支出6万元，其中：",
            "公务用车购置支出为0万元。公务用车运行维护支出6万元。",
            "上年公务用车购置支出为5万元。上年公务用车运行维护支出3万元。",
        ],
        ("本年未购置已有依据", "运行维护费仍缺少具体同比原因"),
    ),
    (
        "P05", "是",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度减少5万元。",
            "公务用车购置及运行维护费支出决算同比减少5万元。",
            "公务用车购置及运行维护费支出减少的主要原因是本年未购置公务用车。",
            "（二）“三公”经费财政拨款支出决算具体情况说明。",
            "2、公务用车购置及运行维护费支出3万元，其中：",
            "公务用车购置支出为0万元。公务用车运行维护支出3万元。",
            "上年公务用车购置支出为5万元。上年公务用车运行维护支出3万元。",
        ],
        ("本年未购置已有依据", "运行维护费同比无变动"),
    ),
    (
        "P06", "待复核",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加2万元。",
            "公务用车购置及运行维护费支出决算同比增加2万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年计划购置1辆公务用车，实际购置0辆。",
            "（二）“三公”经费财政拨款支出决算具体情况说明。",
            "2、公务用车购置及运行维护费支出4万元，其中：",
            "公务用车购置支出为0万元。公务用车运行维护支出4万元。",
        ],
        ("未说明导致变动的具体业务变化",),
    ),
    (
        "P07", "是",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加2万元。",
            "公务用车购置及运行维护费支出决算同比增加2万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年实际购置1辆公务用车。",
            "（二）“三公”经费财政拨款支出决算具体情况说明。",
            "2、公务用车购置及运行维护费支出4万元，其中：",
            "公务用车购置支出为2万元。公务用车运行维护支出2万元。",
            "上年公务用车购置支出为0万元。上年公务用车运行维护支出2万元。",
        ],
        ("实际购置1辆公务用车", "运行维护费同比无变动"),
    ),
    (
        "P08", "待复核",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加2万元。",
            "公务用车购置及运行维护费支出决算同比增加2万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年讨论是否增加车辆维修次数，维修次数仍与上年相同。",
        ],
        ("未说明导致该分项变动的具体业务变化",),
    ),
    (
        "P09", "是",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加2万元。",
            "公务用车购置及运行维护费支出决算同比增加2万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年车辆维修次数较上年增加。",
        ],
        ("本年车辆维修次数较上年增加",),
    ),
    (
        "P10", "是",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加2万元。",
            "公务用车购置及运行维护费支出决算同比增加2万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年车辆维修次数由上年的2次增至8次。",
        ],
        ("由上年的2次增至8次",),
    ),
    (
        "P11", "待复核",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加2万元。",
            "公务用车购置及运行维护费支出决算同比增加2万元。",
            "公务用车购置及运行维护费支出增加的主要原因是本年车辆维修次数没有增加，费用增支原因尚待核实。",
        ],
        ("原文明示原因尚待核实或补充",),
    ),
    (
        "P12", "待复核",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度增加2万元。",
            "公务用车购置及运行维护费支出决算同比增加2万元。",
            "公务用车购置及运行维护费支出增加的主要原因是明年计划增加车辆维修次数。",
        ],
        ("未说明导致该分项变动的具体业务变化",),
    ),
    (
        "P13", "是",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度持平。",
            "公务用车购置及运行维护费支出决算同比持平。",
            "公务接待费支出决算同比持平。",
        ],
        ("同比持平",),
    ),
    (
        "P14", "待复核",
        [
            "七、财政拨款“三公”经费支出决算情况说明",
            "2025年度“三公”经费财政拨款支出决算数比2024年度减少2万元。",
            "公务用车购置及运行维护费支出决算同比减少2万元。",
            "公务用车购置及运行维护费支出减少的主要原因是按照实际业务开展情况支付。",
        ],
        ("未说明导致该分项变动的具体业务变化",),
    ),
])
def test_d21_independent_14_controls(
    tmp_path: Path, code: str, expected: str, lines: list[str], must_contain: tuple[str, ...],
) -> None:
    pdf = tmp_path / f"{code}.pdf"
    _create_sample_pdf(pdf, [lines], fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "dept_final"}
    xlsx, *_ = build_customer_xlsx_bytes(f"probe-{code}", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected
    for snippet in must_contain:
        assert snippet in cells["E21"]


@pytest.mark.parametrize(("doc_type", "year", "delta_word", "reason", "cross_page", "reason_first", "expected"), [
    ("unit_final", 2025, "增加2万元", "本年计划购置1辆公务用车，实际购置0辆", False, False, "待复核"),
    ("dept_final", 2026, "增加2万元", "本年实际购置1辆公务用车", True, False, "是"),
    ("unit_final", 2026, "增加2万元", "车辆维修次数由2025年的2次增至8次", False, False, "是"),
    ("dept_final", 2025, "减少2万元", "车辆维修次数由上年的8次降至2次", True, False, "是"),
    ("unit_final", 2025, "增加2万元", "车辆维修次数由上年的8次降至2次", False, False, "待复核"),
    ("dept_final", 2025, "增加2万元", "车辆维修次数由上年的2次降至8次", False, False, "待复核"),
    ("unit_final", 2025, "增加2万元", "拟增加车辆维修次数", False, True, "待复核"),
    ("dept_final", 2026, "减少2万元", "按实际需要据实列支", False, False, "待复核"),
    ("unit_final", 2025, "减少2万元", "严格执行相关规定合理安排支出", False, False, "待复核"),
    ("dept_final", 2026, "增加2万元", "根据工作实际安排使用", False, False, "待复核"),
])
def test_d21_paired_semantic_variations_and_vague_rewrites(
    tmp_path: Path,
    doc_type: str,
    year: int,
    delta_word: str,
    reason: str,
    cross_page: bool,
    reason_first: bool,
    expected: str,
) -> None:
    pdf = tmp_path / "paired.pdf"
    lead = "七、财政拨款“三公”经费支出决算情况说明"
    budget = f"{year}年度“三公”经费支出决算低于年初预算，主要原因是本年车辆维修次数减少。"
    yoy = f"{year}年度“三公”经费财政拨款支出决算数比{year - 1}年度{delta_word}。"
    veh = f"公务用车购置及运行维护费支出决算同比{delta_word}。"
    why = f"公务用车购置及运行维护费支出{delta_word[:2]}的主要原因是{reason}。"
    if reason_first:
        body_lines = [lead, budget, why, yoy, veh]
    elif cross_page:
        body_lines = [lead, budget, yoy, veh]
    else:
        body_lines = [lead, budget, yoy, veh, why]
    pages = [body_lines, [why]] if cross_page else [body_lines]
    _create_sample_pdf(pdf, pages, fontname="china-s")
    payload = {"status": "done", "report_kind": "final", "fiscal_year": year, "doc_type": doc_type}
    xlsx, *_ = build_customer_xlsx_bytes("d21-var", payload, source_pdf_path=pdf)
    cells = _read_xlsx_sheets(xlsx)["sheets"]["公开情况检查表"]["cells"]
    assert cells["D21"] == expected


def test_d21_cross_year_vehicle_components_and_prior_lookup(tmp_path: Path) -> None:
    from src.services.final_prior_year import clear_prior_source_cache, find_prior_final_source

    clear_prior_source_cache()
    upload_root = tmp_path / "uploads"

    # 1. 上年表购置栏空白而正文写明 0 万元；本年购置与运维均变动，缺运维原因 -> 待复核
    _write_upload_job(
        upload_root, "job-2024-a",
        org_id="org-a", org_name="测试单位甲", fiscal_year=2024,
        doc_type="unit_final", filename="测试单位甲2024年度单位决算.pdf",
        pages_lines=[
            ["测试单位甲2024年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "（一）“三公”经费财政拨款支出决算总体情况说明。",
                "2024年度“三公”经费支出决算5.00万元。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "1、因公出国（境）费支出0.00万元。",
                "2、公务用车购置及运行维护费支出5.00万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出5.00万元。",
                "3、公务接待费支出0.00万元。",
            ],
        ],
        table_page_rows=_three_public_table_grid("5.00", "", "5.00", "", "5.00", ""),
    )
    pdf_2025_a = _write_upload_job(
        upload_root, "job-2025-a",
        org_id="org-a", org_name="测试单位甲", fiscal_year=2025,
        doc_type="unit_final", filename="测试单位甲2025年度单位决算.pdf",
        pages_lines=[
            ["测试单位甲2025年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "（一）“三公”经费财政拨款支出决算总体情况说明。",
                "2025年度“三公”经费财政拨款支出决算数比2024年度增加20.00万元。",
                "公务用车购置及运行维护费支出决算增加20.00万元。",
                "主要原因是2025年新购置1辆公务用车。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出25.00万元。其中：",
                "公务用车购置支出为18.00万元。公务用车运行维护支出7.00万元。",
            ],
        ],
        table_page_rows=_three_public_table_grid("25.00", "0.00", "25.00", "18.00", "7.00", "0.00"),
    )
    payload_a = {
        "job_id": "job-2025-a", "status": "done", "report_kind": "final",
        "fiscal_year": 2025, "doc_type": "unit_final",
        "organization_id": "org-a", "organization_name": "测试单位甲",
    }
    xlsx_a, *_ = build_customer_xlsx_bytes("job-2025-a", payload_a, source_pdf_path=pdf_2025_a)
    cells_a = _read_xlsx_sheets(xlsx_a)["sheets"]["公开情况检查表"]["cells"]
    assert cells_a["D21"] == "待复核"
    assert "0.00→18.00 万元" in cells_a["E21"]
    assert "5.00→7.00 万元" in cells_a["E21"]
    assert "运行维护费仍缺少具体同比原因" in cells_a["E21"]

    # 2. 净额持平但分项反向变动（购置 -10、运维 +10）：若只有购置原因 -> 待复核；两项皆备 -> 是
    _write_upload_job(
        upload_root, "job-2024-flat",
        org_id="org-flat", org_name="测试单位乙", fiscal_year=2024,
        doc_type="dept_final", filename="测试单位乙2024年度部门决算.pdf",
        pages_lines=[
            ["测试单位乙2024年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "1、因公出国（境）费支出0.00万元。",
                "2、公务用车购置及运行维护费支出15.00万元。其中：公务用车购置支出为10.00万元。",
                "公务用车运行维护支出5.00万元。",
                "3、公务接待费支出0.00万元。",
            ],
        ],
    )
    pdf_flat_miss = _write_upload_job(
        upload_root, "job-2025-flat-miss",
        org_id="org-flat", org_name="测试单位乙", fiscal_year=2025,
        doc_type="dept_final", filename="测试单位乙2025年度部门决算.pdf",
        pages_lines=[
            ["测试单位乙2025年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数与2024年度持平。",
                "公务用车购置及运行维护费支出决算持平。主要原因是本年未购置公务用车。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出15.00万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出15.00万元。",
            ],
        ],
    )
    payload_flat = {
        "job_id": "job-2025-flat-miss", "status": "done", "report_kind": "final",
        "fiscal_year": 2025, "doc_type": "dept_final",
        "organization_id": "org-flat", "organization_name": "测试单位乙",
    }
    xlsx_fm, *_ = build_customer_xlsx_bytes("job-2025-flat-miss", payload_flat, source_pdf_path=pdf_flat_miss)
    cells_fm = _read_xlsx_sheets(xlsx_fm)["sheets"]["公开情况检查表"]["cells"]
    assert cells_fm["D21"] == "待复核"
    assert "运行维护费增加 10.00 万元" in cells_fm["E21"]

    pdf_flat_ok = _write_upload_job(
        upload_root, "job-2025-flat-ok",
        org_id="org-flat", org_name="测试单位乙", fiscal_year=2025,
        doc_type="dept_final", filename="测试单位乙2025年度部门决算.pdf",
        pages_lines=[
            ["测试单位乙2025年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数与2024年度持平。",
                "公务用车购置及运行维护费支出决算持平。主要原因是本年未购置公务用车，且车辆维修次数较上年增加。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出15.00万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出15.00万元。",
            ],
        ],
    )
    payload_flat_ok = {**payload_flat, "job_id": "job-2025-flat-ok"}
    xlsx_fo, *_ = build_customer_xlsx_bytes("job-2025-flat-ok", payload_flat_ok, source_pdf_path=pdf_flat_ok)
    cells_fo = _read_xlsx_sheets(xlsx_fo)["sheets"]["公开情况检查表"]["cells"]
    assert cells_fo["D21"] == "是"

    pdf_flat_total = _write_upload_job(
        upload_root, "job-2025-flat-total",
        org_id="org-flat", org_name="测试单位乙", fiscal_year=2025,
        doc_type="dept_final", filename="测试单位乙2025年度部门决算总额原因.pdf",
        pages_lines=[
            ["测试单位乙2025年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数与2024年度持平。",
                "主要原因是本年未购置公务用车，且车辆维修次数较上年增加。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出15.00万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出15.00万元。",
            ],
        ],
    )
    xlsx_ft, *_ = build_customer_xlsx_bytes(
        "job-2025-flat-total", {**payload_flat, "job_id": "job-2025-flat-total"}, source_pdf_path=pdf_flat_total,
    )
    cells_ft = _read_xlsx_sheets(xlsx_ft)["sheets"]["公开情况检查表"]["cells"]
    assert cells_ft["D21"] == "是"

    # 3. 镜像漏判（如融媒体中心：仅写已更新新能源车维保，缺购置原因）-> 待复核
    pdf_mirror = _write_upload_job(
        upload_root, "job-2025-mirror",
        org_id="org-a", org_name="测试单位甲", fiscal_year=2025,
        doc_type="unit_final", filename="测试单位甲2025镜像.pdf",
        pages_lines=[
            ["测试单位甲2025年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数比2024年度增加18.50万元。",
                "公务用车购置及运行维护费支出决算增加18.50万元。",
                "主要原因是2025年未更新公务车辆维保费用有较大增长，已更新新能源车维保也有小幅增加。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出23.50万元。其中：公务用车购置支出为17.99万元。",
                "公务用车运行维护支出5.51万元。",
            ],
        ],
    )
    xlsx_mir, *_ = build_customer_xlsx_bytes(
        "job-2025-mirror", {**payload_a, "job_id": "job-2025-mirror"}, source_pdf_path=pdf_mirror,
    )
    cells_mir = _read_xlsx_sheets(xlsx_mir)["sheets"]["公开情况检查表"]["cells"]
    assert cells_mir["D21"] == "待复核"
    assert "购置费仍缺少具体同比原因" in cells_mir["E21"]

    # 4. 上年多版本（不同 sha256）、同哈希确定性选最小 job_id、缓存及口径不一致
    pdf_dup_b = _write_upload_job(
        upload_root, "job-2024-dup-b",
        org_id="org-dup", org_name="重复单位", fiscal_year=2024,
        doc_type="dept_final", filename="2024.pdf",
        pages_lines=[["重复单位2024年度部门决算"], ["内容一"]],
    )
    pdf_dup_a = _write_upload_job(
        upload_root, "job-2024-dup-a",
        org_id="org-dup", org_name="重复单位", fiscal_year=2024,
        doc_type="dept_final", filename="2024.pdf",
        pages_lines=[["重复单位2024年度部门决算"], ["内容一"]],
    )
    raw_dup = pdf_dup_b.read_bytes()
    pdf_dup_a.write_bytes(raw_dup)
    meta_a_path = pdf_dup_a.parent / "job_meta.json"
    meta_a = json.loads(meta_a_path.read_text(encoding="utf-8"))
    meta_a["checksum"] = hashlib.sha256(raw_dup).hexdigest()
    meta_a_path.write_text(json.dumps(meta_a, ensure_ascii=False), encoding="utf-8")
    clear_prior_source_cache()
    dup_lookup = find_prior_final_source(
        upload_root, current_job_id="job-2025-dup", organization_id="org-dup",
        organization_name="重复单位", fiscal_year=2025, department=True,
    )
    assert dup_lookup.source is not None and dup_lookup.source.job_id == "job-2024-dup-a"
    # 命中缓存
    cached_lookup = find_prior_final_source(
        upload_root, current_job_id="job-2025-dup", organization_id="org-dup",
        organization_name="重复单位", fiscal_year=2025, department=True,
    )
    assert cached_lookup == dup_lookup

    _write_upload_job(
        upload_root, "job-2024-dup-c",
        org_id="org-dup", org_name="重复单位", fiscal_year=2024,
        doc_type="dept_final", filename="2024b.pdf",
        pages_lines=[["重复单位2024年度部门决算"], ["内容二（不同版本）"]],
    )
    multi_lookup = find_prior_final_source(
        upload_root, current_job_id="job-2025-dup", organization_id="org-dup",
        organization_name="重复单位", fiscal_year=2025, department=True,
    )
    assert multi_lookup.source is None and "2个不同版本" in multi_lookup.gap

    _write_upload_job(
        upload_root, "job-2024-scope",
        org_id="org-scope", org_name="口径单位", fiscal_year=2024,
        doc_type="unit_final", filename="2024.pdf",
        pages_lines=[["口径单位2024年度单位决算"]],
    )
    scope_lookup = find_prior_final_source(
        upload_root, current_job_id="job-2025-scope", organization_id="org-scope",
        organization_name="口径单位", fiscal_year=2025, department=True,
    )
    assert scope_lookup.source is None and "口径不一致" in scope_lookup.gap


def test_d21_no_purchase_plan_without_prior_new_school_and_yichuan_conflicts(tmp_path: Path) -> None:
    from src.services.final_prior_year import clear_prior_source_cache

    clear_prior_source_cache()
    upload_root = tmp_path / "uploads"

    # 1. “本年度无公务车购置计划”在缺上年原件时不得当作未来计划过滤，但因缺运维及上年基期仍应待复核
    pdf_no_plan = _write_upload_job(
        upload_root, "job-no-plan",
        org_id="org-no-plan", org_name="休养所", fiscal_year=2025,
        doc_type="unit_final", filename="休养所2025.pdf",
        pages_lines=[
            ["休养所2025年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数比2024年度减少27.81万元。",
                "公务用车购置及运行维护费支出决算减少27.81万元。",
                "公务用车购置及运行维护费支出减少的主要原因是本年度无公务车购置计划。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出1.29万元。其中：公务用车购置支出为0万元。",
                "公务用车运行维护支出1.29万元。",
            ],
        ],
    )
    xlsx_np, *_ = build_customer_xlsx_bytes(
        "job-no-plan",
        {"job_id": "job-no-plan", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "unit_final", "organization_id": "org-no-plan", "organization_name": "休养所"},
        source_pdf_path=pdf_no_plan,
    )
    cells_np = _read_xlsx_sheets(xlsx_np)["sheets"]["公开情况检查表"]["cells"]
    assert cells_np["D21"] == "待复核"
    assert "本年未购置已有依据" in cells_np["E21"]
    assert "未匹配到同一单位2024年度决算原件" in cells_np["E21"]
    assert "运行维护费仍缺少具体同比原因" in cells_np["E21"]

    # 2. 新设学校无上年基期
    pdf_new_school = tmp_path / "新开学校2025.pdf"
    _create_sample_pdf(pdf_new_school, [[
        "七、财政拨款“三公”经费支出决算情况说明",
        "（一）“三公”经费财政拨款支出决算总体情况说明。",
        "“三公”经费财政拨款支出年初预算为0.00万元，支出决算为0.00万元。",
        "2025年度“三公”经费支出决算数与预算数持平。",
        "2025年度“三公”经费财政拨款支出决算数0.00万元，",
        "学校为2025年9月新开学校，无2024年度支出决算数。",
        "（二）“三公”经费财政拨款支出决算具体情况说明。",
        "新开学校2025年度无“三公”经费财政拨款支出。",
    ]], fontname="china-s")
    xlsx_ns, *_ = build_customer_xlsx_bytes(
        "job-new-school",
        {"status": "done", "report_kind": "final", "fiscal_year": 2025, "doc_type": "unit_final"},
        source_pdf_path=pdf_new_school,
    )
    cells_ns = _read_xlsx_sheets(xlsx_ns)["sheets"]["公开情况检查表"]["cells"]
    assert cells_ns["D21"] == "待复核"
    assert "2025年9月新开学校" in cells_ns["E21"]
    assert "无2024年度支出决算数" in cells_ns["E21"]
    assert "待人工核对" in cells_ns["E21"]

    # 3. 宜川式三重依据：0.30 总额分项差额 + 两年表 23.45->19.56 (-3.89 vs -3.59) + 接待依据保留
    _write_upload_job(
        upload_root, "job-yichuan-2024",
        org_id="org-yc", org_name="宜川街道", fiscal_year=2024,
        doc_type="dept_final", filename="宜川2024部门决算.pdf",
        pages_lines=[
            ["宜川街道2024年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "1、因公出国（境）费支出0.00万元。",
                "2、公务用车购置及运行维护费支出23.45万元。其中：公务用车运行维护支出23.45万元。",
            ],
        ],
        table_page_rows=_three_public_table_grid("23.45", "0", "23.45", "0", "23.45", "0"),
    )
    pdf_yc_2025 = _write_upload_job(
        upload_root, "job-yichuan-2025",
        org_id="org-yc", org_name="宜川街道", fiscal_year=2025,
        doc_type="dept_final", filename="宜川2025部门决算.pdf",
        pages_lines=[
            ["宜川街道2025年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "（一）“三公”经费财政拨款支出决算总体情况说明。",
                "2025年度“三公”经费财政拨款支出决算数比2024年度减少3.59万元，其中：",
                "公务用车购置及运行维护费支出决算减少3.59万元；公务接待费支出决算增加0.3万元。",
                "公务用车购置及运行维护费支出减少的主要原因是对公车严格管理，合理用车。",
                "公务接待费支出增加的主要原因是产生公务接待。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "1、因公出国（境）费支出决算0.00万元。",
                "2、公务用车购置及运行维护费支出19.56万元。其中：公务用车运行维护支出19.56万元。",
                "3、公务接待费支出0.3万元。公务接待费支出决算为0.3万元，接待批次1次、接待15人次。",
            ],
        ],
        table_page_rows=_three_public_table_grid("19.86", "0.00", "19.56", "", "19.56", "0.30"),
    )
    xlsx_yc, *_ = build_customer_xlsx_bytes(
        "job-yichuan-2025",
        {"job_id": "job-yichuan-2025", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "dept_final", "organization_id": "org-yc", "organization_name": "宜川街道"},
        source_pdf_path=pdf_yc_2025,
    )
    cells_yc = _read_xlsx_sheets(xlsx_yc)["sheets"]["公开情况检查表"]["cells"]
    assert cells_yc["D21"] == "待复核"
    assert "分项净减少 3.29 万元" in cells_yc["E21"]
    assert "相差 0.30 万元" in cells_yc["E21"]
    assert "23.45 降至 19.56 万元" in cells_yc["E21"]
    assert "实际减少 3.89 万元" in cells_yc["E21"]
    assert "运行维护费仍缺少具体同比原因" in cells_yc["E21"]
    assert "接待批次1次" in cells_yc["E21"]

    # 4. 机构合并更名，跨年仅作参考不可判“是”
    _write_upload_job(
        upload_root, "job-merge-2024",
        org_id="org-merge", org_name="合并前旧中心", fiscal_year=2024,
        doc_type="unit_final", filename="旧中心2024.pdf",
        pages_lines=[
            ["合并前旧中心2024年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出10.00万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出10.00万元。",
            ],
        ],
    )
    pdf_merge_2025 = _write_upload_job(
        upload_root, "job-merge-2025",
        org_id="org-merge", org_name="合并后新中心", fiscal_year=2025,
        doc_type="unit_final", filename="新中心2025.pdf",
        pages_lines=[
            ["合并后新中心2025年度单位决算"],
            [
                "一、收入支出决算总体情况说明",
                "主要原因：机构合并。",
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数比2024年度增加18.00万元。",
                "公务用车购置及运行维护费支出决算增加18.00万元。主要原因是2025年新购置1辆公务用车。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出28.00万元。其中：公务用车购置支出为18.00万元。",
                "公务用车运行维护支出10.00万元。",
            ],
        ],
    )
    xlsx_mg, *_ = build_customer_xlsx_bytes(
        "job-merge-2025",
        {"job_id": "job-merge-2025", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "unit_final", "organization_id": "org-merge", "organization_name": "合并后新中心"},
        source_pdf_path=pdf_merge_2025,
    )
    cells_mg = _read_xlsx_sheets(xlsx_mg)["sheets"]["公开情况检查表"]["cells"]
    assert cells_mg["D21"] == "待复核"
    assert "机构调整" in cells_mg["E21"]

    # 5. 上年正文存在 vehicle 金额冲突时不抛 KeyError 且判待复核
    _write_upload_job(
        upload_root, "job-conflict-2024",
        org_id="org-conf", org_name="投促测试单位", fiscal_year=2024,
        doc_type="dept_final", filename="投促2024.pdf",
        pages_lines=[
            ["投促测试单位2024年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "公务用车购置及运行维护费支出决算为3.20万元。",
                "公务用车购置及运行维护费支出决算0.00万元。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出决算3.20万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出3.20万元。",
            ],
        ],
    )
    pdf_conf_2025 = _write_upload_job(
        upload_root, "job-conflict-2025",
        org_id="org-conf", org_name="投促测试单位", fiscal_year=2025,
        doc_type="dept_final", filename="投促2025.pdf",
        pages_lines=[
            ["投促测试单位2025年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数比2024年度减少0.02万元。",
                "公务用车购置及运行维护费支出决算减少0.02万元。主要原因是按实际结算。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出3.18万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出3.18万元。",
            ],
        ],
    )
    xlsx_conf, *_ = build_customer_xlsx_bytes(
        "job-conflict-2025",
        {"job_id": "job-conflict-2025", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "dept_final", "organization_id": "org-conf", "organization_name": "投促测试单位"},
        source_pdf_path=pdf_conf_2025,
    )
    cells_conf = _read_xlsx_sheets(xlsx_conf)["sheets"]["公开情况检查表"]["cells"]
    assert cells_conf["D21"] == "待复核"
    assert "正文金额不一致" in cells_conf["E21"]

    # 6. 两年总额变动与正文同比不一致且无机构合并词时，不误写“本年原件载明机构调整”
    _write_upload_job(
        upload_root, "job-nomerge-2024",
        org_id="org-nomerge", org_name="独立对照单位", fiscal_year=2024,
        doc_type="unit_final", filename="独立对照2024.pdf",
        pages_lines=[
            ["独立对照单位2024年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2024年度“三公”经费支出决算为9.57万元。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出9.57万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出9.57万元。",
            ],
        ],
    )
    pdf_nomerge_2025 = _write_upload_job(
        upload_root, "job-nomerge-2025",
        org_id="org-nomerge", org_name="独立对照单位", fiscal_year=2025,
        doc_type="unit_final", filename="独立对照2025.pdf",
        pages_lines=[
            ["独立对照单位2025年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费支出决算为7.25万元。",
                "2025年度“三公”经费财政拨款支出决算数与2024年度持平。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出7.25万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出7.25万元。",
            ],
        ],
    )
    xlsx_nm, *_ = build_customer_xlsx_bytes(
        "job-nomerge-2025",
        {"job_id": "job-nomerge-2025", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "unit_final", "organization_id": "org-nomerge", "organization_name": "独立对照单位"},
        source_pdf_path=pdf_nomerge_2025,
    )
    cells_nm = _read_xlsx_sheets(xlsx_nm)["sheets"]["公开情况检查表"]["cells"]
    assert cells_nm["D21"] == "待复核"
    assert "跨年总额与正文同比口径不一致" in cells_nm["E21"]
    assert "本年原件载明机构调整" not in cells_nm["E21"]

    # 7. 0.01 万元真实小额变动不得误判“无变动”：空泛理由判待复核，明确理由判是并保留原句
    _write_upload_job(
        upload_root, "job-small-2024",
        org_id="org-small", org_name="小额变动单位", fiscal_year=2024,
        doc_type="dept_final", filename="小额2024.pdf",
        pages_lines=[
            ["小额变动单位2024年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出1.04万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出1.04万元。",
            ],
        ],
    )
    pdf_small_bad = _write_upload_job(
        upload_root, "job-small-2025-bad",
        org_id="org-small", org_name="小额变动单位", fiscal_year=2025,
        doc_type="dept_final", filename="小额2025空泛.pdf",
        pages_lines=[
            ["小额变动单位2025年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数比2024年度减少0.01万元。",
                "公务用车购置及运行维护费支出决算减少0.01万元。主要原因是按实际支出。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出1.03万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出1.03万元。",
            ],
        ],
    )
    xlsx_sb, *_ = build_customer_xlsx_bytes(
        "job-small-2025-bad",
        {"job_id": "job-small-2025-bad", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "dept_final", "organization_id": "org-small", "organization_name": "小额变动单位"},
        source_pdf_path=pdf_small_bad,
    )
    cells_sb = _read_xlsx_sheets(xlsx_sb)["sheets"]["公开情况检查表"]["cells"]
    assert cells_sb["D21"] == "待复核"
    assert "减少 0.01 万元" in cells_sb["E21"]
    assert "两项均无变动" not in cells_sb["E21"]

    pdf_small_ok = _write_upload_job(
        upload_root, "job-small-2025-ok",
        org_id="org-small", org_name="小额变动单位", fiscal_year=2025,
        doc_type="dept_final", filename="小额2025明确.pdf",
        pages_lines=[
            ["小额变动单位2025年度部门决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费财政拨款支出决算数比2024年度减少0.01万元。",
                "公务用车购置及运行维护费支出决算减少0.01万元。主要原因是车辆运行维护事项减少。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "2、公务用车购置及运行维护费支出1.03万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出1.03万元。",
            ],
        ],
    )
    xlsx_so, *_ = build_customer_xlsx_bytes(
        "job-small-2025-ok",
        {"job_id": "job-small-2025-ok", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "dept_final", "organization_id": "org-small", "organization_name": "小额变动单位"},
        source_pdf_path=pdf_small_ok,
    )
    cells_so = _read_xlsx_sheets(xlsx_so)["sheets"]["公开情况检查表"]["cells"]
    assert cells_so["D21"] == "是"
    assert "减少 0.01 万元" in cells_so["E21"]
    assert "车辆运行维护事项减少" in cells_so["E21"]

    # 8. 无公车变动但接待费跨年变化而正文声称持平，必须由跨年总额矛盾拦截
    _write_upload_job(
        upload_root, "job-recflat-2024",
        org_id="org-recflat", org_name="接待矛盾单位", fiscal_year=2024,
        doc_type="unit_final", filename="接待矛盾2024.pdf",
        pages_lines=[
            ["接待矛盾单位2024年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2024年度“三公”经费支出决算为5.00万元。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "1、因公出国（境）费支出0.00万元。",
                "2、公务用车购置及运行维护费支出0.00万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出0.00万元。",
                "3、公务接待费支出决算5.00万元。",
            ],
        ],
    )
    pdf_rf_2025 = _write_upload_job(
        upload_root, "job-recflat-2025",
        org_id="org-recflat", org_name="接待矛盾单位", fiscal_year=2025,
        doc_type="unit_final", filename="接待矛盾2025.pdf",
        pages_lines=[
            ["接待矛盾单位2025年度单位决算"],
            [
                "七、财政拨款“三公”经费支出决算情况说明",
                "2025年度“三公”经费支出决算为0.00万元。",
                "2025年度“三公”经费财政拨款支出决算数与2024年度持平。",
                "（二）“三公”经费财政拨款支出决算具体情况说明。",
                "1、因公出国（境）费支出0.00万元。",
                "2、公务用车购置及运行维护费支出0.00万元。其中：公务用车购置支出为0.00万元。",
                "公务用车运行维护支出0.00万元。",
                "3、公务接待费支出决算0.00万元。",
            ],
        ],
    )
    xlsx_rf, *_ = build_customer_xlsx_bytes(
        "job-recflat-2025",
        {"job_id": "job-recflat-2025", "status": "done", "report_kind": "final", "fiscal_year": 2025,
         "doc_type": "unit_final", "organization_id": "org-recflat", "organization_name": "接待矛盾单位"},
        source_pdf_path=pdf_rf_2025,
    )
    cells_rf = _read_xlsx_sheets(xlsx_rf)["sheets"]["公开情况检查表"]["cells"]
    assert cells_rf["D21"] == "待复核"
    assert "按两年三公经费总额" in cells_rf["E21"]
    assert "跨年总额与正文同比口径不一致" in cells_rf["E21"]
