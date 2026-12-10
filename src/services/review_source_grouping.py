"""决算共同发现的原件复验和版本化复核投影。"""

from __future__ import annotations

import ast
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from pathlib import Path

from src.services.ai_issue_interpreter import saved_problem_kind
from src.services.rule_source_binding import _indexed_text, _native_span
from src.services.text_source_relations import _verified_spans

POLICY = "final-review-sources-v1"
MATCHER_VERSION = 6
MAP_KEY = "review_source_grouping"
_BASIC = "一般公共预算财政拨款基本支出决算表"
_THREE = "财政拨款“三公”经费支出决算表"
_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_KIND_BY_RULE = {
    "CMM-012": "report_year",
    "V33-CROSS-SAN-GONG-ECON": "cross_table",
    "CMM-007": "year_on_year",
    "N-07": "proofed_text_edit",
    "N-08": "proofed_text_edit",
    "N-09": "proofed_text_edit",
    "N-12": "proofed_text_edit",
    "N-03": "class_share_amount",
}
_KIND_BY_AI = {
    "document_kind_mismatch": "report_year",
    "ratio_recalc": "year_on_year",
    "cross_section_conflict": "cross_table",
}


def _compact(text):
    return _indexed_text(str(text or ""))[0]


def _number(value):
    try:
        number = Decimal(str(value).replace(",", ""))
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def _claim(item, key):
    return item.get(key) or (item.get("metrics") or {}).get(key)


def _ai_quotes(ai):
    location = ai.get("location") or {}
    for ref in [*(ai.get("evidence") or []), *(location.get("evidence_pairs") or [])]:
        if isinstance(ref, dict):
            yield ref.get("physical_page") or ref.get("page"), ref.get("quote") or ref.get("text")


def _bound_quotes(ai, pages, digest, *, min_chars=8):
    # 页内引文必须独立唯一，纯数字或模型自称的坐标不参与找格。
    for page, quote in _ai_quotes(ai):
        if len(_compact(quote)) < min_chars:
            continue
        span = _native_span(quote, page, pages, digest)
        if span is not None:
            yield span


def _within(bound, page, start, end):
    return bound["physical_page"] == page and bound["source_span"][0] <= start <= end <= bound["source_span"][1]


def _year_claim(value):
    match = re.fullmatch(r"(20\d{2})(?:年度?)?", _compact(value))
    return int(match[1]) if match else None


def _ai_review_kind(ai):
    kind = saved_problem_kind(ai)
    if kind in {"text_error", "placeholder_residue", "duplicate_text", "code_subject_mismatch"}:
        return "proofed_text_edit"
    if kind and kind != "generic":
        return _KIND_BY_AI.get(kind)
    # 早期发现未必携带类型；保留原有入口，所有入口仍须通过同一组原件核验。
    check = _compact(_claim(ai, "check"))
    if check in {"年度一致性", "决算年度一致性", "报告年度一致性", "决算年份一致性"}:
        return "report_year"
    if re.fullmatch(r"(?:同比(?:降幅|增幅|增长率|下降率|比例|百分比)?|增长率|下降率)(?:计算|复算)(?:异常)?", check):
        return "year_on_year"
    if "三公" in check and any(word in check for word in ("基本支出", "费用明细", "科目跨表")) and "一致性" in check:
        return "cross_table"
    return None


def _report_year(rule, ai, year, bounds, pages, digest):
    wrong_year = _year_claim(_claim(ai, "actual"))
    if not wrong_year or wrong_year == year or _year_claim(_claim(ai, "expected")) != year:
        return None
    if not re.search(rf"{year}年度(?:部门|单位)?决算", _compact(pages[0])):
        return None
    positions = set()
    for page, start, quote, offsets in _verified_spans(rule, pages, digest):
        for match in re.finditer(rf"(?<!\d){wrong_year}(?!\d)", quote):
            begin, end = start + offsets[match.start()], start + offsets[match.end() - 1] + 1
            # 复验原件的身份语境，允许规则只引用年份。
            if not re.match(rf"{wrong_year}年度(?:部门|单位)?决算编制范围",
                            _compact(pages[page - 1][begin:begin + 40])):
                continue
            positions.add((page, begin, end))
    if len(positions) == 1:
        page, begin, end = positions.pop()
        if not any(_within(ref, page, begin, end) for ref in bounds):
            return None
        return {"page": page, "source_offset": begin, "report_year": year, "written_year": wrong_year,
                "suggestion": f"请核对编制范围及名单，将第 {page} 页年度与本报告的 {year} 年度统一。"}
    return None


def _year_on_year(rule, ai, year, bounds, pages, digest):
    # 同一句可以同时披露多个比例。模型明确检查其他分母时，保留独立候选。
    if re.search(r"占比|比重|构成比|完成率|执行率|完成.*预算", _compact(_claim(ai, "check"))):
        return None
    loc = rule.get("location") or {}
    metric = _compact(loc.get("indicator"))
    direction = loc.get("direction")
    current, change, declared = (_number(loc.get(key)) for key in ("current_amount", "delta_amount", "declared_percent"))
    if not metric or direction not in {"增加", "减少"} or None in (current, change, declared):
        return None
    if loc.get("fiscal_year") != year or loc.get("unit") != "万元" or loc.get("delta_unit") != "万元":
        return None
    prior = current - change if direction == "增加" else current + change
    if current < 0 or prior <= 0 or change <= 0:
        return None
    recomputed = change / prior * 100
    actual = re.fullmatch(rf"({_NUMBER})%", _compact(_claim(ai, "actual")))
    expected = re.fullmatch(rf"(?:约)?({_NUMBER})%(?:\(模型判断\))?", _compact(_claim(ai, "expected")))
    if (not actual or not expected or _number(actual[1]) != declared
            or abs(_number(expected[1]) - recomputed) > Decimal("0.1")
            or abs(declared - recomputed) <= Decimal("0.1")):
        return None
    trend = "(?:增长|提高|增加)" if direction == "增加" else "(?:下降|降低|减少)"
    disclosure = re.compile(
        rf"{re.escape(metric)}(?P<current>{_NUMBER})万元[。,.]与{year - 1}年度?相比[,，]"
        rf"(?P<claim>{re.escape(metric)}{direction}(?P<delta>{_NUMBER})万元[,，]{trend}(?P<percent>{_NUMBER})%)"
    )
    rule_spans = {}
    for page, start, normalized, offsets in _verified_spans(rule, pages, digest):
        rule_spans.setdefault(page, []).append((start + offsets[0], start + offsets[-1] + 1))
    positions = set()
    for page, spans in rule_spans.items():
        text, offsets = _indexed_text(pages[page - 1])
        for match in disclosure.finditer(text):
            if tuple(_number(match[key]) for key in ("current", "delta", "percent")) != (current, change, declared):
                continue
            if metric == "收入支出总计" and text[max(0, match.start() - 4):match.start()] == "财政拨款":
                continue
            begin, end = offsets[match.start("claim")], offsets[match.end("claim") - 1] + 1
            total_begin, total_end = offsets[match.start("current")], offsets[match.end("current") - 1] + 1
            if not (any(left <= begin and end <= right for left, right in spans)
                    and any(left <= total_begin and total_end <= right for left, right in spans)):
                continue
            if any(_within(ref, page, begin, end) for ref in bounds):
                positions.add((page, begin))
                continue
            # 缩短版引文可能也是另一指标的后缀。只认比较逗号后从指标全名开始的唯一原句。
            quote = match["claim"]
            contextual = [m.start() + 1 for m in re.finditer(rf"[,，]{re.escape(quote)}", text)]
            if contextual == [match.start("claim")] and any(
                p == page and _compact(q).rstrip("。") == quote for p, q in _ai_quotes(ai)
            ):
                positions.add((page, begin))
    if len(positions) == 1:
        page, begin = positions.pop()
        return {"page": page, "source_offset": begin, "metric": metric, "report_year": year,
                "prior_year": year - 1, "current": str(current), "change": str(change),
                "declared_percent": str(declared), "recomputed_percent": format(recomputed, ".2f"),
                "suggestion": f"请核对第 {page} 页的本年金额、同比增减额与声明比例，并按底稿统一。"}
    return None


def _cell_text(pdf, page, bbox):
    try:
        return pdf.pages[page - 1].crop(tuple(bbox)).extract_text() or ""
    except (TypeError, ValueError, IndexError):
        return ""


def _cross_table_sections(ai):
    loc = ai.get("location") or {}
    return [_compact(_claim(ai, "table_or_section")), _compact(loc.get("table_or_section")), *(
        _compact(ref.get("table_or_section")) for ref in loc.get("evidence_pairs") or [] if isinstance(ref, dict)
    )]


def _mentions_san_gong_comparison(ai):
    scope = "|".join([_compact(_claim(ai, "check")), *_cross_table_sections(ai)])
    return "三公" in scope and any(term in scope for term in ("基本支出", "跨表", "费用明细", "经济分类"))


def _unresolved_note(ai, kind, rules, bound_pages, year, page_count):
    cited = sorted({page for page, quote in _ai_quotes(ai)
                    if type(page) is int and 1 <= page <= page_count and quote})
    where = "请核对 AI 引用的第 " + "、".join(map(str, cited)) + " 页。" if cited else ""
    if kind == "cross_table" and _mentions_san_gong_comparison(ai):
        if len(bound_pages) < 2:
            return where + "AI 引文未能定位至双方原表，请补核没有原文引文的一侧。"
        return where + "请在基本支出表核对经济科目，并在三公表核对该分项的决算数列。"
    if kind == "report_year" and _year_claim(_claim(ai, "actual")) and _year_claim(_claim(ai, "expected")) == year:
        return where + "请对照封面年度与编制范围原句，确认两条发现是否指向同一处年份。"
    if kind == "year_on_year" and re.search("同比|增减|增幅|降幅|增长|下降", _compact(_claim(ai, "check"))):
        actual = re.fullmatch(rf"({_NUMBER})%", _compact(_claim(ai, "actual")))
        if actual and any(_number((rule.get("location") or {}).get("declared_percent")) == _number(actual[1])
                          for rule in rules):
            return where + "请核对同比说明所属章节、指标和原句中的本期数、增减额及比例。"
    return None


def _matches_claimed_amount(text, value, component):
    # 金额可以独立出现；带说明时，说明中指定的科目也须匹配。列身份随后由原件表头核实。
    tokens = re.findall(rf"(?<![\d.,])([+\-−]?{_NUMBER})万元", text)
    if len(tokens) != 1 or _number(tokens[0]) != value:
        return False
    return bool(re.fullmatch(rf"{_NUMBER}万元", text) or re.search(component, text))


def _three_public_column_matches(page, bbox, component):
    x = (bbox[0] + bbox[2]) / 2
    y = (bbox[1] + bbox[3]) / 2
    # 规则记录的指标也需要用原件复验。同一行往往有多个分项的决算数都为零。
    for table in page.find_tables():
        if not any(left < x < right and top < y < bottom for left, top, right, bottom in table.cells):
            continue
        above = sorted((cell for cell in table.cells if cell[0] < x < cell[2] and cell[3] <= y),
                       key=lambda cell: cell[3], reverse=True)
        if len(above) < 2:
            return False
        leaf, subject = (_compact(page.crop(cell).extract_text()) for cell in above[:2])
        return leaf == "决算数" and bool(re.fullmatch(component, subject))
    # 无框线时，仅接受同列能完整读到的分项名称及紧邻其下的决算数表头。
    header = page.crop((bbox[0], 0, bbox[2], bbox[1])).extract_text() or ""
    lines = [_compact(line) for line in header.splitlines() if line.strip()]
    return bool(lines and lines[-1] == "决算数" and
                any(re.fullmatch(component, "".join(lines[start:-1])) for start in range(len(lines) - 1)))


def _cross_table(rule, ai, year, bounds, pages, digest, pdf):
    loc = rule.get("location") or {}
    from src.engine.rules_v33 import _SAN_GONG_ECON_CODES_2025, _SAN_GONG_ECON_ITEM_SPECS

    indicator = loc.get("san_gong_item")
    spec = next((spec for spec in _SAN_GONG_ECON_ITEM_SPECS if spec[0] == indicator), None)
    if not spec or loc.get("fiscal_year") != year or loc.get("unit") != "万元":
        return None
    _, label, aliases, default_code = spec
    econ_code = loc.get("code")
    if econ_code not in {default_code, _SAN_GONG_ECON_CODES_2025.get(indicator)} or not econ_code:
        return None
    component = "(?:" + "|".join(re.escape(_compact(name)) for name in (label, *aliases)) + ")"
    claimed = _claim(ai, "actual")
    if isinstance(claimed, str) and claimed.startswith("{") and len(claimed) < 4096:
        # 历史序列化把模型的键值对转成了 Python 字面量。
        try:
            claimed = ast.literal_eval(claimed)
        except (ValueError, SyntaxError, RecursionError):
            return None
    if isinstance(claimed, dict):
        amounts = {_compact(key): _compact(value) for key, value in claimed.items()}
        basic, three = amounts.get(_compact(_BASIC), ""), amounts.get(_compact(_THREE), "")
        if set(amounts) != {_compact(_BASIC), _compact(_THREE)}:
            return None
    else:
        basic, three = _compact(claimed), _compact(_claim(ai, "expected"))
    values = (_number(loc.get("basic_amount")), _number(loc.get("three_public_amount")))
    if None in values or values[0] <= values[1]:
        return None
    sections = "|".join(_cross_table_sections(ai))
    # 三公表把购置费和运行维护费置于同一合并表头下。只在分项已点明时忽略引用位置中的父标题。
    vehicle_parent = r"公务用车购置及运行(?:维护)?费"
    if indicator in {"vehicle_purchase", "vehicle_operation"} and re.search(component, re.sub(vehicle_parent, "", sections)):
        sections = re.sub(vehicle_parent, "", sections)
    scope = "|".join([_compact(_claim(ai, "check")), sections, basic, three])
    # 一般公共预算是资金来源。显式比较预算列、合计或另一分项时，即使数额一样也不归并。
    if "预算" in scope.replace("一般公共预算", "") or re.search(r"合计|总计|总额|小计", scope):
        return None
    for other, name, other_aliases, _ in _SAN_GONG_ECON_ITEM_SPECS:
        if other != indicator and any(_compact(term) in scope for term in (name, *other_aliases)):
            return None
    if basic or three:
        if not (_matches_claimed_amount(basic, values[0], component)
                and _matches_claimed_amount(three, values[1], component)):
            return None

    refs = []
    for code, subject, column, value in zip(
        ("FIN_06_basic_expenditure", "FIN_07_three_public"), (econ_code, "total"), ("total_actual", indicator), values,
        strict=True,
    ):
        matches = [ref for ref in rule.get("evidence") or []
                   if ref.get("table_code") == code and ref.get("subject_code") == subject
                   and ref.get("indicator") == column and ref.get("verification_status") == "verified"
                   and ref.get("location_level") == "exact_cell" and ref.get("source_cell_id")
                   and ref.get("file_hash") == digest and _number(ref.get("current_value")) == value]
        if len(matches) != 1:
            return None
        ref = matches[0]
        page, bbox = ref.get("physical_page"), ref.get("bbox")
        if type(page) is not int or not 1 <= page <= len(pages) or not bbox or len(bbox) != 4:
            return None
        if _number(_compact(_cell_text(pdf, page, bbox))) != value:
            return None
        # 用已绑定格子的窄列重新读取其上方原件，决算数和相邻的预算数各自定位。
        header = _compact(_cell_text(pdf, page, [bbox[0], 0, bbox[2], bbox[1]]))
        if "决算数" not in header or "预算数" in header:
            return None
        refs.append(ref)

    basic_page, three_page = (ref["physical_page"] for ref in refs)
    if basic_page == three_page or _compact(_BASIC) not in _compact(pages[basic_page - 1]):
        return None
    if _compact(_THREE) not in _compact(pages[three_page - 1]):
        return None
    # 三公表的运行维护费也可印作“公务用车运行费”，基本支出表仍按经济科目名称核验。
    three_component = f"(?:{component}|公务用车运行费)" if indicator == "vehicle_operation" else component
    if not _three_public_column_matches(pdf.pages[three_page - 1], refs[1]["bbox"], three_component):
        return None
    cell = refs[0]["bbox"]
    pdf_page = pdf.pages[basic_page - 1]
    code_hits = [hit for hit in pdf_page.search(rf"(?<!\d){econ_code}(?!\d)") or []
                 if cell[1] <= (hit["top"] + hit["bottom"]) / 2 <= cell[3] and hit["x1"] < cell[0]]
    if len(code_hits) != 1:
        return None
    row_label = _compact(pdf_page.within_bbox((code_hits[0]["x1"], cell[1], cell[0], cell[3])).extract_text())
    if not re.fullmatch(component, row_label):
        return None
    row_amount = re.escape(_compact(refs[0].get("quote") or refs[0].get("current_value")))

    def has_explicit_code(quote):
        if not isinstance(quote, str):
            return False
        split = re.split(rf"(?<!\d){econ_code}(?!\d)", quote)
        return len(split) == 2 and bool(re.match(rf"(?:{component})?{row_amount}(?![\d.])", _compact(split[1])))

    # AI 可能只引用同一行的科目编码和金额，科目全名由原件的对应名称列核验。
    basic_seen = any(page == basic_page and has_explicit_code(quote) for page, quote in _ai_quotes(ai))
    if any(ref.get("page") == three_page and "预算数" in _compact(ref.get("table_or_section"))
           for ref in (ai.get("location") or {}).get("evidence_pairs") or []):
        return None
    # 表头/整行引文要覆盖已核验目标格所在原文行。重复的零值由列身份裁决。
    three_row = _compact(_cell_text(pdf, three_page, [0, refs[1]["bbox"][1],
                           pdf.pages[three_page - 1].width, refs[1]["bbox"][3]]))
    three_seen = bool(three_row and any(ref["physical_page"] == three_page and three_row in _compact(ref["quote"])
                                       for ref in bounds))
    if not basic_seen or not three_seen:
        return None
    return {"cells": [{key: ref[key] for key in ("source_cell_id", "physical_page", "table_code",
                         "subject_code", "indicator", "current_value")} for ref in refs],
            "report_year": year,
            "message": f"第 {basic_page} 页 {values[0]:,.2f} 万元高于第 {three_page} 页同项决算数 {values[1]:,.2f} 万元，请核对底稿。",
            "suggestion": "请核对两张表的原始底稿及统计口径，再更正有误的披露或补充口径说明。"}


def _verified_facts(rule, ai, relation, digest):
    facts = set(relation.get("fact_ids") or [])
    if not facts or set(rule.get("fact_ids") or []) != facts or set(ai.get("fact_ids") or []) != facts:
        return False
    if not relation.get("check_relation_id") or set(relation.get("conflict_reasons") or []) - {"severity-mismatch"}:
        return False
    for finding in (rule, ai):
        refs = [ref for ref in finding.get("evidence") or []
                if ref.get("verification_status") == "verified" and ref.get("file_hash") == digest
                and ref.get("location_level") in {"exact_span", "exact_cell"}]
        if not refs or not facts.issubset({str(ref.get("fact_uid") or ref.get("fact_id")) for ref in refs}):
            return False
    return True


def _verified_rule(item):
    verification = item.get("evidence_verification") or {}
    return (item.get("severity") not in {"info", "manual_review"}
            and item.get("evidence_status") in {"complete", "verified"}
            and verification.get("status") == "verified"
            and verification.get("source_identity_complete") is True)


def _class_share_amount(rule, ai, year, bounds, pages, digest, pdf):
    from src.engine.final_remediation_rules import CLASS_CODES, GENERAL_TABLE, general_table_amounts
    from src.engine.rules_v33 import build_document
    from src.services.pdf_page_extract import extract_tables_from_page

    location = rule.get("location") or {}
    components = location.get("components") or []
    if (len(components) != 1 or location.get("fund_scope") != "general_public"
            or location.get("fiscal_year") != year):
        return None
    component = components[0]
    if component.get("action") != "correct_amount_keep_percent":
        return None
    name = component["name"]
    code = CLASS_CODES.get(name)
    actual = _number(component["text_amount_wan"])
    expected = _number(component["table_amount_wan"])
    percent = _number(component["text_percent"])
    if code is None or actual is None or expected is None or percent is None or expected == actual:
        return None

    def wan_claim(key):
        match = re.fullmatch(rf"({_NUMBER})万元(?:\(模型判断\))?", _compact(_claim(ai, key)))
        return _number(match[1]) if match else None

    if (wan_claim("actual"), wan_claim("expected"), wan_claim("difference")) != (actual, expected, abs(actual - expected)):
        return None
    suggestion = _compact(ai.get("suggestion"))
    # 只吸收明确的同值金额修改。“核对占比”可保留为来源说明，改占比是另一动作。
    if (not re.fullmatch(
            rf"该金额与{GENERAL_TABLE}中{re.escape(name)}{_NUMBER}万元不一致[,，]"
            rf"(?:疑应为|应为|应改为){_NUMBER}万元[,，]请核对金额(?:及占比)?[。.]?", suggestion)
            or any(_number(value) != expected for value in re.findall(rf"({_NUMBER})万元", suggestion))):
        return None
    claim_pattern = re.compile(rf"{re.escape(name)}\(类\)({_NUMBER})万元,占({_NUMBER})%")
    original_candidates = []
    for page, start, quote, offsets in _verified_spans(rule, pages, digest):
        for match in claim_pattern.finditer(quote):
            if (_number(match[1]), _number(match[2])) != (actual, percent):
                continue
            end = match.start(2) - len(",占")
            begin, stop = start + offsets[match.start()], start + offsets[end - 1] + 1
            if any(_within(bound, page, begin, stop) for bound in bounds):
                original_candidates.append((page, begin, stop))
    if len(set(original_candidates)) != 1:
        return None
    page, begin, stop = original_candidates[0]
    row_pattern = re.compile(rf"{code}\s+{re.escape(name)}\s+({_NUMBER})(?:\s+{_NUMBER})*")
    row_matches = (row_pattern.fullmatch(re.sub(r"[ \t]+", " ", ref["quote"]).strip()) for ref in bounds)
    if not any(match and _number(match[1]) == expected for match in row_matches):
        return None
    # AI 引用可能抄错表名。最终金额依据重新取一般公共预算支出决算表，
    # AI 的原页仍保留在来源证据中，收入表镜像不能代替支出表取数。
    verified_table_pages = {p for p, _, quote, _ in _verified_spans(rule, pages, digest)
                            if quote.startswith(code + name) or quote.startswith("合计")}
    page_tables = [extract_tables_from_page(pdf.pages[i - 1]) if i in verified_table_pages else []
                   for i in range(1, len(pages) + 1)]
    tables = general_table_amounts(build_document("", pages, page_tables, 0))
    table_value, table_ref = tables.get(code, (None, None))
    total, total_ref = tables.get("total", (None, None))
    if (table_value != expected or total is None or total <= 0 or
            total != _number(location.get("table_total_wan")) or total != _number(location.get("text_total_wan"))
            or not table_ref or not total_ref
            or abs(table_value * 100 / total - percent) > Decimal(".1")):
        return None
    return {"page": page, "source_span": [begin, stop], "subject_code": code, "subject_name": name,
            "fund_scope": "general_public", "table_ref": table_ref, "total_ref": total_ref,
            "actual_wan": str(actual), "expected_wan": str(expected), "percent": str(percent),
            "suggestion": f"将第{page}页{name}金额{actual}万元改为{expected}万元，保留{percent}%。"}


def _verified_text_edit(rule, ai, bounds, pages, digest):
    edit = (rule.get("location") or {}).get("remediation_edit") or {}
    original, replacement = (_compact(edit.get(field)) for field in ("original", "replacement"))
    if len(original) < 3 or not replacement:
        return None
    expected = _compact(_claim(ai, "expected"))
    advice = str(ai.get("suggestion") or "")
    proposed = {expected} if expected else set(
        _compact(value) for value in re.findall(
            r"""(?:改为|应为|更正为|修正为)[“"‘']([^”"’']+)""", advice
        )
    )
    if not proposed:
        return None

    # 模型可能只引用需改的词头，规则则包含核词语境。核对同一原页字符上的
    # 最小变化和替换结果，不能按包含关系把该句的其他意见并进来。
    prefix = 0
    while prefix < min(len(original), len(replacement)) and original[prefix] == replacement[prefix]:
        prefix += 1
    suffix = 0
    while (suffix < min(len(original), len(replacement)) - prefix
           and original[-1 - suffix] == replacement[-1 - suffix]):
        suffix += 1
    original_change_end = len(original) - suffix
    replacement_change_end = len(replacement) - suffix
    for page, offset, quote, offsets in _verified_spans(rule, pages, digest):
        if page != (rule.get("page_number") or (rule.get("location") or {}).get("page")):
            continue
        positions = list(re.finditer(re.escape(original), quote))
        if len(positions) != 1:
            continue
        base = positions[0].start()
        for left in range(prefix + 1):
            for right in range(original_change_end, len(original) + 1):
                if right - left < 3 or replacement[left:replacement_change_end + right - original_change_end] not in proposed:
                    continue
                begin, end = offset + offsets[base + left], offset + offsets[base + right - 1] + 1
                if any(_within(bound, page, begin, end) for bound in bounds):
                    return {"page": page, "original": original, "replacement": replacement,
                            "message": rule.get("message"), "suggestion": f"将“{original}”改为“{replacement}”。"}
    return None


def _group_ai_ids(group):
    return group.get("ai_ids") or [group["ai_id"]]


def _make_group(payload, digest, rid, ai_ids, kind, proof, bound_by_ai):
    identity = [POLICY, payload.get("job_id"), payload["analysis_revision"], digest, rid, ai_ids[0]]
    issue_id = "review-group-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]
    group = {"id": issue_id, "rule_id": rid, "ai_id": ai_ids[0], "kind": kind, "proof": proof,
             "ai_quotes": list(bound_by_ai.get(ai_ids[0], {}).values())}
    if len(ai_ids) > 1:
        group["ai_ids"] = ai_ids
        group["ai_quotes_by_id"] = {aid: list(bound_by_ai.get(aid, {}).values()) for aid in ai_ids}
    return group


def compile_grouping(payload, source_pdf: Path, *, class_share_only=False):
    """读取同一份 PDF 和已保存的结果。返回提案，不修改原件或分析结果。"""
    import pdfplumber

    result = payload.get("result") or {}
    if payload.get("report_kind") != "final" or not payload.get("analysis_revision"):
        return None
    year = payload.get("report_year") or payload.get("fiscal_year")
    if type(year) is not int:
        return None
    merged = result.get("merged") or {}
    rule_ids = set(merged.get("merged_ids") or [])
    ai_items = {item["id"]: item for item in result.get("ai_findings") or [] if item.get("id")}
    rules = {item["id"]: item for item in result.get("rule_findings") or [] if item.get("id") in rule_ids and _verified_rule(item)}
    if class_share_only:
        rules = {uid: rule for uid, rule in rules.items() if rule.get("rule_id") == "N-03"}
    if not ai_items or not rules:
        return None
    rules_by_kind = {kind: [] for kind in _KIND_BY_RULE.values()}
    for rule in rules.values():
        kind = _KIND_BY_RULE.get(rule.get("rule_id"))
        if kind:
            rules_by_kind[kind].append(rule)
    digest = hashlib.sha256(source_pdf.read_bytes()).hexdigest()
    proposals, bound_by_ai = {}, {}
    with pdfplumber.open(source_pdf) as pdf:
        pages = [page.extract_text() or "" for page in pdf.pages]
        for aid, ai in ai_items.items():
            if any(ref.get("file_hash") not in (None, "", digest) for ref in ai.get("evidence") or []):
                continue
            kind = _ai_review_kind(ai)
            bounds = list(_bound_quotes(ai, pages, digest, min_chars=3 if kind == "proofed_text_edit" else 8))
            bound_by_ai[aid] = {ref["source_block_id"]: ref for ref in bounds}
            for rule in rules_by_kind.get(kind, []):
                if kind == "report_year":
                    proof = _report_year(rule, ai, year, bounds, pages, digest)
                elif kind == "cross_table":
                    proof = _cross_table(rule, ai, year, bounds, pages, digest, pdf)
                elif kind == "year_on_year":
                    proof = _year_on_year(rule, ai, year, bounds, pages, digest)
                elif kind == "proofed_text_edit":
                    proof = _verified_text_edit(rule, ai, bounds, pages, digest)
                else:
                    continue
                if proof:
                    proposals[(rule["id"], aid)] = (kind, proof)
            if kind == "cross_table":
                for rule in rules_by_kind["class_share_amount"]:
                    proof = _class_share_amount(rule, ai, year, bounds, pages, digest, pdf)
                    if proof:
                        proposals[(rule["id"], aid)] = ("class_share_amount", proof)
        for relation in merged.get("relations") or []:
            if class_share_only:
                break
            rule_refs, ai_refs = relation.get("rule_issue_ids") or [], relation.get("ai_issue_ids") or []
            if relation.get("status") not in {"agreement", "conflict"} or len(rule_refs) != 1 or len(ai_refs) != 1:
                continue
            rid, aid = rule_refs[0], ai_refs[0]
            if rid in rules and aid in ai_items and _verified_facts(rules[rid], ai_items[aid], relation, digest):
                proposals.setdefault((rid, aid), ("fact_relation", {"check_relation_id": relation["check_relation_id"],
                                                                     "fact_ids": relation["fact_ids"]}))

    counts = Counter(item_id for pair in proposals for item_id in pair)
    groups = []
    proved_edits = {}
    for (rid, aid), (kind, proof) in sorted(proposals.items()):
        if counts[aid] != 1:
            continue
        if kind == "proofed_text_edit":
            if rid not in proved_edits:
                proved_edits[rid] = (proof, [])
            proved_edits[rid][1].append(aid)
            continue
        if counts[rid] == 1:
            groups.append(_make_group(payload, digest, rid, [aid], kind, proof, bound_by_ai))
    for rid, (proof, candidate_ids) in sorted(proved_edits.items()):
        groups.append(_make_group(payload, digest, rid, candidate_ids, "proofed_text_edit", proof, bound_by_ai))
    used = {aid for group in groups for aid in _group_ai_ids(group)}
    unresolved = {}
    for aid, refs in bound_by_ai.items():
        if aid in used:
            continue
        ai = ai_items[aid]
        kind = _ai_review_kind(ai)
        relevant = rules_by_kind.get(kind)
        if relevant:
            bound_pages = {ref["physical_page"] for ref in refs.values()}
            note = _unresolved_note(ai, kind, relevant, bound_pages, year, len(pages))
            if note:
                unresolved[aid] = note
    # 旧版本可能只留有待核提示。一次有效的空提案也需要发布，才能清掉已失效的提示。
    if not groups and not unresolved and not payload.get(MAP_KEY):
        return None
    return {"policy": POLICY, "job_id": payload.get("job_id"),
            "analysis_revision": payload["analysis_revision"], "file_hash": digest,
            "groups": groups, "unresolved": unresolved, "matcher_version": MATCHER_VERSION, "created_at": datetime.now(timezone.utc).isoformat()}


GROUP_DIRECTORY = ".review-source-groups"


def grouping_path(job_dir, revision):
    if isinstance(revision, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", revision):
        return job_dir / GROUP_DIRECTORY / (revision + ".json")
    return None


def attach_grouping(job_dir, payload, *, as_of=None):
    """从独立侧车装载已启用映射；关闭新归类时仍保留既有问题身份。"""
    path = grouping_path(job_dir, payload.get("analysis_revision"))
    if path is None:
        return payload
    try:
        grouping = json.loads(path.read_text())
    except FileNotFoundError:
        return payload
    checksum = payload.get("checksum")
    if (grouping.get("job_id") != job_dir.name or grouping.get("analysis_revision") != payload.get("analysis_revision")
            or grouping.get("policy") != POLICY
            or (re.fullmatch(r"[0-9a-f]{64}", str(checksum or "")) and checksum != grouping.get("file_hash"))):
        raise ValueError("invalid review source grouping identity")
    if as_of and datetime.fromisoformat(grouping["created_at"]) > datetime.fromisoformat(str(as_of).replace("Z", "+00:00")):
        embedded = payload.get(MAP_KEY)
        if embedded and embedded.get("class_share_only"):
            return payload
        return {key: value for key, value in payload.items() if key != MAP_KEY}
    return {**payload, MAP_KEY: grouping}


def group_findings(result, grouping):
    """将两条来源投影成一条复核记录。原始发现仍由原结果桶提供。"""
    if not grouping:
        return {}
    rules = {item.get("id"): item for item in result.get("rule_findings") or []}
    ai = {item.get("id"): item for item in result.get("ai_findings") or []}
    findings = {}
    for group in grouping.get("groups") or []:
        rule = rules.get(group["rule_id"])
        candidates = [ai.get(aid) for aid in _group_ai_ids(group)]
        if rule is None or any(item is None for item in candidates):
            raise ValueError("review source grouping no longer matches analysis findings")
        proof = group["proof"]
        members = list(dict.fromkeys([rule["id"], *(item["id"] for item in candidates),
                                      *((rule.get("location") or {}).get("merged_issue_ids") or [])]))
        source_details = [
            {"id": item["id"], "source": item.get("source"), "rule_id": item.get("rule_id"),
             "severity": item.get("severity"), "title": item.get("title"), "message": item.get("message"),
             "suggestion": item.get("suggestion"),
             "evidence": ((group.get("ai_quotes_by_id") or {}).get(item["id"]) or group.get("ai_quotes"))
             if item is not rule else item.get("evidence")}
            for item in (rule, *candidates)
        ]
        message = proof.get("message") or rule.get("message")
        location = rule.get("location") or {}
        if group["kind"] == "cross_table":
            titles = {"FIN_06_basic_expenditure": (_BASIC, "基本支出决算数"),
                      "FIN_07_three_public": (_THREE, "三公经费同项决算数")}
            refs = []
            for ref in location.get("table_refs") or []:
                title = titles.get(ref.get("table_code") or ref.get("table"))
                refs.append({**ref, "table": title[0], "role": title[1]} if title else ref)
            location = {**location, "table_refs": refs}
        findings[group["id"]] = {
            **rule, "location": location, "id": group["id"], "member_issue_ids": members,
            "message": message, "suggestion": proof.get("suggestion") or rule.get("suggestion"),
            "display": {**(rule.get("display") or {}), "summary": rule.get("title"), "detail_lines": [message]},
            "common_source_details": source_details, "grouping_proof": {"kind": group["kind"], **proof},
            "review_issue_number": "G-" + group["id"].removeprefix("review-group-")[:10].upper(),
        }
    return findings


def grouped_result(result, grouping):
    findings = group_findings(result, grouping)
    if not findings:
        return result
    replaced = {group["rule_id"]: findings[group["id"]] for group in grouping["groups"]}
    consumed = {aid for group in grouping["groups"] for aid in _group_ai_ids(group)}
    merged = dict(result.get("merged") or {})
    for key in ("merged_ids", "candidate_issue_ids", "manual_review_issue_ids"):
        if key in merged:
            merged[key] = [replaced.get(iid, {}).get("id", iid) for iid in merged[key] if iid not in consumed]
    # 已由问题卡呈现的意见分歧不生成额外的人工待办。
    merged["conflicts"] = [conflict for conflict in merged.get("conflicts") or []
                           if conflict.get("ai_issue") not in consumed]
    return {
        **result, "merged": merged,
        "rule_findings": [replaced.get(item["id"], item) for item in result.get("rule_findings") or []],
        "ai_findings": [item for item in result.get("ai_findings") or [] if item["id"] not in consumed],
    }


def _decision_generation(state, job_id):
    return tuple((event.get("event_id"), event.get("updated_at")) for event in state["decision_events"]
                 if event.get("job_id") == job_id)


async def prepare_current_grouping(job_id, *, publish=False):
    """按材料启用归类。生成在锁外，发布依槽位锁、工作流锁的现有顺序复核。"""
    import asyncio
    import os

    from api import material_access, runtime
    from src.services import issue_workflow_store as workflow
    from src.services import review_context_query, review_session_store

    job_dir = runtime.resolve_job_dir(job_id)

    def load():
        return runtime.get_job_status_payload(job_id, include_review_report=False, apply_issue_filters=False,
                                              enrich_pdf=False, copy_result=False)

    with workflow._state_lock():
        workflow_state = workflow._read_state()
        generation = _decision_generation(workflow_state, job_id)
        initial = load()
    existing = initial.get(MAP_KEY)
    if existing and existing.get("matcher_version") == MATCHER_VERSION and not existing.get("class_share_only"):
        return {"status": "already_published", "grouping": existing}
    if initial.get("status") not in runtime.TERMINAL_ANALYSIS_STATUSES:
        return {"status": "analysis_not_ready"}
    pdf = runtime.find_first_pdf(job_dir)
    if pdf is None:
        return {"status": "source_pdf_unavailable"}

    def source_identity():
        source = pdf.stat()
        # 核对原件是否被替换或修改。读取原件本身可能更新访问时间。
        return source.st_dev, source.st_ino, source.st_size, source.st_mtime_ns, source.st_ctime_ns

    source_stat = source_identity()
    grouping = await asyncio.to_thread(compile_grouping, initial, pdf)
    if existing:
        if grouping is None or existing.get("file_hash") != grouping["file_hash"]:
            return {"status": "already_published", "grouping": existing}
        # 升级未结任务时仅补充不冲突的新组，已生效的 ID 和归类证据保留。
        members = {uid for item in existing["groups"] for uid in [item["rule_id"], *_group_ai_ids(item)]}
        added = [item for item in grouping["groups"]
                 if not members.intersection([item["rule_id"], *_group_ai_ids(item)])]
        grouping = {**existing, "groups": [*existing["groups"], *added], "class_share_only": False,
                    "unresolved": {key: value for key, value in grouping["unresolved"].items() if key not in members},
                    "matcher_version": MATCHER_VERSION}
    if not grouping or not publish:
        return {"status": "proposed" if grouping else "no_groups", "grouping": grouping}

    def publish_current():
        with workflow._state_lock():
            state = workflow._read_state()
            latest = load()
            latest_grouping = latest.get(MAP_KEY)
            if latest_grouping != existing:
                if latest_grouping and latest_grouping.get("matcher_version") == MATCHER_VERSION:
                    return {"status": "already_published", "grouping": latest_grouping}
                return {"status": "basis_changed"}
            if (latest.get("analysis_revision") != grouping["analysis_revision"]
                    or latest.get("status") not in runtime.TERMINAL_ANALYSIS_STATUSES
                    or latest.get("result") != initial.get("result")
                    or _decision_generation(state, job_id) != generation or source_identity() != source_stat):
                return {"status": "basis_changed"}
            if latest.get("review_status") == "completed" or job_id in state["review_locks"]:
                return {"status": "review_completed"}
            path = grouping_path(job_dir, grouping["analysis_revision"])
            if path is None:
                return {"status": "invalid_analysis_revision"}
            timestamp = datetime.now(timezone.utc).isoformat()
            if existing:
                grouping["updated_at"] = timestamp
            else:
                grouping["created_at"] = timestamp
            path.parent.mkdir(exist_ok=True)
            runtime.write_json_file(path, grouping)
            runtime.invalidate_job_summary_cache(job_id)
            workflow._invalidate_worklist_cache_best_effort([job_id])
            return {"status": "published", "grouping": grouping}

    if not os.getenv("DATABASE_URL"):
        return await asyncio.to_thread(publish_current)

    async def guarded_publish(conn):
        link = await review_context_query.resolve_slot_link_for_job(conn, job_id)
        if link is None:
            return {"status": "review_context_unavailable"}
        async with conn.transaction():
            if not await review_session_store.lock_slot_row(conn, link.slot_id):
                return {"status": "review_context_unavailable"}
            slot = await review_context_query.load_slot_row_for_review(conn, link.slot_id)
            if slot is None or slot.get("current_document_version_id") != link.document_version_id:
                return {"status": "basis_changed"}
            analysis = await review_context_query.resolve_current_analysis(conn, slot)
            if (not analysis.completed or analysis.job_uuid != job_id
                    or (analysis.result_row or {}).get("current_fact_revision_id") != grouping["analysis_revision"]
                    or (analysis.result_row or {}).get("file_hash") != grouping["file_hash"]):
                return {"status": "basis_changed"}
            basis = review_session_store.build_analysis_basis_token(job_id, analysis.analysis_revision)
            if await review_session_store.get_latest_completed_session(conn, link.slot_id, basis_token=basis):
                return {"status": "review_completed"}
            grouping["document_version_id"] = link.document_version_id
            return await asyncio.to_thread(publish_current)

    return await material_access.with_connection(guarded_publish)
