"""决算客户检查表的行级原件证据。页码使用 PDF 物理页，回执使用导出版本的快照。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from threading import Lock
from typing import Callable, Mapping, Sequence

import pymupdf

from src.engine.amount_math import half_unit_for_term, rounding_envelope
from src.engine.native_narrative_checks import _Text
from src.engine.rule_policy import PERCENTAGE_POINT_TOLERANCE, amount_difference_exceeds_policy


@dataclass(frozen=True)
class RowEvidence:
    detail: str
    pages: tuple[int, ...] = ()
    passed: bool = False


@dataclass(frozen=True)
class ThreePublicAmounts:
    overseas: Decimal | None = None
    vehicle: Decimal | None = None
    purchase: Decimal | None = None
    operation: Decimal | None = None
    reception: Decimal | None = None
    total: Decimal | None = None
    pages: tuple[int, ...] = ()
    source_label: str = ""
    consistent: bool = True
    note: str = ""


@dataclass(frozen=True)
class FinalSourceEvidence:
    rows: dict[int, RowEvidence]
    table_pages: dict[str, list[int]]
    quantity_fields: dict[str, RowEvidence]
    nonzero_quantity_expenses: frozenset[str] = frozenset()
    current_three_public: ThreePublicAmounts | None = None
    prior_three_public: ThreePublicAmounts | None = None
    prior_gap: str = ""


_MONEY_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_MONEY_UNIT = r"亿元|万元|元"
_MONEY = rf"(?P<amount>{_MONEY_NUMBER})(?P<unit>{_MONEY_UNIT})"
_MONEY_TOKEN = rf"{_MONEY_NUMBER}(?:{_MONEY_UNIT})"
_WAN = {"亿元": Decimal("10000"), "万元": Decimal("1"), "元": Decimal("0.0001")}
_NUMBER = re.compile(r"[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_HEAD = re.compile(
    r"(?m)^[^\S\n]*(?P<level>[一二三四五六七八九十]+[、．.]|[（(][一二三四五六七八九十]+[）)])"
    r"[^\S\n]*(?P<title>[^\n。；;]{1,85})$"
)
_PART = re.compile(r"(?m)^[^\S\n]*第[一二三四五六七八九十]+部分[^\n]*$")
_FINAL_NARRATIVE_PART = re.compile(r"(?m)^[^\S\n]*第三部分[^\n。]{0,75}?决\s*算\s*情\s*况\s*说\s*明[^\S\n]*$")
_DUTY_VERB = r"(?:承担|负责|贯彻|落实|组织|做好|提供|推进|开展|执行|指导|实施|管理|遵循|协调|拟订|完成|培训|培养)"
_CHANGE = r"(?:增加|减少|增长|下降|降低|上升|提高|加|少)"
_FLAT = r"(?:持平|无(?:变化|增减)|未发生变化|没有(?:变化|增减))"
_UP = {"增加", "增长", "上升", "提高", "加", "增幅", "增长率", "上升幅度"}
_RATE_UP = r"(?:增幅|增长率|上升幅度)"
_RATE_DOWN = r"(?:降幅|下降率|下降幅度)"
_DELTA = (
    rf"(?:(?P<flat>{_FLAT})|(?P<direction>{_CHANGE}|{_RATE_UP}|{_RATE_DOWN})"
    rf"(?:\({_CHANGE}\))?(?:了|为)?"
    rf"(?P<delta>{_MONEY_NUMBER})(?P<delta_unit>%|{_MONEY_UNIT}))"
)
_COMMA = r"(?:(?<!\d),|,(?!\d))"
_CLAUSE_END = r"(?=[。；;:、]|$|" + _COMMA + ")"
_CURRENT = r"(?:(?:本年|当年)(?:度)?|{year}年(?:度)?)"
_FINANCIAL_METRICS = {
    "收入支出总计": r"(?:收入(?:[、,]|和|及)?支出|收支)(?:总计|合计|总额)",
    "收入总计": r"收入(?:总计|合计|总额)",
    "支出总计": r"支出(?:总计|合计|总额)",
}
_REASON = (
    r"(?:主要原因(?:是|为)?|原因(?:是|为)?|主要[系因]|主要由于|由于)[:：]?"
    r"(?P<reason>[^。；;]{2,180}(?:[；;](?:同时|此外|项目经费方面)[^。；;]{3,110})?)"
)
_PENDING_REASON = re.compile(
    r"待(?:进一步)?(?:核|查|补|确认|说明|明确|定|填|研究)|"
    r"尚(?:未|无)(?:核实|确认|明确|查明|披露|说明|原因|结论)|"
    r"(?:另行|后续|进一步)(?:核实|查明|补充|确认)|原因不明|无(?:法)?说明|"
    r"(?:无法|未能|暂不能)(?:核实|确认|确定|查明)|"
    r"^(?:有所)?(?:增加|减少|变化)$|^(?:略|无|未说明|不详|待定|同上|见附件|[xX×—…]+)$"
)
_GENERIC_REASON = re.compile(
    r"^(?:(?:公务用车|公务车|机关运行经费|三公经费)(?:运维费用|维护费|支出)?)?"
    r"(?:(?:按|按照|根据)(?:实际(?:发生数|发生|情况|使用情况|使用)?|需)"
    r"(?:进行)?(?:列支|支出|支付|结算|用车)|实际支出(?:增加|减少))$"
)
_PERIOD_LABEL = r"(?:20\d{2}年(?:度)?|(?:本年|当年|上年|去年)(?:度)?)"
_PERIOD_HEADING = re.compile(
    rf"(?:^|[。；;])(?:\([一二三四五六七八九十]+\))?"
    rf"(?P<period>{_PERIOD_LABEL})(?:决算|情况|数据|决算情况|执行情况|同比(?:情况|说明))?[:：]"
)
_VEHICLE_LABELS = {
    "vehicle_purchase": ("公务用车购置费", r"公务用车购置(?:费|支出)"),
    "vehicle_operation": ("公务用车运行维护费", r"公务用车运行(?:维护)?(?:费|支出)"),
}
_TOP_AMOUNTS = {
    "合计": r"[“”\"']?三公[“”\"']?经费(?:财政拨款)?支出",
    "因公出国（境）费": r"因公出国\(境\)费",
    "公务用车购置及运行费": r"公务用车购置及运行(?:维护)?费",
    "公务接待费": r"公务接待费",
}
_THREE_PUBLIC_TABLE_LABELS = {
    "total_actual": "合计",
    "overseas": _TOP_AMOUNTS["因公出国（境）费"],
    "vehicle_purchase_operation": _TOP_AMOUNTS["公务用车购置及运行费"],
    "reception": _TOP_AMOUNTS["公务接待费"],
    **{field: label for field, (_, label) in _VEHICLE_LABELS.items()},
}
_NO_THREE_PUBLIC = (
    r"(?<![非不如])(?:无|未发生|没有发生)(?:财政拨款)?[“”\"']?三公[“”\"']?经费(?:财政拨款)?支出(?=[。；;,，]|$)"
)
_GRID_LOCK = Lock()
_INSTITUTION_SETUP = r"(?:部门(?:决算)?(?:单位)?|单位(?:决算)?)?机构设置(?:情况(?:说明)?)?"
_INSTITUTION = rf"(?:{_INSTITUTION_SETUP}|部门决算(?:单位)?构成|决算单位构成|单位构成)"
_SCOPE_TITLE_NOTE = re.compile(r"[（(]仅有一个单位的部门[，,]\s*本部分内容\s*为[“\"]机\s*构\s*设\s*置[”\"][）)]")
_ASSETS = r"国有资产(?:占有使用|占有|占用)(?:情况(?:说明)?)?"


def _compact(value: str | None) -> str:
    return "".join(unicodedata.normalize("NFKC", value or "").split())


@dataclass(frozen=True)
class _Grid:
    top: float
    bottom: float
    rows: list[list[str]]


def _page_grids(page: pymupdf.Page) -> list[_Grid]:
    # find_tables 使用模块级识别状态。每页提取完成后才交给其他导出线程。
    with _GRID_LOCK:
        return [
            _Grid(grid.bbox[1], grid.bbox[3], [[_compact(cell) for cell in row] for row in grid.extract()])
            for grid in page.find_tables().tables
        ]


@dataclass(frozen=True)
class _Section:
    text: _Text
    start: int
    end: int

    @property
    def body(self) -> str:
        return self.text.compact[self.start:self.end]

    def evidence(self, detail: str, *matches: re.Match, passed: bool = True) -> RowEvidence:
        pages = {
            ref["page"] for match in matches
            for ref in self.text.refs(self.start + match.start(), self.start + match.end(), "")
        }
        return RowEvidence(detail, tuple(sorted(pages)), passed)


def _sections(page_texts: Sequence[str], pattern: str, *, include_subsections: bool = False) -> list[_Section]:
    text = _Text.from_pages(page_texts)
    heads = list(_HEAD.finditer(text.raw))
    parts = list(_PART.finditer(text.raw))
    sections = []
    for i, head in enumerate(heads):
        title = _compact(head["title"])
        heading_end = head.end()
        # 旧模板提示语可能与标题同一行并折到下一行。跳过提示语后再读真正的正文。
        note = _SCOPE_TITLE_NOTE.search(text.raw, head.start("title"), min(head.end() + 55, len(text.raw)))
        if note and note.start() < head.end():
            base = _compact(text.raw[head.start("title"):note.start()])
            if re.fullmatch(_INSTITUTION, base):
                title = base
                heading_end = max(heading_end, note.end())
        if not re.fullmatch(pattern, title):
            continue
        following = [m.start() for m in parts if m.start() > heading_end]
        following.extend(m.start() for m in heads[i + 1:] if not (
            include_subsections and (
                _compact(m["level"]).startswith("(")
                or re.match(rf"{_DUTY_VERB}.{{5,}}", _compact(m["title"]))
            )
        ))
        start, end = text.compact_range(heading_end, min(following, default=len(text.raw)))
        if end > start:
            sections.append(_Section(text, start, end))
    return sections


def _scope(pages: Sequence[str], department: bool, year: int | None) -> RowEvidence:
    if department:
        prior_scope = None
        for section in _sections(pages, rf"(?:{_INSTITUTION}|部门决算编制范围)"):
            body = section.body
            only_scope = None
            uncertain = next((match for match in re.finditer(
                r"(?:部门决算|汇总决算|本年(?:度)?决算)?(?:编制|汇总|纳入)?范围[^。；;]{0,12}"
                r"(?P<reason>尚未明确|待核实|待确认|另行核实|尚待核定)", body,
            ) if _uses_current_period(body, match, year)), None)
            if uncertain:
                return section.evidence("正文标明本年度决算编制范围尚待核实。", uncertain, passed=False)
            for only in re.finditer(
                r"(?:部门决算|汇总决算)(?:编制)?(?:范围)?(?:仅含|仅包括|仅包含|只有|仅为|仅由|只包括)"
                r"(?:本部门|本单位)?[\u4e00-\u9fff]{0,45}?(?:本级|本部)(?:决算)?", body,
            ):
                if not _uses_current_period(body, only, year):
                    prior_scope = section.evidence("已披露的是上年决算范围，缺少本年度纳入范围的核实依据。",
                                                   only, passed=False)
                    continue
                tail = re.split(r"[。；;]", body[only.end():], maxsplit=1)[0]
                if not re.match(r"(?:和|及|与|以及|、)[^。；;]+|,(?:包含|包括|另有)", tail):
                    no_units = next((found for found in re.finditer(r"(?:无|没有)(?:下属|所属)(?:预算)?单位", body)
                                     if _uses_current_period(body, found, year)), None)
                    if no_units:
                        only_scope = (only, no_units)
                    else:
                        only_scope = (only,)
                    break

            single = next((match for match in re.finditer(
                r"(?:部门决算|汇总决算)(?:编制范围)?(?:包括|包含|为):?"
                r"(?P<name>[\u4e00-\u9fff]{3,65}?)(?:本级|本部)决算[。；;]", body,
            ) if _uses_current_period(body, match, year)), None)
            for listed in re.finditer(
                r"(?<![不未非])(?:纳入|列入)[^。；;]{0,85}?部门决算编制范围的单位(?:包括|如下)[:：]?"
                r"(?:序号单位名称(?:备注)?)?(?:1[.、]?)?"
                r"(?P<name>[\u4e00-\u9fff]{3,65}?)(?:\(本级\)|本部|本级)"
                r"(?:(?P<numbered>2[.、]?[\u4e00-\u9fff]{4,})"
                r"|(?:[、,]|以及|和|及)(?P<named>[\u4e00-\u9fff]{2,45}?"
                r"(?:单位|机构|中心|学校|幼儿园|办公室|工作站|队|院|所|馆|局|会|办|处)))?", body,
            ):
                if not _scope_has_current_period(body, listed, year):
                    period = re.search(r"20\d{2}年(?:度)?", listed.group())
                    if period:
                        prior_scope = section.evidence(
                            f"原文范围清单标注 {period[0]}，缺少本年度纳入范围的核实依据。",
                            listed, passed=False,
                        )
                    continue
                if (listed["numbered"] or listed["named"]) and not re.search(
                    r"未纳入|未并入|不纳入|不并入|不包括|无所属单位", listed.group(),
                ):
                    if only_scope:
                        return section.evidence("本年度正文称仅含本级，编制范围清单另列所属单位，待核对纳入范围。",
                                                *only_scope, listed, passed=False)
                    return section.evidence("原文列明纳入部门决算编制范围的本级和所属单位。", listed)
                if re.match(r"[。；;]|$", body[listed.end():]) or single and single["name"] == listed["name"]:
                    return section.evidence("本年度决算编制范围清单列明纳入范围的只有本级。", listed)
            if single:
                # 有些按单位名称单列的清单省略了“（本级）”，用正文的组织名称和范围表相互核对。
                named = re.search(
                    r"(?<![不未非])(?:纳入|列入)[^。；;]{0,85}?部门决算编制范围的单位(?:包括|如下)[:：]?"
                    rf"(?:序号单位名称(?:备注)?)?(?:1[.、]?)?{re.escape(single['name'])}"
                    r"(?=[。；;]|$|第[一二三四五六七八九十]+部分)", body,
                )
                if named and _scope_has_current_period(body, named, year):
                    return section.evidence("正文和本年度决算范围清单均列明纳入范围的只有本级。", single, named)
            for summary in re.finditer(
                r"(?:部门决算|汇总决算)(?:编制范围)?(?:包括|包含|由):?[\u4e00-\u9fff]{0,65}?(?:本级|本部)"
                r"(?:决算)?(?:、|及其?|以及|和|与|,)(?:个?别|各|全部)?"
                r"(?:下属|所属)(?:\d+家)?[\u4e00-\u9fff]{0,20}?(?:单位|机构)(?:决算)?", body,
            ):
                if _uses_current_period(body, summary, year):
                    if only_scope:
                        return section.evidence("本年度正文对是否纳入所属单位有不同表述，待核对决算范围。",
                                                *only_scope, summary, passed=False)
                    return section.evidence("正文说明本年度汇总决算涵盖本级及所属单位。", summary)
            if only_scope:
                detail = ("正文说明决算仅含本级，且无所属单位。" if len(only_scope) == 2
                          else "正文明确本年度部门决算编制范围仅含本级。")
                return section.evidence(detail, *only_scope)
            if single and not re.search(r"(?:所属|下属)(?:预算)?单位[^。；;]{0,12}(?:纳入|并入)|编制范围的单位", body):
                return section.evidence("正文列明部门决算编制范围仅包括本级决算。", single)
        if prior_scope:
            return prior_scope
        return RowEvidence("缺少本级决算与所属单位纳入汇总范围的正文依据。")

    for section in _sections(pages, rf"(?:单位决算(?:编制)?范围(?:说明)?|{_INSTITUTION_SETUP}|单位构成|单位基本情况)"):
        no_setup = re.fullmatch(r"(?:无|不设)(?:[。.]|$)", section.body)
        if no_setup:
            return section.evidence("单位概况明确无内设机构。", no_setup)
        facts = re.finditer(
            r"(?<![不未非])(?:纳入|列入)[^。]{0,35}决算(?:编制)?范围[^。]{2,80}"
            r"|(?:本单位|本级|本单位本级)[^。]{0,30}(?:单位决算|决算编制范围)"
            r"|(?:设置?|设有|下设|内设)(?:\d+|[一二三四五六七八九十]+)个(?:内设)?"
            r"(?:机构|部门|科室|执业点|(?:参照公务员法|事业)管理的科室)[^。]{0,88}"
            r"|(?:内设(?:[\u4e00-\u9fff]{0,5})机构|内设部门)(?:(?:有|包括)[:：]?[\u4e00-\u9fff]{2,20}|\d+个)"
            r"|(?:设置?|设有)[\u4e00-\u9fff、]{2,35}(?:等|类)内设(?:业务)?机构"
            r"|(?:为|是)[^。；;]{0,32}(?:所属|下属)[^。；;]{0,20}(?:机构|事业单位)[^。；;]{0,50}"
            r"|(?:无|不(?:另)?设(?:置)?|未设(?:置|立)?|不)内设机构", section.body,
        )
        for fact in facts:
            if _scope_has_current_period(section.body, fact, year):
                return section.evidence("单位概况披露本单位决算编制范围或内设机构构成。", fact)
    return RowEvidence("缺少本单位决算编制范围或单位概况中的实际机构构成。")


def _section_disclosure(
    pages: Sequence[str], title: str, body_pattern: str, answer: str, missing: str,
    *, include_subsections: bool = False, year: int | None = None, current_period: bool = False,
) -> RowEvidence:
    for section in _sections(pages, title, include_subsections=include_subsections):
        matches = (_current_matches(body_pattern, section.body, year) if current_period
                   else list(re.finditer(body_pattern, section.body)))
        if matches:
            return section.evidence(answer, matches[0])
    return RowEvidence(missing)


def _glossary(pages: Sequence[str]) -> RowEvidence:
    for number, raw in enumerate(pages, 1):
        title = re.search(r"(?m)^[^\S\n]*(?:第四部分[^\S\n]*)?名\s*词\s*解\s*释[^\S\n]*$", raw)
        if not title:
            continue
        # 标题可能独占一页，后一页仍须有“术语：指……”形式的实际释义。
        for page, candidate in enumerate([raw[title.end():], *pages[number:number + 1]], number):
            if re.search(r"[\u4e00-\u9fff]{2,24}[:：](?:是?指|反映)[\u4e00-\u9fff]{4}", _compact(candidate)):
                return RowEvidence("原件名词解释部分列有专业术语及释义。", tuple(sorted({number, page})), True)
    return RowEvidence("缺少名词解释正文中的术语和释义。")


def _hierarchy_lanes(rows: list[list[str]], *, functional: bool) -> list[tuple[int, int, int]]:
    headers = list(zip(*rows[:5], strict=True))
    columns = ["".join(column) for column in headers]
    starts = [i for i, column in enumerate(columns) if "科目编码" in column]
    if not starts:
        return []
    ends = starts[1:] + [len(columns)]
    layouts = []
    for start, end in zip(starts, ends, strict=True):
        name = next((i for i in range(start + 1, end) if "科目名称" in columns[i]), None)
        if name is not None and name - start in {1, 3 if functional else 2} and name + 1 < end:
            layouts.append((start, name, end))
    return layouts


def _hierarchy_code(cells: list[str], start: int, end: int, lengths: set[int]) -> str:
    parts = cells[start:end]
    if not parts:
        return ""
    if len(parts[0]) in lengths and parts[0].isdigit() and not any(parts[1:]):
        # 有的报表保留类款项三个表头，但每行把完整编码填在第一格。
        return parts[0]
    if len(parts) > 1:
        if not re.fullmatch(r"[0-9]{3}", parts[0]):
            return ""
        # 空第二级后出现第三级代表列对齐或编码异常。
        if any(not re.fullmatch(r"[0-9]{2}", part) for part in parts[1:] if part) or (len(parts) == 3 and not parts[1] and parts[2]):
            return ""
    code = "".join(parts)
    return code if len(code) in lengths and re.fullmatch(r"[0-9]+", code) else ""


def _level(
    grids_on: Callable[[int], list[list[list[str]]]],
    table_pages: Sequence[int], next_pages: Sequence[int], *, functional: bool,
) -> RowEvidence:
    label, lengths = ("功能分类项级", {3, 5, 7}) if functional else ("经济分类款级", {3, 5})
    stop = next((page for page in next_pages if table_pages and page > table_pages[-1]), None)
    if not table_pages:
        return RowEvidence(f"未定位原件对应决算表，无法核查{label}明细。")
    page_numbers = range(table_pages[0], stop) if stop else table_pages
    rows: dict[str, tuple[str, int, bool]] = {}
    leaf_length = max(lengths)
    last_layout: list[tuple[int, int, int]] = []
    previous_grid_page = 0
    for number in page_numbers:
        try:
            grids = grids_on(number)
        except (RuntimeError, ValueError):
            return RowEvidence(f"第 {number} 页的表格列无法可靠识别，待核对{label}明细。")
        for entries in grids:
            layout = _hierarchy_lanes(entries, functional=functional)
            if not layout and entries and last_layout and previous_grid_page == number - 1:
                width = len(entries[0])
                if width == last_layout[-1][2] and any(
                    _hierarchy_code(entries[0], start, name, lengths) for start, name, _ in last_layout
                ):
                    layout = last_layout  # 无重复表头的续页须沿用前页列宽且从同类科目行开始。
            if layout:
                last_layout, previous_grid_page = layout, number
            for row in entries:
                for start, name, end in layout:
                    code = _hierarchy_code(row, start, name, lengths)
                    if not code or not re.search(r"[\u4e00-\u9fff]", row[name]):
                        continue
                    values = [Decimal(x.replace(",", "").replace("−", "-")) for x in row[name+1:end] if _NUMBER.fullmatch(x)]
                    old = rows.get(code)
                    rows[code] = (row[name], number, any(v != 0 for v in values) or bool(old and old[2]))
    leaves = {code: row for code, row in rows.items() if len(code) == leaf_length}
    if not leaves or not any(row[2] for row in leaves.values()):
        return RowEvidence(f"对应决算表未读到可核实的{leaf_length}位科目编码、名称及发生额，待核对{label}明细。")
    missing = [code for code, (_, _, active) in rows.items() if active and len(code) < leaf_length
               and not any(leaf.startswith(code) and row[2] for leaf, row in leaves.items())]
    if missing:
        return RowEvidence(f"有发生额的科目 {'、'.join(missing[:4])} 缺少可核对的{label}明细。")
    example, (name, _, _) = next((code, row) for code, row in leaves.items() if row[2])
    return RowEvidence(f"原表列示{label}科目编码和金额，例如 {example} {name}。",
                       tuple(sorted({row[1] for row in leaves.values()})), True)


def _current_marker(year: int | None) -> str:
    return _CURRENT.format(year=year if year is not None else r"(?!)")


def _prior_period(year: int | None, *, capture_base: bool = False) -> str:
    previous = year - 1 if year is not None else r"(?!)"
    base = rf"(?P<amount>{_MONEY_NUMBER})(?P<unit>{_MONEY_UNIT})?" if capture_base else rf"{_MONEY_NUMBER}(?:{_MONEY_UNIT})?"
    return (
        rf"(?:上年(?:度)?(?:同期)?|去年|{previous}年(?:度)?)(?:的)?(?:实际|(?:支出)?决算(?:数)?|数)?"
        rf"(?:\({base}\))?"
    )


def _prior_comparison(year: int | None) -> str:
    return rf"(?:与|比|较){_prior_period(year)}(?:相比|比较|比)?(?:,|:)?(?!预算)"


@dataclass(frozen=True)
class _Movement:
    match: re.Match
    direction: int

    @property
    def display(self) -> str:
        if self.direction == 0 and self.match["flat"]:
            return self.match["word"]
        change = {"加": "增加", "少": "减少"}.get(self.match["direction"], self.match["direction"])
        return change + self.match["delta"] + self.match["delta_unit"]

    @property
    def wan(self) -> Decimal | None:
        if not self.direction:
            return Decimal(0)
        unit = self.match["delta_unit"]
        if unit == "%":
            return None
        return self.direction * Decimal(self.match["delta"].replace(",", "")) * _WAN[unit]

    @property
    def rate(self) -> Decimal | None:
        if self.match["delta_unit"] != "%":
            return None
        return self.direction * Decimal(self.match["delta"].replace(",", ""))


def _as_movement(match: re.Match) -> _Movement:
    change = match["direction"]
    direction = 0 if not change or Decimal(match["delta"].replace(",", "")) == 0 else (1 if change in _UP else -1)
    return _Movement(match, direction)


def _movement_rates(body: str, movement: _Movement) -> list[_Movement]:
    rates = [movement] if movement.rate is not None else []
    tail = re.compile(rf"{_COMMA}(?:同比)?(?:小幅|略)?(?P<word>{_DELTA}){_CLAUSE_END}")
    end = movement.match.end()
    while (match := tail.match(body, end)) and match["delta_unit"] == "%":
        rates.append(_as_movement(match))
        end = match.end()
    return rates


def _rate_direction_conflict(movement: _Movement, rates: Sequence[_Movement]) -> list[re.Match]:
    return [
        rate.match for rate in rates if rate.direction
        and (movement.match["flat"] or rate.direction * movement.direction < 0)
    ]


def _clause_prefix(body: str, position: int) -> str:
    return re.split(rf"[。；;:、]|{_COMMA}", body[:position])[-1]


def _uses_current_period(body: str, match: re.Match, year: int | None) -> bool:
    # “2024年度情况：”为随后各句设定说明期间，单一比较基数不改变所在期间。
    start = match.start() + int(match.group()[0] in "。；;")
    prefix = body[:start]
    heading = list(_PERIOD_HEADING.finditer(prefix))
    if heading:
        prefix = prefix[heading[-1].end():]
    statement = re.split(r"[。；;]", prefix)[-1]
    subjects = re.findall(rf"(?<![与比较至]){_PERIOD_LABEL}", statement)
    return (
        bool(re.fullmatch(_current_marker(year), subjects[-1])) if subjects
        else not heading or bool(re.fullmatch(_current_marker(year), heading[-1]["period"]))
    )


def _scope_has_current_period(body: str, match: re.Match, year: int | None) -> bool:
    if re.search(r"(?:没有|不得|尚未|计划|拟|将)$", _clause_prefix(body, match.start())):
        return False
    written_period = re.search(_PERIOD_LABEL, match.group())
    if written_period:
        return bool(re.fullmatch(_current_marker(year), written_period.group()))
    return _uses_current_period(body, match, year)


_RATE_TAIL = (
    rf"(?:{_COMMA}(?:同比)?(?:小幅|略)?(?:{_CHANGE}|{_RATE_UP}|{_RATE_DOWN})"
    rf"(?:\({_CHANGE}\))?(?:了|为)?{_MONEY_NUMBER}%)*"
)


def _parallel_gap(gap: str) -> bool:
    return bool(re.fullmatch(rf"{_RATE_TAIL}(?:{_COMMA}|[；;、])", gap))


def _metric_movements(
    body: str, metric: str, year: int | None, *, after: _Movement | None = None,
) -> list[_Movement]:
    prior = _prior_comparison(year)
    current = _current_marker(year)
    optional_amount = rf"(?:为?{_MONEY_TOKEN},)?"
    for_metric = (
        rf"(?:{metric}{optional_amount}(?:{prior}|同比)(?:{metric})?|"
        rf"(?:{prior}|同比)(?:{current})?{metric}" + (rf"|{metric}" if after else "") + ")"
        rf"(?P<word>{_DELTA}){_CLAUSE_END}"
    )
    results = []
    start = after.match.end() if after else 0
    for match in re.compile(for_metric).finditer(body, start):
        prefix = _clause_prefix(body, match.start())
        preceding_amount = re.fullmatch(rf"(?:[\u4e00-\u9fff()·]{{0,65}}{current})?{metric}(?:为)?{_MONEY_TOKEN}", prefix)
        if prefix and not re.fullmatch(current, prefix) and not preceding_amount:
            continue
        if not _uses_current_period(body, match, year) or after and not _parallel_gap(body[start:match.start()]):
            continue
        results.append(_as_movement(match))
    return results


def _reason_text(match: re.Match) -> str:
    return re.sub(_COMMA, "，", match["reason"]).replace(";", "；")


def _usable_reason(match: re.Match) -> bool:
    return not (_PENDING_REASON.search(match["reason"]) or _GENERIC_REASON.fullmatch(match["reason"]))


def _missing_reason(reason: re.Match | None) -> str:
    if reason and _PENDING_REASON.search(reason["reason"]):
        return "原文明示原因尚待核实或补充。"
    if reason:
        return "原文只说明按实际列支或重复变动方向，缺少具体变动原因。"
    return "缺少对应的同比变动原因。"


def _direct_reason(
    body: str, movement: _Movement, metric: str | None = None, *, usable_only: bool = True,
    reason_pattern: str = _REASON,
) -> re.Match | None:
    # 跨到下一句时仍须直接承接同比，不能跳过其他指标、预算比较或分项。
    if movement.direction > 0:
        direction = r"(?:增加|增长|上升|提高)"
    elif movement.direction < 0:
        direction = r"(?:减少|下降|降低)"
    else:
        direction = rf"(?:{_FLAT})"
    subject = rf"(?:{metric})?" if metric else ""
    pattern = re.compile(
        rf"{_RATE_TAIL}(?:[。；;]|{_COMMA})?"
        rf"{subject}(?:(?:同比)?{direction}(?:的)?|同比(?:变动)?(?:的)?)?{reason_pattern}"
    )
    reason = pattern.match(body, movement.match.end())
    return reason if reason and (not usable_only or _usable_reason(reason)) else None


def _financial_amounts(body: str, metrics: Mapping[str, str], year: int | None) -> dict[str, re.Match]:
    amounts = {}
    current = _current_marker(year)
    for name, metric in metrics.items():
        if name == "收入支出总计":
            metric = rf"(?:{metric}|收入支出总?)"
        candidates = []
        for match in re.finditer(
            rf"{metric}(?:为|共计|是)?{_MONEY}(?:{_CLAUSE_END}|(?={_prior_comparison(year)}))", body,
        ):
            prefix = _clause_prefix(body, match.start())
            if not _uses_current_period(body, match, year) or prefix and (
                re.search(r"预算|预计|计划|相比|比较|(?<!相)比\d{4}年|与\d{4}年", prefix)
                or not re.fullmatch(rf"[\u4e00-\u9fff()·]{{0,65}}{current}", prefix)
            ):
                continue
            candidates.append(match)
        if candidates and len({_wan(candidate) for candidate in candidates}) == 1:
            amounts[name] = candidates[0]
    return amounts


def _financial_movement_after_prior_amount(
    body: str, metric: str, year: int | None, *, implicit_comparison: bool = False,
) -> tuple[_Movement, re.Match] | None:
    if year is None:
        return None
    # 先陈列上年同指标实绩，再紧接“本年较上年……”时，主语可以省略。
    prior = re.compile(rf"{year - 1}年(?:度)?{metric}(?:为|共计|是)?{_MONEY}{_CLAUSE_END}")
    comparison_prefix = rf"(?:{_prior_comparison(year)}|同比)" + ("?" if implicit_comparison else "")
    comparison = re.compile(
        rf"(?:{_COMMA}|。){_current_marker(year)}{comparison_prefix}"
        rf"(?P<word>{_DELTA}){_CLAUSE_END}"
    )
    pairs = [
        (_as_movement(match), base) for base in prior.finditer(body)
        if not _clause_prefix(body, base.start()) and (match := comparison.match(body, base.end()))
    ]
    return pairs[0] if len(pairs) == 1 else None


def _financial_comparison_conflict(
    body: str, metric: str, year: int | None, actual: re.Match, movement: _Movement,
) -> tuple[str, list[re.Match]] | None:
    rates = _movement_rates(body, movement)
    opposite = _rate_direction_conflict(movement, rates)
    if opposite:
        return "同比金额和幅度的变动方向不一致。", opposite

    prior = re.search(rf"[与比较]{_prior_period(year, capture_base=True)}", movement.match.group())
    prior_values = []
    if prior and prior["amount"]:
        # 部分报告在同比括号里沿用本年同指标金额的单位。
        prior_values.append((prior["amount"], prior["unit"] or actual["unit"], movement.match))
    if year is not None:
        prior_amount = re.compile(rf"(?<![与比较]){year - 1}年(?:度)?{metric}(?:为|共计|是)?{_MONEY}{_CLAUSE_END}")
        prior_values.extend(
            (match["amount"], match["unit"], match) for match in prior_amount.finditer(body)
            if not _clause_prefix(body, match.start())
        )
    for number, unit, base in prior_values:
        previous = Decimal(number.replace(",", "")) * _WAN[unit]
        difference = _wan(actual) - previous
        if movement.wan is not None and amount_difference_exceeds_policy(difference - movement.wan, rounding_envelope(2)):
            return "本年和上年决算金额之差与所列同比增减额不一致。", [base]
        if previous <= 0:
            continue
        actual_error = half_unit_for_term(len(actual["amount"].partition(".")[2]), actual["unit"])
        base_error = half_unit_for_term(len(number.partition(".")[2]), unit)
        for rate in rates:
            value = rate.rate
            if value is None:
                continue
            # 以金额核对比例，保留原金额显示精度和百分比政策容差。
            proportional_change = previous * value / 100
            error = actual_error + base_error * abs(1 + value / 100) + previous * PERCENTAGE_POINT_TOLERANCE / 100
            if abs(difference - proportional_change) > error:
                return "本年和上年决算金额与所列同比增减比例不一致。", [base, rate.match]
    return None


def _financial_change(pages: Sequence[str], year: int | None) -> RowEvidence:
    sections = _sections(pages, r"收入支出决算总体情况说明", include_subsections=True)
    if not sections:
        # 缺首节标题时，只读第三部分开头、第二节收入说明之前的正文。采购等后续小节不能代替。
        text = _Text.from_pages(pages)
        for heading in _FINAL_NARRATIVE_PART.finditer(text.raw):
            following = _HEAD.search(text.raw, heading.end())
            if following and _compact(following['level']) == "二、" and _compact(following['title']) == "收入决算情况说明":
                start, end = text.compact_range(heading.end(), following.start())
                if start < end:
                    sections.append(_Section(text, start, end))
    for section in sections:
        body = section.body
        amounts = _financial_amounts(body, _FINANCIAL_METRICS, year)
        if "收入支出总计" in amounts:
            keys = ("收入支出总计",)
        elif all(name in amounts for name in ("收入总计", "支出总计")):
            keys = ("收入总计", "支出总计")
        else:
            return RowEvidence("缺少本年度收入支出总计，或分别披露的本年度收入总计和支出总计。")
        movements: dict[str, _Movement] = {}
        bases: dict[str, re.Match] = {}
        joint = _metric_movements(body, r"收入[、和及]支出(?:总计)?(?:分别|各)", year) if len(keys) == 2 else []
        for name in keys:
            metric = _FINANCIAL_METRICS[name]
            matches = _metric_movements(body, metric, year) or joint
            if not matches and "收入总计" in movements:
                matches = _metric_movements(body, metric, year, after=movements["收入总计"])
            if not matches and (implied := _financial_movement_after_prior_amount(body, metric, year)):
                movement, base = implied
                matches = [movement]
                bases[name] = base
            if len(matches) != 1:
                return section.evidence(f"{name}缺少本年度与上年决算的同口径增减或持平说明。",
                                        amounts[name], passed=False)
            conflict = _financial_comparison_conflict(body, metric, year, amounts[name], matches[0])
            if conflict:
                detail, proof = conflict
                return section.evidence(f"{name}，{detail}", amounts[name], matches[0].match, *proof, passed=False)
            movements[name] = matches[0]

        reasons = {}
        for name, movement in movements.items():
            if not movement.direction:
                continue
            reason = _direct_reason(body, movement, _FINANCIAL_METRICS[name], usable_only=False)
            if reason and _usable_reason(reason):
                reasons[name] = reason
            elif not reason and len(keys) == 2:
                # 并列两项可共用句末原因，前提是间隔内只有上一项的增幅及并列标点。
                other = next(m for key, m in movements.items() if key != name)
                gap = body[movement.match.end():other.match.start()]
                if movement.direction == other.direction and _parallel_gap(gap):
                    reason = _direct_reason(body, other, usable_only=False)
                if reason and _usable_reason(reason):
                    reasons[name] = reason
            if name not in reasons:
                detail = _missing_reason(reason)
                return section.evidence(f"{name}已披露上年决算同比变动，{detail}", movement.match,
                                        *([reason] if reason else []), passed=False)

        figures = [
            f"{name} {amounts[name]['amount']}{amounts[name]['unit']}，"
            f"较上年决算{movement.display if movement.direction else '持平'}"
            for name, movement in movements.items()
        ]
        reason_texts = dict.fromkeys(_reason_text(reason) for reason in reasons.values())
        # 比较句若给出上年同口径绝对数，按原文保留作定位依据。
        prior_amount = re.search(rf"({_prior_period(year)})", next(iter(movements.values())).match.group())
        previous = prior_amount[0] if prior_amount and "(" in prior_amount[0] else ""
        if bases:
            previous = "、".join(
                f"{year - 1}年度{name} {base['amount']}{base['unit']}" for name, base in bases.items()
            ) if year is not None else previous
        detail = "；".join(figures) + (f"（原文上年比较基数：{previous}）" if previous else "") + "。"
        if reason_texts:
            detail += "原因：" + "；".join(reason_texts) + "。"
        return section.evidence(detail, *[amounts[name] for name in keys],
                                *bases.values(), *(m.match for m in movements.values()), *reasons.values())
    return RowEvidence("缺少收入支出决算总体情况说明正文。")


def _operation_change(pages: Sequence[str], year: int | None) -> RowEvidence:
    metric = r"机关运行经费(?:支出)?(?:决算)?"
    absence_pattern = r"(?:无|未发生|没有发生)机关运行经费支出(?=[。；;,，]|$)"
    sections = _sections(pages, r"机关运行经费(?:支出|安排)?情况(?:说明)?")
    if not sections:
        # 有的报告在“其他重要事项”下直接说明全年无支出，随后才开始采购小节。
        for section in _sections(pages, r"其他重要事项(?:的)?情况(?:说明)?"):
            absence = _current_matches(absence_pattern, section.body, year)
            if absence and re.fullmatch(rf"[\u4e00-\u9fff]{{0,75}}{_current_marker(year)}{absence_pattern}[。.]?", section.body):
                return section.evidence("正文明确全年无机关运行经费支出。", absence[0])
    for section in sections:
        body = section.body
        absence = _current_matches(absence_pattern, body, year)
        amounts = _current_matches(rf"{metric}(?:为|共计|合计为|是)?{_MONEY}", body, year)
        if absence:
            if any(_wan(match) != 0 for match in amounts):
                return section.evidence("本年机关运行经费无支出说明与正文列示的非零金额有冲突。",
                                        absence[0], *amounts, passed=False)
            return section.evidence("正文明确全年无机关运行经费支出。", absence[0])
        if not amounts:
            continue
        if len({_wan(match) for match in amounts}) > 1:
            return section.evidence("同一说明出现不同的本年决算金额，待核对口径。", *amounts, passed=False)
        amount = amounts[0]
        # 此节只有机关运行经费一个主题，金额之后紧跟的比较可省略科目名。
        movement_match = re.compile(
            rf"[。,]?(?:{_prior_comparison(year)}|同比)(?:{metric})?(?P<word>{_DELTA}){_CLAUSE_END}"
        ).match(body, amount.end())
        implied = _financial_movement_after_prior_amount(body, metric, year, implicit_comparison=True) if not movement_match else None
        movement = _as_movement(movement_match) if movement_match else (implied[0] if implied else None)
        summary = f"机关运行经费支出 {amount['amount']}{amount['unit']}"
        if not movement:
            if not re.search(rf"同比|{_CHANGE}|[与比]\d{{4}}年|较上年", body[amount.end():amount.end()+115]):
                return section.evidence(f"正文披露{summary}。", amount)
            return section.evidence("已找到当年机关运行经费金额，缺少可核对的上年决算增减或持平说明。",
                                    amount, passed=False)
        conflict = _financial_comparison_conflict(body, metric, year, amount, movement)
        if conflict:
            detail, proof = conflict
            return section.evidence(f"机关运行经费支出，{detail}", amount, movement.match, *proof, passed=False)
        bases = [implied[1]] if implied else []
        if not movement.direction:
            return section.evidence(summary + "，与上年决算持平。", amount, movement.match, *bases)
        reason = _direct_reason(body, movement, usable_only=False)
        if reason and _usable_reason(reason):
            return section.evidence(f"{summary}，较上年决算{movement.display}。原因：{_reason_text(reason)}。",
                                    amount, movement.match, reason, *bases)
        return section.evidence(f"已找到当年机关运行经费金额与同比变动，{_missing_reason(reason)}",
                                amount, movement.match, *bases, *([reason] if reason else []), passed=False)
    return RowEvidence("缺少本年度机关运行经费支出金额或全年无支出说明。")


def _performance(pages: Sequence[str], year: int | None) -> RowEvidence:
    pairs = (
        rf"(?P<stage>编报绩效目标|绩效跟踪评价|实施绩效跟踪|绩效自评|开展绩效评价)[^。；;]{{0,36}}?"
        rf"项目(?P<count>\d+)个[,，]?(?:涉及|涉及预算|涉及资金|涉及财政资金)(?:预算)?(?:金额|资金)?{_MONEY}"
    )
    for section in _sections(pages, r"预算绩效(?:管理)?(?:工作)?情况(?:说明)?", include_subsections=True):
        pair = next(iter(_current_matches(pairs, section.body, year)), None)
        if pair and (int(pair["count"]) != 0 or Decimal(pair["amount"].replace(",", "")) == 0):
            return section.evidence(
                f"正文披露{pair['stage']}项目 {pair['count']} 个，涉及 {pair['amount']}{pair['unit']}。", pair,
            )
        no_projects = _current_matches(
            r"(?:(?:本年(?:度)?|本单位|本部门)?(?:无|未安排|未开展)(?:纳入|实行)?(?:预算)?绩效管理(?:的)?项目"
            r"|无项目预算[,，]?(?:因此|故|因而)未开展(?:预算|项目)绩效管理(?:工作)?)(?=[。；;,，]|$)",
            section.body, year,
        )
        if no_projects:
            return section.evidence("正文明确本年度无纳入预算绩效管理的项目。", no_projects[0])
    return RowEvidence("缺少同一绩效管理事项的项目数量及涉及金额，或本年度无适用项目的明确说明。")


_OVERSEAS = "因公出国（境）费"
_VEHICLE = "公务用车购置及运行费"
_RECEPTION = "公务接待费"
_PURCHASE, _OPERATION = (name for name, _ in _VEHICLE_LABELS.values())
_DRIVER_INCREASE = r"上调|增加|增长|增多|提高|提升|上涨|新增|恢复"
_DRIVER_DECREASE = r"下调|减少|下降|降低|压[缩减]|缩减|节约|取消|暂停|停止"
_DRIVER_ADJUSTMENT = r"调整|浮动|不同|区别"
_DRIVER_FACTS = {
    _OPERATION: (
        r"(?:运行)?维护(?:次数|事项|频[次率])|"
        r"(?:维修|修理|保养|维保)(?:保养)?(?:次数|频[次率]|事项|费用|费|支出|成本)?|"
        r"油(?:费|价|耗)|燃油(?:消耗|价格|费)?|加油|充电|电池租赁|保险(?:费率|费)?|"
        r"(?:行驶|使用)(?:里程|年限|年数|频[次率])|(?:公务|执法|训练)?(?:车辆|用车|公务车)的?使用|"
        r"(?:训练|执法)用车|监管执法频[次率]"
    ),
    _RECEPTION: (
        r"(?:接待|公务活动|学习交流活动|考察活动)(?:批次|次数|数量|人次|人数|频[次率]|标准|活动)?|"
        r"批次[、,，](?:人数|人次)"
    ),
    _OVERSEAS: r"(?:出访|出国\(境\)|国际交流|赴境外)(?:团组|批次|次数|数量|人次|人数|任务|活动|行程)?",
}
_DRIVER_MOVEMENT = {
    (label, direction): re.compile(
        rf"(?:{driver})(?!费(?:用)?|经费|支出)[^,。；;]{{0,19}}"
        rf"(?<!没有)(?<!未)(?<!不)(?:{change}|{_DRIVER_ADJUSTMENT})"
        rf"|(?<!没有)(?<!未)(?<!不)(?:{change}|{_DRIVER_ADJUSTMENT})(?:了|的)?"
        rf"[^,。；;]{{0,8}}(?:{driver})(?!费(?:用)?|经费|支出)"
    )
    for label, driver in _DRIVER_FACTS.items()
    for direction, change in ((1, _DRIVER_INCREASE), (-1, _DRIVER_DECREASE))
}
_VEHICLE_COUNT = r"(?:[1-9]\d*|[一二三四五六七八九十]+)[辆部台]"
_VEHICLE_PURCHASE_EVENT = re.compile(
    rf"(?:购置|购入|购换|(?:新|更)换|采购|(?<!未)更新)(?:了|的)?(?:{_VEHICLE_COUNT})?"
    r"(?:公务|执法|新(?:能源)?)?(?:用车|车辆|公车|车)(?!的?(?:维保|维修|保养|运行|费|支出))|"
    rf"(?:公务用车|公务车辆|公务车|公车|车辆)(?:新|新增|更换|购买)*(?:购置|购入|采购)(?:了)?{_VEHICLE_COUNT}"
)
_VEHICLE_NO_PURCHASE = re.compile(
    r"(?:未|没有|无|不)(?:再|新增|新)?(?:(?:购置|购入|购买)(?:了)?(?:任何)?(?:公务)?(?:用车|车辆|公车|公务车|新车)|新增公务(?:用车|车))|"
    r"(?:无|没有|未安排|不安排)(?:新增)?公务(?:用车|车)购置(?:费|支出|计划)?|"
    r"(?:未|没有|无|不)购车|"
    r"实际(?:购置|购买|购入)?(?:数(?:量)?为)?[0零]辆|实际未(?:购置|购买|购入)"
)
_PURCHASE_ACROSS_YEARS = re.compile(
    r"(?:上年(?:度)?|去年)[^,。；;]{0,15}(?:购车|购置|购入)[^。；;]{0,22}"
    r"(?:本年(?:度)?|当年)(?:未|没有|不)(?:再|新)?(?:购置|购车|购入)"
)
_NON_REALIZED_PREFIX = re.compile(
    r"(?:计划|拟|准备|预计|打算|将要|将于|明年|下一?年度?|今后|是否|讨论|研究|考虑|争取|力争)"
)
_ACTUAL_ZERO_PURCHASE = re.compile(
    r"实际(?:购置|购买|购入)?(?:数(?:量)?为)?[0零]辆|实际未(?:购置|购买|购入)"
)
_TRANSITION_UNIT = r"(?:[次辆批人个台趟]|万?公里|万人?次)"
_TRANSITION_VERB = r"(?P<verb>增(?:加|长)?|升|提高|上升|扩[大张]|减(?:少)?|降(?:低)?|下降|缩减|压[缩减])"
_TRANSITION_TAIL = (
    rf"[^,，。；;]{{0,8}}(?:由|从)(?:上年(?:度)?|去年|20\d{{2}}年(?:度)?)?的?"
    rf"(?P<a>\d+(?:\.\d+)?){_TRANSITION_UNIT}?(?![%％]|万?元|亿元)"
    rf"[,，]?{_TRANSITION_VERB}?(?:至|到|为)(?:本年(?:度)?|当年|20\d{{2}}年(?:度)?)?的?"
    rf"(?P<b>\d+(?:\.\d+)?){_TRANSITION_UNIT}?(?![%％]|万?元|亿元)"
)
_DRIVER_TRANSITION = {
    label: re.compile(rf"(?:{driver})(?!费(?:用)?|经费|支出){_TRANSITION_TAIL}")
    for label, driver in _DRIVER_FACTS.items()
}
_PURCHASE_TRANSITION = re.compile(
    rf"(?:(?:公务)?(?:用车|车辆|公车)?购置(?:数量|数)?){_TRANSITION_TAIL}"
)
_DRIVER_FLAT_FOR = {
    _OPERATION: re.compile(
        r"(?:维修|修理|保养|维保|维护|使用|运行)(?:次数|频[次率]|里程|量)?[^。；;]{0,6}"
        r"(?:(?:仍)?(?:与|同)(?:上年(?:度)?|去年|20\d{2}年(?:度)?)?(?:相同|持平|一致)|"
        r"(?:没有|未)(?:增加|减少|变化|变动))"
    ),
    _RECEPTION: re.compile(
        r"(?:接待|公务活动)(?:批次|次数|人数|人次|数量)?[^。；;]{0,6}"
        r"(?:(?:仍)?(?:与|同)(?:上年(?:度)?|去年|20\d{2}年(?:度)?)?(?:相同|持平|一致)|"
        r"(?:没有|未)(?:增加|减少|变化|变动))"
    ),
    _OVERSEAS: re.compile(
        r"(?:出访|出国\(境\))(?:团组|批次|次数|人数|人次)?[^。；;]{0,6}"
        r"(?:(?:仍)?(?:与|同)(?:上年(?:度)?|去年|20\d{2}年(?:度)?)?(?:相同|持平|一致)|"
        r"(?:没有|未)(?:增加|减少|变化|变动))"
    ),
}
_RECEPTION_EVENT = re.compile(
    r"(?:未|没有|无)(?:发生|开展|安排|正常|任何|实际)*(?:公务)?接待(?!费|支出|经费|的费用)|"
    r"(?:新增[^,。；;]{0,22}接待|接待了?[^,。；;]{0,20}(?:批次|人次|考察团)|"
    r"(?:产生|只有|仅有|开展)[^,。；;]{0,12}公务接待[一二三四五六七八九十\d]+(?:次|批)|"
    r"只有[一二三四五六七八九十\d]+个?批次的公务接待|"
    r"接待[了过]?(?:外地|外省|上级)[^,。；;]{2,24})"
)
_RECEPTION_OCCURRED = re.compile(
    r"(?<!未)(?<!没有)(?<!没)(?<!无)(?<!不)(?:发生|产生|有)公务接待(?:事务发生|活动)?(?!费|支出|经费)"
)
_OVERSEAS_EVENT = re.compile(
    r"(?:实施|组织|参加|新增|取消|停止|未安排|未发生|没有|无)[^,。；;]{0,12}"
    r"(?:因公出国\(境\)(?!费|支出)|出访|赴境外|境外考察)|"
    r"(?:因公出国\(境\)|出访)[^,。；;]{0,10}(?:取消|暂停|恢复|统一由[^,。；;]{1,10}(?:承担|安排))"
)

_THREE_PUBLIC_REASON = _REASON.removesuffix(")") + (
    r"(?:[。；;](?:具体(?:而言|为|是)|主要表现为|其原因是|"
    r"(?:(?:本年|当年)(?:度)?|今年)(?![^。；;]{0,45}(?:预算|支出决算)))[^。；;]{2,150})?)"
)
_THREE_PUBLIC_DETAIL_HEADING = re.compile(r"\([一二三四五六七八九十]+\)[^。；;]{0,36}决算具体情况")
_BUDGET_REASON_COMPARISON = re.compile(
    rf"(?:比|较|与)(?:{_PERIOD_LABEL}|年初|全年)?预算|(?:[大小高低等]于|持平)预算|完成预算"
)


def _three_public_reason_period(text: str, year: int | None) -> tuple[bool, bool]:
    periods = {int(y) for y in re.findall(r"(20\d{2})年(?:度)?(?!初|末)", text)}
    valid = not (
        (year is not None and periods - {year, year - 1})
        or _BUDGET_REASON_COMPARISON.search(text)
        or re.search(rf"(?:比|较|与){_current_marker(year)}", text)
    )
    has_current = bool(re.search(_current_marker(year), text))
    prior_only = not has_current and (
        bool(periods) or bool(re.match(r"(?:上年|去年)", text.lstrip(",，:：")))
    ) and not re.search(
        r"(?:[比较与](?:上年|去年|20\d{2}年)|"
        r"(?:由|从)(?:上年(?:度)?|去年|20\d{2}年(?:度)?)[^。；;]{0,16}(?:增|升|提|减|降|至|到)|同比)",
        text,
    )
    return valid, prior_only


def _split_reason_clauses(text: str) -> list[str]:
    spans: list[str] = []
    pos = 0
    for sep in re.finditer(rf"(?:[。；;]|{_COMMA})+", text):
        part = text[pos:sep.start()].strip()
        if part:
            spans.append(part)
        pos = sep.end()
    tail = text[pos:].strip()
    if tail:
        spans.append(tail)
    return spans or [text]


def _is_realized_clause(clause: str, match_start: int) -> bool:
    before = clause[:match_start]
    for marker in _NON_REALIZED_PREFIX.finditer(before):
        if marker.group() == "计划" and re.search(
            r"(?:无|没有|未安排|不安排)[^,，。；;]{0,8}$", before[:marker.start()],
        ):
            continue
        return False
    if re.search(r"(?:尚未实施|尚在(?:讨论|研究|考虑)|待定|计划(?:于)?明年)", clause):
        return False
    if re.search(r"购置计划", clause) and not re.search(
        r"(?:无|没有|未安排|不安排)[^,，。；;]{0,10}购置计划", clause,
    ):
        return False
    return True


def _transition_direction(match: re.Match) -> int:
    start_val = Decimal(match["a"])
    end_val = Decimal(match["b"])
    if end_val == start_val:
        return 0
    num_dir = 1 if end_val > start_val else -1
    verb = match.groupdict().get("verb")
    if verb:
        verb_dir = 1 if verb[0] in ("增", "升", "提", "上", "扩") else -1
        if verb_dir != num_dir:
            return 0
    return num_dir


def _three_public_reason_metrics(text: str, year: int | None, direction: int) -> set[str]:
    """从原因的活动、成本或措施中识别对应分项。仅陈述费用结果不构成原因。"""
    valid, prior_only = _three_public_reason_period(text, year)
    if not valid or _PENDING_REASON.search(text):
        return set()
    metrics: set[str] = set()
    clauses = _split_reason_clauses(text)
    actual_zero_purchase = bool(_ACTUAL_ZERO_PURCHASE.search(text))

    # 购置识别：无/未购置（含“无公务车购置计划”）、跨年对照、实际购置数量或车型差异。
    if direction < 0:
        if _PURCHASE_ACROSS_YEARS.search(text):
            metrics.add(_PURCHASE)
        else:
            for clause in clauses:
                c_valid, c_prior_only = _three_public_reason_period(clause, year)
                if not c_valid:
                    continue
                if not c_prior_only and (match := _VEHICLE_NO_PURCHASE.search(clause)):
                    if _is_realized_clause(clause, match.start()):
                        metrics.add(_PURCHASE)
                        break
                if c_prior_only and (
                    re.search(r"(?:有|发生)公务(?:用车|车)购置(?:费|支出)", clause)
                    or (
                        (match := _VEHICLE_PURCHASE_EVENT.search(clause))
                        and not _VEHICLE_NO_PURCHASE.search(clause)
                        and _is_realized_clause(clause, match.start())
                        and not any(
                            not _three_public_reason_period(other, year)[1]
                            and _VEHICLE_PURCHASE_EVENT.search(other)
                            and not _VEHICLE_NO_PURCHASE.search(other)
                            for other in clauses
                        )
                    )
                ):
                    metrics.add(_PURCHASE)
                    break

    if not actual_zero_purchase:
        for clause in clauses:
            match = _VEHICLE_PURCHASE_EVENT.search(clause)
            if not match or _VEHICLE_NO_PURCHASE.search(clause):
                continue
            if not _is_realized_clause(clause, match.start()):
                continue
            if (
                (direction > 0 and not prior_only)
                or (direction < 0 and prior_only)
                or (
                    re.search(_current_marker(year), text)
                    and re.search(r"车型|车辆类型|型号|价格", text)
                    and re.search(r"不同|区别|差异|增|减|提高|下降|高|低", text)
                )
                or (
                    re.search(_current_marker(year), text)
                    and "数量" in text
                    and (
                        (direction > 0 and re.search(r"增|多|提高|上升", text))
                        or (direction < 0 and re.search(r"减|少|下降|降低", text))
                    )
                )
            ):
                metrics.add(_PURCHASE)
                break

    if not prior_only and not (direction > 0 and actual_zero_purchase):
        for clause in clauses:
            match = _PURCHASE_TRANSITION.search(clause)
            if match and _is_realized_clause(clause, match.start()) and _transition_direction(match) == direction:
                metrics.add(_PURCHASE)
                break

    if prior_only:
        return metrics

    for (label, fact_direction), pattern in _DRIVER_MOVEMENT.items():
        if fact_direction != direction:
            continue
        flat_pat = _DRIVER_FLAT_FOR.get(label)
        for clause in clauses:
            if flat_pat and flat_pat.search(clause):
                continue
            for match in pattern.finditer(clause):
                if _is_realized_clause(clause, match.start()):
                    metrics.add(label)
                    break

    for label, pattern in _DRIVER_TRANSITION.items():
        flat_pat = _DRIVER_FLAT_FOR.get(label)
        for clause in clauses:
            if flat_pat and flat_pat.search(clause):
                continue
            for match in pattern.finditer(clause):
                if _is_realized_clause(clause, match.start()) and _transition_direction(match) == direction:
                    metrics.add(label)
                    break

    if direction < 0:
        for clause in clauses:
            match = re.search(r"车辆?[^,。；;]{0,20}(?:报废|停驶)|绿色出行|节约用车", clause)
            if match and _is_realized_clause(clause, match.start()):
                metrics.add(_OPERATION)
                break

    for clause in clauses:
        reception = _RECEPTION_EVENT.search(clause)
        if reception and _is_realized_clause(clause, reception.start()) and (
            (reception[0].startswith(("未", "没有", "无", "只有", "仅有")) and direction < 0)
            or (not reception[0].startswith(("未", "没有", "无", "只有", "仅有")) and direction > 0)
        ):
            metrics.add(_RECEPTION)
            break

    for clause in clauses:
        overseas = _OVERSEAS_EVENT.search(clause)
        if overseas and _is_realized_clause(clause, overseas.start()) and (
            (direction < 0) == bool(re.search(r"未|没有|^无|取消|暂停|停止|统一由", overseas[0]))
        ):
            metrics.add(_OVERSEAS)
            break

    if direction < 0 and "紧日子" in text and re.search(r"严(?:格)?控制?公务接待费支出", text):
        metrics.add(_RECEPTION)
    return metrics


def _three_public_reason_supports(text: str, year: int | None, direction: int, metric: str) -> bool:
    labels = _three_public_reason_metrics(text, year, direction)
    if metric == _VEHICLE:
        return bool(labels & {_PURCHASE, _OPERATION})
    return metric in labels


def _three_public_reasons(
    body: str, movement: _Movement, year: int | None,
) -> tuple[dict[str, _Movement], dict[str, re.Match], dict[str, list[re.Match]], list[re.Match]]:
    labels = {
        _OVERSEAS: r"因公出国(?:\(境\))?费",
        _VEHICLE: rf"(?:{_TOP_AMOUNTS[_VEHICLE]}|公务用车费)",
        _RECEPTION: _TOP_AMOUNTS[_RECEPTION],
    }
    labels.update({name: pattern for name, pattern in _VEHICLE_LABELS.values()})
    prior = _prior_comparison(year)
    start = movement.match.end()
    stop = _THREE_PUBLIC_DETAIL_HEADING.search(body, start)
    end = stop.start() if stop else len(body)
    # 来源是总额同比段，分项可沿用该段比较期。遇到另一期间或预算比较不能沿用。
    non_yoy = re.compile(
        rf"(?:[。；;]|{_COMMA})(?:(?:{_current_marker(year)})?"
        rf"(?:{'|'.join(labels.values())}|{_TOP_AMOUNTS['合计']})(?:支出)?(?:决算(?:数)?)?)?"
        rf"(?:[与比较](?:(?!{_prior_period(year)})20\d{{2}}年|(?:本年|年初|全年)?预算)"
        r"|(?:大于|小于|高于|低于|等于|持平)(?:本年|年初|全年)?预算)"
    )
    explicit_yoy = re.compile(
        rf"(?:[。；;:]|{_COMMA})(?:{_current_marker(year)})?"
        rf"(?:(?:{prior}|同比)(?:{'|'.join(labels.values())})|"
        rf"(?:{'|'.join(labels.values())})(?:财政拨款)?(?:支出)?(?:决算(?:数)?)?(?:{prior}|同比))"
        rf"(?:财政拨款)?(?:支出)?(?:决算(?:数)?)?{_DELTA}{_CLAUSE_END}"
    )
    # 预算句只暂停省略比较基准的继承。后面的显式同比重新建立比较范围。
    scopes = sorted(
        [(m.start(), False) for pattern in (non_yoy, _PERIOD_HEADING)
         for m in pattern.finditer(body, start, end)]
        + [(m.start(), True) for m in explicit_yoy.finditer(body, start, end)
           if _uses_current_period(body, m, year)],
    )

    def in_yoy_scope(match: re.Match) -> bool:
        return next((yoy for pos, yoy in reversed(scopes) if pos <= match.start()), True)

    parts, reasons, conflicts = {}, {}, {}
    ambiguous: list[re.Match] = []
    boundary = rf"(?:[。；;:]|{_COMMA}|^)"
    for name, label in labels.items():
        metric = rf"{label}(?:财政拨款)?(?:支出)?(?:决算(?:数)?)?"
        ambiguous.extend(m for m in re.finditer(
            rf"{boundary}(?:{_current_marker(year)})?{metric}(?:{prior}|同比)?"
            rf"(?:增(?:加)?(?:减(?:少)?|少)|减(?:少)?(?:增(?:加)?|加)){_MONEY_TOKEN}{_CLAUSE_END}", body,
        ) if start <= m.start() < end and in_yoy_scope(m) and _uses_current_period(body, m, year))
        pattern = re.compile(
            rf"{boundary}(?:{_current_marker(year)})?"
            rf"(?:(?:{prior}|同比){metric}|{metric}(?:为?{_MONEY_TOKEN},)?(?:{prior}|同比)?)"
            rf"(?P<word>{_DELTA}){_CLAUSE_END}"
        )
        candidates = [_as_movement(match) for match in pattern.finditer(body, start, end)
                      if in_yoy_scope(match) and _uses_current_period(body, match, year)]
        if not candidates:
            continue
        part = max(candidates, key=lambda candidate: candidate.wan is not None)
        rates = [rate for candidate in candidates for rate in _movement_rates(body, candidate)]
        opposite = _rate_direction_conflict(part, rates)
        monetary = {candidate.wan for candidate in candidates if candidate.wan is not None}
        directions = {candidate.direction for candidate in candidates}
        if opposite or len(monetary) > 1 or len(directions) > 1:
            conflicts[name] = [candidate.match for candidate in candidates] + opposite
            continue
        parts[name] = part
        if not part.direction and name != _VEHICLE:
            continue
        direction_pat = rf"(?:{_CHANGE}|{_FLAT}|同比变动)" if not part.direction else rf"(?:{_CHANGE}|同比变动)"
        explicit = re.compile(
            rf"{boundary}(?:{_current_marker(year)})?{metric}(?:{prior}|同比)?"
            rf"(?P<reason_direction>{direction_pat})(?:的)?[,]?{_THREE_PUBLIC_REASON}"
        )
        named_reasons = list(explicit.finditer(body, candidates[0].match.end(), end))
        direct = _direct_reason(body, part, usable_only=False, reason_pattern=_THREE_PUBLIC_REASON)
        options = [*([direct] if direct else []), *named_reasons]
        options = [reason for reason in options if reason.end() <= end and in_yoy_scope(reason)
                   and _uses_current_period(body, reason, year)]
        if options:
            if not part.direction:
                reasons[name] = next(
                    (
                        reason for reason in options
                        if any(
                            _three_public_reason_metrics(reason["reason"], year, d) & {_PURCHASE, _OPERATION}
                            for d in (1, -1)
                        )
                    ),
                    options[0],
                )
            else:
                reasons[name] = next((reason for reason in options
                                      if _three_public_part_explanation(name, part, reason, year)[0]), options[0])
    return parts, reasons, conflicts, ambiguous


def _three_public_named_reasons(body: str, start: int, year: int | None) -> list[re.Match]:
    # 原文数额或方向有疑点时，原因仍是一条可展示的事实，不用它推断冲突项的方向。
    detail = _THREE_PUBLIC_DETAIL_HEADING.search(body, start)
    end = detail.start() if detail else len(body)
    labels = "|".join((*list(_TOP_AMOUNTS.values())[1:], *(pattern for _, pattern in _VEHICLE_LABELS.values())))
    named = re.compile(
        rf"(?:[。；;:]|{_COMMA})(?P<label>{labels})(?:支出)?(?:决算(?:数)?)?"
        rf"(?:同比)?(?:{_CHANGE}|{_FLAT})(?:的)?[,]?{_THREE_PUBLIC_REASON}"
    )
    return [m for m in named.finditer(body, start, end)
            if not _PENDING_REASON.search(m["reason"]) and _three_public_reason_period(m["reason"], year)[0]]


def _localized_three_public_conflict(
    section: _Section, detail: str, source: re.Match, year: int | None, *related: re.Match,
) -> RowEvidence:
    reasons = _three_public_named_reasons(section.body, source.end(), year)
    if reasons:
        detail += "已披露的分项说明：" + "；".join(
            f"{m['label']}，原文“{_reason_text(m)}”" for m in reasons
        ) + "。"
    return section.evidence(detail, source, *related, *reasons, passed=False)


def _disclosed_reason_delta(
    reason: re.Match, year: int | None, direction: int, metric: str | None = None,
) -> tuple[Decimal, int] | None:
    # 原文可以同时列出金额和未量化的具体事实。仅在披露了整组原因的金额时才验证金额覆盖。
    text = reason["reason"]
    clauses = re.split(rf"{_COMMA}|[。；;]|(?:同时|此外|以及)", text)
    for clause in clauses:
        if re.search(_MONEY_TOKEN, clause):
            continue
        if metric and _three_public_reason_supports(clause, year, direction, metric):
            return None
        if not metric and _three_public_reason_metrics(clause, year, direction):
            return None
    amounts = [
        _as_movement(match).wan for match in re.finditer(rf"(?P<word>{_DELTA})", text)
        if match["delta_unit"] in _WAN
    ]
    if not amounts:
        return None
    return sum((value for value in amounts if value is not None), Decimal(0)), len(amounts)


def _reception_activity(section: _Section, year: int | None) -> re.Match | None:
    body = section.body
    detail = _THREE_PUBLIC_DETAIL_HEADING.search(body)
    if not detail:
        return None
    subitem = re.search(rf"(?:\d+[、.]|[。；;])公务接待费支出(?:为)?{_MONEY_TOKEN}", body[detail.end():])
    if not subitem:
        return None
    start = detail.end() + subitem.end()
    activity = re.compile(
        r"(?<!外宾)(?<!国外)(?:公务)?接待(?:了|共|为)?(?:批次(?:为)?|共计)?"
        r"(?P<batches>\d+)(?:个)?(?:批次|次|批)"
        r"(?:[,、]?(?:共计|计|共)?\d+(?:人次|人))?"
    ).search(body, start, min(start + 220, len(body)))
    return activity if activity and _scope_has_current_period(body, activity, year) else None


def _reception_transition(
    section: _Section, part: _Movement, reason: re.Match | None, year: int | None,
) -> tuple[str, list[re.Match]] | None:
    if part.wan is None or not part.direction:
        return None
    current = _disclosed_amounts(section, _TOP_AMOUNTS[_RECEPTION], year)
    activity = _reception_activity(section, year)
    if not current or (reason and _three_public_reason_period(reason["reason"], year) != (True, False)):
        return None
    if part.direction > 0 and {_wan(match) for match in current} == {part.wan}:
        if activity and int(activity["batches"]) > 0:
            detail = f"原文“{current[0].group()}”“{activity.group()}”，本年决算金额与同比增加额相同，可核对上年无此项支出"
            return detail, [current[0], activity]
        if reason and _RECEPTION_OCCURRED.search(reason["reason"]):
            detail = (f"原因：{_reason_text(reason)}。原文“{current[0].group()}”，"
                      "本年决算金额与同比增加额相同，可核对上年无此项支出")
            return detail, [current[0]]
    if part.direction < 0 and {_wan(match) for match in current} == {0} and activity and int(activity["batches"]) == 0:
        return f"原文“{current[0].group()}”“{activity.group()}”，本年未发生公务接待", [current[0], activity]
    return None


def _stated_prior_amounts(
    section: _Section, year: int | None,
) -> tuple[dict[str, tuple[Decimal, re.Match]], list[str]]:
    prior_marker = rf"(?:上年(?:度)?|去年|{year - 1}年(?:度)?)" if year is not None else r"(?:上年(?:度)?|去年)"
    labels = {
        "total": _TOP_AMOUNTS["合计"],
        "overseas": _TOP_AMOUNTS["因公出国（境）费"],
        "vehicle": _TOP_AMOUNTS["公务用车购置及运行费"],
        "purchase": _VEHICLE_LABELS["vehicle_purchase"][1],
        "operation": _VEHICLE_LABELS["vehicle_operation"][1],
        "reception": _TOP_AMOUNTS["公务接待费"],
    }
    found: dict[str, list[tuple[Decimal, re.Match]]] = {}
    for field, label in labels.items():
        pattern = re.compile(
            rf"(?<![与比较至]){prior_marker}[^。；;,]{{0,6}}{label}(?:财政拨款)?(?:支出)?(?:决算(?:数)?)?(?:为|是|共计)?{_MONEY}"
        )
        for match in pattern.finditer(section.body):
            clause = _clause_prefix(section.body, match.start())
            if re.search(r"预算|预计|计划|比|较|与", clause + match.group()):
                continue
            found.setdefault(field, []).append((_wan(match), match))
    resolved: dict[str, tuple[Decimal, re.Match]] = {}
    conflicts: list[str] = []
    for field, items in found.items():
        values = sorted({val for val, _ in items})
        if len(values) > 1 and amount_difference_exceeds_policy(values[-1] - values[0]):
            conflicts.append(f"正文对上年{field}列有冲突金额")
            continue
        resolved[field] = items[0]
    return resolved, conflicts


def _extract_three_public_amounts(
    section: _Section | None,
    year: int | None,
    table_values: Mapping[str, tuple[int, Decimal]],
    table_pages: Sequence[int],
    *,
    source_label: str = "",
) -> tuple[ThreePublicAmounts, dict[str, list[re.Match]]]:
    table_map = {
        "total": table_values.get("total_actual"),
        "overseas": table_values.get("overseas"),
        "vehicle": table_values.get("vehicle_purchase_operation"),
        "purchase": table_values.get("vehicle_purchase"),
        "operation": table_values.get("vehicle_operation"),
        "reception": table_values.get("reception"),
    }
    tvals = {k: v[1] for k, v in table_map.items() if v is not None}
    pages: set[int] = {v[0] for v in table_map.values() if v is not None}

    part1_vals: dict[str, list[tuple[Decimal, re.Match]]] = {}
    part2_vals: dict[str, list[tuple[Decimal, re.Match]]] = {}
    absence = None
    if section is not None:
        absence = _three_public_absence(section, year)
        detail_start = re.search(r"\([一二三四五六七八九十]+\)[^。；;]{0,36}决算具体情况(?:说明)?[。:]?", section.body)
        split_pos = detail_start.start() if detail_start else len(section.body)
        part2_pos = detail_start.end() if detail_start else len(section.body)

        top_keys = {
            "total": ("合计", True),
            "overseas": ("因公出国（境）费", False),
            "vehicle": ("公务用车购置及运行费", False),
            "reception": ("公务接待费", False),
        }
        for field, (top_key, is_total) in top_keys.items():
            for m in _disclosed_amounts(section, _TOP_AMOUNTS[top_key], year, total=is_total):
                target = part2_vals if m.start() >= part2_pos else (part1_vals if m.start() < split_pos else None)
                if target is not None:
                    target.setdefault(field, []).append((_wan(m), m))

        for field, key in (("purchase", "vehicle_purchase"), ("operation", "vehicle_operation")):
            label = _VEHICLE_LABELS[key][1]
            # 统一在 section.body 上匹配并按区间划分，确保所有 Match 偏移可直接用于 section.evidence。
            seen_spans: set[tuple[int, int]] = set()
            for m in (
                *_current_matches(
                    rf"{label}(?:支出)?(?:决算(?:数)?)?(?:为|共计|合计为|是|[:：])?{_MONEY}",
                    section.body, year,
                ),
                *_disclosed_amounts(section, label, year),
            ):
                span = (m.start(), m.end())
                if span in seen_spans:
                    continue
                seen_spans.add(span)
                if m.start() >= part2_pos:
                    part2_vals.setdefault(field, []).append((_wan(m), m))
                elif m.start() < split_pos:
                    part1_vals.setdefault(field, []).append((_wan(m), m))

    notes: list[str] = []
    consistent = True

    # 检查表内自身加总自洽性，决定表值是否作为主基准（Decision 2）。
    table_veh_consistent = True
    if all(k in tvals for k in ("purchase", "operation", "vehicle")):
        if amount_difference_exceeds_policy(tvals["purchase"] + tvals["operation"] - tvals["vehicle"], rounding_envelope(2)):
            table_veh_consistent = False
            consistent = False
            notes.append("表内公车购置与运维之和与公车小计不一致")
    table_top_consistent = True
    if all(k in tvals for k in ("overseas", "vehicle", "reception", "total")):
        if amount_difference_exceeds_policy(tvals["overseas"] + tvals["vehicle"] + tvals["reception"] - tvals["total"], rounding_envelope(3)):
            table_top_consistent = False
            consistent = False
            notes.append("表内三项之和与三公经费合计不一致")
    part1_vehicle_vals = sorted({v for v, _ in part1_vals.get("vehicle", ())})
    table_trusted = bool(tvals) and table_veh_consistent and table_top_consistent and (
        "vehicle" not in tvals or not part1_vehicle_vals or (
            len(part1_vehicle_vals) == 1 and not amount_difference_exceeds_policy(tvals["vehicle"] - part1_vehicle_vals[0])
        )
    )

    resolved: dict[str, Decimal | None] = {}
    section_matches: dict[str, list[re.Match]] = {}
    all_fields = ("total", "overseas", "vehicle", "purchase", "operation", "reception")
    for field in all_fields:
        p1_list = part1_vals.get(field, [])
        p2_list = part2_vals.get(field, [])
        p1_vals = sorted({v for v, _ in p1_list})
        p2_vals = sorted({v for v, _ in p2_list})
        combined = sorted({v for v, _ in (*p1_list, *p2_list)})
        if section is not None:
            for _, m in (*p1_list, *p2_list):
                section_matches.setdefault(field, []).append(m)

        if field in tvals:
            tval = tvals[field]
            resolved[field] = tval
            if table_trusted and field == "vehicle" and len(p1_vals) == 1 and p2_vals and any(
                amount_difference_exceeds_policy(tval - pv) for pv in p2_vals
            ):
                notes.append(f"正文（二）公车小计 {p2_vals[0]:f} 万元与表内及（一）小计 {tval:f} 万元不一致")
            elif combined and any(amount_difference_exceeds_policy(tval - nv) for nv in combined):
                consistent = False
                notes.append(f"{field} 表内金额（{tval:f}）与正文金额不一致")
            continue

        if combined:
            if len(combined) > 1 and amount_difference_exceeds_policy(combined[-1] - combined[0]):
                consistent = False
                notes.append(f"{field} 正文金额不一致")
                resolved[field] = None
            else:
                resolved[field] = combined[-1]
        else:
            resolved[field] = None

    # Decision 1：正文无三公支出或公车决算为 0 时补零，单缺项时按小计推算。
    has_any_nonzero = any(val is not None and val != 0 for val in resolved.values())
    if absence is not None and not has_any_nonzero:
        for field in all_fields:
            if resolved[field] is None:
                resolved[field] = Decimal(0)
    elif resolved["vehicle"] == Decimal(0) and not any(
        resolved[f] is not None and resolved[f] != 0 for f in ("purchase", "operation")
    ):
        for f in ("purchase", "operation"):
            if resolved[f] is None:
                resolved[f] = Decimal(0)

    if resolved["vehicle"] is not None:
        if resolved["purchase"] is None and resolved["operation"] is not None:
            inferred = resolved["vehicle"] - resolved["operation"]
            if inferred >= 0:
                resolved["purchase"] = inferred
                notes.append("购置费按小计推算")
            elif not amount_difference_exceeds_policy(inferred):
                resolved["purchase"] = Decimal(0)
                notes.append("购置费按小计推算")
            else:
                consistent = False
                notes.append("运行维护费大于公车小计")
        elif resolved["operation"] is None and resolved["purchase"] is not None:
            inferred = resolved["vehicle"] - resolved["purchase"]
            if inferred >= 0:
                resolved["operation"] = inferred
                notes.append("运行维护费按小计推算")
            elif not amount_difference_exceeds_policy(inferred):
                resolved["operation"] = Decimal(0)
                notes.append("运行维护费按小计推算")
            else:
                consistent = False
                notes.append("购置费大于公车小计")

    if resolved["purchase"] is not None and resolved["operation"] is not None and resolved["vehicle"] is not None:
        if amount_difference_exceeds_policy(
            resolved["purchase"] + resolved["operation"] - resolved["vehicle"], rounding_envelope(2),
        ):
            consistent = False
            notes.append("公车购置与运行维护费之和与小计不一致")
    if all(resolved[k] is not None for k in ("overseas", "vehicle", "reception", "total")):
        if amount_difference_exceeds_policy(
            (resolved["overseas"] or Decimal(0))
            + (resolved["vehicle"] or Decimal(0))
            + (resolved["reception"] or Decimal(0))
            - (resolved["total"] or Decimal(0)),
            rounding_envelope(3),
        ):
            consistent = False
            notes.append("三公经费分项之和与合计不一致")

    if not pages:
        pages.update(table_pages)
        if section is not None:
            for field_matches in section_matches.values():
                for m in field_matches:
                    pages.update(section.evidence("", m).pages)
            if absence is not None:
                pages.update(section.evidence("", absence).pages)

    return (
        ThreePublicAmounts(
            overseas=resolved["overseas"],
            vehicle=resolved["vehicle"],
            purchase=resolved["purchase"],
            operation=resolved["operation"],
            reception=resolved["reception"],
            total=resolved["total"],
            pages=tuple(sorted(pages)),
            source_label=source_label,
            consistent=consistent,
            note="；".join(dict.fromkeys(notes)),
        ),
        section_matches,
    )


def collect_three_public_baseline(
    doc: pymupdf.Document,
    page_texts: Sequence[str],
    table_hits: Mapping[str, Sequence[int]],
    *,
    year: int | None,
    table_key: Callable[[str], str | None],
    any_table_key: Callable[[str], str | None],
    source_label: str = "",
) -> ThreePublicAmounts:
    """提取指定年度决算 PDF 的三公经费及公车分项金额基数（表文互补）。"""
    grids_by_page: dict[int, list[_Grid]] = {}

    def page_grids(number: int) -> list[_Grid]:
        if number not in grids_by_page:
            grids_by_page[number] = _page_grids(doc[number - 1])
        return grids_by_page[number]

    table_grids = _table_body_grids(doc, table_hits, page_grids, table_key, any_table_key)
    vehicle_pages = sorted(table_grids["fin_t7"])
    table_values = _three_public_table_amounts(
        page_texts, vehicle_pages, lambda number: table_grids["fin_t7"][number], allow_split_unit=True,
    )
    sections = _sections(
        page_texts,
        r"(?:(?:一般公共预算)?财政拨款)?[“”\"']?三公[“”\"']?经费(?:财政拨款)?(?:支出)?决算情况说明",
        include_subsections=True,
    )
    section = sections[0] if len(sections) == 1 else None
    amounts, _ = _extract_three_public_amounts(
        section, year, table_values, vehicle_pages, source_label=source_label,
    )
    return amounts


def _fmt_delta_wan(delta: Decimal) -> str:
    if delta > 0:
        return f"增加 {delta:f} 万元"
    if delta < 0:
        return f"减少 {abs(delta):f} 万元"
    return "持平"


@dataclass(frozen=True)
class _VehicleCheckResult:
    passed: bool
    detail: str
    matches: tuple[re.Match, ...]
    issues: tuple[str, ...]
    net_wan: Decimal | None
    anchor: re.Match | None


def _vehicle_component_check(
    section: _Section,
    year: int | None,
    vehicle_part: _Movement | None,
    parts: Mapping[str, _Movement],
    reasons: Mapping[str, re.Match],
    total_reason: re.Match | None,
    current: ThreePublicAmounts | None,
    current_matches: Mapping[str, list[re.Match]],
    prior: ThreePublicAmounts | None,
    prior_gap: str,
    prior_source_label: str,
    prior_text: Mapping[str, tuple[Decimal, re.Match]],
    prior_text_conflicts: Sequence[str],
    comparable_ok: bool,
    comparability_note: str,
) -> _VehicleCheckResult | None:
    cur_p = current.purchase if current else None
    cur_o = current.operation if current else None
    prior_usable = bool(prior and prior.consistent)
    has_any_amount = (
        cur_p is not None or cur_o is not None
        or "purchase" in prior_text or "operation" in prior_text
        or (prior is not None and (prior.purchase is not None or prior.operation is not None))
    )
    if not has_any_amount:
        return None

    sub_parts = [parts[k] for k in (_PURCHASE, _OPERATION) if k in parts]
    has_vehicle_narrative_movement = (vehicle_part is not None) or bool(sub_parts)

    # 计算声明的公车同比变动和方向。
    if vehicle_part is not None:
        v_display = vehicle_part.display
        delta_v_stated = vehicle_part.wan
        v_dir = vehicle_part.direction
    elif sub_parts:
        delta_v_stated = (
            sum((p.wan for p in sub_parts if p.wan is not None), Decimal(0))
            if all(p.wan is not None for p in sub_parts) else None
        )
        v_dir = (1 if delta_v_stated > 0 else (-1 if delta_v_stated < 0 else 0)) if delta_v_stated is not None else 0
        v_display = _fmt_delta_wan(delta_v_stated) if delta_v_stated is not None else "变动"
    else:
        delta_v_stated = Decimal(0)
        v_dir = 0
        v_display = "持平"

    issues: list[str] = list(prior_text_conflicts)
    used_matches: list[re.Match] = []
    for key in ("purchase", "operation"):
        used_matches.extend(current_matches.get(key, ()))
        if key in prior_text:
            used_matches.append(prior_text[key][1])

    veh_reason = reasons.get(_VEHICLE)
    if veh_reason is not None and vehicle_part is not None and vehicle_part.direction:
        stated_direction = veh_reason.groupdict().get("reason_direction")
        if stated_direction and stated_direction != "同比变动" and (
            (stated_direction in _UP) != (vehicle_part.direction > 0)
        ):
            issues.append(
                f"{_VEHICLE}原因句写的是“{stated_direction}”，与所列变动方向不一致（原文“{_reason_text(veh_reason)}”）"
            )

    if current and not current.consistent:
        issues.append(f"本年公车分项数据存在矛盾（{current.note}）")

    effective_prior_gap = (
        f"上年原件公车分项数据不一致（{prior.note}）" if prior and not prior.consistent else prior_gap
    )
    for key, label, pdf_val in (
        ("purchase", _PURCHASE, prior.purchase if prior_usable else None),
        ("operation", _OPERATION, prior.operation if prior_usable else None),
        ("vehicle", _VEHICLE, prior.vehicle if prior_usable else None),
    ):
        if key in prior_text and pdf_val is not None:
            tv, _ = prior_text[key]
            if amount_difference_exceeds_policy(tv - pdf_val, rounding_envelope(2)):
                issues.append(
                    f"正文所列上年{label}（{tv:f} 万元）与上年原件（{pdf_val:f} 万元）相差 {abs(tv - pdf_val):f} 万元"
                )

    prev_p = prior_text["purchase"][0] if "purchase" in prior_text else (prior.purchase if prior_usable else None)
    prev_o = prior_text["operation"][0] if "operation" in prior_text else (prior.operation if prior_usable else None)
    using_prior_pdf = ("purchase" not in prior_text or "operation" not in prior_text) and prior_usable

    # 若本年购置和运维均为 0 且声明公车同比持平，则上年两项必然均为 0。
    if (prev_p is None or prev_o is None) and cur_p == Decimal(0) and cur_o == Decimal(0) and delta_v_stated == Decimal(0):
        prev_p = Decimal(0) if prev_p is None else prev_p
        prev_o = Decimal(0) if prev_o is None else prev_o
        using_prior_pdf = False

    if using_prior_pdf and not comparable_ok:
        issues.append(comparability_note or "本年原件载明机构调整/口径差异，跨年分项仅供参考")

    can_split = None not in (cur_p, cur_o, prev_p, prev_o)
    anchor = vehicle_part.match if vehicle_part is not None else (sub_parts[0].match if sub_parts else (used_matches[0] if used_matches else None))

    if not has_vehicle_narrative_movement:
        # 总额持平时，只有在分项存在实际非零变动或自身不一致时才进入分项核对。
        if not can_split:
            return None
        dp = (cur_p or Decimal(0)) - (prev_p or Decimal(0))
        do = (cur_o or Decimal(0)) - (prev_o or Decimal(0))
        if abs(dp) <= Decimal("0.005") and abs(do) <= Decimal("0.005") and not issues:
            return None

    candidate_matches = [
        m for m in (reasons.get(_VEHICLE), reasons.get(_PURCHASE), reasons.get(_OPERATION), total_reason)
        if m is not None
    ]

    def covers(metric: str, d: int) -> re.Match | None:
        if not d:
            return None
        for cand in candidate_matches:
            txt = cand["reason"]
            if _PENDING_REASON.search(txt):
                continue
            if metric not in _three_public_reason_metrics(txt, year, d):
                continue
            stated = _disclosed_reason_delta(cand, year, d, metric)
            target_delta = None
            if can_split:
                assert cur_p is not None and cur_o is not None and prev_p is not None and prev_o is not None
                target_delta = (cur_p - prev_p) if metric == _PURCHASE else (cur_o - prev_o)
            elif delta_v_stated is not None:
                target_delta = delta_v_stated
            if stated and target_delta is not None and amount_difference_exceeds_policy(
                target_delta - stated[0], rounding_envelope(stated[1]),
            ):
                continue
            return cand
        return None

    bound_note = ""
    if delta_v_stated is not None and delta_v_stated > 0 and cur_p is not None and delta_v_stated > cur_p:
        excess = delta_v_stated - cur_p
        if amount_difference_exceeds_policy(excess, rounding_envelope(2)):
            bound_note = f"本年购置费 {cur_p:f} 万元，公车增支 {delta_v_stated:f} 万元，至少 {excess:f} 万元增支超出本年购置额"

    if can_split:
        assert cur_p is not None and cur_o is not None and prev_p is not None and prev_o is not None
        dp = cur_p - prev_p
        do = cur_o - prev_o
        dv_act = dp + do
        prev_v_act = prev_p + prev_o
        cur_v_act = cur_p + cur_o
        net_wan = delta_v_stated if delta_v_stated is not None else dv_act

        if delta_v_stated is not None and amount_difference_exceeds_policy(dv_act - delta_v_stated, rounding_envelope(4)):
            verb = "降至" if cur_v_act < prev_v_act else "增至"
            issues.append(
                f"按两年决算表，公车由 {prev_v_act:f} {verb} {cur_v_act:f} 万元，实际{_fmt_delta_wan(dv_act)}，"
                f"与正文所列{_fmt_delta_wan(delta_v_stated)}相差 {abs(dv_act - delta_v_stated):f} 万元"
            )
        if _PURCHASE in parts and parts[_PURCHASE].wan is not None:
            if amount_difference_exceeds_policy(dp - parts[_PURCHASE].wan, rounding_envelope(2)):
                issues.append(f"购置费跨年变动（{_fmt_delta_wan(dp)}）与正文所列变动（{parts[_PURCHASE].display}）不一致")
        if _OPERATION in parts and parts[_OPERATION].wan is not None:
            if amount_difference_exceeds_policy(do - parts[_OPERATION].wan, rounding_envelope(2)):
                issues.append(f"运行维护费跨年变动（{_fmt_delta_wan(do)}）与正文所列变动（{parts[_OPERATION].display}）不一致")

        p_nonzero = abs(dp) > Decimal("0.005")
        o_nonzero = abs(do) > Decimal("0.005")
        if not p_nonzero and not o_nonzero and not issues:
            return _VehicleCheckResult(
                True,
                f"{_VEHICLE}同比{v_display}。购置费 {prev_p:f}→{cur_p:f} 万元、运行维护费 {prev_o:f}→{cur_o:f} 万元，两项均无变动",
                tuple(used_matches),
                tuple(issues),
                net_wan,
                anchor,
            )

        p_dir = (1 if dp > 0 else -1) if p_nonzero else 0
        o_dir = (1 if do > 0 else -1) if o_nonzero else 0
        p_reason = covers(_PURCHASE, p_dir)
        o_reason = covers(_OPERATION, o_dir)
        if p_reason is not None:
            used_matches.append(p_reason)
        if o_reason is not None:
            used_matches.append(o_reason)

        fallback_raw = reasons.get(_VEHICLE) or total_reason
        if not p_nonzero:
            p_clause = "购置费同比无变动"
        elif p_reason is not None:
            prefix = "本年未购置已有依据，" if cur_p == 0 and dp < 0 else ""
            p_clause = f"{prefix}购置费变动原因：{_reason_text(p_reason)}"
        else:
            raw_p = reasons.get(_PURCHASE) or fallback_raw
            quote = f"（原文“{_reason_text(raw_p)}”）" if raw_p else ""
            p_clause = f"购置费{_fmt_delta_wan(dp)}{quote}，购置费仍缺少具体同比原因"

        if not o_nonzero:
            o_clause = "运行维护费同比无变动"
        elif o_reason is not None:
            o_clause = f"运行维护费变动原因：{_reason_text(o_reason)}"
        else:
            raw_o = reasons.get(_OPERATION) or fallback_raw
            quote = f"（原文“{_reason_text(raw_o)}”）" if raw_o else ""
            o_clause = f"运行维护费{_fmt_delta_wan(do)}{quote}，运行维护费仍缺少具体同比原因"

        passed = (not issues) and (not p_nonzero or p_reason is not None) and (not o_nonzero or o_reason is not None)
        src_note = f"（{prior_source_label}）" if (using_prior_pdf and prior_source_label) else ""
        bound_prefix = f"{bound_note}。" if (bound_note and not passed and o_nonzero and o_reason is None) else ""
        detail = (
            f"{_VEHICLE}同比{v_display}。"
            f"其中购置费 {prev_p:f}→{cur_p:f} 万元（{_fmt_delta_wan(dp)}），"
            f"运行维护费 {prev_o:f}→{cur_o:f} 万元（{_fmt_delta_wan(do)}）{src_note}。"
            f"{bound_prefix}{p_clause}；{o_clause}"
        )
        return _VehicleCheckResult(passed, detail, tuple(used_matches), tuple(issues), net_wan, anchor)

    # 无法拆分为上年购置与运维两项的分支
    if v_dir == 0 and not issues:
        return None
    p_reason = covers(_PURCHASE, v_dir)
    o_reason = covers(_OPERATION, v_dir)
    if p_reason is not None:
        used_matches.append(p_reason)
    if o_reason is not None:
        used_matches.append(o_reason)

    cur_parts = []
    if cur_p is not None:
        cur_parts.append(f"本年购置费 {cur_p:f} 万元")
    if cur_o is not None:
        cur_parts.append(f"运行维护费 {cur_o:f} 万元")
    cur_desc = "、".join(cur_parts)

    if p_reason is not None and o_reason is not None and not issues:
        return _VehicleCheckResult(
            True,
            f"{_VEHICLE}同比{v_display}" + (f"（{cur_desc}）" if cur_desc else "")
            + f"。购置与运行维护均已有具体原因：{_reason_text(p_reason)}"
            + (f"；{_reason_text(o_reason)}" if o_reason is not p_reason else ""),
            tuple(used_matches),
            tuple(issues),
            delta_v_stated,
            anchor,
        )

    # 仅购置原因时，只有本年运维为 0 且公车增支刚好等于本年购置费才唯一确定上年两项均为 0。
    if (
        p_reason is not None and o_reason is None and not issues
        and cur_o == Decimal(0) and cur_p is not None and delta_v_stated is not None
        and not amount_difference_exceeds_policy(delta_v_stated - cur_p, rounding_envelope(2))
    ):
        return _VehicleCheckResult(
            True,
            f"{_VEHICLE}同比{v_display}（本年购置费 {cur_p:f} 万元、运行维护费 0 万元），"
            f"购置变动覆盖全部公车增量，原因：{_reason_text(p_reason)}",
            tuple(used_matches),
            tuple(issues),
            delta_v_stated,
            anchor,
        )

    # 仅运维原因时，本年购置为 0（且未另有上年购置额）可正常通过，否则须核实购置。
    if (
        o_reason is not None and p_reason is None and not issues
        and cur_p == Decimal(0) and (prev_p is None or prev_p == Decimal(0))
    ):
        return _VehicleCheckResult(
            True,
            f"{_VEHICLE}同比{v_display}，原因：{_reason_text(o_reason)}",
            tuple(used_matches),
            tuple(issues),
            delta_v_stated,
            anchor,
        )

    gap_desc = effective_prior_gap or ("上年原件不可比" if not comparable_ok else "未提供上年决算原件")
    fallback_raw = reasons.get(_VEHICLE) or reasons.get(_PURCHASE) or reasons.get(_OPERATION) or total_reason
    raw_quote = f"原文“{_reason_text(fallback_raw)}”。" if fallback_raw else ""

    if p_reason is not None and o_reason is None:
        no_buy_tag = "本年未购置已有依据，" if cur_p == 0 and v_dir < 0 else ""
        msg = (
            f"{_VEHICLE}同比{v_display}，{raw_quote}{no_buy_tag}"
            + (f"{cur_desc}；" if cur_desc else "")
            + (f"{bound_note}；" if bound_note else "")
            + f"购置原因已有依据（{_reason_text(p_reason)}），"
            + f"仍缺上年公务用车购置费、运行维护费决算数（{gap_desc}），"
            + "无法确认运行维护费是否变动；运行维护费仍缺少具体同比原因"
        )
        return _VehicleCheckResult(False, msg, tuple(used_matches), tuple(issues), delta_v_stated, anchor)

    if o_reason is not None and p_reason is None:
        show_bound = bound_note if (cur_p is None or cur_p > 0) else ""
        msg = (
            f"{_VEHICLE}同比{v_display}，{raw_quote}"
            + (f"{cur_desc}；" if cur_desc else "")
            + (f"{show_bound}；" if show_bound else "")
            + f"运行维护原因已有依据（{_reason_text(o_reason)}），"
            + f"仍缺上年公务用车购置费、运行维护费决算数（{gap_desc}），"
            + "无法确认公务用车购置费是否变动；公务用车购置费仍缺少具体同比原因"
        )
        return _VehicleCheckResult(False, msg, tuple(used_matches), tuple(issues), delta_v_stated, anchor)

    msg = (
        f"{_VEHICLE}同比{v_display}，{raw_quote}"
        + (f"{cur_desc}；" if cur_desc else "")
        + (f"{bound_note}；" if bound_note else "")
        + f"仍缺上年公务用车购置费、运行维护费决算数（{gap_desc}），"
        + "无法确认购置、运行维护费是否变动，且原文未说明导致变动的具体业务变化"
    )
    return _VehicleCheckResult(False, msg, tuple(used_matches), tuple(issues), delta_v_stated, anchor)


def _three_public_part_explanation(
    name: str, part: _Movement, reason: re.Match | None, year: int | None, *,
    reception_transition: str | None = None,
) -> tuple[bool, str]:
    lead = f"{name}同比{part.display}"
    if not reason:
        if reception_transition:
            return True, f"{lead}，{reception_transition}"
        return False, f"{lead}，缺少{name}的同比变动原因"
    quote = f"原文“{_reason_text(reason)}”"
    stated_direction = reason.groupdict().get("reason_direction")
    if stated_direction and stated_direction != "同比变动" and (
        (stated_direction in _UP) != (part.direction > 0)
    ):
        return False, f"{lead}，原因句写的是“{stated_direction}”，与所列变动方向不一致（{quote}）"
    if _PENDING_REASON.search(reason["reason"]):
        return False, f"{lead}，{quote}，原文明示原因尚待核实或补充"
    if not _three_public_reason_supports(reason["reason"], year, part.direction, name):
        if reception_transition:
            return True, f"{lead}，{reception_transition}"
        return False, f"{lead}，{quote}，原文未说明导致该分项变动的具体业务变化"
    stated = _disclosed_reason_delta(reason, year, part.direction, name)
    if stated and part.wan is not None and amount_difference_exceeds_policy(
        part.wan - stated[0], rounding_envelope(stated[1]),
    ):
        return False, f"{lead}，{quote}，已说明的金额与分项变动相差 {abs(part.wan - stated[0]):f} 万元"
    return True, f"{lead}，原因：{_reason_text(reason)}"


def _comparison_evidence(
    section: _Section,
    year: int | None,
    *,
    current: ThreePublicAmounts | None = None,
    current_matches: Mapping[str, list[re.Match]] | None = None,
    prior: ThreePublicAmounts | None = None,
    prior_gap: str = "",
    prior_source_label: str = "",
    current_org_name: str = "",
    prior_org_name: str = "",
    full_page_texts: Sequence[str] = (),
) -> RowEvidence:
    body = section.body
    label = rf"{_TOP_AMOUNTS['合计']}决算(?:数)?"
    movements = _metric_movements(body, label, year)
    current_matches = current_matches or {}
    if len(movements) == 1:
        movement = movements[0]
        opposite = _rate_direction_conflict(movement, _movement_rates(body, movement))
        if opposite:
            return section.evidence("正文所列三公经费同比金额和幅度的变动方向不一致。",
                                    movement.match, *opposite, passed=False)
        total_reason = _direct_reason(
            body, movement, label, usable_only=False, reason_pattern=_THREE_PUBLIC_REASON,
        )
        reason_gap = None
        if total_reason:
            # 说明明确指出还有未解释的同比变动时，前句的“主要原因”不能覆盖它。
            reason_gap = re.compile(
                r"[。；;](?:其余|剩余|其他|另有|还有|余下)[^。；;]{0,40}(?:变动|增支|减支|增减|差额|增加|减少)"
                r"[^。；;]{1,50}"
            ).match(body, total_reason.end())
            if reason_gap and not _PENDING_REASON.search(reason_gap.group()):
                reason_gap = None
        parts, reasons, conflicts, ambiguous = _three_public_reasons(body, movement, year)
        if ambiguous:
            quotes = "；".join(f"“{match.group().lstrip('。；;,:')}”" for match in ambiguous)
            return _localized_three_public_conflict(
                section, f"三公经费决算同比{movement.display}。分项变动表述有歧义，原文{quotes}，待核对。",
                movement.match, year, *ambiguous,
            )
        if conflicts:
            return section.evidence("正文对" + "、".join(conflicts) + "列有互相矛盾的同比变动，待核对。",
                                    movement.match, *(match for matches in conflicts.values() for match in matches),
                                    passed=False)
        if reason_gap:
            return section.evidence("原文另有未解释的同比变动，缺少余下变动的原因。",
                                    movement.match, reason_gap, passed=False)

        issues: list[str] = []
        prior_text, prior_text_conflicts = _stated_prior_amounts(section, year)
        prior_usable = bool(prior and prior.consistent)

        # 可比性门槛：机构更名兼有合并划转说明，或总额实际同比与正文总额同比不一致时，上年原件不可用于判“是”。
        comparable_ok = True
        comparability_note = ""
        merge_word = any(
            re.search(r"(?<![未不无非没])(?:合并|撤并|并入|划入|划转|整合组建)", _compact(p))
            for p in (full_page_texts or (body,))
        )
        if (
            prior_org_name and current_org_name
            and _compact(prior_org_name) != _compact(current_org_name)
            and merge_word
        ):
            comparable_ok = False
            comparability_note = "本年原件载明机构调整/口径差异，跨年分项仅供参考"
        if (
            movement.wan is not None and current and current.total is not None
            and prior_usable and prior is not None and prior.total is not None
        ):
            actual_total_delta = current.total - prior.total
            if amount_difference_exceeds_policy(actual_total_delta - movement.wan, rounding_envelope(3)):
                comparable_ok = False
                suffix = (
                    "本年原件载明机构调整/口径差异，跨年分项仅供参考"
                    if merge_word else "跨年总额与正文同比口径不一致，待核对"
                )
                comparability_note = (
                    f"按两年三公经费总额（{prior.total:f}→{current.total:f} 万元）实际{_fmt_delta_wan(actual_total_delta)}，"
                    f"与正文所列同比{movement.display}相差 {abs(actual_total_delta - movement.wan):f} 万元；{suffix}"
                )
                issues.append(comparability_note)

        vehicle = _VEHICLE
        subvehicle = {name for name, _ in _VEHICLE_LABELS.values()}
        roots = {
            name: parts[name].wan for name in _TOP_AMOUNTS
            if name != "合计" and name in parts
        }
        if vehicle not in roots and subvehicle <= parts.keys() and all(parts[name].wan is not None for name in subvehicle):
            roots[vehicle] = sum((parts[name].wan or Decimal(0) for name in subvehicle), Decimal(0))

        # 正文未写的顶层分项，若两年原件或上年正文可确定，补入 roots 参与总额对账。
        if current and prior_usable and prior is not None:
            for top_name, attr in ((_OVERSEAS, "overseas"), (vehicle, "vehicle"), (_RECEPTION, "reception")):
                if top_name not in roots:
                    cur_val = getattr(current, attr)
                    prev_val = getattr(prior, attr)
                    if cur_val is not None and prev_val is not None:
                        roots[top_name] = cur_val - prev_val

        total_amount = movement.wan
        if len(roots) == len(_TOP_AMOUNTS) - 1 and total_amount is not None and None not in roots.values():
            net = sum((value for value in roots.values() if value is not None), Decimal(0))
            gap = abs(total_amount - net)
            if amount_difference_exceeds_policy(gap, rounding_envelope(len(roots))):
                net_desc = f"净{'增加' if net > 0 else '减少'} {abs(net):f} 万元" if net else "净变动为 0 万元"
                issues.append(
                    f"正文所列三公经费同比总额与三个分项的净变动相差 {gap:f} 万元（分项{net_desc}），待核对分项和总额口径"
                )

        vehicle_part = parts.get(vehicle)
        vehicle_comp = _vehicle_component_check(
            section, year, vehicle_part, parts, reasons, total_reason,
            current, current_matches, prior, prior_gap, prior_source_label,
            prior_text, prior_text_conflicts, comparable_ok, comparability_note,
        )

        # 总额句后的原因如果只覆盖已知项且无矛盾与公车拆分缺口，才直接沿用总额原因。
        total_reason_shortfall = ""
        total_metrics = (
            _three_public_reason_metrics(total_reason["reason"], year, movement.direction)
            if (total_reason and movement.direction) else set()
        )
        vehicle_handled_by_comp = vehicle_comp is not None
        if (
            not issues
            and (not vehicle_handled_by_comp or vehicle_comp.passed)
            and total_reason and total_metrics and all(
                not part.direction or name in total_metrics
                or (name == vehicle and (vehicle_comp.passed if vehicle_comp is not None else bool(total_metrics & subvehicle)))
                for name, part in parts.items()
            )
        ):
            stated = _disclosed_reason_delta(total_reason, year, movement.direction)
            if not stated and roots and all(value is not None for value in roots.values()) and any(roots.values()):
                stated = sum((value for value in roots.values() if value is not None), Decimal(0)), len(roots)
            if total_amount is not None and stated:
                explained, terms = stated
                gap = abs(total_amount - explained)
                if amount_difference_exceeds_policy(gap, rounding_envelope(terms)):
                    total_reason_shortfall = (
                        f"所列原因只解释了部分变动，剩余 {gap:f} 万元变动缺少对应原因"
                        if explained * total_amount > 0 and abs(explained) < abs(total_amount) else
                        f"已说明的原因金额与总额变动相差 {gap:f} 万元，待核对"
                    )
            if not total_reason_shortfall:
                if vehicle_comp is not None and vehicle_comp.passed:
                    return section.evidence(
                        f"三公经费决算同比{movement.display}。{vehicle_comp.detail}。",
                        movement.match, total_reason, *vehicle_comp.matches,
                    )
                return section.evidence(f"三公经费决算同比{movement.display}。原因：{_reason_text(total_reason)}。",
                                        movement.match, total_reason)

        # 总额与分项均未报变动时，仍须确保公车及顶层分项没有隐含实绩变化。
        if not movement.direction and not any(part.direction for part in parts.values()) and vehicle_comp is None and not issues:
            return section.evidence(
                f"正文明确三公经费决算同比持平，无增减原因需要说明。原文“{movement.match.group()}”。",
                movement.match,
            )

        synthetic_vehicle = False
        if vehicle_comp is not None:
            # 公车分项核对已整合公车小计和购置/运维子项；外层按单一公车项展示并校验净额。
            for name in subvehicle:
                parts.pop(name, None)
                reasons.pop(name, None)
            if vehicle not in parts:
                synthetic_vehicle = True
        elif vehicle in parts:
            children = {name: parts[name].wan for name in subvehicle if name in parts}
            child_changes = sum((amount for amount in children.values() if amount is not None), Decimal(0))
            parent_change = parts[vehicle].wan
            children_cover = (
                bool(children) and parent_change is not None and None not in children.values()
                and not amount_difference_exceeds_policy(parent_change - child_changes, rounding_envelope(len(children)))
            )
            parent_passed = _three_public_part_explanation(vehicle, parts[vehicle], reasons.get(vehicle), year)[0]
            if children_cover and (not parent_passed or not parts[vehicle].direction):
                del parts[vehicle]
            else:
                if any(parts[name].direction and parts[name].direction != parts[vehicle].direction for name in children):
                    if not children_cover:
                        return section.evidence(
                            f"三公经费决算同比{movement.display}，公车购置和运行维护费存在不同方向的变动，"
                            "所列明细净额无法与公车小计核对。",
                            movement.match, parts[vehicle].match, *(parts[name].match for name in children), passed=False,
                        )
                    del parts[vehicle]
                else:
                    for name in children:
                        parts.pop(name)
                        reasons.pop(name, None)

        changed_items: list[tuple[str, _Movement | None, int]] = [
            (name, part, part.match.start())
            for name, part in parts.items()
            if part.direction or (name == vehicle and vehicle_comp is not None)
        ]
        if synthetic_vehicle and vehicle_comp is not None:
            anchor_pos = vehicle_comp.anchor.start() if vehicle_comp.anchor is not None else movement.match.end()
            changed_items.append((vehicle, None, anchor_pos))
        changed_items.sort(key=lambda item: item[2])
        changed = {name: part for name, part, _ in changed_items if part is not None}

        reception_transition = None
        if reception := changed.get(_RECEPTION):
            reception_transition = _reception_transition(section, reception, reasons.get(_RECEPTION), year)
        explanations = {name: _three_public_part_explanation(
                            name, part, reasons.get(name), year,
                            reception_transition=reception_transition[0]
                            if name == _RECEPTION and reception_transition else None,
                        )
                        for name, part in changed.items()}
        ordered_explanations = dict(explanations)
        reason_sources = [reasons[name] for name in changed if name in reasons]
        if total_reason_shortfall and total_reason and len(changed_items) == 1:
            name = changed_items[0][0]
            part = changed.get(name)
            if part is not None and name not in reasons and not (name == vehicle and vehicle_comp is not None):
                supported, detail = _three_public_part_explanation(name, part, total_reason, year)
                if supported:
                    explanations[name] = True, detail
                    ordered_explanations[name] = True, detail
                    reason_sources.append(total_reason)
        if vehicle_comp is not None and any(name == vehicle for name, _, _ in changed_items):
            explanations[vehicle] = vehicle_comp.passed, vehicle_comp.detail
            ordered_explanations = {
                name: (vehicle_comp.passed, vehicle_comp.detail) if name == vehicle else explanations[name]
                for name, _, _ in changed_items
            }
            reason_sources.extend(vehicle_comp.matches)
            issues.extend(vehicle_comp.issues)
        if reception_transition and _RECEPTION in explanations and explanations[_RECEPTION][0]:
            reason_sources.extend(reception_transition[1])
        missing = {name for name, (passed, _) in ordered_explanations.items() if not passed}
        amounts = [
            vehicle_comp.net_wan if (name == vehicle and vehicle_comp is not None) else (part.wan if part is not None else None)
            for name, part, _ in changed_items
        ]
        part_matches = [
            *(part.match for part in changed.values()),
            *([vehicle_comp.anchor] if synthetic_vehicle and vehicle_comp and vehicle_comp.anchor else []),
        ]
        net = sum((amount for amount in amounts if amount is not None), Decimal(0))

        # 汇总保留已证实原因，同时列明任何数值矛盾或分项原因缺口。
        if not issues and changed_items and not missing and total_amount is not None and None not in amounts:
            gap = total_amount - net
            if amount_difference_exceeds_policy(gap, rounding_envelope(len(amounts))):
                net_text = f"净{'增加' if net > 0 else '减少'} {abs(net):f} 万元" if net else "合计无净变动"
                same_direction = all(
                    (part.direction == movement.direction if part is not None else (
                        vehicle_comp is not None and vehicle_comp.net_wan is not None
                        and (vehicle_comp.net_wan > 0) == (movement.direction > 0)
                    ))
                    for _, part, _ in changed_items
                )
                detail = (
                    f"已解释分项{net_text}，剩余 {abs(gap):f} 万元变动缺少对应原因。"
                    if same_direction and abs(net) < abs(total_amount) else
                    f"已解释分项{net_text}，与总额变动相差 {abs(gap):f} 万元，待核对分项和总额口径。"
                )
                quoted = "；".join(explanation for _, explanation in ordered_explanations.values())
                return section.evidence(f"三公经费决算同比{movement.display}。{detail}{quoted}。", movement.match,
                                        *part_matches, *reason_sources, passed=False)
            detail = "；".join(explanation for _, explanation in ordered_explanations.values())
            return section.evidence(f"三公经费决算同比{movement.display}。{detail}。", movement.match,
                                    *part_matches, *reason_sources)

        issue_prefix = "；".join(dict.fromkeys(issues)) + "。" if issues else ""
        if ordered_explanations:
            part_text = "；".join(explanation for _, explanation in ordered_explanations.values()) + "。"
            if total_reason_shortfall and total_reason:
                part_text += f"{total_reason_shortfall}。总额原因原文“{_reason_text(total_reason)}”。"
            detail = issue_prefix + part_text
        elif total_reason_shortfall and total_reason:
            detail = f"{issue_prefix}{total_reason_shortfall}。原文“{_reason_text(total_reason)}”。"
        elif total_reason and movement.direction:
            detail = _missing_reason(total_reason).replace("原文明示原因", "原文明示总额变动原因")
            detail = f"{issue_prefix}原文“{_reason_text(total_reason)}”。{detail}"
        else:
            detail = (
                issue_prefix.rstrip("。") + "。"
                if (issue_prefix and not movement.direction)
                else issue_prefix + "缺少总额或实际变动分项的同比原因。"
            )
        lead_sep = "。" if issue_prefix else "，"
        return section.evidence(
            f"三公经费决算同比{movement.display}{lead_sep}{detail}", movement.match,
            *part_matches,
            *reason_sources,
            *([total_reason] if total_reason else []),
            passed=False,
        )

    if movements:
        return section.evidence("正文有多处三公经费总额的同比说明，待核对比较口径及原因。",
                                *(movement.match for movement in movements), passed=False)
    budget_rel = re.search(r"决算(?:数)?(?:与|比|较|大于|小于|低于|高于|等于|持平)(?:本年|年初|全年)?预算(?:数)?", body)
    # 新设单位或明示无上年决算基期时，优先在 E21 列出新设事实、本年金额及需人工核对的适用口径。
    prior_lbl = rf"(?:{year - 1}年(?:度)?|上年(?:度)?)" if year is not None else r"(?:上年(?:度)?)"
    no_base_pat = (
        rf"(?:无|没有){prior_lbl}[^。；;]{{0,6}}(?:支出)?决算(?:数|数据)?"
        rf"|新(?:开|设|成立|组建|建)(?:的)?(?:学校|单位)"
        + (rf"|{year}年\d{{1,2}}月(?:新开|开办|成立|组建|设立)" if year is not None else "")
    )
    no_base_matches = [
        m for m in re.finditer(no_base_pat, body)
        if _uses_current_period(body, m, year)
    ]
    if no_base_matches:
        anchor = no_base_matches[0]
        sent_start = max((body.rfind(sep, 0, anchor.start()) + 1 for sep in "。；;"), default=0)
        sent_end_cands = [pos for sep in "。；;" if (pos := body.find(sep, anchor.end())) != -1]
        sent_end = min(sent_end_cands) if sent_end_cands else len(body)
        sentence = re.sub(_COMMA, "，", body[sent_start:sent_end]).strip()
        total_matches = _disclosed_amounts(section, _TOP_AMOUNTS["合计"], year, total=True)
        total_desc = (
            f"{total_matches[-1]['amount']}{total_matches[-1]['unit']}"
            if total_matches else (f"{current.total:f} 万元" if current and current.total is not None else "0.00 万元")
        )
        budget_note = f"正文另有本年决算与预算比较：“{budget_rel.group()}”。" if budget_rel else ""
        return section.evidence(
            f"正文载明本年三公经费决算为 {total_desc}，原文“{sentence}”，无可比上年基期；{budget_note}"
            "待人工核对：新设单位无上年基期时三公同比说明的适用口径，以及上年是否确无三公支出。",
            *no_base_matches, *([budget_rel] if budget_rel else []), *total_matches, passed=False,
        )
    # 已写比较年度但总额表述有冲突或缺项时，保留该句供业务人员核对。
    unclear_yoy = re.search(rf"{label}(?:{_prior_comparison(year)}|同比)[^。；;]{{1,65}}", body)
    if unclear_yoy and not _BUDGET_REASON_COMPARISON.search(unclear_yoy.group()):
        return _localized_three_public_conflict(
            section,
            f"原文“{unclear_yoy.group()}”。已列出与上年决算的比较，但总额变动表述不完整或存在歧义，待核对。",
            unclear_yoy, year,
        )
    if year is not None and (unclear_flat := re.search(
        rf"{label}[^。；;,:0-9]{{0,8}}{year - 1}年(?:度)?{_FLAT}", body,
    )):
        stop = _THREE_PUBLIC_DETAIL_HEADING.search(body, unclear_flat.end())
        end = stop.start() if stop else len(body)
        flat_parts = [
            m for part_label in list(_TOP_AMOUNTS.values())[1:]
            if (m := re.compile(
                rf"{part_label}(?:支出)?决算(?:数?)?(?:同比)?(?P<word>{_DELTA}){_CLAUSE_END}",
            ).search(body, unclear_flat.end(), end)) and not _as_movement(m).direction
        ]
        detail = f"文本层提取为“{unclear_flat.group()}”，同比比较连接词异常，待核对该页可见原文。"
        if len(flat_parts) == len(_TOP_AMOUNTS) - 1:
            detail += "三个分项均列示为持平或零变动。"
        return section.evidence(detail, unclear_flat, *flat_parts, passed=False)
    other_year = re.search(rf"{label}(?:与|比|较)(20\d{{2}})年", body)
    if other_year and year is not None and int(other_year[1]) != year - 1:
        return section.evidence(
            f"正文比较的是 {other_year[1]} 年度，缺少与上年决算（{year - 1} 年度）的同口径比较。"
            + ("正文另有本年预算比较。" if budget_rel else ""),
            other_year, *([budget_rel] if budget_rel else []), passed=False,
        )
    if budget_rel:
        return section.evidence("正文说明了本年决算与本年预算的关系，缺少与上年决算的同口径增减或持平说明。",
                                budget_rel, passed=False)
    if absence := _three_public_absence(section, year):
        return section.evidence("正文说明本年无三公经费财政拨款支出，缺少上年决算数据或同口径持平说明。",
                                absence, passed=False)
    return RowEvidence("缺少三公经费与上年决算的同比增减或持平说明。")


def _current_matches(pattern: str, text: str, year: int | None) -> list[re.Match]:
    results = []
    for match in re.finditer(pattern, text):
        statement = re.split(r"[。；;]", text[max(0, match.start() - 65):match.start()])[-1]
        context = re.split(r"[,，：:]", statement)[-1].replace("一般公共预算", "").replace("所属各预算单位", "")
        if re.search(r"预算(?:数|为|安排|支出)|预计|计划|是否|尚未核(?:实|定)", context):
            continue
        periods = re.findall(r"20\d{2}年|本年|当年|上年|去年|下年|明年", statement + match.group())
        if periods:
            latest = periods[-1]
            if latest not in {"本年", "当年"} and (year is None or latest != f"{year}年"):
                continue
        elif not _uses_current_period(text, match, year):
            continue
        results.append(match)
    return results


def _disclosed_amounts(section: _Section, label: str, year: int | None, *, total: bool = False) -> list[re.Match]:
    # 总额允许同句先列预算、后列决算，分项必须与自己的决算值直接相接。
    prefix = (
        rf"(?:(?:年初|全年)?预算(?:数)?(?:为|安排|是)?{_MONEY_TOKEN}[,，])?(?:支出)?决算(?:数)?"
        if total else r"(?:财政拨款)?(?:支出)?决算(?:数)?"
    )
    return _current_matches(rf"{label}[:：]?{prefix}(?:为|共计|合计为|是|[:：])?{_MONEY}", section.body, year)


def _wan(match: re.Match) -> Decimal:
    return Decimal(match["amount"].replace(",", "")) * _WAN[match["unit"]]


def _three_public_absence(section: _Section, year: int | None) -> re.Match | None:
    return next((
        match for match in _current_matches(_NO_THREE_PUBLIC, section.body, year)
        if not re.search(r"上年|去年|预算|预计|计划|尚未|是否", re.split(r"[。；;]", section.body[:match.start()])[-1])
    ), None)


def _observed_blank_pages(
    receipts: Sequence[Mapping], field: str, table_pages: Sequence[int], file_hash: str,
) -> list[tuple[Mapping, int]]:
    return [
        (receipt, cell["physical_page"]) for receipt in receipts for cell in receipt.get("cell_observations") or ()
        if isinstance(cell, Mapping) and cell.get("indicator") == field and cell.get("budget_stage") == "决算"
        and cell.get("table_code") == "FIN_07_three_public" and cell.get("subject_code") == "total"
        and cell.get("physical_page") in table_pages and bool(file_hash) and cell.get("file_hash") == file_hash
        and cell.get("presence") == "blank" and cell.get("raw_text") == ""
        and cell.get("basis") == "verified_native_grid_blank_with_scoped_convention"
        and isinstance(cell.get("convention"), Mapping) and cell["convention"].get("approved") is True
    ]


def _top_amounts(
    section: _Section, year: int | None, absence: re.Match | None, table: Mapping[str, tuple[int, Decimal]],
    receipts: Sequence[Mapping], table_pages: Sequence[int], file_hash: str,
) -> RowEvidence:
    amounts = {name: _disclosed_amounts(section, label, year, total=index == 0)
               for index, (name, label) in enumerate(_TOP_AMOUNTS.items())}
    names = dict(zip(_TOP_AMOUNTS, tuple(_THREE_PUBLIC_TABLE_LABELS)[:4], strict=True))
    missing = [name for name, matches in amounts.items() if not matches]
    if absence:
        nonzero = [name for name, field in names.items()
                   if any(_wan(match) != 0 for match in amounts[name]) or field in table and table[field][1] != 0]
        if nonzero:
            return section.evidence("本年无三公经费支出说明与以下非零决算金额有冲突：" + "、".join(nonzero) + "。",
                                    absence, *(match for name in nonzero for match in amounts[name]), passed=False)
    if missing and absence:
        observed: set[int] = set()
        zeros, unobserved = [], []
        eligible = [receipt for receipt in receipts if receipt.get("status") in {"pass", "passed", "not_applicable"}]
        for name, field in names.items():
            if field in table:
                observed.add(table[field][0])
                zeros.append(name + "列为零")
                continue
            blank_pages = _observed_blank_pages(eligible, field, table_pages, file_hash)
            if blank_pages:
                observed.update(page for _, page in blank_pages)
                zeros.append(name + "为空白格")
            else:
                unobserved.append(name)
        proof = section.evidence("", absence)
        if not unobserved:
            return RowEvidence("正文明确本年无三公经费财政拨款支出。原表决算列核对：" + "、".join(zeros) + "。",
                               tuple(sorted(set(proof.pages) | observed)), True)
        return RowEvidence("正文明确本年无三公经费财政拨款支出，原表尚缺以下分项的零值或明确空白格依据："
                           + "、".join(unobserved) + "。", tuple(sorted(set(proof.pages) | observed)))
    if missing:
        return RowEvidence("三公经费说明缺少本年决算金额：" + "、".join(missing) + "。")
    differences = []
    for name, matches in amounts.items():
        values = sorted({_wan(match) for match in matches})
        if len(values) == 1:
            continue
        figures = "、".join(f"{value:f}" for value in values)
        if amount_difference_exceeds_policy(values[-1] - values[0]):
            return section.evidence(f"{name}在正文出现不同的本年决算金额（{figures} 万元），待核对。",
                                    *matches, passed=False)
        differences.append(f"{name}在正文列为 {figures} 万元，差 {values[-1] - values[0]:f} 万元")
    total, *parts = (_wan(matches[-1]) for matches in amounts.values())
    if amount_difference_exceeds_policy(total - sum(parts), rounding_envelope(len(parts))):
        return RowEvidence("已找到三公经费总额与三项金额，分项合计与总额不一致，待复核。")
    detail = "正文列示本年三公经费决算：" + "、".join(
        f"{name} {matches[-1]['amount']}{matches[-1]['unit']}" for name, matches in amounts.items()
    ) + "。"
    if differences:
        detail += "；".join(differences) + "，在金额容差内。"
    return section.evidence(detail, *(match for matches in amounts.values() for match in matches))


def _three_public_table_amounts(
    page_texts: Sequence[str],
    table_pages: Sequence[int],
    grids_on: Callable[[int], list[list[list[str]]]],
    *,
    allow_split_unit: bool = False,
) -> dict[str, tuple[int, Decimal]]:
    result: dict[str, set[tuple[int, Decimal]]] = {}
    for number in table_pages:
        compact_page = _compact(page_texts[number - 1])
        unit = re.search(rf"单位[:：]({_MONEY_UNIT})", compact_page)
        unit_name = unit[1] if unit is not None else (
            "万元" if allow_split_unit and re.search(r"单位[:：]万[^。；;\d]{0,24}元", compact_page) else None
        )
        if unit_name is None:
            continue
        try:
            grids = grids_on(number)
        except (RuntimeError, ValueError):
            continue
        for entries in grids:
            for i, stages in enumerate(entries[:-1]):
                if stages.count("决算数") < 6 or i + 2 != len(entries):
                    continue
                for field, label in _THREE_PUBLIC_TABLE_LABELS.items():
                    columns = [
                        column + 1 for header in entries[:i] for column, cell in enumerate(header[:-1])
                        if re.fullmatch(label, cell) and stages[column:column + 2] == ["预算数", "决算数"]
                    ]
                    if len(set(columns)) != 1:
                        continue
                    value = entries[i + 1][columns[0]]
                    if _NUMBER.fullmatch(value):
                        result.setdefault(field, set()).add((number, Decimal(value.replace(",", "").replace("−", "-")) * _WAN[unit_name]))
    return {field: next(iter(values)) for field, values in result.items() if len(values) == 1}


def _vehicle_amounts(
    section: _Section, receipts: Sequence[Mapping], table_pages: Sequence[int], file_hash: str,
    table_values: Mapping[str, tuple[int, Decimal]], year: int | None, absence: re.Match | None,
) -> RowEvidence:
    detail_start = re.search(r"\([一二三四五六七八九十]+\)[^。；;]{0,36}决算具体情况(?:说明)?[。:]?", section.body)
    detail = _Section(section.text, section.start + detail_start.end(), section.end) if detail_start else section
    pages: set[int] = set()
    details = []
    missing = []
    for field, (display, label) in _VEHICLE_LABELS.items():
        explicit = _current_matches(
            rf"{label}(?:支出)?(?:决算(?:数)?)?(?:为|共计|合计为|是|[:：])?{_MONEY}", detail.body, year,
        ) if detail_start else []
        if len({_wan(match) for match in explicit}) > 1:
            missing.append(f"{display}有多处不同的本年决算金额")
            continue
        whole_amounts = _disclosed_amounts(section, label, year)
        values = {_wan(match) for match in (*explicit, *whole_amounts)}
        if values and amount_difference_exceeds_policy(max(values) - min(values)):
            missing.append(f"{display}在三公经费说明不同位置列有冲突的本年决算金额")
            continue
        amounts = explicit or whole_amounts
        amount_section = detail if explicit else section
        amount = amounts[0] if amounts and len({_wan(match) for match in amounts}) == 1 else None
        comparisons = [
            receipt for receipt in receipts
            if receipt.get("status") in {"pass", "passed", "not_applicable"}
            and receipt.get("rule_id") in {"CMM-001", "V33-224", "V33-108"}
            and (
                str(receipt.get("sub_check_id", "")).startswith(f"three_public:detail:{field}:")
                or receipt.get("sub_check_id") == "three_public:explicit_empty"
            )
        ]
        blank_receipts = _observed_blank_pages(
            [receipt for receipt in comparisons if not str(receipt.get("sub_check_id")).endswith(":by_subtotal")],
            field, table_pages, file_hash,
        )
        stated_zero = bool(amount and _wan(amount) == 0)
        if absence and (amount and not stated_zero or field in table_values and table_values[field][1] != 0):
            missing.append(f"{display}的本年非零金额与正文无三公经费支出说明有冲突")
            continue
        if field in table_values:
            page, value = table_values[field]
            if amount and not amount_difference_exceeds_policy(_wan(amount) - value):
                details.append(f"{display} {amount['amount']}{amount['unit']}")
                pages.update(amount_section.evidence("", amount).pages)
                pages.add(page)
            elif absence and value == 0 and not amount:
                details.append(f"{display} 0（无发生额）")
                pages.update(section.evidence("", absence).pages)
                pages.add(page)
            else:
                missing.append(f"{display}的本年决算正文缺失或与原表金额不一致")
        elif blank_receipts and (absence or stated_zero) and (not amount or stated_zero):
            details.append(f"{display}无发生额（原表决算格为空白）")
            pages.update(amount_section.evidence("", amount).pages if amount else section.evidence("", absence).pages)
            pages.update(page for _, page in blank_receipts)
        else:
            source_refs = [
                (page, ref["page"])
                for receipt, page in blank_receipts
                if str(receipt["sub_check_id"]).endswith(":no_vehicle_activity")
                for ref in receipt.get("disclosure_sources") or ()
                if ref.get("file_hash") == file_hash and ref.get("page")
                and _compact(ref.get("span")) and _compact(ref.get("span")) in section.body
            ]
            if source_refs and not amount:
                details.append(f"{display}无发生额（正文说明无公车支出，原表决算格为空白）")
                pages.update(page for pair in source_refs for page in pair)
            else:
                missing.append(display + ("原表金额格未能确认" if amount or absence else "缺少本年决算金额或未发生说明"))
    if missing:
        return RowEvidence("；".join(missing) + "。")
    return RowEvidence("、".join(details) + "，原表与正文一致。", tuple(sorted(pages)), True)


def _quantity_facts(
    section: _Section | None, assets: list[_Section], year: int | None, table: Mapping[str, tuple[int, Decimal]],
    no_expense_proof: RowEvidence | None, read_fields: Callable[[str], set[str]], blank_pages: Mapping[str, set[int]],
) -> tuple[dict[str, RowEvidence], frozenset[str]]:
    patterns = {
        "overseas_groups": r"(?:因公出国\(境\))?团组(?:数|为)?\d+个",
        "overseas_people": r"(?:因公出国\(境\)[^。；;]{0,30}|团组\d+个[,，]?)累计\d+人次",
        "vehicle_purchase": (
            r"购置公务用车\d+辆|公务用车购置(?:数|数量)?(?:为|共|了)?\d+辆"
        ),
        "vehicle_stock": (
            r"(?:公务用车保有量(?:为)?|共有车辆|实有车辆|公务用车共)\d+辆"
            r"|(?:无|没有)(?:公务用车|车辆)(?:保有(?:情况|量))?(?=[。；;,，]|$)"
        ),
        "reception_batches": r"(?:国内)?公务接待\d+批(?:次)?|接待批次\d+(?:批)?次",
        "reception_people": r"(?:国内)?公务接待\d+批(?:次)?[,，、]?\d+人(?:次)?|接待\d+人次",
    }
    facts = {}
    sections = [section] if section else []
    for field, pattern in patterns.items():
        for source in ([*sections, *assets] if field == "vehicle_stock" else sections):
            matches = _current_matches(pattern, source.body, year)
            matches = [
                match for match in matches if not re.search(
                    r"尚未|尚待|未核|待核|不详|未知|计划|预计|未购置|没有购置|不曾购置",
                    re.split(r"[。；;]", source.body[:match.start()])[-1] + match.group(),
                )
            ]
            if matches:
                match = matches[0]
                facts[field] = source.evidence(re.sub(_COMMA, "，", match.group()), match)
                break

    # 原文中“一辆”“购置38辆执法车”“共13批次、176人次”等，
    # 使用复核备注同一套主体、年度和金额/数量识别逻辑。
    for source in (*sections, *assets):
        for match in re.finditer(r"[^。；;]+", source.body):
            if not re.search(r"购置|购买|新购|更新|接待|出国|执法车|来宾|保有量|共有车辆", match.group()):
                continue
            if not _uses_current_period(source.body, match, year):
                continue
            fields = read_fields(match.group())
            if source is not section:
                fields &= {"vehicle_stock"}
            for field in sorted(fields & (patterns.keys() - facts.keys())):
                facts[field] = source.evidence(re.sub(_COMMA, "，", match.group()), match)

    expense_groups = {
        ("overseas_groups", "overseas_people"): ("overseas", "因公出国（境）费", _TOP_AMOUNTS["因公出国（境）费"]),
        ("vehicle_purchase",): ("vehicle_purchase", *_VEHICLE_LABELS["vehicle_purchase"]),
        ("reception_batches", "reception_people"): ("reception", "公务接待费", _TOP_AMOUNTS["公务接待费"]),
    }
    nonzero = set()
    for fields, (indicator, name, pattern) in expense_groups.items():
        amounts = _disclosed_amounts(section, pattern, year) if section else []
        # 购置费在具体情况段常用“购置支出为”而省略“决算”。
        if section and indicator == "vehicle_purchase":
            amounts += _current_matches(
                rf"{pattern}(?:为|共计)?{_MONEY}{_CLAUSE_END}", section.body, year,
            )
        table_fact = table.get(indicator)
        if any(_wan(amount) != 0 for amount in amounts) or (table_fact and table_fact[1] != 0):
            nonzero.update(fields)
        elif amounts or table_fact or no_expense_proof or blank_pages.get(indicator):
            message = f"{name}本年决算为零，无发生额。"
            if section and amounts:
                proof = section.evidence(message, *amounts)
            elif not table_fact and no_expense_proof:
                proof = RowEvidence(f"正文明确本年无三公经费支出，{name}无发生额。", no_expense_proof.pages, True)
            else:
                pages = (table_fact[0],) if table_fact else tuple(sorted(blank_pages.get(indicator, ())))
                proof = RowEvidence(message, pages, True)
            for field in fields:
                facts.setdefault(field, proof)
    return facts, frozenset(nonzero)


# 每种表必须具备自己的列组合。功能分类编码及“合计”在多张表中重复，单独不足以定位。
_TABLE_COLUMNS = {
    "fin_t1": ("^收入(?:决算数)?$", "^支出(?:决算数)?$", "项目", "决算数"),
    "fin_t2": ("科目编码", "科目名称", "本年收入合计", "财政拨款收入", "事业收入|其他收入"),
    "fin_t3": ("科目编码", "科目名称", "本年支出合计", "基本支出", "项目支出"),
    "fin_t4": ("^收入(?:决算数)?$", "^支出(?:决算数)?$", "决算数", "一般公共预算财政拨款", "政府性基金预算财政拨款", "国有资本经营预算财政拨款"),
    "fin_t5": ("功能分类", "科目编码", "科目名称", "^(?:本年支出)?合计$", "基本支出", "项目支出"),
    "fin_t6": ("经济分类", "科目编码", "科目名称", "决算数"),
    "fin_t7": ("因公出国", "公务用车", "公务接待费", "预算数", "决算数"),
    "fin_t8": ("科目编码", "科目名称", "年初结转", "本年收入", "本年支出", "年末结转"),
    "fin_t9": ("科目编码", "科目名称", "年初结转", "本年收入", "本年支出", "年末结转"),
}
_CELL_PLACEHOLDERS = re.compile(r"(?:[—–-]+|/|合计|小计)?")
_FUND_TABLES = {"fin_t8", "fin_t9"}


def _table_has_body(key: str, rows: list[list[str]]) -> bool:
    required = _TABLE_COLUMNS[key]
    for depth in range(1, min(5, len(rows) - 1) + 1):
        header = [cell for row in rows[:depth] for cell in row]
        if not all(any(re.search(pattern, cell) for cell in header) for pattern in required):
            continue
        if key == "fin_t1" and header.count("决算数") < 2:
            return False
        if key == "fin_t5" and any(cell in header for cell in ("经营支出", "上缴上级支出", "对附属单位补助支出")):
            return False
        data = rows[depth:]
        # 金额必须落在报表数据列。合计行允许没有科目名称，但科目代码本身不是金额。
        if key == "fin_t2":
            columns = ["".join(column) for column in zip(*rows[:depth], strict=True)]
            total_col = next(index for index, column in enumerate(columns) if "本年收入合计" in column)
            return any(
                any(re.search(r"[\u4e00-\u9fff]", cell) for cell in row[:total_col])
                and _NUMBER.fullmatch(row[total_col]) for row in data
            )
        amount_pattern = (
            r"年初结转.*|本年收入|本年支出|年末结转.*|基本支出|项目支出" if key in _FUND_TABLES
            else r"本年支出合计|合计|决算数|一般公共预算财政拨款|政府性基金预算财政拨款|国有资本经营预算财政拨款"
        )
        amount_columns = {
            index for row in rows[:depth] for index, cell in enumerate(row)
            if re.fullmatch(amount_pattern, cell)
        }
        if any(any(_NUMBER.fullmatch(row[index]) for index in amount_columns) for row in data):
            return True
        if key not in ("fin_t7", "fin_t8", "fin_t9"):
            return False
        if key == "fin_t7":
            # 预算栏可以有数字；决算栏只有空白或横线时，仍能确认表存在，不能据此确认决算金额。
            budget_columns = {index for row in rows[:depth] for index, cell in enumerate(row) if cell == "预算数"}
            return all(_CELL_PLACEHOLDERS.fullmatch(cell) or index in budget_columns and _NUMBER.fullmatch(cell)
                       for row in data for index, cell in enumerate(row))
        if key in _FUND_TABLES and data and all(
            _CELL_PLACEHOLDERS.fullmatch(cell) or cell in {"类", "款", "项", "基本支出", "项目支出"} for cell in data[0]
        ):
            data = data[1:] or data
        # 这里仅确认表存在。无数据表的表下注释和金额格的语义仍由各自的检查项核对。
        return all(_CELL_PLACEHOLDERS.fullmatch(cell) for row in data for cell in row)
    return False


def _table_body_grids(
    doc: pymupdf.Document, table_hits: Mapping[str, Sequence[int]],
    grids_on: Callable[[int], list[_Grid]], table_key: Callable[[str], str | None],
    any_table_key: Callable[[str], str | None],
) -> dict[str, dict[int, list[list[list[str]]]]]:
    result: dict[str, dict[int, list[list[list[str]]]]] = {key: {} for key in _TABLE_COLUMNS}
    for number in sorted({number for key in result for number in table_hits.get(key, ())}):
        page = doc[number - 1]
        # 同页两张表时，下一表标题截断范围。其他年度的标题也必须截断。
        lines = []
        for block in page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
            for line in block.get("lines", ()):
                content = "".join(span["text"] for span in line["spans"])
                lines.append((line["bbox"][1], content))
        lines.sort()
        titles = [(top, table_key(content)) for top, content in lines if any_table_key(content)]
        try:
            grids = grids_on(number)
        except (RuntimeError, ValueError):
            continue
        for index, (top, key) in enumerate(titles):
            if key is None:
                continue
            next_top = titles[index + 1][0] if index + 1 < len(titles) else float("inf")
            for grid in grids:
                if not top <= grid.top < next_top or grid.bottom > next_top:
                    continue
                if _table_has_body(key, grid.rows):
                    result[key].setdefault(number, []).append(grid.rows)
    return result


def collect_final_source_evidence(
    doc: pymupdf.Document, page_texts: Sequence[str], table_hits: Mapping[str, Sequence[int]],
    receipts: Sequence[Mapping], *, department: bool, year: int | None, file_hash: str,
    table_key: Callable[[str], str | None], any_table_key: Callable[[str], str | None],
    read_quantity_fields: Callable[[str], set[str]],
    prior: ThreePublicAmounts | None = None,
    prior_gap: str = "",
    prior_source_label: str = "",
    current_org_name: str = "",
    prior_org_name: str = "",
) -> FinalSourceEvidence:
    grids_by_page: dict[int, list[_Grid]] = {}

    def page_grids(number: int) -> list[_Grid]:
        if number not in grids_by_page:
            grids_by_page[number] = _page_grids(doc[number - 1])
        return grids_by_page[number]

    table_grids = _table_body_grids(doc, table_hits, page_grids, table_key, any_table_key)
    table_pages = {key: sorted(grids) for key, grids in table_grids.items()}

    def grids_for(key: str, number: int) -> list[list[list[str]]]:
        if number in table_grids[key]:
            return table_grids[key][number]
        if any(number in table_hits[table] for table in _TABLE_COLUMNS):
            return []
        return [grid.rows for grid in page_grids(number)]

    def hierarchy(key: str, next_key: str, *, functional: bool) -> RowEvidence:
        if table_hits[key] and not table_pages[key]:
            label = "功能分类项级" if functional else "经济分类款级"
            return RowEvidence(f"定位到对应决算表标题，未确认决算金额列与{label}科目明细。", tuple(table_hits[key]))
        return _level(lambda number: grids_for(key, number), table_pages[key], table_hits[next_key], functional=functional)

    scope = _scope(page_texts, department, year)
    results = {
        0: _section_disclosure(
            page_texts, r"主要(?:职责|职能)(?:介绍)?",
            rf"(?:主要(?:职责|职能)(?:包括|为|是)[:：]?|{_DUTY_VERB})[^。；;]{{5,70}}",
            "正文列有实际职责介绍。", "缺少主要职责正文或可识别的具体职责内容。",
            include_subsections=True,
        ),
        1: _section_disclosure(
            page_texts, _INSTITUTION,
            r"(?:内设|下设|设有|设置?|包括|组成|机构规格|加挂|无所属单位)[^。；;]{2,90}",
            "正文说明机构设置或纳入部门决算的机构构成。", "缺少实际机构设置或单位构成的正文内容。",
        ),
        2: scope,
        3: _glossary(page_texts),
        9: hierarchy("fin_t5", "fin_t6", functional=True),
        11: hierarchy("fin_t6", "fin_t7", functional=False),
        21: _financial_change(page_texts, year),
        22: _operation_change(page_texts, year),
        23: _section_disclosure(
            page_texts, r"政府采购(?:执行|支出)?情况(?:说明)?",
            rf"政府采购(?:支出金额|支出总额|支出|金额|总额)(?:\(以合同签订为准\))?"
            rf"(?:为|共计|合计为|合计|是|[:：])?{_MONEY_TOKEN}|"
            r"(?:无|未发生|未开展)(?:任何)?政府采购(?:活动|支出|事项)?(?=[。；;,，]|$)",
            "正文披露政府采购执行金额或明确无采购。", "缺少政府采购执行金额或全年无采购的正文说明。",
            year=year, current_period=True,
        ),
        24: _performance(page_texts, year),
        25: _section_disclosure(
            page_texts, _ASSETS,
            r"(?:共有|保有|存有|配有)(?:公务用车|车辆)\d+辆|车辆(?:保有量|共计|有|为)\d+辆|"
            r"(?:无|没有)(?:国有资产|车辆|公务用车)(?=[。；;,，]|$)|单价[^。；;]{0,50}?\d+(?:台\(套\)|台|套)",
            "正文披露车辆或设备等国有资产的占用情况。", "缺少国有资产实际占用数量或无资产的正文说明。",
            year=year, current_period=True,
        ),
    }
    if scope.passed and not results[1].passed:
        results[1] = scope
    sections = _sections(
        page_texts, r"(?:(?:一般公共预算)?财政拨款)?[“”\"']?三公[“”\"']?经费(?:财政拨款)?(?:支出)?决算情况说明",
        include_subsections=True,
    )
    vehicle_pages = table_pages["fin_t7"]
    vehicle_table = _three_public_table_amounts(page_texts, vehicle_pages, lambda number: table_grids["fin_t7"][number])
    assets = _sections(page_texts, _ASSETS)
    blank_receipts = [
        r for r in receipts if r.get("status") in {"pass", "passed", "not_applicable"}
        and (str(r.get("sub_check_id", "")).startswith(("quantity:", "three_public:detail:", "three_public:reception_quantity:"))
             or r.get("sub_check_id") in {"three_public:explicit_empty", "three_public:决算:total_actual:sum"})
    ]
    blank_quantities = {
        field: {page for _, page in _observed_blank_pages(blank_receipts, field, vehicle_pages, file_hash)}
        for field in ("overseas", "vehicle_purchase", "reception")
    }
    if len(sections) != 1:
        results.update({row: RowEvidence("未定位可唯一核对的三公经费决算正文说明。") for row in (15, 16, 17)})
        facts, nonzero = _quantity_facts(None, assets, year, vehicle_table, None, read_quantity_fields, blank_quantities)
        return FinalSourceEvidence(
            results, table_pages, facts, nonzero,
            prior_three_public=prior, prior_gap=prior_gap,
        )
    section = sections[0]
    baseline_table = _three_public_table_amounts(
        page_texts, vehicle_pages, lambda number: table_grids["fin_t7"][number], allow_split_unit=True,
    )
    current_three_public, current_matches = _extract_three_public_amounts(
        section, year, baseline_table, vehicle_pages, source_label="本年原件",
    )
    results[15] = _comparison_evidence(
        section, year,
        current=current_three_public,
        current_matches=current_matches,
        prior=prior,
        prior_gap=prior_gap,
        prior_source_label=prior_source_label,
        current_org_name=current_org_name,
        prior_org_name=prior_org_name,
        full_page_texts=page_texts,
    )
    absence = _three_public_absence(section, year)
    results[16] = _top_amounts(section, year, absence, vehicle_table, receipts, vehicle_pages, file_hash)
    results[17] = _vehicle_amounts(
        section, receipts, vehicle_pages, file_hash, vehicle_table, year, absence,
    )
    # 数量是否适用可由正文无支出说明证明。D22、D23 仍单独要求原表金额格可核对。
    quantity_absence = section.evidence("", absence) if absence and not any(value for _, value in vehicle_table.values()) else None
    facts, nonzero = _quantity_facts(
        section, assets, year, vehicle_table, quantity_absence,
        read_quantity_fields, blank_quantities,
    )
    return FinalSourceEvidence(
        results, table_pages, facts, nonzero,
        current_three_public=current_three_public,
        prior_three_public=prior,
        prior_gap=prior_gap,
    )
