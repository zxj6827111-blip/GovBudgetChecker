"""复核完成后对外下发的 V4 客户报告导出服务。

产出两份配套交付件：
1. 《公开检查报告（融合清爽版）.xlsx》：
   - Sheet 1「整改意见」：冷灰画布 + 左侧贯穿式问题编号栏 + 奇偶交替柔和配色卡片
     + 四边闭合框 + 原地高清红框局部截图 + 对比/多处定位小表 + 整改建议（无回执行），
     以及面向 WPS/Excel 视口滚动特性的 C{r_anchor} 精确跳转锚点。
   - Sheet 2「公开情况检查表」：按「部门/单位 × 预算/决算」严格区分模板，
     打通系统内 material_sources 公开网址/公开日期与 disclosure_calendar 及时性规则。
2. 《红框定位.pdf》：
   - 首页导览表（带 LINK_GOTO 点击直达对应原件页）+ 原件半透明红框/琥珀框高亮
     + 页边题号小角标 + 右上角「← 返回第1页导览」，不附带百页机器审计附录。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import re
import struct
import unicodedata
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pymupdf

from src.engine.check_obligations import get_obligation
from src.engine.rules_v33 import NINE_TABLES
from src.schemas.issues import COMPLETED_JOB_STATUSES, normalize_job_status
from src.schemas.review_lifecycle import RESOLVED_OBLIGATION_DECISIONS
from src.services import disclosure_calendar
from src.services.evidence_guard import is_formal_finding
from src.services.final_checklist_evidence import (
    RowEvidence,
    ThreePublicAmounts,
    collect_final_source_evidence,
    collect_three_public_baseline,
)
from src.services.final_prior_year import PriorLookup, find_prior_final_source

logger = logging.getLogger(__name__)
CANVAS_BG = "FFE6ECF2"

# XML 1.0 禁止的控制字符与非字符，写入 OOXML 前必须剔除，防止破坏 .xml/.rels 解析
_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_escape(text: Any) -> str:
    """剔除 XML 1.0 非法控制字符并转义 & < > \" '，确保属性与文本节点皆合法。"""
    cleaned = _XML_ILLEGAL_CHARS_RE.sub("", str(text if text is not None else ""))
    return escape(cleaned, {'"': "&quot;", "'": "&apos;"})

# ---------------------------------------------------------------------------
# 1. 卡片视觉主题与 OOXML 样式注册器（全局零加粗）
# ---------------------------------------------------------------------------

CARD_THEMES: Dict[str, Dict[str, str]] = {
    "odd": {
        "spine_bg": "FFDCEBF8",
        "spine_fg": "FF1D4468",
        "head_bg": "FFEDF4FC",
        "head_fg": "FF1D3548",
        "back_bg": "FFD9E7F4",
        "frame_rgb": "FF4A749C",
        "nav_bg": "FFEBF3FA",
        "nav_fg": "FF1D4468",
    },
    "even": {
        "spine_bg": "FFD6ECE7",
        "spine_fg": "FF15524E",
        "head_bg": "FFE8F5F2",
        "head_fg": "FF143C39",
        "back_bg": "FFD5EBE5",
        "frame_rgb": "FF3D7A74",
        "nav_bg": "FFE8F4F1",
        "nav_fg": "FF15524E",
    },
    "verify": {
        "spine_bg": "FFF4E3C1",
        "spine_fg": "FF6D4917",
        "head_bg": "FFFCF4E2",
        "head_fg": "FF573B12",
        "back_bg": "FFF3E2C1",
        "frame_rgb": "FF9A6B28",
        "nav_bg": "FFFAF1DF",
        "nav_fg": "FF6D4917",
    },
    "clean": {
        "spine_bg": "FFD5EBE5",
        "spine_fg": "FF15524E",
        "head_bg": "FFEAF6F3",
        "head_fg": "FF143C39",
        "back_bg": "FFD5EBE5",
        "frame_rgb": "FF3D7A74",
        "nav_bg": "FFE8F4F1",
        "nav_fg": "FF15524E",
    },
}


def _col_letter(idx: int) -> str:
    res = ""
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        res = chr(65 + rem) + res
    return res


def _cell_ref(row: int, col: int) -> str:
    return f"{_col_letter(col)}{row}"


class StyleRegistry:
    """按需去重生成 OOXML font/fill/border/xf，严格不写入 <x:b/>。"""

    def __init__(self) -> None:
        self.fonts: List[Tuple[str, str, bool]] = []
        self.font_map: Dict[Tuple[str, str, bool], int] = {}

        self.fills: List[Optional[str]] = [None, "gray125"]
        self.fill_map: Dict[Optional[str], int] = {None: 0, "gray125": 1}

        empty_border = (None, None, None, None)
        self.borders: List[Tuple[Any, Any, Any, Any]] = [empty_border]
        self.border_map: Dict[Tuple[Any, Any, Any, Any], int] = {empty_border: 0}

        self.xfs: List[Tuple[int, int, int, int, str, str, bool]] = []
        self.xf_specs: List[
            Tuple[Tuple[str, str, bool], Optional[str], Tuple[Any, Any, Any, Any], int, str, str, bool]
        ] = []
        self.xf_map: Dict[Any, int] = {}

        self.get(("11", "FF1E293B", False), None, empty_border, 0, "left", "center", True)

    def _font_id(self, spec: Tuple[str, str, bool]) -> int:
        if spec not in self.font_map:
            self.font_map[spec] = len(self.fonts)
            self.fonts.append(spec)
        return self.font_map[spec]

    def _fill_id(self, rgb: Optional[str]) -> int:
        if rgb not in self.fill_map:
            self.fill_map[rgb] = len(self.fills)
            self.fills.append(rgb)
        return self.fill_map[rgb]

    def _border_id(self, box: Tuple[Any, Any, Any, Any]) -> int:
        if box not in self.border_map:
            self.border_map[box] = len(self.borders)
            self.borders.append(box)
        return self.border_map[box]

    def get(
        self,
        font_spec: Tuple[str, str, bool],
        fill_rgb: Optional[str],
        border_box: Tuple[Any, Any, Any, Any],
        num_fmt: int = 0,
        h: str = "left",
        v: str = "center",
        wrap: bool = True,
    ) -> int:
        key = (font_spec, fill_rgb, border_box, num_fmt, h, v, wrap)
        if key not in self.xf_map:
            fid = self._font_id(font_spec)
            flid = self._fill_id(fill_rgb)
            bid = self._border_id(border_box)
            self.xf_map[key] = len(self.xfs)
            self.xfs.append((fid, flid, bid, num_fmt, h, v, wrap))
            self.xf_specs.append(key)
        return self.xf_map[key]

    def with_borders(
        self,
        xf_id: int,
        *,
        left: Any = ...,
        right: Any = ...,
        top: Any = ...,
        bottom: Any = ...,
    ) -> int:
        font_spec, fill_rgb, (bl, br, bt, bb), num_fmt, h, v, wrap = self.xf_specs[xf_id]
        new_box = (
            bl if left is ... else left,
            br if right is ... else right,
            bt if top is ... else top,
            bb if bottom is ... else bottom,
        )
        return self.get(font_spec, fill_rgb, new_box, num_fmt, h, v, wrap)

    def to_xml(self) -> str:
        font_xml = [
            f'<x:font>{"<x:u/>" if u else ""}<x:sz val="{sz}"/><x:color rgb="{rgb}"/><x:name val="Microsoft YaHei"/></x:font>'
            for sz, rgb, u in self.fonts
        ]
        fill_xml = []
        for item in self.fills:
            if item is None:
                fill_xml.append('<x:fill><x:patternFill patternType="none"/></x:fill>')
            elif item == "gray125":
                fill_xml.append('<x:fill><x:patternFill patternType="gray125"/></x:fill>')
            else:
                fill_xml.append(
                    f'<x:fill><x:patternFill patternType="solid"><x:fgColor rgb="{item}"/></x:patternFill></x:fill>'
                )

        def side_tag(tag: str, side: Any) -> str:
            if side is None:
                return f"<x:{tag}/>"
            st, rgb = side
            return f'<x:{tag} style="{st}"><x:color rgb="{rgb}"/></x:{tag}>'

        border_xml = [
            "<x:border>"
            + side_tag("left", bl)
            + side_tag("right", br)
            + side_tag("top", bt)
            + side_tag("bottom", bb)
            + "<x:diagonal/></x:border>"
            for bl, br, bt, bb in self.borders
        ]
        xf_xml = []
        for f_id, fill_id, b_id, num_fmt, h, v, wrap in self.xfs:
            wrap_attr = ' wrapText="1"' if wrap else ""
            xf_xml.append(
                f'<x:xf numFmtId="{num_fmt}" fontId="{f_id}" fillId="{fill_id}" borderId="{b_id}" xfId="0" '
                f'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
                f'<x:alignment horizontal="{h}" vertical="{v}"{wrap_attr}/></x:xf>'
            )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<x:styleSheet xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<x:fonts count="{len(font_xml)}">{"".join(font_xml)}</x:fonts>'
            f'<x:fills count="{len(fill_xml)}">{"".join(fill_xml)}</x:fills>'
            f'<x:borders count="{len(border_xml)}">{"".join(border_xml)}</x:borders>'
            '<x:cellStyleXfs count="1"><x:xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></x:cellStyleXfs>'
            f'<x:cellXfs count="{len(xf_xml)}">{"".join(xf_xml)}</x:cellXfs>'
            '<x:cellStyles count="1"><x:cellStyle name="Normal" xfId="0" builtinId="0"/></x:cellStyles>'
            "</x:styleSheet>"
        )


@dataclass
class SheetSpec:
    name: str
    col_widths: Dict[int, float] = field(default_factory=dict)
    row_heights: Dict[int, float] = field(default_factory=dict)
    cells: Dict[Tuple[int, int], Tuple[Any, int]] = field(default_factory=dict)
    merges: List[str] = field(default_factory=list)
    hyperlinks: List[Tuple[str, str, str, bool]] = field(default_factory=list)
    images: List[Tuple[int, int, int, int, bytes, int, int]] = field(default_factory=list)
    print_area: Optional[str] = None
    freeze_row: int = 0
    show_gridlines: bool = False
    zoom_scale: int = 100

    def set(self, r: int, c: int, val: Any, style: int = 0) -> None:
        self.cells[(r, c)] = (val, style)

    def merge(self, r1: int, c1: int, r2: int, c2: int, style: Optional[int] = None) -> None:
        self.merges.append(f"{_cell_ref(r1, c1)}:{_cell_ref(r2, c2)}")
        if style is not None:
            for rr in range(r1, r2 + 1):
                for cc in range(c1, c2 + 1):
                    if (rr, cc) not in self.cells:
                        self.cells[(rr, cc)] = (None, style)

    def fill_band(self, r: int, c1: int, c2: int, style: int) -> None:
        for cc in range(c1, c2 + 1):
            self.cells[(r, cc)] = (None, style)

    def apply_card_frame(
        self,
        reg: StyleRegistry,
        r_start: int,
        r_end: int,
        c_left: int,
        c_right: int,
        frame_rgb: str,
        spine_split_col: Optional[int] = None,
    ) -> None:
        edge = ("medium", frame_rgb)
        for rr in range(r_start, r_end + 1):
            for cc in range(c_left, c_right + 1):
                val, st = self.cells.get((rr, cc), (None, 0))
                kw: Dict[str, Any] = {}
                if rr == r_start:
                    kw["top"] = edge
                if rr == r_end:
                    kw["bottom"] = edge
                if cc == c_left:
                    kw["left"] = edge
                if spine_split_col is not None and cc == spine_split_col:
                    kw["right"] = edge
                if spine_split_col is not None and cc == spine_split_col + 1:
                    kw["left"] = edge
                if cc == c_right:
                    kw["right"] = edge
                if kw:
                    self.cells[(rr, cc)] = (val, reg.with_borders(st, **kw))


def serialize_xlsx_bytes(sheets: Sequence[SheetSpec], reg: StyleRegistry) -> bytes:
    shared_strings: List[str] = []
    ss_index: Dict[str, int] = {}

    def get_ss(text: str) -> int:
        cleaned = _XML_ILLEGAL_CHARS_RE.sub("", text)
        if cleaned not in ss_index:
            ss_index[cleaned] = len(shared_strings)
            shared_strings.append(cleaned)
        return ss_index[cleaned]

    buf = io.BytesIO()
    media_entries: List[Tuple[str, bytes]] = []
    drawing_entries: List[Tuple[str, str, str, str]] = []
    sheet_rels_entries: List[Tuple[str, str]] = []
    sheet_xml_entries: List[Tuple[str, str]] = []

    img_counter = 1
    draw_counter = 1

    for s_idx, sheet in enumerate(sheets, start=1):
        max_row = max([r for r, _ in sheet.cells] + [1])
        max_col = max([c for _, c in sheet.cells] + [1])

        cols_xml = ""
        if sheet.col_widths:
            col_parts = [
                f'<x:col min="{c_idx}" max="{c_idx}" width="{width}" customWidth="1"/>'
                for c_idx, width in sorted(sheet.col_widths.items())
            ]
            cols_xml = f"<x:cols>{''.join(col_parts)}</x:cols>"

        row_parts = []
        for r in range(1, max_row + 1):
            ht = sheet.row_heights.get(r)
            ht_attr = f' ht="{ht}" customHeight="1"' if ht else ""
            c_parts = []
            for c in range(1, max_col + 1):
                if (r, c) not in sheet.cells:
                    continue
                val, st = sheet.cells[(r, c)]
                ref = _cell_ref(r, c)
                if val is None:
                    c_parts.append(f'<x:c r="{ref}" s="{st}"/>')
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
                    c_parts.append(f'<x:c r="{ref}" s="{st}"><x:v>{val}</x:v></x:c>')
                else:
                    idx = get_ss(str(val))
                    c_parts.append(f'<x:c r="{ref}" s="{st}" t="s"><x:v>{idx}</x:v></x:c>')
            if c_parts or ht:
                row_parts.append(f'<x:row r="{r}"{ht_attr}>{"".join(c_parts)}</x:row>')

        merges_xml = ""
        if sheet.merges:
            m_tags = "".join(f'<x:mergeCell ref="{m}"/>' for m in sheet.merges)
            merges_xml = f'<x:mergeCells count="{len(sheet.merges)}">{m_tags}</x:mergeCells>'

        rels_items: List[str] = []
        hl_tags: List[str] = []
        rel_seq = 1
        for ref, target, tip, is_ext in sheet.hyperlinks:
            if is_ext:
                rid = f"rId{rel_seq}"
                rel_seq += 1
                rels_items.append(
                    f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
                    f'Target="{_xml_escape(target)}" TargetMode="External"/>'
                )
                hl_tags.append(f'<x:hyperlink ref="{ref}" r:id="{rid}" tooltip="{_xml_escape(tip)}"/>')
            else:
                hl_tags.append(f'<x:hyperlink ref="{ref}" location="{_xml_escape(target)}" tooltip="{_xml_escape(tip)}"/>')

        hl_xml = f'<x:hyperlinks>{"".join(hl_tags)}</x:hyperlinks>' if hl_tags else ""

        drawing_tag = ""
        if sheet.images:
            draw_rid = f"rId{rel_seq}"
            rel_seq += 1
            draw_name = f"xl/drawings/drawing{draw_counter}.xml"
            draw_rels_name = f"xl/drawings/_rels/drawing{draw_counter}.xml.rels"
            rels_items.append(
                f'<Relationship Id="{draw_rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" '
                f'Target="/{draw_name}"/>'
            )
            anchors = []
            d_rels = []
            for local_i, (col0, row0, col_off, row_off, png_bytes, cx_emu, cy_emu) in enumerate(sheet.images, start=1):
                img_name = f"xl/media/image{img_counter}.png"
                media_entries.append((img_name, png_bytes))
                img_rid = f"rImg{local_i}"
                d_rels.append(
                    f'<Relationship Id="{img_rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                    f'Target="/{img_name}"/>'
                )
                anchors.append(
                    f'<xdr:oneCellAnchor>'
                    f'<xdr:from><xdr:col>{col0}</xdr:col><xdr:colOff>{col_off}</xdr:colOff>'
                    f'<xdr:row>{row0}</xdr:row><xdr:rowOff>{row_off}</xdr:rowOff></xdr:from>'
                    f'<xdr:ext cx="{cx_emu}" cy="{cy_emu}"/>'
                    f'<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="{img_counter}" name="img_{img_counter}"/>'
                    f'<xdr:cNvPicPr><a:picLocks noChangeAspect="1" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"/></xdr:cNvPicPr></xdr:nvPicPr>'
                    f'<xdr:blipFill><a:blip r:embed="{img_rid}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                    f'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"/><a:stretch xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:fillRect/></a:stretch></xdr:blipFill>'
                    f'<xdr:spPr><a:prstGeom prst="rect" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"/></xdr:spPr></xdr:pic>'
                    f'<xdr:clientData/></xdr:oneCellAnchor>'
                )
                img_counter += 1

            draw_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing">'
                + "".join(anchors)
                + "</xdr:wsDr>"
            )
            draw_rels_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                + "".join(d_rels)
                + "</Relationships>"
            )
            drawing_entries.append((draw_name, draw_rels_name, draw_xml, draw_rels_xml))
            drawing_tag = f'<x:drawing r:id="{draw_rid}"/>'
            draw_counter += 1

        if rels_items:
            sheet_rels_entries.append(
                (
                    f"xl/worksheets/_rels/sheet{s_idx}.xml.rels",
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    + "".join(rels_items)
                    + "</Relationships>",
                )
            )

        pane_xml = ""
        if sheet.freeze_row > 0:
            pane_xml = (
                f'<x:pane ySplit="{sheet.freeze_row}" topLeftCell="A{sheet.freeze_row + 1}" '
                f'activePane="bottomLeft" state="frozen"/>'
            )
        grid_attr = ' showGridLines="0"' if not sheet.show_gridlines else ""

        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<x:worksheet xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<x:sheetViews><x:sheetView workbookViewId="0" zoomScale="{sheet.zoom_scale}"{grid_attr}>{pane_xml}</x:sheetView></x:sheetViews>'
            '<x:sheetFormatPr defaultRowHeight="22"/>'
            f"{cols_xml}"
            f"<x:sheetData>{''.join(row_parts)}</x:sheetData>"
            f"{merges_xml}"
            f"{hl_xml}"
            '<x:pageMargins left="0.35" right="0.35" top="0.4" bottom="0.4" header="0.2" footer="0.2"/>'
            '<x:pageSetup paperSize="9" orientation="portrait" fitToWidth="1" fitToHeight="0"/>'
            f"{drawing_tag}"
            "</x:worksheet>"
        )
        sheet_xml_entries.append((f"xl/worksheets/sheet{s_idx}.xml", sheet_xml))

    si_parts = [f'<x:si><x:t xml:space="preserve">{_xml_escape(s)}</x:t></x:si>' for s in shared_strings]
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<x:sst xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        + "".join(si_parts)
        + "</x:sst>"
    )

    sheet_tags = []
    wb_rels = [
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
        '<Relationship Id="rIdSS" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>',
    ]
    defined_names = []
    for idx, s in enumerate(sheets, start=1):
        rid = f"rIdSheet{idx}"
        sheet_tags.append(f'<x:sheet name="{_xml_escape(s.name)}" sheetId="{idx}" r:id="{rid}"/>')
        wb_rels.append(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        )
        if s.print_area:
            defined_names.append(
                f'<x:definedName name="_xlnm.Print_Area" localSheetId="{idx - 1}">{_xml_escape(s.print_area)}</x:definedName>'
            )

    dn_xml = f"<x:definedNames>{''.join(defined_names)}</x:definedNames>" if defined_names else ""
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<x:workbook xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<x:bookViews><x:workbookView activeTab="0"/></x:bookViews>'
        f'<x:sheets>{"".join(sheet_tags)}</x:sheets>'
        f"{dn_xml}"
        "</x:workbook>"
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels)
        + "</Relationships>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    ct_overrides = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>',
    ]
    for idx in range(1, len(sheets) + 1):
        ct_overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    for dname, _, _, _ in drawing_entries:
        ct_overrides.append(
            f'<Override PartName="/{dname}" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
        )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        + "".join(ct_overrides)
        + "</Types>"
    )

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct_xml)
        z.writestr("_rels/.rels", root_rels_xml)
        z.writestr("xl/workbook.xml", workbook_xml)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        z.writestr("xl/styles.xml", reg.to_xml())
        z.writestr("xl/sharedStrings.xml", ss_xml)
        for name, content in sheet_xml_entries:
            z.writestr(name, content)
        for name, content in sheet_rels_entries:
            z.writestr(name, content)
        for dname, drels_name, dxml, drels_xml in drawing_entries:
            z.writestr(dname, dxml)
            z.writestr(drels_name, drels_xml)
        for mname, mbytes in media_entries:
            z.writestr(mname, mbytes)

    return buf.getvalue()


# ---------------------------------------------------------------------------
# 2. 元数据、公开网址/日期与及时性解析
# ---------------------------------------------------------------------------

def sanitize_archive_segment(value: Optional[str], fallback: str = "未命名") -> str:
    """将归档文件夹/文件名段清洗为安全单层路径名，消除穿越与非法字符。"""
    text = str(value or "").strip()
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f\s]+', "_", text)
    cleaned = cleaned.replace("..", "_").strip("._")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def format_version_tag(
    version_number: Optional[int],
    reviewed_at: Optional[str] = None,
) -> str:
    """生成历次整改版本文件名后缀（如 V1_20250310 或 V1）；非法版本号返回空串。"""
    if isinstance(version_number, bool) or not isinstance(version_number, int) or version_number <= 0:
        return ""
    base = f"V{version_number}"
    parsed = _parse_iso_date(reviewed_at)
    if parsed is not None:
        return f"{base}_{parsed.strftime('%Y%m%d')}"
    return base


@dataclass
class ExportContext:
    job_id: str
    org_name: str
    fiscal_year: Optional[int]
    report_kind: str        # "final" | "budget" | "unknown"
    subject_level: str      # "department" | "unit"
    region_short: str       # e.g. "普陀区" or ""
    filename: str
    source_url: Optional[str] = None
    published_at: Optional[str] = None
    timeliness_status: str = ""  # "是" | "否" | ""
    timeliness_note: str = ""
    version_tag: str = ""

    @property
    def kind_cn(self) -> str:
        return {"budget": "预算", "final": "决算"}.get(self.report_kind, "材料")

    @property
    def level_cn(self) -> str:
        return "单位" if self.subject_level == "unit" else "部门"

    @property
    def doc_label(self) -> str:
        if self.report_kind == "unknown":
            return "材料（类型待确认）"
        return f"{self.level_cn}{self.kind_cn}"

    @property
    def year_label(self) -> str:
        return f"{self.fiscal_year}年度" if self.fiscal_year else "年度待确认"

    @property
    def base_file_prefix(self) -> str:
        safe_org = sanitize_archive_segment(self.org_name, "报告")
        return f"{safe_org}_{self.year_label}{self.doc_label}"

    @property
    def file_prefix(self) -> str:
        base = self.base_file_prefix
        safe_tag = sanitize_archive_segment(self.version_tag, "") if self.version_tag else ""
        return f"{base}_{safe_tag}" if safe_tag else base

    def filename_for(self, fmt: str) -> str:
        prefix = self.file_prefix
        if fmt == "xlsx":
            return f"{prefix}公开检查报告.xlsx"
        if fmt in {"zip", "bundle"}:
            return f"{prefix}.zip"
        return f"{prefix}_红框定位.pdf"


try:
    _CN_PUBLISH_TZ: dt.tzinfo = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    # 预决算公开日期均使用当代北京时间；精简环境缺少 IANA 数据时仍可导出。
    _CN_PUBLISH_TZ = dt.timezone(dt.timedelta(hours=8))
_TZ_SUFFIX_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2}|UTC|GMT)\s*$", re.IGNORECASE)


def _parse_iso_date(raw: Any) -> Optional[dt.date]:
    if isinstance(raw, dt.datetime):
        # 含时区信息的时间戳统一折算为北京时间自然日，避免跨日发布误判
        if raw.tzinfo is not None and raw.tzinfo.utcoffset(raw) is not None:
            return raw.astimezone(_CN_PUBLISH_TZ).date()
        return raw.date()
    if isinstance(raw, dt.date):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    if _TZ_SUFFIX_RE.search(text):
        norm = re.sub(r"\s+(?:UTC|GMT)\s*$", "+00:00", text, flags=re.IGNORECASE)
        norm = re.sub(r"z$", "+00:00", norm, flags=re.IGNORECASE)
        norm = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", norm)
        try:
            parsed_dt = dt.datetime.fromisoformat(norm)
        except ValueError:
            parsed_dt = None
        if (
            parsed_dt is not None
            and parsed_dt.tzinfo is not None
            and parsed_dt.tzinfo.utcoffset(parsed_dt) is not None
        ):
            return parsed_dt.astimezone(_CN_PUBLISH_TZ).date()
    m = re.search(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})", text)
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _format_cn_date(d: dt.date) -> str:
    return f"{d.year}年{d.month}月{d.day}日"


def _resolve_subject_level(payload: Mapping[str, Any], filename: str) -> str:
    rr = payload.get("review_report") if isinstance(payload.get("review_report"), Mapping) else {}
    rr_meta = rr.get("metadata") if isinstance(rr.get("metadata"), Mapping) else {}
    dims = rr_meta.get("material_dimensions") if isinstance(rr_meta.get("material_dimensions"), Mapping) else {}
    writing = dims.get("writing") if isinstance(dims.get("writing"), Mapping) else {}
    human_writing = writing.get("human_decision") if isinstance(writing.get("human_decision"), Mapping) else {}

    for cand in (
        human_writing.get("value"),
        writing.get("value"),
    ):
        val = str(cand or "").strip().lower()
        if val in ("unit", "department"):
            return val

    prof = payload.get("document_profile") if isinstance(payload.get("document_profile"), Mapping) else {}
    ws_prof = prof.get("writing_scope") if isinstance(prof.get("writing_scope"), Mapping) else {}
    sl_prof = prof.get("subject_level") if isinstance(prof.get("subject_level"), Mapping) else {}
    for cand in (
        ws_prof.get("value"),
        ws_prof.get("archive_scope"),
        sl_prof.get("value"),
        ws_prof.get("observed_template_style"),
    ):
        val = str(cand or "").strip().lower()
        if val in ("unit", "department"):
            return val

    doc_type = str(payload.get("doc_type") or rr_meta.get("document_type") or "").strip().lower()
    if doc_type.startswith("unit_"):
        return "unit"
    if doc_type.startswith("dept_"):
        return "department"

    if "单位决算" in filename or "单位预算" in filename:
        return "unit"
    return "department"


def _resolve_report_kind(payload: Mapping[str, Any], filename: str, *, default: str = "final") -> str:
    rr = payload.get("review_report") if isinstance(payload.get("review_report"), Mapping) else {}
    rr_meta = rr.get("metadata") if isinstance(rr.get("metadata"), Mapping) else {}
    prof = payload.get("document_profile") if isinstance(payload.get("document_profile"), Mapping) else {}
    rk_prof = prof.get("report_kind") if isinstance(prof.get("report_kind"), Mapping) else {}

    for cand in (
        payload.get("report_kind"),
        rr_meta.get("report_kind"),
        rk_prof.get("value"),
        payload.get("doc_type"),
        rr_meta.get("document_type"),
    ):
        val = str(cand or "").strip().lower()
        if val == "unknown":
            return "unknown"
        if "budget" in val:
            return "budget"
        if "final" in val:
            return "final"

    if "预算" in filename and "决算" not in filename:
        return "budget"
    if "决算" in filename and "预算" not in filename:
        return "final"
    return default


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def expected_export_pdf_sha256(payload: Mapping[str, Any]) -> str:
    """已冻结版本使用会话哈希，当前决算使用分析入库记录的原件哈希。"""
    review = _mapping(_mapping(payload.get("review_report")).get("obligation_review"))
    source_hash = str(review.get("source_file_hash") or "").strip().lower()
    if source_hash and review.get("is_historical"):
        return source_hash
    if _resolve_report_kind(payload, str(payload.get("filename") or ""), default="unknown") != "final":
        return ""
    checksum = str(source_hash or payload.get("checksum") or "").strip().lower()
    return checksum if re.fullmatch(r"[0-9a-f]{64}", checksum) else ""


def _resolve_fiscal_year(payload: Mapping[str, Any], filename: str) -> Optional[int]:
    if payload.get("fiscal_year") == "unknown":
        return None
    rr = payload.get("review_report") if isinstance(payload.get("review_report"), Mapping) else {}
    rr_meta = rr.get("metadata") if isinstance(rr.get("metadata"), Mapping) else {}
    prof = payload.get("document_profile") if isinstance(payload.get("document_profile"), Mapping) else {}
    ry_prof = prof.get("report_year") if isinstance(prof.get("report_year"), Mapping) else {}

    for cand in (
        payload.get("fiscal_year"),
        payload.get("report_year"),
        rr_meta.get("year"),
        ry_prof.get("value"),
    ):
        if isinstance(cand, int) and 2000 <= cand <= 2100:
            return cand
        text = str(cand or "").strip()
        if text.isdigit() and 2000 <= int(text) <= 2100:
            return int(text)

    m = re.search(r"(20\d{2})\s*年", filename)
    return int(m.group(1)) if m else None


def _batch_title_identity(title: str) -> Tuple[Optional[int], str]:
    """仅取报告标题中的明确年度和文种，避免把上传日期或正文的比较年份当作财政年度。"""
    title = _compact_norm(title)
    match = re.search(r"(预算|决算)(?:报告|公开(?:报告|材料)?)?(?:[（(][^()（）]{1,12}[）)])?$", title)
    if not match:
        return None, ""
    years = set(re.findall(r"(?<!\d)(20\d{2})年", title))
    if len(years) > 1:
        return None, ""
    return (int(years.pop()) if years else None), ("budget" if match[1] == "预算" else "final")


def resolve_batch_export_identity(
    payload: Mapping[str, Any], item: Mapping[str, Any], source_pdf_path: Optional[Path] = None,
    *, org_by_id: Optional[Mapping[str, Any]] = None,
) -> Tuple[Optional[Mapping[str, Any]], Optional[str]]:
    """用台账核对财政年度、文种及明确的部门决算收件归属。"""
    from src.services.document_profile_resolver import COVER_SUBJECT_PAGE_LIMIT, detect_cover_facts, resolve_document_profile
    from src.services.org_name_identity import compare_org_names, organization_name
    from src.utils.reporting_year import coerce_fiscal_year

    kind = str(item.get("report_kind") or "").strip().lower()
    has_year = "fiscal_year" in item or "report_year" in item
    year = coerce_fiscal_year(item.get("fiscal_year", item.get("report_year")))
    filename = str(payload.get("filename") or payload.get("original_filename") or "")
    snapshot_kind = _resolve_report_kind(payload, filename, default="")
    snapshot_year = _resolve_fiscal_year(payload, filename)
    if kind in {"budget", "final"} and snapshot_kind and kind != snapshot_kind:
        return None, "material_identity"
    if year is not None and snapshot_year is not None and year != snapshot_year:
        return None, "material_identity"
    def field(record: Any, key: str) -> Any:
        value = record.get(key) if isinstance(record, Mapping) else None
        return value.get("value") if isinstance(value, Mapping) else value

    review = payload.get("review_report")
    metadata = review.get("metadata") if isinstance(review, Mapping) else {}
    profile = payload.get("document_profile")
    years = set(filter(None, map(coerce_fiscal_year, (
        year, payload.get("fiscal_year"), payload.get("report_year"), field(metadata, "year"), field(profile, "report_year"),
    ))))
    kinds = {kind} if kind in {"budget", "final"} else set()
    for raw in (payload.get("report_kind"), payload.get("doc_type"), field(metadata, "report_kind"),
                field(metadata, "document_type"), field(profile, "report_kind")):
        if raw:
            resolved = str(raw).strip().lower()
            if resolved not in {"budget", "final", "unknown", "non_budget"}:
                resolved = resolve_document_profile(doc_type=resolved).kind
            if resolved in {"budget", "final", "non_budget"}:
                kinds.add(resolved)
    titles = [Path(str(raw).replace("\\", "/")).stem for raw in
              (filename, payload.get("original_filename"), field(metadata, "filename"), item.get("filename")) if raw]
    cover = {}
    if source_pdf_path is not None:
        try:
            with pymupdf.open(source_pdf_path) as pdf:
                if pdf.page_count:
                    pages = [pdf[0].get_text()]
                    cover = detect_cover_facts(pages)
                    if org_by_id is not None and cover["cover_org_ambiguous"] and cover["cover_scope_hint"] == "department":
                        pages.extend(pdf[i].get_text() for i in range(1, min(pdf.page_count, COVER_SUBJECT_PAGE_LIMIT)))
                        cover = detect_cover_facts(pages)
                    titles.append(cover["cover_title"])
        except (OSError, RuntimeError, ValueError):
            return None, "material_identity"
    for title in titles:
        title_year, title_kind = _batch_title_identity(title)
        if title_year is not None:
            years.add(title_year)
        if title_kind:
            kinds.add(title_kind)
    if len(years) > 1 or len(kinds) > 1:
        return None, "material_identity"

    recipient = {}
    cover_name = cover.get("cover_org_name")
    if (org_by_id is not None and (cover_name or cover.get("cover_org_ambiguous"))
            and cover.get("cover_scope_hint") == "department"
            and kinds == {"final"}):
        org_id = str(item.get("organization_id") or "").strip()
        org = org_by_id.get(org_id)
        # 目录关键词用于检索。部门稿派发只依赖台账选定的部门 ID 及其正式名称。
        if (not cover_name or org is None or getattr(org, "level", None) != "department" or item.get("mapping_required")
                or not compare_org_names(cover_name, organization_name(org)).equivalent):
            return None, "organization_pending"
        recipient = {"organization_id": org_id, "organization_name": organization_name(org)}
    return {
        **payload,
        **({"report_kind": kind} if kind in {"budget", "final", "unknown"} else {}),
        **({"fiscal_year": year if year is not None else "unknown"} if has_year else {}),
        **recipient,
    }, None


def bind_batch_export_identity(
    payload: Mapping[str, Any], item: Mapping[str, Any], source_pdf_path: Optional[Path] = None,
    *, org_by_id: Optional[Mapping[str, Any]] = None,
) -> Optional[Mapping[str, Any]]:
    bound, _ = resolve_batch_export_identity(payload, item, source_pdf_path, org_by_id=org_by_id)
    return bound


def resolve_export_context(
    job_id: str,
    status_payload: Mapping[str, Any],
    *,
    source_url: Optional[str] = None,
    published_at: Optional[str] = None,
    calendar_path: Optional[Path] = None,
    version_tag: Optional[str] = None,
) -> ExportContext:
    rr = status_payload.get("review_report") if isinstance(status_payload.get("review_report"), Mapping) else {}
    rr_meta = rr.get("metadata") if isinstance(rr.get("metadata"), Mapping) else {}
    prof = status_payload.get("document_profile") if isinstance(status_payload.get("document_profile"), Mapping) else {}
    org_prof = prof.get("organization_name") if isinstance(prof.get("organization_name"), Mapping) else {}
    jur_prof = prof.get("jurisdiction") if isinstance(prof.get("jurisdiction"), Mapping) else {}

    filename = str(
        status_payload.get("filename")
        or rr_meta.get("filename")
        or (status_payload.get("saved_path") and Path(str(status_payload["saved_path"])).name)
        or f"{job_id}.pdf"
    ).strip()

    org_name = str(
        status_payload.get("organization_name")
        or rr_meta.get("organization")
        or org_prof.get("value")
        or Path(filename).stem
    ).strip()
    org_name = re.sub(r"20\d{2}年度.*$", "", org_name).strip() or org_name

    report_kind = _resolve_report_kind(status_payload, filename)
    subject_level = _resolve_subject_level(status_payload, filename)
    fiscal_year = _resolve_fiscal_year(status_payload, filename)

    jur_raw = str(jur_prof.get("value") or "").strip()
    region_short = ""
    if "普陀区" in org_name or "普陀区" in jur_raw:
        region_short = "普陀区"
    else:
        m_jur = re.search(r"([\u4e00-\u9fff]{2,6}(?:区|县|市))$", jur_raw)
        if m_jur:
            region_short = m_jur.group(1)

    ob_review = rr.get("obligation_review") if isinstance(rr.get("obligation_review"), Mapping) else {}
    frozen_source = ob_review.get("material_source")
    if isinstance(frozen_source, Mapping):
        source = frozen_source
    elif source_url or published_at:
        # 当前选中的来源可能缺少发布日期。不能拿另一份记录上的日期补齐。
        source = {"source_url": source_url, "published_at": published_at}
    elif status_payload.get("source_url") or status_payload.get("published_at"):
        source = status_payload
    else:
        source = rr_meta
    resolved_url = str(source.get("source_url") or "").strip() or None
    pub_date = _parse_iso_date(source.get("published_at"))
    pub_str = _format_cn_date(pub_date) if pub_date else None

    timeliness_status = ""
    if fiscal_year and report_kind in {"budget", "final"}:
        kind_cn = "预算" if report_kind == "budget" else "决算"
        level_cn = "单位" if subject_level == "unit" else "部门"
        deadline_str = disclosure_calendar.resolve(kind_cn, fiscal_year, level_cn, path=calendar_path)
        deadline_date = _parse_iso_date(deadline_str)
    else:
        deadline_date = None

    if pub_date and deadline_date:
        is_timely = pub_date <= deadline_date
        timeliness_status = "是" if is_timely else "否"
        timeliness_note = (
            f"公开日期：{_format_cn_date(pub_date)}（通知截止日：{_format_cn_date(deadline_date)}，"
            f"{'按时公开' if is_timely else '超过截止日'}）"
        )
    elif pub_date:
        timeliness_note = (
            f"公开日期：{_format_cn_date(pub_date)}（此处留空，待对照当年通知截止日人工填写“是/否”）"
        )
    elif deadline_date:
        timeliness_note = (
            f"公开日期未记录（通知截止日：{_format_cn_date(deadline_date)}，待人工核对后填写“是/否”）"
        )
    else:
        timeliness_note = "公开日期暂未采集（此处留空，待人工核对官网发布日期后填写“是/否”）"

    return ExportContext(
        job_id=job_id,
        org_name=org_name,
        fiscal_year=fiscal_year,
        report_kind=report_kind,
        subject_level=subject_level,
        region_short=region_short,
        filename=filename,
        source_url=resolved_url,
        published_at=pub_str,
        timeliness_status=timeliness_status,
        timeliness_note=timeliness_note,
        version_tag=sanitize_archive_segment(version_tag, "") if version_tag else "",
    )


# ---------------------------------------------------------------------------
# 3. 人工复核问题过滤、文案清洗与自适应辅助块提炼
# ---------------------------------------------------------------------------

def _strip_ignore_header(note: str) -> str:
    text = str(note or "").replace("\r\n", "\n")
    lines = text.split("\n")
    if not lines or not lines[0].startswith("忽略理由："):
        return text.strip()
    rest = 1
    if len(lines) > 1 and lines[1].startswith("说明："):
        rest = 2
    return "\n".join(lines[rest:]).strip()


def _clean_internal_markers(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    # 清理引擎内部约定后缀，替换为面向财务修改人员的表述
    cleaned = re.sub(
        r"[；;]?\s*以下原件空白格按0参与计算[：:].*$",
        "（注：表内空白单元格按 0 参与加总核对）",
        cleaned,
        flags=re.DOTALL,
    )
    cleaned = re.sub(r"依据约定[A-Za-z0-9\-]+", "", cleaned)
    cleaned = re.sub(r"\s+\n", "\n", cleaned)
    return cleaned.strip()


def _humanize_suggestion(item: Mapping[str, Any], reviewer_note: str) -> str:
    raw = str(item.get("suggestion") or "").strip()
    rule_id = str(item.get("rule_id") or "").strip().upper()
    page = item.get("page_number") or (item.get("location") or {}).get("page")
    p_hint = f"（第 {page} 页）" if isinstance(page, int) and page > 0 else ""

    # 若原 suggestion 是生硬的 "请按 CMM-XXX 规则复核..." 模板兜底，换成直白建议
    if not raw or re.match(r"^请按\s+[A-Z0-9\-]+\s+规则复核", raw):
        if rule_id in ("CMM-008", "BUD-002", "V33-112"):
            raw = f"逐项检查并删去正文/说明中残留的模板提示语、括号占位符（如 XX、由单位根据…填写），仅保留与本年度实际情况一致的唯一表述{p_hint}。"
        elif rule_id == "CMM-010":
            raw = f"对照下表所列各处位置，将整数或一位小数统一补齐至两位小数（如 .00），并为满千金额统一添加半角逗号千分位（如 1,234.56）{p_hint}。"
        elif rule_id == "CMM-011":
            raw = f"核对正文金额数字是否遗漏“万”字或混淆“元/万元”单位，按正文标准统一为“万元”并同步复核数字量级{p_hint}。"
        elif rule_id == "CMM-012":
            raw = f"核对文本中的报告年度与同比比较年度表述，确保比较语境写上一年度、其余写本报告年度，修正年份笔误{p_hint}。"
        elif rule_id in ("CMM-013",):
            raw = "对照目录页与正文各部分/小节标题，修改至编号与文字完全一致。"
        elif rule_id in ("CMM-018", "V33-236", "BUD-113"):
            raw = f"核对部门与单位身份用语（部门材料统一用“本部门”，单位材料统一用“本单位”，删去“部门（单位）”双选字样及市级套用表述）{p_hint}。"
        elif rule_id in ("CMM-019", "V33-001", "BUD-003"):
            raw = "补全封面及表头中的单位全称、报告年度和文种标识，并确保与正文一致。"
        elif rule_id in ("CMM-002", "V33-113"):
            raw = f"清理重复词语、连续标点及不配对括号，统一使用规范中文全角标点（数字与千分位逗号用半角）{p_hint}。"
        elif rule_id.startswith(("V33-24", "V33-00", "V33-23", "BUD-10", "BUD-11")):
            raw = f"对照原始记账凭证及底表复算本表“合计 = 各分项之和”，找出漏填、错行或串列单元格并修正后重新核对{p_hint}。"
        elif rule_id.startswith("V33-20") or rule_id in ("BUD-105", "BUD-119"):
            raw = "核对两张核心表格间同口径科目的对应金额，查明差异原因后同步修正表内数字。"
        elif rule_id in ("V33-251", "V33-106", "V33-222", "BUD-120"):
            raw = "逐项核对《一般公共预算财政拨款支出》表内项级科目与情况说明逐项列示，补齐漏列科目并核对金额加总一致。"
        else:
            raw = _clean_internal_markers(raw) or f"请核对原件相关表格与说明文字{p_hint}，确认一致后修订。"
    else:
        raw = _clean_internal_markers(raw)

    if reviewer_note:
        return f"{raw}\n（复核补充意见：{reviewer_note}）"
    return raw


def _make_short_spine_label(title: str, rule_id: str) -> str:
    t = str(title or "")
    mapping = [
        ("项目支出", "漏填项目支出"),
        ("死亡抚恤", "漏列项级科目"),
        ("漏列", "说明漏列科目"),
        ("小数位", "金额小数格式"),
        ("千分位", "千分位逗号格式"),
        ("格式", "数字格式规范"),
        ("同比", "同比计算复核"),
        ("基本持平", "定性表述口径"),
        ("大于", "比较方向写反"),
        ("小于", "比较方向写反"),
        ("年份", "年度表述核对"),
        ("年度", "年度表述核对"),
        ("保有量", "公车数量信息"),
        ("公务接待", "接待明细披露"),
        ("三公", "“三公”经费口径"),
        ("目录", "目录正文对照"),
        ("模板", "模板提示残留"),
        ("占位符", "模板占位未清"),
        ("名称", "单位/科目名称"),
        ("部门", "部门单位口径"),
        ("单位", "部门单位口径"),
        ("经济分类", "基本支出勾稽"),
        ("合计", "表内合计勾稽"),
        ("分项", "表内分项勾稽"),
        ("不一致", "表文口径核对"),
        ("错别字", "错漏字修订"),
        ("标点", "标点词句规范"),
        ("空表", "空表说明核对"),
    ]
    for kw, short in mapping:
        if kw in t:
            return short
    clean = re.sub(r"^[《【「]?|[》】」]?$", "", t)
    clean = re.split(r"[：:（(，。]", clean)[0].strip()
    if 2 <= len(clean) <= 8:
        return clean
    return clean[:7] if clean else (rule_id or "整改核对")


def _extract_candidate_records(status_payload: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Build id -> issue_dict lookup from issues, manual_review candidates, and tips."""
    rr = status_payload.get("review_report")
    result = status_payload.get("result")
    by_id: Dict[str, Dict[str, Any]] = {}

    def _add(raw: Any, *, bucket: str) -> None:
        if not isinstance(raw, Mapping):
            return
        item = dict(raw)
        if bucket == "manual_review" and isinstance(item.get("finding"), Mapping):
            merged = dict(item["finding"])
            for k in ("id", "title", "message", "suggestion", "page_number", "obligation_id"):
                if item.get(k) and not merged.get(k):
                    merged[k] = item[k]
            merged.setdefault("_from_bucket", "manual_review")
            item = merged
        else:
            item.setdefault("_from_bucket", bucket)
        iid = str(item.get("id") or "").strip()
        if iid and iid not in by_id:
            by_id[iid] = item

    if isinstance(rr, Mapping):
        for entry in rr.get("issues") or []:
            _add(entry, bucket="issues")
        for entry in rr.get("manual_review") or []:
            _add(entry, bucket="manual_review")
        for entry in rr.get("candidate_findings") or []:
            _add(entry, bucket="candidate")
        for entry in rr.get("tips") or []:
            _add(entry, bucket="tips")

    if not by_id and isinstance(result, Mapping):
        for key in ("rule_findings", "ai_findings"):
            for entry in result.get(key) or []:
                _add(entry, bucket=key)
        raw_issues = result.get("issues")
        if isinstance(raw_issues, list):
            for entry in raw_issues:
                _add(entry, bucket="issues")
        elif isinstance(raw_issues, Mapping):
            for entry in raw_issues.get("all") or []:
                _add(entry, bucket="issues")
            for key in ("error", "warn", "info"):
                for entry in raw_issues.get(key) or []:
                    _add(entry, bucket="issues")

    return by_id


def collect_customer_cards(
    status_payload: Mapping[str, Any],
    ctx: ExportContext,
) -> List[Dict[str, Any]]:
    """根据人工复核决定筛选并结构化所有要写入整改报告的问题与口径确认卡片。"""
    raw_by_id = _extract_candidate_records(status_payload)
    ignored_ids = {str(v) for v in (status_payload.get("ignored_issue_ids") or [])}

    rr = status_payload.get("review_report") if isinstance(status_payload.get("review_report"), Mapping) else {}
    decisions_map: Dict[str, Mapping[str, Any]] = {}
    raw_hd = status_payload.get("human_decisions")
    if isinstance(raw_hd, Mapping):
        for k, v in raw_hd.items():
            if isinstance(v, Mapping):
                decisions_map[str(v.get("issue_id") or k)] = v
    elif isinstance(raw_hd, list):
        for v in raw_hd:
            if isinstance(v, Mapping):
                iid = str(v.get("issue_id") or "")
                if iid:
                    decisions_map[iid] = v
    for v in (rr.get("human_decisions") or []):
        if isinstance(v, Mapping):
            iid = str(v.get("issue_id") or "")
            if iid and iid not in decisions_map:
                decisions_map[iid] = v

    ob_review = rr.get("obligation_review") if isinstance(rr.get("obligation_review"), Mapping) else {}
    ob_session_status = str(ob_review.get("session_status") or "").strip().lower()
    top_review_completed = str(status_payload.get("review_status") or "").strip().lower() == "completed"
    has_completed_review = ob_session_status == "completed" or top_review_completed
    has_any_decision = any(
        str(d.get("status") or "").strip() in {"confirmed", "no_issue", "needs_review", "in_package"}
        for d in decisions_map.values()
    )

    def _item_obligation_ids(it: Mapping[str, Any]) -> List[str]:
        out: List[str] = []
        raw_oids = it.get("obligation_ids")
        if isinstance(raw_oids, (list, tuple, set)):
            for raw_o in raw_oids:
                o_str = str(raw_o or "").strip()
                if o_str and o_str not in out:
                    out.append(o_str)
        single_oid = str(it.get("obligation_id") or "").strip()
        if single_oid and single_oid not in out:
            out.append(single_oid)
        return out

    def _norm_compare_txt(text_val: Any) -> str:
        return re.sub(r"[\s，,。；;：:（）()【】\[\]\"'“”‘’、\-]+", "", str(text_val or "")).lower()

    _ISSUE_TOPIC_TAGS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
        ("overseas", ("因公出国", "出国境", "团组")),
        ("vehicle", ("公务用车", "公车", "车辆", "保有量", "购置数", "运行费")),
        ("reception", ("公务接待", "接待费", "批次", "接待人数")),
        ("fund", ("政府性基金",)),
        ("capital", ("国有资本",)),
        ("personnel", ("人员经费",)),
        ("public_exp", ("公用经费",)),
    )

    _ISSUE_ELEMENT_SUBTAGS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
        ("reception_batches", ("接待批次", "批次")),
        ("reception_people", ("接待人数", "人次")),
        ("overseas_groups", ("出国团组", "团组数", "团组")),
        ("overseas_people", ("出国人数", "出访人数")),
        ("vehicle_stock", ("保有量", "实有车辆", "车辆数")),
        ("vehicle_purchase", ("购置数", "新购", "购置车辆", "购置费")),
        ("vehicle_operation", ("运行费", "运行维护")),
    )

    def _extract_topic_tags(text_norm: str) -> set[str]:
        return {
            tag
            for tag, kws in _ISSUE_TOPIC_TAGS
            if any(kw in text_norm for kw in kws)
        }

    def _extract_element_subtags(text_norm: str) -> set[str]:
        return {
            tag
            for tag, kws in _ISSUE_ELEMENT_SUBTAGS
            if any(kw in text_norm for kw in kws)
        }

    def _strip_location_only_tokens(text_val: Any) -> str:
        txt = str(text_val or "")
        txt = re.sub(r"见?第\s*\d+\s*页", " ", txt)
        txt = re.sub(r"\bp\.?\s*\d+\b", " ", txt, flags=re.IGNORECASE)
        txt = re.sub(r"页码\s*[：:]?\s*\d+", " ", txt)
        txt = re.sub(r"(?:[（(]\s*)?表\s*[一二三四五六七八九十\d]+\s*(?:[)）])?", " ", txt)
        return txt

    def _extract_num_tokens(text_val: Any) -> set[str]:
        return {
            tok.lstrip("0") or "0"
            for tok in re.findall(r"\d+(?:\.\d+)?", str(text_val or ""))
            if len(tok) >= 2
        }

    def _is_same_exported_obligation_issue(
        candidate_item: Mapping[str, Any],
        decision_rec: Mapping[str, Any],
        existing_entries: Sequence[Tuple[Dict[str, Any], bool]],
    ) -> bool:
        """仅当已有实际导出卡片能证明与当前人工决定指向同一处问题时才去重。"""
        if not existing_entries:
            return False
        cand_pages = set(_all_pages_of(candidate_item))
        raw_note = str(decision_rec.get("note") or "").strip()
        raw_ev = str(decision_rec.get("evidence_reference") or "").strip()
        note_content = _norm_compare_txt(_strip_location_only_tokens(raw_note))
        ev_content = _norm_compare_txt(_strip_location_only_tokens(raw_ev))
        cand_full_norm = _norm_compare_txt(
            f"{candidate_item.get('title') or ''} {raw_note} {raw_ev}"
        )
        cand_tags = _extract_topic_tags(cand_full_norm)
        cand_subtags = _extract_element_subtags(_norm_compare_txt(f"{raw_note} {raw_ev}"))
        cand_nums = _extract_num_tokens(_strip_location_only_tokens(f"{raw_note} {raw_ev}"))

        for existing_item, existing_is_ob in existing_entries:
            ex_pages = set(_all_pages_of(existing_item))
            # 页码仅作候选过滤：页码毫无交集必不同源；页码相同仍须核对要素或具体内容
            if cand_pages and ex_pages and not (cand_pages & ex_pages):
                continue

            ex_ev_txt = " ".join(
                str(e.get("text") or e.get("text_snippet") or e.get("quote") or "")
                for e in (existing_item.get("evidence") or [])
                if isinstance(e, Mapping)
            )
            ex_full_raw = " ".join(
                [
                    str(existing_item.get("title") or ""),
                    str(existing_item.get("message") or ""),
                    ex_ev_txt,
                ]
            )
            ex_full_norm = _norm_compare_txt(ex_full_raw)
            ex_tags = _extract_topic_tags(ex_full_norm)
            if cand_tags and ex_tags and not (cand_tags & ex_tags):
                continue

            ex_subtags = _extract_element_subtags(ex_full_norm)
            if cand_subtags and ex_subtags:
                if not (cand_subtags & ex_subtags) or bool(cand_subtags - ex_subtags):
                    continue

            ex_nums = _extract_num_tokens(_strip_location_only_tokens(ex_full_raw))
            if cand_nums and ex_nums and not (cand_nums & ex_nums):
                continue

            cand_specific_norm = note_content if raw_note else ev_content
            if existing_is_ob:
                ex_msg_norm = _norm_compare_txt(
                    _strip_location_only_tokens(existing_item.get("message") or "")
                )
                if not raw_note and not raw_ev and not ex_msg_norm:
                    return True
                if cand_specific_norm and ex_msg_norm and (
                    cand_specific_norm == ex_msg_norm
                    or cand_specific_norm in ex_msg_norm
                    or ex_msg_norm in cand_specific_norm
                ):
                    return True
                continue

            if not raw_note and not raw_ev:
                if not cand_pages or not ex_pages or bool(cand_pages & ex_pages):
                    return True
                continue

            # 人工填写了具体备注时，严禁仅因 evidence_reference 含同一页码（如“第12页”）而去重
            if raw_note:
                if len(note_content) < 4:
                    continue
                if note_content in ex_full_norm:
                    return True
                if len(ex_full_norm) >= 4:
                    cand_bigrams = {
                        note_content[i : i + 2] for i in range(len(note_content) - 1)
                    }
                    ex_bigrams = {
                        ex_full_norm[i : i + 2] for i in range(len(ex_full_norm) - 1)
                    }
                    if cand_bigrams and (len(cand_bigrams & ex_bigrams) / len(cand_bigrams)) >= 0.7:
                        return True
                continue

            if len(ev_content) < 6:
                continue
            if ev_content in ex_full_norm:
                return True
            if len(ex_full_norm) >= 6:
                cand_bigrams = {
                    ev_content[i : i + 2] for i in range(len(ev_content) - 1)
                }
                ex_bigrams = {
                    ex_full_norm[i : i + 2] for i in range(len(ex_full_norm) - 1)
                }
                if cand_bigrams and (len(cand_bigrams & ex_bigrams) / len(cand_bigrams)) >= 0.7:
                    return True
        return False

    selected: List[Tuple[str, Dict[str, Any], str]] = []  # (kind, issue, reviewer_note)
    selected_by_oid: Dict[str, List[Tuple[Dict[str, Any], bool]]] = {}

    def _record_selected(
        kind_val: str,
        it: Dict[str, Any],
        note_val: str,
        *,
        is_synthetic_ob: bool = False,
    ) -> None:
        selected.append((kind_val, it, note_val))
        for oid_val in _item_obligation_ids(it):
            selected_by_oid.setdefault(oid_val, []).append((it, is_synthetic_ob))

    for iid, item in raw_by_id.items():
        if iid in ignored_ids:
            continue
        dec = decisions_map.get(iid, {})
        dec_status = str(dec.get("status") or "").strip().lower()
        reviewer_note = _strip_ignore_header(str(dec.get("note") or ""))

        if dec_status == "no_issue":
            continue
        # 共同发现先按同一问题完成确认，再进入客户整改意见；旧建议不得自动采纳。
        if item.get("grouping_proof") and dec_status not in {"confirmed", "in_package"}:
            continue

        sev = str(item.get("severity") or "").strip().lower()
        rk = str(item.get("review_kind") or "").strip().lower()
        from_bucket = str(item.get("_from_bucket") or "")
        is_tip = from_bucket == "tips" or sev == "info"

        if has_completed_review or has_any_decision:
            if dec_status in {"confirmed", "in_package"}:
                if item.get("grouping_proof") and dec.get("adopted_suggestion"):
                    item = {**item, "suggestion": dec["adopted_suggestion"]}
                _record_selected("issue", item, reviewer_note)
            elif dec_status == "needs_review":
                _record_selected("verify", item, reviewer_note)
            elif not has_completed_review and dec_status in {"", "pending"}:
                if is_tip:
                    continue
                if rk == "manual_review" or sev == "manual_review" or from_bucket == "manual_review":
                    if is_formal_finding(item):
                        _record_selected("verify", item, reviewer_note)
                elif is_formal_finding(item):
                    _record_selected("issue", item, reviewer_note)
        else:
            if is_tip:
                continue
            if rk == "manual_review" or sev == "manual_review" or from_bucket == "manual_review":
                _record_selected("verify", item, reviewer_note)
            elif is_formal_finding(item):
                _record_selected("issue", item, reviewer_note)

    # 补充人工补核确认的问题（verified_issue），含按原文位置记录在 scope_decisions 中的决定
    res_block = status_payload.get("result") if isinstance(status_payload.get("result"), Mapping) else {}
    res_meta = res_block.get("meta") if isinstance(res_block.get("meta"), Mapping) else {}
    groups_by_scope: Dict[str, Mapping[str, Any]] = {}
    for raw_groups in (
        rr.get("unfinished_check_groups"),
        res_meta.get("unfinished_check_groups"),
    ):
        if isinstance(raw_groups, list):
            for grp in raw_groups:
                if isinstance(grp, Mapping):
                    ds = str(grp.get("decision_scope") or "").strip()
                    if ds and ds not in groups_by_scope:
                        groups_by_scope[ds] = grp

    def _build_ob_synthetic(
        *,
        oid: str,
        base_title: str,
        decision_rec: Mapping[str, Any],
        fallback_locs: List[Any],
        scope_key: str = "",
        grp: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        grp = grp or {}
        raw_locs = decision_rec.get("locations") if isinstance(decision_rec.get("locations"), list) else []
        table_refs: List[Dict[str, Any]] = [dict(loc) for loc in raw_locs if isinstance(loc, Mapping)]
        if not table_refs and grp:
            grp_role = str(
                grp.get("table_name") or grp.get("section") or grp.get("subject") or grp.get("location_label") or ""
            ).strip()
            ev_ref_txt = str(decision_rec.get("evidence_reference") or grp.get("subject") or "").strip()
            for ev in grp.get("evidence") or []:
                if isinstance(ev, Mapping):
                    ref_entry: Dict[str, Any] = {
                        "page": ev.get("page") or grp.get("page"),
                        "table": grp_role or "原件定位位置",
                    }
                    if ev.get("bbox") is not None:
                        ref_entry["bbox"] = ev.get("bbox")
                    if ev_ref_txt:
                        ref_entry["quote"] = ev_ref_txt
                    table_refs.append(ref_entry)
            if not table_refs and _to_pos_int(grp.get("page")):
                ref_entry = {"page": _to_pos_int(grp.get("page")), "table": grp_role or "原件定位位置"}
                if ev_ref_txt:
                    ref_entry["quote"] = ev_ref_txt
                table_refs.append(ref_entry)
        if not table_refs:
            table_refs = [dict(loc) for loc in fallback_locs if isinstance(loc, Mapping)]

        first_page = _to_pos_int(grp.get("page"))
        if first_page is None:
            for loc in table_refs:
                first_page = _to_pos_int(loc.get("page")) or _to_pos_int(loc.get("physical_page"))
                if first_page:
                    break

        scope_label = str(
            grp.get("subject") or grp.get("table_name") or grp.get("section") or grp.get("location_label") or ""
        ).strip()
        title_txt = base_title
        if scope_key and scope_label and scope_label not in title_txt:
            title_txt = f"{title_txt}（{scope_label}）"

        ev_text = str(decision_rec.get("evidence_reference") or "").strip()
        note_text = str(decision_rec.get("note") or "").strip()
        evidence_list: List[Dict[str, Any]] = []
        for ref in table_refs:
            if ref.get("bbox") is not None or ev_text:
                ev_item: Dict[str, Any] = {
                    "page": _to_pos_int(ref.get("page")) or _to_pos_int(ref.get("physical_page")) or first_page,
                    "text": ev_text or str(ref.get("quote") or ""),
                }
                if ref.get("bbox") is not None:
                    ev_item["bbox"] = ref.get("bbox")
                evidence_list.append(ev_item)
        if not evidence_list and ev_text:
            evidence_list.append({"page": first_page, "text": ev_text})

        loc_block: Dict[str, Any] = {"page": first_page, "table_refs": table_refs}
        if grp.get("table_name"):
            loc_block["table"] = grp.get("table_name")
        if grp.get("section"):
            loc_block["section"] = grp.get("section")

        return {
            "id": f"ob-{oid or len(selected) + 1}" + (f"-{scope_key}" if scope_key else ""),
            "rule_id": oid or "OBL-MANUAL",
            "severity": "high",
            "title": title_txt,
            "message": note_text or ev_text or "人工核对发现的问题",
            "suggestion": note_text or "请核对原件相关章节及数据并补充修正。",
            "page_number": first_page,
            "obligation_ids": [oid] if oid else [],
            **({"scope_key": scope_key} if scope_key else {}),
            "location": loc_block,
            "evidence": evidence_list,
        }

    seen_scoped_ob_keys: set[Tuple[str, str]] = set()
    for ob_item in ob_review.get("items") or []:
        if not isinstance(ob_item, Mapping):
            continue
        oid = str(ob_item.get("obligation_id") or "").strip()
        base_title = str(ob_item.get("title") or oid or "人工复核确认问题").strip()
        locs = ob_item.get("locations") if isinstance(ob_item.get("locations"), list) else []
        scoped = ob_item.get("scope_decisions") if isinstance(ob_item.get("scope_decisions"), Mapping) else {}
        has_any_scoped_decision = any(
            isinstance(sdec, Mapping) and str(sdec.get("decision") or "").strip()
            for sdec in scoped.values()
        )
        if has_any_scoped_decision:
            for scope_key, sdec in sorted(scoped.items(), key=lambda kv: str(kv[0])):
                if not isinstance(sdec, Mapping):
                    continue
                if str(sdec.get("decision") or "").strip() != "verified_issue":
                    continue
                scope_str = str(scope_key).strip()
                pair = (oid, scope_str)
                if pair in seen_scoped_ob_keys:
                    continue
                seen_scoped_ob_keys.add(pair)
                synthetic = _build_ob_synthetic(
                    oid=oid,
                    base_title=base_title,
                    decision_rec=sdec,
                    fallback_locs=locs,
                    scope_key=scope_str,
                    grp=groups_by_scope.get(scope_str),
                )
                _record_selected("issue", synthetic, "", is_synthetic_ob=True)
            continue

        if str(ob_item.get("decision") or "").strip() != "verified_issue":
            continue
        synthetic = _build_ob_synthetic(
            oid=oid,
            base_title=base_title,
            decision_rec=ob_item,
            fallback_locs=locs,
        )
        if oid and _is_same_exported_obligation_issue(
            synthetic, ob_item, selected_by_oid.get(oid, [])
        ):
            continue
        _record_selected("issue", synthetic, "", is_synthetic_ob=True)

    # 排序：问题卡片按严重度+页码排前，口径确认放后面
    sev_rank = {"critical": 0, "fatal": 0, "error": 0, "high": 1, "warn": 2, "warning": 2, "medium": 2, "low": 3}

    def sort_key(pair: Tuple[str, Dict[str, Any], str]) -> Tuple[int, int, int, str]:
        kind, it, _ = pair
        kind_ord = 0 if kind == "issue" else 1
        s_ord = sev_rank.get(str(it.get("severity") or "").lower(), 4)
        p = _primary_page_of(it) or 9999
        return (kind_ord, s_ord, p, str(it.get("id") or ""))

    selected.sort(key=sort_key)

    issue_idx = 0
    verify_idx = 0
    cards: List[Dict[str, Any]] = []
    for kind, item, reviewer_note in selected:
        if kind == "issue":
            issue_idx += 1
            cid = f"问题 {issue_idx:02d}"
            badge_compact = f"问题{issue_idx:02d}"
            nav_num = f"{issue_idx:02d}"
        else:
            verify_idx += 1
            cid = f"口径确认 {verify_idx:02d}"
            badge_compact = f"确认{verify_idx:02d}"
            nav_num = f"确认{verify_idx:02d}"

        title = _clean_internal_markers(str(item.get("title") or "待修改事项"))
        if item.get("review_issue_number"):
            title = f"【{item['review_issue_number']}】{title}"
        short = _make_short_spine_label(title, str(item.get("rule_id") or ""))
        nav_label = f"{nav_num}  {short}"
        pages = _all_pages_of(item)
        loc_str = _format_loc_line(pages, item)
        desc = _clean_internal_markers(str(item.get("message") or title))
        advice = _humanize_suggestion(item, reviewer_note)

        cards.append(
            {
                "id": cid,
                "badge_compact": badge_compact,
                "short": short,
                "nav_label": nav_label,
                "kind": kind,
                "title": title,
                "loc": loc_str,
                "pages": pages,
                "primary_page": pages[0] if pages else None,
                "desc": desc,
                "advice": advice,
                "raw_issue": item,
                "subtable_occ": _build_occurrences_subtable(item),
                "diff": None if _build_occurrences_subtable(item) else _build_diff_pair(item),
                "shots": [],
                "anchors": [],  # 供红框定位 PDF 使用的原始坐标列表
            }
        )

    return cards


def _to_pos_int(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    try:
        n = int(val)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _primary_page_of(item: Mapping[str, Any]) -> Optional[int]:
    p = _to_pos_int(item.get("page_number")) or _to_pos_int(item.get("page"))
    if p:
        return p
    loc = item.get("location") if isinstance(item.get("location"), Mapping) else {}
    p = _to_pos_int(loc.get("page"))
    if p:
        return p
    for ref in (loc.get("table_refs") or []) + (item.get("evidence") or []):
        if isinstance(ref, Mapping):
            rp = _to_pos_int(ref.get("page")) or _to_pos_int(ref.get("physical_page"))
            if rp:
                return rp
    return None


def _all_pages_of(item: Mapping[str, Any]) -> List[int]:
    pages: set[int] = set()
    p0 = _to_pos_int(item.get("page_number")) or _to_pos_int(item.get("page"))
    if p0:
        pages.add(p0)
    loc = item.get("location") if isinstance(item.get("location"), Mapping) else {}
    p_loc = _to_pos_int(loc.get("page"))
    if p_loc:
        pages.add(p_loc)
    raw_pages = loc.get("pages")
    if isinstance(raw_pages, (list, tuple)):
        for rp in raw_pages:
            v = _to_pos_int(rp)
            if v:
                pages.add(v)
    for ref in (loc.get("table_refs") or []) + (item.get("evidence") or []):
        if isinstance(ref, Mapping):
            v = _to_pos_int(ref.get("page")) or _to_pos_int(ref.get("physical_page"))
            if v:
                pages.add(v)
    return sorted(pages)


def _format_loc_line(pages: List[int], item: Mapping[str, Any]) -> str:
    if not pages:
        p_txt = "全文结构核查"
    elif len(pages) == 1:
        p_txt = f"第 {pages[0]} 页"
    elif len(pages) <= 4:
        p_txt = "第 " + "、".join(str(p) for p in pages) + " 页"
    else:
        p_txt = f"第 {pages[0]}–{pages[-1]} 页（共 {len(pages)} 页）"

    loc = item.get("location") if isinstance(item.get("location"), Mapping) else {}
    cat_bits = [
        str(loc.get("table") or "").strip(),
        str(loc.get("section") or "").strip(),
    ]
    refs = loc.get("table_refs") if isinstance(loc.get("table_refs"), list) else []
    for ref in refs[:2]:
        if isinstance(ref, Mapping):
            for k in ("table", "section"):
                s = str(ref.get(k) or "").strip()
                if s and s not in cat_bits:
                    cat_bits.append(s)
    cat = " / ".join([b for b in cat_bits if b][:2])
    if cat:
        return f"{p_txt} ｜ {cat}"
    occ = loc.get("occurrences")
    if isinstance(occ, int) and occ > 1:
        return f"{p_txt} ｜ 全文共 {occ} 处"
    return p_txt


def _build_occurrences_subtable(item: Mapping[str, Any]) -> Optional[List[Tuple[str, str, str, str]]]:
    """当问题关联 3 处以上局部明细（如全篇小数位/千分位格式问题）时生成逐处定位清单。"""
    loc = item.get("location") if isinstance(item.get("location"), Mapping) else {}
    refs = loc.get("table_refs") if isinstance(loc.get("table_refs"), list) else []
    valid_refs = [r for r in refs if isinstance(r, Mapping)]
    if len(valid_refs) < 3:
        return None
    rows: List[Tuple[str, str, str, str]] = []
    for ref in valid_refs[:18]:
        pg = _to_pos_int(ref.get("page")) or _to_pos_int(ref.get("physical_page"))
        p_str = f"第 {pg} 页" if pg else "待定位"
        sec = (
            str(ref.get("table") or ref.get("section") or ref.get("subject") or ref.get("field") or "")
            .replace("\n", " ")
            .strip()
        )
        if not sec:
            role = str(ref.get("role") or "").strip()
            sec = "正文/表格出现位置" if role in ("", "occurrence") else role
        quote = (
            str(ref.get("quote") or ref.get("span") or ref.get("text") or ref.get("text_snippet") or "")
            .replace("\n", " ")
            .strip()
        )
        val = ref.get("value")
        old_str = quote or (str(val) if val not in (None, "") else "见对应页红框")
        hint = _infer_fix_hint(old_str, str(item.get("rule_id") or ""))
        rows.append((p_str, sec[:30], old_str[:46], hint))
    return rows or None


def _infer_fix_hint(old_text: str, rule_id: str) -> str:
    rid = rule_id.upper()
    if rid == "CMM-010":
        if re.search(r"\b\d{4,}\.\d{2}\b", old_text):
            return "补半角逗号千分位（如 1,234.56）"
        if "%" in old_text:
            return "百分比统一保留两位小数（如 100.00%）"
        return "金额统一保留两位小数并规范千分位"
    if rid == "CMM-011":
        return "补全“万元”单位并核对量级"
    if rid == "CMM-008":
        return "按实际情况补充或删去模板残留"
    if rid in ("CMM-018", "V33-236", "BUD-113"):
        return "按部门/单位口径统一用语"
    return "按规范口径修正对应位置"


def _build_diff_pair(item: Mapping[str, Any]) -> Optional[Tuple[str, str]]:
    """对存在明确对照文本的单/双处问题生成红绿对照块。"""
    loc = item.get("location") if isinstance(item.get("location"), Mapping) else {}
    refs = [r for r in (loc.get("table_refs") or []) if isinstance(r, Mapping)]
    ev_list = [e for e in (item.get("evidence") or []) if isinstance(e, Mapping)]

    quotes: List[str] = []
    for ref in refs[:2]:
        q = str(
            ref.get("quote") or ref.get("span") or ref.get("text") or ref.get("text_snippet") or ""
        ).replace("\n", " ").strip()
        role = str(ref.get("role") or "").strip()
        pg = _to_pos_int(ref.get("page")) or _to_pos_int(ref.get("physical_page"))
        val = ref.get("value")
        if q:
            prefix = f"第{pg}页" + (f"({role})" if role and role != "occurrence" else "")
            quotes.append(f"{prefix}：{q[:68]}" if prefix else q[:68])
        elif val not in (None, ""):
            prefix = f"第{pg}页" + (f" {ref.get('table') or ref.get('subject') or ''}".rstrip())
            quotes.append(f"{prefix}：{val}")

    if not quotes and ev_list:
        for ev in ev_list[:2]:
            q = str(ev.get("text") or ev.get("text_snippet") or ev.get("quote") or "").replace("\n", " ").strip()
            pg = _to_pos_int(ev.get("page"))
            if q:
                quotes.append(f"第{pg}页：{q[:72]}" if pg else q[:72])

    if not quotes:
        return None
    old_txt = "\n".join(quotes)
    new_txt = _humanize_suggestion(item, "")
    return (old_txt, new_txt)


# ---------------------------------------------------------------------------
# 4. PyMuPDF 高清红框截图裁切 & 坐标锚点采集
# ---------------------------------------------------------------------------

def _valid_bbox(raw: Any) -> Optional[pymupdf.Rect]:
    if isinstance(raw, pymupdf.Rect):
        return raw if raw.x1 > raw.x0 and raw.y1 > raw.y0 else None
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x0, y0, x1, y1 = [float(v) for v in raw]
    except (TypeError, ValueError):
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    return pymupdf.Rect(x0, y0, x1, y1)


_GENERIC_CTX_LABELS = frozenset(
    {
        "",
        "occurrence",
        "原件定位位置",
        "原件原文位置",
        "正文",
        "表格",
        "说明",
        "摘要",
        "合计",
        "总计",
    }
)


def _compact_norm(val: Any) -> str:
    return re.sub(r"\s+", "", str(val or "")).strip()


def _extract_row_context_tokens(*sources: Optional[Mapping[str, Any]], exclude: str = "") -> List[str]:
    """从结构化字段提取同行消歧词元（科目编码/名称/行标签等），忽略纯金额与泛称。"""
    tokens: List[str] = []
    seen: set[str] = set()
    excl_norm = _compact_norm(exclude)

    def _add(raw_val: Any) -> None:
        text = str(raw_val or "").strip()
        if not text:
            return
        for part in re.split(r"[\s,，;；/｜|()（）【】]+", text):
            tok = _compact_norm(part)
            if len(tok) < 2 or tok in _GENERIC_CTX_LABELS or tok == excl_norm:
                continue
            # 跳过纯金额/百分比数字（带小数、千分位、百分号或过短纯数字），保留 3+ 位预算科目编码（如 302 / 30211 / 2012802）
            if re.fullmatch(r"\d+(?:,\d{3})*(?:\.\d+)?%?", tok) and (
                "." in tok or "," in tok or "%" in tok or len(tok) < 3
            ):
                continue
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)

    for src in sources:
        if not isinstance(src, Mapping):
            continue
        for key in (
            "subject_code",
            "account_code",
            "item_code",
            "code",
            "subject",
            "subject_name",
            "account",
            "row_label",
            "item_name",
            "label",
            "field",
        ):
            _add(src.get(key))
    return tokens


def _disambiguate_rects_by_row(
    page: pymupdf.Page,
    rects: Sequence[pymupdf.Rect],
    context_tokens: Sequence[str],
) -> Optional[pymupdf.Rect]:
    """当同页存在多个候选坐标时，仅在同行上下文能唯一锁定一处时返回，否则返回 None。"""
    norm_tokens = [tok for tok in (_compact_norm(t) for t in context_tokens) if len(tok) >= 2]
    if not norm_tokens or len(rects) <= 1:
        return None

    words = page.get_text("words") or []
    scored: List[Tuple[int, pymupdf.Rect]] = []
    for r in rects:
        row_chunks = [
            w
            for w in words
            if (r.y0 - 2.5) <= ((float(w[1]) + float(w[3])) / 2.0) <= (r.y1 + 2.5)
        ]
        row_chunks.sort(key=lambda w: (round(float(w[1]), 1), float(w[0])))
        row_txt = _compact_norm("".join(str(w[4]) for w in row_chunks))
        if not row_txt:
            clip = pymupdf.Rect(
                page.rect.x0,
                max(page.rect.y0, r.y0 - 2.0),
                page.rect.x1,
                min(page.rect.y1, r.y1 + 2.0),
            )
            row_txt = _compact_norm(page.get_text("text", clip=clip) or "")
        if not row_txt:
            continue
        score = sum(1 for tok in norm_tokens if tok in row_txt)
        if score > 0:
            scored.append((score, r))

    if not scored:
        return None
    best_score = max(s for s, _ in scored)
    top_matches = [r for s, r in scored if s == best_score]
    if len(top_matches) == 1:
        return top_matches[0]
    return None


def _normalize_numeric_boundary(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace("−", "-")


def _page_character_lines(page: pymupdf.Page) -> Iterable[List[Tuple[float, float, float, float, str]]]:
    try:
        raw = page.get_text("rawdict") or {}
    except Exception:
        return
    for block in raw.get("blocks") or []:
        if not isinstance(block, Mapping) or block.get("type", 0) != 0:
            continue
        for line in block.get("lines") or []:
            if not isinstance(line, Mapping):
                continue
            chars = []
            for span in line.get("spans") or []:
                if not isinstance(span, Mapping):
                    continue
                for ch in span.get("chars") or []:
                    if not isinstance(ch, Mapping):
                        continue
                    c = str(ch.get("c") or "")
                    bbox = ch.get("bbox")
                    if not c or not bbox or len(bbox) != 4:
                        continue
                    chars.append(
                        (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]), _normalize_numeric_boundary(c))
                    )
            if chars:
                yield chars


def _extract_page_char_boxes(page: pymupdf.Page) -> List[Tuple[float, float, float, float, str]]:
    """保留 PDF 字符间的空格，避免把同一行的两个金额当成一个数。"""
    return [char for line in _page_character_lines(page) for char in line]


def _filter_rects_by_numeric_boundaries(
    page: pymupdf.Page,
    rects: Sequence[pymupdf.Rect],
    needle: str,
) -> List[pymupdf.Rect]:
    """剔除只命中另一更长数值子串（如用 210.25 框住 1210.25 或 210.250）的矩形；区分千分位逗号/小数点与正文标点。"""
    cleaned = _normalize_numeric_boundary(str(needle or "")).strip()
    if not cleaned or not rects:
        return list(rects)
    starts_num = bool(re.match(r"^[+-]?\d", cleaned))
    ends_num = bool(re.search(r"\d$", cleaned))
    if not (starts_num or ends_num):
        return list(rects)

    char_boxes = _extract_page_char_boxes(page)
    words = page.get_text("words") or []
    compact_needle = re.sub(r"\s+", "", cleaned)
    is_pure_number = bool(re.fullmatch(r"[+-]?\d[\d,]*(?:\.\d+)?", compact_needle))
    signed_start = compact_needle.startswith(("+", "-"))
    unsigned_needle = compact_needle.lstrip("+-")
    is_3digit_leading = bool(re.match(r"^\d{3}(?!\d)", unsigned_needle))
    has_decimal = "." in unsigned_needle

    word_boundary_re: Optional[re.Pattern[str]] = None
    if is_pure_number:
        if signed_start:
            left_guard = r"(?<!\d)"
        else:
            left_comma_guard = r"(?<!\d,)" if is_3digit_leading else ""
            left_guard = rf"(?<![\d+-]){left_comma_guard}(?<!\d\.)"
        if has_decimal:
            right_guard = r"(?!\d)(?!\.\d)"
        else:
            right_guard = r"(?!\d)(?!\.\d)(?!,\d{3}(?!\d))"
        word_boundary_re = re.compile(
            left_guard + re.escape(compact_needle) + right_guard
        )

    accepted: List[pymupdf.Rect] = []
    for r in rects:
        h = max(1.0, float(r.y1 - r.y0))
        max_gap = max(2.5, 0.45 * h)
        reject = False

        if char_boxes:
            same_line_chars = [
                cb
                for cb in char_boxes
                if (r.y0 - 2.0) <= ((cb[1] + cb[3]) / 2.0) <= (r.y1 + 2.0)
            ]
            if starts_num:
                left_chars = sorted(
                    (cb for cb in same_line_chars if ((cb[0] + cb[2]) / 2.0) < r.x0),
                    key=lambda cb: cb[2],
                )
                left_rev: List[str] = []
                cursor_x0 = float(r.x0)
                for cb in reversed(left_chars):
                    if (cursor_x0 - float(cb[2])) > max_gap:
                        break
                    left_rev.append(str(cb[4]))
                    cursor_x0 = float(cb[0])
                    if len(left_rev) >= 6:
                        break
                left_ctx = "".join(reversed(left_rev))
                if left_ctx:
                    if left_ctx[-1].isdigit():
                        reject = True
                    elif not signed_start and left_ctx.endswith(("-", "+")):
                        reject = True
                    elif not signed_start and re.search(r"\d\.$", left_ctx):
                        reject = True
                    elif (
                        not signed_start
                        and is_3digit_leading
                        and re.search(r"\d,$", left_ctx)
                    ):
                        reject = True
            if not reject and ends_num:
                right_chars = sorted(
                    (cb for cb in same_line_chars if ((cb[0] + cb[2]) / 2.0) > r.x1),
                    key=lambda cb: cb[0],
                )
                right_fwd: List[str] = []
                cursor_x1 = float(r.x1)
                for cb in right_chars:
                    if (float(cb[0]) - cursor_x1) > max_gap:
                        break
                    right_fwd.append(str(cb[4]))
                    cursor_x1 = float(cb[2])
                    if len(right_fwd) >= 6:
                        break
                right_ctx = "".join(right_fwd)
                if right_ctx:
                    if right_ctx[0].isdigit():
                        reject = True
                    elif re.match(r"^\.\d", right_ctx):
                        reject = True
                    elif not has_decimal and re.match(r"^,\d{3}(?!\d)", right_ctx):
                        reject = True

        if not reject and word_boundary_re is not None:
            overlapping_words = [
                _normalize_numeric_boundary(str(w[4]))
                for w in words
                if float(w[0]) < (r.x1 + 1.0)
                and float(w[2]) > (r.x0 - 1.0)
                and float(w[1]) < (r.y1 + 1.0)
                and float(w[3]) > (r.y0 - 1.0)
            ]
            # 若存在包含目标数字且字面更长的重叠词（如 "1210.25"），必须至少有一个完整边界匹配
            candidate_words = [wt for wt in overlapping_words if compact_needle in wt]
            if candidate_words and not any(word_boundary_re.search(wt) for wt in candidate_words):
                reject = True

        if not reject:
            accepted.append(r)
    return accepted


def _search_page_bbox(
    page: pymupdf.Page,
    quote: str,
    *,
    context_tokens: Sequence[str] = (),
) -> Optional[pymupdf.Rect]:
    q = re.sub(r"\s+", " ", str(quote or "")).strip()
    if len(q) < 2:
        return None

    # 从较完整的原文片段自身拆分辅助同行词（如 "30211 差旅费 210.25"），供跨列拆分搜尾段时消歧
    self_tokens = _extract_row_context_tokens({"label": q}, exclude=q)
    merged_tokens: List[str] = []
    for t in list(context_tokens) + self_tokens:
        tn = _compact_norm(t)
        if tn and tn not in merged_tokens:
            merged_tokens.append(tn)

    exact_matches = page.search_for(q)
    if exact_matches:
        rects = _filter_rects_by_numeric_boundaries(page, exact_matches, q)
        if len(rects) == 1:
            return rects[0]
        amount_line, _, unit_line = quote.strip().rpartition("\n")
        if re.search(r"\d$", amount_line.rstrip()) and re.fullmatch(r"(?:万|亿)?元[，,。；;]?", unit_line.strip()):
            # 完整引文已命中两行，只在该命中内定位金额行，避免全页搜索裸数字。
            amount_text = re.sub(r"\s+", " ", amount_line).strip()
            amount_hits = _filter_rects_by_numeric_boundaries(page, page.search_for(amount_text), amount_text)
            matching_amounts = [hit for hit in amount_hits if hit in rects]
            if len(matching_amounts) == 1:
                return matching_amounts[0]
        return _disambiguate_rects_by_row(page, rects, merged_tokens) if rects else None

    # 仅在完整文本未命中（如表格跨列空格/换行截断）时再尝试局部片段，依然禁止在多处命中时盲取首项
    sub_candidates: List[str] = []
    if len(q) > 22:
        sub_candidates.append(q[:22])
    if len(q) > 12:
        sub_candidates.append(q[-16:])
    for cand in sub_candidates:
        cand_clean = cand.strip()
        if len(cand_clean) < 2:
            continue
        sub_rects = _filter_rects_by_numeric_boundaries(
            page, page.search_for(cand_clean), cand_clean
        )
        if not sub_rects:
            continue
        if len(sub_rects) == 1:
            return sub_rects[0]
        hit = _disambiguate_rects_by_row(page, sub_rects, merged_tokens)
        if hit is not None:
            return hit
        return None
    return None


def _compact_pdf_quote(text: str) -> str:
    return _compact_norm(_normalize_numeric_boundary(text))


@dataclass
class _PageQuoteIndex:
    text: str
    glyphs: List[Tuple[int, pymupdf.Rect]]

    @classmethod
    def from_page(cls, page: pymupdf.Page) -> "_PageQuoteIndex":
        text = []
        glyphs = []
        for line_no, line in enumerate(_page_character_lines(page)):
            for x0, y0, x1, y1, glyph in line:
                normalized = _compact_norm(glyph)
                text.append(normalized)
                glyphs.extend([(line_no, pymupdf.Rect(x0, y0, x1, y1))] * len(normalized))
        return cls("".join(text), glyphs)

    def locate(self, quote: str, anchor: str, offset: Any) -> List[pymupdf.Rect]:
        context = _compact_pdf_quote(quote)
        target = _compact_pdf_quote(anchor)
        if not context or not target:
            return []
        start = self.text.find(context)
        if start < 0 or self.text.find(context, start + 1) >= 0:
            return []
        if type(offset) is not int or offset < 0 or not context.startswith(target, offset):
            # 旧快照的引文可能经过裁剪。偏移失效时只接受引文内唯一的目标。
            offset = context.find(target)
            if offset < 0 or context.find(target, offset + 1) >= 0:
                return []

        # 完整引文只负责确认位置，按字形取实际金额/占比，避免合并或错选相邻行。
        by_line: Dict[int, pymupdf.Rect] = {}
        line_text: Dict[int, str] = {}
        glyphs = self.glyphs[start + offset:start + offset + len(target)]
        for char, (line, glyph) in zip(target, glyphs, strict=True):
            by_line[line] = by_line[line] | glyph if line in by_line else glyph
            line_text[line] = line_text.get(line, "") + char
        if len(by_line) > 1 and re.search(r"\d", target):
            # 同页独占一行的标签或单位仍保留在引文，金额框以数值所在行为准。
            return [rect for line, rect in by_line.items() if re.search(r"\d", line_text[line])]
        return list(by_line.values())


def _legacy_report_anchor(rule_id: str, role: str, quote: str) -> str:
    """旧快照缺少定位片段时，从有业务含义的引文中提取数值。"""
    if not quote:
        return ""
    normalized = _compact_pdf_quote(quote)
    if rule_id == "CMM-020" and role == "跨页占比项":
        shares = re.findall(r"占[^%,;。\d]{0,14}\d+(?:\.\d+)?%", normalized)
        return shares[0] if len(shares) == 1 else ""
    if rule_id == "CMM-024":
        if role == "跨页构成项":
            match = re.match(r"(?:[\d,.]*万)?元[,。;]?", normalized)
        else:
            match = re.search(r"(?:本年(?:收入|支出)合计|(?:收入|支出)(?:总)?预算|财政拨款支出预算)"
                              r"(?:为|共|合计)?\d[\d,.]*万元", normalized)
        return match.group() if match else ""
    return ""


def _collect_item_anchors(src_doc: pymupdf.Document, item: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Collect normalized [(page_1based, Rect, caption_role, quote)] for cropping and PDF highlights."""
    anchors: List[Dict[str, Any]] = []
    seen_keys: set[Tuple[int, int, int]] = set()
    page_count = src_doc.page_count
    quote_indexes: Dict[int, _PageQuoteIndex] = {}
    refs_with_anchors: set[Tuple[int, str]] = set()
    rule_id = str(item.get("rule_id") or "")

    def _push(
        pg_raw: Any,
        bbox_raw: Any,
        quote_raw: Any,
        caption: str,
        ctx_tokens: Sequence[str] = (),
        anchor_text: str = "",
        anchor_offset: Any = None,
        anchor_bbox: Any = None,
    ) -> None:
        pg = _to_pos_int(pg_raw)
        if not pg or pg > page_count:
            return
        quote = str(quote_raw or "").strip()
        if anchor_text:
            refs_with_anchors.add((pg, _compact_pdf_quote(quote)))
        else:
            anchor_text = _legacy_report_anchor(rule_id, caption, quote)
        verified_anchor = _valid_bbox(anchor_bbox)
        if verified_anchor is not None:
            # 同页表文的绘制顺序可能不同于阅读顺序。先按原文位置选中金额，再用导出引擎的字框绘制。
            hits = [rect for rect in src_doc[pg - 1].search_for(anchor_text)
                    if verified_anchor.contains((rect.tl + rect.br) / 2)]
            rects = hits if len(hits) == 1 else [verified_anchor]
        elif anchor_text:
            if pg not in quote_indexes:
                quote_indexes[pg] = _PageQuoteIndex.from_page(src_doc[pg - 1])
            rects = quote_indexes[pg].locate(quote, anchor_text, anchor_offset)
        else:
            rect = _valid_bbox(bbox_raw)
            if rect is None and quote:
                rect = _search_page_bbox(src_doc[pg - 1], quote, context_tokens=ctx_tokens)
            rects = [rect] if rect is not None else []
        for rect in rects:
            dedup_k = (pg, int(rect.x0 // 4), int(rect.y0 // 4))
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)
            anchors.append({"page": pg, "rect": rect, "caption": caption, "quote": quote})

    loc = item.get("location") if isinstance(item.get("location"), Mapping) else {}
    has_explicit_evidence = False
    for ref in loc.get("table_refs") or []:
        if not isinstance(ref, Mapping):
            continue
        pg = ref.get("page") or ref.get("physical_page")
        role = str(ref.get("table") or ref.get("section") or ref.get("role") or "").strip()
        if role in ("", "occurrence"):
            role = "原件定位位置"
        quote_txt = ref.get("quote") or ref.get("span") or ref.get("text") or ref.get("text_snippet")
        if quote_txt in (None, "") and ref.get("value") not in (None, ""):
            quote_txt = str(ref.get("value"))
        if quote_txt or ref.get("bbox") is not None:
            has_explicit_evidence = True
        ctx_tokens = _extract_row_context_tokens(ref, loc, item, exclude=str(quote_txt or ""))
        verified_anchor = (ref.get("anchor_bbox") if rule_id == "CMM-024" and ref.get("source_method") == "native_text"
                           and ref.get("location_level") == "exact_span" and ref.get("verification_status") == "verified"
                           else None)
        _push(pg, ref.get("bbox"), quote_txt, role, ctx_tokens,
              anchor_text=str(ref.get("anchor_text") or ""), anchor_offset=ref.get("anchor_offset"),
              anchor_bbox=verified_anchor)

    for ev in item.get("evidence") or []:
        if not isinstance(ev, Mapping):
            continue
        pg = ev.get("page") or ev.get("physical_page")
        role = str(ev.get("role") or "").strip() or "原件原文位置"
        quote_txt = ev.get("text") or ev.get("text_snippet") or ev.get("quote")
        if (_to_pos_int(pg), _compact_pdf_quote(str(quote_txt or ""))) in refs_with_anchors:
            continue
        if quote_txt or ev.get("bbox") is not None:
            has_explicit_evidence = True
        ctx_tokens = _extract_row_context_tokens(ev, loc, item, exclude=str(quote_txt or ""))
        _push(pg, ev.get("bbox"), quote_txt, role, ctx_tokens)

    top_pg = item.get("page_number") or loc.get("page")
    top_bbox = _valid_bbox(item.get("bbox"))
    if top_bbox is not None:
        _push(top_pg, top_bbox, item.get("title"), "原件定位位置")
    elif not anchors and not has_explicit_evidence:
        top_tokens = _extract_row_context_tokens(loc, item, exclude=str(item.get("title") or ""))
        _push(top_pg, None, item.get("title"), "原件定位位置", top_tokens)
    return anchors


def _render_crop_png(
    page: pymupdf.Page,
    highlight_rects: Sequence[pymupdf.Rect],
    *,
    is_amber: bool,
    wide: bool,
) -> Optional[Tuple[bytes, int, int]]:
    if not highlight_rects:
        return None

    pr = page.rect
    # 原文检索和画框用未旋转坐标，get_pixmap 的 clip 用显示方向的坐标。
    frames = [r + (-2.0, -1.5, 2.0, 1.5) for r in highlight_rects]
    rotation = page.rotation_matrix
    union = frames[0] * rotation
    for rect in frames[1:]:
        union |= rect * rotation
    union &= pr
    if union.is_empty:
        return None

    # 尽量展示完整行/表格左右内容，同时保证上下各留 38~56pt 上下文
    crop_x0 = max(pr.x0 + 14.0, min(union.x0 - 36.0, pr.x0 + pr.width * 0.06))
    crop_x1 = min(pr.x1 - 14.0, max(union.x1 + 36.0, pr.x1 - pr.width * 0.06))
    if crop_x1 - crop_x0 < 240.0:
        cx = (union.x0 + union.x1) / 2.0
        half_w = min(pr.width * 0.45, 220.0)
        crop_x0 = max(pr.x0 + 12.0, cx - half_w)
        crop_x1 = min(pr.x1 - 12.0, cx + half_w)

    pad_y = 44.0 if wide else 52.0
    crop_y0 = max(pr.y0 + 10.0, union.y0 - pad_y)
    crop_y1 = min(pr.y1 - 10.0, union.y1 + pad_y)
    cw = max(80.0, crop_x1 - crop_x0)
    max_h = cw * (0.48 if wide else 0.66)
    min_h = cw * (0.20 if wide else 0.28)
    if crop_y1 - crop_y0 > max_h:
        cy = (union.y0 + union.y1) / 2.0
        crop_y0 = max(pr.y0 + 10.0, min(union.y0 - 20.0, cy - max_h / 2.0))
        crop_y1 = min(pr.y1 - 10.0, crop_y0 + max_h)
    elif crop_y1 - crop_y0 < min_h:
        extra = (min_h - (crop_y1 - crop_y0)) / 2.0
        crop_y0 = max(pr.y0 + 10.0, crop_y0 - extra)
        crop_y1 = min(pr.y1 - 10.0, crop_y1 + extra)

    # 留白与高度限制只影响上下文，不能裁掉原文红框。
    clip = (pymupdf.Rect(crop_x0, crop_y0, crop_x1, crop_y1) | (union + (-1, -1, 1, 1))) & pr
    color = (0.72, 0.45, 0.08) if is_amber else (0.82, 0.14, 0.14)
    shape = page.new_shape()
    for rect in frames:
        shape.draw_rect(rect)
    shape.finish(color=color, fill=color, fill_opacity=0.10, width=1.6)
    shape.commit(overlay=True)

    pix = page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0), clip=clip, alpha=False)
    png_bytes = pix.tobytes("png")
    w, h = struct.unpack(">II", png_bytes[16:24])
    return (png_bytes, w, h)


def populate_card_screenshots(
    cards: List[Dict[str, Any]],
    source_pdf_path: Optional[Path],
    ctx: ExportContext,
) -> None:
    """在内存副本上绘制红框并裁出每张问题卡的原件高清截图，不改动磁盘原 PDF。"""
    if not source_pdf_path or not source_pdf_path.exists():
        return

    src_doc = pymupdf.open(str(source_pdf_path))
    try:
        # 先在干净原件上采集坐标
        for card in cards:
            card["anchors"] = _collect_item_anchors(src_doc, card["raw_issue"])

        # 再分别按卡片在临时页上画框并截图（为免前题红框污染后题，按页分组或使用独立克隆页）
        pdf_link_base = ctx.source_url if (ctx.source_url and ctx.source_url.lower().endswith(".pdf")) else None
        for card in cards:
            anchors: List[Dict[str, Any]] = card["anchors"]
            if not anchors:
                continue
            is_amber = card["kind"] != "issue"

            # 按页聚集定位框
            by_page: Dict[int, List[Dict[str, Any]]] = {}
            for a in anchors:
                by_page.setdefault(a["page"], []).append(a)

            distinct_clusters: List[Tuple[int, List[Dict[str, Any]]]] = []
            ordered_pages = sorted(by_page.keys())
            issue_rule = str(card["raw_issue"].get("rule_id") or "").upper()
            if len(ordered_pages) >= 2 and issue_rule in {"CMM-020", "CMM-024"}:
                for pg in ordered_pages:
                    page_anchors = sorted(by_page[pg], key=lambda anchor: anchor["rect"].y0)
                    # 同页各分项距离过远时另裁一张，避免截图把红框裁掉。
                    cluster: List[Dict[str, Any]] = []
                    for anchor in page_anchors:
                        if not cluster or anchor["rect"].y1 - cluster[0]["rect"].y0 > 150.0:
                            cluster = []
                            distinct_clusters.append((pg, cluster))
                        cluster.append(anchor)
            elif len(ordered_pages) >= 2:
                distinct_clusters.append((ordered_pages[0], by_page[ordered_pages[0]]))
                distinct_clusters.append((ordered_pages[1], by_page[ordered_pages[1]]))
            else:
                pg = ordered_pages[0]
                page_anchors = sorted(by_page[pg], key=lambda x: x["rect"].y0)
                if len(page_anchors) >= 2 and abs(page_anchors[-1]["rect"].y0 - page_anchors[0]["rect"].y0) > 150.0:
                    distinct_clusters.append((pg, [page_anchors[0]]))
                    distinct_clusters.append((pg, [page_anchors[-1]]))
                else:
                    distinct_clusters.append((pg, page_anchors))

            wide = len(distinct_clusters) == 1
            shots = []
            for pg, cluster in distinct_clusters:
                # 打开轻量单页内存副本以免互相污染标注
                temp_doc = pymupdf.open()
                try:
                    temp_doc.insert_pdf(src_doc, from_page=pg - 1, to_page=pg - 1)
                    cropped = _render_crop_png(
                        temp_doc[0],
                        [c["rect"] for c in cluster],
                        is_amber=is_amber,
                        wide=wide,
                    )
                finally:
                    temp_doc.close()
                if cropped is None:
                    continue
                cap_role = cluster[0]["caption"]
                yr_prefix = f"{ctx.fiscal_year}年 · " if ctx.fiscal_year else ""
                url_suffix = "（点击打开官网原页）" if pdf_link_base else ""
                lbl = f"{yr_prefix}第 {pg} 页 · {cap_role}{url_suffix}"
                url = f"{pdf_link_base}#page={pg}" if pdf_link_base else ""
                shots.append((lbl, url, cropped, True))

            card["shots"] = shots
    finally:
        src_doc.close()


# ---------------------------------------------------------------------------
# 5. Sheet 1 卡片渲染 & Sheet 2 标准检查表构建
# ---------------------------------------------------------------------------

def _append_card_block(
    ws: SheetSpec,
    reg: StyleRegistry,
    start_row: int,
    card: Dict[str, Any],
    theme_key: str,
    *,
    nav_target_ref: str,
) -> Tuple[int, int]:
    th = CARD_THEMES[theme_key]
    inner_border = (
        ("thin", "FFE2E8F0"),
        ("thin", "FFE2E8F0"),
        ("thin", "FFE2E8F0"),
        ("thin", "FFE2E8F0"),
    )

    st_canvas = reg.get(("11", "FF1E293B", False), CANVAS_BG, (None, None, None, None))
    st_spine = reg.get(("11", th["spine_fg"], False), th["spine_bg"], inner_border, 0, "center", "top", True)
    st_title = reg.get(("12", th["head_fg"], False), th["head_bg"], inner_border, 0, "left", "center", True)
    st_back = reg.get(("10.5", th["head_fg"], False), th["back_bg"], inner_border, 0, "center", "center", True)
    st_lbl = reg.get(("10.5", "FF486372", False), "FFF8FAFC", inner_border, 0, "center", "center", True)
    st_body = reg.get(("11", "FF1E293B", False), "FFFFFFFF", inner_border, 0, "left", "center", True)
    st_cap_link = reg.get(("10.5", "FF245D74", True), "FFF3F7FA", inner_border, 0, "left", "center", True)
    st_cap_plain = reg.get(("10.5", "FF2E4756", False), "FFF3F7FA", inner_border, 0, "left", "center", True)
    st_img_box = reg.get(("10", "FF486372", False), "FFF8FAFC", inner_border, 0, "center", "center", True)

    st_diff_old_hdr = reg.get(("10.5", "FF973C29", False), "FFFEF5F5", inner_border, 0, "left", "center", True)
    st_diff_old_txt = reg.get(("10.5", "FF7F2D1D", False), "FFFEF5F5", inner_border, 0, "left", "top", True)
    st_diff_new_hdr = reg.get(("10.5", "FF155957", False), "FFF3FBF7", inner_border, 0, "left", "center", True)
    st_diff_new_txt = reg.get(("10.5", "FF0F4C4A", False), "FFF3FBF7", inner_border, 0, "left", "top", True)

    st_tbl_hdr = reg.get(("10", "FF1E293B", False), "FFE8EFF5", inner_border, 0, "center", "center", True)
    st_tbl_c = reg.get(("10", "FF1E293B", False), "FFFFFFFF", inner_border, 0, "center", "center", True)
    st_tbl_l = reg.get(("10", "FF1E293B", False), "FFFFFFFF", inner_border, 0, "left", "center", True)

    st_adv_lbl = reg.get(("10.5", th["spine_fg"], False), th["head_bg"], inner_border, 0, "center", "center", True)
    st_adv_txt = reg.get(("11", "FF1E293B", False), "FFF2F8F6", inner_border, 0, "left", "center", True)

    r = start_row
    is_verify = card["kind"] == "verify"
    is_clean = card["kind"] == "clean"

    # 1) 首行标题与返回索引
    ws.row_heights[r] = 32
    ws.set(r, 3, f"【{card['id']}】{card['title']}", st_title)
    ws.merge(r, 3, r, 9, style=st_title)
    ws.set(r, 10, "↑ 返回索引", st_back)
    ws.hyperlinks.append((_cell_ref(r, 10), nav_target_ref, "点击返回顶部问题索引", False))
    r += 1

    # 2) 原文位置
    ws.row_heights[r] = 24
    ws.set(r, 3, "核查范围" if is_clean else "原文位置", st_lbl)
    ws.set(r, 4, card["loc"], st_body)
    ws.merge(r, 4, r, 10, style=st_body)
    r += 1

    # 3) 问题说明
    desc_lines = max(2, len(card["desc"]) // 42 + card["desc"].count("\n") + 1)
    ws.row_heights[r] = min(140, max(44, desc_lines * 18 + 10))
    ws.set(r, 3, "复核结果" if is_clean else ("待确认项" if is_verify else "问题说明"), st_lbl)
    ws.set(r, 4, card["desc"], st_body)
    ws.merge(r, 4, r, 10, style=st_body)
    r += 1

    # 4) 原地高清截图（双图 C:F 与 G:J，或单宽图 C:J）
    shots = card.get("shots") or []
    for start in range(0, len(shots), 2):
        pair = shots[start:start + 2]
        span = 4 if len(pair) == 2 else 8
        target_w_px = 372 if len(pair) == 2 else 550
        image_inset = 95250 if len(pair) == 2 else 140000
        ws.row_heights[r] = 26
        max_image_height = 0
        for index, (label, url, img_data, has_image) in enumerate(pair):
            col = 3 + index * span
            caption_style = st_cap_link if url else st_cap_plain
            ws.set(r, col, label, caption_style)
            ws.merge(r, col, r, col + span - 1, style=caption_style)
            if url:
                ws.hyperlinks.append((_cell_ref(r, col), url, "点击在浏览器打开对应原文页", True))
            if has_image and img_data is not None:
                png_data, width, height = img_data
                image_height = round(target_w_px * height / max(1, width))
                max_image_height = max(max_image_height, image_height)
                ws.merge(r + 1, col, r + 1, col + span - 1, style=st_img_box)
                ws.images.append((
                    col - 1, r, image_inset, 88900, png_data, target_w_px * 9525, image_height * 9525,
                ))
        r += 1
        if max_image_height:
            ws.row_heights[r] = round(max_image_height * 0.75 + 16.0, 1)
            r += 1

    # 5) 自适应辅助块（逐处定位小表 / 红绿对照框）
    subtable_occ = card.get("subtable_occ")
    diff = card.get("diff")
    if subtable_occ:
        ws.row_heights[r] = 24
        ws.set(r, 3, f"全篇逐处定位清单（已识别 {len(subtable_occ)} 处具体位置，按表对照改最不易遗漏）", st_diff_old_hdr)
        ws.merge(r, 3, r, 10, style=st_diff_old_hdr)
        r += 1

        ws.row_heights[r] = 24
        ws.set(r, 3, "所在页码", st_tbl_hdr)
        ws.set(r, 4, "位置/角色", st_tbl_hdr)
        ws.merge(r, 4, r, 5, style=st_tbl_hdr)
        ws.set(r, 6, "原件当前写法", st_tbl_hdr)
        ws.merge(r, 6, r, 8, style=st_tbl_hdr)
        ws.set(r, 9, "建议修改方向", st_tbl_hdr)
        ws.merge(r, 9, r, 10, style=st_tbl_hdr)
        r += 1

        for p_str, sec_str, old_str, new_str in subtable_occ:
            ws.row_heights[r] = 28
            ws.set(r, 3, p_str, st_tbl_c)
            ws.set(r, 4, sec_str, st_tbl_l)
            ws.merge(r, 4, r, 5, style=st_tbl_l)
            ws.set(r, 6, old_str, st_diff_old_txt)
            ws.merge(r, 6, r, 8, style=st_diff_old_txt)
            ws.set(r, 9, new_str, st_diff_new_txt)
            ws.merge(r, 9, r, 10, style=st_diff_new_txt)
            r += 1
    elif diff:
        old_txt, new_txt = diff
        ws.row_heights[r] = 24
        ws.set(r, 3, "【原文当前定位/摘录】（待修改处）", st_diff_old_hdr)
        ws.merge(r, 3, r, 6, style=st_diff_old_hdr)
        ws.set(r, 7, "【建议修改要求】", st_diff_new_hdr)
        ws.merge(r, 7, r, 10, style=st_diff_new_hdr)
        r += 1

        max_lines = max(old_txt.count("\n") + len(old_txt) // 26, new_txt.count("\n") + len(new_txt) // 26, 2)
        ws.row_heights[r] = max(46, min(116, max_lines * 16 + 14))
        ws.set(r, 3, old_txt, st_diff_old_txt)
        ws.merge(r, 3, r, 6, style=st_diff_old_txt)
        ws.set(r, 7, new_txt, st_diff_new_txt)
        ws.merge(r, 7, r, 10, style=st_diff_new_txt)
        r += 1

    # 6) 整改建议（收尾，无整改回执）
    adv_lines = max(2, len(card["advice"]) // 42 + card["advice"].count("\n") + 1)
    ws.row_heights[r] = min(140, max(42, adv_lines * 18 + 10))
    ws.set(r, 3, "留档说明" if is_clean else ("确认建议" if is_verify else "整改建议"), st_adv_lbl)
    ws.set(r, 4, card["advice"], st_adv_txt)
    ws.merge(r, 4, r, 10, style=st_adv_txt)
    r_end = r

    # 7) 左侧贯穿式问题编号栏（顶部对齐确保跳转到首行即可见）
    ws.set(start_row, 2, f"\n{card['id']}\n\n{card['short']}", st_spine)
    ws.merge(start_row, 2, r_end, 2, style=st_spine)

    # 8) 左右冷灰画布边距与卡片四边封框
    for rr in range(start_row, r_end + 1):
        ws.set(rr, 1, None, st_canvas)
        ws.set(rr, 11, None, st_canvas)

    ws.apply_card_frame(
        reg,
        start_row,
        r_end,
        c_left=2,
        c_right=10,
        frame_rgb=th["frame_rgb"],
        spine_split_col=2,
    )

    # 9) 视口感知跳转锚点 C{r_anchor}：防 WPS/Excel 向下跳转停留于上一卡片底缘
    cum_h = 0.0
    r_anchor = start_row
    for rr in range(start_row, r_end + 1):
        h_rr = float(ws.row_heights.get(rr, 24.0))
        if cum_h + h_rr <= 485.0 or rr == start_row:
            cum_h += h_rr
            r_anchor = rr
        else:
            break

    sep_row = r_end + 1
    ws.row_heights[sep_row] = 30
    ws.fill_band(sep_row, 1, 11, st_canvas)
    return sep_row + 1, r_anchor


def _is_toc_evidence_page(raw_text: str, compact_text: str) -> bool:
    """识别目录页，避免仅凭目录条目命中就将整份检查表定位到目录页。"""
    if not compact_text:
        return False
    leader_hits = len(re.findall(r"(?:\.{3,}|…{2,}|·{3,})\s*\d+", raw_text or ""))
    if leader_hits >= 2:
        return True
    if "目录" in compact_text[:120]:
        table_markers = (
            "收入支出决算总表",
            "收入决算表",
            "支出决算表",
            "财政拨款收入支出决算总表",
            "财务收支预算总表",
            "收入预算总表",
            "支出预算总表",
            "财政拨款收支预算总表",
            "三公",
            "主要职能",
            "主要职责",
            "名词解释",
        )
        if leader_hits >= 1 or sum(1 for m in table_markers if m in compact_text) >= 2:
            return True
    return False


_FINAL_TABLE_ROWS = (4, 5, 6, 7, 8, 10, 14, 12, 13)
_FINAL_TABLE_KEYS = ("fin_t1", "fin_t2", "fin_t3", "fin_t4", "fin_t5", "fin_t6", "fin_t7", "fin_t8", "fin_t9")
_TABLE_TITLE_DECORATION = str.maketrans("", "", '“”"‘’\'《》')


def _table_title_key(value: Any) -> str:
    return _compact_norm(value).translate(_TABLE_TITLE_DECORATION).removeprefix("单位")


_FINAL_TABLE_ALIASES = {
    _table_title_key(title): row
    for spec, row in zip(NINE_TABLES, _FINAL_TABLE_ROWS, strict=True)
    for title in (spec["name"], *spec["aliases"])
}
_FINAL_TABLE_KEY_BY_ROW = dict(zip(_FINAL_TABLE_ROWS, _FINAL_TABLE_KEYS, strict=True))


def _final_table_key_for_heading(line: str, fiscal_year: int | None = None) -> str | None:
    title = _table_title_key(re.sub(r"^\s*表\s*\d+\s*[：:]?\s*", "", line))
    period = re.match(r"^(20\d{2})年(?:度)?", title)
    if period:
        if fiscal_year is not None and fiscal_year != int(period[1]):
            return None
        title = title[period.end():]
    row = _FINAL_TABLE_ALIASES.get(title)
    return _FINAL_TABLE_KEY_BY_ROW[row] if row is not None else None


def _exclude_final_page_numbers(doc: pymupdf.Document, pages: List[str], start: int) -> None:
    """去掉版面确认的页脚。PDF 文本层可能把页脚编号排到续页正文之前。"""
    numbers: dict[int, tuple[int, float, str]] = {}
    for index in range(doc.page_count):
        raw = pages[start + index]
        if not re.search(r"(?m)^[ \t]*[0-9]{1,4}[ \t]*$", raw):
            continue
        page = doc[index]
        blocks = page.get_text("blocks", flags=pymupdf.TEXTFLAGS_TEXT)
        if "".join(str(block[4]) for block in blocks) != raw:
            continue
        footers = []
        for position, (x0, y0, x1, _, content, *_rest) in enumerate(blocks):
            label = str(content).strip()
            if not re.fullmatch(r"[1-9][0-9]{0,3}", label) or float(y0) < page.rect.height * 0.9:
                continue
            center = (float(x0) + float(x1)) / (2 * page.rect.width)
            if 0.35 <= center <= 0.65:
                text = "".join(str(block[4]) for i, block in enumerate(blocks) if i != position)
                footers.append((int(label), center, text))
        if len(footers) == 1:
            numbers[index] = footers[0]
    for index, (label, center, text) in numbers.items():
        sequential = any(
            neighbor in numbers and numbers[neighbor][0] - label == neighbor - index
            and abs(numbers[neighbor][1] - center) <= 0.04
            for neighbor in (index - 1, index + 1)
        )
        if label == index + 1 or sequential:
            pages[start + index] = text


def _scan_pdf_evidence_pages(
    source_pdf_path: Optional[Path], *, body_pages: Optional[List[str]] = None, fiscal_year: int | None = None,
) -> Dict[str, List[int]]:
    """扫描原件各页，自动采集核心表与重点说明章节的页码范围（仅作定位参考，不作为达标判定依据）。"""
    patterns: Dict[str, Tuple[str, ...]] = {
        "duty": ("主要职能", "主要职责"),
        "org": ("机构设置", "单位构成"),
        "glossary": ("名词解释",),
        "bud_t1": ("财务收支预算总表",),
        "bud_t2": ("收入预算总表",),
        "bud_t3": ("支出预算总表",),
        "bud_t4": ("财政拨款收支预算总表",),
        "bud_t5": ("一般公共预算支出功能分类预算表",),
        "bud_t6": ("政府性基金预算支出功能分类预算表",),
        "bud_t7": ("国有资本经营预算支出功能分类预算表",),
        "bud_t8": ("经济分类预算表",),
        "bud_t9": ("“三公”经费和机关运行经费预算表", '"三公"经费和机关运行经费预算表'),
        "rev_exp_chg": ("收入支出决算总体情况说明", "预算编制说明"),
        "op_exp": ("机关运行经费",),
        "procurement": ("政府采购",),
        "perf": ("预算绩效", "绩效目标"),
        "assets": ("国有资产占有", "国有资产占用"),
    }
    hits: Dict[str, List[int]] = {k: [] for k in (*patterns, *_FINAL_TABLE_KEYS)}
    if not source_pdf_path or not source_pdf_path.exists():
        return hits

    doc = pymupdf.open(str(source_pdf_path))
    try:
        in_toc = False
        body_start = len(body_pages) if body_pages is not None else 0
        for idx in range(doc.page_count):
            raw_txt = doc[idx].get_text("text") or ""
            txt = re.sub(r"\s+", "", raw_txt)
            lines = [line.strip() for line in raw_txt.splitlines() if line.strip()]
            # 图像化的“目录”可能没有文本层。成组的编号表名仍是目录线索。
            entries = [
                re.match(r"^[一二三四五六七八九十\d]+[、.．]\s*(.+)$", line)
                for line in lines
            ]
            numbered_tables = sum(1 for m in entries if m and _final_table_key_for_heading(m[1], fiscal_year))
            toc_continuation = (
                in_toc and len(lines) >= 2
                and all(
                    len(line) <= 66 and (entry or re.match(r"^第[一二三四五六七八九十\d]+部分", line))
                    for line, entry in zip(lines, entries, strict=True)
                )
            )
            in_toc = _is_toc_evidence_page(raw_txt, txt) or numbered_tables >= 3 or toc_continuation
            if body_pages is not None:
                # 保留物理页序，目录内容不能进入正文证据。
                body_pages.append("" if in_toc else raw_txt)
            if in_toc:
                continue
            pg = idx + 1
            for key in {_final_table_key_for_heading(line, fiscal_year) for line in lines} - {None}:
                hits[key].append(pg)
            for key, kws in patterns.items():
                if any(kw in txt for kw in kws):
                    hits[key].append(pg)
        if body_pages is not None:
            _exclude_final_page_numbers(doc, body_pages, body_start)
    finally:
        doc.close()
    return hits


def _fmt_page_range(pages: Sequence[int]) -> str:
    if not pages:
        return ""
    if len(pages) == 1:
        return f"第 {pages[0]} 页"
    if len(pages) <= 3 and pages[-1] - pages[0] == len(pages) - 1:
        return f"第 {pages[0]}–{pages[-1]} 页"
    if len(pages) <= 3:
        return "第 " + "、".join(str(p) for p in pages) + " 页"
    return f"第 {pages[0]}–{pages[-1]} 页"


def _checklist_template(ctx: ExportContext) -> Tuple[List[Tuple[str, str, str, str]], List[Tuple[int, int]]]:
    """返回标准公开情况检查项列表 [(group, item_text, evidence_key, pass_fallback)] 与分组纵向合并区间。"""
    subj = ctx.level_cn  # "部门" or "单位"

    if ctx.report_kind == "final":
        scope_text = (
            "是否有包括本级决算和所属单位决算在内的汇总决算"
            if ctx.subject_level == "department"
            else "是否有单位决算范围说明（含本单位基本情况）"
        )
        rows = [
            ("基本信息", f"是否有{subj}主要职责介绍", "duty", f"已列明{subj}主要职责。"),
            ("", "是否有机构设置情况说明", "org", "已说明机构设置情况。"),
            ("", scope_text, "org", f"已说明本{subj}决算范围。"),
            ("", "是否有专业名词解释", "glossary", "已设“名词解释”部分。"),
            ("财务收支", "是否有《收入支出决算总表》", "fin_t1", "已列示《收入支出决算总表》。"),
            ("", "是否有《收入决算表》", "fin_t2", "已列示《收入决算表》。"),
            ("", "是否有《支出决算表》", "fin_t3", "已列示《支出决算表》。"),
            ("", "是否有《财政拨款收入支出决算总表》", "fin_t4", "已列示《财政拨款收入支出决算总表》。"),
            ("一般公共预算", "是否有《一般公共预算财政拨款支出决算表》", "fin_t5", "已列示《一般公共预算财政拨款支出决算表》。"),
            ("", "是否《一般公共预算财政拨款支出决算表》公开到功能分类项级科目", "fin_t5", "已公开至功能分类项级科目。"),
            ("", "是否有《一般公共预算财政拨款基本支出决算表》", "fin_t6", "已列示《一般公共预算财政拨款基本支出决算表》。"),
            ("", "是否《一般公共预算财政拨款基本支出决算表》公开到经济分类款级科目", "fin_t6", "已公开至经济分类款级科目。"),
            ("政府性基金", "是否有《政府性基金预算财政拨款收入支出决算表》", "fin_t8", "已列示该表。"),
            ("国有资本", "是否有《国有资本经营预算财政拨款收入支出决算表》", "fin_t9", "已列示该表。"),
            ("“三公”经费", "是否有《财政拨款“三公”经费支出决算表》", "fin_t7", "已列示《财政拨款“三公”经费支出决算表》。"),
            ("", "是否有“三公”经费增减变化原因说明", "", "已说明“三公”经费预决算对比与增减原因。"),
            ("", "是否细化“三公”经费支出：公开总额、“因公出国（境）费”、“公务用车购置及运行费”、“公务接待费”", "fin_t7", "已列示总额及三项分项。"),
            ("", "是否细化“公务用车购置及运行费”：公开“公务用车购置费”、“公务用车运行费”", "fin_t7", "已分别列明购置费与运行费。"),
            ("", "是否细化公开因公出国（境）人数、团组数", "", "已列明因公出国（境）团组数与人数。"),
            ("", "是否细化公开公务用车购置数、保有量", "", "已列明公务用车购置数及保有量。"),
            ("", "是否细化公开公务接待费批次、人数", "", "已列明公务接待批次及人数。"),
            ("其他相关情况", "是否有决算收支增减变化情况说明", "rev_exp_chg", "已说明收入支出决算总体及增减变化情况。"),
            ("", "是否有机关运行经费安排情况说明", "op_exp", "已说明机关运行经费情况。"),
            ("", "是否有政府采购执行情况说明", "procurement", "已披露政府采购执行情况。"),
            ("", "是否有预算绩效管理情况说明", "perf", "已披露预算绩效管理工作情况。"),
            ("", "国有资产占用情况", "assets", "已披露国有资产占用情况。"),
            ("", "决算报告编制规范：决算报告框架规范（如存在无封面、目录缺失等情况）；决算报告内容规范（如存在公开内容存在文字或数字缺失、模版文字未替换、数值错误、年份错误等内容问题）", "", ""),
            ("公开及时性", "公开是否及时", "", ""),
        ]
        spans = [(6, 9), (10, 13), (14, 17), (20, 26), (27, 32)]
        return rows, spans

    # 预算公开（部门预算 / 单位预算）同构 28 项模板
    scope_text = (
        "是否有包括本级预算和所属单位预算在内的机构构成说明"
        if ctx.subject_level == "department"
        else "是否有单位机构设置及预算构成说明"
    )
    rows = [
        ("基本信息", f"是否有{subj}主要职能介绍", "duty", f"已列明{subj}主要职能。"),
        ("", "是否有机构设置情况说明", "org", "已说明机构设置情况。"),
        ("", scope_text, "org", f"已说明本{subj}预算构成情况。"),
        ("", "是否有专业名词解释", "glossary", "已设“名词解释”部分。"),
        ("财务收支", f"是否有《{subj}财务收支预算总表》", "bud_t1", f"已列示《{subj}财务收支预算总表》。"),
        ("", f"是否有《{subj}收入预算总表》", "bud_t2", f"已列示《{subj}收入预算总表》。"),
        ("", f"是否有《{subj}支出预算总表》", "bud_t3", f"已列示《{subj}支出预算总表》。"),
        ("", f"是否有《{subj}财政拨款收支预算总表》", "bud_t4", f"已列示《{subj}财政拨款收支预算总表》。"),
        ("一般公共预算", f"是否有《{subj}一般公共预算支出功能分类预算表》", "bud_t5", "已列示一般公共预算支出功能分类预算表。"),
        ("", f"是否《{subj}一般公共预算支出功能分类预算表》公开到功能分类项级科目", "bud_t5", "已公开至功能分类项级科目。"),
        ("", f"是否有《{subj}一般公共预算基本支出{subj}预算经济分类预算表》", "bud_t8", "已列示基本支出经济分类预算表。"),
        ("", "是否一般公共预算基本支出预算公开到经济分类款级科目", "bud_t8", "已公开至经济分类款级科目。"),
        ("政府性基金", f"是否有《{subj}政府性基金预算支出功能分类预算表》", "bud_t6", "已列示该表。"),
        ("国有资本", f"是否有《{subj}国有资本经营预算支出功能分类预算表》", "bud_t7", "已列示该表。"),
        ("“三公”经费", f"是否有《{subj}“三公”经费和机关运行经费预算表》", "bud_t9", "已列示“三公”经费和机关运行经费预算表。"),
        ("", "是否有“三公”经费预算增减变化原因说明", "bud_t9", "已说明“三公”经费预算安排与变化原因。"),
        ("", "是否细化“三公”经费预算：公开总额、“因公出国（境）费”、“公务用车购置及运行费”、“公务接待费”", "bud_t9", "已列示总额及三项分项预算。"),
        ("", "是否细化“公务用车购置及运行费”：公开“公务用车购置费”、“公务用车运行费”", "bud_t9", "已分别列明购置费与运行费预算。"),
        ("", "是否有因公出国（境）相关安排说明", "bud_t9", "已披露因公出国（境）预算情况。"),
        ("", "是否细化公开公务用车购置情况或保有量", "bud_t9", "已披露公务用车购置或保有量情况。"),
        ("", "是否有公务接待费预算相关说明", "bud_t9", "已披露公务接待费预算情况。"),
        ("其他相关情况", "是否有预算编制及收支增减变化情况说明", "rev_exp_chg", "已说明预算编制及收支增减变化情况。"),
        ("", "是否有机关运行经费预算安排情况说明", "op_exp", "已说明机关运行经费预算情况。"),
        ("", "是否有政府采购预算情况说明", "procurement", "已披露政府采购预算情况。"),
        ("", "是否有绩效目标设置及项目经费情况说明", "perf", "已披露绩效目标设置及重点项目安排情况。"),
        ("", "是否有国有资产占有使用情况说明", "assets", "已披露国有资产占有使用情况。"),
        ("", "预算报告编制规范：预算报告框架规范（如存在无封面、目录缺失等情况）；预算报告内容规范（如存在公开内容存在文字或数字缺失、模版文字未替换、数值错误、年份错误等内容问题）", "", ""),
        ("公开及时性", "公开是否及时", "", ""),
    ]
    spans = [(6, 9), (10, 13), (14, 17), (20, 26), (27, 32)]
    return rows, spans


_COMPILATION_OBLIGATIONS = (
    "OBL-STRUCT-COVER",
    "OBL-STRUCT-TOC-ALIGN",
    "OBL-STRUCT-SECTIONS",
    "OBL-STRUCT-NUMBERING",
    "OBL-STRUCT-PLACEHOLDER",
    "OBL-STRUCT-PUNCTUATION",
    "OBL-TEXT-TYPO",
    "OBL-TEXT-AMOUNT-FORMAT",
    "OBL-TEXT-AMOUNT-UNIT",
    "OBL-TEXT-YEAR",
)
_REQUIRED_TABLE_ROWS = frozenset({12, 13, 14})
_TABLE_PRESENCE_RULES = {"final": "V33-002", "budget": "BUD-001"}
_TABLE_PRESENCE_OBLIGATIONS = {
    "final": "OBL-STRUCT-NINE-TABLES",
    "budget": "OBL-STRUCT-BUDGET-TABLES",
}

_FINAL_QUANTITY_ROWS = {
    "overseas": 18, "overseas_groups": 18, "overseas_people": 18,
    "vehicle_purchase": 19, "purchase_count": 19, "vehicle_stock": 19,
    "reception": 20, "reception_batches": 20, "reception_people": 20,
}
_FINAL_MISSING = r"(?:缺少|缺失|未(?:找到|列示|(?:明确)?披露|说明|公开)|没有|漏列)"
_FINAL_SECTIONS_BY_ROW = {
    0: r"主要职能|主要职责",
    1: r"机构设置(?:情况说明)?|机构设置/部门决算单位构成",
    2: r"(?:单位|部门)?决算(?:单位构成|范围(?:说明)?)|汇总决算",
    3: r"名词解释",
    15: r"(?:[“\"]?三公[”\"]?经费)?(?:同比|增减变化|增减)(?:的)?原因(?:说明)?",
    21: r"(?:决算)?收支增减变化情况说明|收入支出决算总体情况说明",
    22: r"机关运行经费(?:安排)?情况说明",
    23: r"政府采购(?:执行|支出)?情况(?:说明)?",
    24: r"预算绩效管理(?:情况说明|情况)",
    25: r"国有资产(?:占有使用|占有|占用)(?:情况(?:说明)?)?",
}
_FINAL_QUANTITY_LABELS = {
    18: r"因公出国[^，。；：]{0,10}(?:人数|团组数|人次)|团组数",
    19: r"购置数量|购置数|(?:公务用车|公车|车辆)(?:[（(]车辆[)）])?保有量",
    20: r"(?:国内)?(?:公务)?接待(?:费)?(?:批次|人数|人次)",
}
_FINAL_COUNTS_OBLIGATION = "OBL-SG-COUNTS"
_FINAL_AI_OBLIGATION = "OBL-AI-SEMANTIC-REVIEW"
_FINAL_DIRECT_ROWS = frozenset({0, 1, 2, 3, 9, 11, 15, 16, 17, 21, 22, 23, 24, 25})
_QUANTITY_ROW_FIELDS = {
    18: ("overseas_groups", "overseas_people"),
    19: ("vehicle_purchase", "vehicle_stock"),
    20: ("reception_batches", "reception_people"),
}
_QUANTITY_SUBCHECK_FIELDS = {
    **{field: (field,) for fields in _QUANTITY_ROW_FIELDS.values() for field in fields},
    "purchase_count": ("vehicle_purchase",),
    "overseas": _QUANTITY_ROW_FIELDS[18],
    "reception": _QUANTITY_ROW_FIELDS[20],
}
_CHINESE_COUNT_DIGITS = "零〇一二三四五六七八九十百千万亿两"
_CHINESE_NONZERO = "[一二三四五六七八九两]"
_CHINESE_TENS = rf"{_CHINESE_NONZERO}十{_CHINESE_NONZERO}?"
_CHINESE_HUNDREDS = rf"{_CHINESE_NONZERO}百(?:{_CHINESE_TENS}|[零〇]{_CHINESE_NONZERO})?"
_CHINESE_THOUSANDS = rf"{_CHINESE_NONZERO}千(?:{_CHINESE_HUNDREDS}|[零〇](?:{_CHINESE_TENS}|{_CHINESE_NONZERO}))?"
_CHINESE_COUNT_BLOCK = rf"(?:{_CHINESE_THOUSANDS}|{_CHINESE_HUNDREDS}|{_CHINESE_TENS}|十{_CHINESE_NONZERO}?|{_CHINESE_NONZERO})"
_CHINESE_COUNT = rf"(?:{_CHINESE_COUNT_BLOCK}亿)?(?:{_CHINESE_COUNT_BLOCK}万)?(?:[零〇]?{_CHINESE_COUNT_BLOCK}|[零〇])?"
_COUNT_NUMBER = (
    rf"(?<![\d.,+\-−—–~～至到负点半{_CHINESE_COUNT_DIGITS}])(?<!百分之)(?<!千分之)"
    rf"(?:\d{{1,3}}(?:,\d{{3}})+|\d+|(?=[{_CHINESE_COUNT_DIGITS}]){_CHINESE_COUNT})"
    rf"(?![\d%％‰点半{_CHINESE_COUNT_DIGITS}]|[.,+\-−—–~～至到][\d{_CHINESE_COUNT_DIGITS}])"
)
_QUANTITY_TOPICS = {"出国": "overseas", "出访": "overseas", "接待": "reception", "来宾": "reception"}
_RECEPTION_STAFF = r"陪同接待|陪餐|陪同|接待方人员|接待工作人员|工作人员"
# 数量也可以写在职责前面，如“6人负责陪餐工作”。只限定紧邻这个人数的角色。
_RECEPTION_STAFF_AFTER_COUNT = re.compile(
    rf"(?:参与|参加|负责)(?:陪餐|陪同)|(?:均|皆|全)?(?:为|系|属于)(?:本单位)?(?:{_RECEPTION_STAFF})"
    r"|(?:陪餐|陪同)(?!人员|人数)"
)
_QUANTITY_TOPIC_SPLIT = re.compile(rf"(出国|出访|{_RECEPTION_STAFF}|接待|来宾|公务用车|公车|车辆|购置|购车|保有)")
_QUANTITY_SENTENCE_END = "。；;!?！？"
_QUANTITY_CLAUSE_SPLIT = re.compile(r"([，、。；;!?！？（）]|(?<!\d),|,(?!\d)|但(?:是)?)")
_QUANTITY_CHECK_ACTION = r"(?:复核|核实|核对|核验|确认|查证|验证|查明)"
_QUANTITY_CHECK_MODIFIERS = r"(?:进一步|重新|独立|正式|最终|完成|进行|人工|再|经过)*"
_QUANTITY_CHECK_PREREQUISITE = r"(?:(?:在|待)(?:相关)?(?:台账|资料|材料|凭证|数据|记录)(?:补齐|补全|齐备|到位|提供|提交|补充)后)?"
_QUANTITY_DISCLOSURE_ACTION = r"(?:提供|统计|取得|列示|列明|记载|填报|报送|载明)"
_QUANTITY_EVIDENCE_ACTION = rf"(?:{_QUANTITY_CHECK_ACTION}|{_QUANTITY_DISCLOSURE_ACTION})"
_QUANTITY_MISSING_EVIDENCE = (
    rf"(?:暂缺|缺乏|暂无|尚无)(?:相关)?(?:台账(?:记录)?|佐证|记录|资料|凭证|数据)(?:可(?:供)?{_QUANTITY_CHECK_ACTION})?"
)
_QUANTITY_PENDING_ACTION = (
    # “接待核实为……”的“待”属于名词，不能当作“待核实”。
    rf"(?:(?<!接)待|未(?:经)?){_QUANTITY_CHECK_MODIFIERS}(?:{_QUANTITY_EVIDENCE_ACTION}|核|查)"
    rf"|(?<![无不免毋])(?<!不再)(?:需(?:要)?|须)(?:另行)?{_QUANTITY_CHECK_PREREQUISITE}"
    rf"{_QUANTITY_CHECK_MODIFIERS}{_QUANTITY_EVIDENCE_ACTION}"
    rf"|(?<!无需)(?<!无须)(?<!不必)(?<!不需)(?<!不需要)另行{_QUANTITY_CHECK_MODIFIERS}{_QUANTITY_EVIDENCE_ACTION}"
    rf"|(?:无法|无从|不能|未能|难以){_QUANTITY_CHECK_MODIFIERS}{_QUANTITY_EVIDENCE_ACTION}"
    rf"|{_QUANTITY_CHECK_ACTION}(?:不了|不清)"
)
_QUANTITY_UNCONFIRMED = re.compile(rf"{_QUANTITY_PENDING_ACTION}|{_QUANTITY_MISSING_EVIDENCE}|不详|未知|不足|缺(?:少|失)|未披露")
_QUANTITY_PENDING_ALONE = re.compile(
    rf"(?:第\d+页[:：]?)?(?:以上|上述|所列|该项|相关)?(?:(?P<subject>接待|公务接待|因公出国(?:[（(]境[)）])?)?数量(?:要素|数据)?)?"
    rf"(?:目前|仍|尚)?(?:{_QUANTITY_PENDING_ACTION}|{_QUANTITY_MISSING_EVIDENCE}|不详|未知)"
)
_QUANTITY_AMOUNT_TEXT = re.compile(
    r"接待费|出国(?:[（(]境[)）])?费|(?:购置|购车|运行)(?:费|预算|支出)|金额|数额|\d(?:万|亿)?元"
    r"|经费(?:已核实|核实为|支出已核实|支出为)"
)
_QUANTITY_CONFIRMED = re.compile(r"(?:已|经|人工)核(?:实|对)|已确认")
_QUANTITY_REFERENCE_ONLY = re.compile(r"(?:详见|参见|见|查阅|参考)[^，。；]{0,18}(?:附表|附件|台账|原件|原文|材料|记录|报告|说明)")
_QUANTITY_OTHER_PERIOD = re.compile(r"上年(?:度)?|去年|往年|以前年度|下年(?:度)?|明年")
_QUANTITY_PERIOD_TEXT = r"本年度?|当年度?|今年|上年度?|去年|往年|以前年度|下年度?|明年|(?<!\d)20\d{2}年度?"
_QUANTITY_PERIOD = re.compile(_QUANTITY_PERIOD_TEXT)
_QUANTITY_COMPARISON = re.compile(r"(?:同比|较|比|相比|相较|与|参照)(?:其|该)?$")
_QUANTITY_STAGE = re.compile(r"(?:预算|(?:采购|购置|支出)?计划|拟(?:安排|购置|接待|出访)?|预计|决算|实支|实际|执行)")
_QUANTITY_PLANNED_STAGE = re.compile(r"预算|计划|拟|预计")
_QUANTITY_FUND_SCOPE = re.compile(r"(?:一般公共预算|政府性基金预算|国有资本经营预算)(?:财政拨款)?")
_QUANTITY_COMPARISON_NOTE = re.compile(r"\((?:与|较|比|相比|相较)(?:上年(?:度)?|去年|20\d{2}年度?)[^()]*\)$")
_QUANTITY_PARTIAL_SCOPE = re.compile(r"仅(?:指|含|包含|统计|涉及|限于)|(?:不|未)(?:包含|含|包括)")
_QUANTITY_SUBSET = re.compile(r"外宾接待|境外来宾|^其中(?:外宾|来宾中)")
_QUANTITY_SCOPE_BREAK = re.compile(r"^(?:其中|另(?:有|外)|合计|总计|全部|整体)")
_QUANTITY_OPERAND = re.compile(rf"(?:\d+(?:\.\d+)?|[{_CHINESE_COUNT_DIGITS}]+)(?:万元|亿元|元|批|人|团|辆|名(?:来宾|接待对象))")
_QUANTITY_INEXACT_COUNT = re.compile(
    rf"(?:约(?:为)?|大致为?|大概为?|至少|至多|超过|不少于|不多于|不低于|不超过|未达到)[\d{_CHINESE_COUNT_DIGITS}]"
    r"|(?:人次?|批次?|团|辆)(?:左右|以上|以下|上下)"
)
_QUANTITY_COUNT_MENTION = re.compile(rf"[\d{_CHINESE_COUNT_DIGITS}](?:人次?|批次?|团|辆)")
_QUANTITY_LATER_CONFIRMED = re.compile(
    rf"^(?:现|重新核查后|复查后|补(?:件|充资料)后)(?:已|经(?:人工)?)?{_QUANTITY_CHECK_ACTION}"
)
_QUANTITY_FOLLOWING_COUNT = re.compile(rf"^(?:(?:保有量|人数|团组数|人次|批次|购置数(?:量)?)(?:为|共|计)?)?{_COUNT_NUMBER}")
_QUANTITY_TEXT_FIELDS = {
    "overseas_groups": (r"团组", rf"{_COUNT_NUMBER}(?:个)?团|团组数?(?:为|共|计)?{_COUNT_NUMBER}(?=$|\()"),
    "overseas_people": (r"人数|人次", rf"{_COUNT_NUMBER}(?:个)?人(?:次)?|(?:人数|人次)(?:为|共|计)?{_COUNT_NUMBER}(?=$|\()"),
    "reception_batches": (r"批次", rf"{_COUNT_NUMBER}(?:个)?批|批次(?:为|共|计)?{_COUNT_NUMBER}(?=$|\()"),
    "reception_people": (r"人数|人次", rf"{_COUNT_NUMBER}(?:个)?人(?:次)?|(?:人数|人次)(?:为|共|计)?{_COUNT_NUMBER}(?=$|\()"),
}
_VEHICLE_STOCK_NOUN = r"(?:公务用车|公务车辆|公务车|公车|车辆)"
_VEHICLE_STOCK_COUNT = re.compile(
    rf"(?:(?:实有|现有|共有|保有){_VEHICLE_STOCK_NOUN}|保有量?|车辆(?:总数|总量))"
    rf"(?:为|共|计)?(?P<count>{_COUNT_NUMBER})辆"
)
_VEHICLE_QUANTITY_LABELS = {"vehicle_purchase": r"购置数(?:量)?", "vehicle_stock": r"保有量"}
_PURCHASE_VEHICLE_NOUN = rf"(?:{_VEHICLE_STOCK_NOUN}|[\u4e00-\u9fff]{{0,6}}(?:皮卡|执法车|巡逻车))"
_VEHICLE_PURCHASE_COUNT = re.compile(
    rf"(?:(?:购置|购买|新购入?|购车)(?:数(?:量)?)?(?:为|共|计)?"
    rf"(?:{_PURCHASE_VEHICLE_NOUN}{_COUNT_NUMBER}[辆台部]|{_COUNT_NUMBER}(?:辆|[台部]{_PURCHASE_VEHICLE_NOUN}))"
    rf"|更新{_PURCHASE_VEHICLE_NOUN}{_COUNT_NUMBER}[辆台部])"
)
_LEGACY_ZERO_PURCHASE = re.compile(r"(?:公务用车)?购置费(?:为|共|计)?(?:0(?:\.0+)?|零)(?:万元|元)?[。.]?")
# 只承认本年实际支出，预算为零、上年为零和同比减少为零均不能豁免数量。
_QUANTITY_EXPENSE_SUBJECT = r"(?:国内)?公务接待费?|因公出国(?:\(境\))?费?|公务用车购置费?"
_QUANTITY_ACTUAL_AMOUNT = re.compile(
    rf"(?P<subject>{_QUANTITY_EXPENSE_SUBJECT})"
    rf"(?P<period>{_QUANTITY_PERIOD_TEXT})?(?P<stage>决算支出|支出决算|决算|实际支出|支出)"
    r"(?:数|金额)?(?:为|共|计|[:：])?"
    r"(?P<amount>[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:万元|亿元|元)"
)
_QUANTITY_NO_EXPENSE = re.compile(
    rf"(?:未发生|未支出|没有|无)(?P<subject>{_QUANTITY_EXPENSE_SUBJECT})"
    r"(?:经费|费用|开支|支出)?$"
)


def _expense_subject_fields(subject: str) -> Tuple[str, ...]:
    if "公务接待" in subject:
        return _QUANTITY_ROW_FIELDS[20]
    if subject.startswith("因公出国"):
        return _QUANTITY_ROW_FIELDS[18]
    return ("vehicle_purchase",)


def _quantity_period_is_current(period: str, fiscal_year: Optional[int]) -> bool:
    return period.startswith(("本年", "当年", "今年")) or (period[:4].isdigit() and int(period[:4]) == fiscal_year)


def _clause_quantity_actuals(
    clause: str, current_period: Optional[bool], fiscal_year: Optional[int], *, planned: bool,
) -> Tuple[set[str], set[str]]:
    zeros: set[str] = set()
    positives: set[str] = set()
    if planned or current_period is False:
        return zeros, positives
    for match in _QUANTITY_ACTUAL_AMOUNT.finditer(clause):
        prefix = _QUANTITY_FUND_SCOPE.sub("", clause[:match.start()])
        if _QUANTITY_OTHER_PERIOD.search(prefix) or re.search(r"预算|同比|较|增加|减少", prefix):
            continue
        period = match["period"]
        if period and not _quantity_period_is_current(period, fiscal_year):
            continue
        if match["stage"] == "支出" and current_period is not True and not period:
            continue
        amount = Decimal(match["amount"].replace(",", "").replace("−", "-"))
        target = zeros if amount == 0 else positives
        target.update(_expense_subject_fields(match["subject"]))
    no_expense = _QUANTITY_NO_EXPENSE.search(clause)
    if (no_expense and current_period is True
            and not re.search(r"预算|同比|较", clause[:no_expense.start()])
            and not _QUANTITY_OTHER_PERIOD.search(clause[:no_expense.start()])):
        zeros.update(_expense_subject_fields(no_expense["subject"]))
    return zeros, positives


_ZERO_VEHICLE_STOCK = re.compile(
    r"^(?:(?:截至[^，,。；;]+时|第\d+页|经核实|本部门|本单位|我部门|我单位)[:：]?)*"
    rf"(?:(?:无|没有|未保有){_VEHICLE_STOCK_NOUN}"
    rf"|(?:实有|现有|共有){_VEHICLE_STOCK_NOUN}[0零]辆"
    rf"|(?:{_VEHICLE_STOCK_NOUN}?保有量?|车辆(?:总数|总量))(?:为|共|计)?[0零]辆?)"
    r"(?=$|且|也)"
)


def _mentioned_quantity_rows(text: str) -> List[int]:
    return [row for row, label in _FINAL_QUANTITY_LABELS.items() if re.search(label, text)]


def _declares_no_vehicle_stock(text: str) -> bool:
    text = _compact_norm(unicodedata.normalize("NFKC", text))
    return any(
        _ZERO_VEHICLE_STOCK.search(clause) and not _QUANTITY_UNCONFIRMED.search(clause)
        for clause in _QUANTITY_CLAUSE_SPLIT.split(text)[::2]
    )


@dataclass
class _QuantityText:
    fields: set[str]
    unconfirmed: set[str]
    unnamed_pending: bool
    positive_text: str
    amount_only: bool
    mentioned_only: bool
    zero_expenses: set[str]
    nonzero_expenses: set[str]
    stock_presence: set[bool]


def _partial_quantity_clauses(clauses: Sequence[str]) -> set[int]:
    """限定语独占一行或分句时，同样约束相连的金额和数量。"""
    limited: set[int] = set()
    start = 0
    for index in range(0, len(clauses), 2):
        if index and (clauses[index - 1] in _QUANTITY_SENTENCE_END + "（）" or clauses[index - 1].startswith("但")
                      or _QUANTITY_SCOPE_BREAK.match(clauses[index])):
            start = index
        if not _QUANTITY_PARTIAL_SCOPE.match(clauses[index]):
            continue
        end = index + 2
        while (end < len(clauses) and clauses[end - 1] not in _QUANTITY_SENTENCE_END + "（）"
               and not clauses[end - 1].startswith("但") and not _QUANTITY_SCOPE_BREAK.match(clauses[end])):
            end += 2
        limited.update(range(start, end, 2))
    return limited


def _quantity_annotation(match: re.Match[str]) -> str:
    note = match[1]
    if _QUANTITY_COMPARISON_NOTE.fullmatch(match[0]) or re.fullmatch(
        rf"(?:不|未)(?:含|包含|包括|计入)(?:本单位)?(?:{_RECEPTION_STAFF})(?:人员|人数)?", note
    ):
        return ""
    if _QUANTITY_OPERAND.search(note) and not _QUANTITY_PARTIAL_SCOPE.match(note):
        # 带独立数量的括注继承主句，但其年度、计划阶段和人数主体不传回主句。
        return "（" + note + "）"
    return match[0]


def _quantity_text_fields(
    text: str, hints: set[str], *, fiscal_year: Optional[int] = None, scope_label: bool = False,
    allow_review_confirmation: bool = True,
) -> _QuantityText:
    """识别有核实依据和明确待核的字段。人数随最近的出国或接待主体归属。"""
    original = text
    text = _compact_norm(unicodedata.normalize("NFKC", text))
    fields: set[str] = set()
    unconfirmed: set[str] = set()
    counted: set[str] = set()
    labels_only: set[str] = set()
    positive_clauses: List[str] = []
    unnamed_pending = False
    contains_pending_language = False
    later_confirmation = False
    zero_expenses: set[str] = set()
    nonzero_expenses: set[str] = set()
    stock_presence: set[bool] = set()
    topics = {field.split("_", 1)[0] for field in hints} & {"overseas", "reception"}
    default_topic = next(iter(topics)) if len(topics) == 1 else ""
    topic = default_topic
    current_period: Optional[bool] = None
    planned = False
    annotated = re.sub(r"\(([^()]*)\)", _quantity_annotation, text)
    annotated = re.sub(r"(?<=[批人团辆])(?=(?:仅为?|均为)?(?:计划|预计|实际|上年|本年|下年|今年))", "，", annotated)
    clauses = _QUANTITY_CLAUSE_SPLIT.split(annotated)
    partial_clauses = _partial_quantity_clauses(clauses)
    outer_context = []
    for index, clause in enumerate(clauses):
        if index % 2:
            if clause == "（":
                outer_context.append((topic, current_period, planned, later_confirmation))
            elif clause == "）" and outer_context:
                topic, current_period, planned, later_confirmation = outer_context.pop()
            if clause in _QUANTITY_SENTENCE_END:
                topic = default_topic
                current_period = None
                planned = False
            if clause in _QUANTITY_SENTENCE_END or clause.startswith("但"):
                later_confirmation = False
            continue

        # 同比附注不更改主句年度。预算字样用于基金口径时也不等于预算安排。
        original_clause = clause
        clause = re.sub(rf"({_COUNT_NUMBER})名(?:来宾|接待对象)", r"来宾\1人", clause)
        operand = _QUANTITY_OPERAND.search(clause)
        scope_prefix = clause[:operand.start()] if operand else clause
        staff_count = False
        if operand:
            # “2批6人（上年度实绩）”中的括注没有自己的操作数，限定前面的数量。
            for qualifier in re.findall(r"\(([^()]*)\)", clause[operand.end():]):
                staff_count |= bool(re.search(_RECEPTION_STAFF, qualifier))
                if not qualifier.startswith(("其中", "含", "不含")) and not _QUANTITY_PARTIAL_SCOPE.search(qualifier):
                    scope_prefix += qualifier
        periods = [_quantity_period_is_current(match[0], fiscal_year) for match in _QUANTITY_PERIOD.finditer(scope_prefix)
                   if not _QUANTITY_COMPARISON.search(scope_prefix[:match.start()])]
        if periods:
            current_period = all(periods)
        stages = _QUANTITY_STAGE.findall(_QUANTITY_FUND_SCOPE.sub("", scope_prefix))
        if stages:
            planned = bool(_QUANTITY_PLANNED_STAGE.search(stages[-1]))
        partial_scope = index in partial_clauses or _QUANTITY_PARTIAL_SCOPE.search(clause) or _QUANTITY_SUBSET.search(clause)
        # 先判断整句限定语，再按主体切分，避免把“尚未核实”留在主体前面。
        vehicle_labels = {key for key, pattern in _VEHICLE_QUANTITY_LABELS.items() if re.search(pattern, clause)}
        vehicle_fields = set()
        if not planned and not _QUANTITY_INEXACT_COUNT.search(clause) and any(
               not re.search(r"预算|计划|拟|未|没有|不曾", clause[:purchase.start()])
               for purchase in _VEHICLE_PURCHASE_COUNT.finditer(clause)):
            vehicle_fields.add("vehicle_purchase")
        stock_values = {
            bool(match["count"].replace(",", "").strip("0零"))
            for match in _VEHICLE_STOCK_COUNT.finditer(clause)
            if not planned and not _QUANTITY_INEXACT_COUNT.search(clause)
        }
        if not planned and _ZERO_VEHICLE_STOCK.search(clause):
            stock_values.add(False)
        if stock_values:
            vehicle_fields.add("vehicle_stock")
        labels: set[str] = set(vehicle_labels)
        zero_fields, positive_fields = _clause_quantity_actuals(clause, current_period, fiscal_year, planned=planned)
        quantities: set[str] = zero_fields - positive_fields
        part_end = 0
        for part_index, part in enumerate(_QUANTITY_TOPIC_SPLIT.split(clause)):
            part_start = part_end
            part_end += len(part)
            if part_index % 2:
                topic = _QUANTITY_TOPICS.get(part, "")
                continue
            for key, (label, number) in _QUANTITY_TEXT_FIELDS.items():
                if key.startswith(topic + "_"):
                    if key == "reception_people" and staff_count:
                        labels_only.add(key)
                        continue
                    if re.search(label, part):
                        labels.add(key)
                    if not planned and not _QUANTITY_INEXACT_COUNT.search(part) and any(
                        key != "reception_people" or not _RECEPTION_STAFF_AFTER_COUNT.match(clause, part_start + m.end())
                        for m in re.finditer(number, part)
                    ):
                        quantities.add(key)
        clause_fields = vehicle_fields | labels | quantities
        if not scope_label and (current_period is False or planned):
            # 上年数量和计划数不能为本年披露结案，也不能借范围标签自动回填。
            labels_only.update(clause_fields or hints)
            continue
        if not scope_label and partial_scope:
            # 局部非零支出足以反证总支出为零。局部零额和数量不能证明完整披露。
            if not _QUANTITY_UNCONFIRMED.search(clause):
                nonzero_expenses.update(positive_fields)
            labels_only.update(clause_fields or hints)
            continue
        if _QUANTITY_UNCONFIRMED.search(clause):
            contains_pending_language = True
            pending = _QUANTITY_PENDING_ALONE.fullmatch(clause)
            if pending and pending["subject"]:
                clause_fields.update(_QUANTITY_SUBCHECK_FIELDS[topic])
            unconfirmed.update(clause_fields)
            unnamed_pending |= not clause_fields and pending is not None
            later_confirmation = False
        else:
            zero_expenses.update(zero_fields)
            nonzero_expenses.update(positive_fields)
            stock_presence.update(stock_values)
            later_confirmation = bool(_QUANTITY_LATER_CONFIRMED.search(clause)) or (
                later_confirmation and bool(_QUANTITY_FOLLOWING_COUNT.match(clause))
            )
            if later_confirmation:
                # 同一备注中的明确补核，只更新本分句实际核实到的字段。
                unconfirmed.difference_update(clause_fields)
            fields.update(vehicle_fields)
            counted.update(quantities)
            reference_only = _QUANTITY_REFERENCE_ONLY.search(clause)
            if allow_review_confirmation and _QUANTITY_CONFIRMED.search(clause) and not reference_only:
                fields.update(labels)
            else:
                labels_only.update(labels)
                if reference_only:
                    labels_only.update(hints - vehicle_fields - quantities)
            if original_clause:
                positive_clauses.append(original_clause)

    # 名词可以用来读懂分组范围。作为备注或证据时，提到字段不能代替核实依据。
    fields.update(counted)
    amount_only = not fields and _QUANTITY_AMOUNT_TEXT.search(text) is not None
    mentioned_only = bool(labels_only - fields) or (not fields and bool(_QUANTITY_COUNT_MENTION.search(text)))
    if scope_label and not amount_only:
        fields.update(labels_only)
    return _QuantityText(
        fields - unconfirmed, unconfirmed, unnamed_pending,
        "；".join(positive_clauses) if contains_pending_language else original,
        amount_only, mentioned_only, zero_expenses, nonzero_expenses, stock_presence,
    )


def _quantity_review_fields(
    scope: str, groups: Sequence[Mapping[str, Any]], decision: Mapping[str, Any], legacy_title: str = "",
    *, fiscal_year: Optional[int] = None,
) -> Tuple[set[str], Dict[str, str], str, set[str], set[str], set[bool]]:
    # 范围标识可限制核实对象，但总体标题列举的多个项目不能作为核实依据。
    identifiers = [scope, str(decision.get("count_field") or "")]
    labels = [legacy_title]
    subjects = []
    for group in groups:
        identifiers.extend(str(group.get(key) or "") for key in ("sub_check_id", "relation_id", "count_field"))
        subjects.append(str(group.get("subject") or ""))
        labels.extend(str(group.get(key) or "") for key in ("title", "detail"))
    tokens = re.findall(r"[a-z_]+", " ".join(identifiers).lower())
    explicit_fields = {
        field for token in tokens if token not in {"overseas", "reception"}
        for field in _QUANTITY_SUBCHECK_FIELDS.get(token, ())
    }
    label_fields = _quantity_text_fields(
        "。".join(label for label in labels if not _compact_norm(label).startswith("三公经费数量要素披露")),
        explicit_fields, scope_label=True,
    ).fields
    subject_fields = _quantity_text_fields("。".join(subjects), set(), scope_label=True).fields
    scoped = explicit_fields or subject_fields
    hints = scoped | label_fields | {field for token in tokens for field in _QUANTITY_SUBCHECK_FIELDS.get(token, ())}
    note = str(decision.get("note") or "").strip()
    evidence = str(decision.get("evidence_reference") or "").strip()
    noted = _quantity_text_fields(note, hints, fiscal_year=fiscal_year)
    cited = _quantity_text_fields(evidence, hints | noted.fields, fiscal_year=fiscal_year)

    # 兼容旧版已按购置数量或整车范围保存的人工不适用结论。
    if decision.get("decision") == "not_applicable":
        compact_note = _compact_norm(unicodedata.normalize("NFKC", note))
        legacy_no_vehicle = _declares_no_vehicle_stock(note) and re.search(r"且无(?:公务用车)?购置计划", compact_note)
        if legacy_no_vehicle:
            noted.fields.add("vehicle_stock")
            noted.stock_presence.add(False)
        if legacy_no_vehicle or (explicit_fields == {"vehicle_purchase"} and _LEGACY_ZERO_PURCHASE.fullmatch(compact_note)):
            noted.fields.add("vehicle_purchase")
            noted.zero_expenses.add("vehicle_purchase")

    # 旧快照也可能把待核结论写进证据栏，两处文字都要参与判定。
    possible_fields = hints | noted.fields | cited.fields
    unconfirmed: Dict[str, str] = {}
    zero_fields = noted.zero_expenses | cited.zero_expenses
    positive_fields = noted.nonzero_expenses | cited.nonzero_expenses
    for parsed, raw in ((noted, note), (cited, evidence)):
        pending_fields = parsed.unconfirmed
        if parsed.unnamed_pending:
            pending_fields = pending_fields | ((possible_fields - parsed.fields) or possible_fields)
        for count_field in pending_fields:
            unconfirmed.setdefault(count_field, raw)

    # 分组标题只是范围。只核实金额的备注不能借用分组或原件中的数量结案。
    fields = noted.fields
    if not (noted.fields or noted.unconfirmed or noted.unnamed_pending or noted.amount_only or noted.mentioned_only):
        fields = cited.fields
    if not (fields or unconfirmed or noted.amount_only or cited.amount_only or noted.mentioned_only or cited.mentioned_only):
        fields = scoped or label_fields
    if scoped:
        fields = fields & scoped
    # 补核备注是人工结论的依据。旧引文另列来源，不能冒充人工确认的新值。
    display = cited.positive_text if fields <= cited.fields and not fields <= noted.fields else noted.positive_text
    if (noted.fields & fields and cited.fields & fields and cited.positive_text
            and _compact_norm(noted.positive_text) != _compact_norm(cited.positive_text)):
        display = noted.positive_text.rstrip("。；") + "；原件引文（供对照，补核结论以备注为准）：" + cited.positive_text
    display = display or cited.positive_text
    if str(decision.get("decision") or "") == "not_applicable" and "vehicle_stock" in fields and _declares_no_vehicle_stock(note):
        display = note
    return fields - unconfirmed.keys(), unconfirmed, display, zero_fields, positive_fields, noted.stock_presence | cited.stock_presence


def _final_checklist_evidence_rows(
    oid: str,
    title: str,
    rule: str,
    sub_check: str,
    status: str,
) -> List[int]:
    """只让直接核验该行要求的回执参与状态判定。"""
    t = _compact_norm(title)
    passed = status in {"pass", "passed", "completed"}
    if rule == "V33-002" or (oid == _TABLE_PRESENCE_OBLIGATIONS["final"] and not rule):
        table_row = _FINAL_TABLE_ALIASES.get(_table_title_key(sub_check))
        if table_row is None:
            table_row = _FINAL_TABLE_ALIASES.get(_table_title_key(title))
        if table_row is not None:
            return [table_row]
        if sub_check and sub_check != f"{oid}:{rule}":
            return [26]
        return list(_FINAL_TABLE_ROWS)
    if rule in {"V33-108", "V33-224"} and passed and not sub_check.startswith("three_public:detail:"):
        return [14]  # 核对表文通过须以实际取到三公表数据为前提。
    if (oid == "OBL-STRUCT-EMPTY-STATEMENT" or rule == "CMM-026") and passed:
        return list(_REQUIRED_TABLE_ROWS)  # 只显示子项回执，见 _record_positive。

    if oid == _FINAL_COUNTS_OBLIGATION:
        if sub_check.startswith("quantity:"):
            row = _FINAL_QUANTITY_ROWS.get(sub_check.partition(":")[2])
            return [row] if row is not None else []
        if status in {"verified_ok", "not_applicable", "pending"} and not rule:
            full_title = get_obligation(oid).title
            if t in {oid, "三公经费数量要素披露", _compact_norm(full_title)}:
                return [18, 19, 20]
            return _mentioned_quantity_rows(t)
        return []  # 规则总回执同时覆盖金额，数量应按关系级回执分别判断。
    if oid == "OBL-SG-DISCLOSURE" and sub_check.startswith("three_public:reception_quantity:"):
        return [20]
    if oid == "OBL-SG-COMPLETION" and sub_check.startswith("quantity:"):
        return []  # 同一数量回执已在 OBL-SG-COUNTS 处理。
    if rule == "V33-244":
        # 算式回执可阻止存在冲突时结案，合计通过由各字段的披露证据判定。
        if sub_check == "three_public:决算:total_actual:sum":
            return [16]
        if sub_check == "three_public:决算:vehicle_purchase_operation:sum":
            return [17]
    if rule in {"V33-224", "CMM-001"} and sub_check.startswith("three_public:detail:"):
        indicator = sub_check.split(":")[2]
        if indicator in {"vehicle_purchase", "vehicle_operation"}:
            return [17]
        if indicator in {"overseas", "vehicle_purchase_operation", "reception"}:
            return [16]
    if oid == "OBL-SG-YOY":
        return [15]
    if oid == "OBL-STRUCT-SECTIONS" or rule == "CMM-023":
        if status != "not_applicable" and (not t or t.startswith("报告结构与章节模板齐全")):
            return [26]  # 整体结构尚待核验，不影响各独立行已有的正文证据。
    if oid == "OBL-DISCLOSURE-PROCUREMENT" and status == "verified_ok":
        return [23]

    # 已明确指出整个项目的历史复核记录仍可作为依据。
    if not rule:
        for row, label in _FINAL_SECTIONS_BY_ROW.items():
            if re.fullmatch(label + r"(?:介绍)?", t):
                return [row]
        if "功能分类项级科目" in t and "公开到" in t:
            return [9]
        if "经济分类款级科目" in t and "公开到" in t:
            return [11]
    return [26]


def _final_finding_checklist_row(item: Mapping[str, Any]) -> int:
    """表中有错、表文不符等编制问题统一归入编制规范行。"""
    location = item.get("location")
    location = location if isinstance(location, Mapping) else {}
    rule = str(item.get("rule_id") or "").strip().upper()
    oids = set(item.get("obligation_ids") or ())
    if item.get("obligation_id"):
        oids.add(item["obligation_id"])
    if oids.intersection({
        "OBL-TEXT-AMOUNT-FORMAT", "OBL-TEXT-AMOUNT-UNIT", "OBL-TEXT-TYPO",
        "OBL-TEXT-YEAR", "OBL-STRUCT-PUNCTUATION", "OBL-STRUCT-TERMINOLOGY",
    }) or rule in {"CMM-008", "CMM-009", "CMM-010", "CMM-011", "CMM-012", "CMM-018"}:
        return 26
    title = _compact_norm(item.get("title"))
    message = _compact_norm(item.get("message"))

    if rule == "V33-245" or "OBL-SG-YOY" in oids:
        return 15
    if any(
        re.search(rf"{_FINAL_MISSING}[^。；]{{0,16}}公务用车(?:购置|运行(?:维护)?)费", statement)
        for statement in (title, message)
    ):
        return 17

    # 保留旧快照里的明确缺表结论。使用问题断言的表名，不从举例或证据引用推断。
    for statement in (title, message):
        missing_table = re.match(rf"^(?:报告)?{_FINAL_MISSING}(?:独立的|表[：:])?(?P<name>[^：:。；，]+)", statement)
        if missing_table:
            target = missing_table["name"]
            row = _FINAL_TABLE_ALIASES.get(_table_title_key(target))
            if row is not None:
                return row
    if rule == "V33-002" and any(s.startswith(("缺失表", "缺失独立的", "缺少")) for s in (title, message)):
        row = _FINAL_TABLE_ALIASES.get(_table_title_key(location.get("table")))
        if row is not None:
            return row

    count_field = str(location.get("count_field") or "")
    if count_field in _FINAL_QUANTITY_ROWS:
        return _FINAL_QUANTITY_ROWS[count_field]
    if rule == "V33-246" or oids.intersection({"OBL-SG-COUNTS", "OBL-SG-DISCLOSURE"}):
        for row, label in _FINAL_QUANTITY_LABELS.items():
            if any(re.search(rf"(?:{_FINAL_MISSING}(?:{label})|(?:{label}){_FINAL_MISSING})", s) for s in (title, message)):
                return row

    if rule == "V33-SG-COMPLETION" or "OBL-SG-COMPLETION" in oids:
        item_key = location.get("item_key")
        if item_key in {"vehicle_purchase", "vehicle_operation"}:
            return 17
        if item_key in {"overseas", "reception"}:
            return 16

    for statement in (title, message):
        if re.search(r"未(?:公开|细化|列示)到(?:功能分类)?项级|缺(?:少|失)(?:功能分类)?项级(?:科目|明细)", statement):
            return 9
        if re.search(r"未(?:公开|细化|列示)到(?:经济分类)?款级|缺(?:少|失)(?:经济分类)?款级(?:科目|明细)", statement):
            return 11
        for row, label in _FINAL_SECTIONS_BY_ROW.items():
            if re.match(rf'^(?:报告)?{_FINAL_MISSING}[“《]?(?:{label})[”》]?(?:章节|一节|[。；，]|$)', statement):
                return row
    return 26


_GENERIC_MULTI_TARGET_OBLIGATIONS = frozenset(
    {
        "OBL-STRUCT-NINE-TABLES",
        "OBL-STRUCT-BUDGET-TABLES",
        "OBL-STRUCT-EMPTY-STATEMENT",
        "OBL-STRUCT-SECTIONS",
        "OBL-STRUCT-TABLE-NAMES",
        "OBL-CROSS-BUDGET-TABLES",
        "OBL-STRUCT-NUMBER-VALIDITY",
        "OBL-INTERNAL-DETAIL-ROW",
        "OBL-INTERNAL-TABLE-TOTAL",
    }
)

_OBLIGATION_CHECKLIST_ROWS_MAP: Dict[str, Tuple[int, ...]] = {
    "OBL-INTERNAL-T1-BALANCE": (4,),
    "OBL-INTERNAL-T1-BUDGET": (4,),
    "OBL-TXT-T1": (4,),
    "OBL-CROSS-T1-T2": (4,),
    "OBL-CROSS-T1-T3": (4,),
    "OBL-CROSS-T1-IDENTITY": (4,),
    "OBL-INTERNAL-T2-TOTAL": (5,),
    "OBL-INTERNAL-T2-BUDGET": (5,),
    "OBL-TXT-T2": (5,),
    "OBL-CROSS-T2-T4": (5,),
    "OBL-INTERNAL-T3-TOTAL": (6,),
    "OBL-INTERNAL-T3-BUDGET-TOTAL": (6,),
    "OBL-TXT-T3": (6,),
    "OBL-INTERNAL-T4-BUDGET": (7,),
    "OBL-CROSS-FISCAL-TOTAL": (7,),
    "OBL-CROSS-T4-T5": (7,),
    "OBL-CROSS-T4-FUNDS": (7,),
    "OBL-TXT-T4": (7,),
    "OBL-TXT-T5": (9,),
    "OBL-TXT-FINAL-DETAIL": (9,),
    "OBL-TXT-BUDGET-MAIN-CONTENT": (9,),
    "OBL-TXT-BUDGET-NAME": (9,),
    "OBL-INTERNAL-HIERARCHY-BUDGET": (9,),
    "OBL-TXT-T7": (14,),
    "OBL-SG-TABLE-TEXT": (14,),
    "OBL-SG-BUDGET-TABLE": (14,),
    "OBL-SG-YOY": (15,),
    "OBL-SG-DISCLOSURE": (16,),
    "OBL-SG-TOTAL": (16,),
    "OBL-SG-ITEMS": (16,),
    "OBL-SG-COMPLETION": (17,),
    "OBL-TREND-DIRECTION": (21,),
    "OBL-TREND-COMPARATIVE-LOGIC": (21,),
    "OBL-TREND-ZERO-BASE": (21,),
    "OBL-TREND-COMPLETION-RATE": (21,),
    "OBL-TXT-BUDGET-EXPLANATION": (21,),
    "OBL-DISCLOSURE-PROCUREMENT": (23,),
    "OBL-PERF-TARGET": (24,),
    "OBL-PERF-PHASE-AMOUNT": (24,),
    "OBL-PERF-ZERO-COUNT": (24,),
    "OBL-PERF-ELEMENTS": (24,),
}

_OBLIGATION_CHECKLIST_EXACT_MAP: Dict[str, int] = {
    k: v[0] for k, v in _OBLIGATION_CHECKLIST_ROWS_MAP.items()
}

_RULE_CHECKLIST_ROWS_MAP: Dict[str, Tuple[int, ...]] = {
    "V33-214": (4,),
    "V33-101": (4,),
    "V33-102": (4,),
    "V33-225": (4,),
    "V33-200": (4,),
    "V33-201": (4,),
    "BUD-101": (4,),
    "V33-240": (5,),
    "V33-103": (5,),
    "V33-226": (5,),
    "V33-204": (5,),
    "BUD-117": (5,),
    "V33-241": (6,),
    "V33-104": (6,),
    "V33-220": (6,),
    "BUD-102": (6,),
    "V33-119": (7,),
    "V33-105": (7,),
    "V33-221": (7,),
    "V33-242": (7,),
    "V33-202": (7,),
    "V33-252": (7,),
    "BUD-116": (7,),
    "V33-106": (9,),
    "V33-222": (9,),
    "V33-227": (9,),
    "V33-251": (9,),
    "BUD-109": (9,),
    "BUD-118": (9,),
    "BUD-120": (9,),
    "BUD-103": (10, 11),
    "V33-243": (10, 11),
    "V33-117": (10, 11),
    "V33-107": (10, 11),
    "V33-223": (10, 11),
    "V33-203": (10, 11),
    "V33-108": (14,),
    "V33-224": (14,),
    "BUD-104": (14,),
    "V33-245": (15,),
    "V33-121": (16,),
    "V33-244": (16,),
    "V33-246": (16,),
    "V33-SG-COMPLETION": (17,),
    "BUD-121": (23,),
    "BUD-108": (24,),
    "BUD-122": (24,),
    "V33-PERF-PHASE-AMOUNT": (24,),
    "CMM-025": (24,),
    "BUD-123": (21,),
    "CMM-005": (21,),
    "CMM-006": (21,),
    "CMM-007": (21,),
    "V33-TREND-COMPLETION-RATE": (21,),
}


def _match_text_checklist_idx(text: str, *, rule_id: str = "") -> Optional[int]:
    """按“最具体完整表名/结构项优先于短子串”的规则匹配检查表行索引（0..26）。"""
    t = str(text or "").strip()
    rid = str(rule_id or "").strip().upper()
    if not t and not rid:
        return None

    if ("机构设置" in t or "单位构成" in t) and "目录" not in t:
        return 1
    if "主要职能" in t or "主要职责" in t:
        return 0
    if "名词解释" in t:
        return 3

    # 先匹配最长/特定表名，避免被短表名（如“收入支出决算总表”“支出决算表”）错误截胡
    if "国有资本" in t:
        return 13
    if "政府性基金" in t and "国有资本" not in t:
        return 12
    if any(k in t for k in ("三公", "因公出国", "公务用车", "公务接待", "保有量")):
        if "批次" in t or "接待" in t:
            return 20
        if "保有量" in t or "购置数" in t or "车辆" in t:
            return 19
        if "团组" in t or "出国" in t:
            return 18
        if "运行费" in t and "购置费" in t:
            return 17
        if "增减" in t or "同比" in t or "零基数" in t:
            return 15
        if "表" in t and "三公" in t:
            return 14
        return 16

    if "财政拨款收入支出决算总表" in t or "财政拨款收支预算总表" in t:
        return 7
    if (
        "一般公共预算财政拨款基本支出决算表" in t
        or "基本支出部门预算经济分类" in t
        or "经济分类预算表" in t
        or "经济分类" in t
        or "基本支出" in t
    ):
        if "经济分类" in t or "款级" in t or "302" in t or "公用经费" in t or "人员经费" in t:
            return 11
        return 10
    if (
        "一般公共预算财政拨款支出决算表" in t
        or "一般公共预算支出功能分类预算表" in t
        or "功能分类" in t
        or "项级" in t
        or "漏列" in t
    ):
        if any(k in t for k in ("缺少", "缺失")) and not any(k in t for k in ("项级", "功能分类", "漏列")):
            return 8
        return 9
    if ("收入支出决算总表" in t or "财务收支预算总表" in t) and ("同比" not in t and "增减" not in t):
        return 4
    if "收入决算表" in t or "收入预算总表" in t:
        return 5
    if "支出决算表" in t or "支出预算总表" in t:
        return 6

    if "机关运行经费" in t:
        return 22
    if "政府采购" in t:
        return 23
    if "绩效" in t:
        return 24
    if "国有资产" in t:
        return 25
    if "同比" in t or "收支增减" in t or rid in ("CMM-005", "CMM-007", "V33-TREND-COMPLETION-RATE"):
        return 21
    return None


def _map_obligation_to_checklist_indices(
    obligation_id: str,
    title: str = "",
    *,
    rule_id: str = "",
    sub_check_id: str = "",
    report_kind: str = "",
    status: str = "",
) -> List[int]:
    """将检查义务或回执精确映射到检查表行索引列表（0..26）；禁止以单一粗粒度义务误标全表。"""
    oid = str(obligation_id or "").strip().upper()
    rid = str(rule_id or "").strip().upper()
    t = f"{title or ''} {sub_check_id or ''}".strip()
    t_lower = t.lower()

    if rid == "V33-003":
        # V33-003 仅检查文件页数和体积阈值，不能代替 V33-002/BUD-001 证明九张表齐全
        return [26]

    if report_kind == "final":
        return _final_checklist_evidence_rows(oid, title, rid, sub_check_id, status)

    if oid in _OBLIGATION_CHECKLIST_ROWS_MAP:
        return list(_OBLIGATION_CHECKLIST_ROWS_MAP[oid])

    if oid in ("OBL-TXT-T6", "OBL-CROSS-T5-T6", "OBL-INTERNAL-BASIC-EXPENSE", "OBL-CROSS-SAN-GONG-ECON"):
        if any(k in t for k in ("经济", "款级", "302", "人员经费", "公用经费")):
            return [11]
        return [10]

    if oid == "OBL-TXT-FUND-DETAIL":
        if "国有资本" in t and "政府性基金" not in t:
            return [13]
        if "政府性基金" in t and "国有资本" not in t:
            return [12]
        return [12, 13]

    if oid == "OBL-SG-COUNTS" or (rid == "BUD-115"):
        rows: List[int] = []
        if "出国" in t or "团组" in t or "overseas" in t_lower:
            rows.append(18)
        if any(k in t for k in ("车", "保有量", "购置数")) or any(k in t_lower for k in ("vehicle", "car")):
            rows.append(19)
        if "接待" in t or "批次" in t or "reception" in t_lower:
            rows.append(20)
        return rows or [18, 19, 20]

    if oid in ("OBL-STRUCT-NINE-TABLES", "OBL-STRUCT-BUDGET-TABLES") or rid in ("V33-002", "BUD-001"):
        specific = _match_text_checklist_idx(t, rule_id=rid)
        if specific is not None:
            return [specific]
        # 同义务下非九表完整性核查规则（如只含附带核验的子规则）不得扩张为九张表全通过
        if rid and rid not in ("V33-002", "BUD-001"):
            return [26]
        # 仅证实“表存在性”行，绝不覆盖三公细化/数量等说明行（15..20）
        return [4, 5, 6, 7, 8, 10, 12, 13, 14]

    if oid == "OBL-STRUCT-SECTIONS" or rid == "CMM-023":
        specific = _match_text_checklist_idx(t)
        if specific is not None:
            return [specific]
        cols = [0, 1, 2, 3, 23, 25, 26]
        if str(report_kind or "").strip().lower() == "budget":
            cols.append(24)
        return sorted(set(cols))

    if oid == "OBL-STRUCT-EMPTY-STATEMENT" or rid == "CMM-026":
        specific = _match_text_checklist_idx(t)
        return [specific] if specific is not None else [12, 13, 14]

    if oid.startswith("OBL-SG-"):
        return [14]
    if oid.startswith("OBL-PERF-"):
        return [24]
    if oid.startswith("OBL-TREND-"):
        return [21]
    if oid.startswith(("OBL-STRUCT-", "OBL-TEXT-", "OBL-NARRATIVE-", "OBL-PROFILE-", "OBL-AI-")):
        specific = _match_text_checklist_idx(t)
        return [specific] if specific is not None else [26]

    if rid in _RULE_CHECKLIST_ROWS_MAP:
        return list(_RULE_CHECKLIST_ROWS_MAP[rid])

    specific = _match_text_checklist_idx(t, rule_id=rid)
    return [specific] if specific is not None else [26]


def _map_obligation_to_checklist_idx(obligation_id: str, title: str = "") -> int:
    """将检查义务精准映射到 28 项公开情况检查表行索引（0..26），优先使用义务代码。"""
    oid = str(obligation_id or "").strip().upper()
    t = str(title or "").strip()
    if oid == "OBL-SG-COUNTS" and not any(
        k in t for k in ("接待", "批次", "出国", "团组", "车", "保有量", "购置数")
    ):
        return 19
    return _map_obligation_to_checklist_indices(oid, t)[0]


def _map_card_to_checklist_idx(card: Mapping[str, Any], *, report_kind: str = "final") -> int:
    """将已确认问题精准映射到 28 项公开情况检查表的对应行索引（0-based, 0..26），与义务映射共用口径。"""
    item = card.get("raw_issue") or {}
    if report_kind == "final":
        return _final_finding_checklist_row({
            **item,
            "title": item.get("title") or card.get("title"),
            "message": item.get("message") or card.get("desc"),
        })
    rule_id = str(item.get("rule_id") or "").upper()
    text = f"{card.get('title', '')} {card.get('desc', '')}".strip()

    raw_obs: List[str] = []
    for raw_o in item.get("obligation_ids") or []:
        s = str(raw_o or "").strip().upper()
        if s and s not in raw_obs:
            raw_obs.append(s)
    single_o = str(item.get("obligation_id") or "").strip().upper()
    if single_o and single_o not in raw_obs:
        raw_obs.append(single_o)

    # 1. 优先查特定表/义务精确映射（跳过覆盖多张表的概括型义务，让后者继续走完整表名消歧）
    for oid in raw_obs:
        if oid in _GENERIC_MULTI_TARGET_OBLIGATIONS:
            continue
        return _map_obligation_to_checklist_idx(oid, text)

    # 2. 完整表名/结构长名称优先于短子串，防止 T4 等长表名被 T1 短名抢先截胡
    matched = _match_text_checklist_idx(text, rule_id=rule_id)
    if matched is not None:
        return matched

    if rule_id in _RULE_CHECKLIST_ROWS_MAP:
        return _RULE_CHECKLIST_ROWS_MAP[rule_id][0]

    # 默认落入第 27 项「报告编制规范」（封面、目录、模板残留、文字单位、数字小数千分位、错别字、名称用语等）
    return 26


def _checklist_receipts(status_payload: Mapping[str, Any]) -> list:
    review = _mapping(status_payload.get("review_report"))
    meta = _mapping(_mapping(status_payload.get("result")).get("meta"))
    receipts = review.get("check_receipts")
    if not isinstance(receipts, list):
        receipts = meta.get("check_receipts")
    return [receipt for receipt in receipts if isinstance(receipt, Mapping)] if isinstance(receipts, list) else []


def _collect_checklist_row_evidence_state(
    status_payload: Mapping[str, Any],
    *,
    report_kind: str = "",
    fiscal_year: Optional[int] = None,
    quantity_facts: Optional[Mapping[str, RowEvidence]] = None,
    nonzero_quantity_expenses: frozenset[str] = frozenset(),
    require_quantity_evidence: bool = False,
    quantity_pdf_pages: int = 0,
    source_mismatch: bool = False,
) -> Dict[int, Dict[str, Any]]:
    """汇总每行检查项的通过回执、未完成阻塞项与人工补核结论（verified_ok / not_applicable）。"""
    rr = status_payload.get("review_report") if isinstance(status_payload.get("review_report"), Mapping) else {}
    res_block = status_payload.get("result") if isinstance(status_payload.get("result"), Mapping) else {}
    res_meta = res_block.get("meta") if isinstance(res_block.get("meta"), Mapping) else {}

    eff_kind = str(
        report_kind
        or status_payload.get("report_kind")
        or res_meta.get("report_kind")
        or ""
    ).strip().lower()

    coverage = rr.get("obligation_coverage")
    if not isinstance(coverage, Mapping):
        coverage = res_meta.get("obligation_coverage")
    coverage = coverage if isinstance(coverage, Mapping) else {}

    ob_review = rr.get("obligation_review")
    ob_review = ob_review if isinstance(ob_review, Mapping) else {}
    is_review_done = _is_review_completed(status_payload)

    decisions_map: Dict[str, Mapping[str, Any]] = {}
    raw_hd = status_payload.get("human_decisions")
    if isinstance(raw_hd, Mapping):
        for k, v in raw_hd.items():
            if isinstance(v, Mapping):
                decisions_map[str(v.get("issue_id") or k)] = v
    elif isinstance(raw_hd, list):
        for v in raw_hd:
            if isinstance(v, Mapping) and v.get("issue_id"):
                decisions_map[str(v["issue_id"])] = v
    for v in rr.get("human_decisions") or []:
        if isinstance(v, Mapping) and v.get("issue_id"):
            iid = str(v["issue_id"])
            if iid not in decisions_map:
                decisions_map[iid] = v

    raw_by_id = _extract_candidate_records(status_payload)
    open_finding_oids: set[str] = set()
    open_finding_rows: set[Tuple[str, int]] = set()
    for iid, cand in raw_by_id.items():
        dec_st = str((decisions_map.get(iid) or {}).get("status") or "").strip().lower()
        if dec_st == "no_issue":
            continue
        sev = str(cand.get("severity") or "").strip().lower()
        if sev == "info" or cand.get("_from_bucket") == "tips":
            continue
        if is_formal_finding(cand) or dec_st in {"confirmed", "in_package", "needs_review"}:
            oids = [str(o) for o in (cand.get("obligation_ids") or []) if o]
            if cand.get("obligation_id"):
                oids.append(str(cand["obligation_id"]))
            if eff_kind == "final":
                row = _final_finding_checklist_row(cand)
                open_finding_rows.update((oid, row) for oid in oids)
            else:
                open_finding_oids.update(oids)

    groups_by_obligation_scope: Dict[str, Dict[str, List[Mapping[str, Any]]]] = {}
    for raw_groups in (rr.get("unfinished_check_groups"), res_meta.get("unfinished_check_groups")):
        if isinstance(raw_groups, list):
            for grp in raw_groups:
                if not isinstance(grp, Mapping) or not grp.get("blocks_completion"):
                    continue
                ds = str(grp.get("decision_scope") or "").strip()
                if not ds:
                    continue
                for boid in grp.get("blocking_obligation_ids") or []:
                    if boid:
                        groups_by_obligation_scope.setdefault(str(boid), {}).setdefault(ds, []).append(grp)

    row_state: Dict[int, Dict[str, Any]] = {}

    def _bucket(r_idx: int) -> Dict[str, Any]:
        return row_state.setdefault(
            r_idx,
            {
                "unresolved_items": [],
                "verified_ok_notes": [],
                "not_applicable_notes": [],
                "passed_notes": [],
                "partial_notes": [],
            },
        )

    def _append_unique(lst: List[str], val: str) -> None:
        if val and val not in lst:
            lst.append(val)

    def _record_positive(
        row: int, field: str, note: str, *, oid: str = "", rule: str = "", whole_obligation: bool = False
    ) -> None:
        if row == 26:
            field = "partial_notes"
        elif eff_kind == "final" and row in _FINAL_DIRECT_ROWS and not whole_obligation:
            field = "partial_notes"  # 关系或规则通过只能作为该行的一部分依据。
        elif row in (_FINAL_TABLE_ROWS if eff_kind == "final" else _REQUIRED_TABLE_ROWS):
            # 空表说明和正文披露只证明各自的子项。三公表的表文核对和预算表内公式
            # 有通过回执时也能证明表存在，因为这些规则必须取到该表的数据。
            proves_presence = (
                rule == _TABLE_PRESENCE_RULES.get(eff_kind)
                or row == 14 and rule in ({"V33-108", "V33-224"} if eff_kind == "final" else {"BUD-104"})
                or whole_obligation and oid == _TABLE_PRESENCE_OBLIGATIONS.get(eff_kind)
            )
            if not proves_presence or field == "not_applicable_notes":
                field = "partial_notes"
        _append_unique(_bucket(row)[field], note)

    compilation_passed_rules: set[str] = set()
    compilation_verified_obligations: set[str] = set()
    resolved_ob_ids: set[str] = set()
    quantity_scope_decisions: Dict[str, List[Tuple[str, str]]] = {}
    quantity_amount_evidence: Dict[str, Dict[bool, List[str]]] = {}
    quantity_stock_evidence: Dict[bool, List[str]] = {}
    for ob_item in ob_review.get("items") or []:
        if not isinstance(ob_item, Mapping):
            continue
        oid = str(ob_item.get("obligation_id") or "").strip()
        title = str(ob_item.get("title") or oid or "检查项").strip()

        scoped = ob_item.get("scope_decisions") if isinstance(ob_item.get("scope_decisions"), Mapping) else {}
        scope_groups = groups_by_obligation_scope.get(oid, {})
        req_scopes = set(scope_groups)
        if eff_kind == "final" and oid == _FINAL_COUNTS_OBLIGATION:
            active_scopes = req_scopes or set(scoped) or {""}
            for scope in sorted(active_scopes):
                record = scoped.get(scope)
                if not isinstance(record, Mapping):
                    record = ob_item if not scope or len(req_scopes) == 1 else {}
                decision = str(record.get("decision") or "").strip()
                fields, unconfirmed, note, zero_fields, positive_fields, stock_presence = _quantity_review_fields(
                    scope, scope_groups.get(scope, ()), record, title if not scope else "",
                    fiscal_year=fiscal_year,
                )
                source = "；".join(dict.fromkeys(
                    str(record[key]).strip().rstrip("。") for key in ("note", "evidence_reference") if record.get(key)
                ))
                for nonzero, expense_fields in ((False, zero_fields), (True, positive_fields)):
                    for field in expense_fields:
                        _append_unique(quantity_amount_evidence.setdefault(field, {}).setdefault(nonzero, []), source)
                for nonzero in stock_presence:
                    _append_unique(quantity_stock_evidence.setdefault(nonzero, []), source)
                if not fields and not unconfirmed and decision not in RESOLVED_OBLIGATION_DECISIONS:
                    fields = {field for row_fields in _QUANTITY_ROW_FIELDS.values() for field in row_fields}
                for field, pending_text in unconfirmed.items():
                    quantity_scope_decisions.setdefault(field, []).append(("pending", pending_text))
                for field in fields:
                    quantity_scope_decisions.setdefault(field, []).append((decision, note))
            continue

        if scoped or len(req_scopes) > 1:
            active_scopes = req_scopes or set(str(k) for k in scoped.keys())
            scope_decs: List[Tuple[str, str, Mapping[str, Any]]] = []
            for sk in sorted(active_scopes):
                rec = scoped.get(sk) if isinstance(scoped.get(sk), Mapping) else {}
                dec_val = str(rec.get("decision") or "").strip()
                scope_decs.append((sk, dec_val, rec))
            unresolved_scopes = [
                sk for sk, dec_val, _ in scope_decs if dec_val not in RESOLVED_OBLIGATION_DECISIONS
            ]
            decision_values = {dec_val for _, dec_val, _ in scope_decs}
            if unresolved_scopes:
                summary_decision = "pending"
            elif "verified_ok" in decision_values:
                summary_decision = "verified_ok"
            else:
                summary_decision = next(iter(decision_values), "")
            target_rows = _map_obligation_to_checklist_indices(
                oid, title, report_kind=eff_kind, status=summary_decision
            )
            if unresolved_scopes:
                for r_idx in target_rows:
                    _append_unique(_bucket(r_idx)["unresolved_items"], title)
            else:
                if oid:
                    resolved_ob_ids.add(oid)
                if decision_values == {"not_applicable"}:
                    notes = [
                        str(rec.get("note") or rec.get("evidence_reference") or "").strip()
                        for _, _, rec in scope_decs
                    ]
                    best_note = next((n for n in notes if n), "经人工复核判定不适用。")
                    for r_idx in target_rows:
                        _record_positive(r_idx, "not_applicable_notes", best_note, whole_obligation=True)
                elif decision_values <= {"verified_ok", "not_applicable"}:
                    if req_scopes and decision_values == {"verified_ok"}:
                        compilation_verified_obligations.add(oid.upper())
                    notes = [
                        str(rec.get("evidence_reference") or rec.get("note") or "").strip()
                        for _, dec_val, rec in scope_decs
                        if dec_val == "verified_ok"
                    ]
                    best_note = next((n for n in notes if n), "经人工核对无误。")
                    for r_idx in target_rows:
                        _record_positive(r_idx, "verified_ok_notes", best_note, oid=oid.upper(), whole_obligation=True)
            continue

        top_dec = str(ob_item.get("decision") or "").strip()
        target_rows = _map_obligation_to_checklist_indices(
            oid, title, report_kind=eff_kind, status=top_dec or "pending"
        )
        if not top_dec or top_dec == "pending":
            for r_idx in target_rows:
                _append_unique(_bucket(r_idx)["unresolved_items"], title)
        else:
            if oid:
                resolved_ob_ids.add(oid)
            if top_dec == "not_applicable":
                note_txt = str(ob_item.get("note") or ob_item.get("evidence_reference") or "").strip()
                for r_idx in target_rows:
                    _record_positive(r_idx, "not_applicable_notes", note_txt or "经人工复核判定不适用。",
                                     whole_obligation=True)
            elif top_dec == "verified_ok":
                note_txt = str(ob_item.get("evidence_reference") or ob_item.get("note") or "").strip()
                compilation_verified_obligations.add(oid.upper())
                for r_idx in target_rows:
                    _record_positive(
                        r_idx, "verified_ok_notes", note_txt or "经人工核对无误。",
                        oid=oid.upper(), whole_obligation=True,
                    )

    # 同一份报告中的零额与非零额可能出现在两个独立的复核范围，按数量字段统一判断。
    for field, amounts in quantity_amount_evidence.items():
        if len(amounts) == 2:
            sources = "；".join(dict.fromkeys([*amounts[False], *amounts[True]]))
            quantity_scope_decisions.setdefault(field, []).append(("pending", "本年决算金额证据矛盾：" + sources))
    if len(quantity_stock_evidence) == 2:
        sources = "；".join(dict.fromkeys([*quantity_stock_evidence[False], *quantity_stock_evidence[True]]))
        quantity_scope_decisions.setdefault("vehicle_stock", []).append(("pending", "车辆保有量证据矛盾：" + sources))

    quantity_proofs: Dict[str, Tuple[str, str]] = {}
    for field, scope_decisions in quantity_scope_decisions.items():
        decisions = {status for status, _ in scope_decisions}
        notes = list(dict.fromkeys(note for _, note in scope_decisions if note))
        if not decisions <= {"verified_ok", "not_applicable"}:
            pending_notes = [
                note.rstrip("。") for status, note in scope_decisions
                if status == "pending" and note
            ]
            for note in pending_notes or ["该项数量披露"]:
                _append_unique(_bucket(_FINAL_QUANTITY_ROWS[field])["unresolved_items"], note)
        elif field != "vehicle_stock" or "verified_ok" in decisions or any(_declares_no_vehicle_stock(note) for note in notes):
            decision = "verified_ok" if "verified_ok" in decisions else "not_applicable"
            quantity_proofs[field] = (decision, "；".join(notes))
        else:
            _append_unique(_bucket(19)["unresolved_items"], "车辆保有量")
    manually_resolved_quantity_fields = set(quantity_proofs)

    # 采集显式 check_receipts（检查回执），严格按行汇总通过与阻塞状态（两遍扫描确保未排除 fail 不被覆盖）
    receipts = _checklist_receipts(status_payload)

    blocked_or_failed_receipt_oids: set[str] = set()
    failed_receipt_rows: set[int] = set()
    parsed_receipts: List[Tuple[str, str, str, str, List[int], str, List[str]]] = []
    quantity_receipts: List[Tuple[Tuple[str, ...], str, str, List[str], str, bool]] = []
    quantity_source_pages: Dict[str, set[int]] = {}
    for rc in receipts:
        if not isinstance(rc, Mapping):
            continue
        rc_oid = str(rc.get("obligation_id") or "").strip()
        rc_rule = str(rc.get("rule_id") or "").strip().upper()
        rc_sub = str(rc.get("sub_check_id") or rc.get("table_name") or rc.get("subject") or "").strip()
        rc_title = str(rc.get("title") or rc.get("checklist_item") or "").strip()
        rc_st = str(rc.get("status") or "").strip().lower()
        if eff_kind == "final" and rc_oid == _FINAL_AI_OBLIGATION and not (rc.get("blocking") or rc.get("blocks_gate")):
            continue
        obligation = get_obligation(rc_oid)
        label = rc_title or (obligation.title if obligation else rc_oid) or rc_rule or "检查项"
        issue_refs = [str(ref) for ref in (rc.get("issue_refs") or []) if ref]
        if eff_kind == "final":
            source_fields: Tuple[str, ...] = ()
            if rc_oid == _FINAL_COUNTS_OBLIGATION and rc_sub.startswith("quantity:"):
                source_fields = _QUANTITY_SUBCHECK_FIELDS.get(rc_sub.partition(":")[2], ())
            elif rc_oid == "OBL-SG-DISCLOSURE" and rc_sub.startswith("three_public:reception_quantity:"):
                source_fields = _QUANTITY_ROW_FIELDS[20]
            if source_fields:
                sources = [ref for ref in rc.get("disclosure_sources") or () if isinstance(ref, Mapping)]
                pages = {
                    ref["page"] for ref in sources if type(ref.get("page")) is int and ref["page"] > 0
                    and ref.get("note") != "certified_blank_zero"
                    and (not quantity_pdf_pages or ref["page"] <= quantity_pdf_pages)
                    and (not ref.get("file_hash") or not status_payload.get("checksum")
                         or ref["file_hash"] == status_payload["checksum"])
                }
                formula = str(rc.get("formula") or "").strip()
                quantity_receipts.append((source_fields, rc_st, label, issue_refs, formula, bool(pages)))
                if rc_st in {"pass", "passed", "not_applicable"}:
                    for count_field in source_fields:
                        quantity_source_pages.setdefault(count_field, set()).update(pages)
                continue
        target_rows = _map_obligation_to_checklist_indices(
            rc_oid, rc_title, rule_id=rc_rule, sub_check_id=rc_sub, report_kind=eff_kind, status=rc_st
        )
        parsed_receipts.append((rc_oid, rc_rule, rc_sub, rc_st, target_rows, label, issue_refs))

        if not target_rows or (rc_oid and rc_oid in resolved_ob_ids):
            continue

        if rc_st in ("insufficient_data", "parse_error", "execution_error", "not_executed", "not_implemented", "pending"):
            if rc_oid:
                blocked_or_failed_receipt_oids.add(rc_oid)
            for r_idx in target_rows:
                failed_receipt_rows.add(r_idx)
                reason = str(rc.get("incomplete_reason") or "").strip()
                note = f"{label}（{reason}）" if reason and eff_kind == "final" else label
                _append_unique(_bucket(r_idx)["unresolved_items"], note)
        elif rc_st == "fail":
            all_dismissed = bool(issue_refs) and all(
                str((decisions_map.get(ref) or {}).get("status") or "").strip().lower() == "no_issue"
                for ref in issue_refs
            )
            if not (is_review_done and all_dismissed):
                if rc_oid:
                    blocked_or_failed_receipt_oids.add(rc_oid)
                for r_idx in target_rows:
                    failed_receipt_rows.add(r_idx)
                    _append_unique(_bucket(r_idx)["unresolved_items"], label)

    for rc_oid, rc_rule, rc_sub, rc_st, target_rows, label, issue_refs in parsed_receipts:
        if not target_rows or (rc_oid and rc_oid in resolved_ob_ids):
            continue
        # 一个关系级子回执可证明曾核对该处，但不能覆盖整项编制规范。
        is_rule_receipt = not rc_sub or rc_sub.upper() == f"{rc_oid.upper()}:{rc_rule}"
        table_proof_rule = rc_rule if is_rule_receipt or len(target_rows) == 1 else ""
        if rc_st == "not_applicable":
            for r_idx in target_rows:
                if r_idx in failed_receipt_rows:
                    continue
                _record_positive(r_idx, "not_applicable_notes", f"规则核查判定不适用（{label}）。")
        elif rc_st in ("pass", "passed", "completed"):
            if eff_kind != "final" and rc_oid and (rc_oid in blocked_or_failed_receipt_oids or rc_oid in open_finding_oids):
                continue
            for r_idx in target_rows:
                if r_idx in failed_receipt_rows or (rc_oid, r_idx) in open_finding_rows:
                    continue
                if is_rule_receipt and (eff_kind == "final" or r_idx == 26):
                    compilation_passed_rules.add(rc_rule)
                note = f"已通过子项检查（{label}）" if r_idx == 26 else f"已通过检查回执（{label}）"
                _record_positive(r_idx, "passed_notes", note, rule=table_proof_rule)
        elif rc_st == "fail":
            all_dismissed = bool(issue_refs) and all(
                str((decisions_map.get(ref) or {}).get("status") or "").strip().lower() == "no_issue"
                for ref in issue_refs
            )
            if is_review_done and all_dismissed and (eff_kind == "final" or rc_oid not in blocked_or_failed_receipt_oids):
                for r_idx in target_rows:
                    if r_idx in failed_receipt_rows or (rc_oid, r_idx) in open_finding_rows:
                        continue
                    if is_rule_receipt and (eff_kind == "final" or r_idx == 26):
                        compilation_passed_rules.add(rc_rule)
                    _record_positive(r_idx, "passed_notes", f"相关预警已人工复核排除（{label}）")

    independently_resolved = set(manually_resolved_quantity_fields)
    source_facts = quantity_facts or {}
    for field, fact in source_facts.items():
        if fact.passed and fact.pages and not source_mismatch:
            quantity_proofs.setdefault(field, ("pass", fact.detail.rstrip("。")))
            quantity_source_pages.setdefault(field, set()).update(fact.pages)
            independently_resolved.add(field)

    for fields, status, _, _, formula, cited in quantity_receipts:
        if source_mismatch:
            continue
        if status not in {"pass", "passed", "not_applicable"}:
            continue
        for field in fields:
            if field == "vehicle_stock" and status == "not_applicable":
                continue
            if field in source_facts:
                continue
            if status == "not_applicable":
                # “不适用”只是回执状态。须写明该分项决算为零或引用对应原文。
                zero_basis = re.search(
                    r"(?:决算(?:数)?(?:为|=)|actual\s*==\s*)0(?:\.0+)?(?![\d.])|金额为0不要求数量披露",
                    _compact_norm(formula), re.IGNORECASE,
                )
                if field in nonzero_quantity_expenses or require_quantity_evidence and not (zero_basis or cited):
                    continue
                quantity_proofs.setdefault(field, ("pass", formula.rstrip("。") if zero_basis else ""))
            elif require_quantity_evidence and not cited:
                continue
            else:
                quantity_proofs.setdefault(field, ("pass", ""))
            if len(fields) == 1:
                independently_resolved.add(field)

    for fields, status, label, refs, formula, cited in quantity_receipts:
        if status in {"pass", "passed"} or (status == "not_applicable" and "vehicle_stock" not in fields):
            continue
        if set(fields) <= manually_resolved_quantity_fields:
            continue
        if status != "fail" and len(fields) > 1 and set(fields) <= independently_resolved:
            continue
        if (status == "fail" and len(fields) == 1 and not refs and not cited
                and "说明未披露" in formula and fields[0] in source_facts and fields[0] in independently_resolved):
            # 原件定位到了历史回执漏读的字段。带问题引用的回执及已保存的人工决定仍按原结论处理。
            continue
        if status == "fail" and is_review_done and refs and all(
            (decisions_map.get(ref) or {}).get("status") == "no_issue" for ref in refs
        ):
            continue
        _append_unique(_bucket(_FINAL_QUANTITY_ROWS[fields[0]])["unresolved_items"], label)

    for row, fields in _QUANTITY_ROW_FIELDS.items():
        if not all(field in quantity_proofs for field in fields):
            if eff_kind == "final" and require_quantity_evidence:
                missing_labels = {
                    "overseas_groups": "出国团组数", "overseas_people": "出国人数",
                    "vehicle_purchase": "公务用车购置数量", "vehicle_stock": "车辆保有量",
                    "reception_batches": "接待批次", "reception_people": "接待人数",
                }
                missing = [missing_labels[field] for field in fields if field not in quantity_proofs]
                if missing:
                    _append_unique(_bucket(row)["unresolved_items"], "缺少" + "、".join(missing) + "的本年披露或零发生额依据")
            continue
        proofs = [quantity_proofs[field] for field in fields]
        statuses = {status for status, _ in proofs}
        notes = "；".join(dict.fromkeys(note for _, note in proofs if note))
        if statuses == {"not_applicable"}:
            _record_positive(row, "not_applicable_notes", notes or "经人工复核判定不适用。")
        elif statuses.intersection({"verified_ok", "not_applicable"}):
            _record_positive(row, "verified_ok_notes", notes or "经人工核对该项数量披露。")
        else:
            detail = "已核对两项数量披露或对应的无发生依据。"
            _record_positive(row, "passed_notes", detail + (notes + "。" if notes else ""))
        source_pages = [
            quantity_source_pages.get(count_field) or (source_facts[count_field].pages if count_field in source_facts else ())
            for count_field in fields
        ]
        if all(source_pages):
            _bucket(row)["quantity_source_pages"] = sorted({page for pages in source_pages for page in pages or ()})

    done_cov_statuses = {"completed", "pass", "passed", "not_applicable", "fail"}
    passed_cov_statuses = {"completed", "pass", "passed"}
    for inst in coverage.get("instances") or []:
        if not isinstance(inst, Mapping):
            continue
        oid = str(inst.get("obligation_id") or "").strip()
        if oid and oid in resolved_ob_ids:
            continue
        if eff_kind == "final" and oid == _FINAL_COUNTS_OBLIGATION:
            continue  # 整体执行状态不能替代任一字段的核验。
        inst_rule = str(inst.get("rule_id") or "").strip()
        st = str(inst.get("status") or "").strip().lower()
        is_blocking = bool(inst.get("blocking"))
        title = str(inst.get("title") or oid or "未完成检查项").strip()
        if eff_kind == "final" and oid == _FINAL_AI_OBLIGATION and not (is_blocking or inst.get("blocks_gate")):
            continue
        target_rows = _map_obligation_to_checklist_indices(
            oid, title, rule_id=inst_rule, report_kind=eff_kind, status=st
        )

        if is_blocking or (st and st not in done_cov_statuses):
            for r_idx in target_rows:
                reason = str(inst.get("incomplete_reason") or inst.get("detail") or inst.get("reason") or "").strip()
                note = f"{title}（{reason}）" if reason and eff_kind == "final" else title
                _append_unique(_bucket(r_idx)["unresolved_items"], note)
        elif st == "not_applicable":
            na_reason = str(inst.get("reason") or inst.get("incomplete_reason") or "").strip()
            for r_idx in target_rows:
                if r_idx in failed_receipt_rows:
                    continue
                _record_positive(r_idx, "not_applicable_notes", na_reason or f"不适用（{title}）。")
        elif st in passed_cov_statuses:
            # 若存在未过关的同义务回执或未排除的自动问题，不得据此标“是”
            if eff_kind != "final" and oid and (oid in blocked_or_failed_receipt_oids or oid in open_finding_oids):
                continue
            for r_idx in target_rows:
                if r_idx in failed_receipt_rows or (oid, r_idx) in open_finding_rows:
                    continue
                # 覆盖台账的 completed 也包含执行完成但判错的规则，不能直接当作通过。
                _record_positive(
                    r_idx, "passed_notes", f"已完成检查要求：{title}",
                    rule=inst_rule.upper() if st in {"pass", "passed"} else "",
                )

    compilation_missing = []
    for oid in _COMPILATION_OBLIGATIONS:
        if oid in compilation_verified_obligations:
            continue
        obligation = get_obligation(oid)
        checkers = obligation.checkers_for(eff_kind) if obligation else ()
        if not checkers or not compilation_passed_rules.issuperset(checkers):
            compilation_missing.append(obligation.title if obligation else oid)
    if not compilation_missing:
        _bucket(26)["passed_notes"].append("已核对封面、目录、正文结构及文字数字规范。")
    elif eff_kind == "final":
        _bucket(26)["compilation_missing"] = compilation_missing

    return row_state


def _is_review_completed(status_payload: Mapping[str, Any]) -> bool:
    """判断传入快照是否已达可读终态且人工复核已完成。"""
    raw_status = str(status_payload.get("status") or "").strip().lower()
    if raw_status and normalize_job_status(raw_status) not in COMPLETED_JOB_STATUSES:
        return False
    rr = status_payload.get("review_report") if isinstance(status_payload.get("review_report"), Mapping) else {}
    ob_review = rr.get("obligation_review") if isinstance(rr.get("obligation_review"), Mapping) else {}
    ob_session_status = str(ob_review.get("session_status") or "").strip().lower()
    top_review_completed = str(status_payload.get("review_status") or "").strip().lower() == "completed"
    return ob_session_status == "completed" or top_review_completed


def _final_ai_scope_note(status_payload: Mapping[str, Any]) -> str:
    meta = _mapping(_mapping(status_payload.get("result")).get("meta"))
    execution = _mapping(meta.get("ai_execution"))
    state = execution.get("state")
    if state == "not_requested" or execution.get("requested") is False or status_payload.get("use_ai_assist") is False:
        return "本次未启用 AI 语义复核。"
    if state in {"completed", "succeeded", "success"}:
        return "本次已执行 AI 语义复核。"
    if state:
        return "AI 语义复核未完整执行。"
    return "历史记录未注明 AI 语义复核执行状态。"


def build_customer_xlsx_bytes(
    job_id: str,
    status_payload: Mapping[str, Any],
    *,
    source_pdf_path: Optional[Path] = None,
    source_url: Optional[str] = None,
    published_at: Optional[str] = None,
    calendar_path: Optional[Path] = None,
    version_tag: Optional[str] = None,
    prior_upload_root: Optional[Path] = None,
) -> Tuple[bytes, str, ExportContext, List[Dict[str, Any]]]:
    """生成 V4 单文件双 Sheet《公开检查报告》并返回 (xlsx_bytes, filename, ctx, cards)。"""
    ctx = resolve_export_context(
        job_id,
        status_payload,
        source_url=source_url,
        published_at=published_at,
        calendar_path=calendar_path,
        version_tag=version_tag,
    )
    source_mismatch = False
    file_hash = ""
    expected_hash = expected_export_pdf_sha256(status_payload)
    final_report = ctx.report_kind == "final"
    if (final_report or expected_hash) and source_pdf_path and source_pdf_path.is_file():
        with source_pdf_path.open("rb") as original:
            file_hash = hashlib.file_digest(original, "sha256").hexdigest()
        source_mismatch = bool(expected_hash and expected_hash != file_hash)
        if source_mismatch:
            source_pdf_path = None  # 错版原件不得用于截图或任何达标页码。
    cards = collect_customer_cards(status_payload, ctx)
    populate_card_screenshots(cards, source_pdf_path, ctx)

    reg = StyleRegistry()
    st_canvas = reg.get(("11", "FF1E293B", False), CANVAS_BG, (None, None, None, None))
    thin_b = (("thin", "FFDCE5EC"), ("thin", "FFDCE5EC"), ("thin", "FFDCE5EC"), ("thin", "FFDCE5EC"))
    st_navy_l = reg.get(("11", "FFFFFFFF", False), "FF21465B", (None, None, None, None), 0, "left", "center", True)
    st_navy_r = reg.get(("11", "FFFFFFFF", False), "FF21465B", (None, None, None, None), 0, "right", "center", True)
    st_h1 = reg.get(("18", "FF1D3548", False), "FFFFFFFF", (None, None, None, None), 0, "left", "center", True)
    st_link_top = reg.get(("10.5", "FF245D74", True), "FFFFFFFF", (None, None, None, None), 0, "left", "center", True)
    st_sub = reg.get(("10", "FF486372", False), "FFFFFFFF", (None, None, None, None), 0, "left", "center", True)
    st_nav_hdr = reg.get(("10.5", "FF1D3548", False), "FFF1F5F9", thin_b, 0, "center", "center", True)
    st_switch = reg.get(("10.5", "FF1D4468", False), "FFE5EFF8", thin_b, 0, "center", "center", True)

    ws_s1 = SheetSpec(
        name="整改意见",
        col_widths={
            1: 2.8,
            2: 13.5,
            3: 13.8, 4: 13.8, 5: 13.8, 6: 13.8,
            7: 13.8, 8: 13.8, 9: 13.8, 10: 13.8,
            11: 2.8,
        },
        show_gridlines=False,
        zoom_scale=100,
    )

    issue_cnt = sum(1 for c in cards if c["kind"] == "issue")
    verify_cnt = sum(1 for c in cards if c["kind"] == "verify")

    # 动态计算导航胶囊需要几行（每行最多放 4 个，若最后一个格子刚好空出且有 source_url 可放公开页入口）
    total_pills = len(cards) + (1 if ctx.source_url else 0)
    nav_rows_count = max(1, (total_pills + 3) // 4) if cards else 1
    nav_start_row = 6
    nav_end_row = nav_start_row + nav_rows_count - 1
    sep_after_hdr = nav_end_row + 1
    cards_start_row = sep_after_hdr + 1

    ws_s1.row_heights[1] = 12
    ws_s1.fill_band(1, 1, 11, st_canvas)
    ws_s1.row_heights.update({2: 28, 3: 38, 4: 24, 5: 24, sep_after_hdr: 22})
    for nr in range(nav_start_row, nav_end_row + 1):
        ws_s1.row_heights[nr] = 26
    for rr in range(2, nav_end_row + 1):
        ws_s1.set(rr, 1, None, st_canvas)
        ws_s1.set(rr, 11, None, st_canvas)

    is_review_done = _is_review_completed(status_payload)
    ws_s1.set(2, 2, f"  {ctx.org_name} ｜ {ctx.year_label}{ctx.doc_label}公开检查报告", st_navy_l)
    ws_s1.merge(2, 2, 2, 7, style=st_navy_l)
    if cards:
        parts = [f"{issue_cnt} 项需整改"]
        if verify_cnt:
            parts.append(f"{verify_cnt} 项口径确认")
        stat_txt = "  ／  ".join(parts) + "   "
    elif is_review_done and ctx.report_kind == "unknown":
        stat_txt = "已复核 · 类型待确认   "
    elif is_review_done:
        stat_txt = "复核完成 · 0 项需整改   "
    else:
        stat_txt = "复核未完成 · 暂未定稿   "
    ws_s1.set(2, 8, stat_txt, st_navy_r)
    ws_s1.merge(2, 8, 2, 10, style=st_navy_r)

    ws_s1.set(3, 2, f"  {ctx.year_label}{ctx.doc_label}公开整改意见", st_h1)
    ws_s1.merge(3, 2, 3, 8, style=st_h1)
    checklist_link = "切换 → 公开情况检查表" if ctx.report_kind == "unknown" else "切换 → 28项公开情况检查表"
    ws_s1.set(3, 9, checklist_link, st_switch)
    ws_s1.merge(3, 9, 3, 10, style=st_switch)
    ws_s1.hyperlinks.append(("I3", "'公开情况检查表'!A1", "切换查看第2张工作表《公开情况检查表》", False))

    if ctx.source_url:
        url_line = f"  核对材料：《{ctx.filename}》（公开网址：{ctx.source_url}）"
        ws_s1.set(4, 2, url_line, st_link_top)
        ws_s1.merge(4, 2, 4, 10, style=st_link_top)
        ws_s1.hyperlinks.append(("B4", ctx.source_url, "点击打开公开原网址", True))
    else:
        date_hint = f"（公开日期：{ctx.published_at}）" if ctx.published_at else ""
        ws_s1.set(4, 2, f"  核对材料：《{ctx.filename}》{date_hint}", st_sub)
        ws_s1.merge(4, 2, 4, 10, style=st_sub)

    ws_s1.set(
        5,
        2,
        "  阅读指引：每一张独立色框为一处问题，左侧标明题号；点击下方索引直达对应卡片，对照红框与修改建议修订即可（无需回执）。"
        if cards
        else (
            "  本次复核未确认需下发整改的问题。逐项达标和待复核情况见《公开情况检查表》。"
            if is_review_done
            else "  审核提示：本份公开材料尚未完成人工复核（或仍在分析处理中），以下结果仅供参考，不作为定稿合格结论。"
        ),
        st_sub,
    )
    ws_s1.merge(5, 2, 5, 10, style=st_sub)

    ws_s1.set(nav_start_row, 2, "快速定位\n点击直达", st_nav_hdr)
    if nav_end_row > nav_start_row:
        ws_s1.merge(nav_start_row, 2, nav_end_row, 2, style=st_nav_hdr)

    # 先排版全部卡片并计算视口感知锚点 C{r_anchor}
    card_anchors: Dict[str, int] = {}
    cur_r = cards_start_row

    if cards:
        render_cards = cards
    elif is_review_done and ctx.report_kind == "unknown":
        render_cards = [{
            "id": "类型待确认", "short": "待确认", "nav_label": "类型待确认", "kind": "verify",
            "title": "已记录人工复核结果，材料类型待确认",
            "loc": "见《公开情况检查表》", "desc": "材料分类尚未确认，分文种的公开检查表待生成。",
            "advice": "请核实原件类型后重新导出对应的公开检查表。", "shots": [],
            "subtable_occ": None, "diff": None,
        }]
    elif is_review_done:
        render_cards = [
            {
                "id": "复核完成",
                "short": "0 项需整改",
                "nav_label": "00  复核完成",
                "kind": "clean",
                "title": f"{ctx.org_name} {ctx.year_label}{ctx.doc_label}经人工复核未发现需整改问题",
                "loc": "见《公开情况检查表》各行核验依据",
                "desc": "本次复核未确认需要整改的事项。公开情况检查表逐项列出达标、待复核及公开及时性。",
                "advice": "请核实检查表中的待复核项及缺少依据的公开日期。",
                "shots": [],
                "subtable_occ": None,
                "diff": None,
            }
        ]
    else:
        render_cards = [
            {
                "id": "待复核",
                "short": "复核未完成",
                "nav_label": "00  复核未完成",
                "kind": "verify",
                "title": f"{ctx.org_name} {ctx.year_label}{ctx.doc_label}尚未完成人工复核，暂未形成最终审查结论",
                "loc": "当前任务尚未结束人工复核流程",
                "desc": "当前任务分析未完成或人工复核会话尚未结束，未形成整改卡片不代表材料已核验通过。",
                "advice": "请先在审核工作台完成全部检查项核对并提交完成复核后，再导出正式报告。",
                "shots": [],
                "subtable_occ": None,
                "diff": None,
            }
        ]

    for idx, c in enumerate(render_cards):
        if c["kind"] == "clean":
            tk = "clean"
        elif c["kind"] != "issue":
            tk = "verify"
        else:
            tk = "odd" if idx % 2 == 0 else "even"
        cur_r, anc_r = _append_card_block(ws_s1, reg, cur_r, c, tk, nav_target_ref="'整改意见'!B2")
        card_anchors[c["id"]] = anc_r

    # 填充 4 列宫格快速导航胶囊
    nav_items: List[Tuple[str, str, Optional[str], bool]] = []
    for idx, c in enumerate(render_cards):
        if c["kind"] == "clean":
            tk = "clean"
        elif c["kind"] != "issue":
            tk = "verify"
        else:
            tk = "odd" if idx % 2 == 0 else "even"
        nav_items.append((c["nav_label"], tk, f"'整改意见'!C{card_anchors[c['id']]}", False))
    if ctx.source_url:
        nav_items.append(("↗ 打开公开网址/原页", "portal", ctx.source_url, True))

    col_slots = [3, 5, 7, 9]
    total_grid_cells = nav_rows_count * 4
    for slot_idx in range(total_grid_cells):
        nr = nav_start_row + slot_idx // 4
        nc = col_slots[slot_idx % 4]
        if slot_idx < len(nav_items):
            lbl, tk, target, is_ext = nav_items[slot_idx]
            if tk == "portal":
                st_pill = reg.get(("10.5", "FF1D4468", False), "FFF1F5F9", thin_b, 0, "left", "center", True)
            else:
                th = CARD_THEMES[tk]
                st_pill = reg.get(("10.5", th["nav_fg"], False), th["nav_bg"], thin_b, 0, "left", "center", True)
            ws_s1.set(nr, nc, lbl, st_pill)
            ws_s1.merge(nr, nc, nr, nc + 1, style=st_pill)
            if target:
                ws_s1.hyperlinks.append((_cell_ref(nr, nc), target, f"点击跳转：{lbl}", is_ext))
        else:
            st_empty_pill = reg.get(("10", "FF94A3B8", False), "FFF8FAFC", thin_b, 0, "left", "center", True)
            ws_s1.set(nr, nc, None, st_empty_pill)
            ws_s1.merge(nr, nc, nr, nc + 1, style=st_empty_pill)

    ws_s1.apply_card_frame(reg, 2, nav_end_row, c_left=2, c_right=10, frame_rgb="FF21465B")
    ws_s1.fill_band(sep_after_hdr, 1, 11, st_canvas)
    ws_s1.print_area = f"'整改意见'!$B$2:$J${cur_r - 2}"

    # -----------------------------------------------------------------------
    # Sheet 2：公开情况检查表（按部门/单位 × 预算/决算生成标准 28 项核查表）
    # -----------------------------------------------------------------------
    b_tbl = (("thin", "FFCBD5E1"), ("thin", "FFCBD5E1"), ("thin", "FFCBD5E1"), ("thin", "FFCBD5E1"))
    st_s2_hdr = reg.get(("11", "FFFFFFFF", False), "FF21465B", b_tbl, 0, "center", "center", True)
    st_s2_grp = reg.get(("10.5", "FF1E293B", False), "FFEAF0F2", b_tbl, 0, "center", "center", True)
    st_s2_item = reg.get(("10.5", "FF1E293B", False), "FFFFFFFF", b_tbl, 0, "left", "center", True)
    st_s2_ok = reg.get(("10.5", "FF155957", False), "FFFFFFFF", b_tbl, 0, "center", "center", True)
    st_s2_no = reg.get(("10.5", "FF973C29", False), "FFF9EBE4", b_tbl, 0, "center", "center", True)
    st_s2_no_d = reg.get(("10.5", "FF7F2D1D", False), "FFF9EBE4", b_tbl, 0, "left", "center", True)
    st_s2_blk = reg.get(("10.5", "FF79511D", False), "FFFFFBEB", b_tbl, 0, "center", "center", True)
    st_s2_blk_d = reg.get(("10.5", "FF79511D", False), "FFFFFBEB", b_tbl, 0, "left", "center", True)
    st_s2_na = reg.get(("10.5", "FF475569", False), "FFF1F5F9", b_tbl, 0, "center", "center", True)
    st_s2_na_d = reg.get(("10.5", "FF475569", False), "FFF1F5F9", b_tbl, 0, "left", "center", True)

    ws_s2 = SheetSpec(
        name="公开情况检查表",
        col_widths={1: 16.0, 2: 27.5, 3: 27.5, 4: 12.5, 5: 58.0},
        freeze_row=5,
        show_gridlines=False,
        zoom_scale=100,
        print_area="'公开情况检查表'!$A$1:$E$33",
    )
    ws_s2.row_heights = {1: 36, 2: 24, 3: 24, 4: 24, 5: 28}
    area_prefix = f"{ctx.region_short}" if ctx.region_short else ""
    ws_s2.set(1, 1, f"{ctx.year_label}{area_prefix}{ctx.doc_label}公开情况检查表", st_h1)
    ws_s2.merge(1, 1, 1, 4, style=st_h1)
    ws_s2.set(1, 5, "← 返回《整改意见》查看逐项修改卡片", st_switch)
    ws_s2.hyperlinks.append(("E1", "'整改意见'!B2", "返回第1张工作表《整改意见》", False))

    date_part = f"公开日期：{ctx.published_at}" if ctx.published_at else "公开日期：暂未采集（人工待填）"
    ws_s2.set(2, 1, f"{ctx.level_cn}名称：{ctx.org_name}    ｜    {date_part}", st_sub)
    ws_s2.merge(2, 1, 2, 4, style=st_sub)

    if ctx.source_url:
        ws_s2.set(3, 1, f"公开网址：{ctx.source_url}", st_link_top)
        ws_s2.merge(3, 1, 3, 5, style=st_link_top)
        ws_s2.hyperlinks.append(("A3", ctx.source_url, "点击打开公开网页/原件", True))
    else:
        ws_s2.set(3, 1, f"核对文件：{ctx.filename}（暂未绑定门户公开网址）", st_sub)
        ws_s2.merge(3, 1, 3, 5, style=st_sub)

    ws_s2.set(4, 1, "说明：达标项（是）已注明核验依据；未达标项（否）点击右侧说明即可跳转至【整改意见】对应卡片；证据不足或未完成核对项标为待复核。", st_sub)
    ws_s2.merge(4, 1, 4, 5, style=st_sub)

    ws_s2.set(5, 1, f"{ctx.year_label}{ctx.doc_label}公开检查内容", st_s2_hdr)
    ws_s2.merge(5, 1, 5, 3, style=st_s2_hdr)
    ws_s2.set(5, 4, "是否达标", st_s2_hdr)
    ws_s2.set(5, 5, "页码核验依据 / 未达标项跳转定位", st_s2_hdr)

    if ctx.report_kind == "unknown":
        # 保留已确认的整改事项，同时避免为未分类材料套用任一文种的达标清单。
        ws_s2.set(4, 1, "材料类型待确认，暂未生成分文种的公开检查项。", st_sub)
        ws_s2.set(6, 2, "材料类型", st_s2_item)
        ws_s2.merge(6, 2, 6, 3, style=st_s2_item)
        ws_s2.set(6, 4, "待复核", st_s2_blk)
        ws_s2.set(6, 5, "请确认材料类型后重新导出。已确认的问题见《整改意见》。", st_s2_blk_d)
        ws_s2.row_heights[6] = 42
        return serialize_xlsx_bytes([ws_s1, ws_s2], reg), ctx.filename_for("xlsx"), ctx, cards

    source_pdf_available = bool(source_pdf_path and source_pdf_path.exists())
    final_body_pages: List[str] = []
    final_source = None
    pdf_hits = _scan_pdf_evidence_pages(
        source_pdf_path,
        body_pages=final_body_pages if final_report else None,
        fiscal_year=ctx.fiscal_year if final_report else None,
    )
    if final_body_pages:
        prior_lookup: Optional[PriorLookup] = None
        prior_amounts: Optional[ThreePublicAmounts] = None
        prior_source_label = ""
        prior_org_name = ""
        upload_root = prior_upload_root or (
            source_pdf_path.parent.parent
            if source_pdf_path is not None and source_pdf_path.parent.name == job_id
            else None
        )
        if upload_root is not None and ctx.fiscal_year is not None:
            org_id = str(status_payload.get("organization_id") or "").strip()
            if not org_id and source_pdf_path is not None:
                job_meta_path = source_pdf_path.parent / "job_meta.json"
                if job_meta_path.is_file():
                    try:
                        org_id = str(json.loads(job_meta_path.read_text(encoding="utf-8")).get("organization_id") or "").strip()
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        org_id = ""
            prior_lookup = find_prior_final_source(
                upload_root,
                current_job_id=job_id,
                organization_id=org_id,
                organization_name=ctx.org_name,
                fiscal_year=ctx.fiscal_year,
                department=ctx.subject_level == "department",
            )
            if prior_lookup.source is not None:
                prior_src = prior_lookup.source
                prior_org_name = prior_src.organization_name
                try:
                    prior_pages: List[str] = []
                    prior_hits = _scan_pdf_evidence_pages(
                        prior_src.pdf_path,
                        body_pages=prior_pages,
                        fiscal_year=prior_src.fiscal_year,
                    )
                    with pymupdf.open(prior_src.pdf_path) as prior_doc:
                        prior_amounts = collect_three_public_baseline(
                            prior_doc,
                            prior_pages,
                            prior_hits,
                            year=prior_src.fiscal_year,
                            table_key=lambda title, fy=prior_src.fiscal_year: _final_table_key_for_heading(title, fy),
                            any_table_key=_final_table_key_for_heading,
                            source_label=f"上年原件《{prior_src.pdf_path.name}》",
                        )
                    pg = _fmt_page_range(list(prior_amounts.pages))
                    prior_source_label = (
                        f"上年原件《{prior_src.pdf_path.name}》{pg}" if pg else f"上年原件《{prior_src.pdf_path.name}》"
                    )
                except Exception as exc:
                    logger.warning("Failed to collect prior-year three-public baseline from %s: %s", prior_src.pdf_path, exc)
                    prior_amounts = None
                    prior_org_name = ""
                    prior_lookup = PriorLookup(None, "上年原件未能读取")

        with pymupdf.open(source_pdf_path) as doc:
            final_source = collect_final_source_evidence(
                doc, final_body_pages, pdf_hits, _checklist_receipts(status_payload),
                department=ctx.subject_level == "department", year=ctx.fiscal_year, file_hash=file_hash,
                table_key=lambda title: _final_table_key_for_heading(title, ctx.fiscal_year),
                any_table_key=_final_table_key_for_heading,
                read_quantity_fields=lambda text: _quantity_text_fields(
                    text, set(), fiscal_year=ctx.fiscal_year, allow_review_confirmation=False,
                ).fields,
                prior=prior_amounts,
                prior_gap=prior_lookup.gap if prior_lookup else "",
                prior_source_label=prior_source_label,
                current_org_name=ctx.org_name,
                prior_org_name=prior_org_name,
            )
    ai_scope_note = _final_ai_scope_note(status_payload) if final_report else ""
    template_rows, group_spans = _checklist_template(ctx)
    row_evidence = _collect_checklist_row_evidence_state(
        status_payload, report_kind=ctx.report_kind, fiscal_year=ctx.fiscal_year,
        quantity_facts=final_source.quantity_fields if final_source else None,
        nonzero_quantity_expenses=final_source.nonzero_quantity_expenses if final_source else frozenset(),
        require_quantity_evidence=bool(final_source or source_mismatch),
        quantity_pdf_pages=len(final_body_pages), source_mismatch=source_mismatch,
    )

    row_to_cards: Dict[int, List[Dict[str, Any]]] = {}
    for c in cards:
        t_idx = _map_card_to_checklist_idx(c, report_kind=ctx.report_kind)
        row_to_cards.setdefault(t_idx, []).append(c)

    ok_cnt = 0
    fail_cnt = 0
    pending_cnt = 0
    na_cnt = 0
    for idx, (grp, item_txt, ev_key, pass_fallback) in enumerate(template_rows):
        rr = 6 + idx
        linked_cards = row_to_cards.get(idx, [])
        ev_state = row_evidence.get(idx, {})
        unresolved_items = ev_state.get("unresolved_items") or []
        verified_ok_notes = ev_state.get("verified_ok_notes") or []
        not_applicable_notes = ev_state.get("not_applicable_notes") or []
        passed_notes = ev_state.get("passed_notes") or []
        partial_notes = ev_state.get("partial_notes") or []
        original_evidence = final_source.rows.get(idx) if final_source else None

        pg_str = _fmt_page_range(pdf_hits.get(ev_key, [])) if ev_key else ""
        quantity_page_note = _fmt_page_range(ev_state.get("quantity_source_pages") or [])
        final_table = final_report and idx in _FINAL_TABLE_ROWS
        if final_table:
            # 只用同版原表的页码。目录或标题命中不作为表体位置。
            table_pages = final_source.table_pages.get(ev_key, []) if final_source else []
            pg_str = _fmt_page_range(table_pages)

        if idx == 27:  # 第 28 项：公开及时性
            st_txt = ctx.timeliness_status
            desc_txt = ctx.timeliness_note
            link_cid = None
        elif any(lc.get("kind") == "issue" for lc in linked_cards):
            fail_cnt += 1
            st_txt = "否"
            relevant_cards = (
                [lc for lc in linked_cards if lc.get("kind") == "issue"] if final_report else linked_cards
            )
            summaries = []
            for lc in relevant_cards[:3]:
                summaries.append(f"【{lc['id']}】{lc['title']}")
            if len(relevant_cards) > 3:
                summaries.append(f"等共 {len(relevant_cards)} 项问题")
            first_cid = relevant_cards[0]["id"]
            desc_txt = "；".join(summaries) + f"。→ 点击定位 {first_cid}"
            link_cid = first_cid
        elif linked_cards:
            pending_cnt += 1
            st_txt = "待复核"
            summaries = []
            for lc in linked_cards[:3]:
                summaries.append(f"【{lc['id']}】{lc['title']}")
            if len(linked_cards) > 3:
                summaries.append(f"等共 {len(linked_cards)} 项待确认")
            first_cid = linked_cards[0]["id"]
            desc_txt = "；".join(summaries) + f"。→ 点击定位 {first_cid}"
            link_cid = first_cid
        elif unresolved_items:
            pending_cnt += 1
            st_txt = "待复核"
            summary = "；".join(unresolved_items[:2])
            if len(unresolved_items) > 2:
                summary += f" 等共 {len(unresolved_items)} 项"
            if ctx.report_kind == "final" and idx in _QUANTITY_ROW_FIELDS:
                desc_txt = f"待人工复核：{summary}。"
            else:
                desc_txt = f"存在未完成自动核对且尚无人工结论的检查项：{summary}，待人工复核。"
            link_cid = None
        elif final_report and idx in _FINAL_DIRECT_ROWS and not verified_ok_notes and not not_applicable_notes:
            link_cid = None
            if original_evidence and original_evidence.passed:
                ok_cnt += 1
                st_txt = "是"
                desc_txt = f"{_fmt_page_range(original_evidence.pages)}，{original_evidence.detail}"
            else:
                pending_cnt += 1
                st_txt = "待复核"
                desc_txt = (
                    original_evidence.detail if original_evidence else
                    "原件与当前材料版本的哈希不一致，缺少同版本原文依据。" if source_mismatch else
                    "缺少同版本原件 PDF，无法核对本项正文或原表。"
                )
                if original_evidence and original_evidence.pages:
                    desc_txt = f"{_fmt_page_range(original_evidence.pages)}，{desc_txt}"
        elif final_table and not verified_ok_notes:
            link_cid = None
            if pg_str:
                ok_cnt += 1
                st_txt = "是"
                desc_txt = f"{pg_str}，{pass_fallback}"
            else:
                pending_cnt += 1
                st_txt = "待复核"
                if source_mismatch:
                    desc_txt = "原件与当前材料版本的哈希不一致，缺少同版本原表。"
                else:
                    title_pages = _fmt_page_range(pdf_hits.get(ev_key, []))
                    desc_txt = (f"{title_pages}仅定位到相应表名，" if title_pages else "")
                    desc_txt += "缺少原件实际表体及可辨认的决算金额列或空表字段，待核对表格是否列示。"
        elif not_applicable_notes and not verified_ok_notes and not passed_notes:
            na_cnt += 1
            st_txt = "不适用"
            desc_txt = not_applicable_notes[0]
            link_cid = None
        elif verified_ok_notes or passed_notes:
            ok_cnt += 1
            st_txt = "是"
            if pg_str and verified_ok_notes:
                desc_txt = f"{pg_str}，人工核对确认：{verified_ok_notes[0]}"
            elif pg_str:
                desc_txt = f"{pg_str}，{pass_fallback}" if pass_fallback else f"{pg_str}，{passed_notes[0]}"
            elif verified_ok_notes:
                desc_txt = f"人工核对确认：{verified_ok_notes[0]}"
            elif ctx.report_kind == "final" and idx in (18, 19, 20):
                desc_txt = f"{quantity_page_note}，{passed_notes[0]}" if quantity_page_note else passed_notes[0]
            else:
                desc_txt = f"{passed_notes[0]}（{pass_fallback}）" if pass_fallback else passed_notes[0]
            link_cid = None
        else:
            # 关键词/页码命中仅用于定位展示；缺少对应检查回执或人工确认时一律待复核
            pending_cnt += 1
            st_txt = "待复核"
            if idx == 26 and final_report and ev_state.get("compilation_missing"):
                missing = ev_state["compilation_missing"]
                desc_txt = "缺少必查项核验依据：" + "；".join(missing[:3])
                desc_txt += f"等 {len(missing)} 项。" if len(missing) > 3 else "。"
            elif idx == 26 and partial_notes:
                desc_txt = "缺少封面、目录、正文结构或文字数字规范的完整核验依据，待人工复核。"
            elif idx in _REQUIRED_TABLE_ROWS and partial_notes:
                desc_txt = "请人工核对原件是否包含该表。"
            elif not source_pdf_available:
                desc_txt = (
                    "未提供原件 PDF，缺少封面、目录及正文规范核验依据，待人工复核。"
                    if idx == 26
                    else "未提供原件 PDF，缺少原文核验依据，待人工复核。"
                )
            elif pg_str:
                desc_txt = f"{pg_str}，仅在原件定位到相关标题或内容，缺少对应检查回执或人工复核结论，待人工复核。"
            else:
                desc_txt = "缺少对应检查回执或人工复核结论，待人工复核。"
            link_cid = None

        if partial_notes and (st_txt == "待复核" and not (final_report and idx in _FINAL_DIRECT_ROWS)
                              or not final_report and idx in _REQUIRED_TABLE_ROWS and st_txt == "是"):
            desc_txt += " " + "；".join(partial_notes[:2])
            if len(partial_notes) > 2:
                desc_txt += f"等 {len(partial_notes)} 项。"
        if idx == 26 and final_report:
            if st_txt == "是" and final_body_pages and final_body_pages[0]:
                desc_txt = "封面见第 1 页。" + desc_txt
            desc_txt += " " + ai_scope_note
            ws_s2.row_heights[rr] = max(72, min(150, (len(desc_txt) // 37 + 1) * 15))
        elif idx == 26:
            ws_s2.row_heights[rr] = 72
        elif final_report and idx in _FINAL_DIRECT_ROWS and len(desc_txt) > 80:
            ws_s2.row_heights[rr] = min(120, (len(desc_txt) // 37 + 1) * 15)
        elif st_txt in ("否", "待复核", "不适用", "") or len(desc_txt) > 40 or len(item_txt) > 28:
            ws_s2.row_heights[rr] = 42
        else:
            ws_s2.row_heights[rr] = 32

        if grp:
            ws_s2.set(rr, 1, grp, st_s2_grp)
        ws_s2.set(rr, 2, item_txt, st_s2_item)
        ws_s2.merge(rr, 2, rr, 3, style=st_s2_item)

        if st_txt == "是":
            ws_s2.set(rr, 4, "是", st_s2_ok)
            ws_s2.set(rr, 5, desc_txt, st_s2_item)
        elif st_txt == "否":
            ws_s2.set(rr, 4, "否", st_s2_no)
            ws_s2.set(rr, 5, desc_txt, st_s2_no_d)
        elif st_txt == "待复核":
            ws_s2.set(rr, 4, "待复核", st_s2_blk)
            ws_s2.set(rr, 5, desc_txt, st_s2_blk_d)
        elif st_txt == "不适用":
            ws_s2.set(rr, 4, "不适用", st_s2_na)
            ws_s2.set(rr, 5, desc_txt, st_s2_na_d)
        else:
            ws_s2.set(rr, 4, "", st_s2_blk)
            ws_s2.set(rr, 5, desc_txt, st_s2_blk_d)

        if link_cid and link_cid in card_anchors:
            ws_s2.hyperlinks.append(
                (_cell_ref(rr, 5), f"'整改意见'!C{card_anchors[link_cid]}", f"点击跳转至 {link_cid}", False)
            )

    timely_summary = "公开及时性人工待填" if not ctx.timeliness_status else f"及时性：{ctx.timeliness_status}"
    summary_parts = [f"{ok_cnt} 项达标", f"{fail_cnt} 项未达标"]
    if pending_cnt:
        summary_parts.append(f"{pending_cnt} 项待复核")
    if na_cnt:
        summary_parts.append(f"{na_cnt} 项不适用")
    summary_parts.append(timely_summary)
    ws_s2.set(2, 5, "汇总：" + " ／ ".join(summary_parts), st_sub)

    for r1, r2 in group_spans:
        ws_s2.merge(r1, 1, r2, 1, style=st_s2_grp)

    xlsx_bytes = serialize_xlsx_bytes([ws_s1, ws_s2], reg)
    return xlsx_bytes, ctx.filename_for("xlsx"), ctx, cards


# ---------------------------------------------------------------------------
# 6. V4 红框定位 PDF 生成（跨平台中文字体自适应 + 零机器附录）
# ---------------------------------------------------------------------------

def _load_cjk_font() -> Tuple[pymupdf.Font, bool]:
    """依次尝试 macOS/Linux 常用常规中文字体，不可用时回退内置 china-s。"""
    candidates = [
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                return pymupdf.Font(fontfile=path), True
            except Exception:
                continue
    return pymupdf.Font(fontname="china-s"), False


def _fit_line(text: str, max_chars: int) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    return clean if len(clean) <= max_chars else clean[: max_chars - 1] + "…"


def _blank_pdf_label_position(
    page: pymupdf.Page,
    raster: pymupdf.Pixmap,
    pixels: bytes,
    candidates: Iterable[pymupdf.Rect],
    occupied: Sequence[pymupdf.Rect],
) -> Optional[pymupdf.Rect]:
    """在可见原页的实白区域放编号，兼容扫描、表格线及无文本层的印刷字。"""
    bounds = page.rect * page.derotation_matrix
    for rect in candidates:
        padded = rect + (-1, -1, 1, 1)
        if not bounds.contains(padded) or any(padded.intersects(other) for other in occupied):
            continue
        crop = (padded * page.rotation_matrix).irect
        left, right = crop.x0 - raster.x, crop.x1 - raster.x
        rows = range(crop.y0 - raster.y, crop.y1 - raster.y)
        if all(
            pixels.count(b"\xff", y * raster.stride + left, y * raster.stride + right) == right - left
            for y in rows
        ):
            return rect
    return None


def _pdf_badge_positions(
    near: pymupdf.Rect, width: float, bounds: pymupdf.Rect,
) -> Iterable[pymupdf.Rect]:
    height = 13
    middle = (near.y0 + near.y1 - height) / 2
    gap = 4
    for x, y in (
        (near.x1 + gap, middle), (near.x0 - width - gap, middle),
        (near.x0, near.y0 - height - gap), (near.x0, near.y1 + gap),
    ):
        yield pymupdf.Rect(x, y, x + width, y + height)
    for offset in (0, -17, 17, -34, 34):
        for x in (bounds.x0 + 8, bounds.x1 - width - 8):
            y = middle + offset
            yield pymupdf.Rect(x, y, x + width, y + height)


def build_customer_clean_pdf_bytes(
    job_id: str,
    status_payload: Mapping[str, Any],
    *,
    source_pdf_path: Optional[Path] = None,
    source_url: Optional[str] = None,
    published_at: Optional[str] = None,
    calendar_path: Optional[Path] = None,
    version_tag: Optional[str] = None,
) -> Tuple[bytes, str]:
    """生成 V4《红框定位.pdf》字节流与标准中文文件名。"""
    ctx = resolve_export_context(
        job_id,
        status_payload,
        source_url=source_url,
        published_at=published_at,
        calendar_path=calendar_path,
        version_tag=version_tag,
    )
    cards = collect_customer_cards(status_payload, ctx)
    if not source_pdf_path or not source_pdf_path.exists():
        raise FileNotFoundError(f"source pdf not found for job {job_id}")
    expected_hash = expected_export_pdf_sha256(status_payload)
    if expected_hash:
        with source_pdf_path.open("rb") as original:
            if hashlib.file_digest(original, "sha256").hexdigest() != expected_hash:
                raise ValueError(f"original PDF checksum mismatch for job {job_id}")

    src = pymupdf.open(str(source_pdf_path))
    out = pymupdf.open()
    font_r, has_external_font = _load_cjk_font()

    try:
        for card in cards:
            card["anchors"] = _collect_item_anchors(src, card["raw_issue"])

        # 导览页分页（每页最多 12 行，第 1 页 12 行，续页 14 行）
        per_first = 12
        per_next = 14
        if not cards:
            cover_batches: List[List[Dict[str, Any]]] = [[]]
        else:
            cover_batches = [cards[:per_first]]
            rest = cards[per_first:]
            while rest:
                cover_batches.append(rest[:per_next])
                rest = rest[per_next:]

        cover_page_count = len(cover_batches)
        for _ in range(cover_page_count):
            out.new_page(width=595.32, height=841.92)
        out.insert_pdf(src)

        for b_idx, batch in enumerate(cover_batches):
            cover = out[b_idx]
            cover.draw_rect(pymupdf.Rect(0, 0, 595.32, 74), color=(0.13, 0.27, 0.36), fill=(0.13, 0.27, 0.36))
            tw = pymupdf.TextWriter(cover.rect)
            tw.append((34, 30), f"{ctx.org_name} · {ctx.year_label}{ctx.doc_label}", fontsize=11, font=font_r)
            tw.write_text(cover, color=(0.86, 0.92, 0.96))

            tw2 = pymupdf.TextWriter(cover.rect)
            sub_hdr = "（续表）" if b_idx > 0 else "（首页导览）"
            tw2.append((34, 56), f"{ctx.kind_cn}公开修改定位版原件{sub_hdr}", fontsize=16.5, font=font_r)
            tw2.write_text(cover, color=(1, 1, 1))

            tw_tip = pymupdf.TextWriter(cover.rect)
            tw_tip.append(
                (34, 96),
                "点击下方问题可跳转至原件。半透明红框标出修改位置，点击红框或页内返回按钮可回到导览。",
                fontsize=8.5,
                font=font_r,
            )
            tw_tip.write_text(cover, color=(0.28, 0.39, 0.45))

            y = 112.0
            cover.draw_rect(pymupdf.Rect(34, y, 561, y + 24), color=(0.13, 0.27, 0.36), fill=(0.13, 0.27, 0.36))
            tw_th = pymupdf.TextWriter(cover.rect)
            tw_th.append((42, y + 16), "编号", fontsize=9.5, font=font_r)
            tw_th.append((96, y + 16), "问题摘要（点击该行直达原件红框页）", fontsize=9.5, font=font_r)
            tw_th.append((445, y + 16), "原件页码", fontsize=9.5, font=font_r)
            tw_th.append((510, y + 16), "跳转", fontsize=9.5, font=font_r)
            tw_th.write_text(cover, color=(1, 1, 1))
            y += 24.0

            if not batch:
                box = pymupdf.Rect(34, y + 12, 561, y + 84)
                if ctx.report_kind == "unknown" and _is_review_completed(status_payload):
                    cover.draw_rect(box, color=(0.72, 0.45, 0.08), fill=(0.98, 0.95, 0.86), width=0.8)
                    tw_ok = pymupdf.TextWriter(cover.rect)
                    tw_ok.append((52, y + 44), "已记录人工复核结果，材料类型待确认。", fontsize=11.5, font=font_r)
                    tw_ok.append((52, y + 66), "请确认材料类型后重新导出相应检查表。", fontsize=9.5, font=font_r)
                    tw_ok.write_text(cover, color=(0.48, 0.32, 0.11))
                elif _is_review_completed(status_payload):
                    cover.draw_rect(box, color=(0.24, 0.48, 0.45), fill=(0.91, 0.96, 0.95), width=0.8)
                    tw_ok = pymupdf.TextWriter(cover.rect)
                    tw_ok.append((52, y + 44), "复核已完成，本次未确认需下发修改的问题。", fontsize=11.5, font=font_r)
                    tw_ok.append((52, y + 66), "逐项检查结果见配套《公开情况检查表》。", fontsize=9.5, font=font_r)
                    tw_ok.write_text(cover, color=(0.08, 0.35, 0.34))
                else:
                    cover.draw_rect(box, color=(0.72, 0.45, 0.08), fill=(0.98, 0.95, 0.86), width=0.8)
                    tw_ok = pymupdf.TextWriter(cover.rect)
                    tw_ok.append((52, y + 44), "本份材料尚未完成人工复核，暂未形成最终审查结论。", fontsize=11.5, font=font_r)
                    tw_ok.append((52, y + 66), "请在审核工作台完成人工复核后再导出正式定位版 PDF。", fontsize=9.5, font=font_r)
                    tw_ok.write_text(cover, color=(0.48, 0.32, 0.11))
            else:
                for row_i, card in enumerate(batch):
                    row_h = 46.0
                    is_confirm = card["kind"] != "issue"
                    bg = (0.98, 0.95, 0.86) if is_confirm else ((0.98, 0.99, 1.0) if row_i % 2 == 0 else (0.95, 0.97, 0.98))
                    row_rect = pymupdf.Rect(34, y, 561, y + row_h)
                    cover.draw_rect(row_rect, color=(0.80, 0.85, 0.90), fill=bg, width=0.6)

                    badge_c = (0.48, 0.32, 0.11) if is_confirm else (0.14, 0.31, 0.45)
                    cover.draw_rect(pymupdf.Rect(40, y + 13, 88, y + 32), color=badge_c, fill=badge_c)

                    tw_id = pymupdf.TextWriter(cover.rect)
                    tw_id.append((44, y + 26), _fit_line(card["id"], 7), fontsize=8.3, font=font_r)
                    tw_id.write_text(cover, color=(1, 1, 1))

                    pages = card["pages"]
                    pg_str = (
                        f"第 {pages[0]} 页" if len(pages) == 1
                        else (f"第 {pages[0]}、{pages[1]} 页" if len(pages) == 2 else (f"第 {pages[0]}–{pages[-1]} 页" if pages else "全文核查"))
                    )
                    target_orig_page = pages[0] if pages else 1
                    target_pdf_idx = min(out.page_count - 1, cover_page_count + target_orig_page - 1)

                    tw_row = pymupdf.TextWriter(cover.rect)
                    tw_row.append((96, y + 26), _fit_line(card["title"], 34), fontsize=9.2, font=font_r)
                    tw_row.append((445, y + 26), pg_str, fontsize=9.0, font=font_r)
                    tw_row.write_text(cover, color=(0.11, 0.21, 0.28))

                    tw_go = pymupdf.TextWriter(cover.rect)
                    tw_go.append((510, y + 26), "直达 →", fontsize=9.0, font=font_r)
                    tw_go.write_text(cover, color=(0.14, 0.31, 0.45))

                    cover.insert_link(
                        {
                            "kind": pymupdf.LINK_GOTO,
                            "from": row_rect,
                            "page": target_pdf_idx,
                            "to": pymupdf.Point(0, 0),
                        }
                    )
                    y += row_h

            tw_ft = pymupdf.TextWriter(cover.rect)
            tw_ft.append(
                (34, 792),
                f"注：本定位版 PDF 第 {cover_page_count + 1}–{out.page_count} 页对应原件第 1–{src.page_count} 页。半透明红框仅作定位引导，修改请回原稿操作。",
                fontsize=8.2,
                font=font_r,
            )
            tw_ft.write_text(cover, color=(0.45, 0.52, 0.58))

        # 先画齐红框，再找编号的留白位置，以免后绘制的证据正好被此前的编号盖住。
        annotated_pdf_indices: set[int] = set()
        frames_by_page: Dict[int, List[pymupdf.Rect]] = {}
        badges_by_page: Dict[int, List[Tuple[pymupdf.Rect, str, Tuple[float, float, float]]]] = {}

        for card in cards:
            is_amber = card["kind"] != "issue"
            color = (0.72, 0.45, 0.08) if is_amber else (0.82, 0.14, 0.14)
            badge = card["badge_compact"]
            card_badge_drawn_pages: set[int] = set()

            for anch in card["anchors"]:
                orig_pg = anch["page"]
                pdf_idx = cover_page_count + orig_pg - 1
                if not (0 <= pdf_idx < out.page_count):
                    continue
                pg = out[pdf_idx]
                annotated_pdf_indices.add(pdf_idx)
                r = anch["rect"]
                rr = pymupdf.Rect(r.x0 - 2.5, r.y0 - 1.5, r.x1 + 2.5, r.y1 + 1.5)
                pg.draw_rect(rr, color=color, fill=color, fill_opacity=0.10, width=1.4, overlay=True)
                frames_by_page.setdefault(pdf_idx, []).append(rr)

                if pdf_idx not in card_badge_drawn_pages:
                    card_badge_drawn_pages.add(pdf_idx)
                    badges_by_page.setdefault(pdf_idx, []).append((rr, badge, color))

        # 即使某些问题无坐标框（如全局结构缺失），仍给所在页挂上返回按钮
        for card in cards:
            for orig_pg in card["pages"]:
                pdf_idx = cover_page_count + orig_pg - 1
                if 0 <= pdf_idx < out.page_count:
                    annotated_pdf_indices.add(pdf_idx)

        for pdf_idx in sorted(annotated_pdf_indices):
            pg = out[pdf_idx]
            original = src[pdf_idx - cover_page_count]
            raster = original.get_pixmap(colorspace=pymupdf.csGRAY)
            pixels = raster.samples
            bounds = pg.rect * pg.derotation_matrix
            occupied = list(frames_by_page.get(pdf_idx, ()))
            for frame in occupied:
                link = frame & bounds
                if not link.is_empty:
                    pg.insert_link({"kind": pymupdf.LINK_GOTO, "from": link, "page": 0, "to": pymupdf.Point(0, 0)})
            w, h = bounds.width, bounds.height
            back_r = _blank_pdf_label_position(
                pg, raster, pixels,
                (pymupdf.Rect(x, y, x + 84, y + 18) for y in (16, h - 34) for x in (w - 102, 18)),
                occupied,
            )
            if back_r is not None:
                occupied.append(back_r)
                pg.draw_rect(back_r, color=(0.13, 0.27, 0.36), fill=(0.94, 0.97, 0.99), width=0.8, overlay=True)
                tw_bk = pymupdf.TextWriter(bounds)
                tw_bk.append((back_r.x0 + 7, back_r.y1 - 5.2), "← 返回第1页导览", fontsize=7.8, font=font_r)
                tw_bk.write_text(pg, color=(0.13, 0.27, 0.36))
                pg.insert_link({"kind": pymupdf.LINK_GOTO, "from": back_r, "page": 0, "to": pymupdf.Point(0, 0)})
            for near, badge, color in badges_by_page.get(pdf_idx, ()):
                width = max(36.0, font_r.text_length(badge, fontsize=7.5) + 8)
                rect = _blank_pdf_label_position(pg, raster, pixels, _pdf_badge_positions(near, width, bounds), occupied)
                if rect is None:
                    continue  # 满版原件保留导览编号，原页可点红框返回。
                occupied.append(rect)
                pg.draw_rect(rect, color=color, fill=color, overlay=True)
                tw_b = pymupdf.TextWriter(bounds)
                tw_b.append((rect.x0 + 4.0, rect.y1 - 3.2), badge, fontsize=7.5, font=font_r)
                tw_b.write_text(pg, color=(1, 1, 1))

        if has_external_font:
            out.subset_fonts()
        return out.tobytes(garbage=4, deflate=True), ctx.filename_for("clean_pdf")
    finally:
        out.close()
        src.close()


def build_customer_dual_artifacts(
    job_id: str,
    status_payload: Mapping[str, Any],
    *,
    source_pdf_path: Optional[Path] = None,
    source_url: Optional[str] = None,
    published_at: Optional[str] = None,
    calendar_path: Optional[Path] = None,
    version_tag: Optional[str] = None,
    prior_upload_root: Optional[Path] = None,
) -> Tuple[bytes, str, bytes, str, ExportContext]:
    """生成单份材料配套的 (xlsx_bytes, xlsx_name, pdf_bytes, pdf_name, ctx)。"""
    if not source_pdf_path or not source_pdf_path.exists():
        raise FileNotFoundError(f"source pdf not found for job {job_id}")
    xlsx_bytes, xlsx_name, ctx, _ = build_customer_xlsx_bytes(
        job_id,
        status_payload,
        source_pdf_path=source_pdf_path,
        source_url=source_url,
        published_at=published_at,
        calendar_path=calendar_path,
        version_tag=version_tag,
        prior_upload_root=prior_upload_root,
    )
    pdf_bytes, pdf_name = build_customer_clean_pdf_bytes(
        job_id,
        status_payload,
        source_pdf_path=source_pdf_path,
        source_url=source_url,
        published_at=published_at,
        calendar_path=calendar_path,
        version_tag=version_tag,
    )
    if not xlsx_bytes or not pdf_bytes:
        raise RuntimeError(f"empty customer export artifact for job {job_id}")
    return xlsx_bytes, xlsx_name, pdf_bytes, pdf_name, ctx


def build_customer_bundle_zip_bytes(
    job_id: str,
    status_payload: Mapping[str, Any],
    *,
    source_pdf_path: Optional[Path] = None,
    source_url: Optional[str] = None,
    published_at: Optional[str] = None,
    calendar_path: Optional[Path] = None,
    version_tag: Optional[str] = None,
    prior_upload_root: Optional[Path] = None,
) -> Tuple[bytes, str]:
    """将单份材料的《公开检查报告.xlsx》与《_红框定位.pdf》打包为 .zip 字节流。"""
    xlsx_bytes, xlsx_name, pdf_bytes, pdf_name, ctx = build_customer_dual_artifacts(
        job_id,
        status_payload,
        source_pdf_path=source_pdf_path,
        source_url=source_url,
        published_at=published_at,
        calendar_path=calendar_path,
        version_tag=version_tag,
        prior_upload_root=prior_upload_root,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(xlsx_name, xlsx_bytes)
        archive.writestr(pdf_name, pdf_bytes)
    zip_bytes = buf.getvalue()
    if not zip_bytes:
        raise RuntimeError(f"empty customer bundle zip for job {job_id}")
    return zip_bytes, ctx.filename_for("zip")


def resolve_archive_folder_parts(
    item: Mapping[str, Any],
    org_by_id: Mapping[str, Any],
    slot_meta: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """按 区域/部门[/单位] 解析批量导出 zip 文件夹路径段（全部清洗为安全单层段）。"""
    org_id = str(item.get("organization_id") or "").strip()
    seen: set[str] = set()
    current = org_by_id.get(org_id) if org_id else None

    self_level = ""
    district_name = ""
    city_name = ""
    dept_name = ""
    unit_name = ""

    while current is not None:
        cid = str(getattr(current, "id", "") or "").strip()
        if not cid or cid in seen:
            break
        level = str(getattr(current, "level", "") or "").strip().lower()
        name = str(getattr(current, "name", "") or "").strip()
        if not seen:
            self_level = level
        seen.add(cid)

        if level == "district" and not district_name:
            district_name = name
        elif level == "city" and not city_name:
            city_name = name
        elif level == "department" and not dept_name:
            dept_name = name
        elif level == "unit" and not unit_name:
            unit_name = name

        parent_id = str(getattr(current, "parent_id", "") or "").strip()
        current = org_by_id.get(parent_id) if parent_id else None

    slot_info = slot_meta or {}
    region_raw = (
        district_name
        or city_name
        or str(slot_info.get("jurisdiction_name") or "").strip()
        or str(item.get("jurisdiction_name") or "").strip()
        or "未分区域"
    )
    dept_raw = (
        dept_name
        or str(slot_info.get("department_name") or "").strip()
        or str(item.get("department_name") or "").strip()
        or "未归属部门"
    )

    subject_kind = str(item.get("subject_kind") or slot_info.get("subject_kind") or "").strip().lower()
    material_scope = str(item.get("material_scope") or slot_info.get("material_scope") or "").strip().lower()
    is_unit = (self_level == "unit") or (subject_kind == "unit") or (material_scope == "unit_self")

    region_dir = sanitize_archive_segment(region_raw, "未分区域")
    dept_dir = sanitize_archive_segment(dept_raw, "未归属部门")
    if is_unit:
        unit_raw = (
            unit_name
            or str(slot_info.get("subject_org_name") or "").strip()
            or str(item.get("organization_name") or "").strip()
            or dept_raw
        )
        unit_dir = sanitize_archive_segment(unit_raw, "未命名单位")
        return [region_dir, dept_dir, unit_dir]
    return [region_dir, dept_dir]


def _allocate_dual_arcnames(
    folder: str,
    xlsx_name: str,
    pdf_name: str,
    job_id: str,
    used_arcnames: set[str],
) -> Tuple[str, str]:
    """为同一对 (.xlsx, _红框定位.pdf) 生成防重名归档路径并登记到 used_arcnames。"""
    xlsx_suffix = "公开检查报告.xlsx"
    pdf_suffix = "_红框定位.pdf"
    cand_xlsx = f"{folder}/{xlsx_name}"
    cand_pdf = f"{folder}/{pdf_name}"
    if cand_xlsx in used_arcnames or cand_pdf in used_arcnames:
        short_id = sanitize_archive_segment(job_id[:8], "job")
        xlsx_base = (
            xlsx_name[: -len(xlsx_suffix)]
            if xlsx_name.endswith(xlsx_suffix)
            else Path(xlsx_name).stem
        )
        pdf_base = (
            pdf_name[: -len(pdf_suffix)]
            if pdf_name.endswith(pdf_suffix)
            else Path(pdf_name).stem
        )
        cand_xlsx = f"{folder}/{xlsx_base}_{short_id}{xlsx_suffix}"
        cand_pdf = f"{folder}/{pdf_base}_{short_id}{pdf_suffix}"
        seq = 2
        while cand_xlsx in used_arcnames or cand_pdf in used_arcnames:
            cand_xlsx = f"{folder}/{xlsx_base}_{short_id}_{seq}{xlsx_suffix}"
            cand_pdf = f"{folder}/{pdf_base}_{short_id}_{seq}{pdf_suffix}"
            seq += 1
    used_arcnames.add(cand_xlsx)
    used_arcnames.add(cand_pdf)
    return cand_xlsx, cand_pdf


def build_batch_reviewed_zip_bytes(
    entries: Sequence[Mapping[str, Any]],
    *,
    org_records: Sequence[Any],
    calendar_path: Optional[Path] = None,
) -> Tuple[bytes, int]:
    """将已复核材料列表打包为按 区域/部门[/单位] 组织的批量导出 zip。"""
    org_by_id = {
        str(getattr(record, "id", "") or ""): record
        for record in org_records
        if str(getattr(record, "id", "") or "")
    }
    buf = io.BytesIO()
    used_arcnames: set[str] = set()
    exported_count = 0

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for entry in entries:
            job_id = str(entry.get("job_id") or "").strip()
            status_payload = entry.get("status_payload")
            if not job_id or not isinstance(status_payload, Mapping):
                continue
            item = entry.get("item")
            item_map = item if isinstance(item, Mapping) else {}
            source_pdf_path = entry.get("source_pdf_path")
            status_payload = bind_batch_export_identity(status_payload, item_map, source_pdf_path, org_by_id=org_by_id)
            if status_payload is None:
                continue
            try:
                xlsx_bytes, xlsx_name, pdf_bytes, pdf_name, _ = build_customer_dual_artifacts(
                    job_id,
                    status_payload,
                    source_pdf_path=source_pdf_path if isinstance(source_pdf_path, Path) else None,
                    source_url=entry.get("source_url"),
                    published_at=entry.get("published_at"),
                    calendar_path=calendar_path,
                )
            except Exception as exc:
                logger.warning("Skipping batch export for job_id=%s: %s", job_id, exc)
                continue

            slot_meta = entry.get("slot_meta")
            slot_map = slot_meta if isinstance(slot_meta, Mapping) else None

            folder = "/".join(resolve_archive_folder_parts(item_map, org_by_id, slot_map))
            cand_xlsx, cand_pdf = _allocate_dual_arcnames(
                folder, xlsx_name, pdf_name, job_id, used_arcnames
            )
            archive.writestr(cand_xlsx, xlsx_bytes)
            archive.writestr(cand_pdf, pdf_bytes)
            exported_count += 1

    if exported_count == 0:
        return b"", 0
    return buf.getvalue(), exported_count


def build_material_versions_zip_bytes(
    entries: Sequence[Mapping[str, Any]],
    *,
    calendar_path: Optional[Path] = None,
) -> Tuple[bytes, int, str, List[str]]:
    """将同一材料的历次已复核版本按 V{n}_{日期}/ 子目录打包为对比 .zip。"""
    buf = io.BytesIO()
    used_arcnames: set[str] = set()
    exported_count = 0
    base_prefix = ""
    failed_versions: List[str] = []

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for idx, entry in enumerate(entries, start=1):
            job_id = str(entry.get("job_id") or "").strip()
            status_payload = entry.get("status_payload")
            if not job_id or not isinstance(status_payload, Mapping):
                continue
            source_pdf_path = entry.get("source_pdf_path")
            raw_tag = str(entry.get("version_tag") or "").strip() or f"V{idx}"
            safe_folder = sanitize_archive_segment(raw_tag, f"V{idx}")
            try:
                xlsx_bytes, xlsx_name, pdf_bytes, pdf_name, ctx = build_customer_dual_artifacts(
                    job_id,
                    status_payload,
                    source_pdf_path=source_pdf_path if isinstance(source_pdf_path, Path) else None,
                    source_url=entry.get("source_url"),
                    published_at=entry.get("published_at"),
                    calendar_path=calendar_path,
                    version_tag=safe_folder,
                )
            except Exception as exc:
                logger.warning("Skipping material version export for job_id=%s: %s", job_id, exc)
                failed_versions.append(safe_folder)
                continue

            if not base_prefix:
                base_prefix = ctx.base_file_prefix

            cand_xlsx, cand_pdf = _allocate_dual_arcnames(
                safe_folder, xlsx_name, pdf_name, job_id, used_arcnames
            )
            archive.writestr(cand_xlsx, xlsx_bytes)
            archive.writestr(cand_pdf, pdf_bytes)
            exported_count += 1

    if exported_count == 0:
        return b"", 0, "", failed_versions
    return buf.getvalue(), exported_count, base_prefix, failed_versions

