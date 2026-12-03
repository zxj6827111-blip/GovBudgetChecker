"""有原表或已核定词条支撑的决算文字检查。"""
from __future__ import annotations

import re
from collections import defaultdict

from .checklist_support import compact, subject_scope
from .rules_v33 import ALL_RULES, Document, Issue, Rule

# 仅列主方案已经给出纠字依据的词形。候选词频不参与判定。
_SUBJECT_VARIANTS = {
    "业务委托费": "委托业务费",
    "公务车运行维护费": "公务用车运行维护费",
    "公务用车运行和维护费": "公务用车运行维护费",
    "其他社会保险缴费": "其他社会保障缴费",
    "其他商品服务支出": "其他商品和服务支出",
    "其他交通费": "其他交通费用",
    "事业单离退休": "事业单位离退休",
}
_SUFFIX = re.compile(r"(?:支出|预算|决算)$")
_BASIC = re.compile(r"六、一般公共预算(?:财政拨款)?基本支出决算情况说明")
_NEXT = re.compile(r"七、(?:财政拨款)?[“\"]?三公")
_ENUM = re.compile(r"(?:主要包括|包括)[:：](?P<items>[^。；]{2,550})")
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


class N07_SubjectSpelling(Rule):
    code, severity = "N-07", "warn"
    desc = "决算原表同一科目名称逐字比对"

    def apply(self, doc: Document) -> list[Issue]:
        from .checklist_content_rules import table_code_rows
        from .final_remediation_rules import VERSION, final_text, row_ref, usable_tables

        text = final_text(doc)
        economic = defaultdict(dict)
        mirrors = defaultdict(lambda: defaultdict(dict))
        for page, kind, title, _, table in usable_tables(doc):
            for row in table:
                for code, segments, name in table_code_rows(row):
                    ref = row_ref(doc, page, segments, name)
                    if ref is not None:
                        target = economic[name] if kind == "economic" else mirrors[code][name]
                        target[(page, title, code)] = ref
        issues = []
        for heading in _BASIC.finditer(text.compact):
            following = _NEXT.search(text.compact, heading.end())
            end = min(following.start() if following else len(text.compact), heading.end() + 1600)
            for clause in _ENUM.finditer(text.compact, heading.end(), end):
                start = clause.start("items")
                for part in [*_SEP.finditer(clause["items"]), None]:
                    stop = clause.start("items") + part.start() if part else clause.end("items")
                    term = text.compact[start:stop]
                    if term and term not in economic and re.fullmatch(r"[\u4e00-\u9fff()]{2,35}", term):
                        expected = _SUBJECT_VARIANTS.get(term)
                        if expected is None and not term.endswith("等"):
                            stem = _SUFFIX.sub("", term)
                            candidates = [v for v in economic if _SUFFIX.sub("", v) == stem]
                            expected = candidates[0] if len(candidates) == 1 else None
                        sources = economic.get(expected) or {}
                        if len(sources) == 1:
                            (_, _, code), source = next(iter(sources.items()))
                            zero, narrative = (None, [])
                            if expected == _VEHICLE_OPERATION:
                                zero, narrative = _vehicle_non_expenditure(
                                    doc, text, following, clause.start(), start, source, code,
                                )
                            issue = self._edit(text, start, stop, term, expected, source, zero, narrative)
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
        if issue and _SUFFIX.sub("", term) == _SUFFIX.sub("", expected):
            issue.severity = "low"
        return issue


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
        if subject_scope(doc) == "unit" and _DEPT_NO_UNITS.search(text.compact):
            for match in re.finditer(r"所属各预算单位", text.compact):
                start, stop = sentence_bounds(text.compact, match.start(), match.end())
                if "共有车辆" in text.compact[start:stop]:
                    continue
                issue = _fixed_word_issue(self, text, *match.span(), match[0], "本单位", "template")
                if issue:
                    issues.append(issue)
        return issues


ALL_RULES.extend([N07_SubjectSpelling(), N08_FixedSpelling(), N09_TemplateResidue()])
