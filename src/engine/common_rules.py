from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from .amount_math import (
    classify_amount_diff,
    compute_dynamic_envelope,
    rounding_envelope,
)
from .rule_policy import amount_difference_exceeds_policy, percentage_difference_exceeds_policy
from .budget_rules import _append_relation_receipt, _portable_amount_tolerance, find_budget_anchors
from .rule_outcome import RuleDeferred, RuleNotApplicable
from .rules_v33 import (
    Document,
    Issue,
    Rule,
    find_table_anchors,
    _get_table_rows,
    _TXT_FUND_UNIT_TO_WAN,
    _nar_repeat_section_of,
    _nar_repeat_sections,
    _record_v33_consumption,
    _resolve_fiscal_year,
    _span_page_fragments,
    _txt_fund_display,
    _txt_fund_merged_pages,
    _txt_fund_norm,
    _txt_fund_page_for,
)
from src.services.document_profile_resolver import resolve_report_kind_from_path
from src.utils.narration import (
    _NEW_PARAGRAPH_RE,
    merge_page_texts,
    merge_soft_wrapped_lines as _merge_soft_wrapped_lines_shared,
)

_AMOUNT = r"([0-9][0-9,]*\.?[0-9]*)"


def _page_texts(doc: Document) -> List[str]:
    texts = getattr(doc, "page_texts", None)
    if not isinstance(texts, list):
        return []
    return [str(item or "") for item in texts]


def _page_tables(doc: Document) -> List[Any]:
    tables = getattr(doc, "page_tables", None)
    if not isinstance(tables, list):
        return []
    return tables


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        return None
    try:
        return float(text)
    except Exception:
        return None


def _infer_report_kind(doc: Document) -> str:
    """材料文种判定（收敛到唯一解析器）。

    此前这里有独立的第三份实现：整条 ``doc.path`` 做关键词匹配，并在
    识别不到时兜底 ``"final"``。整串路径匹配有问题——仓库目录名
    ``GovBudgetChecker`` 自带 "Budget"，会让任何材料被判成预算；兜底 final
    则把"不知道"伪装成"知道了"。

    现在的取值顺序（独立验收 2026-09-17 kind_disagreement 反例整改）：

    1. **消费执行入口一次解析的结论** ``doc.report_kind``——同一份材料
       在 pipeline 与通用规则里不允许得出互斥文种；
    2. 没有挂接结论时（如单测直接构造 Document），才按"文件名基名 +
       正文首页"推断；识别不到就是 ``"unknown"``，不兜底。

    本函数的唯一调用方按 ``budget`` / 其它 二分支选择锚点集合。
    """
    attached = str(getattr(doc, "report_kind", "") or "").strip().lower()
    if attached in {"budget", "final", "unknown", "non_budget"}:
        return attached
    return resolve_report_kind_from_path(
        str(getattr(doc, "path", "") or ""),
        _page_texts(doc),
    )


def _find_first_amount(text: str, patterns: Sequence[str]) -> Optional[float]:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.S)
        if not match:
            continue
        value = _to_float(match.group(1))
        if value is not None:
            return value
    return None


def _extract_three_public_narrative(text: str) -> Dict[str, Optional[float]]:
    return {
        "total": _find_first_amount(
            text,
            [
                r"\u4e09\u516c[^\n]{0,40}\u7ecf\u8d39(?:\u652f\u51fa)?"
                r"(?:\u9884\u7b97\u6570|\u51b3\u7b97\u6570|\u9884\u7b97|\u51b3\u7b97)?"
                r"(?:\u4e3a|\u662f)?\s*" + _AMOUNT + r"\u4e07\u5143",
                r"\u4e09\u516c[^\n]{0,20}\u5408\u8ba1[^\n]{0,8}" + _AMOUNT + r"\u4e07\u5143",
            ],
        ),
        "abroad": _find_first_amount(
            text,
            [r"\u56e0\u516c\u51fa\u56fd(?:\uff08\u5883\uff09|\(\u5883\)|\u5883)?\u8d39\s*" + _AMOUNT + r"\u4e07\u5143"],
        ),
        "car_total": _find_first_amount(
            text,
            [r"\u516c\u52a1\u7528\u8f66\u8d2d\u7f6e\u53ca\u8fd0\u884c\u8d39[^0-9]{0,4}" + _AMOUNT + r"\u4e07\u5143"],
        ),
        "car_buy": _find_first_amount(
            text,
            [r"\u516c\u52a1\u7528\u8f66\u8d2d\u7f6e\u8d39\s*" + _AMOUNT + r"\u4e07\u5143"],
        ),
        "car_run": _find_first_amount(
            text,
            [r"\u516c\u52a1\u7528\u8f66\u8fd0\u884c\u8d39\s*" + _AMOUNT + r"\u4e07\u5143"],
        ),
        "reception": _find_first_amount(
            text,
            [r"\u516c\u52a1\u63a5\u5f85\u8d39\s*" + _AMOUNT + r"\u4e07\u5143"],
        ),
    }


# ---------------------------------------------------------------------------
# ZC-02（SYS-04）：三公表格数值改为语义列映射。
# 旧实现按"数字最多的一行 + 固定位置（合计、出国、接待、公车小计、购置、
# 运行）"取数，合法列序变化（如「合计、出国、公车小计、购置、运行、接待」）
# 会产生 4 条错配报警。现在：表头文本 → 字段 语义匹配后按列取数；
# 匹配不到语义的列不参与判定，宁缺毋错。
# ---------------------------------------------------------------------------

#: 表头语义匹配表：顺序敏感——更具体的模式在前（car_total 必须先于
#: car_buy / car_run，「机关运行」必须先于泛化「运行」）。
_THREE_PUBLIC_HEADER_MATCHERS: Sequence[Tuple[str, Sequence[str]]] = (
    ("org_run", ("机关运行",)),
    ("car_total", ("购置及运行", "购置及运行维护")),
    ("car_buy", ("购置费", "购置")),
    ("car_run", ("运行维护费", "运行费", "运行")),
    ("reception", ("公务接待", "接待")),
    ("abroad", ("因公出国", "出国")),
    ("total", ("合计", "总计")),
)


def _match_three_public_header(raw_text: Any) -> Optional[str]:
    compact = _compact_text(str(raw_text or ""))
    if not compact:
        return None
    for field, tokens in _THREE_PUBLIC_HEADER_MATCHERS:
        if any(token in compact for token in tokens):
            return field
    return None


def _extract_three_public_table_values_semantic(
    page_tables: Any,
) -> Optional[Dict[str, Optional[float]]]:
    """从表结构中按表头语义提取三公数值；无语义证据时返回 None（不猜位）。"""
    if not isinstance(page_tables, list):
        return None
    best: Optional[Dict[str, Optional[float]]] = None
    best_matched = 0
    for table in page_tables:
        if not isinstance(table, list) or len(table) < 2:
            continue
        # 找表头行：前 4 行中非数值单元格最多的行
        header_idx = 0
        header_non_numeric = -1
        for row_idx, row in enumerate(table[:4]):
            if not isinstance(row, list):
                continue
            non_numeric = sum(1 for cell in row if _to_float(cell) is None and str(cell or "").strip())
            if non_numeric > header_non_numeric:
                header_non_numeric = non_numeric
                header_idx = row_idx
        header_row = table[header_idx] if isinstance(table[header_idx], list) else []
        if not header_row:
            continue
        field_by_col: Dict[int, str] = {}
        for col_idx, cell in enumerate(header_row):
            field = _match_three_public_header(cell)
            if field and field not in field_by_col.values():
                field_by_col[col_idx] = field
        # 至少三列具备可读语义，允许金额行缺格时由规则逐项记未完成。
        if "total" not in field_by_col.values() or len(field_by_col) < 3:
            continue
        for row in table[header_idx + 1 :]:
            if not isinstance(row, list):
                continue
            values: Dict[str, Optional[float]] = {
                "total": None,
                "abroad": None,
                "reception": None,
                "car_total": None,
                "car_buy": None,
                "car_run": None,
                "org_run": None,
            }
            matched = 0
            for col_idx, field in field_by_col.items():
                value = _to_float(row[col_idx]) if col_idx < len(row) else None
                if value is not None:
                    values[field] = value
                    matched += 1
            if values.get("total") is None:
                continue
            if best is None or matched > best_matched:
                best = values
                best_matched = matched
    return best


def _has_three_public_core_fields(values: Mapping[str, Optional[float]]) -> bool:
    """至少识别到一个语义数值后交给规则记录缺项，不能静默丢弃部分表。"""
    return any(
        values.get(key) is not None
        for key in ("total", "abroad", "reception", "car_total", "car_buy", "car_run")
    )


def _find_three_public_table(doc: Document) -> Tuple[Optional[int], Optional[Dict[str, Optional[float]]]]:
    """定位三公经费表并按语义提取表侧数值（ZC-02 / SYS-04）。

    顺序：表头语义映射的表结构提取优先；无表结构时退化为"三公表页文本的
    标签化提取"（与说明侧同一套标签谓词，位置无关）。固定位置映射已删除。
    """
    texts = _page_texts(doc)
    tables = _page_tables(doc)

    for idx, page_text in enumerate(texts):
        if "\u4e09\u516c" not in page_text:
            continue
        if "\u8868" not in page_text:
            continue
        if "\u9884\u7b97" not in page_text and "\u51b3\u7b97" not in page_text:
            continue
        if "\u76ee\u5f55" in page_text[:120]:
            continue

        if idx < len(tables):
            from_table = _extract_three_public_table_values_semantic(tables[idx])
            if from_table is not None and _has_three_public_core_fields(from_table):
                return idx + 1, from_table

        # ZC-02 纪律：表侧数值只来自表结构的语义列映射。
        # 不回退到"表页文本的标签化提取"——说明侧已消费同一批文本，
        # 再拿来当表侧会造成"自己和自己比"的假一致，掩蔽真实差异；
        # 表结构缺失时宁可记"未定位到三公经费表格数值"（fail-closed）。
    return None, None


def _close(
    a: Optional[float], b: Optional[float], tol: Optional[float] = None, terms: int = 1
) -> bool:
    """统一政策口径的金额近似相等：阈值 = max(政策容差, terms 项显示舍入包络)。

    Decimal 计算，避免 0.3−0.29 这类浮点尾差把恰好 0.01 的差判成超限。
    """
    if a is None or b is None:
        return False
    diff = abs(Decimal(str(a)) - Decimal(str(b)))
    if tol is not None:
        return diff <= Decimal(str(tol))
    return not amount_difference_exceeds_policy(diff, rounding_envelope(terms))


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _snippet(text: str, start: int, end: int, radius: int = 24) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    return text[left:right]


def _sentence_around(text: str, start: int, end: int) -> str:
    if not text:
        return ""
    separators = "。！？；\n"
    left = -1
    for sep in separators:
        idx = text.rfind(sep, 0, max(start, 0))
        if idx > left:
            left = idx

    right_candidates = [text.find(sep, min(end, len(text))) for sep in separators]
    right_candidates = [idx for idx in right_candidates if idx != -1]
    right = min(right_candidates) if right_candidates else len(text)

    begin = left + 1
    finish = right + 1 if right < len(text) else right
    sentence = text[begin:finish].strip()
    if not sentence:
        return _snippet(text, start, end, radius=36).strip()
    return sentence


# ---------------------------------------------------------------------------
# B 档一期 MR-B4（2026-09-29）：CMM-001 决算侧新管线。
# 根因四实证（4/4 决算冻结夹具复验）：旧说明侧 6 字段正则全部要求
# 「字段名+金额+万元」连续形态，而 PDF 断行把「因公出国（境）/费决算为」
# 「0.3 万/元」劈开、词形写「购置及运行维护费」，正则全失配 → 0/6 字段
# → insufficient。另：旧表侧「取数字最多的行按位置硬映射」对 12 列表七
# 会把决算合计映射到「出国」列（误报雷），本管线换严格网格。
# ---------------------------------------------------------------------------

#: 字段谓词链：费(支出)?(决算|预算)?(数)?(为|是)? 金额 万元——
#: 容忍「费决算为」「费支出决算」「费支出」等形态；「增加/减少」等
#: 同比谓词不在链内，天然不会误配同比变化句（决算增加 0.3 ≠ 决算为 0.3）。
_NAR_PRED = r"(?:支出)?(?:决算)?(?:数)?(?:为|是)?"
_NAR_AMT = r"([0-9][0-9,，]*\.?[0-9]*)\s*万\s*元"

_NAR_TOTAL_BUDGET_RE = re.compile(
    r"(?:年初预算|预算数|预算)(?:数)?(?:为|是)?\s*" + _NAR_AMT
)
_NAR_TOTAL_FINAL_RE = re.compile(
    r"(?:支出决算|决算数|决算)(?:数)?(?:为|是)?\s*" + _NAR_AMT
)
_NAR_ABROAD_RE = re.compile(r"因公出国（境）?费" + _NAR_PRED + r"\s*" + _NAR_AMT)
_NAR_CAR_TOTAL_RE = re.compile(r"公务用车购置及运行(?:维护)?费" + _NAR_PRED + r"\s*" + _NAR_AMT)
_NAR_CAR_BUY_RE = re.compile(r"公务用车购置(?:费|支出)" + _NAR_PRED + r"\s*" + _NAR_AMT)
_NAR_CAR_RUN_RE = re.compile(r"公务用车运行(?:维护)?(?:费|支出)" + _NAR_PRED + r"\s*" + _NAR_AMT)
_NAR_RECEPTION_RE = re.compile(r"公务接待费" + _NAR_PRED + r"\s*" + _NAR_AMT)

#: 表七 12 列 → 特征名（预算/决算 × 合计|出国|车小|购置|运行|接待）
_T7_COL_MAPPING = {
    0: (0, 0), 1: (0, 1), 2: (1, 0), 3: (1, 1), 4: (2, 0), 5: (2, 1),
    6: (3, 0), 7: (3, 1), 8: (4, 0), 9: (4, 1), 10: (5, 0), 11: (5, 1),
}
_T7_FEATURES = ("total", "abroad", "car_sub", "car_buy", "car_run", "reception")


def _nar_amount_to_decimal(raw: str) -> Optional[Decimal]:
    text = str(raw or "").strip().replace(",", "").replace("，", "")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        return None
    return Decimal(text)


def _nar_first_decimal(text: str, pattern: "re.Pattern[str]") -> Optional[Decimal]:
    m = pattern.search(text)
    if not m:
        return None
    return _nar_amount_to_decimal(m.group(1))


def _nar_total_match(text: str, pattern: "re.Pattern[str]"):
    from .native_three_public_ratios import subject_before

    for match in pattern.finditer(text):
        indicator, start = subject_before(text[:match.start()])
        if indicator == "total_actual":
            return match, start
    return None, None


def _nar_total_decimal(text: str, pattern: "re.Pattern[str]") -> Optional[Decimal]:
    match, _ = _nar_total_match(text, pattern)
    return _nar_amount_to_decimal(match.group(1)) if match else None


def _nar_pick(*vals: Optional[Decimal]) -> Optional[Decimal]:
    """取第一个非 None 值——不能用 `or`：Decimal("0") 为 falsy，
    会把合法的 0 万元（「因公出国 0 万元」）误当缺失回退到其它段
    （石泉接待 0 被回退成 1.53 的实测根因）。"""
    for v in vals:
        if v is not None:
            return v
    return None


def _locked_three_public_section(merged_all: str) -> str:
    """锁定三公经费情况说明正文段（取**最后一个**含万元内容的候选——
    目录候选无万元自然出局）；锁定失败返回空串，由调用方回退旧路径。

    候选只认主章节「X、」裸形态：若把「（一）总体…（二）具体…」子标题
    也当候选，「（二）」会作为最后候选把 (一) 总体段截掉（宜川实测），
    总额提取随之丢失。
    """
    best = ""
    for m in re.finditer(
        r"(?:^|\n)[一二三四五六七八九十]+、[^\n]{0,40}三公[^\n]{0,40}说明",
        merged_all,
    ):
        rest = merged_all[m.end():]
        m_next = re.search(r"(?:^|\n)[一二三四五六七八九十]+、", rest)
        seg = rest[: m_next.start()] if m_next else rest[:4000]
        if "万元" in seg and len(seg) > 40:
            best = seg
    return best


def _extract_three_public_narrative_v2(section_text: str) -> Dict[str, Optional[Decimal]]:
    """段内软接合后的三公说明提取（Decimal，万元）。

    总额取自（一）总体情况说明段；分项取自（二）具体情况说明段——
    （二）是分项的权威披露面。石泉样张（一）写接待决算 1.53、（二）写 0，
    表内亦为 0：(一) 侧矛盾由 V33-244 专项承担，CMM-001 锚定（二）避免
    同源双报。某段缺失时整段回退到全文。
    """
    section_text = re.sub(r"\(cid:\d+\)", "", section_text)
    m_overall = re.search(r"[（(]一[)）][^\n]{0,40}总体情况说明", section_text)
    m_detail = re.search(r"[（(]二[)）][^\n]{0,40}具体情况说明", section_text)
    overall = section_text[m_overall.end(): m_detail.start()] if m_overall else section_text
    detail = section_text[m_detail.end():] if m_detail else section_text

    joined_overall = "\n".join(_merge_soft_wrapped_lines_shared(overall))
    joined_detail = "\n".join(_merge_soft_wrapped_lines_shared(detail))

    return {
        "total_budget": _nar_total_decimal(joined_overall, _NAR_TOTAL_BUDGET_RE),
        "total_final": _nar_total_decimal(joined_overall, _NAR_TOTAL_FINAL_RE),
        "abroad": _nar_pick(
            _nar_first_decimal(joined_detail, _NAR_ABROAD_RE),
            _nar_first_decimal(joined_overall, _NAR_ABROAD_RE),
        ),
        "car_total": _nar_pick(
            _nar_first_decimal(joined_detail, _NAR_CAR_TOTAL_RE),
            _nar_first_decimal(joined_overall, _NAR_CAR_TOTAL_RE),
        ),
        "car_buy": _nar_pick(
            _nar_first_decimal(joined_detail, _NAR_CAR_BUY_RE),
            _nar_first_decimal(joined_overall, _NAR_CAR_BUY_RE),
        ),
        "car_run": _nar_pick(
            _nar_first_decimal(joined_detail, _NAR_CAR_RUN_RE),
            _nar_first_decimal(joined_overall, _NAR_CAR_RUN_RE),
        ),
        "reception": _nar_pick(
            _nar_first_decimal(joined_detail, _NAR_RECEPTION_RE),
            _nar_first_decimal(joined_overall, _NAR_RECEPTION_RE),
        ),
    }


def _t7_cell_to_decimal(cell: Any) -> Optional[Decimal]:
    text = str(cell or "").strip().replace(",", "").replace("，", "")
    if not text or text in {"-", "—", "–"}:
        return None
    if not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", text):
        return None
    return Decimal(text)


def three_public_narrative_refs(doc: Any, scope: str, key: str) -> List[Dict[str, Any]]:
    """Use the same predicates and detail/overall priority as amount extraction.

    Source ranges retain physical pages and literal quotes, including commas.
    A table value never determines where to look in the narrative.
    """
    import unicodedata
    from .native_narrative_checks import _Text

    patterns = {"total_final": _NAR_TOTAL_FINAL_RE, "abroad": _NAR_ABROAD_RE,
                "car_total": _NAR_CAR_TOTAL_RE, "car_buy": _NAR_CAR_BUY_RE,
                "car_run": _NAR_CAR_RUN_RE, "reception": _NAR_RECEPTION_RE}
    if key not in patterns:
        return []
    text = _Text.from_pages(doc.page_texts)
    compact_scope = "".join(unicodedata.normalize("NFKC", scope).split())
    start = text.compact.rfind(compact_scope)
    if start < 0 or not compact_scope:
        return []
    detail = re.search(r"\(二\)[^。]{0,40}具体情况说明", compact_scope)
    overall = re.search(r"\(一\)[^。]{0,40}总体情况说明", compact_scope)
    overall_start = overall.end() if overall else 0
    overall_end = detail.start() if detail else len(compact_scope)
    segments = [(overall_start, overall_end)]
    if key != "total_final" and detail:
        segments.insert(0, (detail.end(), len(compact_scope)))
    pattern = re.compile(unicodedata.normalize("NFKC", patterns[key].pattern))
    for left, right in segments:
        if key == "total_final":
            match, subject_start = _nar_total_match(compact_scope[left:right], pattern)
            if match:
                return text.refs(start + left + subject_start, start + left + match.end(), "说明决算金额")
            continue
        match = pattern.search(compact_scope, left, right)
        if match:
            return text.refs(start + match.start(), start + match.end(), "说明决算金额")
    return []


def _extract_t7_strict_grid(rows: Any) -> Optional[Dict[str, Dict[str, Optional[Decimal]]]]:
    """表七 12 列双口径严格网格（空白单元格 → None，不做位置硬猜）。

    数据行取「预算数/决算数」表头行的下一行（与 V33-244 同一定位规则）。
    表内标注「单位：万元」，说明侧同为万元口径，直接比较。
    """
    if not rows:
        return None
    data_row = None
    for r_idx, row in enumerate(rows):
        row_txt = "".join([str(c) for c in row if c])
        if "预算数" in row_txt or "决算数" in row_txt:
            if r_idx + 1 < len(rows):
                data_row = rows[r_idx + 1]
            break
    if data_row is None:
        data_row = rows[-1]
    if not data_row:
        return None

    grid: Dict[str, Dict[str, Optional[Decimal]]] = {
        "budget": {name: None for name in _T7_FEATURES},
        "final": {name: None for name in _T7_FEATURES},
    }
    for col_idx, (feat_idx, type_idx) in _T7_COL_MAPPING.items():
        if col_idx < len(data_row):
            value = _t7_cell_to_decimal(data_row[col_idx])
            if value is not None:
                key = "budget" if type_idx == 0 else "final"
                grid[key][_T7_FEATURES[feat_idx]] = value
    return grid


class CMM001_ThreePublicNarrativeConsistency(Rule):
    code, severity = "CMM-001", "warn"
    desc = "\u4e09\u516c\u8868\u4e0e\u60c5\u51b5\u8bf4\u660e\u4e00\u81f4\u6027\uff08\u9884/\u51b3\u7b97\u901a\u7528\uff09"

    #: 表七锚点（弯/直引号双变体，决算材料实测锚点为弯引号）
    _T7_ANCHORS = (
        "一般公共预算财政拨款“三公”经费支出决算表",
        '一般公共预算财政拨款"三公"经费支出决算表',
    )

    def apply(self, doc: Document) -> List[Issue]:
        # B 档一期 MR-B4：决算材料（存在表七）走新管线——说明侧段内软接合
        # + 谓词链/词形容忍（Decimal）× 表七严格网格；预算材料与无表七
        # 材料保持旧路径（预算三份样张当前 pass，行为零变更）。
        kind = _infer_report_kind(doc)
        if getattr(doc, "report_kind", None) == "unknown" and kind == "unknown":
            raise RuleDeferred(self.code, detail="文种待确认，三公经费的预算或决算表文口径尚未确定")
        t7_rows = None
        if kind != "budget":
            for anchor in self._T7_ANCHORS:
                t7_rows = _get_table_rows(doc, anchor)
                if t7_rows:
                    break
        if kind == "budget" or not t7_rows:
            return self._apply_legacy(doc)
        return self._apply_final(doc, t7_rows)

    def _apply_final(self, doc: Document, t7_rows: Any) -> List[Issue]:
        if getattr(doc, "parse_artifact", None) is not None:
            from .native_table_text import check_three_public_details
            return check_three_public_details(self, doc)
        grid = _extract_t7_strict_grid(t7_rows)
        if grid is None:
            return self._apply_legacy(doc)

        merged_all = "\n".join(_page_texts(doc))
        section = _locked_three_public_section(merged_all)
        if not section:
            return self._apply_legacy(doc)
        nar = _extract_three_public_narrative_v2(section)
        if nar.get("car_total") is None and all(
            nar.get(key) is not None for key in ("car_buy", "car_run")
        ):
            nar["car_total"] = nar["car_buy"] + nar["car_run"]
        if grid["final"].get("car_sub") is None and all(
            grid["final"].get(key) is not None for key in ("car_buy", "car_run")
        ):
            grid["final"]["car_sub"] = grid["final"]["car_buy"] + grid["final"]["car_run"]

        # 表格页码：表七数据行所在页（evidence 定位用）
        table_page = None
        texts = _page_texts(doc)
        for idx, pt in enumerate(texts):
            if any(anchor in pt for anchor in self._T7_ANCHORS):
                table_page = idx + 1
                break

        # RC-01：表侧操作数优先取统一事实（FIN_07 行科目×口径）；
        # 旧网格降级为诊断对照。事实被识别风险压住 → 该关系转未完成，
        # 不回退网格值；上下文缺该科目事实 → 允许网格兜底。
        fact_ctx = getattr(doc, "fact_context", None)
        fact_operands: Dict[str, Tuple[Any, Any, Optional[str]]] = {}
        if fact_ctx is not None:
            from src.engine.fact_context import resolve_operand

            _T7_FACT_KEYS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
                "total_budget": ("budget", ("合计", "总计")),
                "total_final": ("actual", ("合计", "总计")),
                "abroad": ("actual", ("因公出国",)),
                "car_total": ("actual", ("公务用车购置及运行",)),
                # 单项必须使用具体科目名，避免“购置”子串命中“购置及运行”合并项。
                "car_buy": ("actual", ("公务用车购置费",)),
                "car_run": ("actual", ("公务用车运行",)),
                "reception": ("actual", ("公务接待",)),
            }
            for key, (indicator, tokens) in _T7_FACT_KEYS.items():
                stage = "年初预算" if key == "total_budget" else "决算"
                resolution = resolve_operand(
                    fact_ctx,
                    indicator,
                    table_code="FIN_07_three_public",
                    subject_tokens=tokens,
                    budget_stages=(stage,),
                )
                fact_operands[key] = (
                    resolution.value,
                    resolution.fact,
                    resolution.reason if resolution.status == "blocked" else None,
                )

        # (说明字段, 网格路径, 显示名)——分项均为决算口径；(一) 总额双口径
        checks = [
            ("total_budget", ("budget", "total"), "三公合计（预算）"),
            ("total_final", ("final", "total"), "三公合计（决算）"),
            ("abroad", ("final", "abroad"), "因公出国（境）费"),
            ("car_total", ("final", "car_sub"), "公务用车小计"),
            ("car_buy", ("final", "car_buy"), "公务用车购置费"),
            ("car_run", ("final", "car_run"), "公务用车运行费"),
            ("reception", ("final", "reception"), "公务接待费"),
        ]
        compared = 0
        missing_nar: List[str] = []
        blank_cells: List[str] = []
        incomplete_relations: List[str] = []
        issues: List[Issue] = []

        def _receipt(
            key: str,
            label: str,
            status: str,
            incomplete: Optional[str] = None,
            operand_ids: Sequence[str] = (),
        ) -> None:
            _append_relation_receipt(
                doc,
                self.code,
                f"san_gong:{key}:narrative_vs_table",
                formula=f"narrative.{key} == table.FIN_07.{key} (万元)",
                status=status,
                incomplete_reason=incomplete,
                tolerance=_portable_amount_tolerance(),
                operand_fact_ids=list(operand_ids),
            )

        for key, grid_path, label in checks:
            fact_sv, fact_ref, fact_block = fact_operands.get(
                key, (None, None, None)
            )
            operand_ids: List[str] = []
            if fact_sv is not None:
                tab = fact_sv
                if fact_ref is not None:
                    operand_ids.append(fact_ref.fact_uid)
            elif fact_block is not None:
                # RC-01：事实被拒（ambiguous/low_confidence/歧义）→ 该关系
                # 转未完成，不得回退网格值冒充确定结论。
                incomplete_relations.append(f"{label}：{fact_block}")
                _receipt(
                    key,
                    label,
                    "insufficient_data",
                    fact_block,
                    operand_ids=[fact_ref.fact_uid] if fact_ref is not None else [],
                )
                continue
            else:
                tab = grid[grid_path[0]][grid_path[1]]
            val = nar.get(key)
            if val is None:
                # RC-04：缺披露不能自动等同无此项——说明未提及该字段时
                # 该关系未完成，不得记 not_applicable 冒充完成。
                missing_nar.append(label)
                incomplete_relations.append(f"{label}：说明未披露")
                _receipt(
                    key,
                    label,
                    "insufficient_data",
                    f"{label}说明未披露，无可比对操作数",
                    operand_ids=operand_ids,
                )
                continue
            if tab is None and val == 0 and key not in {"total_budget", "total_final"}:
                # Zero is an explicit no-expenditure statement. For a blank
                # detail cell, the matching narrative zero is sufficient to
                # classify this item as not applicable; nonzero text against a
                # blank cell remains unresolved below.
                grid[grid_path[0]][grid_path[1]] = Decimal("0")
                _receipt(
                    key,
                    label,
                    "not_applicable",
                    "说明明确为0且表格该分项留空，按无此项处理",
                    operand_ids=operand_ids,
                )
                continue
            if tab is None:
                # 表内留空且说明有金额，不得把缺操作数记成已完成；只有双方
                # 都明确为零/无此项时才允许不适用。
                blank_cells.append(label)
                reason = f"{label}表内留空，无法与已披露的说明金额核对"
                incomplete_relations.append(reason)
                _receipt(key, label, "insufficient_data", reason, operand_ids=operand_ids)
                continue
            compared += 1
            # RC-06：统一政策容差（rule_policy.AMOUNT_TOLERANCE_WAN + 独立舍入包络），
            # 不再使用本规则私设的 0.01 万元。
            diff_label, diff_val = classify_amount_diff(val, tab, 1)
            if diff_label != "mismatch":
                _receipt(key, label, "pass", operand_ids=operand_ids)
                continue
            severity = "error" if key == "car_run" else "warn"
            message = f"三公表与说明不一致：{label}说明={val}万元，表内={tab}万元"
            if key == "car_run":
                message += "；建议：请统一“公务用车运行费”在表格与情况说明中的金额口径"
            relation_id = f"{self.code}:san_gong:{key}:narrative_vs_table"
            fact_ids = [fact_ref.fact_uid] if fact_ref is not None else []
            evidence_ids = list(getattr(fact_ref, "evidence_ids", []) or []) if fact_ref is not None else []
            issue = self._issue(
                message,
                {"page": table_page or 1},
                severity,
                evidence_text=(
                    f"narrative={val}, table={tab}, field={label}"
                    + (f"（说明未提及：{'、'.join(missing_nar)}）" if missing_nar else "")
                    + (f"（表内留空：{'、'.join(blank_cells)}）" if blank_cells else "")
                ),
                check_relation_id=relation_id,
                fact_ids=fact_ids,
                evidence_ids=evidence_ids,
            )
            issues.append(issue)
            _receipt(key, label, "fail", operand_ids=operand_ids)

        # 说明侧内部勾稽：公车小计 = 购置 + 运行（三者齐备才判）
        ct, cb, cr = nar.get("car_total"), nar.get("car_buy"), nar.get("car_run")
        if None not in (ct, cb, cr):
            relation_id = f"{self.code}:san_gong:narrative_car_balance"
            car_diff_label, car_diff_val = classify_amount_diff(ct, cb + cr, 2)
            if car_diff_label == "mismatch":
                issues.append(
                    self._issue(
                        "三公文字说明内部勾稽不一致：公车小计≠购置费+运行费",
                        {"page": table_page or 1},
                        "warn",
                        evidence_text=f"car_total={ct}, car_buy={cb}, car_run={cr}",
                        check_relation_id=relation_id,
                    )
                )
            _append_relation_receipt(
                doc,
                self.code,
                "san_gong:narrative_car_balance",
                formula="narrative.car_total == narrative.car_buy + narrative.car_run (万元)",
                status="fail" if car_diff_label == "mismatch" else "pass",
                tolerance=_portable_amount_tolerance(),
            )
        else:
            _append_relation_receipt(
                doc,
                self.code,
                "san_gong:narrative_car_balance",
                formula="narrative.car_total == narrative.car_buy + narrative.car_run (万元)",
                status="not_applicable",
                incomplete_reason="未同时披露公车小计、购置费和运行费",
                tolerance=_portable_amount_tolerance(),
            )

        # 三公经费总额必须等于三项法定分项之和；无论正文或表格缺项，都留下
        # 明确的关系级未完成回执，不以文字/表格的局部一致冒充总额勾稽完成。
        table_sum_values: Dict[str, Optional[Decimal]] = {}
        table_sum_fact_refs: Dict[str, Any] = {}
        table_sum_blocked: Dict[str, Optional[str]] = {}
        for key, grid_key in (
            ("total_final", "total"),
            ("abroad", "abroad"),
            ("car_total", "car_sub"),
            ("reception", "reception"),
        ):
            fact_value, fact_ref, blocked_reason = fact_operands.get(
                key, (None, None, None)
            )
            if fact_value is not None:
                table_sum_values[key] = fact_value
                table_sum_fact_refs[key] = fact_ref
            elif blocked_reason:
                # 被事实层识别风险阻断时，不以同一张表的旧网格值绕过阻断。
                table_sum_values[key] = None
                table_sum_blocked[key] = blocked_reason
            elif key == "car_total":
                # 先等购置/运行事实尝试构成小计，再决定是否使用旧网格值。
                table_sum_values[key] = None
                table_sum_fact_refs[key] = None
            else:
                table_sum_values[key] = grid["final"].get(grid_key)
                table_sum_fact_refs[key] = None

        # 公车小计可由两个明确事实相加；如果其中任一事实因识别风险被阻断，
        # 不用旧表格值替代该关系操作数。
        if table_sum_values.get("car_total") is None:
            buy_value, buy_ref, buy_block = fact_operands.get(
                "car_buy", (None, None, None)
            )
            run_value, run_ref, run_block = fact_operands.get(
                "car_run", (None, None, None)
            )
            if buy_block or run_block:
                table_sum_blocked["car_total"] = buy_block or run_block
            elif buy_value is not None and run_value is not None:
                table_sum_values["car_total"] = buy_value + run_value
                table_sum_fact_refs["car_total"] = (buy_ref, run_ref)
            elif not table_sum_blocked.get("car_total"):
                table_sum_values["car_total"] = grid["final"].get("car_sub")

        for side, values, suffix in (
            ("说明", nar, "narrative_total_balance"),
            ("表格", table_sum_values, "table_total_balance"),
        ):
            required = ("total_final", "abroad", "car_total", "reception")
            missing = [key for key in required if values.get(key) is None]
            relation_id = f"{self.code}:san_gong:{suffix}"
            fact_ids = []
            if side == "表格":
                for key in required:
                    fact_ref = table_sum_fact_refs.get(key)
                    fact_refs = fact_ref if isinstance(fact_ref, tuple) else (fact_ref,)
                    fact_ids.extend(
                        item.fact_uid for item in fact_refs if item is not None
                    )
            car_value_key = "car_total"
            if missing:
                missing_labels = {
                    "total_final": "三公合计",
                    "abroad": "因公出国（境）费",
                    "car_total": "公务用车小计",
                    "reception": "公务接待费",
                }
                blocked_reasons = (
                    [table_sum_blocked[key] for key in missing if table_sum_blocked.get(key)]
                    if side == "表格"
                    else []
                )
                blocked_reason = "；".join(blocked_reasons)
                reason = blocked_reason or (
                    f"{side}缺少三公合计或分项："
                    f"{'、'.join(missing_labels[key] for key in missing)}"
                )
                incomplete_relations.append(reason)
                _append_relation_receipt(
                    doc,
                    self.code,
                    f"san_gong:{suffix}",
                    formula="total == abroad + car_total + reception (万元)",
                    status="insufficient_data",
                    incomplete_reason=reason,
                    operand_fact_ids=fact_ids,
                    tolerance=_portable_amount_tolerance(),
                )
                continue
            components = (
                values["abroad"] + values[car_value_key] + values["reception"]
            )
            diff_label, _ = classify_amount_diff(values["total_final"], components, 3)
            if diff_label == "mismatch":
                evidence_ids = []
                if side == "表格":
                    for key in required:
                        fact_ref = table_sum_fact_refs.get(key)
                        fact_refs = fact_ref if isinstance(fact_ref, tuple) else (fact_ref,)
                        for item in fact_refs:
                            evidence_ids.extend(
                                list(getattr(item, "evidence_ids", []) or [])
                                if item is not None
                                else []
                            )
                issues.append(
                    self._issue(
                        f"三公经费{side}内部勾稽不一致：合计={values['total_final']}万元，法定分项之和={components}万元",
                        {"page": table_page or 1},
                        "warn",
                        evidence_text=f"total={values['total_final']}; abroad={values['abroad']}; car_total={values[car_value_key]}; reception={values['reception']}",
                        check_relation_id=relation_id,
                        fact_ids=fact_ids,
                        evidence_ids=evidence_ids,
                    )
                )
            _append_relation_receipt(
                doc,
                self.code,
                f"san_gong:{suffix}",
                formula="total == abroad + car_total + reception (万元)",
                status="fail" if diff_label == "mismatch" else "pass",
                operand_fact_ids=fact_ids,
                tolerance=_portable_amount_tolerance(),
            )

        # RC-04：任一应检关系缺操作数（说明未披露/事实被拒）时整规则转
        # 未完成——已确认的比对差异以 partial_issues 保留，不得因部分
        # 关系可完成而掩盖漏查；关系级回执已逐条留痕。
        if incomplete_relations:
            raise RuleDeferred(
                self.code,
                detail=f"三公表×说明存在未完成关系：{'；'.join(incomplete_relations[:6])}",
                partial_issues=issues,
                unresolved_reasons=incomplete_relations,
            )
        return issues

    def _apply_legacy(self, doc: Document) -> List[Issue]:
        is_budget = _infer_report_kind(doc) == "budget"
        labels = {
            "total": "三公合计",
            "abroad": "因公出国（境）费",
            "reception": "公务接待费",
            "car_total": "公务用车购置及运行费",
            "car_buy": "公务用车购置费",
            "car_run": "公务用车运行费",
        }
        check_keys = tuple(labels)

        from .native_no_activity import budget_empty_three_public_evidence

        empty_proof = budget_empty_three_public_evidence(doc) if is_budget else None

        def _record_missing_relations(reason: str) -> None:
            for key, label in labels.items():
                _append_relation_receipt(
                    doc,
                    self.code,
                    f"san_gong:{key}:narrative_vs_table",
                    formula=f"narrative.{key} == table.{key} (万元)",
                    status="insufficient_data",
                    incomplete_reason=f"{label}：{reason}",
                    tolerance=_portable_amount_tolerance(),
                )
            for relation_suffix in ("narrative_total_balance", "table_total_balance"):
                _append_relation_receipt(
                    doc,
                    self.code,
                    f"san_gong:{relation_suffix}",
                    formula="total == abroad + car_total + reception (万元)",
                    status="insufficient_data",
                    incomplete_reason=reason,
                    tolerance=_portable_amount_tolerance(),
                )

        texts = _page_texts(doc)
        if not texts:
            _record_missing_relations("未提取到可用正文")
            raise RuleDeferred(
                self.code,
                detail="未提取到正文页面",
                unresolved_reasons=["未提取到正文页面"],
            )

        full_text = "\n".join(texts)
        narrative = _extract_three_public_narrative(full_text)
        # 预算说明常以“无公务用车购置及运行费”“无公务接待费”表达零值；
        # 这类原文明示应作为零证据参与勾稽，而不是永远记“分项缺失”。
        zero_fields: set[str] = set()
        if is_budget:
            from .three_public_zero import explicit_zero_fields
            zero_fields = explicit_zero_fields(full_text)
            for key in zero_fields:
                if key in narrative and narrative[key] is None:
                    narrative[key] = 0.0
        if all(value is None for value in narrative.values()) and not is_budget:
            _record_missing_relations("三公说明未披露可比较金额")
            raise RuleDeferred(
                self.code,
                detail="未提取到三公经费情况说明数值",
                unresolved_reasons=["未提取到三公经费情况说明数值"],
            )

        fact_ctx = getattr(doc, "fact_context", None)
        if empty_proof is not None:
            # 空表说明已证实 T9 无金额：表侧六个操作数按 0 参与比对，
            # 不再把“原件空白”误报成分项未披露。
            table_page = empty_proof[1][0].get('page') if empty_proof[1] else None
            table_values = {key: 0.0 for key in labels}
        else:
            table_page, table_values = _find_three_public_table(doc)
            if table_values is None:
                if is_budget and fact_ctx is not None:
                    # 事实表可独立提供带身份的操作数；部分原生/表格解析失败时
                    # 继续事实检查，剩余缺项仍以 insufficient_data 留痕。
                    table_values = {
                        key: None for key in ("total", "abroad", "reception", "car_total", "car_buy", "car_run")
                    }
                else:
                    _record_missing_relations("三公表缺失或没有可解析数值")
                    raise RuleDeferred(
                        self.code,
                        detail="未定位到三公经费表格数值",
                        unresolved_reasons=["未定位到三公经费表格数值"],
                    )

        # 预算路径也优先消费同一批财政事实。事实已存在但被识别风险阻断时
        # 不能回退到旧表格解析值，避免风险值被旧路径“洗成”确定结果。
        fact_ids_by_key: Dict[str, str] = {}
        fact_evidence_ids_by_key: Dict[str, List[str]] = {}
        fact_blocked: List[str] = []
        fact_blocked_by_key: Dict[str, str] = {}
        if fact_ctx is not None and _infer_report_kind(doc) == "budget" and empty_proof is None:
            from src.engine.fact_context import resolve_operand

            fact_subjects = {
                "total": ("合计", "总计"),
                "abroad": ("因公出国",),
                "car_total": ("公务用车购置及运行",),
                "car_buy": ("公务用车购置费",),
                "car_run": ("公务用车运行费",),
                "reception": ("公务接待费",),
            }
            for key, tokens in fact_subjects.items():
                resolution = resolve_operand(
                    fact_ctx,
                    "budget",
                    table_code="FIN_07_three_public",
                    subject_tokens=tokens,
                    report_year=getattr(fact_ctx, "fiscal_year", None),
                    budget_stages=("年初预算", "预算"),
                )
                if resolution.status == "blocked":
                    reason = f"三公{key}事实不可作操作数：{resolution.reason}"
                    fact_blocked.append(reason)
                    fact_blocked_by_key[key] = reason
                    # Do not let the older parsed value replace a risk-blocked fact.
                    table_values[key] = None
                elif resolution.status == "ok" and resolution.value is not None:
                    table_values[key] = float(resolution.value)
                    if resolution.fact is not None:
                        fact_ids_by_key[key] = resolution.fact.fact_uid
                        fact_evidence_ids_by_key[key] = list(resolution.fact.evidence_ids or [])
        issues: List[Issue] = []
        unresolved_reasons: List[str] = []
        incomplete_relations: List[str] = []
        unresolved_reasons.extend(fact_blocked)
        # 原文明示零的分项，表格侧同样按 0 参与勾稽；仅当确实定位到三公表
        # （或事实层已给出合计）时生效，表整体缺失仍保持取数不足。
        if zero_fields and (table_page or table_values.get("total") is not None):
            for key in zero_fields:
                if key in table_values and table_values.get(key) is None:
                    table_values[key] = 0.0
        # 同表算术推导缺失分项（小计=购置+运行；合计=出国+小计+接待）。
        from .three_public_zero import derived_components
        for source in (table_values, narrative):
            for key, value in derived_components(source).items():
                if source.get(key) is None:
                    source[key] = float(value)
        # 若预算表只列购置与运行两项，则按同表同单位合成法定公务用车小计；
        # 明示的小计始终优先，且购置/运行仍单独核验。
        car_total_from_components = False
        if table_values.get("car_total") is None and all(
            table_values.get(key) is not None for key in ("car_buy", "car_run")
        ):
            table_values["car_total"] = float(table_values["car_buy"]) + float(table_values["car_run"])
            car_total_from_components = True
        if narrative.get("car_total") is None and all(
            narrative.get(key) is not None for key in ("car_buy", "car_run")
        ):
            narrative["car_total"] = float(narrative["car_buy"]) + float(narrative["car_run"])
        for key in check_keys:
            nar = narrative.get(key)
            tab = table_values.get(key)
            if nar is None or tab is None:
                missing_reason = f"{labels[key]}分项说明或表格数值缺失"
                unresolved_reasons.append(missing_reason)
                if key in {"total", "abroad", "reception", "car_total"} or key in fact_blocked_by_key:
                    incomplete_relations.append(fact_blocked_by_key.get(key) or missing_reason)
                _append_relation_receipt(
                    doc,
                    self.code,
                    f"san_gong:{key}:narrative_vs_table",
                    formula=f"narrative.{key} == table.{key} (万元)",
                    status="insufficient_data",
                    incomplete_reason=(
                        fact_blocked_by_key.get(key)
                        or f"{labels[key]}分项说明或表格数值未披露，无可比对操作数"
                    ),
                    operand_fact_ids=[fact_ids_by_key[key]] if key in fact_ids_by_key else [],
                    tolerance=_portable_amount_tolerance(),
                )
                continue
            if _close(nar, tab):
                _append_relation_receipt(
                    doc,
                    self.code,
                    f"san_gong:{key}:narrative_vs_table",
                    formula=f"narrative.{key} == table.{key} (万元)",
                    status="pass",
                    operand_fact_ids=[fact_ids_by_key[key]] if key in fact_ids_by_key else [],
                    tolerance=_portable_amount_tolerance(),
                )
                continue
            label = labels[key]
            severity = "error" if key == "car_run" else "warn"
            message = (
                f"三公表与说明不一致：{label}说明={nar:.2f}万元，表内={tab:.2f}万元"
            )
            if key == "car_run":
                message += "；建议：请统一“公务用车运行费”在表格与情况说明中的金额口径"
            issues.append(
                self._issue(
                    message,
                    {"page": table_page or 1},
                    severity,
                    evidence_text=f"narrative={nar}, table={tab}, field={label}",
                    check_relation_id=f"{self.code}:san_gong:{key}:narrative_vs_table",
                    fact_ids=[fact_ids_by_key[key]] if key in fact_ids_by_key else [],
                    evidence_ids=fact_evidence_ids_by_key.get(key, []),
                )
            )
            _append_relation_receipt(
                doc,
                self.code,
                f"san_gong:{key}:narrative_vs_table",
                formula=f"narrative.{key} == table.{key} (万元)",
                status="fail",
                operand_fact_ids=[fact_ids_by_key[key]] if key in fact_ids_by_key else [],
                tolerance=_portable_amount_tolerance(),
            )

        for side, values in (("narrative", narrative), ("table", table_values)):
            relation_id = f"{self.code}:san_gong:{side}_car_total_balance"
            subtotal, purchase, operation = (
                values.get("car_total"), values.get("car_buy"), values.get("car_run")
            )
            operand_ids: List[str] = []
            evidence_ids: List[str] = []
            if side == "table":
                component_keys = (
                    ("car_buy", "car_run")
                    if car_total_from_components else ("car_total", "car_buy", "car_run")
                )
                for key in component_keys:
                    if fact_ids_by_key.get(key):
                        operand_ids.append(fact_ids_by_key[key])
                        evidence_ids.extend(fact_evidence_ids_by_key.get(key, []))
            if subtotal is None or purchase is None or operation is None:
                reason = f"{side}缺少公车小计、购置费或运行费操作数"
                blocked_reasons = [
                    fact_blocked_by_key[key]
                    for key in ("car_total", "car_buy", "car_run")
                    if side == "table" and fact_blocked_by_key.get(key)
                ]
                blocked = bool(blocked_reasons)
                _append_relation_receipt(
                    doc, self.code, f"san_gong:{side}_car_total_balance",
                    formula="car_total == car_buy + car_run (万元)",
                    status="insufficient_data" if blocked else "not_applicable",
                    incomplete_reason=("；".join(blocked_reasons) or reason) if blocked else "未同时披露公车小计、购置费和运行费",
                    operand_fact_ids=operand_ids,
                    tolerance=_portable_amount_tolerance(),
                )
                if blocked:
                    incomplete_relations.append("；".join(blocked_reasons))
                continue
            balanced = _close(subtotal, purchase + operation, terms=2)
            if not balanced:
                issues.append(
                    self._issue(
                        f"三公{('文字说明' if side == 'narrative' else '预算表')}内部勾稽不一致：公车小计≠购置费+运行费",
                        {"page": table_page or 1},
                        "warn",
                        evidence_text=(
                            f"car_total={subtotal}, car_buy={purchase}, car_run={operation}"
                        ),
                        check_relation_id=relation_id,
                        fact_ids=operand_ids,
                        evidence_ids=list(dict.fromkeys(evidence_ids)),
                    )
                )
            _append_relation_receipt(
                doc, self.code, f"san_gong:{side}_car_total_balance",
                formula="car_total == car_buy + car_run (万元)",
                status="pass" if balanced else "fail",
                operand_fact_ids=operand_ids,
                tolerance=_portable_amount_tolerance(),
            )

        if is_budget:
            required_sum_keys = ("abroad", "car_total", "reception")
            for side, values, relation_suffix in (
                ("文字说明", narrative, "narrative_total_balance"),
                ("预算表", table_values, "table_total_balance"),
            ):
                relation_id = f"{self.code}:san_gong:{relation_suffix}"
                operands = ["total", *required_sum_keys]
                missing = [key for key in operands if values.get(key) is None]
                fact_operands: List[str] = []
                sum_evidence_ids: List[str] = []
                operand_sources: Dict[str, str] = {}
                all_operands_fact_backed = side == "预算表"
                if side == "预算表":
                    for key in operands:
                        if key == "car_total" and car_total_from_components and not fact_ids_by_key.get(key):
                            component_keys = ("car_buy", "car_run")
                        else:
                            component_keys = (key,)
                        role_fact_ids = [
                            fact_ids_by_key[item]
                            for item in component_keys
                            if fact_ids_by_key.get(item)
                        ]
                        role_is_fact_backed = len(role_fact_ids) == len(component_keys)
                        if role_is_fact_backed:
                            operand_sources[key] = "fiscal_fact:" + "+".join(role_fact_ids)
                        else:
                            operand_sources[key] = "legacy_table"
                            all_operands_fact_backed = False
                        fact_operands.extend(
                            role_fact_ids
                        )
                        for item in component_keys:
                            sum_evidence_ids.extend(fact_evidence_ids_by_key.get(item, []))
                else:
                    all_operands_fact_backed = False
                    operand_sources = {key: "narrative_text" for key in operands}
                relation_provenance = {
                    "required_operand_roles": operands,
                    "operand_sources": operand_sources,
                    "evaluation_basis": "fiscal_fact" if all_operands_fact_backed else "legacy_document",
                    "fact_migration_status": "complete" if all_operands_fact_backed else "pending",
                }
                if missing:
                    reason = f"{side}缺少三公合计或法定分项：{'、'.join(labels[key] for key in missing)}"
                    _append_relation_receipt(
                        doc,
                        self.code,
                        f"san_gong:{relation_suffix}",
                        formula="total == abroad + car_total + reception (万元)",
                        status="insufficient_data",
                        incomplete_reason=reason,
                        operand_fact_ids=fact_operands,
                        tolerance=_portable_amount_tolerance(),
                        **relation_provenance,
                    )
                    incomplete_relations.append(reason)
                    continue
                components = sum(float(values[key]) for key in required_sum_keys)
                total = float(values["total"])
                if _close(total, components, terms=len(required_sum_keys)):
                    _append_relation_receipt(
                        doc,
                        self.code,
                        f"san_gong:{relation_suffix}",
                        formula="total == abroad + car_total + reception (万元)",
                        status="pass",
                        operand_fact_ids=fact_operands,
                        tolerance=_portable_amount_tolerance(),
                        **relation_provenance,
                    )
                    continue
                issues.append(
                    self._issue(
                        f"三公经费{side}内部勾稽不一致：合计={total:.2f}万元，法定分项之和={components:.2f}万元",
                        {"page": table_page or 1},
                        "warn",
                        evidence_text=f"total={total}; abroad={values['abroad']}; car_total={values['car_total']}; reception={values['reception']}",
                        check_relation_id=relation_id,
                        fact_ids=fact_operands,
                        evidence_ids=sum_evidence_ids,
                    )
                )
                _append_relation_receipt(
                    doc,
                    self.code,
                    f"san_gong:{relation_suffix}",
                    formula="total == abroad + car_total + reception (万元)",
                    status="fail",
                    operand_fact_ids=fact_operands,
                    tolerance=_portable_amount_tolerance(),
                    **relation_provenance,
                )

        # 三项法定分项（出国、公车、接待）都必须有双方操作数；金额差异可保留，
        # 同时将缺字段关系留在未完成集合中。
        required_keys = ("total", "abroad", "car_total", "reception")
        missing_required = [
            labels[key]
            for key in required_keys
            if narrative.get(key) is None or table_values.get(key) is None
        ]
        if missing_required or incomplete_relations:
            incomplete_detail = incomplete_relations or missing_required
            raise RuleDeferred(
                self.code,
                detail=f"三公必需分项关系未完成: {', '.join(incomplete_detail)}",
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons or [f"{key}说明或表格数值缺失" for key in missing_required],
            )

        return issues


_SOFT_LINE_ENDINGS = "。；：！？!?:;"


def _merge_soft_wrapped_lines(page_text: str) -> List[str]:
    """委托共享实现（src/utils/narration.py），保留旧名兼容既有调用。"""
    return _merge_soft_wrapped_lines_shared(page_text)


class CMM002_TextAnomalyRule(Rule):
    code, severity = "CMM-002", "warn"
    desc = "\u91cd\u590d\u8bcd/\u6807\u70b9\u5f02\u5e38\u68c0\u67e5\uff08\u9884/\u51b3\u7b97\u901a\u7528\uff09"

    def apply(self, doc: Document) -> List[Issue]:
        # \u6e05\u5355 D-02/D-03/D-04\uff082026-10-22 \u5168\u7cfb\u7edf\u9ed8\u8ba4\uff09\uff1a\u8bcd\u7ec4/\u5355\u5b57\u91cd\u590d\u3001\u6807\u70b9\u8fde\u7528\u3001
        # \u82f1\u6587\u53e5\u70b9\u3001\u6587\u53f7\u683c\u5f0f\u4e0e\u62ec\u53f7\u914d\u5bf9\u3002\u539f\u6709\u201c\u9884\u7b97\u9884\u7b97/\u51b3\u7b97\u51b3\u7b97/\u8d22\u653f\u62e8\u6b3e\u8d22\u653f\u62e8\u6b3e\u201d
        # \u4e09\u4e2a\u56fa\u5b9a\u8bcd\u5df2\u88ab\u901a\u7528\u91cd\u590d\u68c0\u6d4b\u8986\u76d6\u3002
        from .checklist_text_rules import checklist_text_anomaly_issues

        issues: List[Issue] = checklist_text_anomaly_issues(self, doc)
        duplicate_patterns: Sequence[Tuple[str, str]] = ()
        punctuation_pattern = re.compile(r"[\u4e00-\u9fff],\s*[0-9]")
        abnormal_punctuation_patterns: Sequence[Tuple[re.Pattern[str], str]] = (
            (re.compile(r"\u3002{2,}"), "\u7591\u4f3c\u8fde\u7eed\u53e5\u53f7"),
            (re.compile(r"[\uff1b;]\s*\u3002"), "\u7591\u4f3c\u6b8b\u7f3a\u53e5\u6216\u591a\u4f59\u6807\u70b9"),
        )

        for page_idx, page_text in enumerate(_page_texts(doc), start=1):
            seen: set[Tuple[int, int]] = set()
            for pattern, message in duplicate_patterns:
                for match in re.finditer(pattern, page_text):
                    span = (match.start(), match.end())
                    if span in seen:
                        continue
                    seen.add(span)
                    snippet = page_text[max(0, match.start() - 16): match.end() + 24].replace("\n", " ")
                    issues.append(
                        self._issue(
                            message,
                            {"page": page_idx, "pos": match.start()},
                            "warn",
                            evidence_text=snippet,
                        )
                    )

            for match in punctuation_pattern.finditer(page_text):
                # A standalone final line is commonly the printed page number.
                # Do not reinterpret that footer as an amount after a soft wrap;
                # an actual wrapped amount with its unit still passes this guard.
                if "\n" in match.group(0) and re.fullmatch(r"[0-9]*\s*", page_text[match.end():]):
                    continue
                span = (match.start(), match.end())
                if span in seen:
                    continue
                seen.add(span)
                snippet = page_text[max(0, match.start() - 16): match.end() + 24].replace("\n", " ")
                issues.append(
                    self._issue(
                        "\u4e2d\u6587\u8bed\u5883\u4e0b\u7591\u4f3c\u4f7f\u7528\u4e86\u82f1\u6587\u9017\u53f7\u8fde\u63a5\u91d1\u989d",
                        {"page": page_idx, "pos": match.start()},
                        "info",
                        evidence_text=snippet,
                    )
                )

            for pattern, message in abnormal_punctuation_patterns:
                for match in pattern.finditer(page_text):
                    span = (match.start(), match.end())
                    if span in seen:
                        continue
                    seen.add(span)
                    snippet = page_text[max(0, match.start() - 16): match.end() + 24].replace("\n", " ")
                    issues.append(
                        self._issue(
                            message,
                            {"page": page_idx, "pos": match.start()},
                            "warn",
                            evidence_text=snippet,
                        )
                    )

        # 引号配对按"全篇逻辑段落"检查（先合并软换行，且段落允许跨页）：
        # 同段右引号多于左引号才算未闭合。
        # - 逐行检查会把同段跨行的配对引号误判成异常（样张 4 条误报根因，HANDOFF §3.3B）；
        # - 按页检查会把"段首在上页页尾、段尾在下页页首"的跨页配对误判成异常
        #   （石泉路样张 3 条误报根因：p29 末"…一般行政管理事"与 p30 首"务（项）"…"）。
        page_texts_all = _page_texts(doc)
        page_spans: List[Tuple[int, int, int]] = []
        parts: List[str] = []
        offset = 0
        for page_idx, page_text in enumerate(page_texts_all, start=1):
            parts.append(page_text)
            page_spans.append((offset, offset + len(page_text), page_idx))
            offset += len(page_text) + 1  # +1 为页间连接符
        full_text = "\n".join(parts)

        def _page_at(pos: int) -> int:
            for start, end, pageno in page_spans:
                if start <= pos < end:
                    return pageno
            return len(page_texts_all)

        for paragraph in _merge_soft_wrapped_lines(full_text):
            has_double_imbalance = paragraph.count("\u201d") > paragraph.count("\u201c")
            has_single_imbalance = paragraph.count("\u2019") > paragraph.count("\u2018")
            if not (has_double_imbalance or has_single_imbalance):
                continue
            pos = full_text.find(paragraph[:20])
            issues.append(
                self._issue(
                    "\u7591\u4f3c\u591a\u4f59\u53f3\u5f15\u53f7",
                    {"page": _page_at(max(pos, 0))},
                    "warn",
                    evidence_text=paragraph[:200],
                )
            )

        return issues


def _count_toc_table_items(page_texts: Sequence[str]) -> int:
    table_line_pattern = re.compile(
        r"^(?:\s*\d+[\.、．]|\s*20\d{2}).*(?:\u603b\u8868|\u9884\u7b97\u8868|\u51b3\u7b97\u8868|\u7ecf\u8d39.*\u8868)"
    )
    items: set[str] = set()

    for page_text in page_texts[:4]:
        if "\u76ee\u5f55" not in page_text:
            continue
        for line in page_text.splitlines():
            text = line.strip()
            if not text or "\u8868" not in text:
                continue
            if not table_line_pattern.search(text):
                continue
            items.add(re.sub(r"\s+", "", text))
    return len(items)


class CMM003_TocCountConsistency(Rule):
    code, severity = "CMM-003", "warn"
    desc = "\u76ee\u5f55\u8868\u683c\u6570\u91cf\u4e0e\u6b63\u6587\u5b9a\u4f4d\u8868\u683c\u6570\u91cf\u4e00\u81f4\u6027"

    def apply(self, doc: Document) -> List[Issue]:
        texts = _page_texts(doc)
        toc_count = _count_toc_table_items(texts)
        if toc_count < 8:
            return []

        report_kind = _infer_report_kind(doc)
        if getattr(doc, "report_kind", None) == "unknown" and report_kind == "unknown":
            raise RuleDeferred(self.code, detail="文种待确认，暂无法选择正文表目录的核对口径")
        if report_kind == "budget":
            anchors = find_budget_anchors(doc)
        else:
            anchors = find_table_anchors(doc)

        detected_count = sum(1 for pages in anchors.values() if pages)
        if detected_count == toc_count:
            return []

        return [
            self._issue(
                f"\u76ee\u5f55\u4e0e\u6b63\u6587\u8868\u6570\u7591\u4f3c\u4e0d\u4e00\u81f4\uff1a\u76ee\u5f55={toc_count}\uff0c\u5b9e\u9645\u5b9a\u4f4d={detected_count}",
                {"page": 1},
                "warn",
                evidence_text=f"toc_count={toc_count}, detected={detected_count}",
            )
        ]


_ROW_CODE_RE = re.compile(
    r"^\s*(\d{3})(?:\s+(\d{2}))?(?:\s+(\d{2}))?\s+.+?\s+([0-9][0-9,]*\.?[0-9]*)\b"
)


# 科目域判定（docs/SYSTEM_ISSUES_HANDOFF_2026-09-05.md §3.3A）：
# 收入分类（101-110）、一般公共预算功能分类（201-229）、经济分类（301-310）
# 属于互不可比的科目体系；经济分类编码只应出现在经济分类性质的表中。
def _code_domain(code: str) -> str:
    digits = re.sub(r"\D", "", str(code or ""))
    if len(digits) < 3:
        return "other"
    prefix = int(digits[:3])
    if 101 <= prefix <= 110:
        return "revenue"
    if 201 <= prefix <= 229:
        return "functional"
    if 301 <= prefix <= 310:
        return "economic"
    return "other"


def _dominant_code_domain(codes) -> Optional[str]:
    """取一组编码的主科目域；域混杂或无法判定时返回 None。"""
    domains = {_code_domain(code) for code in codes}
    domains.discard("other")
    if len(domains) != 1:
        return None
    return domains.pop()


def _extract_code_amount_pairs(page_texts: Sequence[str]) -> Tuple[Dict[str, float], Dict[str, float]]:
    income_titles = (
        "\u6536\u5165\u9884\u7b97\u603b\u8868",
        "\u6536\u5165\u51b3\u7b97\u8868",
    )
    expense_titles = (
        "\u652f\u51fa\u9884\u7b97\u603b\u8868",
        "\u652f\u51fa\u51b3\u7b97\u8868",
    )
    stop_titles = (
        "\u8d22\u653f\u62e8\u6b3e\u6536\u652f",
        "\u4e00\u822c\u516c\u5171\u9884\u7b97",
        "\u4e00\u822c\u516c\u5171\u51b3\u7b97",
    )

    mode: Optional[str] = None
    income: Dict[str, float] = {}
    expense: Dict[str, float] = {}

    for page_text in page_texts:
        if any(title in page_text for title in income_titles):
            mode = "income"
        elif any(title in page_text for title in expense_titles):
            mode = "expense"
        elif mode and any(title in page_text for title in stop_titles):
            mode = None

        if not mode:
            continue

        for line in page_text.splitlines():
            match = _ROW_CODE_RE.match(line.strip())
            if not match:
                continue
            c1, c2, c3, amount_text = match.groups()
            amount = _to_float(amount_text)
            if amount is None:
                continue
            code = c1 + (c2 or "") + (c3 or "")
            if mode == "income":
                income.setdefault(code, amount)
            else:
                expense.setdefault(code, amount)

    return income, expense


class CMM004_CodeMirrorConsistency(Rule):
    code, severity = "CMM-004", "warn"
    desc = "\u6536\u5165/\u652f\u51fa\u603b\u8868\u7c7b\u6b3e\u9879\u7f16\u7801\u4e0e\u91d1\u989d\u955c\u50cf\u4e00\u81f4\u6027"

    def apply(self, doc: Document) -> List[Issue]:
        kind = _infer_report_kind(doc)
        if getattr(doc, "report_kind", None) == "unknown" and kind == "unknown":
            raise RuleDeferred(self.code, detail="文种待确认，暂无法确定收支同科目是否需要镜像比对")
        if kind == "final":
            # 2026-11-19 决议：决算同科目收入与支出可因结转结余合理不等。
            # 跨 9 份真实材料实证：9/9 均存在科目级收支不同（约 46% 共同科目），
            # 逐科目提示属常态噪音，不再报出；真实数据错位（如明细行左错一列）
            # 由明细错列检测与表内勾稽规则负责判定。
            raise RuleNotApplicable(
                self.code,
                "决算同科目收入\u2260支出属正常结转结余运动，按 2026-11-19 决议不再逐科目提示；"
                "真实数据错位由明细错列/表内勾稽规则判定",
            )
        income, expense = _extract_code_amount_pairs(_page_texts(doc))
        if len(income) < 2 or len(expense) < 2:
            raise RuleDeferred(
                self.code,
                detail="收入或支出明细条目不足2条，无法执行镜像比对",
                unresolved_reasons=["收入或支出明细条目不足"],
            )

        # 科目域隔离（P0 止血）：只有两侧主科目域一致时才可镜像比较。
        # 收入分类、功能分类、经济分类互不可比——经济分类编码（301-310）
        # 只出现在经济分类性质的《基本支出决算表》是正常且必然的，
        # 不能报"仅出现在支出表"（样张 33 条误报的根因）。
        income_domain = _dominant_code_domain(income)
        expense_domain = _dominant_code_domain(expense)
        if not income_domain or not expense_domain or income_domain != expense_domain:
            raise RuleNotApplicable(
                self.code,
                f"两侧科目域不同（income={income_domain}, expense={expense_domain}）"
                "或域混杂，收入/功能分类/经济分类之间不可比",
            )

        common = sorted(set(income).intersection(expense))
        if len(common) < 2:
            raise RuleDeferred(
                self.code,
                detail="收支公共科目条目不足2条，无法执行镜像比对",
                unresolved_reasons=["收支公共科目条目不足"],
            )

        diffs = [
            code for code in common if not _close(income[code], expense[code])
        ]
        only_income = sorted(set(income) - set(expense))
        only_expense = sorted(set(expense) - set(income))

        issues: List[Issue] = []
        anchors = find_table_anchors(doc)
        candidate_pages = []
        for table_name in ("\u6536\u5165\u51b3\u7b97\u8868", "\u652f\u51fa\u51b3\u7b97\u8868", "\u6536\u5165\u652f\u51fa\u603b\u8868"):
            candidate_pages.extend(anchors.get(table_name, []))
        # ZC-00（SYS-07）：定位不到总表页时保持缺页，不伪装成第 1 页
        base_location: Dict[str, Any] = {"table": "\u6536\u5165/\u652f\u51fa\u603b\u8868"}
        if candidate_pages:
            base_location["page"] = min(candidate_pages)

        for code in diffs:
            income_value = income[code]
            expense_value = expense[code]
            diff_value = abs(income_value - expense_value)
            location = {**base_location, "row": code}
            message = f"类款项编码 {code} 金额不一致"
            context = getattr(doc, "fact_context", None)
            if getattr(context, "fiscal_year", None) is not None:
                from .fact_context import resolve_operand
                from .native_three_public_ratios import operand_ref

                # 两侧必须是本年度同口径合计，金额和坐标都交给当前原格证据绑定。
                left, right = [resolve_operand(
                    context, "total_actual", table_code=table, subject_code=code,
                    report_year=context.fiscal_year, budget_stages=("年初预算",),
                    fund_scope="all_funds", period="本年",
                ) for table in ("FIN_02_income", "FIN_03_expenditure")]
                if (left.fact is not None and right.fact is not None
                        and left.value is not None and right.value is not None):
                    difference = abs(left.value - right.value)
                    if not amount_difference_exceeds_policy(difference):
                        continue
                    _record_v33_consumption(doc, self.code, left.fact.table_code, left.fact)
                    _record_v33_consumption(doc, self.code, right.fact.table_code, right.fact)
                    location["operand_refs"] = [operand_ref(left.fact, "收入预算合计"),
                                                operand_ref(right.fact, "支出预算合计")]
                    location["fact_context_version_token"] = context.version_token
                    message += f"：收入预算 {left.value:.2f} 万元，支出预算 {right.value:.2f} 万元，差额 {difference:.2f} 万元。"
            issues.append(
                self._issue(
                    message,
                    location,
                    "warn",
                    evidence_text=(
                        f"code={code}; income={income_value}; expense={expense_value}; diff={diff_value}"
                    ),
                )
            )

        for code in only_income:
            issues.append(
                self._issue(
                    f"\u7c7b\u6b3e\u9879\u7f16\u7801 {code} \u4ec5\u51fa\u73b0\u5728\u6536\u5165\u8868",
                    {**base_location, "row": code},
                    "warn",
                    evidence_text=f"income_only={code}",
                )
            )

        for code in only_expense:
            issues.append(
                self._issue(
                    f"\u7c7b\u6b3e\u9879\u7f16\u7801 {code} \u4ec5\u51fa\u73b0\u5728\u652f\u51fa\u8868",
                    {**base_location, "row": code},
                    "warn",
                    evidence_text=f"expense_only={code}",
                )
            )

        return issues


_ZERO_INCREASE_PATTERN = re.compile(
    r"([一-龥]{0,24}?拨款支出预算)0(?:\.0+)?万元，比20\d{2}年预算增加([0-9][0-9,]*\.?[0-9]*)万元"
)
#: 方向矛盾词（清单 B-09 / D-07 / D-08）：“增加持平”“增加减少”“减增加”。
_ABNORMAL_DELTA_WORDING_PATTERN = re.compile(
    r"(?:增加|减少)持平|增加减少|减少增加|增长下降|下降增长|(?<![增])减增加|(?<![增])增减少"
)
_BUDGET_FINAL_DIRECTION_RE = re.compile(
    r"(?:^|[。；;\n])(?P<segment>[^。；;\n]{0,80}?"
    r"年初预算(?:数)?(?:为|是)?\s*(?P<budget>[0-9][0-9,]*(?:\.[0-9]+)?)\s*万元"
    r"[^。；;\n]{0,120}?"
    r"(?:支出)?决算(?:数)?(?:为|是)?\s*(?P<final>[0-9][0-9,]*(?:\.[0-9]+)?)\s*万元"
    r"[^。；;\n]{0,120}?"
    r"(?P<word>持平|一致|等于|增加|增长|高于|超出|超过|减少|下降|低于|少于)[^。；;\n]{0,40})",
    re.S,
)
_UP_WORDS = {"增加", "增长", "高于", "超出", "超过"}
_DOWN_WORDS = {"减少", "下降", "低于", "少于"}
_FLAT_WORDS = {"持平", "一致", "等于"}


def _direction_from_word(word: str) -> Optional[str]:
    if word in _UP_WORDS:
        return "up"
    if word in _DOWN_WORDS:
        return "down"
    if word in _FLAT_WORDS:
        return "flat"
    return None


def _expected_budget_final_direction(budget: float, final: float) -> str:
    if _close(final, budget):
        return "flat"
    return "up" if final > budget else "down"


def _direction_label(direction: str) -> str:
    return {"flat": "持平", "up": "增加", "down": "减少"}.get(direction, direction)


def _budget_final_direction_issues(rule: Rule, page_idx: int, page_text: str) -> List[Issue]:
    issues: List[Issue] = []
    for match in _BUDGET_FINAL_DIRECTION_RE.finditer(page_text or ""):
        budget = _to_float(match.group("budget"))
        final = _to_float(match.group("final"))
        actual_direction = _direction_from_word(match.group("word"))
        if budget is None or final is None or actual_direction is None:
            continue
        expected_direction = _expected_budget_final_direction(budget, final)
        if actual_direction == expected_direction:
            continue
        segment = match.group("segment").strip()
        issues.append(
            rule._issue(
                (
                    "预算数与决算数文字方向不一致："
                    f"年初预算数={budget:.2f}万元，决算数={final:.2f}万元，"
                    f"按金额应表述为“{_direction_label(expected_direction)}”，"
                    f"当前写为“{match.group('word')}”。"
                ),
                {"page": page_idx, "pos": match.start(), "section": "支出决算具体情况"},
                "error",
                evidence_text=segment,
            )
        )
    return issues


_TEMPLATE_LEFTOVER_PATTERNS: Sequence[Tuple[re.Pattern[str], str]] = (
    (
        re.compile(r"(?:增加|减少)[（(](?:减少|增加)[)）]"),
        "\u7591\u4f3c\u6a21\u677f\u6b8b\u7559\uff1a\u589e\u51cf\u65b9\u5411\u672a\u786e\u5b9a",
    ),
    (
        re.compile(r"\u4e3b\u8981\u539f\u56e0\u662f[：:]?[\u3002\uff1b;!?？！]"),
        "\u7591\u4f3c\u6b8b\u7f3a\u53e5\uff1a\u201c\u4e3b\u8981\u539f\u56e0\u662f\u201d\u540e\u7f3a\u5c11\u539f\u56e0\u8bf4\u660e",
    ),
)


class CMM005_ComparativeNarrativeLogic(Rule):
    code, severity = "CMM-005", "warn"
    desc = "同比叙述逻辑异常检查（预/决算通用）"

    def _template_issues(self, page_idx, page_text):
        """纯原文模板残留不涉及跨年度金额，也不依赖材料汇总口径。"""
        issues, seen_spans = [], set()
        flat_text = _compact_text(page_text)
        for pattern, message in _TEMPLATE_LEFTOVER_PATTERNS:
            for match in pattern.finditer(page_text):
                key = (match.start(), match.end(), message)
                if key in seen_spans:
                    continue
                seen_spans.add(key)
                issues.append(self._issue(message, {"page": page_idx, "pos": match.start()}, "warn",
                                          evidence_text=_sentence_around(page_text, match.start(), match.end())))
        for match in _ABNORMAL_DELTA_WORDING_PATTERN.finditer(flat_text):
            key = (match.start(), match.end(), "wording")
            if key in seen_spans:
                continue
            seen_spans.add(key)
            issues.append(self._issue(f"疑似模板残留：出现“{match.group(0)}”",
                                      {"page": page_idx, "pos": match.start()}, "warn",
                                      evidence_text=_snippet(flat_text, match.start(), match.end())))
        return issues, seen_spans

    def scope_independent_issues(self, doc):
        return [issue for page, text in enumerate(_page_texts(doc), 1)
                for issue in self._template_issues(page, text)[0]]

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        unresolved_reasons: List[str] = []

        for page_idx, page_text in enumerate(_page_texts(doc), start=1):
            flat_text = _compact_text(page_text)
            if not flat_text:
                continue

            template_issues, seen_spans = self._template_issues(page_idx, page_text)
            issues.extend(template_issues)

            for match in _ZERO_INCREASE_PATTERN.finditer(flat_text):
                amount = _to_float(match.group(2))
                if amount is None:
                    unresolved_reasons.append(f"第{page_idx}页零增长语句数值解析异常")
                    continue
                if amount == 0:
                    # “0万元，比上年增加0万元”是明确的零增长，不是待解析异常；
                    # 真正的“为0却增加正数”由下面的 amount > 0 分支报出。
                    continue
                if amount < 0:
                    unresolved_reasons.append(f"第{page_idx}页零增长语句数值解析异常")
                    continue
                span_key = (match.start(), match.end(), "zero_increase")
                if span_key in seen_spans:
                    continue
                seen_spans.add(span_key)
                item_name = match.group(1)
                issues.append(
                    self._issue(
                        f"同比口径矛盾：{item_name}为0万元，却写“比上年增加{amount:.2f}万元”",
                        {"page": page_idx, "pos": match.start()},
                        "error",
                        evidence_text=_snippet(flat_text, match.start(), match.end()),
                    )
                )

            issues.extend(_budget_final_direction_issues(self, page_idx, page_text))

        if unresolved_reasons:
            raise RuleDeferred(
                self.code,
                detail=f"部分同比表述数值未能解析: {', '.join(unresolved_reasons[:5])}",
                partial_issues=issues,
                unresolved_reasons=unresolved_reasons,
            )

        return issues


_BUDGET_DELTA_PATTERN_TEMPLATE = re.compile(
    r"(?P<subject>收入|支出)预算(?P<total>[0-9][0-9,]*\.?[0-9]*)万元(?P<bridge>[^。；]{0,120}?)比(?P<base_year>20\d{2})年预算(?P<dir>增加|减少)(?P<amount>[0-9][0-9,]*\.?[0-9]*)万元"
)
_INCOME_EXPENSE_SUMMARY_PATTERN = re.compile(r"财政拨款收入支出(?P<dir>增加|减少)")

#: “收入预算6573万元，其中：财政拨款收入1073万元，比...”里，同比数
#: 实际绑定的是“其中”的分项。只有能确认两侧是同一资金范围时才允许
#: 跨过分项；否则仍然留待人工复核。
_CMM006_BRIDGE_COMPONENT_RE = re.compile(
    r"(?P<name>[\u4e00-\u9fff]{2,30}?(?:收入|支出))(?:预算)?\s*"
    r"(?P<amount>[0-9][0-9,]*\.?[0-9]*)\s*万元\s*[，,；;。]?\s*$"
)
_CMM006_FUNDING_SCOPES = ("一般公共预算", "政府性基金", "国有资本经营", "财政拨款")


def _bridge_component(bridge: str) -> Optional[Dict[str, Any]]:
    if not bridge:
        return None
    match = _CMM006_BRIDGE_COMPONENT_RE.search(str(bridge).strip())
    if not match:
        return None
    amount = _to_float(match.group("amount"))
    if amount is None:
        return None
    name = match.group("name")
    scope = next((item for item in _CMM006_FUNDING_SCOPES if item in name), None)
    if not scope:
        return None
    return {"name": name, "amount": amount, "scope": scope}


def _bridge_scope_kind(entry: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    bridge = str(entry.get("bridge") or "")
    if not re.search(r"其中|分别|另有|\d.*(?:元|%)", bridge):
        return "no_bridge", None
    component = entry.get("bridge_component")
    if not component:
        return "unrecognized", None
    total = entry.get("total")
    if total is not None and abs(float(component["amount"]) - float(total)) <= 0.01:
        # 分项金额等于总额，说明本次表述就是该资金范围的全额；
        # 仍保留范围，避免另一侧同名范围被误判成“总体预算”。
        return "total", str(component["scope"])
    return "component", str(component["scope"])


def _extract_budget_delta(flat_text: str, subject: str) -> Optional[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    for match in _BUDGET_DELTA_PATTERN_TEMPLATE.finditer(flat_text):
        if match.group("subject") != subject:
            continue
        amount = _to_float(match.group("amount"))
        if amount is None:
            continue
        bridge = match.group("bridge")
        candidates.append({
            "direction": match.group("dir"),
            "amount": amount,
            "total": _to_float(match.group("total")),
            "start": match.start(),
            "end": match.end(),
            "base_year": int(match.group("base_year")),
            "bridge": bridge,
            "bridge_component": _bridge_component(bridge),
        })
    if not candidates:
        return None
    # “一般公共预算拨款支出预算…”里还会再匹配出一个“支出预算…”，
    # 它是同一句话的内层分项，不是第二个独立声明；只保留最外层候选。
    outer = [
        item for item in candidates
        if not any(
            other is not item
            and other["start"] <= item["start"]
            and item["end"] <= other["end"]
            and (other["start"] < item["start"] or item["end"] < other["end"])
            for other in candidates
        )
    ]
    if outer:
        candidates = outer
    first = candidates[0]
    scopes = {
        (item.get("bridge_component") or {}).get("scope")
        for item in candidates
    }
    same_core = (
        len({item["direction"] for item in candidates}) == 1
        and len({item["base_year"] for item in candidates}) == 1
        and all(abs(float(item["amount"]) - float(first["amount"])) <= 0.01 for item in candidates)
    )
    scope_ok = len(scopes) == 1
    if same_core and not scope_ok:
        first_scope = (first.get("bridge_component") or {}).get("scope")
        # 同一资金范围的细分说明：某个候选的总额正好等于另一候选“其中”分项
        # 的金额时，它是该分项的展开，不是第二个独立口径。
        scope_ok = all(
            (item.get("bridge_component") or {}).get("scope") == first_scope
            or any(
                other is not item
                and (other.get("bridge_component") or {}).get("scope") is not None
                and abs(
                    float((other.get("bridge_component") or {}).get("amount"))
                    - float(item["total"])
                ) <= 0.01
                for other in candidates
            )
            for item in candidates
        )
    consistent = same_core and scope_ok
    first["candidate_count"] = len(candidates)
    first["candidate_consistency"] = "consistent" if consistent else "ambiguous"
    return first


_CMM006_OWNER_RE = re.compile(r"[一-鿿]{1,40}?(?:人民政府|委员会|办事处|办公室|管理所|研究院|研究所|中心|学校|大学|医院|总队|支队|协会|局|厅|馆|站)")


def _budget_delta_context_guard(doc, text, income, expense, summary=None):
    """同页不代表同一主体或期间；无法证明可比时留待补核，不报告方向矛盾。"""
    from .native_narrative_checks import _Text, _metadata

    year, owner, _ = _metadata(doc, _Text.from_pages(_page_texts(doc)))
    if re.search(r"结转|结余|动用.*(?:基金|资金)|使用.*(?:基金|资金)", text):
        return "原文涉及结转结余或其他资金来源，收支增减方向可以不同，不能直接认定矛盾"
    income_bridge_kind, income_bridge_scope = _bridge_scope_kind(income)
    expense_bridge_kind, expense_bridge_scope = _bridge_scope_kind(expense)
    if (
        income_bridge_kind in ("component", "total")
        and expense_bridge_kind in ("component", "total")
        and income_bridge_scope
        and income_bridge_scope == expense_bridge_scope
    ):
        bridge_scope = income_bridge_scope
        bridge_ok = True
    elif income_bridge_kind in ("no_bridge", "total") and expense_bridge_kind in ("no_bridge", "total"):
        bridge_scope = None
        bridge_ok = True
    else:
        bridge_scope = None
        bridge_ok = False
    frames = []
    entries = [income, expense]
    if summary is not None:
        entries.append({"start": summary.start(), "end": summary.end(),
                        "base_year": income["base_year"], "candidate_count": 1})
    for entry in entries:
        is_summary = summary is not None and entry is entries[-1]
        # 紧接唯一且已证明同口径的收支声明时，汇总句可以承接该上下文；
        # 隔着其他句子/条目时，不能靠“同页”继承主体或期间。
        inherit_pair = (is_summary and len(frames) == 2 and frames[0] == frames[1]
                        and summary.start() >= max(income['end'], expense['end'])
                        and re.fullmatch(r'[。；，,：:]*', text[max(income['end'], expense['end']):summary.start()]) is not None)
        if entry["candidate_count"] != 1 and entry.get("candidate_consistency") != "consistent":
            return "同页存在多个收入或支出同比声明，无法唯一绑定；不按首个金额猜配"
        if re.search(r"其中|分别|另有|\d.*(?:元|%)", entry.get("bridge", "")):
            if not bridge_ok:
                return "本期金额与同比之间出现分项或其他金额，不能跨业务绑定"
        begin = max(text.rfind(mark, 0, entry["start"]) for mark in "。；！？") + 1
        prefix = text[begin:entry["start"]]
        named_owners = set(_CMM006_OWNER_RE.findall(prefix))
        if owner and owner in prefix:
            # 去掉已证实本主体后仍有机构名，不能把它当成同一主体。
            named_owners = set(_CMM006_OWNER_RE.findall(prefix.replace(owner, "")))
            if named_owners:
                return "同比声明包含其他或未确认主体，不能跨主体比较"
            named_owners = {owner}
        elif named_owners and owner:
            return "同比声明属于其他或未确认主体，不能跨主体比较"
        if len(named_owners) > 1:
            return "同比声明的主体不唯一，不能跨主体比较"
        current_owner = next(iter(named_owners), owner or (frames[0][0] if inherit_pair else "本材料未另行限定的总体"))
        years = {int(value) for value in re.findall(r"(?<!\d)(20\d{2})(?=年度|年)", prefix)}
        if len(years) > 1:
            return "同比本期年度存在多个候选，期间无法唯一绑定"
        current_year = next(iter(years), year or (frames[0][1] if inherit_pair else None))
        if current_year is None or entry["base_year"] != current_year - 1:
            return "同比本期年度或上年基期未能确认，不能跨期间比较"
        scope_text = prefix + (summary.group() if is_summary else "")
        if bridge_scope:
            scope = bridge_scope
        else:
            scopes = {scope for scope in ("一般公共预算", "政府性基金", "国有资本经营") if scope in scope_text}
            if len(scopes) > 1:
                return "同比声明包含多个资金范围，不能跨资金范围比较"
            scope = next(iter(scopes), "财政拨款" if "财政拨款" in scope_text else "未另行限定的总体预算")
        frames.append((current_owner, current_year, entry["base_year"], scope))
    if len(set(frames)) != 1:
        return "收入、支出或汇总声明的主体、年度、基期或资金范围不同，无法确认同口径比较"
    return None


class CMM006_IncomeExpenseTrendConsistency(Rule):
    code, severity = "CMM-006", "warn"
    desc = "收入/支出同比方向一致性检查（预/决算通用）"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        unresolved: List[str] = []

        for page_idx, page_text in enumerate(_page_texts(doc), start=1):
            flat_text = _compact_text(page_text)
            if not flat_text:
                continue

            income_delta = _extract_budget_delta(flat_text, "收入")
            expense_delta = _extract_budget_delta(flat_text, "支出")
            summary_matches = list(_INCOME_EXPENSE_SUMMARY_PATTERN.finditer(flat_text))
            summary_match = summary_matches[0] if summary_matches else None

            if income_delta and expense_delta:
                reason = _budget_delta_context_guard(doc, flat_text, income_delta, expense_delta)
                if reason:
                    unresolved.append(f"第{page_idx}页：{reason}")
                    continue

            if income_delta and expense_delta and income_delta["direction"] != expense_delta["direction"]:
                start = min(int(income_delta["start"]), int(expense_delta["start"]))
                end = max(int(income_delta["end"]), int(expense_delta["end"]))
                mismatch_sentence = _sentence_around(flat_text, start, end)
                severity = (
                    "error"
                    if _close(float(income_delta["amount"]), float(expense_delta["amount"]))
                    else "warn"
                )
                message = (
                    "收入/支出同比方向矛盾：同页同时出现“收入增加/减少”与“支出减少/增加”的相反方向描述。"
                )
                if mismatch_sentence:
                    message += f" 命中原文：{mismatch_sentence}"
                issues.append(
                    self._issue(
                        message,
                        {"page": page_idx, "pos": start},
                        severity,
                        evidence_text=mismatch_sentence or _snippet(flat_text, start, end),
                    )
                )

            if summary_match and income_delta and expense_delta:
                if len(summary_matches) > 1:
                    unresolved.append(f"第{page_idx}页汇总说明：存在多个收支方向汇总声明，不能按首个声明认定检查完成")
                    continue
                reason = _budget_delta_context_guard(doc, flat_text, income_delta, expense_delta, summary_match)
                if reason:
                    unresolved.append(f"第{page_idx}页汇总说明：{reason}")
                    continue
                summary_direction = summary_match.group("dir")
                if (
                    summary_direction != str(income_delta["direction"])
                    or summary_direction != str(expense_delta["direction"])
                ):
                    summary_sentence = _sentence_around(
                        flat_text, summary_match.start(), summary_match.end()
                    )
                    message = (
                        f"口径描述矛盾：文中写“财政拨款收入支出{summary_direction}”，但收入/支出同比方向不一致。"
                    )
                    if summary_sentence:
                        message += f" 这段文字出现了错误：{summary_sentence}"
                    issues.append(
                        self._issue(
                            message,
                            {"page": page_idx, "pos": summary_match.start()},
                            "warn",
                            evidence_text=summary_sentence
                            or _snippet(flat_text, summary_match.start(), summary_match.end()),
                        )
                    )

        if unresolved:
            raise RuleDeferred(self.code, "；".join(dict.fromkeys(unresolved)), partial_issues=issues,
                               unresolved_reasons=list(dict.fromkeys(unresolved)), reason_codes=["comparison_identity_unresolved"])
        return issues


# ============================================================================
# WP4-D：同比基期/本期/增减额与增长百分比的确定性复算（CMM-007，预/决算通用）
#
# 真值（2026-09-17 独立验收真实反例，当时均未报告）：
# - 宜川 P36：公务接待费本期 0.3 万元、比上年增加 0.3 万元，却写「增长100%」
#   ——复算基期 0.3−0.3=0，同比百分比不存在有限定义；
# - 文旅 P28：公务接待费本期 0.40 万元、增加 0.40 万元，「增长100%」——同理。
# 证据链与设计口径：docs/WP4D_ZERO_BASE_20260925.md。
#
# 边界（不重复造轮子）：CMM-005 管"当前为0却写增加"等模板/方向异常；
# V33-234 / BUD-111 管"显式基期+本期+百分比"复算（基期为 0 时跳过）——
# 零基数与"本期+增减额+百分比"复算此前无人覆盖。百分比容差复用
# ``rule_policy`` 的 portable 绝对容差（0.1 个百分点），金额侧 Decimal +
# 显示半步长包络（compute_dynamic_envelope），不自造容差。
# ============================================================================

_CMM007_OBLIGATION_ID = "OBL-TREND-ZERO-BASE"

# 指标本身也可能跨软换行，必须完整取名，不能只把“费”与别项的“费”绑定。
# 只容忍指标字符之间的空白，不跨越标点及数字所界定的语义单元。
_CMM007_INDICATOR = r"[一-龥（）“”](?:\s*[一-龥（）“”]){1,29}?"

#: 同比变化语义单元：指标 (口径后缀)? (比20XX年度)? 方向词(幅/了)? 金额 单位，
#: 同句读单元内再接 (增长|下降|提高|降低)X%。谓词与口径词字符间容忍 PDF
#: 软换行（宜川原文「支出决算增\n加 0.3 万元，增长 100%」）。句读（。；）
#: 不可跨越——三数必须同属一个语义单元，禁止跨句拼接。
_CMM007_UNIT_RE = re.compile(
    rf"(?P<ind>{_CMM007_INDICATOR})\s*"
    r"(?:支\s*出\s*决\s*算\s*数|支\s*出\s*决\s*算|决\s*算\s*数|决\s*算|支\s*出|预\s*算)?"
    r"(?:\s*比\s*(?P<base_year>20\d{2})\s*年(?:度)?)?"
    r"\s*(?P<verb>增\s*加|减\s*少|增\s*长|下\s*降)(?:幅|了)?\s*"
    r"(?P<delta>\d[\d,，.]*)\s*(?P<dunit>万\s*元|亿\s*元|元)"
    r"[^。；]{0,12}?"
    r"(?P<pverb>增\s*长|下\s*降|提\s*高|降\s*低)(?:幅|了)?\s*(?P<pct>\d[\d,，.]*)\s*%"
)

#: 同节本期金额披露：指标 (口径后缀)? (为|是)? 金额 单位。
_CMM007_CURRENT_RE = re.compile(
    rf"(?P<ind>{_CMM007_INDICATOR})\s*"
    r"(?:支\s*出\s*决\s*算\s*数|支\s*出\s*决\s*算|决\s*算\s*数|决\s*算|支\s*出|预\s*算)?"
    r"(?:\s*(?:为|是))?\s*"
    r"(?P<amt>\d[\d,，.]*)\s*(?P<aunit>万\s*元|亿\s*元|元)"
)

#: 显式基期披露：上年/上年度/20XX年度 的指标金额。
_CMM007_EXPLICIT_PRIOR_RE = re.compile(
    r"(?:上\s*年(?:度|同期)?|(?P<pyear>20\d{2})\s*年(?:度)?)\s*(?:的)?\s*"
    rf"(?P<ind>{_CMM007_INDICATOR})\s*"
    r"(?:支\s*出\s*决\s*算\s*数|支\s*出\s*决\s*算|决\s*算\s*数|决\s*算|支\s*出|预\s*算)?"
    r"(?:\s*(?:为|是))?\s*"
    r"(?P<amt>\d[\d,，.]*)\s*(?P<aunit>万\s*元|亿\s*元|元)"
)

#: 指标名归一：去时间/比较前缀（本年/比上年…）与口径后缀（支出决算/决算/
#: 支出/预算）——身份是业务项，口径（预算/决算）是绑定槽位自己的属性。
_CMM007_IND_PREFIX_RE = re.compile(
    r"^(?:比\s*)?(?:(?:上|本)\s*年(?:度|同期)?|年\s*度(?=(?:\s*[一-龥（）“”]){2}))+"
)
_CMM007_IND_SUFFIX_RE = re.compile(
    r"(?:支\s*出\s*决\s*算\s*数|支\s*出\s*决\s*算|决\s*算\s*数|决\s*算|支\s*出|预\s*算)$"
)

#: 上年/基期标记（本期披露候选的拒绝条件：上年口径的金额不是本期）
_CMM007_PRIOR_MARK_RE = re.compile(r"上\s*年(?:度|同期)?|以前年度|(20\d{2})\s*年(?:度)?")

_CMM007_UP_VERBS = ("增加", "增长", "提高")
_CMM007_DOWN_VERBS = ("减少", "下降", "降低")


def _cmm007_clean_amount(text: str) -> str:
    return re.sub(r"[,，\s]", "", text or "")


def _cmm007_safe_decimal(raw: Any) -> Optional[Decimal]:
    cleaned = _cmm007_clean_amount(str(raw or ""))
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return value if value.is_finite() else None


def _cmm007_scale(cleaned: str) -> int:
    return len(cleaned.split(".", 1)[1]) if "." in cleaned else 0


#: 复算基期三态：显示精度决定能否把“差一点”当成数学上的零。
_CMM007_BASE_EXACT_ZERO = "exact_zero"
_CMM007_BASE_NONZERO = "nonzero"
_CMM007_BASE_INDETERMINATE = "indeterminate"


def _cmm007_base_state(derived_prior: Decimal, display_envelope: Decimal) -> str:
    """把“复算基期是否为零”分成精确零 / 确定非零 / 显示精度不足三态。

    真实反例（2026-11-04 复审，第 5 份）：本期 0 万元、减少 0.08 万元、
    下降 100%，复算基期 0.08 万元。当期显示的 ``0`` 是 0 位小数，半步长
    0.5，旧口径 ``|基期| <= 包络`` 把 0.08 判成“零基数”，与同一 finding
    的 location.derived_prior=0.08 自相矛盾。

    合同反例：本期 1.08、增加 1（整数显示）、基期 0.08、增长 1250%；
    只把包络换成增减额精度（0.5）同样会把 0.08 判成零。

    因此：**容差内不等于数学上的零**。只有精确等于 0 才是零基数；
    超出显示包络是确定非零；落在包络内但非零是精度不足——既不能报
    “零基数”，也不能当作已核实。
    """
    if derived_prior == 0:
        return _CMM007_BASE_EXACT_ZERO
    if abs(derived_prior) > display_envelope:
        return _CMM007_BASE_NONZERO
    return _CMM007_BASE_INDETERMINATE


def _cmm007_canon(name: str) -> str:
    """指标身份归一：去前缀/后缀后必须仍有业务项名，否则为空（拒绝绑定）。"""
    text = _CMM007_IND_PREFIX_RE.sub("", _txt_fund_norm(name))
    while True:
        stripped = _CMM007_IND_SUFFIX_RE.sub("", text)
        if stripped == text:
            return stripped
        text = stripped


def _cmm007_verb_direction(verb: str) -> str:
    normalized = re.sub(r"\s+", "", verb)
    return "up" if normalized in _CMM007_UP_VERBS else "down"


def _cmm007_clause_marked_prior(merged: str, start: int, year: int) -> bool:
    """句读前缀（16 字符窗）出现上年/基期年度标记 → 该披露是基期口径。"""
    prefix = merged[max(0, start - 16):start]
    cut = max(prefix.rfind(ch) for ch in "。；，、：")
    if cut >= 0:
        prefix = prefix[cut + 1:]
    match = _CMM007_PRIOR_MARK_RE.search(prefix)
    if match is None:
        return False
    found_year = match.group(1)
    return found_year is None or int(found_year) == year - 1


class CMM007_ZeroBaseTrendRecompute(Rule):
    """同比基期/本期/增减额与增长百分比的确定性复算（零基数）。

    只绑定完整语义单元：同节内"指标 + 本期金额"配"（比20XX年度）增加/减少
    X 万元，增长/下降 Y%"。增加 → 基期 = 本期 − X；减少 → 基期 = 本期 + X。
    基期在显示精度包络内为 0 却声明有限百分比 → 正式 finding（同比百分比
    无定义）；基期非 0 → 复算方向与百分比；显式基期与推导基期冲突 → 四元
    矛盾 finding。完成率/占比/持平/模板残留不归本规则（CMM-005 与其它义务）。
    """

    code, severity = "CMM-007", "error"
    desc = "同比基期/本期/增减额与增长百分比的确定性复算（零基数）"

    def apply(self, doc: Document) -> List[Issue]:
        merged, offsets = _txt_fund_merged_pages(doc)
        # D0 RC-1f：_location 构建证据引用时需要按页边界切分跨页 span
        self._merged_pages = (merged, offsets)
        if not merged.strip():
            raise RuleDeferred(
                self.code,
                "未提取到正文文本，同比复算无从检查",
                unresolved_reasons=["未提取到正文文本"],
            )
        sections = _nar_repeat_sections(merged, doc, offsets)
        heading_pages = tuple(
            {_txt_fund_page_for(offsets, start) for _, start, _ in sections}
        )
        year = _resolve_fiscal_year(doc, heading_pages)
        if year is None:
            raise RuleDeferred(
                self.code,
                "未能确认材料财政年度，同比期间不可确认",
                unresolved_reasons=["未能确认材料财政年度"],
            )

        issues: List[Issue] = []
        unresolved: List[str] = []
        # 允许指标内部软换行后，章节标题不能与下一行指标粘为一个长名称。
        # 仅遮蔽已识别的标题，字符数不变，所有正文命中位置仍对应原页文本。
        scan_chars = list(merged)
        for title, start, _ in sections:
            scan_chars[start:start + len(title)] = "。" * len(title)
        scan_text = "".join(scan_chars)
        currents, priors = self._collect_amounts(scan_text, offsets, sections, year, unresolved)

        for match in _CMM007_UNIT_RE.finditer(scan_text):
            canon = _cmm007_canon(match.group("ind"))
            if canon and len(canon) < 2:
                unresolved.append(
                    f"同比指标「{canon}」仅有名称尾字，缺少完整业务身份，拒绝跨项取数（parse_ambiguity）"
                )
                continue
            section_title, section_start = _nar_repeat_section_of(sections, match.start())
            base_year = match.group("base_year")
            if base_year is not None and int(base_year) != year - 1:
                continue  # 与材料年度不衔接的比较窗口：已解决的"不可比"
            if not canon:
                # 比较句自身无指标身份（如「比上年预算增加…」承接式）时，
                # 继承同句读单元内唯一一个已接受本期披露的指标——只允许
                # 同句承接，禁止跨句拼接；非空 canon 无本期披露则 fail-closed
                canon = self._inherit_same_clause(
                    merged, match.start(), currents, section_start
                )
            if not canon:
                continue
            key = (canon, section_start)
            candidates = currents.get(key)
            if not candidates:
                continue  # 无可验证的本期金额 → fail-closed 不比
            if not self._candidates_agree(candidates):
                # 同一大节内包含“（一）总体情况说明”与“（二）具体情况说明”等小节时，
                # 若具体情况小节出现单位笔误或舍入差异（另由文内重复/单位规则报出），
                # 先限定在当前同比句所在小节内取值；同小节内本身冲突仍维持 parse_ambiguity。
                sub_candidates = self._subsection_candidates(
                    merged, sections, section_start, match.start(), candidates
                )
                if sub_candidates and self._candidates_agree(sub_candidates):
                    candidates = sub_candidates
                else:
                    unresolved.append(
                        f"指标「{canon}」在本节存在多个不一致的本期金额披露，"
                        "无法确定比较基期（parse_ambiguity）"
                    )
                    continue
            current = candidates[0]
            delta_text = _cmm007_clean_amount(match.group("delta"))
            delta_unit = _txt_fund_norm(match.group("dunit"))
            delta_factor = _TXT_FUND_UNIT_TO_WAN.get(delta_unit)
            current_factor = _TXT_FUND_UNIT_TO_WAN.get(current["unit"])
            if delta_factor is None or current_factor is None:
                unresolved.append(
                    f"指标「{canon}」同比句金额单位不在归一口径内，不形成正式比较"
                )
                continue
            direction = _cmm007_verb_direction(match.group("verb"))
            delta_num = _cmm007_safe_decimal(delta_text)
            current_num = _cmm007_safe_decimal(current["amount"])
            if delta_num is None or current_num is None:
                unresolved.append(
                    f"指标「{canon}」同比句金额格式异常，无法解析复算"
                )
                continue
            delta_wan = delta_num * delta_factor
            current_wan = current_num * current_factor
            sign = 1 if direction == "down" else -1
            derived_prior = current_wan + sign * delta_wan

            prior_candidates = priors.get(key)
            explicit_prior = None
            if prior_candidates:
                if not self._candidates_agree(prior_candidates):
                    unresolved.append(
                        f"指标「{canon}」在本节存在多个不一致的上年基期披露，"
                        "基期交叉验证不可完成（parse_ambiguity）"
                    )
                else:
                    explicit_prior = prior_candidates[0]
                    explicit_num = _cmm007_safe_decimal(explicit_prior["amount"])
                    if explicit_num is None:
                        unresolved.append(
                            f"指标「{canon}」上年基期金额格式异常，无法解析复算"
                        )
                        continue
                    explicit_wan = explicit_num * _TXT_FUND_UNIT_TO_WAN.get(
                        explicit_prior["unit"], Decimal("1")
                    )
                    envelope = compute_dynamic_envelope(
                        [
                            (current["scale"], current["unit"]),
                            (_cmm007_scale(delta_text), delta_unit),
                            (explicit_prior["scale"], explicit_prior["unit"]),
                        ]
                    )
                    if amount_difference_exceeds_policy(abs(explicit_wan - derived_prior), envelope):
                        issues.append(
                            self._issue(
                                f"同比基期交叉矛盾（{canon}）：上年披露"
                                f" {explicit_prior['amount']} {explicit_prior['unit']}，"
                                f"但按本期 {current['amount']} {current['unit']}、"
                                f"{match.group('verb')}{delta_text} {delta_unit} 推导基期为"
                                f" {_txt_fund_display(derived_prior)} 万元，四个数字"
                                "不能同时成立，需人工复核底稿。",
                                self._location(
                                    sections, offsets, match, canon, current,
                                    delta_text, delta_unit, direction, derived_prior,
                                    year,
                                    explicit_prior=explicit_prior["amount"],
                                ),
                                severity="error",
                                evidence_text=self._evidence(
                                    match, current, explicit_prior=explicit_prior
                                ),
                            )
                        )
                        continue

            amount_envelope = compute_dynamic_envelope(
                [(current["scale"], current["unit"]), (_cmm007_scale(delta_text), delta_unit)]
            )
            pct_text = _cmm007_clean_amount(match.group("pct"))
            pct_num = _cmm007_safe_decimal(pct_text)
            if pct_num is None:
                unresolved.append(
                    f"指标「{canon}」同比句百分比格式异常，无法解析复算"
                )
                continue
            pct_verb = _cmm007_verb_direction(match.group("pverb"))
            base_state = _cmm007_base_state(derived_prior, amount_envelope)

            if base_state == _CMM007_BASE_EXACT_ZERO:
                # R26（2026-11-03）：基数与分子都是 0 时写“0%”“0.00%”不是缺陷；
                # 只有分子不为 0 却写百分比才无定义。
                numerator_zero = abs(delta_wan) <= compute_dynamic_envelope(
                    [(_cmm007_scale(delta_text), delta_unit)]
                )
                if pct_num == 0 and numerator_zero:
                    continue
                issues.append(
                    self._issue(
                        f"同比零基数百分比无定义（{canon}）：本期"
                        f" {current['amount']} {current['unit']}，{match.group('verb')}"
                        f" {delta_text} {delta_unit}，复算基期为 0，却声明"
                        f"「{re.sub(r'[（），,]','',match.group('pverb'))}{match.group('pct')}%」"
                        "——分母为 0，同比百分比不存在有限定义。本期金额、增减额"
                        "与增长百分比三者不能同时成立，需人工复核底稿。",
                        self._location(
                            sections, offsets, match, canon, current, delta_text,
                            delta_unit, direction, derived_prior, year, zero_base=True,
                        ),
                        severity="error",
                        evidence_text=self._evidence(match, current),
                    )
                )
                continue

            if direction != pct_verb:
                issues.append(
                    self._issue(
                        f"同比方向矛盾（{canon}）：本期 {current['amount']}"
                        f" {current['unit']}、{match.group('verb')} {delta_text}"
                        f" {delta_unit}，却写「{re.sub(r'[（]，,]','',match.group('pverb'))}"
                        f"{match.group('pct')}%」——金额增减方向与百分比方向相反，"
                        "两处披露不能同时成立，需人工复核底稿。",
                        self._location(
                            sections, offsets, match, canon, current, delta_text,
                            delta_unit, direction, derived_prior, year,
                            direction_conflict=True,
                            recomputed=self._recompute(current_wan, derived_prior),
                        ),
                        severity="error",
                        evidence_text=self._evidence(match, current),
                    )
                )
                continue

            recomputed = self._recompute(current_wan, derived_prior)
            declared = pct_num
            diff = abs(declared - recomputed)
            if not percentage_difference_exceeds_policy(diff):
                continue
            # R16（冻结口径，2026-11-03）：本年数、增减额各 ±0.005 万元，按同一组
            # 原始金额端点计算可实现极值；正文值落在区间内（或与复算值差 ≤0.1pp）
            # 即不报。
            if self._declared_within_recompute_range(declared, current_wan, delta_wan, direction):
                continue
            if base_state == _CMM007_BASE_INDETERMINATE:
                # 基期落在显示包络内但非精确零：既不能断言“零基数”，也不能
                # 按一个可能为 0 的分母给出确定结论 → 转人工复核，不报正式错误。
                issues.append(
                    self._issue(
                        f"同比基期精度不足（{canon}）：本期 {current['amount']}"
                        f" {current['unit']}、{match.group('verb')} {delta_text} {delta_unit}，"
                        f"复算基期 {_txt_fund_display(derived_prior)} 万元，落在显示舍入范围"
                        f" ±{_txt_fund_display(amount_envelope)} 万元内，无法确认基期是否为零，"
                        f"声明「{re.sub(r'[（]，,]','',match.group('pverb'))}{match.group('pct')}%」"
                        "也无从复核——三个数字是否成立需回底稿确认，不能按零基数或按"
                        "确定基期下结论。",
                        self._location(
                            sections, offsets, match, canon, current, delta_text,
                            delta_unit, direction, derived_prior, year,
                            recomputed=_txt_fund_display(recomputed),
                            base_precision="indeterminate",
                        ),
                        severity="manual_review",
                        evidence_text=self._evidence(match, current),
                    )
                )
                continue
            severity = "error" if diff > Decimal("1.0") else "warn"
            issues.append(
                self._issue(
                    f"增减额与同比百分比复算不一致（{canon}）：本期"
                    f" {current['amount']} {current['unit']}、{match.group('verb')}"
                    f" {delta_text} {delta_unit}，复算基期"
                    f" {_txt_fund_display(derived_prior)} 万元，应为"
                    f"{re.sub(r'[（]，,]','',match.group('pverb'))}{_txt_fund_display(recomputed)}%"
                    f"，声明 {match.group('pct')}%，相差 {_txt_fund_display(diff)} 个百分点。"
                    "本期金额、增减额与增长百分比三者不能同时成立，需人工复核底稿。",
                    self._location(
                        sections, offsets, match, canon, current, delta_text, delta_unit,
                        direction, derived_prior, year,
                        recomputed=_txt_fund_display(recomputed),
                    ),
                    severity=severity,
                    evidence_text=self._evidence(match, current),
                )
            )

        if unresolved:
            reasons = list(dict.fromkeys(unresolved))
            raise RuleDeferred(
                self.code,
                "；".join(reasons),
                partial_issues=issues,
                unresolved_reasons=reasons,
            )
        return issues

    # ---- 内部：同节金额披露收集 ----

    def _collect_amounts(
        self,
        merged: str,
        offsets: List[int],
        sections: List[Tuple[str, int, int]],
        year: int,
        unresolved: List[str],
    ) -> Tuple[Dict[Tuple[str, int], List[Dict[str, Any]]], Dict[Tuple[str, int], List[Dict[str, Any]]]]:
        currents: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
        priors: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
        for match in _CMM007_CURRENT_RE.finditer(merged):
            entry = self._amount_entry(merged, offsets, sections, match)
            if entry is None:
                continue
            if re.match(r"^(?:上\s*年|以前)", entry["raw_ind"]) or _cmm007_clause_marked_prior(
                merged, match.start(), year
            ):
                continue  # 上年口径披露不是本期金额
            currents.setdefault(entry["key"], []).append(entry)
        for match in _CMM007_EXPLICIT_PRIOR_RE.finditer(merged):
            entry = self._amount_entry(merged, offsets, sections, match)
            if entry is None:
                continue
            pyear = match.group("pyear")
            if pyear is not None and int(pyear) != year - 1:
                continue  # 与材料年度不衔接的基期年：不作为本材料基期
            priors.setdefault(entry["key"], []).append(entry)
        return currents, priors

    def _amount_entry(
        self,
        merged: str,
        offsets: List[int],
        sections: List[Tuple[str, int, int]],
        match: Any,
    ) -> Optional[Dict[str, Any]]:
        raw_ind = match.group("ind")
        canon = _cmm007_canon(raw_ind)
        if len(canon) < 2:
            return None  # 纯口径/时间词或单字尾部均不足以独立确认业务项身份。
        amount = _cmm007_clean_amount(match.group("amt"))
        if _cmm007_safe_decimal(amount) is None:
            return None
        unit = _txt_fund_norm(match.group("aunit"))
        if _TXT_FUND_UNIT_TO_WAN.get(unit) is None:
            return None
        section_title, section_start = _nar_repeat_section_of(sections, match.start())
        return {
            "key": (canon, section_start),
            "raw_ind": raw_ind,
            "canon": canon,
            "amount": amount,
            "unit": unit,
            "scale": _cmm007_scale(amount),
            "page": _txt_fund_page_for(offsets, match.start()),
            "section": section_title,
            "span": re.sub(r"\s+", "", merged[match.start():match.end()]),
            "start": match.start(),
            "end": match.end(),
        }

    def _candidates_agree(self, candidates: List[Dict[str, Any]]) -> bool:
        values = set()
        for item in candidates:
            num = _cmm007_safe_decimal(item["amount"])
            if num is None:
                return False
            values.add(num * _TXT_FUND_UNIT_TO_WAN.get(item["unit"], Decimal("1")))
        return len(values) == 1

    def _subsection_candidates(
        self,
        merged: str,
        sections: List[Tuple[str, int, int]],
        section_start: int,
        pos: int,
        candidates: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """将同大节的候选金额收窄到当前同比句所在的“（一）/（二）”小节区间。"""
        sec_end = len(merged)
        for _title, start, end in sections:
            if start == section_start:
                sec_end = end
                break
        sub_re = re.compile(r"(?:^|\n)\s*[（(][一二三四五六七八九十\d]{1,3}[）)]")
        bounds = [m.start() for m in sub_re.finditer(merged, section_start, sec_end)]
        if not bounds:
            return []
        sub_start = section_start
        sub_end = sec_end
        for b in bounds:
            if b <= pos:
                sub_start = b
            else:
                sub_end = b
                break
        scoped = [c for c in candidates if sub_start <= int(c["start"]) < sub_end]
        return scoped if 0 < len(scoped) < len(candidates) else []

    def _inherit_same_clause(
        self,
        merged: str,
        unit_start: int,
        currents: Dict[Tuple[str, int], List[Dict[str, Any]]],
        section_start: int,
    ) -> str:
        """比较句自身无指标身份时，继承同句读单元（无。；隔断）内唯一的
        本期披露的指标名——承接式同句绑定，不跨句拼接。"""
        clause_start = merged.rfind("。", 0, unit_start)
        semi = merged.rfind("；", 0, unit_start)
        clause_start = max(clause_start, semi)
        inherited: List[str] = []
        for key, items in currents.items():
            if key[1] != section_start:
                continue
            for item in items:
                if clause_start < item["end"] <= unit_start:
                    inherited.append(key[0])
                    break
        unique = set(inherited)
        return inherited[0] if len(unique) == 1 else ""

    # ---- 内部：finding 组装 ----

    def _recompute(self, current_wan: Decimal, derived_prior: Decimal) -> Decimal:
        return abs(current_wan - derived_prior) / abs(derived_prior) * Decimal("100")

    @staticmethod
    def _declared_within_recompute_range(
        declared: Decimal,
        current_wan: Decimal,
        delta_wan: Decimal,
        direction: str,
    ) -> bool:
        """R16（冻结口径）：本年数、增减额各 ±0.005 万元，按同一组原始金额端点复算。

        增加时基期 = 本期 − 增减，比率 R = D/(C−D)：R 随 D 增、随 C 减，故
        下限 = D_lo/(C_hi−D_lo)，上限 = D_hi/(C_lo−D_hi)；
        减少时基期 = 本期 + 增减，R = D/(C+D)：下限 = D_lo/(C_hi+D_lo)，
        上限 = D_hi/(C_lo+D_hi)。分子、分母必须来自同一组可实现端点，不能
        把分子端点与独立分母端点拼在一起（会放宽出无法同时成立的区间）。
        """
        half = Decimal("0.005")
        current_low, current_high = current_wan - half, current_wan + half
        delta_low = max(Decimal("0"), delta_wan - half)
        delta_high = delta_wan + half
        if direction == "down":
            denom_low, denom_high = current_high + delta_low, current_low + delta_high
        else:
            denom_low, denom_high = current_high - delta_low, current_low - delta_high
        if denom_low <= 0 or denom_high <= 0:
            return False
        low = delta_low / denom_low * Decimal("100")
        high = delta_high / denom_high * Decimal("100")
        return low <= declared <= high

    def _location(
        self,
        sections: List[Tuple[str, int, int]],
        offsets: List[int],
        match: Any,
        canon: str,
        current: Dict[str, Any],
        delta_text: str,
        delta_unit: str,
        direction: str,
        derived_prior: Decimal,
        year: int,
        zero_base: bool = False,
        direction_conflict: bool = False,
        recomputed: Optional[str] = None,
        explicit_prior: Optional[str] = None,
        base_precision: Optional[str] = None,
    ) -> Dict[str, Any]:
        unit_page = _txt_fund_page_for(offsets, match.start())
        section_title, _ = _nar_repeat_section_of(sections, match.start())
        # D0 RC-1f：跨页断句的 span 在任何单页上都匹配不到，按页边界切成
        # 逐页原文切片（合并文本的子串，不改写字符）；切不出片段时退回
        # 单页 span。
        merged_text, page_offsets = getattr(self, "_merged_pages", ("", []))

        def _sentence_end(start: int, end: int) -> int:
            """IR-03：证据 span 延伸到最近的句读边界，保证页内唯一可绑定。

            跨页断句的金额声明（"…支出决算为/19.56 万元"）其后半段裸数字
            在页上多次出现、无法唯一绑定来源身份；延伸到句末（"19.56 万元，
            完成预算的 63.76%"）后唯一。延伸只发生在证据切片，不改变规则
            取数范围（match 边界）。
            """
            import re as _re

            if not merged_text or end is None:
                return end
            found = _re.compile(r"[。；;]").search(merged_text, end)
            if found is not None and found.end() - end <= 40:
                return found.end()
            return min(len(merged_text), end + 40)

        refs: List[Dict[str, Any]] = []
        from .checklist_support import unique_quote

        for role, span_start, span_end, fallback_page, fallback_span in (
            ("增减句", match.start(), _sentence_end(0, match.end()), unit_page,
             re.sub(r"\s+", "", match.group(0))),
            ("本期披露", current.get("start"),
             _sentence_end(0, current.get("end")),
             current["page"], current["span"]),
        ):
            fragments = []
            if merged_text and span_start is not None and span_end is not None:
                fragments = _span_page_fragments(
                    merged_text, page_offsets, span_start, span_end
                )
            if fragments:
                for fragment in fragments:
                    frag_page = fragment["page"]
                    frag_span = fragment["span"]
                    if (
                        merged_text
                        and page_offsets
                        and span_start is not None
                        and span_end is not None
                        and 1 <= frag_page <= len(page_offsets)
                    ):
                        p_start = page_offsets[frag_page - 1]
                        p_end = (
                            page_offsets[frag_page] - 1
                            if frag_page < len(page_offsets)
                            else len(merged_text)
                        )
                        local_l = max(0, span_start - p_start)
                        local_r = min(p_end - p_start, span_end - p_start)
                        frag_span = (
                            unique_quote(merged_text[p_start:p_end], local_l, local_r)
                            or frag_span
                        )
                        ref_pos = local_l
                    else:
                        ref_pos = None
                    ref_item: Dict[str, Any] = {
                        "role": role,
                        "page": frag_page,
                        "span": frag_span,
                        "section": section_title if role == "增减句" else current.get("section"),
                    }
                    if ref_pos is not None:
                        ref_item["pos"] = ref_pos
                    refs.append(ref_item)
            else:
                refs.append({
                    "role": role,
                    "page": fallback_page,
                    "section": section_title if role == "增减句" else current.get("section"),
                    "span": fallback_span,
                })
        location: Dict[str, Any] = {
            "page": unit_page,
            "pages": sorted({unit_page, current["page"]}),
            "section": section_title,
            "indicator": canon,
            "current_amount": current["amount"],
            "direction": re.sub(r"\s+", "", match.group("verb")),
            "delta_amount": delta_text,
            "delta_unit": delta_unit,
            "derived_prior": _txt_fund_display(derived_prior),
            "declared_percent": _cmm007_clean_amount(match.group("pct")),
            "unit": "万元",
            "fiscal_year": year,
            "obligation_id": _CMM007_OBLIGATION_ID,
            "zero_base": zero_base,
            "direction_conflict": direction_conflict,
            "table_refs": refs,
        }
        if recomputed is not None:
            location["recomputed_percent"] = recomputed
        if base_precision is not None:
            location["base_precision"] = base_precision
        if explicit_prior is not None:
            location["explicit_prior"] = explicit_prior
        return location

    def _evidence(
        self,
        match: Any,
        current: Dict[str, Any],
        explicit_prior: Optional[Dict[str, Any]] = None,
    ) -> str:
        # D0 RC-1：evidence 只保留增减句原文；本期披露与口径解释分别走
        # location.table_refs（逐页 span）与 message，不再拼进"原文摘录"。
        return str(match.group(0))


# ============================================================================
# WP4-F：百分比写法完整性（V33-DISCLOSURE-PERCENT-UNIT，预/决算通用）
#
# 真值（REAL，2026-09-16 样张复核人工判定 Y08，当时系统未报告）：
# - 宜川路街道 2025 年度决算（41 页，SHA ``f809eef2…``）P28
#   「（二）一般公共预算财政拨款支出决算结构情况」：城乡社区支出(类)
#   15411.43 万元，占 76.23——同枚举句其余 8 项结构占比全部带 %，
#   唯独此项缺百分号；复算 15411.43/20218.21×100 = 76.2255 → 76.23，
#   与文中分母（20218.21 万元）精确吻合，百分比语义三重成立。
#   人工判定 severity「低」，system_match=miss。证据链：
#   outputs/sample_validation_20260916/{adjudication.json,comparison.md}；
#   文档 docs/WP4F_PERCENT_UNIT_20260926.md。
#
# 谓词范围（不无限扩展）：占 / 占比 / 比重 / 比例——「占」是真实 truth
# 谓词，后三类是占比披露的强谓词形态。「率」类（完成率/执行率/增长率）
# 不纳入：归 CMM-007 与 V33-234/V33-TREND-COMPLETION-RATE 领域，避免
# 大面积重叠（AGENTS.md R004 任务边界）。
# ============================================================================

_WP4F_OBLIGATION_ID = "OBL-DISCLOSURE-PERCENT-UNIT"

#: 谓词与数值之间的空隙：行内空白，或**恰一次**换行（PDF 软换行把「占」留在
#: 行尾、数值换到次行行首，任务 §二十二）。空行（两个换行）不跨越——与共享
#: merge 纪律的空行断段、跨页 fail-closed 语义对齐。
_WP4F_GAP = r"(?:[ \t]*\n)?[ \t]*"

#: 占比谓词 + 数值（page 级单通道）。复合谓词（占比/比重/比例）先于单字
#: 「占」；「占」以负向前瞻排除「占地/占用」复合词（面积/金额语义）。谓词
#: 与数值间容忍「为/是/达到/达」（自身也可跨一次软换行）与空隙。在页面原文
#: 上扫描：每个匹配即一个物理 occurrence，identity = (page, start, end)。
_WP4F_PRED_RE = re.compile(
    r"(?P<pred>占比|比重|比例|占(?![地用]))"
    + _WP4F_GAP
    + r"(?:(?:为|是|达到|达)"
    + _WP4F_GAP
    + r")?"
    + r"(?P<num>\d+(?:\.\d+)?)"
)

#: 数值后百分比单位在场（合规）：ASCII %、全角 ％、中文「百分之」、
#: 「个百分点」。百分点是变动量单位而非百分比，同样视为表达完整
#: （AGENTS.md 决算占比口径：单位在/disclosure 即不缺）。
_WP4F_UNIT_PRESENT_RE = re.compile(r"\s*(?:%|％|‰|百\s*分\s*之|个\s*百\s*分\s*点)")

#: 数值后紧跟另一数字或千分位逗号（表格提取层列错位的伪绑定形态：
#: 财政局 2024 P21 实测「占⏎60.99 2.07% 445.69；⏎15.16%」——「占」后
#: 的 60.99 是金额而非占比）。fail-closed 跳过，不产出确定性结论。
_WP4F_DIGIT_RUN_RE = re.compile(r"\s*[,，]\s*\d|\s*\d")

#: 数值后明确非百分比单位（金额/面积/数量/时长/计数）首字：存在单位
#: 即不是百分比披露缺口 → 0 finding。首字覆盖（万元/亿元/平方米/亩/
#: 公顷/人次/个数/天数/成数/折数等派生词都由首字命中）。
_WP4F_NON_PCT_UNIT_RE = re.compile(
    r"\s*(?:万|亿|元|平|亩|公|人|个|项|天|日|次|辆|户|件|台|名|家|处|张|所|班|床"
    r"|支|年|月|时|分|秒|吨|升|米|里|度|间|座|栋|套|批|期|届|位|篇|部|册|幅|枚"
    r"|号|倍|折|成|岁)"
)

#: 中文序号章节标题（**行首锚**，section 定位用）：每个 candidate 只允许
#: 向前取自己 source_start 之前最近的标题（任务 §十二/§十三），不得借用
#: 后文或整页最后一个章节；定位不到不伪造（None）。alternation 长词在前，
#: 避免「…情况说明」被截断成「…情况」。
_WP4F_SECTION_HEAD_RE = re.compile(
    r"^(?:[一二三四五六七八九十]{1,3}\s*、|[(（][一二三四五六七八九十\d]{1,3}[)）])"
    r"[^。；，,]{2,45}?(?:情况说明|情况|说明|分析)",
    re.M,
)

#: 行尾谓词（跨行防线的通道归属判定用）：数字行上一非空行以占比谓词结尾，
#: 才是旧 line-break 补扫描通道的形态。
_WP4F_LINE_END_PRED_RE = re.compile(
    r"(?:占比|比重|比例|占)(?:[ \t]*(?:为|是|达到|达)[ \t]*)?$"
)

#: 纯数值行（只含数字/小数点/千分位/百分号/空白/句读）：表格提取层的
#: 表头行与数据行线性化形态（财政局 2024 P21 实测）——仅在「跨行 + 数字行
#: 是条目形态（merge 必断段，主扫描不可能命中）+ 上一非空行尾含谓词」的
#: line-break 通道形态下 fail-closed，不挡同行主扫描形态。
_WP4F_PLAIN_NUMBER_LINE_RE = re.compile(r"^[\d.,，%\s；;]+$")

#: 证据片段前后保留的上下文字符数。
_WP4F_SPAN_CONTEXT = 18


def _wp4f_norm(value: str) -> str:
    return re.sub(r"\s+", "", value or "")


class _Wp4fPageLine(NamedTuple):
    """页面物理行：raw 起止偏移 + strip 后内容及其在原文中的起始偏移。"""

    start: int
    end: int
    stripped: str
    stripped_start: int


def _wp4f_page_lines(page_text: str) -> List[_Wp4fPageLine]:
    """按 keepends 切物理行并保留原文偏移（occurrence 定位与 section 回溯共用）。"""
    lines: List[_Wp4fPageLine] = []
    cursor = 0
    for raw in page_text.splitlines(True):
        start = cursor
        cursor += len(raw)
        stripped = raw.strip()
        lines.append(
            _Wp4fPageLine(
                start=start,
                end=cursor,
                stripped=stripped,
                stripped_start=start + (len(raw) - len(raw.lstrip())),
            )
        )
    return lines


class R33DisclosurePercentUnit(Rule):
    """百分比写法完整性：占比谓词 + 数值后缺百分比单位。

    在页面原文上单通道扫描（R1 的 merge 段主扫描 + line-break 补扫描双通道
    在 R2 合并：page 级 pattern 的空隙容忍"行内空白或恰一次软换行"，其匹配
    集与旧双通道的物理 occurrence 集合一一对应），每个匹配即一个物理
    occurrence，identity = (page, source_start, source_end)——同页同谓词
    同数值的不同 occurrence 各自成 finding，不会互相吞并（R2 P1 整改）。
    后缀判定：%/％/‰/百分之/个百分点 在场 → 合规；紧跟另一数字或千分位 →
    列错位伪绑定 fail-closed；明确非百分比单位 → 金额/面积/数量披露，0
    finding；数值所在行尾结束（rest 为空）时向后看下一个非空行——条目形态
    （merge 必断段）或无次行 → finding，行首数字 → 延续 skip，其余按次行
    开头判定——精确复刻旧 merge 段内 rest 的段边界语义。跨行形态且数字行
    是条目形态时叠加纯数值行防线（表格线性化 fail-closed，仅此通道，不挡
    同行形态）。数值 < 1 的小数比例形态无法证明作者意图，文案只说「披露
    口径不明确」，不得断言换算结果。76.234% 等精度问题归 V33-232，本规则
    不重叠。
    """

    code, severity = "V33-DISCLOSURE-PERCENT-UNIT", "info"
    desc = "百分比写法完整（不得漏百分号）"

    def apply(self, doc: Document) -> List[Issue]:
        page_texts = [str(item or "") for item in (doc.page_texts or [])]
        if not any(text.strip() for text in page_texts):
            raise RuleDeferred(
                self.code,
                "未提取到正文文本，百分比写法完整性无从检查",
                unresolved_reasons=["未提取到正文文本"],
            )
        # 表达完整性规则：fiscal_year 能确认就记录，确认不了不阻塞
        # （AGENTS.md 占比披露口径与期间计算无关，WP4-E 的年度门禁不适用）。
        fiscal_year = _resolve_fiscal_year(doc, ())

        issues: List[Issue] = []
        for page_idx, page_text in enumerate(page_texts, start=1):
            if not page_text.strip():
                continue
            lines = _wp4f_page_lines(page_text)
            headings = [
                (head.start(), _wp4f_norm(head.group()))
                for head in _WP4F_SECTION_HEAD_RE.finditer(page_text)
            ]
            for match in _WP4F_PRED_RE.finditer(page_text):
                issue = self._evaluate(
                    doc, page_text, lines, headings, match, page_idx, fiscal_year
                )
                if issue is not None:
                    issues.append(issue)
        return issues

    @staticmethod
    def _section_for(
        headings: List[Tuple[int, str]], position: int
    ) -> Optional[str]:
        """occurrence 之前最近的行首章节标题（严格 start < position，只向前；
        找不到为 None，不借用后文或整页最后一个标题——任务 §十二/§十三）。"""
        result: Optional[str] = None
        for start, text in headings:
            if start < position:
                result = text
            else:
                break
        return result

    @staticmethod
    def _line_at(lines: List[_Wp4fPageLine], position: int) -> int:
        """position 所在物理行下标（lines 按 start 升序，空页不调用）。"""
        low, high = 0, len(lines) - 1
        while low < high:
            mid = (low + high + 1) // 2
            if lines[mid].start <= position:
                low = mid
            else:
                high = mid - 1
        return low

    @staticmethod
    def _next_nonempty_line(
        lines: List[_Wp4fPageLine], index: int
    ) -> Optional[_Wp4fPageLine]:
        for line in lines[index + 1:]:
            if line.stripped:
                return line
        return None

    def _evaluate(
        self,
        doc: Document,
        page_text: str,
        lines: List[_Wp4fPageLine],
        headings: List[Tuple[int, str]],
        match: Any,
        page: int,
        fiscal_year: Optional[int],
    ) -> Optional[Issue]:
        num_start = match.start("num")
        num_end = match.end("num")
        gap_text = match.group(0)[: num_start - match.start()]
        crossed = "\n" in gap_text

        line_idx = self._line_at(lines, num_start)
        line = lines[line_idx]
        stripped = line.stripped
        rest_inline = stripped[num_end - line.stripped_start:]

        # 跨行 + 数字行是条目形态（merge 必断段，主扫描通道不可能命中）+
        # 上一非空行尾含谓词 = 旧 line-break 通道形态：叠加纯数值行防线。
        if (
            crossed
            and _NEW_PARAGRAPH_RE.match(stripped)
            and _WP4F_PLAIN_NUMBER_LINE_RE.match(stripped)
        ):
            prev_line = next(
                (
                    item
                    for item in reversed(lines[:line_idx])
                    if item.stripped
                ),
                None,
            )
            if prev_line is not None and _WP4F_LINE_END_PRED_RE.search(
                prev_line.stripped
            ):
                return None  # 表格线性化形态，fail-closed

        if rest_inline.strip():
            verdict = self._classify(rest_inline)
        else:
            # 数值在行尾结束：后缀语义延伸到下一个非空行的开头——
            # 条目形态即 merge 段边界（旧段内 rest 到此为止）→ finding；
            # 行首数字是数字串延续（列错位）→ skip；其余按次行开头判定。
            next_line = self._next_nonempty_line(lines, line_idx)
            if next_line is None or _NEW_PARAGRAPH_RE.match(next_line.stripped):
                verdict = "finding"
            elif next_line.stripped[:1].isdigit() or _WP4F_DIGIT_RUN_RE.match(
                next_line.stripped
            ):
                verdict = "skip"
            else:
                verdict = self._classify(next_line.stripped)
        if verdict != "finding":
            return None

        source_start = match.start()
        source_end = match.end()
        return self._build_issue(
            doc,
            span=page_text[
                max(0, source_start - _WP4F_SPAN_CONTEXT):
                source_end + _WP4F_SPAN_CONTEXT
            ],
            predicate=_wp4f_norm(match.group("pred")),
            numeric_text=_wp4f_norm(match.group("num")),
            page=page,
            section=self._section_for(headings, source_start),
            fiscal_year=fiscal_year,
            source_start=source_start,
            source_end=source_end,
            line_break=crossed,
        )

    @staticmethod
    def _classify(rest: str) -> str:
        """数值后缀判定：compliant（百分比单位在场）/ skip（列错位伪绑定
        或明确非百分比单位）/ finding（缺百分比单位）。"""
        if _WP4F_UNIT_PRESENT_RE.match(rest):
            return "compliant"  # %/％/‰/百分之/个百分点（精度问题归 V33-232）
        if rest[:1].isdigit() or _WP4F_DIGIT_RUN_RE.match(rest):
            return "skip"  # 数字串延续：提取层列错位伪绑定，fail-closed
        if _WP4F_NON_PCT_UNIT_RE.match(rest):
            return "skip"  # 明确非百分比单位：金额/面积/数量/时长披露
        return "finding"

    def _build_issue(
        self,
        doc: Document,
        span: str,
        predicate: str,
        numeric_text: str,
        page: int,
        section: Optional[str],
        fiscal_year: Optional[int],
        source_start: int,
        source_end: int,
        line_break: bool,
    ) -> Issue:
        value = Decimal(numeric_text)
        location: Dict[str, Any] = {
            "page": page,
            "pos": source_start,
            # 物理 occurrence 身份（page_text 坐标系）：dedup / 证据定位 /
            # section 解析共用同一身份，不再维护独立的位置推断（任务 §十八）。
            "source_start": source_start,
            "source_end": source_end,
            "obligation_id": _WP4F_OBLIGATION_ID,
            "predicate": predicate,
            "numeric_text": numeric_text,
            "normalized_value": numeric_text,
            "unit_present": False,
            "expected_unit": "percent",
            "section": section,
            "fiscal_year": fiscal_year,
            "report_kind": getattr(doc, "report_kind", None),
            "line_break": line_break,
        }
        if Decimal("0") <= value < Decimal("1"):
            # 小数比例（0.7623）无法证明作者意图：既可能漏 %，也可能是
            # 刻意的小数比例值——文案只说口径不明确，不得给出换算结果。
            message = (
                f"百分比披露口径不明确：原文「{span}」中数值 {numeric_text} 为"
                " 0 与 1 之间的小数比例形态，既可能是缺少百分号的百分数，"
                "也可能是刻意使用的小数比例值，当前披露口径不明确，请核实"
                "原稿后统一为规范的百分比写法。"
            )
        else:
            message = (
                f"百分比单位缺失：原文「{span}」中「{predicate}{numeric_text}」"
                f"使用了明确的占比语义，但数值 {numeric_text} 后未披露"
                "“%/％/百分之”等百分比单位，当前口径不完整，请核实原稿并"
                "补充正确的百分比单位。"
            )
        return self._issue(
            message,
            location,
            # D0 RC-1a：evidence 只保留命中原文，页码/位置已在 location
            # 结构化携带；「发现位置/命中片段」标签会让原文匹配必然失败。
            evidence_text=span,
        )


ALL_COMMON_RULES: List[Rule] = [
    CMM001_ThreePublicNarrativeConsistency(),
    CMM002_TextAnomalyRule(),
    CMM003_TocCountConsistency(),
    CMM004_CodeMirrorConsistency(),
    CMM005_ComparativeNarrativeLogic(),
    CMM006_IncomeExpenseTrendConsistency(),
    CMM007_ZeroBaseTrendRecompute(),
    R33DisclosurePercentUnit(),
]

# 2026-10-22 检查点清单全系统默认（预/决算通用）：文字、结构、主体身份、内容与版面。
from .checklist_text_rules import (  # noqa: E402
    CMM008_TemplateResidue,
    CMM009_TypoLexicon,
    CMM010_AmountFormat,
    CMM011_AmountUnitWan,
    CMM012_YearExpression,
)
from .checklist_structure_rules import (  # noqa: E402
    CMM013_TocHeadingAlignment,
    CMM014_HeadingNumbering,
    CMM015_PageIntegrity,
    CMM016_VisualStyle,
)
from .checklist_identity_rules import (  # noqa: E402
    CMM017_OrgNameConsistency,
    CMM018_ScopeTerminology,
    CMM019_CoverElements,
    CMM027_TemplatePositionScope,
)
from .checklist_content_rules import (  # noqa: E402
    CMM020_ShareSum,
    CMM021_TableTitleNormative,
    CMM022_SubjectCodeFormat,
    CMM023_SectionTemplate,
    CMM024_CompositionSum,
    CMM025_PerformanceZeroCount,
)
from .checklist_final_rules import CMM026_EmptyNoteOnDataTable  # noqa: E402

ALL_COMMON_RULES.extend([
    CMM008_TemplateResidue(),
    CMM009_TypoLexicon(),
    CMM010_AmountFormat(),
    CMM011_AmountUnitWan(),
    CMM012_YearExpression(),
    CMM013_TocHeadingAlignment(),
    CMM014_HeadingNumbering(),
    CMM015_PageIntegrity(),
    CMM016_VisualStyle(),
    CMM017_OrgNameConsistency(),
    CMM018_ScopeTerminology(),
    CMM019_CoverElements(),
    CMM027_TemplatePositionScope(),
    CMM020_ShareSum(),
    CMM021_TableTitleNormative(),
    CMM022_SubjectCodeFormat(),
    CMM023_SectionTemplate(),
    CMM024_CompositionSum(),
    CMM025_PerformanceZeroCount(),
    CMM026_EmptyNoteOnDataTable(),
])
