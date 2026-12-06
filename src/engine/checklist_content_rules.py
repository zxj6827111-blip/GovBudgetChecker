"""检查点清单：预决算通用的内容与表格规范规则（全系统默认检查指标，2026-10-22）。

| 规则 | 清单条目 | 内容 |
|------|----------|------|
| CMM-020 | 预算 C-08、决算 A-10/C-16 | 并列列示的各项占比合计应为 100% |
| CMM-021 | E-06 | 表名与规范表名一致（部门/单位前缀、不得多字少字） |
| CMM-022 | B-04 | 科目编码格式（前导 0）、经济分类编码与名称匹配、同表编码重复、编码类别错位 |
| CMM-023 | 预算 A-01/A-03/A-04/A-08/A-11/A-12，决算 A-01/A-03/A-04/A-11/A-12，A-05 目录缺失 | 章节模板（全系统默认） |
| CMM-024 | 预算 C-10、决算 C-11/C-12 前置 | 说明中“总额，其中：分项”按已知构成项加总 |
| CMM-025 | 决算 B-09（预算同口径） | 绩效项目数为 0 时涉及金额应为 0 |
"""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .annual_template_facts import (
    normalize_table_name,
    normative_three_public_narrative_title,
    normative_three_public_table_name,
)
from .checklist_support import (
    CJK,
    _normalize_for_binding,
    compact,
    display_half_unit,
    flat_span,
    is_toc_page,
    issue_at,
    iter_pages,
    narrative_lines,
    page_flat,
    page_has_table,
    page_narrative,
    report_kind,
    report_year,
    subject_scope,
    unique_quote,
)
from .checklist_identity_rules import body_scope
from .diagnostic_fields import business_review_diagnostic
from .rule_outcome import RuleDeferred, RuleNotApplicable
from src.services.fiscal_table_rules import ECONOMIC_CODES
from src.services.pdf_page_extract import TablePageBody, extract_table_page_body
from src.utils.narration import normalize_amount_punctuation
from .rules_v33 import Document, Issue, Rule

_AMOUNT = r"(\d[\d,]*(?:\.\d+)?)"


def _dec(text: str) -> Optional[Decimal]:
    try:
        return Decimal(unicodedata.normalize("NFKC", str(text)).replace(",", "").replace("−", "-"))
    except (InvalidOperation, ValueError):
        return None


def _envelope(count: int) -> Decimal:
    """n 项各自两位小数四舍五入的显示包络 + 0.01 万元政策容差。"""
    return Decimal("0.005") * (count + 1) + Decimal("0.01")


# ---------------------------------------------------------------------------
# CMM-020 占比合计
# ---------------------------------------------------------------------------

_LIST_INTRO_RE = re.compile(r"(?:主要用于以下方面|主要用于以下几个方面|结构情况|构成情况|其中|包括)[:：]")
_SHARE_VALUE_LEAD = r"(?:为|是)?[:：]?"
_OTHER_SHARE_BASE = r"(?:上年(?:度)?|去年(?:度)?|(?:年初|全年|调整后)?预算)(?:同期|数|额)?的?"
_IMPLICIT_SHARE_ITEM = (
    r"(?:^|(?<=[，,；;、]))(?!(?:同比|上年|去年|比上年|较上年|与上年))[\u3400-\u9fff]{0,22}?(?:支出|收入|经费|费用)"
    rf"(?={_SHARE_VALUE_LEAD}(?:比例|比重|百分之|同比|未披露|未列示|待核|[—–－…]|[，,；;、](?!占)|$"
    r"|[\d.,]+(?:万元|亿元|元)(?=[，,；;、](?!占)|$)"
    rf"|{_OTHER_SHARE_BASE}[\d.]+[%％](?=[，,；;、](?!占)|$)"
    r"|[\d.．+\-−＋－][^\u3400-\u9fff，,；;、。]{0,32}(?:[%％]|(?=[，,](?!\d)|[；;、]|$))))"
)
_EXPLICIT_SHARE_MARKER = r"占(?!用|有|地|领|位|压)"
_SHARE_MARKER_RE = re.compile(rf"{_EXPLICIT_SHARE_MARKER}|{_IMPLICIT_SHARE_ITEM}")
_SHARE_CANDIDATE_RE = re.compile(
    rf"(?:{_EXPLICIT_SHARE_MARKER}[^占，,；;。%.％．\d+\-−＋－]{{0,14}}?"
    rf"|{_IMPLICIT_SHARE_ITEM}(?:比例|比重)?{_SHARE_VALUE_LEAD})"
    r"(?:百分之(?P<chinese>[零〇一二三四五六七八九十百]+)(?=[，,；;、（(]|$)"
    r"|(?P<number>(?:[\dA-Za-z.．+\-−＋－—–][^\u3400-\u9fff；;。%％]{0,30})?)\s*[%％])"
)
_SHARE_AGAINST_OTHER_BASE = re.compile(rf"^占(?:该项)?{_OTHER_SHARE_BASE}(?=[\d百分之])")
_VALID_SHARE_RE = re.compile(r"\d+(?:\.\d+)?")
_CN_SHARE_DIGITS = dict(zip("零〇一二三四五六七八九", (0, 0, *range(1, 10)), strict=True))
_CN_SHARE_TENS_RE = re.compile(r"(?P<tens>[一二三四五六七八九])?十(?P<ones>[一二三四五六七八九])?")


def _share_value(match: re.Match[str]) -> Optional[Decimal]:
    raw = match["number"]
    if raw is not None:
        return _dec(raw) if _VALID_SHARE_RE.fullmatch(raw) else None
    chinese = match["chinese"]
    hundreds, sep, rest = chinese.partition("百")
    if sep:
        leading = _CN_SHARE_DIGITS.get(hundreds, 1 if not hundreds else 0)
        if not leading:
            return None
        if not rest:
            return Decimal(100 * leading)
        if len(rest) == 2 and rest[0] in "零〇" and rest[1] in "一二三四五六七八九":
            return Decimal(100 * leading + _CN_SHARE_DIGITS[rest[1]])
    else:
        leading, rest = 0, chinese
        if rest in _CN_SHARE_DIGITS:
            return Decimal(_CN_SHARE_DIGITS[rest])
    tens = _CN_SHARE_TENS_RE.fullmatch(rest)
    if tens is None or (leading and not tens["tens"]):
        return None
    return Decimal(100 * leading + 10 * _CN_SHARE_DIGITS.get(tens["tens"], 1) + _CN_SHARE_DIGITS.get(tens["ones"], 0))


_PRINTED_PAGE_ONLY_RE = re.compile(r"第\d+页(?:[/／,，]?共\d+页)?")
_LIST_DATA_LINE_RE = re.compile(r"[%％]|\d[\d.,，]*(?:万元|亿元|元)")
_LIST_NUMBER_FRAGMENT_RE = re.compile(
    r"(?:[+\-−＋－]?[\d.．][^\u3400-\u9fff；;。%％]{0,30})[%％]?|[%％]|[—–\-－…]+"
)
_LIST_UNIT_START_RE = re.compile(r"万元|亿元|元|[%％]")
_BARE_NUMBER_RE = re.compile(r"\d+")
_PAGE_NUMBER_LABEL_RE = re.compile(r"(?:\d{1,5}|\(\d{1,5}\)|[-—–−]\d{1,5}[-—–−])")


#: 分项金额 + 占比（“基本支出3,962.80万元，占5.28%”）。
_AMOUNT_SHARE_RE = re.compile(
    r"([\u4e00-\u9fa5（）()]{2,24}?)(\d[\d,]*(?:\.\d+)?)\s*万元[，,]?\s*占\s*(\d+(?:\.\d+)?)\s*[%％]")
_BAD_GROUPING_RE = re.compile(
    r"(?:^|(?<![\d,]))(?:\d{1,3}(?:,\d{3})*,(?:\d{1,2}|\d{4,})|\d{4,}(?:,\d{3})+)(?:\.\d+)?$"
)


def _numeric_edge_roles(doc: Document, candidates: Sequence[Tuple[int, bool, str]]) -> Dict[Tuple[int, bool], str]:
    """页码须与正文隔开且横向位置也符合页眉页脚；保留沿正文对齐的金额行。"""
    if not candidates or not doc.path:
        return {}
    roles = {}
    try:
        import pymupdf

        with pymupdf.open(doc.path) as pdf:
            for number, first, digits in candidates:
                if not 0 < number <= len(pdf):
                    continue
                page = pdf[number - 1]
                blocks = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]
                lines = sorted(
                    (line for block in blocks for line in block.get("lines", ())),
                    key=lambda line: (line["bbox"][1], line["bbox"][0]),
                    reverse=not first,
                )
                if len(lines) < 2:
                    continue
                source = compact("".join(span["text"] for span in lines[0]["spans"]))
                if unicodedata.normalize("NFKC", source) != digits:
                    continue
                x0, top, x1, bottom = lines[0]["bbox"]
                width, height = page.cropbox.width, page.cropbox.height
                gap = lines[1]["bbox"][1] - bottom if first else top - lines[1]["bbox"][3]
                at_margin = top < height * 0.08 if first else bottom > height * 0.92
                aligned = abs(x0 - lines[1]["bbox"][0]) <= 4
                centered_or_right = abs((x0 + x1) / 2 - width / 2) < width * 0.08 or x0 > width * 0.75
                ordinal = int(re.search(r"\d+", digits)[0])
                if (0 <= ordinal <= len(pdf) and at_margin and gap > max(12, 2 * (bottom - top))
                        and not aligned and centered_or_right):
                    roles[number, first] = "page_number"
                elif aligned and _BARE_NUMBER_RE.fullmatch(digits) and int(digits) not in (number, number - 1):
                    roles[number, first] = "body"
    except (ImportError, OSError, RuntimeError, ValueError):
        # 旧解析快照或 OCR 可能无法读取原页坐标，保留疑似数字供后续判断。
        pass
    return roles


def _list_body_pages(
    doc: Document,
    edge_numbers: Dict[int, List[Tuple[int, int]]],
    *,
    additional_body_patterns: Sequence[re.Pattern[str]] = (),
    continuation_patterns: Sequence[re.Pattern[str]] = (),
    table_bodies: Optional[Mapping[int, TablePageBody]] = None,
) -> List[Tuple[int, str, str, List[int]]]:
    """提取跨页列表正文。去掉重复边缘行，同时保留每个正文字符在原页的偏移。"""
    pages = []
    headers: Counter[str] = Counter()
    footers: Counter[str] = Counter()
    readable_pages = list(iter_pages(doc))
    source_lines = {}
    margin_candidates = []
    for page, text in readable_pages:
        table_body = (table_bodies or {}).get(page)
        lines = []
        offset = 0
        for line in (table_body.text if table_body else text).split("\n"):
            key = compact(line)
            if key and not _PRINTED_PAGE_ONLY_RE.fullmatch(key.strip("()（）-—–")):
                lines.append((offset, line, key))
            offset += len(line) + 1
        source_lines[page] = lines
        if len(lines) > 1 and (table_body or not page_has_table(doc, page - 1)):
            for first, (_, _, key) in ((True, lines[0]), (False, lines[-1])):
                normalized = unicodedata.normalize("NFKC", key)
                if _PAGE_NUMBER_LABEL_RE.fullmatch(normalized):
                    margin_candidates.append((page, first, normalized))
    edge_roles = _numeric_edge_roles(doc, margin_candidates)

    # 从后向前传递相邻单位，使跨页单位也能带回独占一行的正文数字。
    next_page, next_prefix = 0, ""
    for page, text in reversed(readable_pages):
        table_body = (table_bodies or {}).get(page)
        has_table = page_has_table(doc, page - 1)
        narrative = dict(narrative_lines(table_body.text) if table_body else page_narrative(doc, page, text))
        raw_lines = source_lines[page]
        prefix = next_prefix if next_page == page + 1 and not has_table else ""
        numeric_offsets = set()
        if table_body or not has_table:
            last = len(raw_lines) - 1
            for index in range(last, -1, -1):
                offset, line, key = raw_lines[index]
                edge_role = edge_roles.get((page, index == 0)) if index in (0, last) and last > 0 else None
                if edge_role == "page_number":
                    narrative.pop(offset, None)
                    continue
                follows_unit = bool(_LIST_UNIT_START_RE.match(prefix))
                if _LIST_NUMBER_FRAGMENT_RE.fullmatch(key):
                    if follows_unit or any(char in key for char in ".．,，%％—–－…"):
                        narrative[offset] = line
                        numeric_offsets.add(offset)
                    if (follows_unit and index in (0, last) and edge_role != "body"
                            and _BARE_NUMBER_RE.fullmatch(key)):
                        edge_numbers.setdefault(page, []).append((offset, offset + len(line)))
                    if key.startswith(("%", "％")):
                        prefix = key[:2]
                else:
                    prefix = (key + prefix)[:2]
        next_page = page
        next_prefix = prefix if raw_lines and not has_table else ""
        lines = [
            (start, line, compact(line))
            for start, line in sorted(narrative.items())
        ]
        lines = [line for line in lines if not _PRINTED_PAGE_ONLY_RE.fullmatch(line[2].strip("()（）-—–"))]
        # 引导词、总额和分项可能折行，保留完整匹配所占的行，包括页尾独占一行的金额单位。
        flat_body = normalize_amount_punctuation("".join(key for _, _, key in lines))
        body_spans = [
            match.span() for pattern in (_LIST_INTRO_RE, *additional_body_patterns)
            for match in pattern.finditer(flat_body)
        ]
        edge_indices = set(range(min(2, len(lines)))) | set(range(max(0, len(lines) - 2), len(lines)))
        removable_edges = set()
        offset = 0
        for index, (start, _, key) in enumerate(lines):
            end = offset + len(key)
            if index in edge_indices and start not in numeric_offsets and not _LIST_DATA_LINE_RE.search(key) and not any(
                offset < span_end and span_start < end for span_start, span_end in body_spans
            ):
                removable_edges.add(index)
            offset = end
        headers.update({lines[index][2] for index in removable_edges if index < 2})
        footers.update({lines[index][2] for index in removable_edges if index >= len(lines) - 2})
        pages.append((page, text, lines, removable_edges))

    pages.reverse()
    bounds = []
    for page, text, lines, removable_edges in pages:
        # 从外缘逐行去除边缘文字，到首行正文后立即停止。
        lo, hi = 0, len(lines)
        while lo < min(2, hi) and lo in removable_edges and headers[lines[lo][2]] > 1:
            lo += 1
        while hi > max(lo, len(lines) - 2) and hi - 1 in removable_edges and footers[lines[hi - 1][2]] > 1:
            hi -= 1
        bounds.append((lo, hi))

    if continuation_patterns:
        for index, (page, _, lines, _) in enumerate(pages[1:], 1):
            prev_page, _, prev_lines, _ = pages[index - 1]
            lo, hi = bounds[index]
            prev_lo, prev_hi = bounds[index - 1]
            if (page != prev_page + 1 or page_has_table(doc, page - 1)
                    or (lo == 0 and prev_hi == len(prev_lines))):
                continue
            # 只恢复能与相邻页首尾拼成完整已知分项的边缘行。重复页眉仍按原规则去除。
            for tail_end in range(prev_hi, len(prev_lines) + 1):
                tail = "".join(key for _, _, key in prev_lines[max(prev_lo, tail_end - 3):tail_end])[-160:]
                for head_start in range(lo, -1, -1):
                    head = "".join(key for _, _, key in lines[head_start:hi])[:160]
                    joined = normalize_amount_punctuation(tail + head)
                    if any(m.start() < len(tail) < m.end() for pattern in continuation_patterns for m in pattern.finditer(joined)):
                        bounds[index - 1] = (prev_lo, tail_end)
                        bounds[index] = (head_start, hi)
                        break
                else:
                    continue
                break

    result = []
    for (page, text, lines, _), (lo, hi) in zip(pages, bounds, strict=True):
        positions = [
            start + index
            for start, line, _ in lines[lo:hi]
            for index, char in enumerate(line)
            if not char.isspace()
        ]
        result.append((page, text, "".join(text[pos] for pos in positions), positions))
    return result


def _ambiguous_list_number(
    slices: Sequence[Tuple[int, str, str, List[int]]],
    span: Tuple[int, int],
    edge_numbers: Mapping[int, List[Tuple[int, int]]],
) -> str:
    """独立整数与另一段数字拼成同一数值时，需要确认它是否来自页码。"""
    start, end = span
    offset = 0
    for page, text, flat, positions in slices:
        for raw_start, raw_end in edge_numbers.get(page, ()):
            first = offset + bisect_left(positions, raw_start)
            last = offset + bisect_left(positions, raw_end)
            if first < last and start <= first and last <= end:
                digits = compact(text[raw_start:raw_end])
                if last - first < end - start or int(digits) in (page, page - 1):
                    return f"第{page}页独立数字“{digits}”可能为页码，请核对原件"
        offset += len(flat)
    return ""


def _next_page_continuation_slices(
    doc: Document,
    flat_pages: Sequence[Tuple[int, str, str, List[int]]],
    idx: int,
    *,
    normalize_punct: bool = False,
    stop_re: Optional[re.Pattern[str]] = None,
    stop_at_by_page: Optional[Mapping[int, int]] = None,
    max_pages: int = 12,
) -> Tuple[List[Tuple[int, str, str, List[int]]], bool]:
    """当当前页列表/构成句未出现句号即到达页尾时，顺接相邻连续文本页直到句末/下一节。

    返回 ``([(page, raw_text, slice_flat, slice_positions), ...], 是否完整结束)``：
    仅当读到句号、章节标题、下一引出词或文件的物理末页时才视为完整结束。
    插表、未读到续页正文或提前触达 ``max_pages`` 上限时，交由人工复核。
    """
    slices: List[Tuple[int, str, str, List[int]]] = []
    heading_re = re.compile(r"[一二三四五六七八九十]+、|[（(][一二三四五六七八九十]+[)）]")
    last_read_page = flat_pages[idx][0]
    for next_page, next_text, next_flat, next_pos in flat_pages[idx + 1:idx + max_pages + 1]:
        # 扫描页可能带可选中的印刷页码，页码不能证明已经读到正文。
        if (
            next_page != last_read_page + 1
            or not next_flat
            or _PRINTED_PAGE_ONLY_RE.fullmatch(next_flat)
            or page_has_table(doc, next_page - 1)
        ):
            return slices, False
        if normalize_punct:
            next_flat = normalize_amount_punctuation(next_flat)
        stop_candidates = [next_flat.find("。")]
        if stop_at_by_page is not None:
            stop_candidates.append(stop_at_by_page.get(next_page, -1))
        heading = heading_re.search(next_flat)
        if heading:
            stop_candidates.append(heading.start())
        if stop_re is not None:
            extra = stop_re.search(next_flat)
            if extra:
                stop_candidates.append(extra.start())
        valid = [c for c in stop_candidates if c >= 0]
        if valid:
            cut = min(valid)
            if cut:
                slices.append((next_page, next_text, next_flat[:cut], list(next_pos[:cut])))
            return slices, True
        slices.append((next_page, next_text, next_flat, list(next_pos)))
        last_read_page = next_page
    # 文本迭代会跳过无文字的扫描页，文本序列结束时还要核对物理页码。
    physical_pages = max(doc.pages, len(doc.page_tables), getattr(doc.parse_artifact, "page_count", 0))
    return slices, last_read_page == physical_pages


def _slice_ref(
    page: int,
    text: str,
    positions: Sequence[int],
    m_start: int,
    m_end: int,
    *,
    role: str,
    short_fragment: bool = False,
) -> Optional[Dict[str, Any]]:
    if not positions or m_end <= m_start:
        return None
    lo = max(0, min(m_start, len(positions) - 1))
    hi = max(lo + 1, min(m_end, len(positions)))
    start, end = flat_span(positions, lo, hi)
    label_only_fragment = short_fragment and role != "总额句" and re.search(r"\d|元", text[start:end]) is None
    short_fragment = short_fragment and not label_only_fragment
    if short_fragment and text[end:end + 1] in {"。", "，", "；"}:
        end += 1
    quote = unique_quote(text, start, end, min_len=2 if short_fragment else 10, keep_whole_numbers=True)
    if not quote:
        return None
    ref = {"page": page, "span": quote, "role": role}
    quote_start = text.find(quote, max(0, end - len(quote)), start + len(quote))
    if not label_only_fragment and 0 <= quote_start <= start:
        # 消歧引文可能延伸到另一行，额外标出实际参加计算的字面范围。
        ref.update(anchor_text=text[start:end], anchor_offset=len(_normalize_for_binding(text[quote_start:start])))
    return ref


def _list_item_refs(
    slices: Sequence[Tuple[int, str, str, List[int]]],
    spans: Sequence[Tuple[int, int]],
    *,
    role: str,
    include_single_page: bool = False,
) -> Tuple[List[int], List[Dict[str, Any]]]:
    """将每个参与加总的分项映回原页，保留同页的多个分项和跨页拆行。"""
    pages = [slices[0][0]]
    refs: List[Dict[str, Any]] = []
    if len(slices) == 1 and not include_single_page:
        return pages, refs
    offset = 0
    for page, text, flat, positions in slices:
        next_offset = offset + len(flat)
        for start, end in spans:
            local_start = max(start, offset) - offset
            local_end = min(end, next_offset) - offset
            if local_start >= local_end:
                continue
            if pages[-1] != page:
                pages.append(page)
            ref = _slice_ref(page, text, positions, local_start, local_end, role=role,
                             short_fragment=role == "跨页构成项" and (start < offset or end > next_offset))
            if ref and ref not in refs:
                refs.append(ref)
        offset = next_offset
    return pages, refs


def _next_page_continuation_ex(
    doc: Document,
    flat_pages: Sequence[Tuple[int, str, str, List[int]]],
    idx: int,
    *,
    normalize_punct: bool = False,
    stop_re: Optional[re.Pattern[str]] = None,
    max_pages: int = 12,
) -> Tuple[str, bool]:
    slices, terminated = _next_page_continuation_slices(
        doc,
        flat_pages,
        idx,
        normalize_punct=normalize_punct,
        stop_re=stop_re,
        max_pages=max_pages,
    )
    return "".join(sl[2] for sl in slices), terminated


def _next_page_continuation(
    doc: Document,
    flat_pages: Sequence[Tuple[int, str, str, List[int]]],
    idx: int,
    *,
    normalize_punct: bool = False,
    stop_re: Optional[re.Pattern[str]] = None,
    max_pages: int = 12,
) -> str:
    """当当前页列表/构成句未出现句号即到达页尾时，顺接相邻下一页的同句续文。"""
    text, _ = _next_page_continuation_ex(
        doc,
        flat_pages,
        idx,
        normalize_punct=normalize_punct,
        stop_re=stop_re,
        max_pages=max_pages,
    )
    return text


class CMM020_ShareSum(Rule):
    code, severity = "CMM-020", "warn"
    desc = "并列列示的各项占比合计应为100%（预/决算通用，清单 C-08 / A-10 / C-16）"

    def _amount_share_issues(self, doc: Document) -> List[Issue]:
        """N03：支出分项金额与占比复算（只看“本年支出合计”所在句）。"""
        issues: List[Issue] = []
        total_re = re.compile(r"本年支出合计\s*(\d[\d,]*(?:\.\d+)?)\s*万元")
        for page, text in iter_pages(doc):
            flat, positions = page_flat(doc, page, text)
            for total_match in total_re.finditer(flat):
                total = _dec(total_match.group(1))
                if total is None or total <= 0:
                    continue
                stop = flat.find("。", total_match.end())
                segment_end = stop if stop >= 0 else min(len(flat), total_match.end() + 600)
                segment = flat[total_match.end():segment_end]
                for match in _AMOUNT_SHARE_RE.finditer(segment):
                    raw_amount, raw_share = match.group(2), match.group(3)
                    share = _dec(raw_share)
                    amount = _dec(raw_amount)
                    if share is None or amount is None:
                        continue
                    label = match.group(1)[-12:]
                    start = flat_span(positions, total_match.end() + match.start(),
                                      total_match.end() + match.end())[0]
                    end = flat_span(positions, total_match.end() + match.start(),
                                    total_match.end() + match.end())[1]
                    if _BAD_GROUPING_RE.search(raw_amount.replace("，", ",")):
                        issues.append(issue_at(
                            self, f"{label}金额“{raw_amount}万元”千分位错位，与占比{raw_share}%无法对应。",
                            page, text, start, end, severity="warn", checklist_item="C-08",
                            actual_share=raw_share,
                        ))
                        continue
                    expected = amount * Decimal(100) / total
                    if abs(expected - share) > Decimal("0.1"):
                        denominator_start, denominator_end = flat_span(
                            positions, total_match.start(), total_match.end())
                        # 占比缺陷的必要比较来源：分母句与比例句都落在同一
                        # finding 的位置引用里，不能只在 message 里提分母。
                        issues.append(issue_at(
                            self, f"{label}占比与金额不符：{raw_amount}万元 ÷ {total}万元 = "
                            f"{expected.quantize(Decimal('0.01'))}%，正文写{raw_share}%。",
                            page, text, start, end, severity="warn", checklist_item="C-08",
                            expected_share=str(expected.quantize(Decimal("0.01"))), actual_share=raw_share,
                            table_refs=[
                                {"page": page, "span": unique_quote(text, denominator_start, denominator_end),
                                 "role": "denominator"},
                                {"page": page, "span": unique_quote(text, start, end),
                                 "role": "ratio"},
                            ],
                        ))
        return issues

    def apply(self, doc: Document) -> List[Issue]:
        kind = report_kind(doc)
        issues: List[Issue] = []
        deferred_notes: List[str] = []
        edge_numbers: Dict[int, List[Tuple[int, int]]] = {}
        flat_pages = _list_body_pages(
            doc, edge_numbers, additional_body_patterns=(_SHARE_CANDIDATE_RE,),
            continuation_patterns=(_SHARE_CANDIDATE_RE,),
        )
        for idx, (page, text, flat, positions) in enumerate(flat_pages):
            intros = list(_LIST_INTRO_RE.finditer(flat))
            for index, intro in enumerate(intros):
                stop_candidates = [flat.find("。", intro.end())]
                if index + 1 < len(intros):
                    stop_candidates.append(intros[index + 1].start())
                heading = re.search(rf"[{'一二三四五六七八九十'}]、|[（(][一二三四五六七八九十][)）]", flat[intro.end():])
                if heading:
                    stop_candidates.append(intro.end() + heading.start())
                has_stop = any(c >= 0 for c in stop_candidates)
                stop = min(c for c in stop_candidates if c >= 0) if has_stop else len(flat)
                slices: List[Tuple[int, str, str, List[int]]] = [
                    (page, text, flat[intro.end():stop], list(positions[intro.end():stop]))
                ]
                terminated = has_stop
                if not has_stop:
                    cont_slices, terminated = _next_page_continuation_slices(
                        doc, flat_pages, idx, stop_re=_LIST_INTRO_RE,
                    )
                    slices.extend(cont_slices)
                segment = normalize_amount_punctuation("".join(sl[2] for sl in slices))
                if kind == "final" and "三公" in (flat[max(0, intro.start() - 60):intro.end()] + segment):
                    continue  # 决算三公占比由 V33-224 按表复算
                valid_pairs: List[Tuple[re.Match[str], Decimal]] = []
                invalid_parts = []
                candidates = {match.start(): match for match in _SHARE_CANDIDATE_RE.finditer(segment)}
                markers = list(_SHARE_MARKER_RE.finditer(segment))
                for marker in markers:
                    match = candidates.get(marker.start())
                    if match is None:
                        end = re.search(r"[，,；;、]", segment[marker.end():])
                        fragment = segment[marker.end():][:end.start() if end else 25]
                        invalid_parts.append(f"占比原文“{marker[0]}{fragment}”缺少可核验的百分比")
                        continue
                    if _SHARE_AGAINST_OTHER_BASE.match(match[0]):
                        # 同项随后另列本年构成占比时，跳过比较数，只用后一个占比。
                        if not re.match(r"[，,]占", segment[match.end():]):
                            invalid_parts.append(f"“{match[0]}”采用了其他分母")
                        continue
                    value = _share_value(match)
                    ambiguous = _ambiguous_list_number(slices, match.span("number"), edge_numbers) if match["number"] is not None else ""
                    if ambiguous:
                        invalid_parts.append(ambiguous)
                    elif value is None:
                        invalid_parts.append(f"占比原文“{match[0]}”格式无效")
                    else:
                        valid_pairs.append((match, value))
                # 纯科目清单也可能以“其中”引出。至少有百分数或多个明确的占比标记才是占比列表。
                if invalid_parts and (candidates or sum(m[0] == "占" for m in markers) >= 2):
                    deferred_notes.append(f"第{page}页占比列表待核：{'、'.join(invalid_parts)}。")
                    continue
                shares = [val for _, val in valid_pairs]
                if not shares:
                    continue
                raw_shares = [m["number"] if m["number"] is not None else str(value) for m, value in valid_pairs]
                total = sum(shares, Decimal("0"))
                if not terminated:
                    deferred_notes.append(
                        f"第{page}页占比列表未确认结束（存在续页未读到正文或表格插页的可能，"
                        f"当前已读{len(shares)}项合计{total.normalize():f}%），请人工核对完整列表"
                    )
                    continue
                if len(shares) < 2 or all(s == 0 for s in shares):
                    continue
                tolerance = Decimal("0.1") + sum((display_half_unit(r) for r in raw_shares), Decimal(0))
                if abs(total - Decimal("100")) <= tolerance:
                    continue
                involved_pages, refs = _list_item_refs(
                    slices, [m.span() for m, _ in valid_pairs], role="跨页占比项",
                )
                start, end = flat_span(positions, max(0, intro.start() - 20), min(len(flat), intro.end() + 30))
                extra_loc: Dict[str, Any] = {}
                if len(involved_pages) > 1:
                    if not any(ref["page"] == page for ref in refs):
                        intro_ref = _slice_ref(page, text, positions, intro.start(), intro.end(), role="列表引出")
                        if intro_ref:
                            refs.insert(0, intro_ref)
                    extra_loc["pages"] = involved_pages
                    if refs:
                        extra_loc["table_refs"] = refs
                issues.append(issue_at(
                    self, f"并列列示的各项占比合计为{total.normalize():f}%，应为100%"
                    f"（{'列示不全' if total < 100 else '占比计算有误'}，共{len(shares)}项）。",
                    page, text, start, end, severity="warn", checklist_item="C-08",
                    share_total=str(total), share_count=len(shares),
                    **extra_loc,
                ))
        issues.extend(self._amount_share_issues(doc))
        if deferred_notes:
            raise RuleDeferred(self.code, detail="；".join(deferred_notes), partial_issues=issues)
        return issues


# ---------------------------------------------------------------------------
# CMM-021 表名规范
# ---------------------------------------------------------------------------

_BUDGET_TABLE_NAMES = (
    "{p}财务收支预算总表", "{p}收入预算总表", "{p}支出预算总表", "{p}财政拨款收支预算总表",
    "{p}一般公共预算支出功能分类预算表", "{p}政府性基金预算支出功能分类预算表",
    "{p}国有资本经营预算支出功能分类预算表", "{p}一般公共预算基本支出部门预算经济分类预算表",
    "{p}三公经费和机关运行经费预算表",
)
_FINAL_TABLE_NAMES = (
    "收入支出决算总表", "收入决算表", "支出决算表", "财政拨款收入支出决算总表",
    "一般公共预算财政拨款支出决算表", "一般公共预算财政拨款基本支出决算表",
    "财政拨款三公经费支出决算表", "政府性基金预算财政拨款收入支出决算表",
    "国有资本经营预算财政拨款收入支出决算表",
)
#: 每张规范表的“核心词”，用来把正文表题对应到规范表（再逐字比对）。
_BUDGET_CORES = ("财务收支预算总表", "收入预算总表", "支出预算总表", "财政拨款收支预算总表",
                 "一般公共预算支出功能分类", "政府性基金预算支出功能分类", "国有资本经营预算支出功能分类",
                 "基本支出部门预算经济分类", "三公经费和机关运行经费")
_FINAL_CORES = ("收入支出决算总表", "收入决算表", "支出决算表", "财政拨款收入支出决算总表",
                "财政拨款支出决算表", "财政拨款基本支出决算表", "三公经费支出决算表",
                "政府性基金预算财政拨款", "国有资本经营预算财政拨款")


def _title_norm(text: str) -> str:
    return re.sub(r"[\s“”\"'‘’]", "", str(text or ""))


def table_title_lines(doc: Document) -> List[Tuple[int, str, int, int, str]]:
    """表格页顶部的表题行：(页码, 页文本, 起, 止, 规范化表题)。"""
    found: List[Tuple[int, str, int, int, str]] = []
    for page, text in iter_pages(doc):
        if not page_has_table(doc, page - 1):
            continue
        offset = 0
        lines = text.split("\n")
        for line in lines[:6]:
            start, offset = offset, offset + len(line) + 1
            norm = _title_norm(line)
            # 章节标题可折行为“某单位2025年 / 度决算表”，其下仍有真实表题，不能抢作九表表名。
            if (re.search(r"(?:年度?|度)(?:部门|单位)?(?:预算|决算)表$", norm)
                    or re.fullmatch(r"(?:部门|单位)?(?:预算|决算)表", norm)):
                continue
            if norm.endswith("表") and re.search(r"(?:预算|决算)", norm) and len(norm) <= 48 \
                    and not norm.startswith(("注", "第")):
                found.append((page, text, start, start + len(line), norm))
                break
    return found


_TOWN_BUDGET_TOC_TABLE = re.compile(
    r"一般公共预算(?:收入|支出)决算(?:情况)?表(?:[.．…·\s]*\d+)?$"
)
_TOWN_THREE_PUBLIC_TABLE = re.compile(r"[「『]?三公[」』]?经费(?:支出)?决算(?:情况)?表$")
_TABLE_NOTE = re.compile(r"(?m)^[ \t]*(?:表注|附注|注)[ \t]*[:：]")


def _defer_townwide_template(rule: Rule, doc: Document, kind: str, *, check_table: bool) -> None:
    from .final_sections import has_townwide_final_tables

    pages = doc.page_texts
    if kind != "final" or not has_townwide_final_tables(pages):
        return
    year = report_year(doc)
    year_label = f"{year}年" if year else "本年度"
    review = {
        "key": "town_finance_summary_table" if check_table else "town_three_public_disclosure",
        "owner": "区财政",
        "missing_basis": f"{year_label}适用的镇级财政总决算公开表样或区财政书面口径",
        "action": (
            "依据镇级公开模板或书面口径，裁定是否需要另设收支汇总表及其规范表名。"
            if check_table else "依据镇级公开模板或书面口径，裁定“三公”表下注释是否满足披露要求、是否须另设说明章节。"
        ),
    }
    detail = f"原件为镇政府财政总决算。{review['action']}"
    cover = pages[0]
    refs = [{"page": 1, "span": cover.strip(), "role": "镇政府财政总决算封面"}]
    for page, raw in iter_pages(doc, skip_toc=False):
        if not is_toc_page(raw):
            continue
        for line in raw.splitlines():
            if "一般公共预算财政决算及其说明" in compact(line):
                refs.append({"page": page, "span": line.strip(), "role": "镇级财政决算目录"})
            if check_table and _TOWN_BUDGET_TOC_TABLE.search(compact(line)):
                refs.append({"page": page, "span": line.strip(), "role": "现有收支表目录条目"})
    if not check_table:
        for page, raw, start, end, title in table_title_lines(doc):
            if is_toc_page(raw) or not _TOWN_THREE_PUBLIC_TABLE.search(title):
                continue
            refs.append({"page": page, "span": raw[start:end].strip(), "role": "三公经费决算表题"})
            note = _TABLE_NOTE.search(raw, end)
            if note:
                refs.append({"page": page, "span": raw[note.start():].strip(), "role": "三公经费表下注释"})
    issue = issue_at(rule, detail, 1, cover, 0, len(cover), severity="manual_review",
                     document_level=True, template_applicability="townwide_final_unconfirmed",
                     table_refs=refs, missing=[review["missing_basis"]], business_review=review)
    diagnostic = business_review_diagnostic(
        rule.code, review, reason_code="scope_unconfirmed", dimension="org_scope",
        section="镇级财政总决算公开表样或书面口径",
    )
    raise RuleDeferred(rule.code, detail=detail, partial_issues=[issue],
                       diagnostics=[diagnostic])


class CMM021_TableTitleNormative(Rule):
    code, severity = "CMM-021", "info"
    desc = "表名与规范表名一致（预/决算通用，清单 E-06）"

    def apply(self, doc: Document) -> List[Issue]:
        kind = report_kind(doc)
        if kind not in {"budget", "final"}:
            raise RuleNotApplicable(self.code, detail="文种未识别，规范表名无法确定")
        _defer_townwide_template(self, doc, kind, check_table=True)
        from src.services.template_anchor_checks import additional_anchor_issues
        extra, pending = additional_anchor_issues(self, doc, "normative_table")
        titles = table_title_lines(doc)
        if not titles:
            if pending: raise RuleDeferred(self.code, detail="；".join(pending), partial_issues=extra)
            if extra: return extra
            raise RuleNotApplicable(self.code, detail="未识别到表格页表题")
        if kind == "budget":
            scope = body_scope(doc) or subject_scope(doc)
            if scope not in {"department", "unit"}:
                raise RuleNotApplicable(self.code, detail="部门/单位口径未识别，预算表名前缀无法核对")
            prefix = "部门" if scope == "department" else "单位"
            names = [n.format(p=prefix) for n in _BUDGET_TABLE_NAMES]
            cores = _BUDGET_CORES
        else:
            names, cores = list(_FINAL_TABLE_NAMES), _FINAL_CORES
        # R-02/R-05：目录表题也是表名出现点；只扫表页会漏掉目录与正文
        # 不一致（E-06/A-05）。目录行去掉“七、”等中文序号后按同一规范比对。
        toc_titles: List[Tuple[int, str, int, int, str]] = []
        for toc_page, toc_text in iter_pages(doc, skip_toc=False):
            if not is_toc_page(toc_text):
                continue
            offset = 0
            for line in str(toc_text or "").split("\n"):
                start, offset = offset, offset + len(line) + 1
                norm = _title_norm(line)
                if norm.endswith("表") and re.search(r"(?:预算|决算)", norm) and len(norm) <= 64:
                    toc_titles.append((toc_page, toc_text, start, start + len(line), norm))
        titles = list(dict.fromkeys([*titles, *toc_titles]))
        mismatches: List[Tuple[int, str, int, int, str, str]] = []
        for page, text, start, end, norm in titles:
            body = re.sub(r"^[一二三四五六七八九十]+、", "", norm)
            # 目录条目常带阿拉伯序号（“1. 2024年预算单位…”），目录与表页需按同一口径比对。
            body = re.sub(r"^\d{1,2}[.．、]\s*", "", body)
            body = re.sub(r"^20\d{2}年度?", "", body)
            if kind == "budget" and prefix == "单位" and body.startswith("预算单位"):
                # 市级单位预算的官方表题为“预算单位××表”；与区级“单位××表”
                # 只差“预算”这一格式前缀，不构成清单 E-06 的表名错误。
                body = body[len("预算"):]
            index = next((i for i, core in reversed(list(enumerate(cores))) if core in _title_norm(body)), None)
            artifact = getattr(doc, "parse_artifact", None)
            if kind == "final" and artifact is not None:
                from src.services.fiscal_table_rules import NINE_TABLE_RULES
                codes = {t.table_code for t in artifact.table_fragments if t.page_number == page and t.table_code in NINE_TABLE_RULES}
                if len(codes) == 1:
                    index = list(NINE_TABLE_RULES).index(next(iter(codes)))
            if index is None:
                continue
            expected = names[index]
            if kind == "final" and index == 6:
                # D2：2022 年官方模板第七张表带“一般公共预算”，2023 年起去掉；
                # 年度事实来自 annual_final_template_facts.json。2022 年两种写法都
                # 接受（本批只移除按旧口径的误报，不新增反向报告）。
                annual = normative_three_public_table_name(
                    report_year(doc), body_scope(doc) or subject_scope(doc))
                if annual and body in {expected, annual}:
                    continue
                if annual:
                    expected = annual
            if kind == "final" and index == 8 and body in {"国有资本经营预算财政拨款支出决算表"}:
                continue  # 清单 A-06 写法，视为规范
            if body != expected:
                mismatches.append((page, text, start, end, body, expected))
        if not mismatches:
            if pending: raise RuleDeferred(self.code, detail="；".join(pending), partial_issues=extra)
            return extra
        page, text, start, end, body, expected = mismatches[0]
        detail = "；".join(f"“{b}”应为“{e}”" for _, _, _, _, b, e in mismatches[:4])
        more = f"等 {len(mismatches)} 张" if len(mismatches) > 4 else ""
        combined = [*extra, issue_at(
            self, f"表名与规范表名不一致：{detail}{more}。",
            page, text, start, end, severity="warn", checklist_item="E-06", occurrences=len(mismatches),
            locations=[{"page": p, "text": text[s:s + (e - s)], "start": s, "end": e}
                       for p, text, s, e, _b, _e in mismatches],
            table_refs=[{"page": p, "span": text[s:s + (e - s)], "role": "表题"}
                        for p, text, s, e, _b, _e in mismatches],
        )]
        if pending: raise RuleDeferred(self.code, detail="；".join(pending), partial_issues=combined)
        return combined


# ---------------------------------------------------------------------------
# CMM-022 科目编码
# ---------------------------------------------------------------------------

_ECONOMIC_BY_NAME = {re.sub(r"[（）()]", "", name): code for code, name in ECONOMIC_CODES.items()}


def _cell(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def table_code_rows(row: Sequence[Any]) -> List[Tuple[str, List[str], str]]:
    """从一行单元格中解析 (完整编码, 编码分段, 科目名称)，兼容分列“类/款/项”与双侧表。"""
    cells = [_cell(c) for c in row]
    out: List[Tuple[str, List[str], str]] = []
    index = 0
    while index < len(cells):
        cell = cells[index]
        if re.fullmatch(r"\d{3}", cell):
            segments = [cell]
            probe = index + 1
            while probe < len(cells) and len(segments) < 3 and re.fullmatch(r"\d{1,2}", cells[probe]):
                segments.append(cells[probe])
                probe += 1
            while probe < len(cells) and cells[probe] == "":
                probe += 1
            name = cells[probe] if probe < len(cells) else ""
            if name and re.search(f"[{CJK}]", name) and not re.fullmatch(r"[\d,.\-]+", name):
                out.append(("".join(segments), segments, name))
            index = probe + 1
            continue
        if re.fullmatch(r"\d{5}|\d{7}", cell):
            probe = index + 1
            while probe < len(cells) and cells[probe] == "":
                probe += 1
            name = cells[probe] if probe < len(cells) else ""
            if name and re.search(f"[{CJK}]", name):
                out.append((cell, [cell[:3], *re.findall(r"\d{2}", cell[3:])], name))
            index = probe + 1
            continue
        index += 1
    return out


class CMM022_SubjectCodeFormat(Rule):
    code, severity = "CMM-022", "warn"
    desc = "科目编码格式与名称匹配、表内编码不重复（预/决算通用，清单 B-04）"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        texts = list(doc.page_texts or [])
        doc_class_rows = {
            code for tables in (getattr(doc, "page_tables", None) or [])
            for table in tables or [] for row in table or []
            for code, segments, _ in table_code_rows(row) if len(segments) == 1
        }
        for page_index, tables in enumerate(getattr(doc, "page_tables", None) or []):
            text = str(texts[page_index] if page_index < len(texts) else "")
            code_tables = [[entry for row in table or [] for entry in table_code_rows(row)]
                           for table in tables or []]
            row_counts = Counter((tuple(segments), name) for table in code_tables for _, segments, name in table)
            occurrences: Dict[Tuple[Tuple[str, ...], str], int] = defaultdict(int)
            for table in code_tables:
                seen: Dict[str, str] = {}
                # 功能分类表的层级前缀：款/项编码前三位必须等于其上最近的“类”行。
                # 只在该前缀本身也作为类行出现在本材料的表里时才判（编码属于另一个
                # 已存在的类），避免没有类行或双栏表造成误报；不依赖科目字典。
                class_rows = doc_class_rows
                current_class = ""
                for code, segments, name in table:
                    if len(code) == 3 and len(segments) == 1:
                        current_class = code
                    key = (tuple(segments), name)
                    matches = self._locations(text, segments, name)
                    index = occurrences[key]
                    occurrences[key] += 1
                    if not matches:
                        continue
                    aligned = len(matches) == row_counts[key]
                    start, end = matches[index if aligned else 0]
                    if (len(code) in (5, 7) and current_class and code[:3] != current_class
                            and code[:3] in class_rows and not code.startswith("3")):
                        # 同一科目可能在本页重复刊印。仅在网格与逐字文本的次数一致时按顺序定位。
                        quote = unique_quote(text, start, end, max_len=320) if aligned else text[start:end]
                        issues.append(self._issue(
                            f"科目编码层级错位：“{code} {name}”位于“{current_class}”类下，"
                            f"但编码前三位为“{code[:3]}”，与所属类不一致（疑似编码误写，请对照原表核对）。",
                            {"page": page_index + 1, "pos": start, "checklist_item": "B-04"},
                            severity="warn", evidence_text=quote,
                        ))
                    if len(segments) > 1 and any(len(seg) == 1 for seg in segments[1:]):
                        fixed = " ".join([segments[0]] + [seg.zfill(2) for seg in segments[1:]])
                        issues.append(issue_at(
                            self, f"科目编码缺前导0：“{' '.join(segments)} {name}”应为“{fixed} {name}”。",
                            page_index + 1, text, start, end, severity="warn", checklist_item="B-04",
                        ))
                        continue
                    plain = re.sub(r"[（）()]", "", name)
                    expected = _ECONOMIC_BY_NAME.get(plain)
                    if expected and len(code) == 5 and code.startswith("3") and code[:3] != expected[:3]:
                        issues.append(issue_at(
                            self, f"经济分类科目编码类别与名称不匹配：“{' '.join(segments)} {name}”属于"
                            f"“{expected[:3]}”类（如 {expected[:3]} {expected[3:]}），编码类别写成了“{code[:3]}”。",
                            page_index + 1, text, start, end, severity="warn", checklist_item="B-04",
                        ))
                    previous = seen.get(code)
                    if previous is not None and previous != name:
                        issues.append(issue_at(
                            self, f"同一张表内科目编码重复：“{code}”同时对应“{previous}”与“{name}”。",
                            page_index + 1, text, start, end, severity="warn", checklist_item="B-04",
                        ))
                    seen.setdefault(code, name)
        return issues

    @staticmethod
    def _locations(text: str, segments: Sequence[str], name: str) -> List[Tuple[int, int]]:
        """优先核对全名。单元格折行时兼容同页中可定位的名称开头。"""
        code = r"(?<!\d)" + r"\s*".join(re.escape(seg) for seg in segments) + r"\s*"
        matches = list(re.finditer(code + r"\s*".join(map(re.escape, name)), text))
        if not matches:
            matches = list(re.finditer(code + r"\s*".join(map(re.escape, name[:4])), text))
        return [(match.start(), match.end()) for match in matches]


# ---------------------------------------------------------------------------
# CMM-023 章节模板
# ---------------------------------------------------------------------------

#: (清单条目, 章节名, 关键词正则, 适用口径)。关键词兼容各地模板常见写法（“职能/职责”“机构设置/
#: 单位构成”“国有资产占有/占用”），只在整份材料里一处都找不到时才报缺失。
_BUDGET_SECTIONS: Sequence[Tuple[str, str, str, Optional[str]]] = (
    ("A-03", "主要职能", r"主要职能|单位职责|部门职责|职能职责|主要职责", None),
    ("A-04", "机构设置", r"机构设置|单位构成|机构情况", None),
    ("A-01", "名词解释", r"名词解释", None),
    ("A-11", "政府采购预算情况", r"政府采购", None),
    ("A-12", "绩效目标设置情况", r"绩效目标|绩效管理", None),
    ("A-08", "国有资产占有使用情况", r"国有资产占有使用|国有资产占用|国有资产使用", None),
    ("A-01", "项目经费情况说明", r"项目经费情况说明", "department"),
)
_FINAL_SECTIONS: Sequence[Tuple[str, str, str, Optional[str]]] = (
    ("A-03", "主要职能", r"主要职能|单位职责|部门职责|主要职责", None),
    ("A-04", "机构设置/部门决算单位构成", r"机构设置|单位构成", None),
    ("A-01", "名词解释", r"名词解释", None),
    ("A-11", "国有资产占有使用情况", r"国有资产占有使用|国有资产占用|国有资产使用", None),
    ("A-12", "政府采购支出情况", r"政府采购", None),
)
_FINAL_PARTS: Sequence[Tuple[str, str]] = (
    ("第一部分", r"概况"), ("第二部分", r"决算表"), ("第三部分", r"决算情况说明|情况说明"), ("第四部分", r"名词解释"),
)


def _three_public_narrative_requirement(rule: Rule, doc: Document) -> Tuple[List[Issue], List[str]]:
    """普通部门和单位决算第三部分里的三公说明，与目录和决算表分开核对。"""
    from .final_sections import final_headings
    from src.services.structure_view import structure_view_for_document

    normative = normative_three_public_narrative_title(report_year(doc))
    if normative is None:
        return [], []
    title, basis = normative
    texts = doc.page_texts
    headings = final_headings(texts)
    if not {"part_two", "part_three"} <= {heading.kind for heading in headings}:
        return [], []
    three_public = [heading for heading in headings if heading.kind == "three_public"]
    if any(normalize_table_name(heading.title) == normalize_table_name(title.removeprefix("七、"))
           for heading in three_public):
        return [], []
    if len(three_public) == 1:
        heading = three_public[0]
        offset = sum(len(page) + 1 for page in texts[:heading.page - 1])
        start, stop = heading.start - offset, heading.body_start - offset
        original = texts[heading.page - 1][start:stop].strip()
        return [issue_at(rule, f"第三部分三公经费说明标题写为“{original}”，应为“{title}”。",
                         heading.page, texts[heading.page - 1], start, stop, severity="warn",
                         checklist_item="A-01", expected=title, actual=original,
                         template_basis=basis, three_public_requirement="nonstandard_title")], []
    if three_public:
        return [], []
    structure = structure_view_for_document(doc)
    start = next(heading for heading in headings if heading.kind == "part_three")
    end = next((heading for heading in headings if heading.kind == "glossary"), None)
    # 正文使用了另一种小节形式时，需要核对写法。表格和目录里的正文字样不供代用。
    body = "\n".join(texts)[start.body_start:end.start if end else None]
    if re.search(r"三\s*公|公务用车|因公出国|公务接待", body):
        return [], [f"第三部分有三公经费相关文字，但正文标题尚未定位，请核对是否已单列“{title}”"]
    if not structure["absence_check_ready"]:
        return [], [f"第三部分结构证据未齐，尚不能确认三公经费说明缺失：{title}"]
    # 用正文最后一个已定位的小节作缺段范围见证，不把封面作为缺段位置。
    previous = [heading for heading in headings if heading.kind != "part_two"
                and heading.start >= start.start and (end is None or heading.start < end.start)][-1]
    offset = sum(len(page) + 1 for page in texts[:previous.page - 1])
    return [issue_at(rule, f"第三部分决算情况说明缺少“{title}”及对应正文，请补充。",
                     previous.page, texts[previous.page - 1], previous.start - offset,
                     previous.body_start - offset, severity="warn", checklist_item="A-01",
                     expected=title, template_basis=basis, document_level=True,
                     three_public_requirement="missing_section")], []


class CMM023_SectionTemplate(Rule):
    code, severity = "CMM-023", "warn"
    desc = "报告结构与章节模板齐全（预/决算通用，清单 A-01/A-03/A-04/A-08/A-11/A-12）"

    def apply(self, doc: Document) -> List[Issue]:
        kind = report_kind(doc)
        if kind not in {"budget", "final"}:
            raise RuleNotApplicable(self.code, detail="文种未识别，章节模板无法确定")
        _defer_townwide_template(self, doc, kind, check_table=False)
        texts = list(doc.page_texts or [])
        if len(texts) < 4 or not any(str(t or "").strip() for t in texts):
            from src.services.template_anchor_checks import additional_anchor_issues
            extra, pending = additional_anchor_issues(self, doc, "normative_section")
            if pending: raise RuleDeferred(self.code, detail="；".join(pending), partial_issues=extra)
            if extra: return extra
            raise RuleNotApplicable(self.code, detail="材料页数过少或无文本层，章节结构由 BUD-001/V33-003 判定")
        body = compact("\n".join(str(t or "") for t in texts[1:]))
        scope = body_scope(doc) or subject_scope(doc)
        cover = str(texts[0] or "")
        first = next((ln for ln in cover.split("\n") if ln.strip()), "")
        issues: List[Issue] = []

        def _missing(item: str, message: str) -> None:
            issues.append(issue_at(self, message, 1, cover, 0, len(first), severity="warn",
                                   checklist_item=item, document_level=True))

        if len(texts) >= 8 and not any(is_toc_page(t) for t in texts[:6]):
            _missing("A-05", "报告缺少目录（目录缺失或空白）。")
        sections = _BUDGET_SECTIONS if kind == "budget" else _FINAL_SECTIONS
        for item, title, pattern, only_scope in sections:
            if only_scope and scope != only_scope:
                continue
            if not re.search(pattern, body):
                _missing(item, f"报告缺少“{title}”章节（标题及内容均未找到）。")
        if kind == "budget" and scope == "unit" and re.search(r"项目经费情况说明", body):
            page = next((i for i, t in enumerate(texts, 1) if "项目经费情况说明" in compact(t) and i > 1), None)
            if page:
                text = texts[page - 1]
                raw = text.find("项目经费")
                issues.append(issue_at(
                    self, "单位预算不应包含“项目经费情况说明”（该部分为部门预算专有内容）。",
                    page, text, max(raw, 0), max(raw, 0) + 8, severity="warn", checklist_item="A-01",
                ))
        if kind == "final":
            for part, pattern in _FINAL_PARTS:
                if not re.search(rf"{part}[^。；]{{0,60}}?(?:{pattern})", body):
                    _missing("A-01", f"报告缺少“{part}”（标题或“{part}”字样缺失）。")
        from src.services.template_anchor_checks import additional_anchor_issues
        extra, pending = additional_anchor_issues(self, doc, "normative_section")
        if kind == "final":
            standard, unresolved = _three_public_narrative_requirement(self, doc)
            if standard:
                expected = normalize_table_name(standard[0].location["expected"])
                extra = [issue for issue in extra if normalize_table_name(issue.location.get("expected", "")) != expected]
                issues.extend(standard)
            pending = list(dict.fromkeys([*pending, *unresolved]))
        issues.extend(extra)
        if pending: raise RuleDeferred(self.code, detail="；".join(pending), partial_issues=issues)
        return issues


# ---------------------------------------------------------------------------
# CMM-024 说明中的构成项加总
# ---------------------------------------------------------------------------

#: (总额正则, 构成项正则, 名称)。构成项只认同一维度的已知项目，避免把增减额、
#: 占比或“主要包括”的部分列举当作全部分项。
_COMPOSITION_UNITS = {"元": Decimal("0.0001"), "万元": Decimal(1), "亿元": Decimal(10000)}
_COMPOSITION_SUBTOTAL = r"(?:合计|共计|总计|共)"
_COMPOSITION_AMOUNT = rf"(?:{_COMPOSITION_SUBTOTAL}|计)?为?[:：]?(?:人民币)?"
_COMPOSITION_AMOUNT += r"(?P<number>(?:[^，,；;。]|(?<=\d)[，,](?=\d)){0,50}?)(?P<unit>万元|亿元|元)"
_COMPOSITION_ITEM_VALUE = rf"(?:{_COMPOSITION_AMOUNT}|(?P<unreadable>[^，,；;。]{{0,50}}))"
_VALID_COMPOSITION_AMOUNT_RE = re.compile(r"[+\-−＋－]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_INCOME_LABEL = (
    r"财政拨款收入|一般公共预算(?:财政)?拨款收入|一般公共预算收入|政府性基金(?:预算)?(?:财政)?拨款收入"
    r"|政府性基金预算收入|国有资本经营预算(?:财政)?(?:拨款)?收入|上级补助收入|事业收入|事业单位经营收入|经营收入"
    r"|附属单位上缴收入|其他收入|上年结转(?:收入)?|使用非财政拨款结余"
)
_JOINT_INCOME_SEPARATOR = r"(?:以及|和|及|与|、)"
_JOINT_INCOME_LABEL = rf"(?:{_INCOME_LABEL})(?:{_JOINT_INCOME_SEPARATOR}(?:{_INCOME_LABEL}))+(?={_COMPOSITION_SUBTOTAL})"
_FISCAL_INCOME_TYPES = ("一般公共预算", "政府性基金", "国有资本经营预算")
_COMPOSITIONS: Sequence[Tuple[re.Pattern[str], re.Pattern[str], str]] = (
    (
        re.compile(r"(?:本年收入合计|收入预算|收入总预算)" + _COMPOSITION_AMOUNT + r"[，,]?(?:其中|包括)[:：]"),
        re.compile(rf"(?P<label>{_JOINT_INCOME_LABEL}|{_INCOME_LABEL})" + _COMPOSITION_ITEM_VALUE),
        "收入构成",
    ),
    (
        re.compile(r"(?:本年支出合计|支出预算|支出总预算)" + _COMPOSITION_AMOUNT + r"[，,]?(?:其中|包括)[:：]"),
        re.compile(r"(?P<label>基本支出|项目支出|上缴上级支出|经营支出|对附属单位补助支出|结转下年)" + _COMPOSITION_ITEM_VALUE),
        "支出构成",
    ),
    (
        re.compile(r"财政拨款支出预算" + _COMPOSITION_AMOUNT + r"[^。]{0,60}?。?财政拨款支出预算中[，,]"),
        re.compile(r"(?P<label>一般公共预算拨款支出预算|政府性基金拨款支出预算|政府性基金预算拨款支出预算"
                   r"|国有资本经营预算拨款支出预算)" + _COMPOSITION_ITEM_VALUE),
        "财政拨款支出构成",
    ),
)
_NEXT_FISCAL_SECTION_RE = re.compile(r"财政拨款收入支出|主要内容")

#: 说明里“为0”常常省略单位（事业单位经营收入为0；政府性基金拨款支出预算为0）。
#: 单位随所在段落口径（万元），只对明确的零值补单位，非零缺单位仍按格式问题处理。
_ZERO_COMPOSITION_ITEM_RE = re.compile(
    rf"(?P<label>一般公共预算拨款支出预算|政府性基金(?:预算)?拨款支出预算"
    rf"|国有资本经营预算拨款支出预算|基本支出|项目支出|上缴上级支出|经营支出"
    rf"|对附属单位补助支出|结转下年|{_INCOME_LABEL})"
    r"\s*(?:为|是)\s*(?P<number>0(?:\.0+)?)\s*(?=[，,；;。]|$)"
)


class _ZeroAmountMatch:
    """把“为0”的文本片段包装成与正则 Match 同形的对象，供构成项加总复用。"""

    __slots__ = ("_text", "_start", "_end", "_data")

    def __init__(self, text: str, label: str, number: str, start: int, end: int) -> None:
        self._text = text
        self._start = start
        self._end = end
        self._data = {"label": label, "number": number, "unit": "万元"}

    def __getitem__(self, key):
        if key == 0:
            return self._text
        return self._data[key]

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._end

    def span(self, group=0):
        if group not in (0, None, "number"):
            return (self._start, self._end)
        number = self._data["number"]
        offset = self._text.find(number)
        if offset < 0:
            return (self._start, self._end)
        return (self._start + offset, self._start + offset + len(number))

    def group(self, *args):
        if not args or args[0] == 0:
            return self._text
        return self._data.get(args[0], "")


def _composition_value(match: re.Match[str]) -> Optional[Decimal]:
    raw = match["number"]
    if raw is None or not _VALID_COMPOSITION_AMOUNT_RE.fullmatch(raw):
        return None
    value = _dec(raw)
    return value * _COMPOSITION_UNITS[match["unit"]] if value is not None else None


def _composition_scope(label: str) -> frozenset[str]:
    fields = set()
    for name in re.split(_JOINT_INCOME_SEPARATOR, label):
        if name == "财政拨款收入":
            fields.update(_FISCAL_INCOME_TYPES)
        else:
            fields.add(next((kind for kind in _FISCAL_INCOME_TYPES if name.startswith(kind) and name.endswith("收入")),
                            "经营收入" if name == "事业单位经营收入" else name))
    return frozenset(fields)


_CompositionItem = Tuple[re.Match[str], Decimal]


def _composition_item_matches(
    segment: str, item_re: re.Pattern[str], invalid_amounts: List[str],
) -> Tuple[List[_CompositionItem], List[Tuple[_CompositionItem, List[_CompositionItem]]]]:
    items: Dict[frozenset[str], _CompositionItem] = {}
    # 先收“为0”的省略单位写法；单位按段落口径（万元）补足，值恒为 0。
    zero_matches = list(_ZERO_COMPOSITION_ITEM_RE.finditer(segment))
    for zero in zero_matches:
        before = segment[max(0, zero.start() - 4):zero.start()]
        if re.search(r"比|较|增加|减少|占", before):
            continue
        scope = _composition_scope(zero["label"])
        if scope in items and items[scope][1] != Decimal(0):
            invalid_amounts.append(zero.group(0))
            continue
        items.setdefault(
            scope,
            (_ZeroAmountMatch(zero.group(0), zero["label"], zero["number"], zero.start(), zero.end()),
             Decimal(0)),
        )
    # 主正则的“不可读金额”分支会把已识别的“为0”再抓一次；这些片段已按零处理，
    # 跳过其覆盖范围，避免把有效零值重复记成格式错误。
    zero_spans = [(item.start(), item.end()) for item in zero_matches]
    for match in item_re.finditer(segment):
        if any(start <= match.start() < end for start, end in zero_spans):
            continue
        before = segment[max(0, match.start() - 4):match.start()]
        if re.search(r"比|较|增加|减少|占", before):
            continue
        scope = _composition_scope(match["label"])
        value = _composition_value(match)
        if value is None or (scope in items and items[scope][1] != value):
            invalid_amounts.append(match[0])
            continue
        items.setdefault(scope, (match, value))
    # 财政拨款与三类拨款、联合列示与其明细分别处于两个层级。
    # 顶层只使用最大范围；互有交叉的两个合计无法直接相加。
    top = [scope for scope in items if not any(scope < other for other in items)]
    seen: set[str] = set()
    for scope in top:
        if seen & scope:
            invalid_amounts.append("构成范围重叠：" + items[scope][0]["label"])
        seen.update(scope)
    breakdowns = []
    for scope, parent in items.items():
        if len(scope) < 2:
            continue
        smaller = [child for child in items if child < scope]
        children = [child for child in smaller if not any(child < other for other in smaller)]
        if sum(map(len, children)) == len(scope) and frozenset().union(*children) == scope:
            breakdowns.append((parent, [items[child] for child in children]))
    return [items[scope] for scope in top], breakdowns


def _composition_diff_reportable(
    difference: Decimal, matches: Sequence[re.Match[str]], subject: str, deferred_notes: List[str],
) -> bool:
    tolerance = Decimal("0.01") + sum(display_half_unit(m["number"]) * _COMPOSITION_UNITS[m["unit"]] for m in matches)
    if difference > tolerance:
        return True
    # 亿元等粗单位的末位折算后可能达到几十万元。仅靠这一精度才能配平时保留原数供复核。
    if difference > _envelope(len(matches) - 1) and len({m["unit"] for m in matches}) > 1:
        figures = "、".join(f"{m['number']}{m['unit']}" for m in matches)
        deferred_notes.append(f"{subject}按列示金额（{figures}）相差{difference}万元，可能为取整误差，请核实未舍入金额。")
    return False


def _composition_table_bodies(doc: Document, pages: Mapping[int, str]) -> Dict[int, TablePageBody]:
    """只对含构成句线索的表格页回读原件，解析快照缺失时保留待核边界。"""
    if not pages or not doc.path:
        return {}
    import pdfplumber
    from pdfminer.pdfexceptions import PDFException

    layouts = {}
    try:
        with pdfplumber.open(doc.path) as pdf:
            for page, text in pages.items():
                if page > len(pdf.pages):
                    continue
                try:
                    layout = extract_table_page_body(pdf.pages[page - 1], text, doc.page_tables[page - 1])
                except (PDFException, ValueError, KeyError):
                    continue
                if layout is not None:
                    layouts[page] = layout
    except (OSError, PDFException, ValueError, KeyError):
        pass
    return layouts


class CMM024_CompositionSum(Rule):
    code, severity = "CMM-024", "warn"
    desc = "说明中总额与所列构成项加总一致（预/决算通用，清单 C-10）"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        deferred_notes: List[str] = []
        # 金额格式错误由 CMM-010 报告。逐字替换标点，保持原文偏移。
        amount_patterns = tuple(pattern for total_re, item_re, _ in _COMPOSITIONS for pattern in (total_re, item_re))
        mixed_pages = {
            page: text for page, text in iter_pages(doc) if page_has_table(doc, page - 1)
            and re.search(r"(?:其中|包括)[:：]|财政拨款支出预算中", compact(text))
        }
        table_bodies = _composition_table_bodies(doc, mixed_pages)
        edge_numbers: Dict[int, List[Tuple[int, int]]] = {}
        flat_pages = [
            (page, text, normalize_amount_punctuation(flat), positions)
            for page, text, flat, positions in _list_body_pages(
                doc, edge_numbers, additional_body_patterns=amount_patterns, continuation_patterns=amount_patterns,
                table_bodies=table_bodies,
            )
        ]
        heads_by_page: Dict[int, List[Tuple[re.Match[str], re.Pattern[str], str]]] = {}
        for idx, (page, _, flat, _) in enumerate(flat_pages):
            head_text = flat
            if idx + 1 < len(flat_pages):
                next_page, _, next_flat, _ = flat_pages[idx + 1]
                if next_page == page + 1 and not page_has_table(doc, page - 1) and not page_has_table(doc, page):
                    # 总额标签、金额或引出词都可能在物理分页处断开。只借相邻可读页的页首识别句头。
                    head_text = normalize_amount_punctuation(flat + next_flat[:160])
            heads_by_page[page] = sorted(
                ((match, item_re, label) for total_re, item_re, label in _COMPOSITIONS
                 for match in total_re.finditer(head_text) if match.start() < len(flat)),
                key=lambda item: item[0].start(),
            )
        first_head_by_page = {page: heads[0][0].start() for page, heads in heads_by_page.items() if heads}
        for idx, (page, text, flat, positions) in enumerate(flat_pages):
            layout = table_bodies.get(page)
            if page in mixed_pages and layout is None:
                raw = normalize_amount_punctuation(compact(text))
                if heads_by_page[page] or any(total_re.search(raw) for total_re, _, _ in _COMPOSITIONS):
                    deferred_notes.append(f"第{page}页存在表文混排，原件几何与正文快照无法可靠对应，请人工核对完整构成。")
                    continue
            for head, item_re, label in heads_by_page[page]:
                ambiguous = _ambiguous_list_number(flat_pages[idx:idx + 2], head.span("number"), edge_numbers)
                if ambiguous:
                    deferred_notes.append(f"第{page}页{label}总额待核：{ambiguous}。")
                    continue
                total = _composition_value(head)
                if total is None:
                    deferred_notes.append(f"第{page}页{label}总额“{head['number']}{head['unit']}”格式无效，请人工核对。")
                    continue
                crosses_page = head.end() > len(flat)
                body_idx = idx + int(crosses_page)
                body_start = head.end() - (len(flat) if crosses_page else 0)
                body_page, body_text, body_flat, body_pos = flat_pages[body_idx]
                # 下一组缺少前置句号或自身句头跨页时，仍以其总额的原始起点截断当前列表。
                next_head = next((m.start() for m, _, _ in heads_by_page[body_page] if m.start() >= body_start), -1)
                stops = [body_flat.find("。", body_start), next_head]
                fiscal_stop = _NEXT_FISCAL_SECTION_RE if label == "财政拨款支出构成" else None
                boundary = fiscal_stop.search(body_flat, body_start) if fiscal_stop else None
                if boundary:
                    stops.append(boundary.start())
                stop_end = min((stop for stop in stops if stop >= 0), default=None)
                if layout is not None:
                    raw_end = positions[stop_end] if stop_end is not None else len(text)
                    if any(positions[head.start()] < boundary <= raw_end for boundary in layout.boundaries):
                        deferred_notes.append(f"第{page}页{label}正文在表格边界中断，请人工核对分项金额。")
                        continue
                slices = [(body_page, body_text, body_flat[body_start:stop_end], list(body_pos[body_start:stop_end]))]
                terminated = stop_end is not None
                if not terminated:
                    cont_slices, terminated = _next_page_continuation_slices(
                        doc, flat_pages, body_idx, normalize_punct=True, stop_re=fiscal_stop,
                        stop_at_by_page=first_head_by_page,
                    )
                    slices.extend(cont_slices)
                # 原页分隔点两侧的数字齐全后，才能判断全角逗号或小数点的作用。
                segment = normalize_amount_punctuation("".join(sl[2] for sl in slices))
                invalid_amounts: List[str] = []
                matched_items, breakdowns = _composition_item_matches(segment, item_re, invalid_amounts)
                if invalid_amounts:
                    # 错位千分位、多个小数点不具有可靠数值；跳过整组，避免按不完整的分项加总。
                    deferred_notes.append(f"第{page}页{label}分项金额格式无效，请人工核对：{'、'.join(invalid_amounts)}。")
                    continue
                operands = list(matched_items)
                for parent_item, child_items in breakdowns:
                    operands.extend([parent_item, *child_items])
                ambiguous = next((
                    detail for match, _ in operands
                    if (detail := _ambiguous_list_number(slices, match.span("number"), edge_numbers))
                ), "")
                if ambiguous:
                    deferred_notes.append(f"第{page}页{label}分项金额待核：{ambiguous}。")
                    continue
                if not matched_items:
                    continue
                subtotal = sum((value for _, value in matched_items), Decimal("0"))
                if not terminated:
                    deferred_notes.append(
                        f"第{page}页{label}未确认结束（存在续页未读到正文或表格插页的可能，"
                        f"已读{len(matched_items)}项合计{subtotal}万元），请人工核对完整构成"
                    )
                    continue
                # 明细齐全才另核其直接上级。原文只举部分子项时，不能据此报告子合计差额。
                for (parent, amount), children in breakdowns:
                    child_sum = sum(v for _, v in children)
                    matches = [parent, *(m for m, _ in children)]
                    if not _composition_diff_reportable(abs(child_sum - amount), matches,
                                                        f"第{page}页起{parent['label']}明细", deferred_notes):
                        continue
                    pages, refs = _list_item_refs(slices, [m.span() for m in matches], role="跨页构成项",
                                                  include_single_page=True)
                    if not refs:
                        deferred_notes.append(f"{parent['label']}明细差额无法定位，请人工核对。")
                        continue
                    ref = refs[0]
                    src = next(sl[1] for sl in slices if sl[0] == ref["page"])
                    start = src.index(ref["span"])
                    issues.append(issue_at(
                        self, f"{parent['label']}明细加总不一致：列示{amount}万元，明细合计{child_sum}万元，"
                        f"相差{abs(child_sum - amount)}万元。", ref["page"], src, start, start + len(ref["span"]),
                        severity="warn", checklist_item="C-10", expected=str(amount), actual=str(child_sum),
                        pages=pages, table_refs=refs,
                    ))
                if len(matched_items) < 2 and not re.search(_JOINT_INCOME_SEPARATOR, matched_items[0][0]["label"]):
                    continue
                if not _composition_diff_reportable(abs(subtotal - total), [head, *(m for m, _ in matched_items)],
                                                    f"第{page}页起{label}", deferred_notes):
                    continue
                involved_pages, refs = _list_item_refs(
                    slices, [match.span() for match, _ in matched_items], role="跨页构成项",
                    include_single_page=crosses_page,
                )
                start, end = flat_span(positions, head.start(), min(head.end(), len(flat)))
                listing = "、".join(f"{match['label']}{value}万元" for match, value in matched_items[:6])
                amount_end = head.end("unit")
                amount_crosses = amount_end > len(flat)
                head_refs = [_slice_ref(page, text, positions, head.start(), min(amount_end, len(flat)),
                                        role="总额句", short_fragment=amount_crosses)]
                if amount_crosses:
                    head_refs.append(_slice_ref(body_page, body_text, body_pos, 0, amount_end - len(flat),
                                                role="总额句", short_fragment=True))
                refs = [ref for ref in head_refs if ref] + refs
                if layout is not None:
                    # 用唯一的原文引文认证来源，红框只定位实际参与加总的数字。
                    body_refs = [_slice_ref(page, text, positions, *head.span("number"),
                                            role="正文总额", short_fragment=True)]
                    body_refs.extend(
                        _slice_ref(page, text, slices[0][3], *match.span("number"),
                                   role="正文分项金额", short_fragment=True)
                        for match, _ in matched_items if match.start() < len(slices[0][2])
                    )
                    refs = [ref for ref in body_refs if ref] + [ref for ref in refs if ref["page"] != page]
                extra_loc: Dict[str, Any] = {}
                if crosses_page or len(involved_pages) > 1:
                    extra_loc["pages"] = sorted({page, *involved_pages})
                if refs:
                    extra_loc["table_refs"] = refs
                issues.append(issue_at(
                    self, f"{label}加总不一致：总额{total}万元，所列分项（{listing}）合计{subtotal}万元，"
                    f"相差{abs(subtotal - total)}万元。",
                    page, text, start, end, severity="warn", checklist_item="C-10",
                    expected=str(total), actual=str(subtotal),
                    **extra_loc,
                ))
        if deferred_notes:
            raise RuleDeferred(self.code, detail="；".join(deferred_notes), partial_issues=issues)
        return issues


# ---------------------------------------------------------------------------
# CMM-025 绩效项目数为 0 时金额应为 0
# ---------------------------------------------------------------------------

_PERF_ZERO_RE = re.compile(
    r"(?P<what>(?:编报绩效目标|绩效跟踪评价|绩效自评|绩效评价)[^，,；;。]{0,12}?)项目\s*0\s*个[，,、]?\s*"
    r"(?:共计|合计)?涉及(?:项目)?(?:预算)?(?:金额|资金)\s*" + _AMOUNT + r"\s*万元"
)


class CMM025_PerformanceZeroCount(Rule):
    code, severity = "CMM-025", "warn"
    desc = "绩效项目数为0时涉及金额应为0（预/决算通用，清单决算 B-09）"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        for page, text in iter_pages(doc):
            flat, positions = page_flat(doc, page, text)
            for match in _PERF_ZERO_RE.finditer(flat):
                amount = _dec(match.group(2))
                if amount is None or amount == 0:
                    continue
                start, end = flat_span(positions, match.start(), match.end())
                issues.append(issue_at(
                    self, f"绩效数量与金额逻辑矛盾：{match.group('what')}项目为0个，涉及金额却为{amount}万元。",
                    page, text, start, end, severity="warn", checklist_item="B-09",
                ))
        return issues


__all__ = [
    "CMM020_ShareSum",
    "CMM021_TableTitleNormative",
    "CMM022_SubjectCodeFormat",
    "CMM023_SectionTemplate",
    "CMM024_CompositionSum",
    "CMM025_PerformanceZeroCount",
    "ECONOMIC_CODES",
    "table_code_rows",
]
