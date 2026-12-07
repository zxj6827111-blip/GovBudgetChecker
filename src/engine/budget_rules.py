from __future__ import annotations

from decimal import Decimal
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from rapidfuzz import fuzz

from .rules_v33 import (
    Document,
    Issue,
    Rule,
    normalize_text,
    parse_number,
    _resolve_fiscal_year,
    _txt_fund_merged_pages,
    _txt_fund_page_for,
)
from .amount_math import (
    classify_amount_diff,
    classify_display_conversion,
    compute_dynamic_envelope,
    normalize_amount_to_wan,
    wan_scale,
)
from .rule_policy import (
    AMOUNT_TOLERANCE_WAN,
    amount_difference_exceeds_policy,
    percentage_difference_exceeds_policy,
)
from .rule_outcome import (
    RuleDeferred,
    RuleNotApplicable,
    RuleOutcomeSignal,
    STATUS_INSUFFICIENT_DATA,
)
from src.utils.narration import merge_soft_wrapped_lines
from .field_extractor import (
    STATUS_MISSING_COLUMN,
    STATUS_OUT_OF_BOUNDS,
    STATUS_VALID,
    STATUS_ZERO,
    StrictValue,
    extract_row_strict,
    find_column_index,
    parse_strict_cell,
)


# Require both sides to be non-digit so numeric amounts like 20765.62
# are not misread as year 2076.
_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?:\s*\u5e74)?(?!\d)")
_YEAR_SHORT_RE = re.compile(r"(?<![.,．\d])(\d{2})(?=\s*\u5e74)")
_YEAR_SHORT_HINT_RE = re.compile(
    r"(?<!\d)(\d{2})(?=\s*(?:\u5e74|\u5e74\u5ea6|\u9884\u7b97|\u51b3\u7b97|budget|final|settlement|accounts))",
    re.I,
)

_SECTION_TOKENS: List[Tuple[str, Sequence[str]]] = [
    ("BUD-SEC-001", ("\u9884\u7b97\u7f16\u5236\u8bf4\u660e",)),
    ("BUD-SEC-002", ("\u5176\u4ed6\u76f8\u5173\u60c5\u51b5\u8bf4\u660e",)),
    ("BUD-SEC-003", ("\u4e09\u516c", "\u9884\u7b97", "\u8bf4\u660e")),
    ("BUD-SEC-004", ("\u673a\u5173\u8fd0\u884c\u7ecf\u8d39\u9884\u7b97",)),
]

_PLACEHOLDER_PATTERNS: List[re.Pattern[str]] = [
    # Match placeholders like XXXXX even when adjacent to Chinese text.
    re.compile(r"(?<![A-Za-z0-9])[Xx]{2,}(?![A-Za-z0-9])"),
    re.compile(r"Ｘ{2,}"),
    re.compile(r"[×✕]{2,}"),
    re.compile(r"\bTBD\b", re.I),
    re.compile(r"\bN/?A\b", re.I),
    re.compile(r"\{\s*\u5355\u4f4d\s*\}"),
    re.compile(r"\{\s*\u90e8\u95e8\s*\}"),
    re.compile(r"\u5f85\u586b\u5199"),
    re.compile(r"\u8bf7\u586b\u5199"),
    re.compile(r"\(\s*\u5f85A\s*\)"),
    re.compile(r"\(\s*\u7565\s*\)"),
    # Repeated punctuation often appears in unfinished template text.
    re.compile(r"(?:\.{3,}|\u2026{2,}|\u3002{3,}|\u00b7{3,})"),
]

_YEAR_WHITELIST_TOKENS = (
    "\u622a\u81f3",
    "\u7acb\u9879\u4f9d\u636e",
    "\u4efb\u52a1\u4e66",
    "\u4f9d\u636e",
    "\u6587\u4ef6",
)

_YEAR_TARGET_LINE_TOKENS = (
    "\u9884\u7b97",
    "\u51b3\u7b97",
    "\u76ee\u5f55",
    "\u62a5\u544a",
    "\u8868",
)

_EMPTY_TABLE_NOTE_TOKEN = "\u672c\u8868\u4e3a\u7a7a\u8868"
_EMPTY_TABLE_EXPECTED_PHRASES: Dict[str, str] = {
    "BUD_T6": "\u65e0\u653f\u5e9c\u6027\u57fa\u91d1\u9884\u7b97\u8d22\u653f\u62e8\u6b3e\u5b89\u6392",
    "BUD_T7": "\u65e0\u56fd\u6709\u8d44\u672c\u7ecf\u8425\u9884\u7b97\u8d22\u653f\u62e8\u6b3e\u5b89\u6392",
    "BUD_T9": "\u65e0\u8d22\u653f\u62e8\u6b3e\u4e09\u516c\u7ecf\u8d39\u9884\u7b97\u5b89\u6392",
}
_EMPTY_TABLE_NOTE_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "BUD_T6": ("\u653f\u5e9c\u6027\u57fa\u91d1", "\u57fa\u91d1\u9884\u7b97"),
    "BUD_T7": ("\u56fd\u6709\u8d44\u672c\u7ecf\u8425", "\u56fd\u6709\u8d44\u672c"),
    "BUD_T9": ("\u4e09\u516c", "\u56e0\u516c\u51fa\u56fd", "\u516c\u52a1\u63a5\u5f85", "\u516c\u52a1\u7528\u8f66"),
}
_EMPTY_TABLE_NOTE_TOKENS: Tuple[str, ...] = (
    "\u672c\u8868\u4e3a\u7a7a\u8868",
    "\u65e0\u6b64\u9879\u8d44\u91d1\u5b89\u6392",
    "\u65e0\u6570\u636e",
    "\u6545\u672c\u8868\u65e0\u6570\u636e",
    "\u672a\u5b89\u6392",
    "\u4e0d\u5b58\u5728",
)

_PERFORMANCE_LINE_RE = re.compile(r"\u7ee9\u6548\u76ee\u6807[^\n\uff1b;\u3002]{0,180}")
_PERFORMANCE_COUNT_RE = re.compile(r"(\d+)\s*\u4e2a(?:\u9879\u76ee)?")
_PERFORMANCE_AMOUNT_RE = re.compile(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(\u4ebf\u5143|\u4e07\u5143|\u5143)")


BUDGET_TABLE_SPECS: List[Dict[str, Any]] = [
    {
        "key": "BUD_T1",
        "aliases": [
            "\u90e8\u95e8\u8d22\u52a1\u6536\u652f\u9884\u7b97\u603b\u8868",
            "\u9884\u7b97\u5355\u4f4d\u8d22\u52a1\u6536\u652f\u9884\u7b97\u603b\u8868",
            "\u8d22\u52a1\u6536\u652f\u9884\u7b97\u603b\u8868",
            "部门预算收支总表",
            "部门收支总体情况表",
            "收支总表",
            "单位收支预算总表",
            "部门收支预算总表",
            "收支预算总表",
        ],
    },
    {
        "key": "BUD_T2",
        "aliases": [
            "\u90e8\u95e8\u6536\u5165\u9884\u7b97\u603b\u8868",
            "\u9884\u7b97\u5355\u4f4d\u6536\u5165\u9884\u7b97\u603b\u8868",
            "\u6536\u5165\u9884\u7b97\u603b\u8868",
        ],
    },
    {
        "key": "BUD_T3",
        "aliases": [
            "\u90e8\u95e8\u652f\u51fa\u9884\u7b97\u603b\u8868",
            "\u9884\u7b97\u5355\u4f4d\u652f\u51fa\u9884\u7b97\u603b\u8868",
            "\u652f\u51fa\u9884\u7b97\u603b\u8868",
        ],
    },
    {
        "key": "BUD_T4",
        "aliases": [
            "\u90e8\u95e8\u8d22\u653f\u62e8\u6b3e\u6536\u652f\u9884\u7b97\u603b\u8868",
            "\u9884\u7b97\u5355\u4f4d\u8d22\u653f\u62e8\u6b3e\u6536\u652f\u9884\u7b97\u603b\u8868",
            "\u8d22\u653f\u62e8\u6b3e\u6536\u652f\u9884\u7b97\u603b\u8868",
        ],
    },
    {
        "key": "BUD_T5",
        "aliases": [
            "\u90e8\u95e8\u4e00\u822c\u516c\u5171\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
            "\u9884\u7b97\u5355\u4f4d\u4e00\u822c\u516c\u5171\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
            "\u4e00\u822c\u516c\u5171\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
        ],
    },
    {
        "key": "BUD_T6",
        "aliases": [
            "\u90e8\u95e8\u653f\u5e9c\u6027\u57fa\u91d1\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
            "\u9884\u7b97\u5355\u4f4d\u653f\u5e9c\u6027\u57fa\u91d1\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
            "\u653f\u5e9c\u6027\u57fa\u91d1\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
        ],
    },
    {
        "key": "BUD_T7",
        "aliases": [
            "\u90e8\u95e8\u56fd\u6709\u8d44\u672c\u7ecf\u8425\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
            "\u9884\u7b97\u5355\u4f4d\u56fd\u6709\u8d44\u672c\u7ecf\u8425\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
            "\u56fd\u6709\u8d44\u672c\u7ecf\u8425\u9884\u7b97\u652f\u51fa\u529f\u80fd\u5206\u7c7b\u9884\u7b97\u8868",
        ],
    },
    {
        "key": "BUD_T8",
        "aliases": [
            "\u90e8\u95e8\u4e00\u822c\u516c\u5171\u9884\u7b97\u57fa\u672c\u652f\u51fa\u90e8\u95e8\u9884\u7b97\u7ecf\u6d4e\u5206\u7c7b\u9884\u7b97\u8868",
            "\u9884\u7b97\u5355\u4f4d\u4e00\u822c\u516c\u5171\u9884\u7b97\u57fa\u672c\u652f\u51fa\u90e8\u95e8\u9884\u7b97\u7ecf\u6d4e\u5206\u7c7b\u9884\u7b97\u8868",
            "\u4e00\u822c\u516c\u5171\u9884\u7b97\u57fa\u672c\u652f\u51fa\u90e8\u95e8\u9884\u7b97\u7ecf\u6d4e\u5206\u7c7b\u9884\u7b97\u8868",
        ],
    },
    {
        "key": "BUD_T9",
        "aliases": [
            "\u90e8\u95e8\u201c\u4e09\u516c\u201d\u7ecf\u8d39\u548c\u673a\u5173\u8fd0\u884c\u7ecf\u8d39\u9884\u7b97\u8868",
            "\u5355\u4f4d\u201c\u4e09\u516c\u201d\u7ecf\u8d39\u548c\u673a\u5173\u8fd0\u884c\u7ecf\u8d39\u9884\u7b97\u8868",
            "\u4e09\u516c\u7ecf\u8d39\u548c\u673a\u5173\u8fd0\u884c\u7ecf\u8d39\u9884\u7b97\u8868",
        ],
    },
]

_TABLE_NAME_BY_KEY: Dict[str, str] = {
    spec["key"]: str(spec["aliases"][0]) for spec in BUDGET_TABLE_SPECS
}

_BUDGET_TABLE_TITLE_NORMS: Tuple[str, ...] = tuple(
    sorted(
        {
            normalize_text(alias)
            for spec in BUDGET_TABLE_SPECS
            for alias in spec.get("aliases", [])
            if alias
        },
        key=len,
        reverse=True,
    )
)
_SUPPLEMENTAL_BUDGET_TABLE_TITLE_NORMS: Tuple[str, ...] = tuple(
    sorted(
        {
            normalize_text(title)
            for title in (
                "政府采购预算表",
                "部门政府采购预算表",
                "预算单位政府采购预算表",
                "政府采购预算明细表",
                "政府采购计划表",
                "部门整体支出绩效目标表",
                "重点项目支出绩效目标表",
                "绩效目标表",
            )
        },
        key=len,
        reverse=True,
    )
)


def _table_norm_aliases() -> Dict[str, List[str]]:
    return {
        spec["key"]: [normalize_text(alias) for alias in spec["aliases"]]
        for spec in BUDGET_TABLE_SPECS
    }


def _numbers_in_row(row: Sequence[Any]) -> List[float]:
    vals: List[float] = []
    for cell in row:
        v = parse_number(cell)
        if v is not None:
            vals.append(v)
    return vals


def _row_text(row: Sequence[Any]) -> str:
    return "".join(str(c or "") for c in row)


def _table_display_name(table_key: str) -> str:
    return _TABLE_NAME_BY_KEY.get(table_key, table_key)


def _unique_pages(*values: Any) -> List[int]:
    pages: List[int] = []
    seen = set()
    for value in values:
        if value is None:
            continue
        try:
            page = int(value)
        except (TypeError, ValueError):
            continue
        if page <= 0 or page in seen:
            continue
        seen.add(page)
        pages.append(page)
    return pages


def _make_location_ref(
    *,
    role: Optional[str] = None,
    page: Optional[int] = None,
    table: Optional[str] = None,
    section: Optional[str] = None,
    row: Optional[str] = None,
    field: Optional[str] = None,
    code: Optional[str] = None,
    subject: Optional[str] = None,
    value: Optional[float] = None,
) -> Dict[str, Any]:
    ref: Dict[str, Any] = {}
    if role:
        ref["role"] = role
    if page:
        ref["page"] = page
    if table:
        ref["table"] = table
    if section:
        ref["section"] = section
    if row:
        ref["row"] = row
    if field:
        ref["field"] = field
    if code:
        ref["code"] = code
    if subject:
        ref["subject"] = subject
    if value is not None:
        ref["value"] = value
    return ref


def _make_cross_table_location(
    *refs: Dict[str, Any],
    field: Optional[str] = None,
    row: Optional[str] = None,
) -> Dict[str, Any]:
    valid_refs = [ref for ref in refs if ref]
    location: Dict[str, Any] = {}

    pages = _unique_pages(*(ref.get("page") for ref in valid_refs))
    if len(pages) == 1:
        location["page"] = pages[0]
    elif pages:
        location["pages"] = pages

    tables: List[str] = []
    seen_tables = set()
    for ref in valid_refs:
        table = str(ref.get("table") or "").strip()
        if not table or table in seen_tables:
            continue
        seen_tables.add(table)
        tables.append(table)

    if tables:
        location["table"] = " / ".join(tables)
    if row:
        location["row"] = row
    if field:
        location["field"] = field
    if valid_refs:
        location["table_refs"] = valid_refs
    return location


_YEAR_AMOUNT_SUFFIX_RE = re.compile(r"^\s*(?:\.\d+|,\d{3}|万元|亿元|元|%|％|万|亿)")


def _year_match_is_amount(text: str, start: int, end: int) -> bool:
    """判断 20xx 是否只是金额的一部分，而不是年份。

    真实材料里 ``2000万元``、``2000.50元``、``1.2000万元`` 都曾被
    当成 2000 年，导致 BUD-003 误报。年份后面通常跟“年/年度”，
    金额后面跟单位或小数/千分位，因此只在金额语境下排除。
    """
    if start > 1 and text[start - 1] in ".,．" and text[start - 2].isdigit():
        return True
    suffix = text[end:end + 12]
    # “2023.00年”是年度写成了两位小数，不是金额；仍按年份处理。
    if re.match(r"\.\d+\s*年", suffix):
        return False
    return bool(_YEAR_AMOUNT_SUFFIX_RE.match(suffix))


def _extract_year_candidates(text: str) -> List[int]:
    years: List[int] = []
    if not text:
        return years

    for match in _YEAR_RE.finditer(text):
        year = int(match.group(1))
        if not (2000 <= year <= 2099):
            continue
        if _year_match_is_amount(text, *match.span(1)):
            continue
        years.append(year)

    for match in _YEAR_SHORT_RE.finditer(text):
        year = 2000 + int(match.group(1))
        if 2000 <= year <= 2099:
            years.append(year)

    return years


def _line_contains_budget_table_title(line: str) -> bool:
    normalized_line = normalize_text(line or "")
    if not normalized_line:
        return False
    if ("\u9884\u7b97\u8868" in (line or "")) or ("\u9884\u7b97\u603b\u8868" in (line or "")):
        return True
    return any(alias_norm and alias_norm in normalized_line for alias_norm in _BUDGET_TABLE_TITLE_NORMS)


def _is_toc_page(text: str) -> bool:
    if not text:
        return False
    normalized = normalize_text(text)
    head_norm = normalize_text("\n".join(text.splitlines()[:12]))
    if "\u76ee\u5f55" in head_norm:
        return True
    if ("\u76ee\u5f55" in normalized) and (
        normalized.count("\u9884\u7b97\u8868") >= 3 or normalized.count("\u8868") >= 8
    ):
        return True
    return False


def _line_for_span(text: str, start: int, end: int) -> str:
    left = text.rfind("\n", 0, start)
    right = text.find("\n", end)
    if left < 0:
        left = 0
    else:
        left += 1
    if right < 0:
        right = len(text)
    return text[left:right].strip()


def _snippet(text: str, start: int, end: int, radius: int = 24) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    return text[left:right]


_TOC_LEADER_LINE_RE = re.compile(
    r"^\s*(?:\d+[\.、]?)?\s*.+(?:\.{3,}|\u2026{2,}|\u3002{3,}|\u00b7{3,})\s*\d+\s*$"
)


def _is_toc_leader_line(line: str) -> bool:
    if not line:
        return False
    if not _TOC_LEADER_LINE_RE.search(line):
        return False
    return any(token in line for token in ("\u8868", "\u7ae0", "\u76ee\u5f55", "\u8bf4\u660e"))


def _is_target_year_line(line: str) -> bool:
    return any(token in line for token in _YEAR_TARGET_LINE_TOKENS)


#: 发文字号里的年份（「沪委发〔2019〕12号」，原件常把括号混排成「(2019]」）。
_DOCUMENT_NUMBER_YEAR_RE = re.compile(r"[\(（\[〔【]\s*(?:19|20)\d{2}\s*[\)）\]〕】]\s*第?\s*\d+\s*号")
#: 书名号内是引用文件的名称；行首的「…》」是上一行书名的后半截。
_CITATION_TITLE_RE = re.compile(r"《[^》]*(?:》|$)|^[^《]*》")


def _strip_citation_years(line: str) -> str:
    """引用政策的文号与书名中的年份不是报告年度。"""
    return _CITATION_TITLE_RE.sub("", _DOCUMENT_NUMBER_YEAR_RE.sub("", line))


def _largest_table_on_page(tables: Sequence[Sequence[Sequence[Any]]]) -> Optional[List[List[str]]]:
    if not tables:
        return None

    def _score(tb: Sequence[Sequence[Any]]) -> Tuple[int, int]:
        rows = len(tb)
        non_empty = 0
        for row in tb:
            for c in row:
                if str(c or "").strip():
                    non_empty += 1
        return (rows, non_empty)

    largest = max(tables, key=_score)
    return [[str(c or "").strip() for c in row] for row in largest]


# ---------------------------------------------------------------------------
# ZC-02（SYS-02）：目标表按表种语义绑定，删除"本页最大表"选择。
# 每个预算表种给出内容签名词：签名是表内容（表头/行标签）层面的证据，
# 与页级表题锚（find_budget_anchors）互补。同页多表时按签名命中数选择；
# 无任何证据或并列时 fail-closed 返回 None（转未完成），不猜最大表。
# ---------------------------------------------------------------------------
#: 签名词与 BUDGET_TABLE_SPECS 的表种编号严格对齐（AC-02：此前 T6—T9
#: 整体错位一格，T9 被写成"国有资本经营"，同页放三公表+国资表时
#: 国资表按签名胜出并被当作三公表取数）。
_BUDGET_TABLE_SIGNATURES: Dict[str, Tuple[str, ...]] = {
    "BUD_T1": ("收入总计", "支出总计", "收入预算", "支出预算"),
    "BUD_T2": ("本年收入合计", "财政拨款收入", "事业收入", "上年结转"),
    "BUD_T3": ("本年支出合计", "基本支出", "项目支出", "财政拨款支出"),
    "BUD_T4": ("财政拨款收支", "财政拨款收入", "财政拨款支出", "年初结转和结余"),
    "BUD_T5": ("科目编码", "功能分类", "类", "款", "项"),
    # T6 = 政府性基金预算支出功能分类预算表
    "BUD_T6": ("政府性基金", "基金预算"),
    # T7 = 国有资本经营预算支出功能分类预算表
    "BUD_T7": ("国有资本经营", "国有资本"),
    # T8 = 一般公共预算基本支出经济分类预算表
    "BUD_T8": ("经济分类", "工资福利支出", "商品和服务支出", "对个人和家庭的补贴"),
    # T9 = "三公"经费和机关运行经费预算表
    "BUD_T9": ("三公", "因公出国", "公务用车", "公务接待", "机关运行经费"),
}

#: 续表身份校验的最小证据：列数一致，且表头文本重合或数据行延续
_CONTINUATION_MIN_OVERLAP = 0.6


def _table_signature_score(rows: Sequence[Sequence[Any]], table_key: str) -> int:
    """按表种签名词给表内容打分。"""
    tokens = _BUDGET_TABLE_SIGNATURES.get(table_key)
    if not tokens or not rows:
        return 0
    text = "".join(
        str(cell or "").strip() for row in rows[:6] for cell in row if str(cell or "").strip()
    )
    return sum(1 for token in tokens if token in text)


def _alias_to_table_key() -> Dict[str, str]:
    """表题别名（归一化）→ 表种 key。"""
    mapping: Dict[str, str] = {}
    for spec in BUDGET_TABLE_SPECS:
        key = str(spec["key"])
        for alias in spec.get("aliases", []):
            normalized = normalize_text(alias)
            if normalized:
                mapping[normalized] = key
    return mapping


def _page_introduces_different_table(
    doc: Document, page_number: int, table_key: str
) -> bool:
    """续页正文是否引入了**另一表种**的表题（AC-02：是则不得拼接）。

    真实续表页常重复同表题（视为延续）；若该页文本出现映射到其它表种
    的表题别名，说明该页是新表（如同页放 T3 与 T5），必须停止合并。
    """
    if page_number < 1 or page_number > len(doc.page_texts):
        return False
    text = normalize_text(str(doc.page_texts[page_number - 1] or ""))
    if not text:
        return False
    for alias, key in _alias_to_table_key().items():
        if alias in text and key != table_key:
            return True
    if any(title in text for title in _SUPPLEMENTAL_BUDGET_TABLE_TITLE_NORMS):
        return True
    return False


def _starts_with_table_title(rows: Sequence[Sequence[Any]]) -> bool:
    """表格首部是否内嵌独立表题（AC-02：带标题行 = 新的独立表实例）。"""
    for row in rows[:2]:
        for cell in row:
            text = str(cell or "").strip()
            if not text:
                continue
            normalized = normalize_text(text)
            if not normalized:
                continue
            if any(alias and alias in normalized for alias in (
                *_BUDGET_TABLE_TITLE_NORMS,
                *_SUPPLEMENTAL_BUDGET_TABLE_TITLE_NORMS,
            )):
                return True
    return False


def _select_target_table_on_page(
    tables: Sequence[Sequence[Sequence[Any]]],
    table_key: str,
) -> Optional[List[List[str]]]:
    """同页多表时按目标表种签名绑定；无法区分时 fail-closed 返回 None。"""
    if not tables:
        return None
    if len(tables) == 1:
        return [[str(c or "").strip() for c in row] for row in tables[0]]

    scored = [(table, _table_signature_score(table, table_key)) for table in tables]
    best_score = max(score for _table, score in scored)
    if best_score <= 0:
        # 同页多表但无任何签名证据：无法证明哪张是目标表
        return None
    hits = [table for table, score in scored if score == best_score]
    if len(hits) > 1:
        # 并列：无法证明唯一目标身份
        return None
    return [[str(c or "").strip() for c in row] for row in hits[0]]


def _table_header_texts(rows: Sequence[Sequence[Any]], header_rows: int = 1) -> List[str]:
    headers: List[str] = []
    for row in rows[:header_rows]:
        for cell in row:
            text = str(cell or "").strip()
            if text:
                headers.append(text)
    return headers


def _continuation_identity_matches(main_rows: Sequence[Sequence[Any]], next_table: Sequence[Sequence[Any]]) -> bool:
    """续表身份校验（ZC-02）：列数一致，且表头重合或为纯数据延续行。

    不以"出现合计行"或"拼接后金额相等"作为闭合依据（任务包 §三 ZC-02 #4）：
    金额相等恰恰可能是错拼，只允许结构与列语义证据。
    """
    if not main_rows or not next_table:
        return False
    main_cols = max((len(row) for row in main_rows[:3]), default=0)
    next_cols = max((len(row) for row in next_table[:3]), default=0)
    if main_cols == 0 or next_cols == 0 or main_cols != next_cols:
        return False

    def _row_has_numeric(row: Sequence[Any]) -> bool:
        return any(
            str(cell or "")
            .strip()
            .replace(",", "")
            .replace(".", "")
            .isdigit()
            for cell in row
        )

    # 以**首行**判定续页形态：首行含数值 = 数据延续页（无表头）；
    # 首行无数值 = 带表头的新页，必须通过表头重合校验。
    next_is_data = bool(next_table) and _row_has_numeric(next_table[0])
    main_header = set(_table_header_texts(main_rows))
    next_header = set(_table_header_texts(next_table)) if not next_is_data else set()

    if main_header and next_header:
        overlap = len(main_header & next_header) / max(len(main_header), len(next_header))
        if overlap >= _CONTINUATION_MIN_OVERLAP:
            return True
        # 下一页带不同表头：身份冲突，不得拼接
        return False
    if next_is_data:
        # 纯数据延续：列数一致 + 含数值行即认可
        return True
    # 双方都提不出表头/数据证据：无法证明延续身份
    return False


def _get_budget_table_rows(
    doc: Document,
    anchors: Dict[str, List[int]],
    table_key: str,
    include_continuation: bool = True,
) -> Tuple[Optional[List[List[str]]], Optional[int]]:
    page = _first_anchor_page(anchors, table_key)
    from .fact_table_projection import fact_bound_table_rows, ProjectionUnavailable

    try:
        projected = fact_bound_table_rows(doc, table_key)
    except ProjectionUnavailable as exc:
        raise RuleDeferred(table_key, detail=str(exc), unresolved_reasons=[str(exc)]) from exc
    if projected is not None:
        artifact = getattr(doc, "parse_artifact", None)
        from .fact_table_projection import TABLE_CODES
        fragments = [t for t in artifact.table_fragments if t.table_code == TABLE_CODES.get(table_key)]
        return projected, min((t.page_number for t in fragments), default=page)
    if not page:
        return None, None

    if page > len(doc.page_tables):
        return None, page

    # ZC-02：签名绑定目标表，不再默认"本页最大表"
    main_table = _select_target_table_on_page(doc.page_tables[page - 1], table_key)
    if not main_table:
        return None, page

    rows = main_table
    if include_continuation and not _has_total_row(rows):
        # ZC-02：多页续表逐页恢复，续页必须通过身份校验（列语义/表头）；
        # 身份冲突（下一页是另一张表）时停止拼接，保留已确认部分。
        current_page = page
        while current_page < len(doc.page_tables):
            # AC-02：续页歧义必须 fail-closed（转未完成），不得回退猜
            # 本页最大表——那是"下一页异表直接拼接"反例的根源。
            next_table = _select_target_table_on_page(
                doc.page_tables[current_page], table_key
            )
            if not next_table:
                break
            # AC-02：续页带独立表题（与目标表种同名的新表标题行）说明是
            # 新的一张表，不是续页——同表头不同实例不得拼接。
            if _starts_with_table_title(next_table):
                break
            # AC-02：续页正文引入了其它表种的表题（如 T3 续页出现 T5 表题），
            # 说明下一页是新表，不得按同签名拼接。
            if _page_introduces_different_table(doc, current_page + 1, table_key):
                break
            if not _continuation_identity_matches(rows, next_table):
                break
            rows = rows + next_table
            current_page += 1
            if _has_total_row(rows):
                break

    return rows, page


def _is_total_row(row: Sequence[Any]) -> bool:
    """判定"合计行"：行首标签（首个非空单元格）以合计/总计开头。

    AC-02：此前按整行文本包含"合计"判定，导致"合计"作为**列头**（如
    "项目 | 合计 | ..."）时每一行都被当合计行——续表提前停止拼接。
    """
    for cell in row:
        text = str(cell or "").strip()
        if not text:
            continue
        return text.startswith("\u5408\u8ba1") or text.startswith("\u603b\u8ba1")
    return False


def _has_total_row(rows: Sequence[Sequence[Any]]) -> bool:
    for row in rows[-8:]:
        if _is_total_row(row):
            return True
    return False


def _infer_report_year(doc: Document) -> Optional[int]:
    # 优先使用一次解析/画像已经确认的报告年度。BUD-003 原先只从文件名
    # 与前几页文字重新投票，遇到正文大量引用上年执行数（如 2025 年预算
    # 正文写 2024 年执行数）时会把报告年误判成 2024，进而把整册 2025
    # 表题都报成年份错误。
    profile = getattr(doc, "document_profile", None)
    profile_year = getattr(profile, "year", None) if profile is not None else None
    if isinstance(profile_year, int) and 2000 <= profile_year <= 2099:
        return profile_year

    weighted_counts: Dict[int, int] = {}

    def _bump(year: int, weight: int) -> None:
        if 2000 <= year <= 2099:
            weighted_counts[year] = weighted_counts.get(year, 0) + weight

    path_text = doc.path or ""
    for y in _extract_year_candidates(path_text):
        _bump(y, 6)
    for raw in _YEAR_SHORT_HINT_RE.findall(path_text):
        _bump(2000 + int(raw), 7)

    for pidx, text in enumerate(doc.page_texts[:6]):
        if not text:
            continue
        for raw_line in text.splitlines()[:40]:
            line = raw_line.strip()
            if not line:
                continue
            years_in_line = _extract_year_candidates(line)
            if not years_in_line:
                continue
            weight = 1
            if pidx == 0:
                weight += 1
            if any(
                token in line
                for token in (
                    "\u9884\u7b97",
                    "\u51b3\u7b97",
                    "\u90e8\u95e8",
                    "\u5355\u4f4d",
                    "\u76ee\u5f55",
                    "\u62a5\u544a",
                )
            ):
                weight += 2
            if _line_contains_budget_table_title(line):
                weight += 2
            for y in years_in_line:
                _bump(y, weight)

    if not weighted_counts:
        return None
    return max(weighted_counts.items(), key=lambda item: (item[1], item[0]))[0]


def _is_close(a: Optional[float], b: Optional[float], abs_tol: float = 1.0, rel_tol: float = 0.001) -> bool:
    if a is None or b is None:
        return False
    tol = max(abs_tol, rel_tol * max(abs(a), abs(b)))
    return abs(a - b) <= tol


def _to_wanyuan(v: Optional[float], unit: Optional[str]) -> Optional[float]:
    if v is None:
        return None
    unit_key = (unit or "").strip()
    factor = {
        "\u5143": 0.0001,
        "\u4e07\u5143": 1.0,
        "\u4ebf\u5143": 10000.0,
    }.get(unit_key, 1.0)
    return v * factor


# B 档一期 MR-B1（2026-09-29）：表页单位解析。
# 现状断环复核（合并基线实测）：DOC-B1-004/005/006 的表页 units_per_page
# 均已正确识别为「元」，dominant_unit=None——「被当成万元」的量级错在
# 本仓库当前代码上未复现。本助手把三道证据按可靠度排序收口：
#   1. 页级标注 units_per_page（extract_money_unit 已覆盖）；
#   2. 表题邻近 ±2 行的「单位：X」标注（页级标注缺失时的兜底，
#      防 dominant_unit 被封面页带偏）；
#   3. dominant_unit。
# 全部落空返回 None——调用方必须 fail-closed（RuleDeferred），不得默认万元。
_UNIT_NEAR_TITLE_RE = re.compile(r"单位[:：]\s*(亿元|万元|元)")
_TABLE_TITLE_LINE_RE = re.compile(
    r"[\u4e00-\u9fa5A-Za-z0-9（）()“”\"'·、]{2,40}(?:总表|预算表|决算表|收支表|收入表|支出表|经费预算)\s*$"
)


def _unit_from_table_title_context(page_text: str) -> Optional[str]:
    """在表题行 ±2 行内找「单位：X」标注；找不到返回 None。"""
    if not page_text:
        return None
    lines = [str(ln or "").strip() for ln in str(page_text).splitlines()]
    for i, line in enumerate(lines):
        if not line or not _TABLE_TITLE_LINE_RE.search(line):
            continue
        for j in range(max(0, i - 2), min(len(lines), i + 3)):
            m = _UNIT_NEAR_TITLE_RE.search(lines[j])
            if m:
                return m.group(1)
    return None


def _resolve_table_unit(doc: Document, page: Optional[int]) -> Optional[str]:
    """解析表页金额单位；不确定时返回 None，由调用方 fail-closed。"""
    units_per_page = getattr(doc, "units_per_page", None) or []
    if page and 1 <= page <= len(units_per_page):
        unit = units_per_page[page - 1]
        if unit:
            return unit
    page_texts = getattr(doc, "page_texts", None) or []
    if page and 1 <= page <= len(page_texts):
        near = _unit_from_table_title_context(page_texts[page - 1] or "")
        if near:
            return near
    dominant = getattr(doc, "dominant_unit", None)
    return dominant or None


def _text_vs_table_envelope(text_sv: StrictValue, table_sv: StrictValue) -> Decimal:
    """文本↔表格比较的显示包络。

    MR-B2 曾在“正文整万元、表格更精细”时把包络放宽一个文本单位，容忍
    截断显示（「328,661.80822 万元」→「328,661 万元」）。2026-10-22 口径
    决议①补充（清单 C-16“不得截尾”）后，表格比正文更精细的比较一律走
    :func:`_classify_text_vs_table` 的四舍五入精确比对，不再放宽包络。
    """
    return compute_dynamic_envelope([text_sv, table_sv])


def _classify_text_vs_table(
    text_sv: StrictValue, table_sv: StrictValue, envelope: Decimal
) -> Tuple[str, Decimal, Optional[Decimal]]:
    """表文金额比较，返回 ``(level, diff, rounded_expected)``。

    表格比正文更精细（如预算表为元、正文为万元）时，正文必须等于表内金额
    按正文精度四舍五入的结果（清单 C-16）；否则走显示舍入包络 + 统一政策容差。
    ``rounded_expected`` 仅在精确比对适用时给出，供问题描述写明应为多少。
    """
    diff = abs(text_sv.decimal_val - table_sv.decimal_val)
    state, expected = classify_display_conversion(
        text_sv.decimal_val,
        wan_scale(text_sv.scale_digits, text_sv.unit),
        table_sv.decimal_val,
        wan_scale(table_sv.scale_digits, table_sv.unit),
    )
    if state in ("ok", "mismatch"):
        return state, diff, expected
    level, diff = classify_amount_diff(text_sv.decimal_val, table_sv.decimal_val, 1, envelope=envelope)
    return level, diff, None


def _rounding_note(level: str, expected: Optional[Decimal]) -> str:
    """精确比对不一致时补一句“按四舍五入应为 X 万元”。"""
    if level != "mismatch" or expected is None:
        return ""
    return f"（表内金额按四舍五入应为{expected}万元）"


def _budget_table_has_total_row(rows: Sequence[Sequence[Any]]) -> bool:
    """表内是否存在「合计/总计」标签行（与 T3/T8 严格提取器的行条件一致）。

    B 档一期 MR-B2：用于区分「取数失败」与「材料结构性缺失合计行」——
    DOC-B1-006 财务收支预算模板的 T3/T5/T6/T8 实测无总计行，该形态下
    表间勾稽不适用，不得伪装成取数失败挂 insufficient 转人工。
    """
    for row in rows:
        txt = _row_text(row)
        if "合计" not in txt and "总计" not in txt:
            continue
        _first_cell = str(row[0] if row else "").strip()
        if _first_cell.isdigit() and len(_first_cell) in (3, 5, 7):
            continue
        if any(parse_strict_cell(c, default_unit="万元").is_numeric for c in row if c):
            return True
    return False


def _dynamic_half_unit_tol(a: float, b: float) -> float:
    """P1-2b: Return half-unit tolerance based on displayed decimal places of both values."""
    from decimal import Decimal as _D
    try:
        sa = abs(_D(str(a)).as_tuple().exponent)
        sb = abs(_D(str(b)).as_tuple().exponent)
        return 0.5 * (10 ** (-max(sa, sb)))
    except Exception:
        return 0.05  # safe fallback


def _contains_all_tokens(text: str, tokens: Sequence[str]) -> bool:
    return all(tok in text for tok in tokens)


def find_budget_anchors(doc: Document, page_texts: Optional[Sequence[str]] = None) -> Dict[str, List[int]]:
    aliases = _table_norm_aliases()
    anchors: Dict[str, List[int]] = {spec["key"]: [] for spec in BUDGET_TABLE_SPECS}

    for pidx, raw in enumerate(doc.page_texts if page_texts is None else page_texts):
        if not raw:
            continue
        # Skip TOC / glossary pages, which often contain table names but are not actual table pages.
        if ("目录" in raw) or ("名词解释" in raw):
            continue
        normalized = normalize_text(raw)
        if not normalized:
            continue

        for key, norms in aliases.items():
            hit = False
            for alias_norm in norms:
                if not alias_norm:
                    continue
                if (alias_norm in normalized) or (fuzz.partial_ratio(alias_norm, normalized) >= 95):
                    hit = True
                    break
            if hit:
                anchors[key].append(pidx + 1)

    for key, pages in anchors.items():
        anchors[key] = sorted(set(pages))
    return anchors


def _first_anchor_page(anchors: Dict[str, List[int]], key: str) -> Optional[int]:
    pages = anchors.get(key) or []
    if not pages:
        return None
    return min(pages)


def _one_native_table_across_anchor_pages(doc: Document, key: str, pages: Sequence[int]) -> bool:
    from .fact_table_projection import TABLE_CODES

    artifact = getattr(doc, "parse_artifact", None)
    table_code = TABLE_CODES.get(key)
    if artifact is None or not table_code:
        return False
    page_set = set(pages)
    fragments = [fragment for fragment in artifact.physical_fragments
                 if fragment.page_number in page_set and fragment.table_code == table_code
                 and fragment.extraction_method != "page_text_fallback"]
    # 续页必须有原生物理片段，并且都归属于同一无冲突的逻辑表。
    if {fragment.page_number for fragment in fragments} != page_set:
        return False
    fragment_ids = {fragment.fragment_uid for fragment in fragments}
    instances = [instance for instance in artifact.logical_tables
                 if instance.table_code == table_code and fragment_ids.intersection(instance.fragment_uids)]
    return (len(instances) == 1 and not instances[0].identity_conflict
            and fragment_ids.issubset(instances[0].fragment_uids))


def _is_table_boundary_cell(c: str) -> bool:
    """判断单元格是否为下一个字段/指标的文本边界，防止越界扫描补数。"""
    if not c:
        return False
    c_strip = c.strip()
    if any(kw in c_strip for kw in ("收入", "支出", "总计", "合计", "项目", "结转", "结余", "资金", "科目", "预算数")):
        return True
    if re.search(r"[\u4e00-\u9fa5]", c_strip) and c_strip not in ("万元", "元", "亿元"):
        return True
    return False


def _extract_t1_t4_strict_totals(
    rows: Sequence[Sequence[Any]],
    default_unit: str = "万元",
) -> Tuple[Optional[StrictValue], Optional[StrictValue]]:
    """从 T1/T4 表格中严格提取收入总计与支出总计单元格，保留原始精度与单位。

    支持单栏、双栏及多年度（本年/上年、纯年份 2025年/2024年、“2025 预算数”等）布局；
    严格按期间列定位，遇非数值或空白单元格立即停止（fail-closed），绝不猜借上一期间金额。
    期间判定只依据真正的表头行：含数值单元格（金额/科目编码）的数据行一律不参与，
    防止数据金额中的四位片段（如 2050.00）被误当作期间年份污染 max_year。
    期间无法判定时（多数值列且无任何期间语义），取数一律 fail-closed 返回 None，不得猜列。
    例外（B 档一期 MR-B2，2026-09-29）：候选列中存在**唯一**表头恰为「合计/总计」
    的列时按该列取数——T4 五列横表 `项目|预算数|项目|合计|一般公共预算|政府性基金
    预算|国有资本经营预算` 无任何期间词，此前整表 fail-closed；合计列是表头明示的
    总量列，不属于猜列。仍不唯一则继续 fail-closed。
    """
    income_val: Optional[StrictValue] = None
    expense_val: Optional[StrictValue] = None

    if not rows:
        return None, None

    max_len = max(len(r) for r in rows)
    col_is_prior = [False] * max_len
    col_is_current = [False] * max_len
    col_is_amount = [False] * max_len
    col_is_total_header = [False] * max_len

    header_years: List[int] = []
    col_years: List[Optional[int]] = [None] * max_len

    # 年份采信双通道：带“年”字锚定（2025年/2024年度），或单元格含明确期间词
    # （预算数/决算数/执行数/调整数，如“2025 预算数”）；金额四位片段、文号数字一律不采信
    _YEAR_WITH_NIAN_RE = re.compile(r"(?:19|20)\d{2}\s*年")
    _YEAR_4DIGIT_RE = re.compile(r"(?:19|20)\d{2}")
    _PERIOD_WORDS = ("预算数", "决算数", "执行数", "调整数")
    _AMOUNT_HEADER_WORDS = _PERIOD_WORDS + (
        "金额",
        "数额",
        "本年",
        "当年",
        "预算年度",
        "上年",
        "去年",
        "以前年度",
        "上年度",
    )

    # 表头行识别：任一单元格为数值（金额/科目编码）即判定为数据行，整行不参与期间推断
    header_rows: List[List[str]] = []
    for r in rows[:3]:
        str_r = [str(c or "").strip() for c in r]
        if any(parse_strict_cell(c, default_unit=default_unit).is_numeric for c in str_r if c):
            continue
        header_rows.append(str_r)
        # MR-B2：表头恰为「合计/总计」的列是表头明示的总量列（T4 五列横表）
        for ci, txt in enumerate(str_r):
            if txt in ("合计", "总计") and ci < max_len:
                col_is_total_header[ci] = True

    for str_r in header_rows:
        for ci, txt in enumerate(str_r):
            if not txt:
                continue
            if _YEAR_WITH_NIAN_RE.search(txt) or any(w in txt for w in _AMOUNT_HEADER_WORDS):
                col_is_amount[ci] = True
            if not (_YEAR_WITH_NIAN_RE.search(txt) or any(w in txt for w in _PERIOD_WORDS)):
                continue
            for ym in _YEAR_4DIGIT_RE.findall(txt):
                y = int(ym)
                if 2000 <= y <= 2099:
                    header_years.append(y)
                    if col_years[ci] is None or y > col_years[ci]:
                        col_years[ci] = y

    distinct_years = sorted(set(header_years))
    max_year = max(distinct_years) if distinct_years else None

    for str_r in header_rows:
        for ci, txt in enumerate(str_r):
            if not txt:
                continue
            if any(p in txt for p in ("上年", "去年", "以前年度", "上年度", "结转", "执行数", "决算数", "决算")):
                col_is_prior[ci] = True
            elif any(cur in txt for cur in ("本年", "当年", "预算年度")):
                col_is_current[ci] = True
            elif col_years[ci] is not None and max_year is not None and len(distinct_years) >= 2:
                if col_years[ci] < max_year:
                    col_is_prior[ci] = True
                elif col_years[ci] == max_year:
                    col_is_current[ci] = True

    def _extract_metric(row_cells: List[str], label_idx: int, stop_idx: int) -> Optional[StrictValue]:
        candidate_cols = list(range(label_idx + 1, stop_idx))
        if not candidate_cols:
            return None

        current_cols = [ci for ci in candidate_cols if col_is_current[ci]]
        if len(current_cols) > 1:
            # 重复 current 表头没有列组证据可消歧，不能按排列顺序取首列。
            return None

        if len(current_cols) == 1:
            target_ci = current_cols[0]
        else:
            # fallback 只接受表头结构能证明唯一的金额列；单元格是否为空不能参与列身份判断。
            # 因而多个未识别期间列即使恰好只有一个有值，也必须 fail-closed。
            amount_cols = [ci for ci in candidate_cols if col_is_amount[ci]]
            if len(amount_cols) > 1:
                return None
            if len(amount_cols) == 1:
                target_ci = amount_cols[0]
            elif len(candidate_cols) == 1:
                target_ci = candidate_cols[0]
            else:
                # MR-B2：期间语义缺失时，唯一的「合计/总计」表头列仍可定位
                # （T4 五列横表的支出侧合计）；不唯一则继续 fail-closed。
                total_cols = [ci for ci in candidate_cols if col_is_total_header[ci]]
                if len(total_cols) != 1:
                    return None
                target_ci = total_cols[0]

            # “唯一但明确为 prior”仍不是 current，不能靠排除法借用上期金额。
            if col_is_prior[target_ci]:
                return None

        probe_c = row_cells[target_ci]
        if _is_table_boundary_cell(probe_c):
            return None
        sv = parse_strict_cell(probe_c, default_unit=default_unit, col_index=target_ci)
        return sv if sv.is_numeric else None

    for row in rows:
        cells = [str(c or "").strip() for c in row]
        inc_label_idx: Optional[int] = None
        exp_label_idx: Optional[int] = None

        for idx, cell in enumerate(cells):
            if "收入总计" in cell or ("本年收入" in cell and "合计" in cell):
                if inc_label_idx is None:
                    inc_label_idx = idx
            if "支出总计" in cell or ("本年支出" in cell and "合计" in cell):
                if exp_label_idx is None:
                    exp_label_idx = idx

        if inc_label_idx is not None and income_val is None:
            stop_idx = exp_label_idx if (exp_label_idx is not None and exp_label_idx > inc_label_idx) else len(cells)
            income_val = _extract_metric(cells, inc_label_idx, stop_idx)

        if exp_label_idx is not None and expense_val is None:
            stop_idx = len(cells)
            expense_val = _extract_metric(cells, exp_label_idx, stop_idx)

        if income_val is not None and expense_val is not None:
            return income_val, expense_val

    return income_val, expense_val


_extract_t4_strict = _extract_t1_t4_strict_totals


def _extract_total_basic_project_strict(
    rows: Sequence[Sequence[Any]],
    default_unit: str = "万元",
) -> Tuple[Optional[StrictValue], Optional[StrictValue], Optional[StrictValue]]:
    """严格提取表格中的合计、基本支出、项目支出单元格，保留原始精度与单位。

    逐字段独立提取，某一列缺失不阻断其余已定位列的取数与核验。
    """
    idx_total: Optional[int] = None
    idx_basic: Optional[int] = None
    idx_project: Optional[int] = None

    for r in rows[:3]:
        str_r = [str(c or "").strip() for c in r]
        if idx_total is None:
            idx_total = find_column_index(str_r, ["合计", "总计", "本年支出合计", "支出预算合计"])
        if idx_basic is None:
            idx_basic = find_column_index(str_r, ["基本支出", "基本支出预算", "基本支出合计"], exclude_keys=["人员", "公用"])
        if idx_project is None:
            idx_project = find_column_index(str_r, ["项目支出", "项目支出预算", "项目支出合计"])
        if idx_total is not None and idx_basic is not None and idx_project is not None:
            break

    # 至少有一列被识别到，否则无法提取
    if idx_total is None and idx_basic is None and idx_project is None:
        return None, None, None

    for row in rows:
        txt = _row_text(row)
        if "合计" not in txt and "总计" not in txt:
            continue
        # P2-1: only check column 0 (subject code column); do not scan amount columns
        _first_cell = str(row[0] if row else "").strip()
        if _first_cell.isdigit() and len(_first_cell) in (3, 5, 7):
            continue
        if not any(parse_strict_cell(c, default_unit=default_unit).is_numeric for c in row):
            continue

        v_tot = extract_row_strict(row, idx_total, "合计", default_unit=default_unit) if idx_total is not None else None
        v_bas = extract_row_strict(row, idx_basic, "基本支出", default_unit=default_unit) if idx_basic is not None else None
        v_prj = extract_row_strict(row, idx_project, "项目支出", default_unit=default_unit) if idx_project is not None else None
        return (
            v_tot if (v_tot and v_tot.is_numeric) else None,
            v_bas if (v_bas and v_bas.is_numeric) else None,
            v_prj if (v_prj and v_prj.is_numeric) else None,
        )

    return None, None, None


_extract_t1_strict = _extract_t1_t4_strict_totals


def _extract_text_strict_by_patterns(
    text: str, patterns: Sequence[str], default_unit: str = "万元"
) -> Optional[StrictValue]:
    """从说明文本中按正则提取金额，保留原始字面量、小数位与单位。"""
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            raw = m.group(1).strip()
            sv = parse_strict_cell(raw, default_unit=default_unit)
            if sv.is_numeric:
                return sv
    return None


# ---------------------------------------------------------------------------
# ZC-01/03（AC-01/04）：统一事实操作数与关系级回执的规则侧辅助。
# ---------------------------------------------------------------------------


def _portable_amount_tolerance(rounding_envelope_wan: Any = Decimal("0")) -> Dict[str, Any]:
    """Record the numeric threshold used by the portable amount policy."""
    envelope = abs(Decimal(str(rounding_envelope_wan or 0)))
    configured = AMOUNT_TOLERANCE_WAN
    return {
        "configured_amount_tolerance_wan": str(configured),
        "configured_percentage_point_tolerance": "0.1",
        "rounding_envelope_wan": str(envelope),
        "effective_amount_threshold_wan": str(max(configured, envelope)),
        "actual_envelope_source": "display_precision" if envelope else "portable_policy",
    }


def _doc_fact_receipts(doc: Document) -> List[Dict[str, Any]]:
    """取（必要时创建）Document 上的关系级回执 accumulating 列表。"""
    receipts = getattr(doc, "fact_receipts", None)
    if receipts is None:
        receipts = []
        try:
            doc.fact_receipts = receipts
        except Exception:
            pass
    return receipts


def _fact_to_strict_value(fact: Any) -> Optional[StrictValue]:
    """统一事实 → StrictValue 适配（万元归一值已是 Decimal）。"""
    if fact is None or fact.normalized_value is None:
        return None
    return StrictValue(
        raw_text=str(fact.raw_value or fact.normalized_value),
        status=STATUS_VALID,
        decimal_val=fact.normalized_value,
        raw_decimal=fact.normalized_value,
        unit=str(fact.unit or "万元"),
        scale_digits=fact.display_precision if fact.display_precision is not None else 2,
    )


def _fact_operand_for_indicator(
    fact_context: Any,
    indicator: str,
    *,
    table_code: Optional[str] = None,
    subject_tokens: Sequence[str] = (),
    report_year: Optional[int] = None,
    budget_stages: Sequence[str] = (),
) -> Tuple[Optional[StrictValue], Optional[Any], Optional[str]]:
    """从统一事实上下文取一个确定操作数（RC-01：角色唯一化 + 歧义拒绝）。

    返回 (StrictValue, fact, block_reason)：
    - 命中唯一确定事实 → (sv, fact, None)；
    - 候选存在但不可作操作数（ambiguous/low_confidence，或同指标多个值
      不同的总计候选无法消歧）→ (None, fact, 原因)——调用方必须转未完成，
      **不得静默回退旧表值**（否则校正后的差异会凭空消失）；
    - 上下文没有该指标的候选 → (None, None, None)——调用方走 legacy 路径
      （回退要在回执里如实留痕）。

    取数规则由 :func:`src.engine.fact_context.resolve_operand` 统一承载：
    总计须由行角色（合计/总计行、科目编码 total、层级 0）唯一确定，
    verified 优先于 unverified，识别分数只作末位 tie-break。
    """
    if fact_context is None:
        return None, None, None
    from src.engine.fact_context import resolve_operand

    resolution = resolve_operand(
        fact_context,
        indicator,
        table_code=table_code,
        subject_tokens=subject_tokens,
        report_year=report_year,
        budget_stages=budget_stages,
    )
    if resolution.status == "ok":
        return _fact_to_strict_value(resolution.fact), resolution.fact, None
    if resolution.status == "blocked":
        return (
            None,
            resolution.fact,
            resolution.reason or "候选事实不可作确定操作数",
        )
    return None, None, None


def _append_relation_receipt(
    doc: Document,
    rule_id: str,
    sub_check_id: str,
    *,
    operand_fact_ids: Sequence[str] = (),
    formula: Optional[str] = None,
    status: str,
    incomplete_reason: Optional[str] = None,
    issue_refs: Sequence[str] = (),
    tolerance: Optional[Dict[str, Any]] = None,
    required_operand_roles: Sequence[str] = (),
    operand_sources: Optional[Dict[str, str]] = None,
    evaluation_basis: Optional[str] = None,
    fact_migration_status: Optional[str] = None,
) -> None:
    """把一条关系级子检查回执写上 Document（AC-04）。"""
    from src.engine.fact_context import make_fact_receipt

    # DH-02：结构化卡点在产生失败文本处登记，这里只做透传；兼容文本不变。
    structured: Dict[str, Any] = {}
    if status in {"insufficient_data", "parse_error", "execution_error"}:
        from src.engine.diagnostic_fields import fields_for_text

        try:
            structured = fields_for_text(
                doc, incomplete_reason, status=status, rule_id=rule_id, sub_check_id=sub_check_id
            )
        except ValueError:
            structured = {}
    _doc_fact_receipts(doc).append(
        make_fact_receipt(
            rule_id,
            sub_check_id,
            operand_fact_ids=operand_fact_ids,
            formula=formula,
            status=status,
            incomplete_reason=incomplete_reason,
            issue_refs=issue_refs,
            tolerance=tolerance,
            required_operand_roles=required_operand_roles,
            operand_sources=operand_sources,
            evaluation_basis=evaluation_basis,
            fact_migration_status=fact_migration_status,
            reason_codes=tuple(structured.get("reason_codes") or ()),
            blocked_by=structured.get("blocked_by") or (),
            missing_operands=structured.get("missing_operands") or (),
            candidates=structured.get("candidates") or (),
            diagnostics=(structured,) if structured else (),
        )
    )


# SYS-03（AC-03）：叙述金额必须绑定年度。命中句前文出现明确非本年年度、
# "上年/上一年/去年/历史"等标记时，该金额属于历史口径，不得参与本年比较。
_PREVIOUS_YEAR_CONTEXT_TOKENS = ("上年", "上一年", "去年", "历史情况", "历史数据", "历史年度")
#: 资金口径限定词：T1 收支总表比较的是全口径收支总计，命中句前文出现
#: 这些限定词说明金额是资金分项（一般公共预算/基金/国资/财政拨款拨款），
#: 不参与全口径比较（独立验收 AC-03 补充反例的消歧规则）。
_FUND_SCOPE_QUALIFIER_TOKENS = ("一般公共预算", "政府性基金", "国有资本", "财政拨款")
#: RC-03：阶段排除——年初预算比较不得取"调整后预算/调整预算"口径的说明。
_STAGE_FORBIDDEN_TOKENS = ("调整后", "调整预算")
_YEAR_BEFORE_PATTERN_RE = re.compile(r"(20\d{2})\s*年[^0-9，。；]{0,12}$")


def _sentence_context_before(text: str, start: int, window: int = 120) -> str:
    """取命中位置前的句内上下文，并有限继承被换行拆开的标题行。

    中文 PDF 常把“上年预算情况”“调整后预算”等口径标题单独放一行；换行
    本身不是句界。仅回看最多两条非空软换行行，遇到空行或句末标点就停止，
    避免把上一段/上一章节的年度与主体带到当前金额。
    """
    segment = text[max(0, start - window):start]
    for sep in ("。", "；", "！", "？"):
        idx = segment.rfind(sep)
        if idx != -1:
            segment = segment[idx + 1:]
    lines = segment.splitlines()
    if len(lines) <= 1:
        return segment.strip()
    selected = [lines[-1].strip()]
    for previous in reversed(lines[:-1]):
        if len(selected) >= 3 or not previous.strip():
            break
        if re.search(r"[。；！？]\s*$", previous.strip()):
            break
        selected.insert(0, previous.strip())
    return " ".join(item for item in selected if item)


def _inherited_narrative_heading(text: str, start: int, max_lines: int = 6) -> str:
    """Return the nearest short heading that scopes a wrapped narrative amount."""
    prefix = (text or "")[: max(0, start)]
    lines = prefix.splitlines()
    if not lines:
        return ""
    # The current line can contain several complete narrative sentences. Earlier
    # sentences on that line must not leak their stage into a later amount.
    last_line = lines[-1]
    boundary = max((last_line.rfind(mark) for mark in "。；！？"), default=-1)
    if boundary >= 0:
        lines[-1] = last_line[boundary + 1 :].strip()
    sensitive = (
        *_PREVIOUS_YEAR_CONTEXT_TOKENS,
        *_STAGE_FORBIDDEN_TOKENS,
        "年初预算", "预算安排", "预算情况", "收入情况", "支出情况", "预算执行",
    )
    inherited: List[str] = []
    for line in reversed(lines[-max_lines:]):
        candidate = line.strip()
        if not candidate:
            break
        if re.search(r"[。；！？]\s*$", candidate):
            break
        heading = re.match(
            r"^(?P<level>[一二三四五六七八九十]+、|[（(][一二三四五六七八九十]+[）)]|\d+[、.])",
            candidate,
        )
        if heading:
            inherited.insert(0, candidate)
            if heading.group("level").endswith("、") or heading.group("level")[0].isdigit():
                break
            continue
        if len(candidate) <= 80 and any(token in candidate for token in sensitive):
            inherited.insert(0, candidate)
            continue
        # Soft wrapped headings commonly contain no amount/punctuation. Keep at most
        # one such line while searching for a parent heading, then stop at prose.
        if len(candidate) <= 80 and not re.search(r"[。；！？]", candidate) and not inherited:
            inherited.insert(0, candidate)
            continue
        break
    return " ".join(inherited)


_ORG_MENTION_RE = re.compile(
    r"(?:(?:[\u4e00-\u9fff]{2,5}市)?[\u4e00-\u9fff]{2,6}(?:区|县|新区)|市|区|县|新区)"
    r"[\u4e00-\u9fff]{0,16}?(?:委员会|财政局|管理局|监督局|事务局|中心|学校|医院|局|委|办)"
)
_SHORT_ORG_MENTION_RE = re.compile(
    # Permit names at punctuation/whitespace boundaries and immediately after
    # a year marker (e.g. "2026年乙局"). Avoid starting inside a Chinese word
    # or absorbing the 年 from a table title such as "2026年部门预算".
    r"(?:(?<![\u4e00-\u9fff0-9])|(?<=年))"
    r"(?P<name>(?:[\u4e00-\u9fff]{2,6}(?:局|委|办|中心|学校|医院)|"
    r"[\u4e00-\u9fff](?:局|委|办|单位|部门)))"
    r"(?=\s*(?:[,，、:：]?\s*)(?:的|本年|年初|20\d{2}年|收入|支出|预算|决算|经费|负责|承担|拨付|使用|项目))"
)
_GENERIC_ORG_MENTIONS = {
    "本单位", "该单位", "有关单位", "预算单位", "部门单位", "行政单位", "事业单位",
    "参公事业单位", "参公单位", "机关单位", "机关事业单位",
    "单位", "本部门", "有关部门", "部门", "某单位", "xx单位", "某某单位",
    "元", "万元", "亿元",
}


def _is_specific_org_mention(value: str) -> bool:
    normalized = normalize_text(value or "")
    if not normalized or normalized in _GENERIC_ORG_MENTIONS:
        return False
    # A geographic prefix alone does not turn a responsibility phrase or a
    # generic unit category into another reporting organization.
    non_entity_terms = (
        "负责", "承担", "会同", "主要用于", "相关", "参照", "事业单位", "行政单位",
        "预算单位", "建设单位", "施工单位", "设计单位", "监理单位", "项目单位",
        "机关单位", "参公单位", "参公事业单位", "管及", "下属预算", "有关单位",
    )
    return not any(term in normalized for term in non_entity_terms)


def _infer_document_org_name(doc: Any) -> Optional[str]:
    fact_context = getattr(doc, "fact_context", None)
    fact_org = str(getattr(fact_context, "org_name", "") or "").strip()
    if fact_org:
        return fact_org
    page_texts = list(getattr(doc, "page_texts", []) or [])[:3]
    for page_text in page_texts:
        text = str(page_text or "")
        matches = re.finditer(
            r"(?:发布单位|编制单位|部门名称|单位名称|部门|单位|预算单位)"
            r"[：:]\s*([^\s，,。；;]{2,48})",
            text,
        )
        for match in matches:
            if _is_specific_org_mention(match.group(1)):
                return match.group(1).strip()
    # A named organization anywhere near the start of prose may describe another
    # unit. Infer the owner only from a report title that binds the name to this
    # year's budget/final document; the first free-form mention is not metadata.
    title_org_re = re.compile(
        r"(?P<org>[\u4e00-\u9fff]{2,40}?(?:委员会|财政局|管理局|监督局|事务局|中心|学校|医院|局|委|办))"
        r"\s*(?:20\d{2}\s*年)?\s*(?:部门|单位)?\s*(?:预算|决算)"
    )
    for page_text in page_texts:
        for line in str(page_text or "").splitlines()[:40]:
            match = title_org_re.search(line.strip())
            if match and _is_specific_org_mention(match.group("org")):
                return match.group("org").strip()
    return None


def _document_org_aliases(
    text: str, primary_org: Optional[str], report_year: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Explicit owner declarations only; retain source and subsequent scope.

    A later redefinition of the same alias terminates its owner scope. An alias
    from a historical section or a subordinate's declaration cannot identify the
    current reporting organization.
    """
    if not primary_org:
        return []
    declaration_re = re.compile(
        r"[（(]\s*(?:以下简称|简称)(?:为)?\s*[:：]?\s*[‘’“\"'「『]?"
        r"(?P<alias>[\u4e00-\u9fffA-Za-z]{2,20})[’‘”\"'」』]?\s*[）)]"
    )
    declarations = list(declaration_re.finditer(text or ""))
    aliases: List[Dict[str, Any]] = []
    for declaration in declarations:
        prefix = (text or "")[:declaration.start()].rstrip()
        if not prefix.endswith(primary_org):
            continue
        owner_start = len(prefix) - len(primary_org)
        context = _sentence_context_before(text, owner_start)
        if any(token in context for token in ("下属", "所属单位", "其他单位")):
            continue
        if not _match_belongs_to_report_year(text, owner_start, report_year):
            continue
        alias = declaration.group("alias")
        if normalize_text(alias) in _GENERIC_ORG_MENTIONS:
            continue
        end = next(
            (item.start() for item in declarations if item.start() > declaration.start()
             and item.group("alias") == alias), len(text),
        )
        aliases.append({
            "name": alias, "organization": primary_org, "year": report_year,
            "start": declaration.end(), "end": end,
            "declaration_start": owner_start, "declaration_end": declaration.end(),
            "quote": text[owner_start:declaration.end()],
        })
    return aliases


def _other_document_org_names(
    text: str, primary_org: Optional[str], report_year: Optional[int] = None,
) -> List[str]:
    """提取正文中明确提到的其他单位名，供叙述金额阶段筛除。"""
    primary = normalize_text(primary_org or "")
    other: List[str] = []
    matches = [
        *_ORG_MENTION_RE.finditer(text or ""),
        *_SHORT_ORG_MENTION_RE.finditer(text or ""),
    ]
    if primary_org:
        matches.extend(re.finditer(
            re.escape(primary_org) + r"(?:下属|所属|附属)[\u4e00-\u9fff]{1,20}?(?:中心|学校|医院|局|委|办)",
            text or "",
        ))
    for match in matches:
        name = match.group(0).strip()
        normalized = normalize_text(name)
        if not _is_specific_org_mention(name):
            continue
        # Regex mentions can include prose/year prefixes (年上海市…委员会).
        # The owner as a suffix is still the owner; a subordinate suffix is not.
        if not normalized or (primary and (normalized in primary or normalized.endswith(primary))):
            continue
        if name not in other:
            other.append(name)
    return other


def _active_owner_alias(
    text: str, match_start: int, org_name: str, aliases: Sequence[Dict[str, Any]],
) -> bool:
    return any(
        normalize_text(item["name"]) == normalize_text(org_name)
        and item["start"] <= match_start < item["end"]
        for item in aliases
    )


def _match_belongs_to_report_year(text: str, match_start: int, report_year: Optional[int]) -> bool:
    """判断一处叙述金额命中是否属于本年口径。

    - 上下文出现"上年/去年/历史"等标记 → 非本年；
    - 上下文出现明确年份且 != 本年 → 非本年（如"2025年收入预算…"）；
    - 上下文出现明确年份且 == 本年 → 本年；
    - 无任何标记 → 中性候选（交给调用方与其它候选消歧）。
    """
    context = " ".join(
        item for item in (
            _inherited_narrative_heading(text, match_start),
            _sentence_context_before(text, match_start),
        ) if item
    )
    if any(token in context for token in _PREVIOUS_YEAR_CONTEXT_TOKENS):
        return False
    year_matches = list(re.finditer(r"(20\d{2})\s*年", context))
    if year_matches:
        try:
            year = int(year_matches[-1].group(1))
        except ValueError:
            return True
        if report_year is not None and year != report_year:
            return False
        return True
    return True


def _extract_text_strict_by_patterns_for_year(
    text: str,
    patterns: Sequence[str],
    report_year: Optional[int],
    default_unit: str = "万元",
    qualifier_tokens: Sequence[str] = (),
    forbidden_tokens: Sequence[str] = (),
    excluded_org_names: Sequence[str] = (),
    owner_aliases: Sequence[Dict[str, Any]] = (),
) -> Tuple[Optional[StrictValue], List[str]]:
    """按年度绑定提取叙述金额（SYS-03 / AC-03）。

    返回 (StrictValue, notes)。收集全部命中并按年度过滤：

    - 上年/历史口径命中（上下文有"上年/历史"或明确非本年年度）一律排除
      ——跨年取数误报的根源就在这里；
    - RC-03：上下文含禁用口径词（如"调整后预算"——比对目标是年初预算）
      或他主体名（如材料为甲局、句中出现乙局）的命中一并排除——阶段与
      主体不同的说明不得污染本年比较；
    - 剩余候选中优先取上下文不含资金口径限定词（如"一般公共预算/财政拨款"）
      的全口径候选，且金额全等才采用；
    - 全口径候选彼此不等或全部带口径限定词时，确定性回退取首个本年候选
      （与旧版"首个匹配"在本年内部的行为一致，但绝不跨年），并留痕说明。

    这样：历史段位置变化不改变本年结果；本年真实数字差异仍会检出。
    """
    notes: List[str] = []
    year_valid: List[StrictValue] = []
    unqualified: List[StrictValue] = []
    historical_count = 0
    stage_or_org_filtered = 0
    for pat in patterns:
        for m in re.finditer(pat, text):
            raw = m.group(1).strip()
            sv = parse_strict_cell(raw, default_unit=default_unit)
            if not sv.is_numeric:
                continue
            if not _match_belongs_to_report_year(text, m.start(), report_year):
                historical_count += 1
                continue
            context = " ".join(
                item for item in (
                    _inherited_narrative_heading(text, m.start()),
                    _sentence_context_before(text, m.start()),
                ) if item
            )
            # RC-03：阶段/主体不同的说明不参与本年比较（如"调整后预算"
            # 不得充当年初预算操作数；他单位金额不得进入本主体比较）。
            # 同一句可先声明“调整后预算另行公开”，随后给出明确的“年初收入预算”
            # 金额。阶段只约束它后面的金额；若后文重新声明目标阶段，就不应整句删值。
            last_forbidden = max(
                (context.rfind(token) for token in forbidden_tokens), default=-1
            )
            explicit_start_stage = max(
                (context.rfind(token) for token in ("年初预算", "年初收入预算", "年初支出预算")),
                default=-1,
            )
            if last_forbidden >= 0 and explicit_start_stage <= last_forbidden:
                stage_or_org_filtered += 1
                continue
            normalized_context = normalize_text(context)
            if excluded_org_names and any(
                org and normalize_text(org) in normalized_context
                and not _active_owner_alias(text, m.start(), org, owner_aliases)
                for org in excluded_org_names
            ):
                stage_or_org_filtered += 1
                continue
            year_valid.append(sv)
            if qualifier_tokens and any(token in context for token in qualifier_tokens):
                continue
            unqualified.append(sv)

    if historical_count:
        notes.append(f"已排除 {historical_count} 处上年/历史口径金额")
    if stage_or_org_filtered:
        notes.append(
            f"已排除 {stage_or_org_filtered} 处阶段/主体不同的说明金额（调整后预算、他单位等）"
        )
    if not year_valid:
        if historical_count:
            notes.append("叙述金额均属于历史年度口径，未参与本年比较")
        return None, notes

    candidates = unqualified or year_valid
    distinct = {str(item.decimal_val) for item in candidates}
    if len(distinct) == 1:
        if unqualified and len(year_valid) > len(unqualified):
            notes.append("资金口径分项金额未参与全口径比较")
        return candidates[0], notes

    # 候选值不等：确定性回退取首个本年候选（不跨年），并如实留痕
    if not unqualified:
        values = "、".join(sorted(distinct))
        notes.append(f"本年口径叙述金额存在多个资金口径值（{values}），已取首个本年匹配")
    else:
        notes.append("全口径叙述金额存在多个不同值，已取首个无口径限定匹配")
    return candidates[0], notes



def _extract_t1_totals(rows: Sequence[Sequence[Any]]) -> Tuple[Optional[float], Optional[float]]:
    v_inc, v_exp = _extract_t1_strict(rows)
    inc_flt = float(v_inc.decimal_val) if v_inc and v_inc.decimal_val is not None else None
    exp_flt = float(v_exp.decimal_val) if v_exp and v_exp.decimal_val is not None else None
    if inc_flt is not None and exp_flt is not None:
        return inc_flt, exp_flt
    for row in rows:
        txt = _row_text(row)
        nums = _numbers_in_row(row)
        if len(nums) >= 2 and ("\u603b\u8ba1" in txt or "\u5408\u8ba1" in txt):
            return (nums[0], nums[-1])
    return (None, None)


def _extract_t4_totals(rows: Sequence[Sequence[Any]]) -> Tuple[Optional[float], Optional[float]]:
    for row in rows:
        cells = [str(c or "").strip() for c in row]
        income_val: Optional[float] = None
        expense_val: Optional[float] = None
        for idx, cell in enumerate(cells):
            if "\u6536\u5165\u603b\u8ba1" in cell:
                for probe in cells[idx + 1 :]:
                    v = parse_number(probe)
                    if v is not None:
                        income_val = float(v)
                        break
            if "\u652f\u51fa\u603b\u8ba1" in cell:
                for probe in cells[idx + 1 :]:
                    v = parse_number(probe)
                    if v is not None:
                        expense_val = float(v)
                        break
        if income_val is not None and expense_val is not None:
            return income_val, expense_val
    return _extract_t1_totals(rows)


def _extract_total_basic_project(rows: Sequence[Sequence[Any]]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    for row in rows:
        txt = _row_text(row)
        nums = _numbers_in_row(row)
        if len(nums) < 3:
            continue
        if "\u5408\u8ba1" in txt or "\u603b\u8ba1" in txt:
            return nums[-3], nums[-2], nums[-1]
    return None, None, None


def _extract_t3_strict(
    rows: Sequence[Sequence[Any]],
    default_unit: str = "万元",
) -> Tuple[Optional[StrictValue], Optional[StrictValue], Optional[StrictValue]]:
    """从 T3 表格中严格提取合计、基本支出、项目支出单元格，保留原始精度与单位。"""
    return _extract_total_basic_project_strict(rows, default_unit=default_unit)



def _extract_t8_strict(
    rows: Sequence[Sequence[Any]],
    default_unit: str = "万元",
) -> Tuple[Optional[StrictValue], Optional[StrictValue], Optional[StrictValue]]:
    """从 T8 表格中严格提取合计、人员经费、公用经费单元格，保留原始精度与单位。"""
    idx_total: Optional[int] = None
    idx_personnel: Optional[int] = None
    idx_public: Optional[int] = None

    for r in rows[:3]:
        str_r = [str(c or "").strip() for c in r]
        if idx_total is None:
            idx_total = find_column_index(str_r, ["合计", "总计", "本年支出合计", "支出预算合计", "小计"])
        if idx_personnel is None:
            idx_personnel = find_column_index(str_r, ["人员经费", "人员支出", "基本支出人员经费"])
        if idx_public is None:
            idx_public = find_column_index(str_r, ["公用经费", "公用支出", "日常公用经费", "公用经费支出"])
        if idx_total is not None and idx_personnel is not None and idx_public is not None:
            break

    if idx_total is None or idx_personnel is None or idx_public is None:
        return None, None, None

    for row in rows:
        txt = _row_text(row)
        if "合计" not in txt and "总计" not in txt:
            continue
        # P2-1: only check column 0 (subject code column); do not scan amount columns
        _first_cell = str(row[0] if row else "").strip()
        if _first_cell.isdigit() and len(_first_cell) in (3, 5, 7):
            continue
        if not any(parse_strict_cell(c, default_unit=default_unit).is_numeric for c in row):
            continue

        v_tot = extract_row_strict(row, idx_total, "合计", default_unit=default_unit)
        v_per = extract_row_strict(row, idx_personnel, "人员经费", default_unit=default_unit)
        v_pub = extract_row_strict(row, idx_public, "公用经费", default_unit=default_unit)
        return (
            v_tot if v_tot.is_numeric else None,
            v_per if v_per.is_numeric else None,
            v_pub if v_pub.is_numeric else None,
        )

    return None, None, None


def _extract_budget_formula_rows(rows: Sequence[Sequence[Any]]) -> List[Dict[str, Any]]:
    extracted: List[Dict[str, Any]] = []
    for row in rows:
        cells = [str(cell or "").strip() for cell in row]
        if len(cells) < 5:
            continue
        class_code = cells[0]
        if not re.fullmatch(r"\d{3}", class_code):
            continue

        name = cells[3] if len(cells) > 3 else ""
        if not name or ("\u5408\u8ba1" in name) or ("\u603b\u8ba1" in name):
            continue

        payload_values = [parse_number(cell) for cell in cells[4:]]
        numeric_values = [float(value) for value in payload_values if value is not None]
        if len(numeric_values) < 3:
            continue

        row_code = "".join(
            part for part in cells[:3] if re.fullmatch(r"\d{2,3}", str(part or "").strip())
        )
        row_label = f"{_format_functional_code(row_code)} {name}".strip() if row_code else name
        row_text = " ".join(part for part in (*cells[:3], name) if part)
        total, basic, project = numeric_values[-3:]
        extracted.append(
            {
                "code": row_code,
                "name": name,
                "row_label": row_label,
                "row_text": row_text,
                "total": total,
                "basic": basic,
                "project": project,
            }
        )
    return extracted


def _extract_headers(rows: Sequence[Sequence[Any]], depth: int = 3) -> List[str]:
    if not rows:
        return []
    max_cols = max(len(r) for r in rows[:depth])
    headers: List[str] = []
    for col in range(max_cols):
        parts: List[str] = []
        for r in rows[:depth]:
            if col < len(r):
                cell = str(r[col] or "").strip()
                if cell:
                    parts.append(cell)
        headers.append("".join(parts))
    return headers


def _extract_t9_strict_values(
    rows: Sequence[Sequence[Any]],
    default_unit: str = "万元",
) -> Dict[str, StrictValue]:
    """严格提取 T9 三公表格的各列数值（Contract C2 实现）。

    缺列、越界、空白、无法解析保留 StrictValue 状态（is_missing=True），
    绝对不隐式填充为 0.0。明确零（如 0, 0.00, -）正常保留为 is_zero=True 的数值。
    """
    headers = _extract_headers(rows, depth=3)
    norm_headers = [normalize_text(h) for h in headers]

    idx_map: Dict[str, int] = {}
    for idx, h in enumerate(norm_headers):
        if "机关运行经费预算数" in h or "机关运行经费" in h:
            idx_map["org_run"] = idx
        elif "因公出国境费" in h or "因公出国" in h:
            idx_map["abroad"] = idx
        elif "公务接待费" in h:
            idx_map["reception"] = idx
        elif "公务用车购置及运行费小计" in h or (
            "公务用车购置及运行费" in h and "小计" in h
        ):
            idx_map["car_sub"] = idx
        elif ("购置费" in h and "运行" not in h) or "公务用车购置" in h:
            idx_map["car_buy"] = idx
        elif ("运行费" in h or "运行维护费" in h) and "购置" not in h:
            idx_map["car_run"] = idx
        elif ("合计" in h or "总计" in h) and ("小计" not in h):
            idx_map["total"] = idx

    data_row: Optional[Sequence[Any]] = None
    for row in reversed(rows):
        nums = [parse_number(c) for c in row]
        if sum(v is not None for v in nums) >= 2:
            data_row = row
            break

    target_fields = ["total", "abroad", "reception", "car_sub", "car_buy", "car_run", "org_run"]
    if not data_row:
        return {
            field: StrictValue(
                raw_text="",
                status=STATUS_MISSING_COLUMN,
                col_name=field,
                reason="未在表格中找到有效数据行",
            )
            for field in target_fields
        }

    return {
        field: extract_row_strict(
            data_row,
            idx_map.get(field),
            field,
            default_unit=default_unit,
        )
        for field in target_fields
    }


def _extract_t9_values(rows: Sequence[Sequence[Any]]) -> Dict[str, Optional[float]]:
    """提取 T9 数值（兼容旧调用，缺失返回 None，明确零返回 0.0）。"""
    strict_map = _extract_t9_strict_values(rows)
    if all(sv.reason == "未在表格中找到有效数据行" for sv in strict_map.values()):
        return {}
    return {k: sv.as_float() for k, sv in strict_map.items()}


def _extract_number_by_patterns(text: str, patterns: Sequence[str]) -> Optional[float]:
    for pat in patterns:
        m = re.search(pat, text, flags=re.S)
        if not m:
            continue
        raw = m.group(1).replace(",", "")
        try:
            return float(raw)
        except Exception:
            continue
    return None


def _is_year_like_number(value: float) -> bool:
    return abs(value - round(value)) < 1e-9 and 1900 <= value <= 2100


def _table_data_numbers(rows: Sequence[Sequence[Any]]) -> List[float]:
    data_numbers: List[float] = []
    for ridx, row in enumerate(rows):
        cells = [str(c or "").strip() for c in row]
        for cidx, cell in enumerate(cells):
            # Skip first column to avoid class/item codes being treated as money values.
            if cidx == 0:
                continue
            value = parse_number(cell)
            if value is None:
                continue
            if ridx <= 2 and _is_year_like_number(float(value)):
                continue
            data_numbers.append(float(value))
    return data_numbers


def _table_is_effectively_empty(rows: Sequence[Sequence[Any]]) -> bool:
    if not rows:
        return True
    values = _table_data_numbers(rows)
    if not values:
        return True
    return all(abs(v) <= 1e-9 for v in values)


def _has_structured_empty_note(page_text: str, table_key: str) -> bool:
    if not page_text:
        return False
    expected_phrase = _EMPTY_TABLE_EXPECTED_PHRASES.get(table_key, "")
    if expected_phrase and expected_phrase in page_text:
        return True

    keywords = _EMPTY_TABLE_NOTE_KEYWORDS.get(table_key, ())
    has_keyword = any(token in page_text for token in keywords)
    has_note_token = any(token in page_text for token in _EMPTY_TABLE_NOTE_TOKENS)
    has_note_prefix = bool(re.search(r"注[：:]", page_text))
    return has_keyword and (has_note_token or has_note_prefix)


def _find_foreign_empty_phrase(page_text: str, table_key: str) -> Optional[str]:
    for key, phrase in _EMPTY_TABLE_EXPECTED_PHRASES.items():
        if key == table_key:
            continue
        if phrase and phrase in page_text:
            return phrase
    return None


def _extract_performance_summary_metrics(
    text: str,
) -> Tuple[Optional[int], Optional[float], Optional[str]]:
    if not text:
        return None, None, None

    best: Optional[Tuple[int, Optional[int], Optional[float], str]] = None
    for match in _PERFORMANCE_LINE_RE.finditer(text):
        line = match.group(0).strip()
        if not line:
            continue

        count: Optional[int] = None
        count_match = _PERFORMANCE_COUNT_RE.search(line)
        if count_match:
            try:
                count = int(count_match.group(1))
            except Exception:
                count = None

        amount_wanyuan: Optional[float] = None
        for amount_match in _PERFORMANCE_AMOUNT_RE.finditer(line):
            raw_amount = amount_match.group(1).replace(",", "")
            unit = amount_match.group(2)
            try:
                parsed = float(raw_amount)
            except Exception:
                continue
            converted = _to_wanyuan(parsed, unit)
            if converted is not None:
                amount_wanyuan = converted

        # “项目绩效目标为0，涉及预算金额为0”：零值常省略单位，仍属明确披露。
        if count is None and re.search(r"(?:项目|绩效目标)[^0-9。；;]{0,6}(?:为|是)0(?![\d.])", line):
            count = 0
        if amount_wanyuan is None and re.search(
            r"(?:涉及)?(?:项目)?预算(?:资金|金额)(?:为|是)?0(?:\.0+)?(?:万元)?(?![\d.])",
            line,
        ):
            amount_wanyuan = 0.0

        if count is None and amount_wanyuan is None:
            continue

        score = 0
        if count is not None:
            score += 1
        if amount_wanyuan is not None:
            score += 1
        if "\u8bbe\u7f6e\u60c5\u51b5" in line or "\u7f16\u62a5\u60c5\u51b5" in line:
            score += 1

        candidate = (score, count, amount_wanyuan, line)
        if best is None or candidate[0] > best[0]:
            best = candidate

    if best is None:
        return None, None, None
    return best[1], best[2], best[3]


def _find_text_page(doc: Document, snippet: Optional[str]) -> Optional[int]:
    needle = normalize_text(str(snippet or "")).strip()
    if not needle:
        return None

    candidates = [needle]
    if len(needle) > 24:
        candidates.append(needle[:40])

    for pidx, page_text in enumerate(doc.page_texts):
        hay = normalize_text(page_text or "")
        if any(candidate and candidate in hay for candidate in candidates):
            return pidx + 1
    return None


def _find_text_page_after(
    doc: Document, snippet: Optional[str], start_page: int = 1
) -> Optional[int]:
    needle = normalize_text(str(snippet or "")).strip()
    if not needle:
        return None

    candidates = [needle]
    if len(needle) > 24:
        candidates.append(needle[:40])

    start_idx = max(start_page, 1) - 1
    for pidx in range(start_idx, len(doc.page_texts)):
        hay = normalize_text(doc.page_texts[pidx] or "")
        if any(candidate and candidate in hay for candidate in candidates):
            return pidx + 1
    return None


_FUNCTIONAL_NARRATIVE_ENTRY_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\s*[、.．]\s*)?"
    r"(?P<class_name>[^（）()\n]{1,40}?)\s*[（(]\s*(?P<class_code>\d{3})\s*类\s*[）)]\s*"
    r"(?P<section_name>[^（）()\n]{1,60}?)\s*[（(]\s*(?P<section_code>\d{2})\s*款\s*[）)]\s*"
    r"(?P<item_name>[^（）()\n]{1,80}?)\s*[（(]\s*(?P<item_code>\d{2})\s*项\s*[）)]",
    re.M,
)

# B 档一期 MR-B4（2026-09-29）：说明侧常见**无编码**形态
# 「类名（类）款名（款）项名（项）」（建管委/城管/文旅局 2026 预算实测）。
# 编码须回 T5 功能分类表按「类名+款名+项名」归一匹配回溯；解析不出唯一
# 项级条目时跳过，宁漏报不误报——基金/国资条目不在 T5 属正常形态，
# 不得据此判「名称不一致」。
_FUNCTIONAL_NARRATIVE_PLAIN_ENTRY_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\s*[、.．]\s*)?"
    r"[“\"]?(?P<class_name>[^（()）\n]{1,40}?)\s*[（(]\s*类\s*[）)]\s*"
    r"[“\"]?(?P<section_name>[^（()）\n]{1,60}?)\s*[（(]\s*款\s*[）)]\s*"
    r"[“\"]?(?P<item_name>[^（()）\n]{1,80}?)\s*[（(]\s*项\s*[）)]",
    re.M,
)

#: 市级/区级预算说明的常见类级写法：「1.“一般公共服务支出”科目157万元」。
#: 仅用于类级名称回查 T5；不把金额当作用款级明细，也不替代完整类款项解析。
_FUNCTIONAL_NARRATIVE_CLASS_ENTRY_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\s*[、.．]\s*)?[“\"]?"
    r"(?P<class_name>[^“”\"\n（）()]{2,40}?(?:支出|经费))[”\"]?\s*科目\s*"
    r"[^0-9\n]{0,10}?\d[\d,]*(?:\.\d+)?\s*万元",
    re.M,
)


def _format_functional_code(code: str) -> str:
    if len(code) == 3:
        return code
    if len(code) == 5:
        return f"{code[:3]}-{code[3:5]}"
    if len(code) == 7:
        return f"{code[:3]}-{code[3:5]}-{code[5:7]}"
    return code


def _normalize_functional_name(name: str) -> str:
    normalized = normalize_text(name or "")
    for suffix in ("预算支出", "支出", "预算"):
        if normalized.endswith(suffix):
            normalized = normalized[: -len(suffix)]
            break
    return normalized


def _functional_name_matches(table_name: str, narrative_name: str) -> bool:
    left = _normalize_functional_name(table_name)
    right = _normalize_functional_name(narrative_name)
    return bool(left and right and left == right)


def _functional_name_identical(table_name: str, narrative_name: str) -> bool:
    """判定用严格比对（口径决议③）：只做全半角/空白归一与首尾引号剥离，
    不去“支出/预算/决算”后缀——后缀差异属“名称多/少字”，须报出。"""
    def strict(value: str) -> str:
        return normalize_text(value or "").strip("“”\"「」『』 ")

    left, right = strict(table_name), strict(narrative_name)
    return bool(left and right and left == right)


def _extract_t5_functional_name_index(
    rows: Sequence[Sequence[Any]],
) -> Dict[str, Dict[str, str]]:
    entries: Dict[str, Dict[str, str]] = {}
    for row in rows:
        cells = [str(cell or "").strip() for cell in row]
        if len(cells) < 4:
            continue
        class_code = cells[0]
        section_code = cells[1]
        item_code = cells[2]
        name = cells[3]
        if not re.fullmatch(r"\d{3}", class_code) or not name:
            continue

        class_display = _format_functional_code(class_code)
        entries.setdefault(
            class_code,
            {
                "name": name,
                "level": "类",
                "code_display": class_display,
                "row_text": f"{class_code} {name}",
            },
        )

        if re.fullmatch(r"\d{2}", section_code):
            section_full_code = f"{class_code}{section_code}"
            section_display = _format_functional_code(section_full_code)
            entries.setdefault(
                section_full_code,
                {
                    "name": name,
                    "level": "款",
                    "code_display": section_display,
                    "row_text": f"{class_code} {section_code} {name}",
                },
            )

            if re.fullmatch(r"\d{2}", item_code):
                item_full_code = f"{section_full_code}{item_code}"
                item_display = _format_functional_code(item_full_code)
                entries[item_full_code] = {
                    "name": name,
                    "level": "项",
                    "code_display": item_display,
                    "row_text": f"{class_code} {section_code} {item_code} {name}",
                }
    return entries


def _candidate_budget_explanation_pages(
    doc: Document, anchors: Dict[str, List[int]]
) -> List[Tuple[int, str]]:
    all_anchor_pages = sorted({page for pages in anchors.values() for page in pages})
    first_table_page = all_anchor_pages[0] if all_anchor_pages else len(doc.page_texts) + 1
    candidates: List[Tuple[int, str]] = []
    for page_num in range(1, min(first_table_page, len(doc.page_texts) + 1)):
        text = doc.page_texts[page_num - 1] or ""
        if not text.strip():
            continue
        if (
            "预算编制说明" in text
            or "财政拨款支出主要内容如下" in text
            or (
                ("类）" in text or "类)" in text)
                and ("款）" in text or "款)" in text)
                and ("项）" in text or "项)" in text)
            )
        ):
            candidates.append((page_num, text))
    return candidates


def _resolve_plain_functional_mention(
    name_index: Dict[str, Dict[str, str]],
    class_name: str,
    section_name: str,
    item_name: str,
    *,
    name_check: bool = False,
) -> Optional[str]:
    """无编码提及回码：按「类名+款名+项名」归一匹配 T5 索引，唯一命中才返回。"""
    if name_check:
        # 名称检查可定位有限文字变体后逐字报差异；金额路径须沿用自身准入，
        # 不能把名称检查的候选回码当成已经取得原件身份的金额操作数。
        from src.services.fiscal_subject_names import subject_name_candidates
        parent = ''
        for width, name in ((3, class_name), (5, section_name), (7, item_name)):
            candidates = subject_name_candidates(name, {
                code: entry.get('name', '') for code, entry in name_index.items()
                if len(code) == width and code.startswith(parent)})
            if len(candidates) != 1:
                if candidates:
                    return None
                # 新的有限变体定位无命中时保留既有规范后缀路径，
                # 如“教育（类）”与“教育支出”；不可使已能报告的差异消失。
                break
            parent = candidates[0]
        else:
            return parent
    item_target = _normalize_functional_name(item_name)
    class_target = _normalize_functional_name(class_name)
    section_target = _normalize_functional_name(section_name)
    if not (item_target and class_target and section_target):
        return None
    hits: List[str] = []
    for code, entry in name_index.items():
        if entry.get("level") != "项":
            continue
        if _normalize_functional_name(entry.get("name", "")) != item_target:
            continue
        cls = name_index.get(code[:3])
        sec = name_index.get(code[:5])
        if not cls or not sec:
            continue
        if _normalize_functional_name(cls.get("name", "")) != class_target:
            continue
        if _normalize_functional_name(sec.get("name", "")) != section_target:
            continue
        hits.append(code)
    return hits[0] if len(hits) == 1 else None


def _extract_budget_functional_narrative_mentions(
    doc: Document,
    anchors: Dict[str, List[int]],
    name_index: Optional[Dict[str, Dict[str, str]]] = None,
) -> Dict[str, List[Dict[str, str]]]:
    mentions: Dict[str, List[Dict[str, str]]] = {}
    for page_num, text in _candidate_budget_explanation_pages(doc, anchors):
        for match in _FUNCTIONAL_NARRATIVE_ENTRY_RE.finditer(text):
            snippet = _snippet(text, match.start(), match.end(), radius=40).replace("\n", " ").strip()
            matched_parts = [
                (match.group("class_code"), match.group("class_name"), "类"),
                (
                    f"{match.group('class_code')}{match.group('section_code')}",
                    match.group("section_name"),
                    "款",
                ),
                (
                    f"{match.group('class_code')}{match.group('section_code')}{match.group('item_code')}",
                    match.group("item_name"),
                    "项",
                ),
            ]
            for code, raw_name, level in matched_parts:
                name = str(raw_name or "").strip(" 　：:；;，,。.")
                if not code or not name:
                    continue
                bucket = mentions.setdefault(code, [])
                if any(
                    item.get("page") == str(page_num)
                    and normalize_text(item.get("name", "")) == normalize_text(name)
                    for item in bucket
                ):
                    continue
                bucket.append(
                    {
                        "page": str(page_num),
                        "name": name,
                        "level": level,
                        "snippet": snippet,
                    }
                )
        # B 档一期 MR-B4：无编码「类名（类）款名（款）项名（项）」形态，
        # 由调用方传入 T5 名称索引回码；解析不出唯一项级条目则跳过。
        if name_index:
            for match in _FUNCTIONAL_NARRATIVE_PLAIN_ENTRY_RE.finditer(text):
                code = _resolve_plain_functional_mention(
                    name_index,
                    match.group("class_name"),
                    match.group("section_name"),
                    match.group("item_name"),
                    name_check=True,
                )
                if not code:
                    continue
                snippet = _snippet(text, match.start(), match.end(), radius=40).replace("\n", " ").strip()
                # 无编码条目也须逐级保留原名，不能仅记录项名而漏掉类/款差异。
                for key, group, level in ((code[:3], 'class_name', '类'),
                                           (code[:5], 'section_name', '款'),
                                           (code, 'item_name', '项')):
                    name = str(match.group(group) or '').strip(' 　：:；;，,。.')
                    bucket = mentions.setdefault(key, [])
                    if any(item.get('page') == str(page_num)
                           and normalize_text(item.get('name', '')) == normalize_text(name) for item in bucket):
                        continue
                    bucket.append(dict(page=str(page_num), name=name, level=level, snippet=snippet))
            # 预算说明另一种常见写法只到“类”：「“一般公共服务支出”科目157万元」。
            # 按归一后的类名回查 T5 唯一类级条目；命中后以表内类名为准记录，
            # 避免把规范的“支出”后缀当成名称多字。
            class_index: Dict[str, List[Tuple[str, Dict[str, str]]]] = {}
            for code, entry in name_index.items():
                if str(entry.get("level") or "") != "类":
                    continue
                normalized = _normalize_functional_name(str(entry.get("name") or ""))
                if normalized:
                    class_index.setdefault(normalized, []).append((code, entry))
            for match in _FUNCTIONAL_NARRATIVE_CLASS_ENTRY_RE.finditer(text):
                normalized = _normalize_functional_name(match.group("class_name"))
                candidates = class_index.get(normalized) or []
                if len(candidates) != 1:
                    continue
                code, entry = candidates[0]
                canonical = str(entry.get("name") or "")
                bucket = mentions.setdefault(code, [])
                if any(item.get('page') == str(page_num)
                       and normalize_text(item.get('name', '')) == normalize_text(canonical)
                       for item in bucket):
                    continue
                snippet = _snippet(text, match.start(), match.end(), radius=40).replace("\n", " ").strip()
                bucket.append(dict(page=str(page_num), name=canonical, level="类", snippet=snippet))
    return mentions


_BUDGET_ITEM_START_RE = re.compile(r"(?:(?<=\n)|^|\s{2,})(?P<marker>\d+\u3001)")
_BUDGET_DELTA_PERCENT_RE = re.compile(
    r"(?P<prev_year>20\d{2})\u5e74(?:\u5f53\u5e74)?\s*(?:\u9884\u7b97\u6267\u884c\u6570|\u9884\u7b97\u6570|\u51b3\u7b97\u6570)?\s*\u4e3a"
    r"\s*(?P<prev>[0-9][0-9,]*(?:\.[0-9]+)?)\u4e07\u5143"
    r"[\s\S]{0,120}?"
    r"(?P<curr_year>20\d{2})\u5e74(?:\u9884\u7b97\u5b89\u6392|\u9884\u7b97\u6570|\u51b3\u7b97\u6570)"
    r"[^0-9]{0,8}\s*(?P<curr>[0-9][0-9,]*(?:\.[0-9]+)?)\u4e07\u5143"
    r"[\s\S]{0,120}?"
    r"\u6bd4(?P=prev_year)\u5e74(?:\u5f53\u5e74)?\s*(?:\u9884\u7b97\u6267\u884c\u6570|\u9884\u7b97\u6570|\u51b3\u7b97\u6570)?\s*"
    r"(?P<direction>\u589e\u52a0|\u51cf\u5c11)(?P<pct>[0-9][0-9,]*(?:\.[0-9]+)?)%",
    re.S,
)
_BUDGET_ITEM_OPENING_AMOUNT_RE = re.compile(
    r"(?:^|\s)\d+\u3001[\s\S]{0,160}?(?P<front>[0-9][0-9,]*(?:\.[0-9]+)?)\u4e07\u5143",
    re.S,
)
_BUDGET_ITEM_ARRANGED_AMOUNT_RE = re.compile(
    r"20\d{2}\u5e74\u9884\u7b97\u5b89\u6392(?P<budget>[0-9][0-9,]*(?:\.[0-9]+)?)\u4e07\u5143"
)


def _iter_budget_explanation_item_segments(
    doc: Document, anchors: Dict[str, List[int]]
) -> List[Tuple[int, str]]:
    segments: List[Tuple[int, str]] = []
    for page_num, text in _candidate_budget_explanation_pages(doc, anchors):
        matches = list(_BUDGET_ITEM_START_RE.finditer(text))
        if not matches:
            continue
        for idx, match in enumerate(matches):
            start = match.start("marker")
            end = matches[idx + 1].start("marker") if idx + 1 < len(matches) else len(text)
            segment = text[start:end].strip()
            if segment:
                segments.append((page_num, segment))
    return segments


def _budget_segment_subject(segment: str) -> str:
    head = re.split(r"[\u3002\uff1b;\n]", segment, maxsplit=1)[0].strip()
    head = re.sub(r"^\d+\u3001", "", head).strip()
    return head[:80] if len(head) > 80 else head


def _infer_budget_scope(doc: Document) -> Optional[str]:
    path_text = str(getattr(doc, "path", "") or "")
    head_text = "\n".join(doc.page_texts[:3])
    if "\u5355\u4f4d\u9884\u7b97" in path_text or "\u5355\u4f4d\u9884\u7b97" in head_text:
        return "unit"
    if "\u90e8\u95e8\u9884\u7b97" in path_text or "\u90e8\u95e8\u9884\u7b97" in head_text:
        return "department"
    return None


#: 条件性表适用性证据（AC-05）：正向资金内容 → applicable；
#: 空表/未安排说明 → not_applicable；无任何痕迹 → unknown。
_CONDITIONAL_POSITIVE_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "BUD_T6": ("政府性基金", "基金预算"),
    "BUD_T7": ("国有资本经营", "国有资本"),
}
#: RC-05：各表种**自己的**"资金关键词 + 正数金额"证据正则——不再共用一条
#: 全文正则（旧实现会把基金预算的金额当作国资表也适用的正面证据）。
_CONDITIONAL_AMOUNT_HINT_RES: Dict[str, re.Pattern] = {
    key: re.compile(
        r"(?:" + "|".join(re.escape(token) for token in keywords) + r")"
        r"[^。；\n]{0,40}?"
        r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:万元|亿元|元)"
    )
    for key, keywords in _CONDITIONAL_POSITIVE_KEYWORDS.items()
}
#: 句内历史年度标记（与 report_year 不同年份的金额不作本年适用证据）
_CONDITIONAL_YEAR_TOKEN_RE = re.compile(r"20\d{2}")
#: 等效负面说明（AGENTS.md：无此项/无相关预算/未安排 均为空表等效证据）
_CONDITIONAL_NEGATIVE_RE = re.compile(
    r"(?:无|未)[^。；\n]{0,10}?(?:政府性基金|基金预算|国有资本)"
)


def _conditional_table_applicability(
    table_key: str,
    all_text: str,
    report_year: Optional[int] = None,
) -> str:
    """条件性表三态判定（AC-05）：applicable / not_applicable / unknown。

    RC-05 收紧：
    - 正面证据必须命中**本表种**的资金关键词，且金额为正数——0/0.00、
      历史年度句子、另一表种的金额都不能证明本年适用；
    - 逐句判定：关键词与金额必须在同一句内，跨句拼接不算。
    """
    keywords = _CONDITIONAL_POSITIVE_KEYWORDS.get(table_key, ())
    has_keyword = any(token in all_text for token in keywords)
    if not has_keyword:
        return "unknown"
    amount_re = _CONDITIONAL_AMOUNT_HINT_RES.get(table_key)
    # 明确"未安排/不涉及/无…安排"说明 → 不涉及（且无金额证据时）
    phrases = [
        _EMPTY_TABLE_EXPECTED_PHRASES.get(table_key, ""),
        "未安排",
        "不涉及",
        "无此项",
    ]
    phrase_hit = any(phrase and phrase in all_text for phrase in phrases) or bool(
        _CONDITIONAL_NEGATIVE_RE.search(all_text)
    )
    if amount_re is not None:
        lines = [line.strip() for line in all_text.splitlines()]
        for index, line in enumerate(lines):
            # PDF/OCR 常把“2024年政府性基金预算”标题与金额拆到相邻行。
            # 仅向前继承最近两条非空标题行，遇到句界/空表说明即停止，避免把
            # 上一章节的历史年度泄漏到后续独立段落。
            context_lines = [line]
            for prior in reversed(lines[max(0, index - 2):index]):
                if not prior:
                    break
                if re.search(r"[。；！？]", prior):
                    break
                context_lines.insert(0, prior)
                if any(token in prior for token in keywords) or _CONDITIONAL_YEAR_TOKEN_RE.search(prior):
                    break
            sentence = " ".join(context_lines)
            if not any(token in sentence for token in keywords):
                continue
            match = amount_re.search(sentence)
            if not match:
                continue
            try:
                amount = Decimal(match.group(1).replace(",", ""))
            except Exception:
                continue
            if amount <= 0:
                continue
            years = {int(y) for y in _CONDITIONAL_YEAR_TOKEN_RE.findall(sentence)}
            if years and report_year is not None and int(report_year) not in years:
                continue
            if any(
                token in sentence
                for token in ("上年", "上一年", "去年", "历年", "历史年度", "历史预算")
            ):
                continue
            return "applicable"
    if phrase_hit:
        return "not_applicable"
    # 有关键词但既无正数金额也无空表说明：证据不足，不判缺表（降误报）
    return "unknown"


class BUD001_StructureAndAnchors(Rule):
    code, severity = "BUD-001", "error"
    desc = "\u9884\u7b97\u4e5d\u5f20\u8868\u5b8c\u6574\u6027\u4e0e\u5fc5\u5907\u7ae0\u8282\u68c0\u67e5"

    #: 资金性表种（政府性基金、国有资本经营）：同样必备；缺表时区分正文
    #: 是否已声明无此预算，以决定严重级别（口径决议②）。
    _CONDITIONAL_TABLE_KEYS = ("BUD_T6", "BUD_T7")
    _FUND_SUBJECTS = {"BUD_T6": "政府性基金预算", "BUD_T7": "国有资本经营预算"}

    @classmethod
    def _declared_no_fund(cls, doc: Document, key: str, all_text: str) -> bool:
        from src.services.fiscal_empty_disclosure import explicit_zero_statement

        state = _conditional_table_applicability(key, all_text, report_year=_infer_report_year(doc))
        if state == "not_applicable":
            return True
        return state != "applicable" and explicit_zero_statement(
            doc.page_texts, cls._FUND_SUBJECTS[key]
        )

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        from src.services.structure_view import structure_view_for_document

        view = structure_view_for_document(doc)
        structure_texts = view["page_texts"]
        anchors = find_budget_anchors(doc, structure_texts)
        doc.anchors = anchors

        all_text = "\n".join(str(text or "") for text in structure_texts)
        unknown_checks: List[str] = []
        for spec in BUDGET_TABLE_SPECS:
            key = spec["key"]
            if not anchors.get(key):
                table_name = _table_display_name(key)
                if not view.get("absence_check_ready"):
                    unknown_checks.append(key)
                    continue
                # 2026-10-22 口径决议②（清单 A-06/A-07）：九张表一律必备，
                # T6/T7 不再按条件表豁免——无此资金也须保留空表并附说明。
                # 正文已明示“无此预算/未安排”的，缺的是空表本身，降为 medium。
                if key in self._CONDITIONAL_TABLE_KEYS and self._declared_no_fund(
                    doc, key, all_text
                ):
                    issues.append(
                        self._issue(
                            f"缺失预算表: {table_name} ({key})；正文已说明无此项预算，"
                            "但仍应保留该表并在表下附空表说明",
                            {"table": key, "table_name": table_name},
                            severity="medium",
                        )
                    )
                    continue
                issues.append(
                    self._issue(
                        f"\u7f3a\u5931\u9884\u7b97\u8868: {table_name} ({key})",
                        {"table": key, "table_name": table_name},
                        severity="error",
                    )
                )

        for spec in BUDGET_TABLE_SPECS:
            key = spec["key"]
            pages = anchors.get(key, [])
            if len(pages) > 2 and not _one_native_table_across_anchor_pages(doc, key, pages):
                table_name = _table_display_name(key)
                issues.append(
                    self._issue(
                        f"\u8868\u9898\u91cd\u590d\u8fc7\u591a: {table_name} ({key}) @ {pages}",
                        {"table": key, "table_name": table_name, "pages": pages},
                        severity="warn" if view.get("absence_check_ready") else "manual_review",
                    )
                )

        for section_id, tokens in _SECTION_TOKENS:
            if not any(_contains_all_tokens(text or "", tokens) for text in structure_texts):
                if not view.get("absence_check_ready"):
                    unknown_checks.append(section_id)
                    continue
                issues.append(
                    self._issue(
                        f"\u7f3a\u5931\u5fc5\u8981\u7ae0\u8282: {section_id}",
                        {"section": section_id},
                        severity="warn",
                    )
                )

        if not view.get("absence_check_ready"):
            pages = view.get("unknown_pages") or []
            reason = f"结构识别尚未完成：物理页 {pages} 缺少完整可用文本，无法确认表或章节缺失；请打开原页图复核。"
            issues.append(self._issue(reason, {
                "pages": pages, "unknown_checks": unknown_checks,
                "structure_status": "unknown", "review_source": "source_pdf_pages",
            }, severity="manual_review"))
            raise RuleDeferred(reason, partial_issues=issues)
        return issues


class BUD002_PlaceholderCheck(Rule):
    code, severity = "BUD-002", "warn"
    desc = "\u9884\u7b97\u6587\u672c\u5360\u4f4d\u7b26\u68c0\u6d4b"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        punctuation_pattern = _PLACEHOLDER_PATTERNS[-1]
        for pidx, text in enumerate(doc.page_texts):
            if not text:
                continue
            toc_page = _is_toc_page(text)
            seen_spans: set[Tuple[int, int]] = set()
            page_hits = 0
            for pat in _PLACEHOLDER_PATTERNS:
                for m in pat.finditer(text):
                    span = (m.start(), m.end())
                    if span in seen_spans:
                        continue
                    if pat is punctuation_pattern:
                        line = _line_for_span(text, m.start(), m.end())
                        if toc_page:
                            continue
                        if _is_toc_leader_line(line):
                            continue
                    seen_spans.add(span)
                    snippet = text[max(0, m.start() - 12): m.end() + 20].replace("\n", " ")
                    issues.append(
                        self._issue(
                            f"\u53ef\u80fd\u5b58\u5728\u672a\u586b\u5145\u5185\u5bb9: {m.group(0)}",
                            {"page": pidx + 1, "pos": m.start()},
                            severity="warn",
                            evidence_text=snippet,
                        )
                    )
                    page_hits += 1
                    # Keep signal focused and avoid flooding on heavily broken pages.
                    if page_hits >= 8:
                        break
                if page_hits >= 8:
                    break
        return issues


class BUD003_YearConsistency(Rule):
    code, severity = "BUD-003", "warn"
    desc = "\u9884\u7b97\u5e74\u4efd\u4e00\u81f4\u6027\u68c0\u67e5"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        report_year = _infer_report_year(doc)
        if not report_year:
            raise RuleDeferred(
                self.code,
                detail="未识别到报告年度",
                unresolved_reasons=["未识别到报告年度"],
            )

        strict_year_issue_pages: set[int] = set()
        for pidx, text in enumerate(doc.page_texts):
            if not text:
                continue
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if not _line_contains_budget_table_title(line):
                    continue
                line_years = sorted(set(_extract_year_candidates(line)))
                if not line_years:
                    continue
                wrong_years = [y for y in line_years if y != report_year]
                if not wrong_years:
                    continue
                wrong_year = wrong_years[0]
                pos = text.find(raw_line)
                issues.append(
                    self._issue(
                        f"\u9884\u7b97\u8868\u6807\u9898\u5e74\u4efd\u7591\u4f3c\u9519\u8bef: \u5e94\u4e3a{report_year}\u5e74, \u547d\u4e2d={wrong_year}\u5e74",
                        {"page": pidx + 1, "pos": pos if pos >= 0 else 0},
                        severity="warn",
                        evidence_text=line,
                    )
                )
                strict_year_issue_pages.add(pidx + 1)
                break

        allowed = {report_year, report_year - 1}
        for pidx, text in enumerate(doc.page_texts):
            if not text:
                continue
            if (pidx + 1) in strict_year_issue_pages:
                continue
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if not _is_target_year_line(line):
                    continue
                line_years = sorted(set(_extract_year_candidates(_strip_citation_years(line))))
                if not line_years:
                    continue
                wrong_years = [year for year in line_years if year not in allowed]
                if not wrong_years:
                    continue
                if any(token in line for token in _YEAR_WHITELIST_TOKENS):
                    continue
                pos = text.find(raw_line)
                issues.append(
                    self._issue(
                        f"\u5e74\u4efd\u53ef\u80fd\u4e0d\u4e00\u81f4: \u62a5\u544a\u5e74={report_year}, \u547d\u4e2d={wrong_years[0]}",
                        {"page": pidx + 1, "pos": pos if pos >= 0 else 0},
                        severity="warn",
                        evidence_text=line,
                    )
                )
                break
        return issues

class BUD101_T1Balance(Rule):
    code, severity = "BUD-101", "error"
    desc = "T1 收入总计 = 支出总计"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        rows, page = _get_budget_table_rows(doc, anchors, "BUD_T1")
        if not rows:
            raise RuleDeferred(
                self.code,
                detail="未找到部门收支总表(T1)表格数据",
                unresolved_reasons=["未找到部门收支总表(T1)表格数据"],
            )

        unit = _resolve_table_unit(doc, page)
        if not unit:
            raise RuleDeferred(
                self.code,
                detail=f"部门收支总表(第{page}页)金额单位未知，无法可靠核验",
                unresolved_reasons=[f"部门收支总表(第{page}页)金额单位未知，无法可靠核验"],
            )

        v_inc, v_exp = _extract_t1_strict(rows, default_unit=unit)
        if v_inc is None or v_exp is None or not (v_inc.is_numeric and v_exp.is_numeric):
            missing = []
            if v_inc is None or not v_inc.is_numeric:
                missing.append("收入总计")
            if v_exp is None or not v_exp.is_numeric:
                missing.append("支出总计")
            raise RuleDeferred(
                self.code,
                detail=f"T1未找到{','.join(missing)}数值",
                unresolved_reasons=[f"T1未找到{','.join(missing)}数值"],
            )

        envelope = compute_dynamic_envelope([v_inc, v_exp])
        inc_d = v_inc.decimal_val or Decimal("0")
        exp_d = v_exp.decimal_val or Decimal("0")
        diff = abs(inc_d - exp_d)
        if amount_difference_exceeds_policy(diff, envelope):
            max_scale = max(v_inc.scale_digits, v_exp.scale_digits, 2)
            return [
                self._issue(
                    f"T1收支总计不一致: 收入={inc_d:.{max_scale}f}, 支出={exp_d:.{max_scale}f} (差额={diff:.{max_scale}f})",
                    {"page": page or 1, "table": "BUD_T1"},
                    severity="error",
                )
            ]
        return []


class BUD102_T3TotalFormula(Rule):
    code, severity = "BUD-102", "error"
    desc = "T3 合计 = 基本支出 + 项目支出"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        rows, page = _get_budget_table_rows(doc, anchors, "BUD_T3")
        if not rows:
            raise RuleDeferred(
                self.code,
                detail="未找到支出预算总表(T3)表格数据",
                unresolved_reasons=["未找到支出预算总表(T3)表格数据"],
            )

        unit = _resolve_table_unit(doc, page)
        if not unit:
            raise RuleDeferred(
                self.code,
                detail=f"支出预算总表(第{page}页)金额单位未知，无法可靠核验",
                unresolved_reasons=[f"支出预算总表(第{page}页)金额单位未知，无法可靠核验"],
            )

        v_total, v_basic, v_project = _extract_t3_strict(rows, default_unit=unit)
        if v_total is None or v_basic is None or v_project is None or not (v_total.is_numeric and v_basic.is_numeric and v_project.is_numeric):
            missing = []
            if v_total is None or not v_total.is_numeric:
                missing.append("合计")
            if v_basic is None or not v_basic.is_numeric:
                missing.append("基本支出")
            if v_project is None or not v_project.is_numeric:
                missing.append("项目支出")
            raise RuleDeferred(
                self.code,
                detail=f"T3未找到{','.join(missing)}数值",
                unresolved_reasons=[f"T3未找到{','.join(missing)}数值"],
            )

        envelope = compute_dynamic_envelope([v_total, v_basic, v_project])
        calc = (v_basic.decimal_val or Decimal("0")) + (v_project.decimal_val or Decimal("0"))
        tot = v_total.decimal_val or Decimal("0")
        diff = abs(tot - calc)
        if amount_difference_exceeds_policy(diff, envelope):
            max_scale = max(v_total.scale_digits, v_basic.scale_digits, v_project.scale_digits, 2)
            return [
                self._issue(
                    f"T3勾稽错误: 合计={tot:.{max_scale}f}, 基本+项目={calc:.{max_scale}f} (差额={diff:.{max_scale}f})",
                    {"page": page or 1, "table": "BUD_T3"},
                    severity="error",
                )
            ]
        return []


class BUD103_T8TotalFormula(Rule):
    code, severity = "BUD-103", "error"
    desc = "T8 合计 = 人员经费 + 公用经费"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        rows, page = _get_budget_table_rows(doc, anchors, "BUD_T8")
        if not rows:
            raise RuleDeferred(
                self.code,
                detail="未找到一般公共预算基本支出表(T8)表格数据",
                unresolved_reasons=["未找到一般公共预算基本支出表(T8)表格数据"],
            )

        unit = _resolve_table_unit(doc, page)
        if not unit:
            raise RuleDeferred(
                self.code,
                detail=f"一般公共预算基本支出表(第{page}页)金额单位未知，无法可靠核验",
                unresolved_reasons=[f"一般公共预算基本支出表(第{page}页)金额单位未知，无法可靠核验"],
            )

        v_total, v_personnel, v_public = _extract_t8_strict(rows, default_unit=unit)
        if v_total is None or v_personnel is None or v_public is None or not (v_total.is_numeric and v_personnel.is_numeric and v_public.is_numeric):
            missing = []
            if v_total is None or not v_total.is_numeric:
                missing.append("合计")
            if v_personnel is None or not v_personnel.is_numeric:
                missing.append("人员经费")
            if v_public is None or not v_public.is_numeric:
                missing.append("公用经费")
            raise RuleDeferred(
                self.code,
                detail=f"T8未找到{','.join(missing)}数值",
                unresolved_reasons=[f"T8未找到{','.join(missing)}数值"],
            )

        envelope = compute_dynamic_envelope([v_total, v_personnel, v_public])
        calc = (v_personnel.decimal_val or Decimal("0")) + (v_public.decimal_val or Decimal("0"))
        tot = v_total.decimal_val or Decimal("0")
        diff = abs(tot - calc)
        if amount_difference_exceeds_policy(diff, envelope):
            max_scale = max(v_total.scale_digits, v_personnel.scale_digits, v_public.scale_digits, 2)
            return [
                self._issue(
                    f"T8勾稽错误: 合计={tot:.{max_scale}f}, 人员+公用={calc:.{max_scale}f} (差额={diff:.{max_scale}f})",
                    {"page": page or 1, "table": "BUD_T8"},
                    severity="error",
                )
            ]
        return []


class BUD104_T9Formula(Rule):
    code, severity = "BUD-104", "error"
    desc = "T9 三公序列公式检查"

    def apply(self, doc: Document) -> List[Issue]:
        # 预算 T9 空表说明：原表金额格全空且表页明示无三公/机关运行经费预算时，
        # 没有金额可复算，按不适用完成（空表说明由 BUD-106 单独核验）。
        from .native_no_activity import budget_empty_three_public_evidence

        empty_proof = budget_empty_three_public_evidence(doc)
        if empty_proof is not None:
            _terms, sources = empty_proof
            reason = "原表明确本年度无三公经费和机关运行经费预算，表内金额格均经原件认证为空白，公式复算不适用"
            from .native_table_arithmetic import receipt

            receipt(self, doc, "three_public:explicit_empty", [], status="not_applicable",
                    formula="literal no-activity disclosure + certified native blank grid",
                    reason=reason, disclosure_sources=sources)
            raise RuleNotApplicable(self.code, reason)

        anchors = find_budget_anchors(doc)
        rows, page = _get_budget_table_rows(doc, anchors, "BUD_T9", include_continuation=False)
        if not rows:
            raise RuleDeferred(
                self.code,
                detail="未找到T9三公经费预算表数据",
                unresolved_reasons=["未找到T9三公经费预算表数据"],
            )

        strict_v = _extract_t9_strict_values(rows)
        if not strict_v or all(sv.reason == "未在表格中找到有效数据行" for sv in strict_v.values()):
            raise RuleDeferred(
                self.code,
                detail="未能解析T9三公经费预算表数值行",
                unresolved_reasons=["未能解析T9三公经费预算表数值行"],
            )

        # 表内因“无此项”而空白的格子不会生成金额事实；说明里明示零时，
        # 以原文明示为证据把对应字段按 0 参与勾稽（不猜扫描件/横线）。
        from .three_public_zero import derived_components, explicit_zero_fields

        zero_fields = explicit_zero_fields("\n".join(doc.page_texts))
        if "car_total" in zero_fields:
            zero_fields.add("car_sub")
        effective = dict(strict_v)
        for key in zero_fields:
            if key in effective and not effective[key].is_numeric:
                effective[key] = StrictValue(
                    raw_text="0", status=STATUS_ZERO,
                    decimal_val=Decimal(0), raw_decimal=Decimal(0),
                    unit="万元", scale_digits=2, col_name=key,
                    reason="说明明示该项为零",
                )
        # 同表算术推导缺失分项（小计=购置+运行；合计=出国+小计+接待）。
        derived = derived_components({
            key: effective[key].decimal_val if effective[key].is_numeric else None
            for key in ("total", "abroad", "reception", "car_sub", "car_buy", "car_run")
        })
        for key, value in derived.items():
            target = "car_sub" if key == "car_total" else key
            if target in effective and not effective[target].is_numeric:
                effective[target] = StrictValue(
                    raw_text=str(value), status=STATUS_ZERO if value == 0 else STATUS_VALID,
                    decimal_val=value, raw_decimal=value,
                    unit="万元", scale_digits=2, col_name=target,
                    reason="同表已知项算术推导",
                )

        issues: List[Issue] = []
        unresolved_reasons: List[str] = []

        # 子公式 1: total == abroad + reception + car_sub
        req1 = ["total", "abroad", "reception", "car_sub"]
        missing1 = [k for k in req1 if not effective[k].is_numeric]
        if missing1:
            unresolved_reasons.append(f"公式1(三公合计)缺少输入项: {','.join(missing1)}")
        else:
            tot = effective["total"].decimal_val
            ab = effective["abroad"].decimal_val
            rec = effective["reception"].decimal_val
            cs = effective["car_sub"].decimal_val
            if tot is not None and ab is not None and rec is not None and cs is not None:
                rhs = ab + rec + cs
                env1 = compute_dynamic_envelope([effective["total"], effective["abroad"], effective["reception"], effective["car_sub"]])
                diff_val = abs(tot - rhs)
                if amount_difference_exceeds_policy(diff_val, env1):
                    max_scale1 = max(effective["total"].scale_digits, effective["abroad"].scale_digits, effective["reception"].scale_digits, effective["car_sub"].scale_digits, 2)
                    issues.append(
                        self._issue(
                            f"T9三公合计不一致: 合计={tot:.{max_scale1}f}, 因公+接待+公车小计={rhs:.{max_scale1}f} (差额={diff_val:.{max_scale1}f})",
                            {"page": page or 1, "table": "BUD_T9"},
                            severity="error",
                        )
                    )

        # 子公式 2: car_sub == car_buy + car_run
        req2 = ["car_sub", "car_buy", "car_run"]
        missing2 = [k for k in req2 if not effective[k].is_numeric]
        if missing2:
            unresolved_reasons.append(f"公式2(公车小计)缺少输入项: {','.join(missing2)}")
        else:
            car_sub = effective["car_sub"].decimal_val
            cb = effective["car_buy"].decimal_val
            cr = effective["car_run"].decimal_val
            if car_sub is not None and cb is not None and cr is not None:
                car_calc = cb + cr
                env2 = compute_dynamic_envelope([effective["car_sub"], effective["car_buy"], effective["car_run"]])
                diff_val2 = abs(car_sub - car_calc)
                if amount_difference_exceeds_policy(diff_val2, env2):
                    max_scale2 = max(effective["car_sub"].scale_digits, effective["car_buy"].scale_digits, effective["car_run"].scale_digits, 2)
                    issues.append(
                        self._issue(
                            f"T9公车小计不一致: 小计={car_sub:.{max_scale2}f}, 购置+运行={car_calc:.{max_scale2}f} (差额={diff_val2:.{max_scale2}f})",
                            {"page": page or 1, "table": "BUD_T9"},
                            severity="error",
                        )
                    )

        if unresolved_reasons:
            raise RuleDeferred(
                self.code,
                detail="; ".join(unresolved_reasons),
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons,
            )

        return issues


def _budget_table_has_nonzero_amount(rows: List[List[Any]]) -> bool:
    """表格是否存在非零金额（MR-4 口径门槛用）。

    跳过表头文本、科目编码（3/5/7 位纯数字，仓库通行约定）与百分比
    单元格；任一真实金额非零即返回 True。
    """
    for row in rows:
        for cell in row:
            text = str(cell or "").strip()
            if not text:
                continue
            compact = text.replace(",", "")
            if compact.isdigit() and len(compact) in (3, 5, 7):
                continue  # 科目编码列
            v = parse_number(text)
            if v is not None and abs(v) > 1e-9 and not text.endswith("%"):
                return True
    return False


_T1_FISCAL_LABEL = re.compile(r"^(?:[一二三四五六七八九十]+[、.．])?财政拨款(?:收入)?(?:合计)?$")


def _t1_fiscal_grant_income(rows: Sequence[Sequence[Any]], default_unit: str = "万元") -> Optional[StrictValue]:
    """T1 收入侧「一、财政拨款收入」行的金额（与 T4 收入总计同口径）；找不到或不唯一返回 None。"""
    found = []
    for row in rows:
        cells = [str(c or "").strip() for c in row]
        for idx, cell in enumerate(cells):
            if not _T1_FISCAL_LABEL.match(re.sub(r"\s+", "", cell)):
                continue
            for value in cells[idx + 1:]:
                parsed = parse_strict_cell(value, default_unit=default_unit)
                if parsed.is_numeric:
                    found.append(parsed)
                    break
                if value:
                    break
            break
    return found[0] if len(found) == 1 else None


class BUD105_CrossTableChecks(Rule):
    code, severity = "BUD-105", "error"
    desc = "表间勾稽关系检查"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)

        t1_rows, t1_page = _get_budget_table_rows(doc, anchors, "BUD_T1")
        t4_rows, t4_page = _get_budget_table_rows(doc, anchors, "BUD_T4")
        t3_rows, t3_page = _get_budget_table_rows(doc, anchors, "BUD_T3")
        t5_rows, t5_page = _get_budget_table_rows(doc, anchors, "BUD_T5")
        t6_rows, _t6_page = _get_budget_table_rows(doc, anchors, "BUD_T6")
        t8_rows, t8_page = _get_budget_table_rows(doc, anchors, "BUD_T8")

        issues: List[Issue] = []
        unresolved_reasons: List[str] = []

        # 检查对 1: T1 ↔ T4 (收入总计、支出总计)
        if t1_rows and t4_rows:
            t1_unit = _resolve_table_unit(doc, t1_page)
            t4_unit = _resolve_table_unit(doc, t4_page)
            if not t1_unit:
                unresolved_reasons.append("BUD_T1单位未识别")
            if not t4_unit:
                unresolved_reasons.append("BUD_T4单位未识别")

            if t1_unit and t4_unit:
                t1_inc_sv, t1_exp_sv = _extract_t1_strict(t1_rows, default_unit=t1_unit)
                t4_inc_sv, t4_exp_sv = _extract_t4_strict(t4_rows, default_unit=t4_unit)

                # 横版总表的总计有时只在列头出现（“支出总计”不是行标签），
                # 旧表行提取会落空；此时用同一版本的总计事实补位，仍以原件
                # 金额为准且不改变比较口径。
                fact_ctx = getattr(doc, "fact_context", None)
                report_year = _infer_report_year(doc)

                def _fact_total(indicator: str, table_code: str):
                    sv, _ref, block = _fact_operand_for_indicator(
                        fact_ctx, indicator, table_code=table_code,
                        report_year=report_year, budget_stages=("预算",),
                    )
                    return sv, block

                if not (t1_inc_sv is not None and t1_inc_sv.is_numeric):
                    sv, block = _fact_total("income_actual", "FIN_01_income_expenditure_total")
                    if sv is not None:
                        t1_inc_sv = sv
                    elif block:
                        unresolved_reasons.append("T1收入总计" + block)
                if not (t1_exp_sv is not None and t1_exp_sv.is_numeric):
                    sv, block = _fact_total("expenditure_actual", "FIN_01_income_expenditure_total")
                    if sv is not None:
                        t1_exp_sv = sv
                    elif block:
                        unresolved_reasons.append("T1支出总计" + block)
                if not (t4_inc_sv is not None and t4_inc_sv.is_numeric):
                    sv, block = _fact_total("income_actual", "FIN_04_fiscal_grant_total")
                    if sv is not None:
                        t4_inc_sv = sv
                    elif block:
                        unresolved_reasons.append("T4收入总计" + block)
                if not (t4_exp_sv is not None and t4_exp_sv.is_numeric):
                    sv, block = _fact_total("expenditure_actual", "FIN_04_fiscal_grant_total")
                    if sv is not None:
                        t4_exp_sv = sv
                    elif block:
                        unresolved_reasons.append("T4支出总计" + block)
                # T1 是全口径（含事业收入、其他收入等），T4 只含财政拨款。T1 的「财政拨款收入」
                # 行与总计不同即有非财拨来源的正面证据：总计不可比，改比同口径的财政拨款收入；
                # 找不到该行时没有口径差证据，保持原总计比较。
                t1_fiscal_sv = _t1_fiscal_grant_income(t1_rows, default_unit=t1_unit)
                non_fiscal = False
                if t1_fiscal_sv is not None and t1_inc_sv is not None and t1_inc_sv.is_numeric:
                    level, _ = classify_amount_diff(
                        t1_inc_sv.decimal_val, t1_fiscal_sv.decimal_val, 1,
                        envelope=compute_dynamic_envelope([t1_inc_sv, t1_fiscal_sv]))
                    non_fiscal = level == "mismatch"
                if non_fiscal:
                    if t4_inc_sv and t4_inc_sv.is_numeric:
                        env = compute_dynamic_envelope([t1_fiscal_sv, t4_inc_sv])
                        diff_level, diff_val = classify_amount_diff(
                            t1_fiscal_sv.decimal_val, t4_inc_sv.decimal_val, 1, envelope=env)
                        if diff_level == "mismatch":
                            max_scale = max(t1_fiscal_sv.scale_digits, t4_inc_sv.scale_digits, 2)
                            issues.append(
                                self._issue(
                                    f"T1财政拨款收入与T4收入总计不一致: T1={t1_fiscal_sv.decimal_val:.{max_scale}f}, "
                                    f"T4={t4_inc_sv.decimal_val:.{max_scale}f} (差额={diff_val:.{max_scale}f})",
                                    _make_cross_table_location(
                                        _make_location_ref(role="T1", page=t1_page, table="BUD_T1", row="财政拨款收入",
                                                           field="财政拨款收入", value=float(t1_fiscal_sv.decimal_val)),
                                        _make_location_ref(role="T4", page=t4_page, table="BUD_T4", row="收入总计",
                                                           field="收入总计", value=float(t4_inc_sv.decimal_val)),
                                        field="财政拨款收入 / 收入总计", row="财政拨款收入",
                                    ),
                                    severity="error",
                                )
                            )
                    else:
                        unresolved_reasons.append("T1与T4收入总计数值缺失")
                else:
                    if t1_inc_sv and t4_inc_sv and t1_inc_sv.is_numeric and t4_inc_sv.is_numeric:
                        env = compute_dynamic_envelope([t1_inc_sv, t4_inc_sv])
                        diff_level, diff_val = classify_amount_diff(t1_inc_sv.decimal_val, t4_inc_sv.decimal_val, 1, envelope=env)
                        if diff_level == "mismatch":
                            max_scale = max(t1_inc_sv.scale_digits, t4_inc_sv.scale_digits, 2)
                            location = _make_cross_table_location(
                                _make_location_ref(
                                    role="T1",
                                    page=t1_page,
                                    table="BUD_T1",
                                    row="收入总计",
                                    field="收入总计",
                                    value=float(t1_inc_sv.decimal_val),
                                ),
                                _make_location_ref(
                                    role="T4",
                                    page=t4_page,
                                    table="BUD_T4",
                                    row="收入总计",
                                    field="收入总计",
                                    value=float(t4_inc_sv.decimal_val),
                                ),
                                field="收入总计",
                                row="收入总计",
                            )
                            issues.append(
                                self._issue(
                                    f"T1与T4收入总计不一致: T1={t1_inc_sv.decimal_val:.{max_scale}f}, T4={t4_inc_sv.decimal_val:.{max_scale}f} (差额={diff_val:.{max_scale}f})",
                                    location,
                                    severity="error",
                                )
                            )
                    else:
                        unresolved_reasons.append("T1与T4收入总计数值缺失")

                    if t1_exp_sv and t4_exp_sv and t1_exp_sv.is_numeric and t4_exp_sv.is_numeric:
                        env = compute_dynamic_envelope([t1_exp_sv, t4_exp_sv])
                        diff_level_e, diff_val_e = classify_amount_diff(t1_exp_sv.decimal_val, t4_exp_sv.decimal_val, 1, envelope=env)
                        if diff_level_e == "mismatch":
                            max_scale = max(t1_exp_sv.scale_digits, t4_exp_sv.scale_digits, 2)
                            location = _make_cross_table_location(
                                _make_location_ref(
                                    role="T1",
                                    page=t1_page,
                                    table="BUD_T1",
                                    row="支出总计",
                                    field="支出总计",
                                    value=float(t1_exp_sv.decimal_val),
                                ),
                                _make_location_ref(
                                    role="T4",
                                    page=t4_page,
                                    table="BUD_T4",
                                    row="支出总计",
                                    field="支出总计",
                                    value=float(t4_exp_sv.decimal_val),
                                ),
                                field="支出总计",
                                row="支出总计",
                            )
                            issues.append(
                                self._issue(
                                    f"T1与T4支出总计不一致: T1={t1_exp_sv.decimal_val:.{max_scale}f}, T4={t4_exp_sv.decimal_val:.{max_scale}f} (差额={diff_val_e:.{max_scale}f})",
                                    location,
                                    severity="error",
                                )
                            )
                    else:
                        unresolved_reasons.append("T1与T4支出总计数值缺失")
        else:
            unresolved_reasons.append("BUD_T1或BUD_T4表格缺失，无法核验收支总计表间勾稽")

        # 检查对 2: T3 ↔ T5 (合计、基本支出、项目支出)
        if t3_rows and t5_rows:
            t3_unit = _resolve_table_unit(doc, t3_page)
            t5_unit = _resolve_table_unit(doc, t5_page)
            if not t3_unit:
                unresolved_reasons.append("BUD_T3单位未识别")
            if not t5_unit:
                unresolved_reasons.append("BUD_T5单位未识别")

            if t3_unit and t5_unit:
                t3_tot_sv, t3_bas_sv, t3_prj_sv = _extract_total_basic_project_strict(t3_rows, default_unit=t3_unit)
                t5_tot_sv, t5_bas_sv, t5_prj_sv = _extract_total_basic_project_strict(t5_rows, default_unit=t5_unit)

                # B 档一期 MR-B2（2026-09-29）：结构性缺失先于口径门槛。
                # 材料的 T3/T5 若根本没有「合计/总计」行（DOC-B1-006 财务收支
                # 预算模板实测整套表无总计行），该检查对**不适用**——这与
                # 「取数失败」必须区分，后者才挂 insufficient 转人工；
                # 结构性缺失由 BUD-102/103 的 insufficient 承载信号。
                if not _budget_table_has_total_row(t3_rows) or not _budget_table_has_total_row(t5_rows):
                    pass  # 结构性缺失：T3↔T5 勾稽不适用，静默跳过
                else:
                    # MR-4（2026-09-28）对偶口径门槛：T3 支出总表是**全口径**，
                    # T5 一般公共预算功能分类表是**一般公共口径**——两者可比的
                    # 前提是「全口径 == 一般公共口径」，即：
                    #   (a) T3 合计 == T4 财政拨款收入总计（无事业收入等非财拨来源）；
                    #   (b) BUD_T6 政府性基金支出表不存在或全零（财拨内无基金分出）。
                    # 任一不成立即识别不出「同一口径的两个总计」，T3↔T5 差额是
                    # 口径差不是材料错误，RuleDeferred 转人工（建管委 2026 预算
                    # 实测：全口径 328,661.81 vs 一般公共 49,376.11，差额
                    # 279,285.70 恰为政府性基金支出，被误报 27.9 亿级不一致）。
                    caliber_notes: List[str] = []
                    comparable = True
                    caliber_verified = False
                    t4_inc_gate = None
                    non_fiscal = Decimal(0)  # T3 合计 − T4 财政拨款总计：事业收入等非财拨来源
                    if t4_rows:
                        t4_unit_gate = _resolve_table_unit(doc, t4_page)
                        if t4_unit_gate:
                            t4_inc_gate, _ = _extract_t4_strict(t4_rows, default_unit=t4_unit_gate)
                    if (
                        t4_inc_gate is not None
                        and t4_inc_gate.is_numeric
                        and t3_tot_sv is not None
                        and t3_tot_sv.is_numeric
                    ):
                        env_gate = compute_dynamic_envelope([t3_tot_sv, t4_inc_gate])
                        caliber_level, _ = classify_amount_diff(
                            t3_tot_sv.decimal_val, t4_inc_gate.decimal_val, 1, envelope=env_gate
                        )
                        if caliber_level == "mismatch":
                            comparable = False
                            non_fiscal = t3_tot_sv.decimal_val - t4_inc_gate.decimal_val
                            caliber_notes.append(
                                f"T3合计({t3_tot_sv.decimal_val})≠T4财政拨款收入总计"
                                f"({t4_inc_gate.decimal_val})，支出总表含非财拨来源"
                            )
                    # T4 缺失/不可解析时不启用门槛：没有口径差的正面证据就保持
                    # 原比较行为（Batch-B R5/R6 纪律——部分列缺失不得吞掉已可
                    # 确认的总量不一致），避免把既有回归打成 Deferred。
                    if t6_rows and _budget_table_has_nonzero_amount(t6_rows):
                        # B 档一期 MR-B2：门槛从「T6 非零即转人工」升级为
                        # 「差额=T6 已实证才放行」。T3−T5 恰等于 T6 政府性基金
                        # 支出合计（动态包络内）→ 口径差被正面证据证实，两表
                        # 本不可比且相互印证，直接放行（不产 error 也不挂
                        # unresolved）；差额对不上 T6 或 T6 金额取不到 → 保持
                        # RuleDeferred，绝不拿口径差名义吞掉真差异。
                        t6_verified = False
                        if (
                            t3_tot_sv is not None and t3_tot_sv.is_numeric
                            and t5_tot_sv is not None and t5_tot_sv.is_numeric
                        ):
                            t6_unit_gate = _resolve_table_unit(doc, _t6_page)
                            if t6_unit_gate:
                                t6_total_sv, _, _ = _extract_total_basic_project_strict(
                                    t6_rows, default_unit=t6_unit_gate
                                )
                            else:
                                t6_total_sv = None
                            if t6_total_sv is not None and t6_total_sv.is_numeric:
                                _, caliber_diff_val = classify_amount_diff(
                                    t3_tot_sv.decimal_val,
                                    t5_tot_sv.decimal_val,
                                    1,
                                    envelope=compute_dynamic_envelope([t3_tot_sv, t5_tot_sv]),
                                )
                                env_t6 = compute_dynamic_envelope([t3_tot_sv, t6_total_sv])
                                # 差额 = 政府性基金支出 +（若有）非财拨来源，两项都来自表内实证。
                                t6_level, _ = classify_amount_diff(
                                    caliber_diff_val, t6_total_sv.decimal_val + non_fiscal, 1, envelope=env_t6
                                )
                                if t6_level in ("ok", "rounding_hint"):
                                    t6_verified = True
                        if t6_verified:
                            caliber_verified = True
                            comparable = True
                        else:
                            comparable = False
                            if t3_tot_sv is not None and t3_tot_sv.is_numeric and t5_tot_sv is not None and t5_tot_sv.is_numeric:
                                _, diff_show = classify_amount_diff(
                                    t3_tot_sv.decimal_val,
                                    t5_tot_sv.decimal_val,
                                    1,
                                    envelope=compute_dynamic_envelope([t3_tot_sv, t5_tot_sv]),
                                )
                                caliber_notes.append(
                                    f"T3−T5差额({diff_show})未获 T6 政府性基金支出金额实证"
                                )
                            else:
                                caliber_notes.append(
                                    "存在政府性基金预算支出（BUD_T6 非零），T5 仅覆盖一般公共口径"
                                )
                    if (not comparable and non_fiscal and not (t6_rows and _budget_table_has_nonzero_amount(t6_rows))
                            and t5_tot_sv is not None and t5_tot_sv.is_numeric):
                        # 没有政府性基金支出时，T3−T5 应恰为非财拨来源（即 T5 合计 = T4 财政拨款总计）。
                        level_nf, _ = classify_amount_diff(
                            t3_tot_sv.decimal_val - t5_tot_sv.decimal_val, non_fiscal, 1,
                            envelope=compute_dynamic_envelope([t3_tot_sv, t5_tot_sv, t4_inc_gate]))
                        if level_nf in ("ok", "rounding_hint"):
                            caliber_verified = comparable = True
                    if not comparable:
                        unresolved_reasons.append(
                            "T3↔T5对偶口径不可比（" + "；".join(caliber_notes) + "），差额属口径差，转人工"
                        )
                    elif caliber_verified:
                        # T3−T5 == T6 已实证：全口径 vs 一般公共口径本不可比，
                        # 逐字段比较不适用（不产 error、不挂 unresolved）。
                        pass
                    else:
                        for (name, sv3, sv5) in [("合计", t3_tot_sv, t5_tot_sv), ("基本支出", t3_bas_sv, t5_bas_sv), ("项目支出", t3_prj_sv, t5_prj_sv)]:
                            if sv3 and sv5 and sv3.is_numeric and sv5.is_numeric:
                                env = compute_dynamic_envelope([sv3, sv5])
                                diff_l, diff_v = classify_amount_diff(sv3.decimal_val, sv5.decimal_val, 1, envelope=env)
                                if diff_l == "mismatch":
                                    max_scale = max(sv3.scale_digits, sv5.scale_digits, 2)
                                    location = _make_cross_table_location(
                                        _make_location_ref(
                                            role="T3",
                                            page=t3_page,
                                            table="BUD_T3",
                                            row="合计",
                                            field=name,
                                            value=float(sv3.decimal_val),
                                        ),
                                        _make_location_ref(
                                            role="T5",
                                            page=t5_page,
                                            table="BUD_T5",
                                            row="合计",
                                            field=name,
                                            value=float(sv5.decimal_val),
                                        ),
                                        field=name,
                                        row="合计",
                                    )
                                    issues.append(
                                        self._issue(
                                            f"T3与T5{name}不一致: T3={sv3.decimal_val:.{max_scale}f}, T5={sv5.decimal_val:.{max_scale}f} (差额={diff_v:.{max_scale}f})",
                                            location,
                                            severity="error",
                                        )
                                    )
                            else:
                                unresolved_reasons.append(f"T3与T5{name}数值缺失")
        else:
            unresolved_reasons.append("BUD_T3或BUD_T5表格缺失，无法核验T3↔T5勾稽")

        # 检查对 3: T3 ↔ T8 (T3基本支出 ↔ T8合计)
        if t3_rows and t8_rows:
            t3_unit = _resolve_table_unit(doc, t3_page)
            t8_unit = _resolve_table_unit(doc, t8_page)
            if not t3_unit:
                unresolved_reasons.append("BUD_T3单位未识别")
            if not t8_unit:
                unresolved_reasons.append("BUD_T8单位未识别")

            if t3_unit and t8_unit:
                t3_tot_gate, t3_bas_sv, _ = _extract_total_basic_project_strict(t3_rows, default_unit=t3_unit)
                t8_tot_sv, _, _ = _extract_t8_strict(t8_rows, default_unit=t8_unit)
                # T3 是全口径，T8 只是一般公共预算基本支出。T3 合计≠T4 财政拨款总计（有非财拨
                # 来源）或有政府性基金支出时两者不可比，改用同为一般公共口径的 T5 基本支出；
                # 没有口径差的正面证据时保持原比较。
                left_rows, left_sv, left_role, left_page = t3_rows, t3_bas_sv, "T3", t3_page
                t4_unit_gate = _resolve_table_unit(doc, t4_page) if t4_rows else None
                t4_inc_gate = _extract_t4_strict(t4_rows, default_unit=t4_unit_gate)[0] if t4_unit_gate else None
                broader = bool(t6_rows and _budget_table_has_nonzero_amount(t6_rows)) or (
                    t3_tot_gate is not None and t3_tot_gate.is_numeric
                    and t4_inc_gate is not None and t4_inc_gate.is_numeric
                    and classify_amount_diff(t3_tot_gate.decimal_val, t4_inc_gate.decimal_val, 1,
                                             envelope=compute_dynamic_envelope([t3_tot_gate, t4_inc_gate]))[0] == "mismatch")
                if broader:
                    t5_unit_gate = _resolve_table_unit(doc, t5_page) if t5_rows else None
                    t5_bas_gate = (_extract_total_basic_project_strict(t5_rows, default_unit=t5_unit_gate)[1]
                                   if t5_unit_gate else None)
                    left_rows, left_sv, left_role, left_page = t5_rows, t5_bas_gate, "T5", t5_page

                # B 档一期 MR-B2：T3/T8 无「合计/总计」行属结构性缺失（DOC-B1-006
                # 财务收支预算模板实测），检查对不适用；与取数失败严格区分。
                if not left_rows or not _budget_table_has_total_row(left_rows) or not _budget_table_has_total_row(t8_rows):
                    pass
                elif left_sv and t8_tot_sv and left_sv.is_numeric and t8_tot_sv.is_numeric:
                    t3_bas_sv = left_sv
                    env = compute_dynamic_envelope([t3_bas_sv, t8_tot_sv])
                    diff_l8, diff_v8 = classify_amount_diff(t3_bas_sv.decimal_val, t8_tot_sv.decimal_val, 1, envelope=env)
                    if diff_l8 == "mismatch":
                        max_scale = max(t3_bas_sv.scale_digits, t8_tot_sv.scale_digits, 2)
                        location = _make_cross_table_location(
                            _make_location_ref(
                                role=left_role,
                                page=left_page,
                                table=f"BUD_{left_role}",
                                row="合计",
                                field="基本支出",
                                value=float(t3_bas_sv.decimal_val),
                            ),
                            _make_location_ref(
                                role="T8",
                                page=t8_page,
                                table="BUD_T8",
                                row="合计",
                                field="合计",
                                value=float(t8_tot_sv.decimal_val),
                            ),
                            field="基本支出 / 合计",
                            row="合计",
                        )
                        issues.append(
                            self._issue(
                                f"{left_role}基本支出与T8合计不一致: {left_role}={t3_bas_sv.decimal_val:.{max_scale}f}, T8={t8_tot_sv.decimal_val:.{max_scale}f} (差额={diff_v8:.{max_scale}f})",
                                location,
                                severity="error",
                            )
                        )
                else:
                    unresolved_reasons.append(f"{left_role}基本支出或T8合计数值缺失")
        else:
            unresolved_reasons.append("BUD_T3或BUD_T8表格缺失，无法核验T3基本支出↔T8合计勾稽")

        if unresolved_reasons:
            raise RuleDeferred(
                self.code,
                detail="; ".join(unresolved_reasons),
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons,
            )

        return issues


class BUD106_EmptyTableStatement(Rule):
    code, severity = "BUD-106", "error"
    desc = "T6/T7/T9\u7a7a\u8868\u8bf4\u660e\u68c0\u67e5"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        issues: List[Issue] = []
        unresolved_reasons: List[str] = []

        checks = ("BUD_T6", "BUD_T7", "BUD_T9")
        checked_count = 0
        for table_key in checks:
            rows, page = _get_budget_table_rows(doc, anchors, table_key, include_continuation=False)
            if not page:
                unresolved_reasons.append(f"{table_key}表格未定位到")
                continue

            checked_count += 1
            page_text = doc.page_texts[page - 1] if page - 1 < len(doc.page_texts) else ""
            table_name = _table_display_name(table_key)
            expected_phrase = _EMPTY_TABLE_EXPECTED_PHRASES.get(table_key, "")
            keywords = _EMPTY_TABLE_NOTE_KEYWORDS.get(table_key, ())

            has_empty_note = _has_structured_empty_note(page_text, table_key)
            has_expected_phrase = bool(expected_phrase and expected_phrase in page_text)
            has_table_keywords = any(token in page_text for token in keywords)
            wrong_phrase = _find_foreign_empty_phrase(page_text, table_key)
            is_empty = _table_is_effectively_empty(rows or [])

            if wrong_phrase:
                table_name = _table_display_name(table_key)
                issues.append(
                    self._issue(
                        f"{table_name} ({table_key})\u7a7a\u8868\u6ce8\u91ca\u7591\u4f3c\u5957\u6a21\u677f\uff1a\u5f53\u524d\u9875\u9762\u51fa\u73b0\u300c{wrong_phrase}\u300d\uff0c\u5efa\u8bae\u6539\u4e3a\u300c{expected_phrase}\u300d\u6216\u540c\u4e49\u89c4\u8303\u8bf4\u6cd5",
                        {"page": page, "table": table_key, "table_name": table_name},
                        severity="error",
                    )
                )
                continue

            if has_empty_note and not has_table_keywords:
                issues.append(
                    self._issue(
                        f"{table_name} ({table_key})\u5df2\u6709\u7a7a\u8868\u6ce8\u91ca\uff0c\u4f46\u7f3a\u5c11\u4e0e\u8be5\u8868\u5bf9\u5e94\u7684\u53e3\u5f84\u5173\u952e\u8bcd\uff08\u5efa\u8bae\u5305\u542b\u300c{expected_phrase}\u300d\u6216\u540c\u4e49\u8868\u8ff0\uff09",
                        {"page": page, "table": table_key, "table_name": table_name},
                        severity="error",
                    )
                )
                continue

            # 编制说明已明示该项为 0，是等效的空表说明（条件性表格无此项不直接判错）。
            from src.services.fiscal_empty_disclosure import explicit_zero_statement

            subject = {"BUD_T6": "政府性基金预算", "BUD_T7": "国有资本经营预算"}.get(table_key)
            explained = bool(subject) and explicit_zero_statement(doc.page_texts, subject)
            if is_empty and not (has_expected_phrase or has_empty_note or explained):
                issues.append(
                    self._issue(
                        f"{table_name} ({table_key})\u4e3a\u7a7a\u8868\uff0c\u4f46\u7f3a\u5c11\u89c4\u8303\u6ce8\u91ca\u8bf4\u660e\uff08\u5efa\u8bae\u5305\u542b\u300c{expected_phrase}\u300d\u6216\u300c{_EMPTY_TABLE_NOTE_TOKEN}\u300d\uff09",
                        {"page": page, "table": table_key, "table_name": table_name},
                        severity="error",
                    )
                )

        if checked_count == 0:
            raise RuleDeferred(
                self.code,
                detail="T6/T7/T9空表说明检查前置表格均未定位到",
                unresolved_reasons=unresolved_reasons,
            )

        return issues


class BUD107_TextTableConsistency(Rule):
    code, severity = "BUD-107", "warn"
    desc = "表内数字与文字说明一致性"

    #: T9 事实科目名 → 严格值键（预算材料：指标=budget 的行科目）
    _T9_FACT_SUBJECTS: Dict[str, Tuple[str, ...]] = {
        "total": ("合计", "总计"),
        "abroad": ("因公出国",),
        "reception": ("公务接待",),
        "org_run": ("机关运行",),
    }

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        issues: List[Issue] = []
        unresolved_reasons: List[str] = []
        checked_count = 0

        # SYS-03（AC-03）：叙述金额绑定本年度；统一事实（AC-01）优先作为
        # 表侧操作数；每个表文关系写关系级回执（AC-04）。
        report_year = _infer_report_year(doc)
        fact_ctx = getattr(doc, "fact_context", None)
        all_text = "\n".join(doc.page_texts)
        primary_org = _infer_document_org_name(doc)
        other_org_names = _other_document_org_names(all_text, primary_org, report_year)
        owner_aliases = _document_org_aliases(all_text, primary_org, report_year)

        def extract_for_subject(patterns: Sequence[str], **kwargs: Any):
            # 空表分支可用认证到的 fiscal_year 覆盖弱推断，避免把本年金额
            # 当成“上年/历史口径”排除后漏掉正文正数。
            year = kwargs.pop("year", report_year)
            return _extract_text_strict_by_patterns_for_year(
                all_text,
                patterns,
                year,
                default_unit="万元",
                excluded_org_names=other_org_names,
                owner_aliases=owner_aliases,
                **kwargs,
            )

        t1_rows, t1_page = _get_budget_table_rows(doc, anchors, "BUD_T1")
        t4_rows, t4_page = _get_budget_table_rows(doc, anchors, "BUD_T4")

        # AC-01/RC-01：事实解析提到表分支之前——事实是第一取数源而非旧表
        # 的补丁；"没有旧二维表、只有事实"的材料同样完成表文比对。
        fact_inc_sv, fact_inc_ref, fact_inc_block = _fact_operand_for_indicator(
            fact_ctx,
            "income_actual",
            table_code="FIN_01_income_expenditure_total",
            report_year=report_year,
            budget_stages=("预算",),
        )
        fact_exp_sv, fact_exp_ref, fact_exp_block = _fact_operand_for_indicator(
            fact_ctx,
            "expenditure_actual",
            table_code="FIN_01_income_expenditure_total",
            report_year=report_year,
            budget_stages=("预算",),
        )
        if t1_rows and t1_page or fact_inc_sv is not None or fact_exp_sv is not None or fact_inc_block or fact_exp_block:
            checked_count += 1
            unit = _resolve_table_unit(doc, t1_page) if t1_rows and t1_page else "万元"
            if t1_rows and t1_page and not unit:
                unresolved_reasons.append("T1单位未识别")
            else:
                if t1_rows and t1_page:
                    t1_inc_sv, t1_exp_sv = _extract_t1_strict(t1_rows, default_unit=unit)
                else:
                    t1_inc_sv, t1_exp_sv = None, None
                # RC-01：事实存在但被识别风险压住（ambiguous/low_confidence/
                # 歧义）时转未完成——不静默回退旧表值，否则校正后的差异
                # 会凭空消失。
                if fact_inc_sv is not None:
                    t1_inc_sv = fact_inc_sv
                elif fact_inc_block is not None:
                    t1_inc_sv = None
                if fact_exp_sv is not None:
                    t1_exp_sv = fact_exp_sv
                elif fact_exp_block is not None:
                    t1_exp_sv = None
                # AC-03：叙述金额按年度绑定提取，不再全文取首个匹配
                text_inc_sv, notes_inc = extract_for_subject(
                    [r"收入预算\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                    qualifier_tokens=_FUND_SCOPE_QUALIFIER_TOKENS,
                    forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                )
                text_exp_sv, notes_exp = extract_for_subject(
                    [r"支出预算\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                    qualifier_tokens=_FUND_SCOPE_QUALIFIER_TOKENS,
                    forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                )
                # 消歧留痕只在提取失败时升格为未完成原因；成功取值时仅是
                # 信息性说明，不能把"排除了历史/口径分项"当检查未完成。
                if text_inc_sv is None:
                    unresolved_reasons.extend(notes_inc)
                if text_exp_sv is None:
                    unresolved_reasons.extend(notes_exp)

                if t1_inc_sv is None or text_inc_sv is None:
                    if fact_inc_block:
                        unresolved_reasons.append(f"T1收入预算{fact_inc_block}")
                    unresolved_reasons.append("T1收入预算或文本未提取到")
                    _append_relation_receipt(
                        doc, self.code, "T1:income_budget:text_vs_table",
                        operand_fact_ids=[fact_inc_ref.fact_uid] if fact_inc_ref else [],
                        formula="text.收入预算 == table.T1.收入 (万元)",
                        status="insufficient_data",
                        incomplete_reason="T1收入预算或文本未提取到",
                        tolerance=_portable_amount_tolerance(),
                    )
                else:
                    env = _text_vs_table_envelope(text_inc_sv, t1_inc_sv)
                    diff_l, diff_v, rounded = _classify_text_vs_table(text_inc_sv, t1_inc_sv, env)
                    if diff_l == "mismatch":
                        max_scale = max(t1_inc_sv.scale_digits, text_inc_sv.scale_digits, 2)
                        issues.append(
                            self._issue(
                                f"文本收入预算与T1不一致: 文本={text_inc_sv.decimal_val:.{max_scale}f}万元, 表={t1_inc_sv.decimal_val:.{max_scale}f}万元"
                                f"{_rounding_note(diff_l, rounded)}",
                                {"page": t1_page, "table": "BUD_T1"},
                                severity="warn",
                                check_relation_id=f"{self.code}:T1:income_budget:text_vs_table",
                                fact_ids=[fact_inc_ref.fact_uid] if fact_inc_ref else [],
                                evidence_ids=list(fact_inc_ref.evidence_ids or []) if fact_inc_ref else [],
                            )
                        )
                    _append_relation_receipt(
                        doc, self.code, "T1:income_budget:text_vs_table",
                        operand_fact_ids=[fact_inc_ref.fact_uid] if fact_inc_ref else [],
                        formula="text.收入预算 == table.T1.收入 (万元)",
                        status="fail" if diff_l == "mismatch" else "pass",
                        tolerance=_portable_amount_tolerance(env),
                    )

                if t1_exp_sv is None or text_exp_sv is None:
                    if fact_exp_block:
                        unresolved_reasons.append(f"T1支出预算{fact_exp_block}")
                    unresolved_reasons.append("T1支出预算或文本未提取到")
                    _append_relation_receipt(
                        doc, self.code, "T1:expenditure_budget:text_vs_table",
                        operand_fact_ids=[fact_exp_ref.fact_uid] if fact_exp_ref else [],
                        formula="text.支出预算 == table.T1.支出 (万元)",
                        status="insufficient_data",
                        incomplete_reason="T1支出预算或文本未提取到",
                        tolerance=_portable_amount_tolerance(),
                    )
                else:
                    env_e = _text_vs_table_envelope(text_exp_sv, t1_exp_sv)
                    diff_le, diff_ve, rounded_e = _classify_text_vs_table(text_exp_sv, t1_exp_sv, env_e)
                    if diff_le == "mismatch":
                        max_scale = max(t1_exp_sv.scale_digits, text_exp_sv.scale_digits, 2)
                        issues.append(
                            self._issue(
                                f"文本支出预算与T1不一致: 文本={text_exp_sv.decimal_val:.{max_scale}f}万元, 表={t1_exp_sv.decimal_val:.{max_scale}f}万元"
                                f"{_rounding_note(diff_le, rounded_e)}",
                                {"page": t1_page, "table": "BUD_T1"},
                                severity="warn",
                                check_relation_id=f"{self.code}:T1:expenditure_budget:text_vs_table",
                                fact_ids=[fact_exp_ref.fact_uid] if fact_exp_ref else [],
                                evidence_ids=list(fact_exp_ref.evidence_ids or []) if fact_exp_ref else [],
                            )
                        )
                    _append_relation_receipt(
                        doc, self.code, "T1:expenditure_budget:text_vs_table",
                        operand_fact_ids=[fact_exp_ref.fact_uid] if fact_exp_ref else [],
                        formula="text.支出预算 == table.T1.支出 (万元)",
                        status="fail" if diff_le == "mismatch" else "pass",
                        tolerance=_portable_amount_tolerance(env_e),
                    )
        else:
            unresolved_reasons.append("BUD_T1表格未定位到")

        fact_t4_sv,fact_t4_ref,fact_t4_block=_fact_operand_for_indicator(
            fact_ctx,'expenditure_actual',table_code='FIN_04_fiscal_grant_total',
            report_year=report_year,budget_stages=('预算',))
        if t4_rows and t4_page or fact_t4_sv is not None or fact_t4_block:
            checked_count += 1
            unit = _resolve_table_unit(doc, t4_page) if t4_rows and t4_page else '万元'
            if not unit:
                unresolved_reasons.append("T4单位未识别")
            else:
                _, t4_exp_sv = _extract_t4_strict(t4_rows, default_unit=unit) if t4_rows else (None,None)
                if fact_t4_sv is not None:t4_exp_sv=fact_t4_sv
                elif fact_t4_block:
                    t4_exp_sv=None
                    unresolved_reasons.append('T4财政拨款支出'+fact_t4_block)
                # AC-03：叙述金额按年度绑定提取
                text_fin_exp_sv, notes_t4 = extract_for_subject(
                    [r"财政拨款支出预算\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                    forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                )
                if text_fin_exp_sv is None:
                    unresolved_reasons.extend(notes_t4)
                if t4_exp_sv is None or text_fin_exp_sv is None:
                    unresolved_reasons.append("T4财政拨款支出或文本未提取到")
                    _append_relation_receipt(
                        doc, self.code, "T4:fiscal_grant_expense:text_vs_table",
                        formula="text.财政拨款支出预算 == table.T4.支出 (万元)",
                        status="insufficient_data",
                        incomplete_reason="T4财政拨款支出或文本未提取到",
                        tolerance=_portable_amount_tolerance(),
                    )
                else:
                    env = _text_vs_table_envelope(text_fin_exp_sv, t4_exp_sv)
                    diff_l, diff_v, rounded = _classify_text_vs_table(text_fin_exp_sv, t4_exp_sv, env)
                    if diff_l == "mismatch":
                        max_scale = max(t4_exp_sv.scale_digits, text_fin_exp_sv.scale_digits, 2)
                        issues.append(
                            self._issue(
                                f"文本财政拨款支出预算与T4不一致: 文本={text_fin_exp_sv.decimal_val:.{max_scale}f}万元, 表={t4_exp_sv.decimal_val:.{max_scale}f}万元"
                                f"{_rounding_note(diff_l, rounded)}",
                                {"page": t4_page, "table": "BUD_T4"},
                                severity="warn",
                                check_relation_id=f"{self.code}:T4:fiscal_grant_expense:text_vs_table",
                            )
                        )
                    _append_relation_receipt(
                        doc, self.code, "T4:fiscal_grant_expense:text_vs_table",
                        formula="text.财政拨款支出预算 == table.T4.支出 (万元)",
                        status="fail" if diff_l == "mismatch" else "pass",
                        tolerance=_portable_amount_tolerance(env),
                    )
        else:
            unresolved_reasons.append("BUD_T4表格未定位到")

        # AC-01/RC-01：三公事实解析提到表分支之前——表侧以事实为第一取数源；
        # 同格事实被识别风险压住时，旧表值一并按缺数处理，不静默沿用。
        from .native_no_activity import budget_empty_three_public_evidence

        t9_empty_proof = budget_empty_three_public_evidence(doc)
        fact_t9: Dict[str, Any] = {}
        fact_t9_refs: Dict[str, Any] = {}
        fact_t9_blocked: Dict[str, str] = {}
        t9_rows: Optional[List[List[str]]] = None
        t9_page: Optional[int] = None

        def _value_sv(label: str, value: Decimal, reason: str) -> StrictValue:
            return StrictValue(
                raw_text=str(value), status=STATUS_ZERO if value == 0 else STATUS_VALID,
                decimal_val=value, raw_decimal=value,
                unit="万元", scale_digits=2, col_name=label, reason=reason,
            )

        def _zero_sv(label: str) -> StrictValue:
            return _value_sv(label, Decimal(0), "说明明示该项为零")

        if t9_empty_proof is not None:
            # 空表说明证实表侧金额为 0，但正文仍可能残留上年/他项正数：
            # 逐项提取正文并与 0 比对，正文未提或明示零时才记不适用/通过。
            _terms, empty_sources = t9_empty_proof
            # 空表认证已把 fiscal_year 与原件网格绑定，正文取数沿用同一口径。
            certified_year = getattr(fact_ctx, "fiscal_year", None) or report_year
            if empty_sources:
                try:
                    t9_page = int(empty_sources[0].get("page") or 0) or None
                except (TypeError, ValueError):
                    t9_page = None
            from .three_public_zero import explicit_zero_fields

            zero_fields = explicit_zero_fields(all_text)
            text_values: Dict[str, Any] = {}
            text_values["total"] = extract_for_subject(
                [r"三公”?\s*经费预算数(?:为)?\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                year=certified_year,
            )[0]
            text_values["abroad"] = extract_for_subject(
                [r"因公出国（?境）?费\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                year=certified_year,
            )[0]
            text_values["reception"] = extract_for_subject(
                [r"公务接待费\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                year=certified_year,
            )[0]
            text_values["org_run"] = extract_for_subject(
                [r"机关运行经费预算(?:为)?\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                year=certified_year,
            )[0]
            for key, label in (
                ("total", "三公合计"),
                ("abroad", "因公出国费"),
                ("reception", "公务接待费"),
                ("org_run", "机关运行经费"),
            ):
                text_sv = text_values.get(key)
                if text_sv is None and key in zero_fields:
                    text_sv = _zero_sv(key)
                if text_sv is None or not text_sv.is_numeric:
                    _append_relation_receipt(
                        doc, self.code, f"T9:{key}:text_vs_table",
                        formula=f"text.{label}预算数 == table.T9.{label} (万元)",
                        status="not_applicable",
                        incomplete_reason=(
                            "原表明确无三公经费和机关运行经费预算，正文未写该项金额或金额无法唯一确认"
                        ),
                        tolerance=_portable_amount_tolerance(),
                    )
                    continue
                table_zero = _zero_sv(key)
                env = _text_vs_table_envelope(text_sv, table_zero)
                diff_l, diff_v, rounded = _classify_text_vs_table(text_sv, table_zero, env)
                if diff_l == "mismatch":
                    issues.append(
                        self._issue(
                            f"文字说明与T9不一致({label}): 文本={text_sv.decimal_val:.2f}, 表=0.00 (差额={diff_v:.2f})"
                            f"{_rounding_note(diff_l, rounded)}",
                            {"page": t9_page or 1, "table": "BUD_T9"},
                            severity="warn",
                            check_relation_id=f"{self.code}:T9:{key}:text_vs_table",
                        )
                    )
                _append_relation_receipt(
                    doc, self.code, f"T9:{key}:text_vs_table",
                    formula=f"text.{label}预算数 == table.T9.{label} (万元)",
                    status="fail" if diff_l == "mismatch" else "pass",
                    tolerance=_portable_amount_tolerance(env),
                )
        else:
            for key, tokens in self._T9_FACT_SUBJECTS.items():
                sv, ref, block = _fact_operand_for_indicator(
                    fact_ctx,
                    "budget",
                    table_code="FIN_07_three_public",
                    subject_tokens=tokens,
                    report_year=report_year,
                    budget_stages=("预算",),
                )
                if sv is not None:
                    fact_t9[key] = sv
                    fact_t9_refs[key] = ref
                elif block:
                    fact_t9_blocked[key] = block
            t9_rows, t9_page = _get_budget_table_rows(doc, anchors, "BUD_T9", include_continuation=False)
        if (t9_rows and t9_page) or fact_t9 or fact_t9_blocked:
            unit = None
            if t9_rows and t9_page:
                unit = _resolve_table_unit(doc, t9_page)
                if not unit:
                    unresolved_reasons.append("BUD_T9单位未识别")
            t9_strict: Dict[str, Any] = {}
            if t9_rows and t9_page and unit:
                t9_strict = _extract_t9_strict_values(t9_rows, default_unit=unit)
            for key, sv in fact_t9.items():
                t9_strict[key] = sv
            for key in fact_t9_blocked:
                # 事实被拒 → 该格旧表值同样不可信，按缺数处理
                t9_strict.pop(key, None)
            for key, block in fact_t9_blocked.items():
                unresolved_reasons.append(f"T9 {key} {block}")
            # 说明明示“无公务接待费”“无机关运行经费”时，表内空白格按 0 参与比对。
            from .three_public_zero import derived_components, explicit_zero_fields

            zero_fields = explicit_zero_fields(all_text)

            if t9_rows and t9_page:
                for key in ("reception", "org_run"):
                    if key in zero_fields and (
                        key not in t9_strict or not t9_strict[key].is_numeric
                    ):
                        t9_strict[key] = _zero_sv(key)
                derived_t9 = derived_components({
                    key: t9_strict[key].decimal_val
                    if key in t9_strict and t9_strict[key].is_numeric else None
                    for key in ("total", "abroad", "reception", "car_sub", "car_buy", "car_run")
                })
                for key, value in derived_t9.items():
                    target = "car_sub" if key == "car_total" else key
                    if target not in t9_strict or not t9_strict[target].is_numeric:
                        t9_strict[target] = _value_sv(target, value, "同表已知项算术推导")
            if not t9_strict:
                unresolved_reasons.append("BUD_T9数值提取失败")
            else:
                checked_count += 1
                # AC-03：三公叙述金额按年度绑定提取
                text_total_sv, notes_total = extract_for_subject(
                    [r"三公”?\s*经费预算数(?:为)?\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                    forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                )
                text_abroad_sv, notes_abroad = extract_for_subject(
                    [r"因公出国（?境）?费\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                    forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                )
                text_reception_sv, notes_reception = extract_for_subject(
                    [r"公务接待费\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                    forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                )
                text_org_run_sv, notes_org = extract_for_subject(
                    [r"机关运行经费预算(?:为)?\s*([0-9,]+(?:\.[0-9]+)?)\s*万元"],
                    forbidden_tokens=_STAGE_FORBIDDEN_TOKENS,
                )
                if text_reception_sv is None and "reception" in zero_fields:
                    text_reception_sv = _zero_sv("reception")
                if text_org_run_sv is None and "org_run" in zero_fields:
                    text_org_run_sv = _zero_sv("org_run")
                # 表内算术已确定某分项为 0（如合计=车小计+接待），说明省略该项时按 0 比对。
                derived_table = derived_components({
                    key: t9_strict[key].decimal_val
                    if key in t9_strict and t9_strict[key].is_numeric else None
                    for key in ("total", "abroad", "reception", "car_sub", "car_buy", "car_run")
                })
                if text_abroad_sv is None and derived_table.get("abroad") == 0:
                    text_abroad_sv = _zero_sv("abroad")
                if text_reception_sv is None and derived_table.get("reception") == 0:
                    text_reception_sv = _zero_sv("reception")
                if text_total_sv is None:
                    unresolved_reasons.extend(notes_total)
                if text_abroad_sv is None:
                    unresolved_reasons.extend(notes_abroad)
                if text_reception_sv is None:
                    unresolved_reasons.extend(notes_reception)
                if text_org_run_sv is None:
                    unresolved_reasons.extend(notes_org)

                comparisons = [
                    ("三公合计", "total", text_total_sv, t9_strict.get("total")),
                    ("因公出国费", "abroad", text_abroad_sv, t9_strict.get("abroad")),
                    ("公务接待费", "reception", text_reception_sv, t9_strict.get("reception")),
                    ("机关运行经费", "org_run", text_org_run_sv, t9_strict.get("org_run")),
                ]
                for label, key, text_sv, table_sv in comparisons:
                    # RC-04：回执引用本关系真实命中的事实，不共享循环外
                    # 的最后一个 ref（那是全部回执都指向"机关运行"的根因）
                    fact_ids = (
                        [fact_t9_refs[key].fact_uid] if key in fact_t9_refs else []
                    )
                    if text_sv is None or table_sv is None or not text_sv.is_numeric or not table_sv.is_numeric:
                        block = fact_t9_blocked.get(key)
                        if block:
                            unresolved_reasons.append(f"T9 {label}{block}")
                        unresolved_reasons.append(f"T9 {label}文本或表格数值缺失")
                        _append_relation_receipt(
                            doc, self.code, f"T9:{key}:text_vs_table",
                            operand_fact_ids=fact_ids,
                            formula=f"text.{label}预算数 == table.T9.{label} (万元)",
                            status="insufficient_data",
                            incomplete_reason=f"T9 {label}文本或表格数值缺失",
                            tolerance=_portable_amount_tolerance(),
                        )
                        continue
                    env = _text_vs_table_envelope(text_sv, table_sv)
                    diff_l, diff_v, rounded = _classify_text_vs_table(text_sv, table_sv, env)
                    if diff_l == "mismatch":
                        max_scale = max(text_sv.scale_digits, table_sv.scale_digits, 2)
                        issues.append(
                            self._issue(
                                f"文字说明与T9不一致({label}): 文本={text_sv.decimal_val:.{max_scale}f}, 表={table_sv.decimal_val:.{max_scale}f} (差额={diff_v:.{max_scale}f})"
                                f"{_rounding_note(diff_l, rounded)}",
                                {"page": t9_page, "table": "BUD_T9"},
                                severity="warn",
                                check_relation_id=f"{self.code}:T9:{key}:text_vs_table",
                                fact_ids=fact_ids,
                                evidence_ids=(
                                    list(fact_t9_refs[key].evidence_ids or [])
                                    if key in fact_t9_refs else []
                                ),
                            )
                        )
                    _append_relation_receipt(
                        doc, self.code, f"T9:{key}:text_vs_table",
                        operand_fact_ids=fact_ids,
                        formula=f"text.{label}预算数 == table.T9.{label} (万元)",
                        status="fail" if diff_l == "mismatch" else "pass",
                        tolerance=_portable_amount_tolerance(env),
                    )
        else:
            if t9_empty_proof is None:
                unresolved_reasons.append("BUD_T9表格未定位到")

        if unresolved_reasons:
            raise RuleDeferred(
                self.code,
                detail="; ".join(unresolved_reasons),
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons,
            )

        return issues


class BUD108_PerformanceTargetConsistency(Rule):
    code, severity = "BUD-108", "warn"
    desc = "\u7ee9\u6548\u76ee\u6807\u8bf4\u660e\u4e0e\u9879\u76ee\u652f\u51fa\u53e3\u5f84\u4e00\u81f4\u6027"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        issues: List[Issue] = []

        all_text = "\n".join(doc.page_texts)
        # B 档一期 MR-B4：绩效说明金额常被 PDF 断行劈开（建管委样张 P22 把
        # 「…编报绩效目标的项目247个，涉及项目预算资金314,076.90万元」从
        # 「涉/及」中间断开），行级正则跨不过去。先做**段内**软接合
        # （merge_soft_wrapped_lines 保持段落边界，不跨句接合，防跨句假匹配）。
        all_text = "\n".join(
            "\n".join(merge_soft_wrapped_lines(str(pt or "")))
            for pt in doc.page_texts
        )
        _, perf_amount_wy, perf_line = _extract_performance_summary_metrics(all_text)
        if perf_amount_wy is None:
            raise RuleDeferred(
                self.code,
                detail="未提取到绩效目标说明金额",
                unresolved_reasons=["未提取到绩效目标说明金额"],
            )

        t3_rows, t3_page = _get_budget_table_rows(doc, anchors, "BUD_T3")
        if not t3_rows or not t3_page:
            raise RuleDeferred(
                self.code,
                detail="BUD_T3表格缺失，无法核验绩效目标说明与项目支出口径一致性",
                unresolved_reasons=["BUD_T3表格缺失"],
            )

        _, _, t3_project = _extract_total_basic_project(t3_rows)
        unit = _resolve_table_unit(doc, t3_page)
        t3_project_wy = _to_wanyuan(t3_project, unit)
        if t3_project_wy is None:
            if not _budget_table_has_total_row(t3_rows):
                # B 档一期 MR-B2：T3 无「合计/总计」行属结构性缺失（财务收支
                # 预算模板，DOC-B1-006 实测），绩效↔项目支出口径比较不适用；
                # 绩效说明侧金额已成功提取，证据随 not_applicable 留痕，
                # 不得伪装成取数失败挂 insufficient。
                raise RuleNotApplicable(
                    self.code,
                    detail=(
                        f"绩效目标说明金额已提取（{perf_amount_wy:.2f}万元），"
                        "但T3无「合计/总计」行、项目支出无法提取，口径比较不适用"
                    ),
                )
            raise RuleDeferred(
                self.code,
                detail="BUD_T3未能提取到项目支出金额",
                unresolved_reasons=["BUD_T3未能提取到项目支出金额"],
            )

        perf_page = _find_text_page(doc, perf_line)

        # Narrative and table may differ by tiny rounding; tolerate 0.10万元.
        diff_label, diff_val = classify_amount_diff(perf_amount_wy, t3_project_wy, 1)
        if diff_label == "identical" or _is_close(perf_amount_wy, t3_project_wy, abs_tol=0.10, rel_tol=0.005):
            return issues

        location = _make_cross_table_location(
            _make_location_ref(
                role="说明",
                page=perf_page,
                section="绩效目标说明",
                field="涉及项目预算资金",
                value=perf_amount_wy,
            ),
            _make_location_ref(
                role="T3",
                page=t3_page,
                table="BUD_T3",
                row="合计",
                field="项目支出",
                value=t3_project_wy,
            ),
            field="涉及项目预算资金 / 项目支出",
        )

        issues.append(
            self._issue(
                f"绩效目标说明额度与T3项目支出差异较大：说明={perf_amount_wy:.2f}万元，T3={t3_project_wy:.2f}万元；若为不同口径，建议在文本中补充说明",
                location,
                severity="warn",
                evidence_text=perf_line,
            )
        )
        return issues


class BUD109_FunctionalClassificationNameConsistency(Rule):
    code, severity = "BUD-109", "warn"
    desc = "T5功能分类表与预算编制说明类款项名称一致性"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        t5_rows, t5_page = _get_budget_table_rows(doc, anchors, "BUD_T5")
        if not t5_rows:
            raise RuleDeferred(
                self.code,
                detail="BUD_T5表格缺失，无法核验功能分类科目名称一致性",
                unresolved_reasons=["BUD_T5表格缺失"],
            )

        table_entries = _extract_t5_functional_name_index(t5_rows)
        if not table_entries:
            raise RuleDeferred(
                self.code,
                detail="BUD_T5未能提取到功能分类科目行",
                unresolved_reasons=["BUD_T5未能提取到功能分类科目行"],
            )

        narrative_mentions = _extract_budget_functional_narrative_mentions(
            doc, anchors, name_index=table_entries
        )
        if not narrative_mentions:
            raise RuleDeferred(
                self.code,
                detail="正文中未提取到功能分类科目名称说明",
                unresolved_reasons=["正文中未提取到功能分类科目名称说明"],
            )

        issues: List[Issue] = []
        table_name = _table_display_name("BUD_T5")
        for code, table_entry in table_entries.items():
            mismatched_mentions = [
                mention
                for mention in narrative_mentions.get(code, [])
                if not _functional_name_identical(table_entry["name"], mention["name"])
            ]
            if not mismatched_mentions:
                continue

            seen_names = set()
            for mention in mismatched_mentions:
                narrative_name = mention["name"]
                dedupe_key = normalize_text(narrative_name)
                if dedupe_key in seen_names:
                    continue
                seen_names.add(dedupe_key)

                raw_page = mention.get("page")
                try:
                    mention_page = int(str(raw_page).strip())
                except Exception:
                    mention_page = 1
                if mention_page <= 0:
                    mention_page = 1
                row_label = table_entry.get("code_display", _format_functional_code(code))
                table_row_page = (
                    _find_text_page_after(doc, table_entry.get("row_text", ""), start_page=t5_page or 1)
                    or t5_page
                )
                level = table_entry.get("level", mention.get("level", "类"))
                location = _make_cross_table_location(
                    _make_location_ref(
                        role="说明",
                        page=mention_page,
                        section="预算编制说明",
                        row=row_label,
                        field=f"{level}级名称",
                        code=code,
                        subject=narrative_name,
                    ),
                    _make_location_ref(
                        role="T5",
                        page=table_row_page,
                        table=table_name,
                        row=row_label,
                        field="功能分类科目名称",
                        code=code,
                        subject=table_entry["name"],
                    ),
                    row=row_label,
                    field="功能分类科目名称",
                )
                location.update(
                    {
                        "expected_name": table_entry["name"],
                        "actual_name": narrative_name,
                        "code_level": level,
                        "source_of_truth": "BUD_T5",
                    }
                )
                # 显示说明与表格各自的原文名称；来源绑定器仅接受原页唯一命中。
                location["table_refs"][0]["span"] = narrative_name
                location["table_refs"][1]["span"] = table_entry["name"]
                evidence_text = (
                    f"编码：{row_label}\n"
                    f"表格名称：{table_entry['name']}\n"
                    f"说明名称：{narrative_name}\n"
                    f"说明片段：{mention.get('snippet', '')}"
                )
                suffix_only = _functional_name_matches(table_entry["name"], narrative_name)
                issues.append(
                    self._issue(
                        f"预算编制说明{level}级科目名称与T5不一致（{row_label}）："
                        f"表格“{table_entry['name']}”，说明“{narrative_name}”"
                        + ("（名称多/少“支出/预算”等字）" if suffix_only else ""),
                        location,
                        severity="low" if suffix_only else "warn",
                        evidence_text=evidence_text,
                    )
                )
        return issues


class BUD110_DetailRowFormulaConsistency(Rule):
    code, severity = "BUD-110", "error"
    desc = "预算支出表明细行勾稽检查"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        issues: List[Issue] = []
        unresolved_reasons: List[str] = []

        checked_tables = 0
        for table_key in ("BUD_T3", "BUD_T5"):
            rows, page = _get_budget_table_rows(doc, anchors, table_key)
            if not rows or not page:
                unresolved_reasons.append(f"{table_key}表格缺失")
                continue

            checked_tables += 1
            for entry in _extract_budget_formula_rows(rows):
                total = entry["total"]
                basic = entry["basic"]
                project = entry["project"]
                calc = basic + project
                diff_label, diff_val = classify_amount_diff(total, calc, 2)
                if diff_label != "mismatch":
                    continue

                row_page = _find_text_page_after(doc, entry.get("row_text", ""), start_page=page) or page
                issues.append(
                    self._issue(
                        f"{table_key}明细行勾稽错误（{entry['row_label']}）: "
                        f"合计={total:.2f}, 基本+项目={calc:.2f}",
                        {
                            "page": row_page,
                            "table": table_key,
                            "row": entry["row_label"],
                            "field": "合计 / 基本支出 / 项目支出",
                        },
                        severity="error",
                        evidence_text=entry["row_text"],
                    )
                )

        if checked_tables == 0:
            raise RuleDeferred(
                self.code,
                detail="BUD_T3与BUD_T5表格均缺失，无法进行明细行勾稽检查",
                unresolved_reasons=unresolved_reasons,
            )
        if unresolved_reasons:
            raise RuleDeferred(
                self.code,
                detail=f"部分表格缺失: {', '.join(unresolved_reasons)}",
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons,
            )

        return issues


class BUD111_ComparativePercentConsistency(Rule):
    code, severity = "BUD-111", "warn"
    desc = "预算编制说明同比百分比复算"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        issues: List[Issue] = []
        unresolved_reasons: List[str] = []
        checked_items: int = 0  # M-3: count iterated segments

        for page_num, segment in _iter_budget_explanation_item_segments(doc, anchors):
            checked_items += 1  # M-3: track iteration count
            for match in _BUDGET_DELTA_PERCENT_RE.finditer(segment):
                prev = parse_number(match.group("prev"))
                curr = parse_number(match.group("curr"))
                reported_pct = parse_number(match.group("pct"))
                reported_direction = match.group("direction")
                if prev is None or curr is None or reported_pct is None or prev <= 0:
                    unresolved_reasons.append(f"第{page_num}页同比数值缺失或基期为0")
                    continue
                if max(prev, curr) < 1.0:
                    continue

                amount_diff = curr - prev
                if abs(amount_diff) <= 0.05:
                    continue

                expected_direction = "增加" if amount_diff > 0 else "减少"
                expected_pct = abs(amount_diff) / prev * 100.0
                direction_ok = reported_direction == expected_direction
                pct_ok = not percentage_difference_exceeds_policy(
                    abs(reported_pct - expected_pct)
                )
                if direction_ok and pct_ok:
                    continue

                subject = _budget_segment_subject(segment)
                severity = "error" if (not direction_ok) or (abs(reported_pct - expected_pct) > 1.0) else "warn"
                issues.append(
                    self._issue(
                        f"同比表述与金额不一致（{subject}）："
                        f"按金额应为{expected_direction}{expected_pct:.2f}%，"
                        f"当前写为{reported_direction}{reported_pct:.2f}%",
                        {"page": page_num, "section": "预算编制说明", "subject": subject},
                        severity=severity,
                        evidence_text=segment.replace("\n", " "),
                    )
                )

        if checked_items > 0 and unresolved_reasons:  # M-3: only defer if items were found
            raise RuleDeferred(
                self.code,
                detail=f"部分同比百分比数值未完成核验: {', '.join(unresolved_reasons[:5])}",
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons,
            )

        return issues


class BUD112_ItemAmountConsistency(Rule):
    code, severity = "BUD-112", "warn"
    desc = "同条预算说明前后金额一致性"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        issues: List[Issue] = []
        unresolved_reasons: List[str] = []
        checked_items: int = 0  # M-3: count iterated segments

        for page_num, segment in _iter_budget_explanation_item_segments(doc, anchors):
            checked_items += 1  # M-3: track iteration count
            front_match = _BUDGET_ITEM_OPENING_AMOUNT_RE.search(segment)
            arranged_match = _BUDGET_ITEM_ARRANGED_AMOUNT_RE.search(segment)
            if not front_match or not arranged_match:
                continue

            front_amount = parse_number(front_match.group("front"))
            arranged_amount = parse_number(arranged_match.group("budget"))
            if front_amount is None or arranged_amount is None:
                unresolved_reasons.append(f"第{page_num}页预算条目金额解析失败")
                continue
            diff_label, diff_val = classify_amount_diff(front_amount, arranged_amount, 1)
            if diff_label != "mismatch":
                continue

            subject = _budget_segment_subject(segment)
            issues.append(
                self._issue(
                    f"同条预算说明前后金额不一致（{subject}）："
                    f"条目开头={front_amount:.2f}万元，"
                    f"“2026年预算安排”={arranged_amount:.2f}万元",
                    {"page": page_num, "section": "预算编制说明", "subject": subject},
                    severity="warn",
                    evidence_text=segment.replace("\n", " "),
                )
            )

        if checked_items > 0 and unresolved_reasons:  # M-3: only defer if items were found
            raise RuleDeferred(
                self.code,
                detail=f"部分预算条目金额未能解析: {', '.join(unresolved_reasons[:5])}",
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons,
            )

        return issues


class BUD113_DocumentScopeTerminology(Rule):
    code, severity = "BUD-113", "warn"
    desc = "部门/单位预算文种表述一致性"

    def apply(self, doc: Document) -> List[Issue]:
        scope = _infer_budget_scope(doc)
        if not scope:
            raise RuleDeferred(
                self.code,
                detail="未识别到预算文种口径（部门预算/单位预算）",
                unresolved_reasons=["未识别到预算文种口径"],
            )

        if scope == "unit":
            pattern = re.compile(r"(?:20\d{2}\u5e74)?\u90e8\u95e8\u9884\u7b97\u5b89\u6392")
            current_scope = "\u5355\u4f4d\u9884\u7b97"
            expected = "\u5355\u4f4d\u9884\u7b97\u5b89\u6392"
            wrong_label = "\u90e8\u95e8\u9884\u7b97\u5b89\u6392"
        else:
            pattern = re.compile(r"(?:20\d{2}\u5e74)?\u5355\u4f4d\u9884\u7b97\u5b89\u6392")
            current_scope = "\u90e8\u95e8\u9884\u7b97"
            expected = "\u90e8\u95e8\u9884\u7b97\u5b89\u6392"
            wrong_label = "\u5355\u4f4d\u9884\u7b97\u5b89\u6392"

        issues: List[Issue] = []
        for page_num, text in enumerate(doc.page_texts, start=1):
            for match in pattern.finditer(text or ""):
                issues.append(
                    self._issue(
                        f"\u5f53\u524d\u6750\u6599\u4e3a{current_scope}\uff0c\u4f46\u6b63\u6587\u51fa\u73b0\u201c{wrong_label}\u201d\u8868\u8ff0\uff0c"
                        f"\u5efa\u8bae\u7edf\u4e00\u4e3a\u201c{expected}\u201d",
                        {"page": page_num, "section": "\u5176\u4ed6\u76f8\u5173\u8bf4\u660e", "pos": match.start()},
                        severity="warn",
                        evidence_text=_line_for_span(text, match.start(), match.end()),
                    )
                )

        return issues


# ---------- BUD-114：财政拨款支出主要内容逐项金额（清单 B-08 / C-16） ----------

#: 「类名（类）款名（款）项名（项）」条目后紧随的金额：允许右引号、冒号，
#: 以及版式造成的「3.58万 元」中间空格。金额必须紧跟条目，不跨句取数。
_FUNCTIONAL_ENTRY_AMOUNT_RE = re.compile(
    r"[ \t]*[”\"」』]?[ \t]*[:：]?[ \t]*"
    r"(?P<amount>\d[\d,]*(?:\.\d+)?)[ \t]*(?P<unit>万[ \t]*元|亿[ \t]*元|元)"
)
_FUNCTIONAL_FACT_TABLE = "FIN_05_general_public_expenditure"
_FUNCTIONAL_CODE_LEVELS = {3: "类", 5: "款", 7: "项"}


def _functional_fact_index(facts: Sequence[Any]) -> Tuple[Dict[str, Any], Dict[str, Dict[str, str]]]:
    """功能分类表事实：项级编码 → 唯一 total_actual 事实；以及回码用名称索引。"""
    totals: Dict[str, List[Any]] = {}
    names: Dict[str, Dict[str, str]] = {}
    for fact in facts:
        code = str(getattr(fact, "subject_code", "") or "")
        level = _FUNCTIONAL_CODE_LEVELS.get(len(code))
        if not level or not code.isdigit():
            continue
        names.setdefault(code, {"name": str(fact.subject_name or ""), "level": level})
        if fact.indicator == "total_actual" and fact.normalized_value is not None:
            totals.setdefault(code, []).append(fact)
    unique = {code: items[0] for code, items in totals.items() if len(items) == 1}
    return unique, names


class BUD114_FunctionalEntryAmountConsistency(Rule):
    """「财政拨款支出主要内容」逐项金额与功能分类表（T5）一致。

    条目按编码（或无编码条目经 T5 名称回码）绑定 T5 项级合计；表比正文
    更精细（预算表为元）时，正文万元数必须等于表内金额按正文精度四舍五入
    的结果（清单 C-16，截尾/进位错误不受政策容差豁免）；否则按显示舍入
    包络 + 统一政策容差比较。回码不唯一、T5 无该项（基金/国资条目）时
    不比较，宁漏报不误报。
    """

    code, severity = "BUD-114", "warn"
    desc = "财政拨款支出主要内容逐项金额与功能分类表一致（含元→万元四舍五入）"

    def apply(self, doc: Document) -> List[Issue]:
        anchors = find_budget_anchors(doc)
        entries = []
        for page_num, text in _candidate_budget_explanation_pages(doc, anchors):
            for pattern, coded in (
                (_FUNCTIONAL_NARRATIVE_ENTRY_RE, True),
                (_FUNCTIONAL_NARRATIVE_PLAIN_ENTRY_RE, False),
            ):
                for match in pattern.finditer(text):
                    amount = _FUNCTIONAL_ENTRY_AMOUNT_RE.match(text, match.end())
                    if amount is not None:
                        entries.append((page_num, text, match, coded, amount))
        if not entries:
            raise RuleNotApplicable(self.code, "未识别到带金额的财政拨款支出主要内容条目")

        totals, name_index, blocked = self._t5_totals(doc, anchors)
        if blocked:
            raise RuleDeferred(self.code, detail=blocked, unresolved_reasons=[blocked])

        issues: List[Issue] = []
        seen: set = set()
        compared = 0
        for page_num, text, match, coded, amount in entries:
            if coded:
                code = f"{match.group('class_code')}{match.group('section_code')}{match.group('item_code')}"
            else:
                code = _resolve_plain_functional_mention(
                    name_index,
                    match.group("class_name"),
                    match.group("section_name"),
                    match.group("item_name"),
                )
            table = totals.get(code or "")
            if table is None:
                continue
            key = (page_num, code, amount.group("amount"))
            if key in seen:
                continue
            seen.add(key)
            compared += 1
            issue = self._compare(doc, page_num, text, match, amount, code, table)
            if issue is not None:
                issues.append(issue)
        if not compared:
            raise RuleNotApplicable(self.code, "财政拨款支出主要内容条目均未能唯一绑定功能分类表项级科目")
        return issues

    @staticmethod
    def _t5_totals(doc: Document, anchors: Dict[str, List[int]]):
        """T5 项级合计：优先当前版本财政事实，旧文档回退功能分类表表格行。

        返回 ``(totals, name_index, blocked)``；totals 为 编码 → 表侧操作数
        （StrictValue、事实 ID、证据 ID、原文、科目名）。
        """
        from .native_table_arithmetic import table_facts
        from .fact_context import operand_rejection_reason

        facts, fact_blocked = table_facts(doc, _FUNCTIONAL_FACT_TABLE)
        if not fact_blocked:
            unique, names = _functional_fact_index(facts)
            org_name = getattr(doc.fact_context, "org_name", None)
            totals = {
                code: {
                    "value": _fact_to_strict_value(fact),
                    "fact_ids": [fact.fact_uid],
                    "evidence_ids": list(getattr(fact, "evidence_ids", None) or []),
                    "raw": f"{fact.raw_value}{fact.unit or ''}",
                    "name": fact.subject_name or "",
                }
                for code, fact in unique.items()
                if not operand_rejection_reason(fact, org_name)
            }
            return totals, names, None
        rows, page = _get_budget_table_rows(doc, anchors, "BUD_T5")
        unit = _resolve_table_unit(doc, page) if rows else None
        if not rows or not unit:
            return {}, {}, fact_blocked or "BUD_T5表格或金额单位未定位"
        names = _extract_t5_functional_name_index(rows)
        totals = {}
        for row in rows:
            cells = [str(cell or "").strip() for cell in row]
            if len(cells) < 5 or not re.fullmatch(r"\d{3}", cells[0]):
                continue
            code = "".join(part for part in cells[:3] if re.fullmatch(r"\d{2,3}", part))
            if len(code) != 7:
                continue
            value = parse_strict_cell(cells[4], default_unit=unit)
            if not value.is_numeric:
                continue
            totals[code] = {
                "value": value,
                "fact_ids": [],
                "evidence_ids": [],
                "raw": f"{cells[4]}{unit}",
                "name": cells[3],
            }
        return totals, names, None

    def _compare(self, doc, page_num, text, match, amount, code, table) -> Optional[Issue]:
        raw = amount.group("amount").replace(",", "")
        unit = re.sub(r"[ \t]", "", amount.group("unit"))
        text_sv = StrictValue(
            raw_text=amount.group(0).strip(),
            status=STATUS_VALID,
            decimal_val=normalize_amount_to_wan(raw, unit),
            raw_decimal=Decimal(raw),
            unit=unit,
            scale_digits=len(raw.split(".")[1]) if "." in raw else 0,
        )
        table_sv = table["value"]
        level, diff, rounded = _classify_text_vs_table(
            text_sv, table_sv, compute_dynamic_envelope([text_sv, table_sv])
        )
        relation = f"T5:{code}:main_content_vs_table"
        _append_relation_receipt(
            doc, self.code, relation,
            operand_fact_ids=table["fact_ids"],
            formula="text.财政拨款支出主要内容 == ROUND_HALF_UP(table.T5.合计, 正文精度) (万元)",
            status="fail" if level == "mismatch" else "pass",
            tolerance=_portable_amount_tolerance(),
        )
        if level != "mismatch":
            return None
        name = f"{_format_functional_code(code)} {table['name']}".strip()
        table_text = table["raw"]
        text_wan_scale = wan_scale(text_sv.scale_digits, unit) or 0
        if rounded is not None and abs(text_sv.decimal_val - rounded) <= Decimal(1).scaleb(-text_wan_scale):
            message = (
                f"财政拨款支出主要内容金额换算错误（{name}）：正文写{amount.group('amount')}{unit}，"
                f"表内{table_text}按四舍五入应为{rounded}万元，疑似截尾或进位错误"
            )
            severity = "warn"
        else:
            message = (
                f"财政拨款支出主要内容金额与功能分类表不一致（{name}）：正文{amount.group('amount')}{unit}，"
                f"表内{table_text}（{table_sv.decimal_val:.2f}万元），差额{diff:.2f}万元"
            )
            severity = "error"
        line_end = text.find("\n", amount.end())
        quote = text[match.start():line_end if line_end >= 0 else amount.end()].strip()
        return self._issue(
            message,
            {
                "page": page_num,
                "table": "BUD_T5",
                "subject_code": code,
                "expected": str(rounded if rounded is not None else table_sv.decimal_val),
                "actual": str(text_sv.decimal_val),
            },
            severity=severity,
            evidence_text=quote,
            check_relation_id=f"{self.code}:{relation}",
            fact_ids=table["fact_ids"],
            evidence_ids=table["evidence_ids"],
        )


class BUD115_ThreePublicCountDisclosure(Rule):
    """三公经费数量要素披露（口径决议④，清单预算 A-09）。

    预算三公表公务用车购置费大于 0 时，三公说明须写明购置数量；车辆保有量
    始终要求（三公说明或国有资产占有使用情况任一处）。判定逻辑与决算
    V33-SG-COMPLETION 共用 :mod:`three_public_counts`。
    """

    code, severity = "BUD-115", "medium"
    desc = "三公经费数量要素披露（购置数量、车辆保有量，金额驱动）"

    def apply(self, doc: Document) -> List[Issue]:
        from src.utils.narration import find_section_scope_with_title, merge_page_texts
        from .three_public_counts import count_issues

        from .native_no_activity import budget_empty_three_public_evidence

        empty_proof = budget_empty_three_public_evidence(doc)
        pages_text = merge_page_texts(doc.page_texts)
        found = find_section_scope_with_title(pages_text, ["三公"])
        if found:
            section_title, scope, _start, _end = found
        elif empty_proof is not None:
            # 空表说明成立但无独立三公章节：仅豁免购置数量，车辆保有量仍在
            # 全文（含国有资产占有使用情况）核查，不能整条规则静默放行。
            section_title, scope = "三公经费（空表说明）", pages_text
        else:
            raise RuleDeferred(self.code, detail="未找到三公经费预算情况说明章节")
        # 同表小计与运行费相等时，购置费虽无金额行也按 0 处理，不要求购置数量。
        # 空表说明已证实无三公预算，购置数量同样按 0 豁免；保有量继续查。
        zero_items: set[str] = set()
        if empty_proof is not None:
            zero_items.add("vehicle_purchase")
        else:
            try:
                anchors = find_budget_anchors(doc)
                rows, page = _get_budget_table_rows(doc, anchors, "BUD_T9", include_continuation=False)
                if rows:
                    unit = _resolve_table_unit(doc, page) if page else "万元"
                    strict = _extract_t9_strict_values(rows, default_unit=unit or "万元")
                    from .three_public_zero import derived_components
                    derived = derived_components({
                        "car_total": strict["car_sub"].decimal_val if strict["car_sub"].is_numeric else None,
                        "car_buy": strict["car_buy"].decimal_val if strict["car_buy"].is_numeric else None,
                        "car_run": strict["car_run"].decimal_val if strict["car_run"].is_numeric else None,
                    })
                    purchase_is_zero = (
                        strict["car_buy"].is_numeric and strict["car_buy"].decimal_val == 0
                    ) or derived.get("car_buy") == 0
                    if purchase_is_zero:
                        zero_items.add("vehicle_purchase")
            except Exception:  # noqa: BLE001 - 推导失败时保持原有无把握态
                zero_items = set()
        return count_issues(
            self, doc, report_kind="budget", scope=scope, section_title=section_title,
            locate_page=lambda d, snippet: _find_text_page_after(d, snippet) or 1,
            items=("vehicle_purchase",), zero_items=zero_items,
        )


# ---------- WP4-H：项目绩效阶段金额披露一致性（OBL-PERF-PHASE-AMOUNT） ----------

#: 项目经费情况说明标题：`<项目名>项目经费情况说明` 或裸标题 `项目经费情况说明`。
#: 排除目录行（行内含引导点 …）——目录条目不是正文标题。
_PERF_EXPENSE_HEADING_RE = re.compile(r"^([^\n…]{2,60}?项目经费情况说明)[ \t]*$", re.M)
#: 申报表年度资金两处口径标签（优先「年度资金申请总额」，回退「当年财政拨款」）。
_PERF_FORM_ANNUAL_APPLY_RE = re.compile(r"年度资金申请总额\s*([\d,]+(?:\.\d+)?)")
_PERF_FORM_ANNUAL_ALLOC_RE = re.compile(r"当年财政拨款\s*([\d,]+(?:\.\d+)?)")
_PERF_FORM_TOTAL_RE = re.compile(r"项目资金总额\s*([\d,]+(?:\.\d+)?)")
#: 申报表金额单位声明（建管委/城管执法局样张均为「项目资金（元）」）。
_PERF_FORM_UNIT_RE = re.compile(r"项目资金\s*[（(]\s*(元|万元|亿元)\s*[）)]")
#: 累计/阶段总口径标记——出现即该金额不得与年度金额比较。
_PERF_CUMULATIVE_RE = re.compile(r"总投资|批复|概算|估算|资金总额|累计|分期|分阶段")
#: 「年度安排缺失但有等效说明」的豁免（避免对"不再安排"类材料误报）。
_PERF_NO_ARRANGE_RE = re.compile(
    r"不(?:再|新增)?安排|无(?:新增|预算)?安排|已(?:经)?在上?年(?:度)?安排|资金已落实"
)
#: 口径差异解释标记（PA-2 豁免：义务 basis 要求"不一致时须给出解释"）。
_PERF_EXPLAIN_RE = re.compile(r"原因|因为|由于|口径|不含|另有|分年|分期|结转|追加|调整")
#: 金额 + 显式单位（单位不明不进比较——Case F fail-closed）。
_PERF_MONEY_RE = re.compile(r"(?<![\d.,])([\d,]+(?:\.\d+)?)(万元|亿元|元)(?!\d)")
_PERF_YEAR_TOKEN_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
_PERF_UNIT_TO_WAN = {
    "万元": Decimal("1"),
    "亿元": Decimal("10000"),
    "元": Decimal("0.0001"),
}


def _perf_scale_digits(raw: str) -> int:
    """原始金额文本的小数位数（'22,614.51'→2；'795'→0）——显示舍入包络用。"""
    return len(raw.split(".", 1)[1]) if "." in raw else 0


def _perf_norm_name(name: Optional[str]) -> str:
    """项目身份归一：去空白/换行（申报表单元格换行拆名，如
    「兰溪路-真南路下立交工\\n程」）。"""
    return re.sub(r"\s+", "", str(name or ""))


def _perf_classify_sentence(sentence: str, year: Optional[int]) -> str:
    """年度预算安排小节内单句金额的口径分类。

    累计标记优先（总投资/批复/概算/估算/资金总额等——真值文旅局
    「可研批复总投资为13526.06万元」即此形态）；其次句内显式年份与
    材料年度不同 → 往年（「2025年安排建设资金5000万元」）；材料年度
    未确认时句内年份一律口径待定（fail-closed）；其余归年度（小节
    标题本身就是年度口径，覆盖「795万元」「本年度…349.80万元」等）。
    """
    if _PERF_CUMULATIVE_RE.search(sentence):
        return "cumulative"
    years = [int(value) for value in _PERF_YEAR_TOKEN_RE.findall(sentence)]
    if year is not None:
        if any(value != year for value in years):
            return "prior"
        if years:
            return "annual"
    elif years:
        return "unknown"
    return "annual"


def _perf_expense_sections(
    merged: str, offsets: List[int], doc: Document
) -> List[Dict[str, Any]]:
    """切出正文中的项目经费情况说明章节（目录页同名行排除，与
    _nar_repeat_sections 同款启发式）。

    章节终止于下一个说明标题或「财政项目支出绩效目标申报表」标题——
    最后一个说明章节若放任到文末，会把申报表页整体吸进章节文本，
    表格固定字段（如「上年结转资金」）会误触发解释豁免（实测缺陷）。
    """
    texts = [str(item or "") for item in (getattr(doc, "page_texts", []) or [])]
    toc_pages = {index for index, text in enumerate(texts) if "目录" in text[:120]}
    starts: List[Tuple[str, int]] = []
    for match in _PERF_EXPENSE_HEADING_RE.finditer(merged):
        page = _txt_fund_page_for(offsets, match.start())
        if (page - 1) in toc_pages:
            continue
        starts.append((match.group(1).strip(), match.start()))
    sections: List[Dict[str, Any]] = []
    for idx, (title, start) in enumerate(starts):
        candidates = [len(merged)]
        if idx + 1 < len(starts):
            candidates.append(starts[idx + 1][1])
        form_pos = merged.find("财政项目支出绩效目标申报表", start + 1)
        if form_pos > start:
            candidates.append(form_pos)
        end = min(candidates)
        heading = title[: -len("项目经费情况说明")].strip()
        sections.append(
            {
                "name": heading or None,
                "title": title,
                "start": start,
                "end": end,
                "text": merged[start:end],
            }
        )
    return sections


def _pair_perf_records(
    sections: List[Dict[str, Any]], forms: List[Dict[str, Any]]
) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], List[str]]:
    """项目身份配对（Mutation A 锁定点）。

    - 名称归一相等或互相包含才可比；单说明×单申报表允许无名称兜底
      （城管执法局形态：说明标题不署项目名）。
    - 同一说明命中多张申报表 → 阶段归属歧义，整体不比较。
    - 禁止按位置/顺序配对：跨项目配对会把甲项目的年度金额和乙项目的
      申报表凑成一对，制造跨项目误报。
    """
    if len(sections) == 1 and len(forms) == 1:
        return [(sections[0], forms[0])], []
    pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    ambiguous: List[str] = []
    used: set = set()
    for section in sections:
        name = _perf_norm_name(section["name"])
        if not name:
            continue
        matches = [
            (idx, form)
            for idx, form in enumerate(forms)
            if idx not in used
            and form.get("name")
            and (name == form["name"] or name in form["name"] or form["name"] in name)
        ]
        if len(matches) > 1:
            ambiguous.append(section["name"] or name)
            continue
        if len(matches) == 1:
            idx, form = matches[0]
            pairs.append((section, form))
            used.add(idx)
    return pairs, ambiguous


class R33PerfPhaseAmount(Rule):
    """项目绩效目标/阶段性目标金额披露一致性（V33-PERF-PHASE-AMOUNT）。

    WP4-H 收口 OBL-PERF-PHASE-AMOUNT（budget only）。两条确定性检查面：

    PA-1 阶段口径错配：项目经费情况说明的「年度预算安排」小节存在金额，
    但全部为累计/往年口径（可研批复总投资、2025 年安排等），本年度金额
    缺失且无等效说明。真值（REAL）：文旅局 2026 部门预算 P27 真如海心
    剧院精装修工程——只有"可研批复总投资 13526.06 万元（=11668.67+
    1213.29+644.10，内部自洽）+ 2025 年安排建设资金 5000 万元"，2026 年
    度金额整体缺失，历史系统漏报。

    PA-2 同项目年度金额不一致：项目经费情况说明「年度预算安排」金额 ↔
    同项目「财政项目支出绩效目标申报表」年度资金申请总额/当年财政拨款，
    单位归一（元→万元）后超显示舍入包络且未解释 → finding。负例锚
    （REAL）：建管委「兰溪路-真南路下立交工程」22,614.51 万元 ↔
    226,145,100.00 元一致；城管执法局「拆违经费」349.80 万元 ↔
    3,498,000.00 元一致。

    阶段身份红线（义务 basis"不得直接判等"的具体化）：
    - 申报表「项目资金总额」在项目性质=阶段性项目时是跨年累计口径，
      禁止与年度金额比较（Case D）；
    - 同项目多张申报表（一期/二期等）阶段归属不可确认时不比较（Case C）；
    - 项目身份（名称归一）无法确认、单位未声明时不比较（Case F），
      一律 fail-closed 记 insufficient_data，不产出确定性结论。
    聚合面（绩效涉及资金 vs 表内项目支出）归 BUD-108，本规则不重复。
    """

    code, severity = "V33-PERF-PHASE-AMOUNT", "medium"
    desc = "项目绩效阶段金额披露一致性（说明年度安排↔绩效申报表年度资金）"

    def apply(self, doc: Document) -> List[Issue]:
        merged, offsets = _txt_fund_merged_pages(doc)
        if not merged.strip():
            raise RuleDeferred(
                self.code,
                "未提取到正文文本，绩效阶段金额一致性无从检查",
                unresolved_reasons=["未提取到正文文本"],
            )

        sections = _perf_expense_sections(merged, offsets, doc)
        forms = self._collect_forms(doc)
        if not sections and not forms:
            # 两种披露形态都不存在：检查对象整体缺席，是不适用而非数据不足。
            raise RuleNotApplicable(
                self.code,
                detail="未找到项目经费情况说明或绩效目标申报表，绩效阶段金额检查不适用",
            )

        heading_pages = tuple(
            _txt_fund_page_for(offsets, section["start"]) for section in sections
        )
        year = _resolve_fiscal_year(doc, heading_pages)
        issues: List[Issue] = []
        unresolved: List[str] = []
        if year is None:
            unresolved.append(
                "未能确认材料财政年度，年度/往年/累计口径不可区分（parse_ambiguity）"
            )

        annual_amounts: Dict[int, Dict[str, Any]] = {}
        for idx, section in enumerate(sections):
            findings, annual, section_unresolved = self._check_narrative_side(
                section, year, offsets
            )
            issues.extend(findings)
            if annual is not None:
                annual_amounts[idx] = annual
            unresolved.extend(section_unresolved)

        pairs, ambiguous = _pair_perf_records(sections, forms)
        for name in ambiguous:
            unresolved.append(
                f"项目「{name}」存在多张绩效目标申报表（一期/二期等阶段归属"
                "不可确认），不做阶段金额比较"
            )
        for section, form in pairs:
            annual = None
            for idx, section_item in enumerate(sections):
                if section_item is section:
                    annual = annual_amounts.get(idx)
                    break
            self._compare_annual(
                section, form, annual, year, offsets, issues, unresolved
            )

        # 未配对成功的说明侧：单侧披露无比较面，不产结论也不算缺口——
        # 多项目材料只公开重点项目说明是常态，不构成 insufficient_data。
        if unresolved:
            reasons = list(dict.fromkeys(unresolved))
            raise RuleDeferred(
                self.code,
                "；".join(reasons),
                partial_issues=issues,
                unresolved_reasons=reasons,
            )
        return issues

    # ------------------------------------------------------------------
    def _check_narrative_side(
        self,
        section: Dict[str, Any],
        year: Optional[int],
        offsets: List[int],
    ) -> Tuple[List[Issue], Optional[Dict[str, Any]], List[str]]:
        """PA-1：年度预算安排小节的口径分类与本年度金额缺失判定。

        返回 (findings, 年度金额描述或 None, unresolved)。
        """
        chunk = self._annual_chunk(section, year)
        if chunk is None or not chunk["amounts"]:
            # 小节缺席或无金额（如"按照财政安排年度预算，按季度拨付"）：
            # 金额一致性无检查面，不在本规则产出结论。
            return [], None, []
        if year is None:
            # 财政年度未确认时金额口径不可分类——fail-closed。
            return [], None, []
        amounts = chunk["amounts"]
        annual = next((item for item in amounts if item["kind"] == "annual"), None)
        if annual is not None:
            return [], annual, []
        if _PERF_NO_ARRANGE_RE.search(chunk["text"]):
            return [], None, []

        disclosed = "、".join(
            f"{item['raw']}{item['unit']}（{item['kind_label']}）" for item in amounts
        )
        page = _txt_fund_page_for(offsets, chunk["start"])
        project = section["name"] or "（未署项目名）"
        issues = [
            self._issue(
                f"「{project}」项目经费情况说明的「年度预算安排」小节未披露"
                f"本年度（{year}）金额，仅见{disclosed}，阶段/累计口径与年度"
                "口径的差异未作说明。请补充本年度安排金额或说明口径。",
                {
                    "page": page,
                    "pos": 0,
                    "section": section["title"],
                    "project": project,
                    "predicate": "annual_amount_missing",
                    "disclosed_amounts": disclosed,
                    "fiscal_year": year,
                    "obligation_id": "OBL-PERF-PHASE-AMOUNT",
                },
                severity="medium",
                # D0 RC-1a：evidence 只保留原文引文，章节身份走 section_id
                evidence_text=chunk['text'][:200],
                section_id=section["title"],
            )
        ]
        return issues, None, []

    # ------------------------------------------------------------------
    @staticmethod
    def _annual_chunk(
        section: Dict[str, Any], year: Optional[int]
    ) -> Optional[Dict[str, Any]]:
        """定位「年度预算安排」小节并抽取金额（逐句口径分类）。"""
        anchor = section["text"].find("年度预算安排")
        if anchor < 0:
            return None
        start = section["start"] + anchor
        rest = section["text"][anchor + len("年度预算安排"):]
        stop = len(rest)
        for marker in ("绩效目标", "详见", "申报表"):
            pos = rest.find(marker)
            if 0 <= pos < stop:
                stop = pos
        body = rest[:stop]
        if not body.strip():
            return None
        amounts: List[Dict[str, Any]] = []
        # 逐句口径分类：句子以。；；换行切分，金额归属其所在句；
        # 绝不跨句拼接数字（WP4-C 教训）。
        sentences = re.split(r"([。；；\n])", body)
        cursor = 0
        for idx in range(0, len(sentences) - 1, 2):
            sentence = sentences[idx]
            offset_in_body = cursor
            cursor += len(sentence) + len(sentences[idx + 1])
            for match in _PERF_MONEY_RE.finditer(sentence):
                raw, unit = match.group(1), match.group(2)
                kind = _perf_classify_sentence(sentence, year)
                kind_label = {
                    "annual": "年度",
                    "cumulative": "累计/阶段总",
                    "prior": "往年",
                    "unknown": "口径待定",
                }[kind]
                amounts.append(
                    {
                        "raw": raw,
                        "unit": unit,
                        "scale": _perf_scale_digits(raw),
                        "kind": kind,
                        "kind_label": kind_label,
                        "value": Decimal(raw.replace(",", ""))
                        * _PERF_UNIT_TO_WAN[unit],
                        # D0 RC-1：保留金额所在原句，供证据引用原文
                        "sentence": sentence,
                        "pos": start
                        + len("年度预算安排")
                        + offset_in_body
                        + match.start(),
                    }
                )
        return {"text": body, "amounts": amounts, "start": start}

    # ------------------------------------------------------------------
    @staticmethod
    def _collect_forms(doc: Document) -> List[Dict[str, Any]]:
        """逐页解析「财政项目支出绩效目标申报表」块（表格页文本形态）。"""
        forms: List[Dict[str, Any]] = []
        for pidx, text in enumerate(doc.page_texts or []):
            page_text = str(text or "")
            if "财政项目支出绩效目标申报表" not in page_text:
                continue
            name_match = re.search(r"项目名称\s*\n(.*?)\n项目性质", page_text, re.S)
            nature_match = re.search(r"项目性质\s*\n(.*?)\n项目类别", page_text, re.S)
            unit_match = _PERF_FORM_UNIT_RE.search(page_text)
            annual_match = _PERF_FORM_ANNUAL_APPLY_RE.search(page_text)
            if annual_match is None:
                annual_match = _PERF_FORM_ANNUAL_ALLOC_RE.search(page_text)
            total_match = _PERF_FORM_TOTAL_RE.search(page_text)
            forms.append(
                {
                    "name": _perf_norm_name(name_match.group(1)) if name_match else None,
                    "staged": bool(nature_match and "阶段" in nature_match.group(1)),
                    "page": pidx + 1,
                    "unit": unit_match.group(1) if unit_match else None,
                    "annual_raw": annual_match.group(1) if annual_match else None,
                    "total_raw": total_match.group(1) if total_match else None,
                    "text": page_text,
                }
            )
        return forms

    # ------------------------------------------------------------------
    def _compare_annual(
        self,
        section: Dict[str, Any],
        form: Dict[str, Any],
        annual: Optional[Dict[str, Any]],
        year: Optional[int],
        offsets: List[int],
        issues: List[Issue],
        unresolved: List[str],
    ) -> None:
        """PA-2：同项目说明年度金额 ↔ 申报表年度资金（年度↔年度，禁止跨口径）。"""
        project = section["name"] or form.get("name") or "（未署项目名）"
        if form["annual_raw"] is None:
            if form["staged"] and form["total_raw"] is not None:
                unresolved.append(
                    f"项目「{project}」为阶段性项目，申报表仅披露累计口径"
                    f"项目资金总额（{form['total_raw']}），不得与年度金额直接"
                    "比较，且年度资金未披露"
                )
            else:
                unresolved.append(
                    f"项目「{project}」申报表未披露年度资金申请总额/当年财政"
                    "拨款，年度金额不可比"
                )
            return
        if form["unit"] is None:
            unresolved.append(
                f"项目「{project}」申报表金额单位未声明（缺「项目资金（元）」"
                "类标注），归一比较不可完成"
            )
            return
        if annual is None:
            # 说明侧无年度金额：PA-1 已按口径错配处理（或小节无金额不归
            # 本规则），此处无比较面。
            return
        annual_wan = Decimal(form["annual_raw"].replace(",", "")) * _PERF_UNIT_TO_WAN[
            form["unit"]
        ]
        narrative_wan = annual["value"]
        diff = abs(narrative_wan - annual_wan)
        envelope = compute_dynamic_envelope(
            [
                (annual["scale"], annual["unit"]),
                (_perf_scale_digits(form["annual_raw"]), form["unit"]),
            ]
        )
        if not amount_difference_exceeds_policy(diff, envelope):
            return
        # 解释豁免只看说明侧散文：申报表固定字段（如「上年结转资金 0」）
        # 是表格标签不是差异解释，不得触发豁免。
        if _PERF_EXPLAIN_RE.search(section["text"]):
            return
        page = _txt_fund_page_for(offsets, annual["pos"])
        diff_display = diff.quantize(Decimal("0.01"))
        issues.append(
            self._issue(
                f"「{project}」绩效阶段金额不一致：项目经费情况说明「年度预算"
                f"安排」{annual['raw']}{annual['unit']}"
                f"（={narrative_wan.quantize(Decimal('0.01'))} 万元）与财政项目"
                f"支出绩效目标申报表年度资金申请总额 {form['annual_raw']}"
                f"{form['unit']}（={annual_wan.quantize(Decimal('0.01'))} 万元）"
                f"相差 {diff_display} 万元，且未说明口径差异。"
                "请核实同项目同年度金额，或补充差异原因说明。",
                {
                    "page": page,
                    "pos": 0,
                    "section": section["title"],
                    "project": project,
                    "phase": "年度（当年）",
                    "amount_a": annual["raw"],
                    "unit_a": annual["unit"],
                    "amount_a_wan": str(narrative_wan.quantize(Decimal("0.01"))),
                    "amount_b": form["annual_raw"],
                    "unit_b": form["unit"],
                    "amount_b_wan": str(annual_wan.quantize(Decimal("0.01"))),
                    "diff_wan": str(diff_display),
                    "form_page": form["page"],
                    "fiscal_year": year,
                    "comparison": "annual_vs_annual",
                    "obligation_id": "OBL-PERF-PHASE-AMOUNT",
                },
                severity="high",
                # D0 RC-1a：evidence 只保留说明侧原句（finding 页码即
                # 说明侧页码）；申报表侧数值已在 message/location 携带，
                # 拼接标签与跨页内容会让原文匹配必然失败。
                evidence_text=str(
                    (annual.get("sentence") or "").strip()
                    or f"年度预算安排 {annual['raw']}{annual['unit']}"
                )[:200],
                section_id=section["title"],
            )
        )


ALL_BUDGET_RULES: List[Rule] = [
    BUD001_StructureAndAnchors(),
    BUD002_PlaceholderCheck(),
    BUD003_YearConsistency(),
    BUD101_T1Balance(),
    BUD102_T3TotalFormula(),
    BUD103_T8TotalFormula(),
    BUD104_T9Formula(),
    BUD105_CrossTableChecks(),
    BUD106_EmptyTableStatement(),
    BUD107_TextTableConsistency(),
    BUD108_PerformanceTargetConsistency(),
    BUD109_FunctionalClassificationNameConsistency(),
    BUD110_DetailRowFormulaConsistency(),
    BUD111_ComparativePercentConsistency(),
    BUD112_ItemAmountConsistency(),
    BUD113_DocumentScopeTerminology(),
    # 清单 B-08 / C-16：财政拨款支出主要内容逐项金额（含元→万元四舍五入）
    BUD114_FunctionalEntryAmountConsistency(),
    # 口径决议④ / 清单 A-09：三公数量要素（金额驱动）
    BUD115_ThreePublicCountDisclosure(),
    # WP4-H：项目绩效阶段金额披露一致性（OBL-PERF-PHASE-AMOUNT，budget only）
    R33PerfPhaseAmount(),
]

# 2026-10-22 检查点清单全系统默认：T4 平衡与三列勾稽、T2 来源加总、类款项层级、
# 表间同科目、主要内容细化到项、政府采购、绩效要素、编制说明要素（清单 C-01~C-04、
# C-07、B-08、B-10、A-10~A-12、C-10~C-12）。
# 只导入模块：先导入清单模块时本模块尚未执行完，规则由清单模块在加载完成后自行登记（幂等）。
from . import checklist_budget_rules as _checklist_budget_rules  # noqa: E402,F401
