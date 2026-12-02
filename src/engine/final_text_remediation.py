"""有原表或已核定词条支撑的决算文字检查。"""
from __future__ import annotations

import re
from collections import defaultdict

from .checklist_support import compact, is_toc_page, page_has_table, subject_scope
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
                            issue = self._edit(text, start, stop, term, expected, next(iter(sources.values())))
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

    def _edit(self, text, start, stop, term, expected, ref):
        from .final_remediation_rules import text_issue

        issue = text_issue(
            self, text, start, stop, f"说明列举“{term}”，原表对应科目为“{expected}”。",
            evidence=[ref], remediation_edit={"original": term, "replacement": expected, "kind": "subject"},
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
    (re.compile(r"费经费"), "经费"),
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
    desc = "决算限定模板、重复字样与正文标点"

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
        for page, original in enumerate(doc.page_texts, 1):
            if not original or is_toc_page(original) or page_has_table(doc, page - 1):
                continue
            for match in re.finditer(r"其中[ \t]*:|[%％][ \t]*(?:[,，][ \t]*)?;|(?<=\d)，(?=\d{3}(?:\.\d+)?[ \t]*(?:万|亿)?元)", original):
                if re.search(r"https?://|[A-Za-z]{3,}", original[max(0, match.start() - 50):match.end() + 50]):
                    continue
                left, _ = text.pages[page - 1]
                begin, end = text.compact_range(left + match.start(), left + match.end())
                issue = text_issue(self, text, begin, end, "请统一正文中文标点及金额千分位写法。",
                                   punctuation_source=match[0])
                if issue:
                    issues.append(issue)
        return issues


ALL_RULES.extend([N07_SubjectSpelling(), N08_FixedSpelling(), N09_TemplateResidue()])
