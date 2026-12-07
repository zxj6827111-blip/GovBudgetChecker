"""有原表或已核定词条支撑的决算文字检查。"""
from __future__ import annotations

import re
from collections import defaultdict

from .checklist_support import compact, subject_scope
from .rules_v33 import ALL_RULES, Document, Issue, Rule, normalize_text
from src.services.fiscal_table_rules import ECONOMIC_CODES

#: 全国经济分类规范名，仅用于识别“表行短名 + 费=规范名”的取数截断，不作为判错依据。
_KNOWN_ECONOMIC_NAMES = frozenset(ECONOMIC_CODES.values())
_KNOWN_ECONOMIC_KEYS = {normalize_text(name): name for name in _KNOWN_ECONOMIC_NAMES}
_WRAPPED_ECON_CLASS_CELL = {"1\n30": "301", "2\n30": "302", "30\n1": "301", "30\n2": "302", "31\n0": "310"}
_CELL_GLUE_PREFIX_RE = re.compile(r"^(?:护费|支出|费用|补助|保险缴费|缴费|费|用)")

# 仅列主方案已经给出纠字依据的词形。候选词频不参与判定。
_SUBJECT_VARIANTS = {
    "业务委托费": "委托业务费",
    "公务车运行维护费": "公务用车运行维护费",
    "公务用车运行和维护费": "公务用车运行维护费",
    "其他社会保险缴费": "其他社会保障缴费",
    "其他商品服务支出": "其他商品和服务支出",
    "其他交通费": "其他交通费用",
    "事业单离退休": "事业单位离退休",
    "维护费": "维修（护）费",
    "专业材料费": "专用材料费",
    "办公设备购置费": "办公设备购置",
    "专用设备购置费": "专用设备购置",
    "职工基本医疗补助缴费": "职工基本医疗保险缴费",
}
_SUBJECT_VARIANT_KEYS = {normalize_text(k): v for k, v in _SUBJECT_VARIANTS.items()}
# 费用/费也是规范名称的有机部分（“因公出国（境）费用”）；只在同段唯一
# 候选时用于定位，逐字比对仍按原文报告差异。
_SUFFIX = re.compile(r"(?:预算支出|决算支出|支出决算|支出|预算|决算|费用|费)$")


def _bind_stem(value):
    """逐层剥离规范后缀，供“其他交通费用支出”这类多一层后缀的定位使用。"""
    key = normalize_text(value)
    while True:
        stripped = _SUFFIX.sub("", key)
        if stripped == key:
            return key
        key = stripped
_BASIC = re.compile(r"六、一般公共预算(?:财政拨款)?基本支出决算情况说明")
_NEXT = re.compile(r"七、(?:财政拨款)?[“\"]?三公")
_ENUM = re.compile(r"(?:主要包括|包括)[:：](?P<items>[^。；;]{2,1200})")
_SEP = re.compile(r"[、,]|以及|和(?=其他)")
_DEPT_NO_UNITS = re.compile(r"无所属(?:预算)?单位|无下属(?:预算)?单位|无纳入编报范围的下属单位")
_CITATION = re.compile(r"《[^《》]{0,100}》")
_VEHICLE_OPERATION = "公务用车运行维护费"
_PUBLIC_EXPENSE_ENUM = re.compile(
    r"(?:^|[。；;,:])公用经费(?:为)?[\d,.]+(?:亿元|万元|元),?(?:主要包括|包括):[^。；;]*$"
)
_THREE_PUBLIC_DETAIL = re.compile(r"\(二\)[“\"]?三公[”\"]?经费财政拨款支出决算具体情况说明[。:]?")
_THREE_PUBLIC_END = re.compile(r"[八九十]、")
_THREE_PUBLIC_AMOUNT = re.compile(
    r"(?:三公[”\"]?经费财政拨款|公务用车(?:购置及)?运行(?:和)?维护费?)支出(?:决算(?:数)?)?(?:为)?"
    r"(?P<amount>[\d,.]+)(?P<unit>亿元|万元|元)"
)


def _vehicle_non_expenditure(doc, text, section, enum_start, term_start, table_ref, code):
    from .final_remediation_rules import amount, cover_year
    from .native_empty_operands import verified_blank_zero_by_code

    if (code != "30231" or section is None
            or not _PUBLIC_EXPENSE_ENUM.search(text.compact[max(0, enum_start - 80):term_start])):
        return None, []
    if table_ref["page"] >= text.refs(term_start, term_start + 1, "实际开支枚举")[0]["page"]:
        return None, []
    blank = verified_blank_zero_by_code(doc, "FIN_06_basic_expenditure", table_ref["page"], code)
    if not blank or blank["presence"] != "blank" or blank["subject_name"] != _VEHICLE_OPERATION:
        return None, []

    # 只接受同一材料编报主体在本期三公说明中直接声明无财政拨款支出。
    year = cover_year(doc)
    cover = compact(doc.page_texts[0]) if year else ""
    owner = cover.split(str(year), 1)[0] if year else ""
    boundary = _THREE_PUBLIC_END.search(text.compact, section.end())
    end = boundary.start() if boundary else len(text.compact)
    detail = _THREE_PUBLIC_DETAIL.search(text.compact, section.end(), end)
    if not owner or not detail:
        return None, []
    if any(amount(match["amount"], match["unit"]) != 0
           for match in _THREE_PUBLIC_AMOUNT.finditer(text.compact, section.end(), end)):
        return None, []
    claim = re.compile(rf"(?:{re.escape(owner)}|本单位|本部门)(?:{year}年度?|本年度)"
                       r"无[“\"]?三公[”\"]?经费财政拨款支出。")
    match = claim.match(text.compact, detail.end(), end)
    if not match:
        return None, []
    return blank, text.refs(*match.span(), "同期三公经费无支出说明", unique_context=True)


def _economic_table_rows(row):
    """在标准 table_code_rows 基础上补充 T6 双栏折行类码（1\\n30 -> 301）与粘连尾字清理。"""
    from .checklist_content_rules import table_code_rows

    entries = []
    # 先跳过被“2\\n30 -> 230”等折行粘连导致的伪经济编码（合法经济类码仅 301/302/303/310）。
    for code, segments, name in table_code_rows(row):
        if code[:3] not in {"301", "302", "303", "310"}:
            continue
        entries.append((code, segments, name))
    raw_cells = [str(c or "").strip() for c in row]
    idx = 0
    seen_codes = {c for c, _, _ in entries}
    while idx < len(raw_cells):
        raw = raw_cells[idx]
        if raw in _WRAPPED_ECON_CLASS_CELL and idx + 2 < len(raw_cells):
            cls_code = _WRAPPED_ECON_CLASS_CELL[raw]
            sub = re.sub(r"\s+", "", raw_cells[idx + 1])
            name = re.sub(r"\s+", "", raw_cells[idx + 2])
            if re.fullmatch(r"\d{2}", sub) and name and re.search(r"[\u4e00-\u9fff]", name):
                full_code = cls_code + sub
                if full_code not in seen_codes:
                    entries.append((full_code, [cls_code, sub], name))
                    seen_codes.add(full_code)
                    idx += 3
                    continue
        idx += 1
    cleaned = []
    for code, segments, name in entries:
        # 双栏换行粘连了上一行尾字（如“护费其他交通费用”），去掉 1-3 字粘连前缀后精确匹配
        # 全国规范经济分类名时，还原为真实规范名（保留编码与定位，不把粘连串当表名）。
        norm = normalize_text(name)
        if norm not in _KNOWN_ECONOMIC_KEYS:
            m = _CELL_GLUE_PREFIX_RE.match(name)
            if m:
                rest = name[m.end():]
                if normalize_text(rest) in _KNOWN_ECONOMIC_KEYS:
                    name = rest
        cleaned.append((code, segments, name))
    return cleaned


class N07_SubjectSpelling(Rule):
    code, severity = "N-07", "warn"
    desc = "决算原表同一科目名称逐字比对"

    def apply(self, doc: Document) -> list[Issue]:
        from .checklist_content_rules import table_code_rows
        from .final_remediation_rules import VERSION, final_text, row_ref, usable_tables

        text = final_text(doc)
        economic = defaultdict(dict)
        mirrors = defaultdict(lambda: defaultdict(dict))
        truncated_economic = set()
        for page, kind, title, _, table in usable_tables(doc):
            row_names = []
            for row in table:
                entries = _economic_table_rows(row) if kind == "economic" else table_code_rows(row)
                if entries:
                    row_names.append("".join(name for _, _, name in entries))
                for code, segments, name in entries:
                    ref = row_ref(doc, page, segments, name)
                    if ref is not None:
                        target = economic[name] if kind == "economic" else mirrors[code][name]
                        target[(page, title, code)] = ref
            if kind == "economic":
                # 双栏经济分类表把“公务用车运行维护/费”拆到相邻两行时，短名只是
                # 取数截断；不能反过来判正文“公务用车运行维护费”多字。
                for left, right in zip(row_names, row_names[1:], strict=False):
                    if left and right.startswith("费") and not left.endswith("费"):
                        truncated_economic.add(left)
        # 表内名称保留原文（含全角括号）；匹配键去掉括号/空格等排版差异。
        economic_keys = {normalize_text(name) for name in economic}
        economic_by_key = {}
        for name, srcs in economic.items():
            key = normalize_text(name)
            if key not in economic_by_key or len(srcs) == 1:
                economic_by_key[key] = (name, srcs)
        known_economic_keys = {normalize_text(name) for name in _KNOWN_ECONOMIC_NAMES}

        issues = []
        for heading in _BASIC.finditer(text.compact):
            following = _NEXT.search(text.compact, heading.end())
            end = min(following.start() if following else len(text.compact), heading.end() + 2800)
            for clause in _ENUM.finditer(text.compact, heading.end(), end):
                start = clause.start("items")
                for part in [*_SEP.finditer(clause["items"]), None]:
                    stop = clause.start("items") + part.start() if part else clause.end("items")
                    term = text.compact[start:stop]
                    # 2026-12-07：支持“办公费 253.35 万元”这类带金额枚举项，剥离尾部金额后仅框定科目名。
                    amt_tail = re.match(
                        r"^(?P<name>[\u4e00-\u9fff()（）]{2,35}?)(?=\d[\d,]*(?:\.\d+)?(?:亿元|万元|元)$)",
                        term,
                    )
                    if amt_tail:
                        term = amt_tail.group("name")
                        term_stop = start + len(term)
                    else:
                        term_stop = stop
                    term_key = normalize_text(term)
                    if (term and term_key not in economic_keys
                            and re.fullmatch(r"[\u4e00-\u9fff()（）]{2,35}", term)):
                        expected = _SUBJECT_VARIANTS.get(term) or _SUBJECT_VARIANT_KEYS.get(term_key)
                        if expected is None and not term.endswith("等"):
                            stem = _bind_stem(term_key)
                            candidates = [
                                v for v in economic
                                if v not in truncated_economic
                                and normalize_text(v) in known_economic_keys
                                and _bind_stem(v) == stem
                            ]
                            if len(candidates) == 1:
                                candidate_key = normalize_text(candidates[0])
                                if candidate_key == term_key:
                                    candidates = []
                            expected = candidates[0] if len(candidates) == 1 else None
                        if expected is None and len(term_key) >= 4 and not term.endswith("等"):
                            # 漏字/多字（“其他商品服务支出”“办公设备购置费”）
                            # 只在同段表内候选唯一时定位；多候选一律不报。
                            from .native_final_disclosure import _is_near_subject_name_candidate
                            near = []
                            for candidate in economic:
                                if candidate in truncated_economic:
                                    continue
                                candidate_key = normalize_text(candidate)
                                # 只把全国规范经济分类名作为改法目标；表内截断短名
                                # （“职工基本医疗保险”“其他工资福利”）不反改正文。
                                if candidate_key not in known_economic_keys:
                                    continue
                                # 同名首二字是防止把“其他…”项名并到上级“商品和服务支出”
                                # 的关键；跨级前缀差异不是同科目漏字。
                                if term_key[:2] != candidate_key[:2]:
                                    continue
                                # 表名比正文短时不反推正文多字：多数是表单元格被抽断，
                                # “办公设备购置费”等已证词形在 _SUBJECT_VARIANTS 单独处理。
                                if len(candidate_key) < len(term_key):
                                    continue
                                if len(candidate_key) - len(term_key) > 1:
                                    continue
                                # 表名比正文长一个字时只接受词中插入（“其他商品服务支出”
                                # →“其他商品和服务支出”）；整词前缀更像正文合法简称。
                                if candidate_key.startswith(term_key) and candidate_key != term_key:
                                    continue
                                if not _is_near_subject_name_candidate(term_key, candidate_key):
                                    continue
                                near.append(candidate)
                            expected = near[0] if len(near) == 1 else None
                        sources = economic.get(expected) or {}
                        expected_actual = expected
                        if not sources and expected:
                            pair = economic_by_key.get(normalize_text(expected))
                            if pair:
                                expected_actual, sources = pair
                        if len(sources) == 1:
                            (_, _, code), source = next(iter(sources.items()))
                            zero, narrative = (None, [])
                            if expected_actual == _VEHICLE_OPERATION:
                                zero, narrative = _vehicle_non_expenditure(
                                    doc, text, following, clause.start(), start, source, code,
                                )
                            issue = self._edit(text, start, term_stop, term, expected_actual, source, zero, narrative)
                            if issue:
                                issues.append(issue)
                    if part:
                        start = clause.start("items") + part.end()
        for code, forms in mirrors.items():
            for invalid, refs in forms.items():
                expected = _SUBJECT_VARIANTS.get(invalid)
                matches = forms.get(expected) or {}
                if not matches:
                    continue
                for (page, title, _), source in refs.items():
                    other = next((ref for key, ref in matches.items() if key[1] != title and key[0] != page), None)
                    if other:
                        issues.append(self._issue(
                            f"同一功能科目{code}的原表名称写为“{invalid}”，第{other['page']}页同码为“{expected}”。",
                            {"page": page, "table": title, "subject_code": code,
                             "table_refs": [source, other], "remediation_rule_version": VERSION,
                             "remediation_edit": {"original": invalid, "replacement": expected, "kind": "subject"}},
                            severity="low" if abs(len(invalid) - len(expected)) == 1 else None,
                            evidence_text=source["span"],
                        ))
        # T1（收入支出决算总表）非零行出现“资源勘探信息等支出”（漏“工业”），而同材料
        # 功能分类明细表（T3/T4/T5）同为“资源勘探工业信息等支出”时，仅针对有发生额的 T1 行报出表间名称差。
        t1_ref_pool = mirrors.get("215", {}).get("资源勘探工业信息等支出") or {}
        canon_ref = next(iter(t1_ref_pool.values()), None)
        if canon_ref is None:
            for p_idx, tables_on_page in enumerate(doc.page_tables or [], 1):
                for table in tables_on_page or []:
                    for row in table or []:
                        for code, segs, name in table_code_rows(row):
                            if code == "215" and normalize_text(name) == "资源勘探工业信息等支出":
                                canon_ref = row_ref(doc, p_idx, segs, name)
                                if canon_ref is not None:
                                    break
                        if canon_ref is not None:
                            break
                    if canon_ref is not None:
                        break
                if canon_ref is not None:
                    break
        if canon_ref is not None:
            from .checklist_support import unique_quote
            for p_idx, page_text in enumerate(doc.page_texts or [], 1):
                head = compact("\n".join(str(page_text or "").splitlines()[:4]))
                if "收入支出决算总表" not in head:
                    continue
                offset = 0
                for line in str(page_text or "").splitlines(keepends=True):
                    line_s, offset = offset, offset + len(line)
                    cl = compact(line)
                    if "资源勘探信息等支出" in cl and "资源勘探工业信息等支出" not in cl:
                        m_val = re.search(r"资源勘探信息等支出([\d,.]+)", cl)
                        if m_val and re.search(r"[1-9]", m_val.group(1)):
                            t1_span = unique_quote(page_text, line_s, line_s + len(line.rstrip("\r\n"))) or line.strip()
                            t1_ref = {"page": p_idx, "span": t1_span, "role": "原表对应行", "table": "收入支出决算总表"}
                            issues.append(self._issue(
                                f"《收入支出决算总表》科目名称写为“资源勘探信息等支出”，第{canon_ref['page']}页同科目215为“资源勘探工业信息等支出”（漏“工业”二字）。",
                                {"page": p_idx, "table": "收入支出决算总表", "subject_code": "215",
                                 "table_refs": [t1_ref, canon_ref], "remediation_rule_version": VERSION,
                                 "remediation_edit": {"original": "资源勘探信息等支出", "replacement": "资源勘探工业信息等支出", "kind": "subject"}},
                                severity="warn",
                                evidence_text=t1_span,
                            ))
        issues.extend(_sec89_fund_name_issues(self, doc, VERSION))
        return issues

    def _edit(self, text, start, stop, term, expected, ref, zero, narrative):
        from .final_remediation_rules import text_issue

        if zero and narrative:
            page = text.refs(start, stop, "实际开支枚举")[0]["page"]
            advice = f"从第 {page} 页实际公用经费开支枚举中删去‘{term}’。"
            return text_issue(
                self, text, start, stop,
                f"第{ref['page']}页基本支出决算表的{zero['subject_code']}科目金额格原件为空，"
                f"第{narrative[0]['page']}页明确披露本年度无“三公”经费财政拨款支出。{advice}",
                evidence=[ref, *narrative], suggestion=advice, zero_expenditure_cell=zero,
                remediation_edit={"original": term, "replacement": "", "kind": "remove_non_expenditure"},
            )
        issue = text_issue(
            self, text, start, stop, f"说明列举“{term}”，原表对应科目为“{expected}”。",
            evidence=[ref], remediation_edit={"original": term, "replacement": expected, "kind": "subject"},
            suggestion=f"将‘{term}’改为‘{expected}’。" if expected == _VEHICLE_OPERATION else None,
        )
        if issue and _bind_stem(term) == _bind_stem(expected):
            issue.severity = "low"
        return issue


def _sec89_fund_name_issues(rule, doc, version):
    """补充核对说明八/九（基金/国资决算）表文科目名称差异，避免与 V33-TXT-FUND-DETAIL 重复。

    - 后缀少/多字（如“土地出让业务”vs“土地出让业务支出”）：V33-TXT-FUND-DETAIL 按
      _txt_fund_name_key 归一豁免以保金额比对，此处固定按 low 报出。
    - 非后缀差异：仅当对应基金/国资表存在解析失败或缺列导致 V33-TXT-FUND-DETAIL 无法
      完成核对时，退回原始 page_tables 补报（仍要求 3 级中至少 2 级唯一锚定）。
    """
    if not getattr(doc, "page_texts", None) or not getattr(doc, "page_tables", None):
        return []
    from .checklist_content_rules import table_code_rows
    from .checklist_support import unique_quote
    from .final_remediation_rules import row_ref, usable_tables
    from .rules_v33 import (
        _LEADING_FUNC_CODE_RE,
        _TXT_FUND_BREAKDOWN_RE,
        _TXT_FUND_DASH_REFUSE,
        _TXT_FUND_SCOPES,
        _ensure_parsed_tables,
        _txt_fund_body_without_page_footers,
        _txt_fund_item_occurrences,
        _txt_fund_merged_pages,
        _txt_fund_name_key,
        _txt_fund_norm,
        _txt_fund_page_for,
        _txt_fund_section,
        _txt_fund_table_columns,
        _txt_fund_tables_by_alias,
    )

    _ensure_parsed_tables(doc)
    merged, offsets = _txt_fund_merged_pages(doc)
    usable_pages = {"gov_fund": set(), "state_capital": set()}
    for page, kind, title, _, _ in usable_tables(doc):
        if kind != "functional":
            continue
        if "政府性基金" in title:
            usable_pages["gov_fund"].add(page)
        elif "国有资本经营" in title:
            usable_pages["state_capital"].add(page)

    issues = []
    seen = set()
    for scope_key, scope_label, table_title, aliases, section_keywords in _TXT_FUND_SCOPES:
        section = _txt_fund_section(merged, offsets, section_keywords)
        if section is None:
            continue
        matched = _txt_fund_tables_by_alias(doc, aliases)
        v33_can_check = (
            len(matched) == 1
            and not list(getattr(matched[0], "parse_errors", None) or [])
            and _txt_fund_table_columns(matched[0])[0] is not None
        )
        pages_for_scope = set(usable_pages[scope_key])
        if len(matched) == 1 and getattr(matched[0], "page_span", None):
            p_lo, p_hi = matched[0].page_span
            if p_lo and p_hi and p_hi >= p_lo:
                pages_for_scope.update(range(int(p_lo), int(p_hi) + 1))
        if not pages_for_scope:
            continue

        raw_nodes = {}  # code -> (name, ref)
        raw_items_7 = []  # [(c3, c5, c7)]
        for p_idx in sorted(pages_for_scope):
            if p_idx < 1 or p_idx > len(doc.page_tables or []):
                continue
            for table in doc.page_tables[p_idx - 1] or []:
                for row in table or []:
                    for code, segs, name in table_code_rows(row):
                        clean_name = re.sub(r"\s+", "", str(name or ""))
                        if not clean_name or code not in (code if len(code) in (3, 5, 7) else ""):
                            continue
                        ref = row_ref(doc, p_idx, segs, clean_name)
                        if ref is None:
                            ref = {"page": p_idx, "span": f"{code} {clean_name}", "role": "表格", "table": table_title}
                        raw_nodes.setdefault(code, (clean_name, ref))
                        if len(code) == 7:
                            raw_items_7.append((code[:3], code[:5], code))
        if not raw_items_7:
            continue

        binding_body = _txt_fund_body_without_page_footers(doc, section, offsets)
        markers = [m.start() for m in _TXT_FUND_BREAKDOWN_RE.finditer(binding_body)]
        if not markers:
            continue
        breakdown_start = markers[0]
        for occ in _txt_fund_item_occurrences(binding_body):
            if occ["start"] < breakdown_start:
                continue
            m = occ["match"]
            klass = _LEADING_FUNC_CODE_RE.sub("", _txt_fund_norm(m.group("klass")))
            kuan = _LEADING_FUNC_CODE_RE.sub("", _txt_fund_norm(m.group("kuan")))
            xiang = _LEADING_FUNC_CODE_RE.sub("", _txt_fund_norm(m.group("xiang")))
            if not klass or not kuan or not xiang or klass in _TXT_FUND_DASH_REFUSE:
                continue

            abs_start = section["body_start"] + occ["start"]
            nar_page = _txt_fund_page_for(offsets, abs_start)
            p_start = offsets[nar_page - 1]
            p_end = (offsets[nar_page] - 1) if nar_page < len(offsets) else len(merged)
            page_text = str(doc.page_texts[nar_page - 1] or "")
            raw_slice = re.sub(r"\s+", "", m.group(0))[:80]
            local_l = max(0, abs_start - p_start)
            local_r = min(len(page_text), local_l + min(len(m.group(0)), 140))
            nar_span = unique_quote(page_text, local_l, local_r, max_len=240) or page_text[local_l:local_r].strip() or raw_slice
            nar_ref = {"role": "情况说明", "section": section["title"], "page": nar_page, "span": nar_span}

            # 精确三级骨架定位（允许规范后缀差）：检查仅后缀不同的级别
            key_hits = [
                (c3, c5, c7) for c3, c5, c7 in raw_items_7
                if c3 in raw_nodes and c5 in raw_nodes and c7 in raw_nodes
                and _txt_fund_name_key(raw_nodes[c3][0]) == _txt_fund_name_key(klass)
                and _txt_fund_name_key(raw_nodes[c5][0]) == _txt_fund_name_key(kuan)
                and _txt_fund_name_key(raw_nodes[c7][0]) == _txt_fund_name_key(xiang)
            ]
            if len(key_hits) == 1:
                c3, c5, c7 = key_hits[0]
                for lvl_label, nar_v, node_code in (("类", klass, c3), ("款", kuan, c5), ("项", xiang, c7)):
                    tbl_v, tbl_ref = raw_nodes[node_code]
                    if _txt_fund_norm(nar_v) == _txt_fund_norm(tbl_v):
                        continue
                    dedup = (node_code, nar_page, _txt_fund_norm(nar_v))
                    if dedup in seen:
                        continue
                    seen.add(dedup)
                    issues.append(rule._issue(
                        f"{scope_label}：说明{lvl_label}级科目名称写为“{nar_v}”，"
                        f"第{tbl_ref['page']}页原表对应科目{node_code}为“{tbl_v}”（名称多/少“支出”等字）。",
                        {"page": nar_page, "pages": sorted({nar_page, tbl_ref["page"]}),
                         "table": table_title, "subject_code": node_code, "name_kind": "suffix_diff",
                         "table_refs": [nar_ref, tbl_ref], "remediation_rule_version": version,
                         "remediation_edit": {"original": nar_v, "replacement": tbl_v, "kind": "subject"}},
                        severity="low", evidence_text=nar_span,
                    ))
                continue

            # 仅当 V33-TXT-FUND-DETAIL 因表解析异常无法比对时，按 2-of-3 唯一锚定补报非后缀差
            if v33_can_check:
                continue
            for lvl_label, match_mode in (("类", "kuan_xiang"), ("款", "klass_xiang"), ("项", "klass_kuan")):
                if match_mode == "kuan_xiang":
                    cands = [
                        (c3, c5, c7) for c3, c5, c7 in raw_items_7
                        if c3 in raw_nodes and c5 in raw_nodes and c7 in raw_nodes
                        and _txt_fund_name_key(raw_nodes[c5][0]) == _txt_fund_name_key(kuan)
                        and _txt_fund_name_key(raw_nodes[c7][0]) == _txt_fund_name_key(xiang)
                        and _txt_fund_name_key(raw_nodes[c3][0]) != _txt_fund_name_key(klass)
                    ]
                    nar_v, idx_pick = klass, 0
                elif match_mode == "klass_xiang":
                    cands = [
                        (c3, c5, c7) for c3, c5, c7 in raw_items_7
                        if c3 in raw_nodes and c5 in raw_nodes and c7 in raw_nodes
                        and _txt_fund_name_key(raw_nodes[c3][0]) == _txt_fund_name_key(klass)
                        and _txt_fund_name_key(raw_nodes[c7][0]) == _txt_fund_name_key(xiang)
                        and _txt_fund_name_key(raw_nodes[c5][0]) != _txt_fund_name_key(kuan)
                    ]
                    nar_v, idx_pick = kuan, 1
                else:
                    cands = [
                        (c3, c5, c7) for c3, c5, c7 in raw_items_7
                        if c3 in raw_nodes and c5 in raw_nodes and c7 in raw_nodes
                        and _txt_fund_name_key(raw_nodes[c3][0]) == _txt_fund_name_key(klass)
                        and _txt_fund_name_key(raw_nodes[c5][0]) == _txt_fund_name_key(kuan)
                        and _txt_fund_name_key(raw_nodes[c7][0]) != _txt_fund_name_key(xiang)
                    ]
                    nar_v, idx_pick = xiang, 2
                if len(cands) != 1:
                    continue
                node_code = cands[0][idx_pick]
                tbl_v, tbl_ref = raw_nodes[node_code]
                dedup = (node_code, nar_page, _txt_fund_norm(nar_v))
                if dedup in seen:
                    continue
                seen.add(dedup)
                issues.append(rule._issue(
                    f"{scope_label}：说明{lvl_label}级科目名称与原表不一致（{node_code}）："
                    f"表格“{tbl_v}”，说明“{nar_v}”。",
                    {"page": nar_page, "pages": sorted({nar_page, tbl_ref["page"]}),
                     "table": table_title, "subject_code": node_code,
                     "table_refs": [nar_ref, tbl_ref], "remediation_rule_version": version,
                     "remediation_edit": {"original": nar_v, "replacement": tbl_v, "kind": "subject"}},
                    severity="warn", evidence_text=nar_span,
                ))
                break
    return issues


_FIXED = (
    ("公用用车加油", "公务用车加油", re.compile(r"公务用车.*主要原因")),
    ("预算绩效管制制度", "预算绩效管理制度", re.compile(r"预算绩效|建立|制定")),
    ("经费拨款调加", "经费拨款调增", re.compile(r"原因|财政|预算")),
)
_TEMPLATES = (
    (re.compile(r"设置设(?!备|施|计|立|有|为)"), "设置"),
    (re.compile(r"经费经费"), "经费"),
    (re.compile(r"实际工作实际情况"), "实际工作情况"),
)


def sentence_bounds(text, pos, end):
    """全角标点已归一，但保留小数点和千分位。"""
    begin = max(text.rfind("。", 0, pos), text.rfind("；", 0, pos),
                text.rfind(";", 0, pos)) + 1
    stops = [at for sep in "。；;" if (at := text.find(sep, end)) >= 0]
    return begin, min(stops) + 1 if stops else len(text)


def _fixed_word_issue(rule, text, start, end, old, new, kind):
    from .final_remediation_rules import text_issue

    return text_issue(rule, text, start, end, f"“{old}”建议改为“{new}”。",
                      remediation_edit={"original": old, "replacement": new, "kind": kind})


class N08_FixedSpelling(Rule):
    code, severity = "N-08", "low"
    desc = "决算经核实错词"

    def apply(self, doc: Document) -> list[Issue]:
        from .final_remediation_rules import final_text

        text = final_text(doc)
        issues = []
        for old, new, context in _FIXED:
            for match in re.finditer(re.escape(old), text.compact):
                start, stop = sentence_bounds(text.compact, match.start(), match.end())
                sentence = text.compact[max(start, match.start() - 120):min(stop, match.end() + 80)]
                if not context.search(sentence) or any(old in quoted[0] for quoted in _CITATION.finditer(sentence)):
                    continue
                issue = _fixed_word_issue(self, text, *match.span(), old, new, "spelling")
                if issue:
                    issues.append(issue)
        return issues


class N09_TemplateResidue(Rule):
    code, severity = "N-09", "low"
    desc = "决算限定模板与重复字样"

    def apply(self, doc: Document) -> list[Issue]:
        from .final_remediation_rules import final_text, text_issue

        text = final_text(doc)
        issues = []
        cover = compact(doc.page_texts[0]) if doc.page_texts else ""
        if re.search(r"(?:空白|填写|填报|示例)?(?:模板|范例)$", cover):
            return []
        for pattern, replacement in _TEMPLATES:
            for match in pattern.finditer(text.compact):
                start, stop = sentence_bounds(text.compact, match.start(), match.end())
                if any(match[0] in quoted[0] for quoted in _CITATION.finditer(text.compact[start:stop])):
                    continue
                issue = _fixed_word_issue(self, text, *match.span(), match[0], replacement, "template")
                if issue:
                    issues.append(issue)
        for match in re.finditer(r"《[^》]{0,32}制定的》(?![《〈])", text.compact):
            issue = text_issue(self, text, *match.span(), "书名号内包含“制定的”，请补全文件名称并核对书名号范围。")
            if issue:
                issues.append(issue)
        is_single_unit = (
            subject_scope(doc) == "unit"
            and (
                _DEPT_NO_UNITS.search(text.compact)
                or (
                    not re.search(r"部门决算单位构成|下属(?:行政|事业)?预算?单位", text.compact)
                    and not re.search(r"[（(]本级[)）]", cover)
                )
            )
        )
        if is_single_unit:
            for match in re.finditer(r"所属各预算单位", text.compact):
                start, stop = sentence_bounds(text.compact, match.start(), match.end())
                if "共有车辆" in text.compact[start:stop]:
                    continue
                issue = _fixed_word_issue(self, text, *match.span(), match[0], "本单位", "template")
                if issue:
                    issues.append(issue)
        return issues


ALL_RULES.extend([N07_SubjectSpelling(), N08_FixedSpelling(), N09_TemplateResidue()])
