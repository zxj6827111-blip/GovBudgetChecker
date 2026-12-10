"""决算章节错位与原因、方向的人工核验提示。"""
from __future__ import annotations

import re
from decimal import Decimal

from .final_sections import final_headings
from .rules_v33 import ALL_RULES, Document, Issue, Rule

_TP_TITLE = re.compile(r"\([一二]\)[“\"]?三公[”\"]?经费(?:财政拨款)?支出决算(?:总体|具体)情况说明")
_TP_ITEMS = ("因公出国", "公务用车", "公务接待")
_FUND_TEXT = {
    "gov_fund": ("政府性基金", re.compile(r"\([一二]\)政府性基金预算财政拨款(?:收入)?支出决算(?:总体|具体)情况说明")),
    "capital": ("国有资本经营", re.compile(r"\([一二]\)国有资本经营预算财政拨款(?:收入)?支出决算(?:总体|具体)情况说明")),
}


class N04_SectionMismatch(Rule):
    code, severity = "N-04", "manual_review"
    desc = "决算三公、政府性基金和国资章节双证据错位"

    def apply(self, doc: Document) -> list[Issue]:
        from .native_narrative_checks import _Text
        from .final_remediation_rules import text_issue

        headings = final_headings(doc.page_texts)
        text = _Text.from_pages(doc.page_texts)
        issues = []
        for index, section in enumerate(headings):
            if section.kind not in {"three_public", "gov_fund", "capital"} or index + 1 >= len(headings):
                continue
            start, stop = text.compact_range(section.body_start, section.end)
            body = text.compact[start:stop]
            if section.kind == "three_public":
                hit, code = None, None
                for name, pattern in _FUND_TEXT.values():
                    match = pattern.search(body)
                    if match and re.search(name + r"预算财政拨款(?:收入或)?支出(?:决算|数|为)", body[match.end():]):
                        hit, code = match, name
                        break
            else:
                hit = _TP_TITLE.search(body)
                code = "三公经费"
                following = body[hit.end():hit.end() + 950] if hit else ""
                if sum(word in following for word in _TP_ITEMS) < 2:
                    continue
            if not hit:
                continue
            heading_start, heading_end = text.compact_range(section.start, section.body_start)
            refs = text.refs(heading_start, heading_end, "正文所属章节")
            if section.kind in _FUND_TEXT:
                same_scope = _FUND_TEXT[section.kind][0]
                note = re.search(rf"20\d{{2}}年度?[^。]{{0,30}}无{same_scope}[^。]{{0,100}}。", body)
                if note:
                    note_start = body.rfind("。", 0, note.start()) + 1
                    refs += text.refs(start + note_start, start + note.end(), "该节应保留的资金说明")
            item = text_issue(
                self, text, start + hit.start(), start + hit.end(),
                f"“{section.title}”中出现{code}小标题和对应正文，请复核章节归属并保留本节说明。",
                evidence=refs, section=section.title, section_boundary_status="manual_until_validated",
            )
            if item:
                issues.append(item)
        return issues


_DETAIL_ITEMS = re.compile(r"(?<!\d)(?:\d{1,2}[、．]|\d{1,2}\.(?=[\u4e00-\u9fff]))(?P<title>[^。]{4,105}\((?:项|款)\))")
_REASON = re.compile(r"决算数(?P<direction>小于|大于)(?:年初)?预算数的主要原因(?:是|为|:)(?P<reason>[^。]{1,240})。")
_POSITIVE = re.compile(r"新增|增加|扩大|增设|调增|追加")
_NEGATIVE = re.compile(r"减少|取消|压减|缩减|调减")
_QUALIFIED = re.compile(r"未|不再|没有|由于.+以及|但|然而|同时|抵减|抵消|另一方面|分项|压减后")
_GENERIC = re.compile(
    r"(?:根据)?(?:按(?:照)?)?(?:项目)?实际(?:工作)?(?:情况)?(?:列支|支出|执行|安排|支付)?"
    r"|(?:经费|人员|支出)?结构(?:变化|调整)|经费(?:增加|减少)|项目规模(?:扩大|缩减)"
)


def _same_item_reasons(doc):
    from .native_narrative_checks import _Text

    text = _Text.from_pages(doc.page_texts)
    for section in final_headings(doc.page_texts):
        if section.kind not in {"general_public", "gov_fund", "capital"}:
            continue
        start, stop = text.compact_range(section.body_start, section.end)
        items = list(_DETAIL_ITEMS.finditer(text.compact, start, stop))
        for index, item in enumerate(items):
            end = items[index + 1].start() if index + 1 < len(items) else stop
            for cause in _REASON.finditer(text.compact, item.end(), end):
                yield text, item, cause, end


class N05_DirectionReason(Rule):
    code, severity = "N-05", "manual_review"
    desc = "决算变动与同项原因的方向待核实"

    def apply(self, doc: Document) -> list[Issue]:
        from .final_remediation_rules import AMOUNT, amount, text_issue

        result = []
        declarations = re.compile(
            rf"(?P<label>年初预算|支出决算)(?:数)?(?:为|是)?{AMOUNT}"
        )
        for text, item, cause, _ in _same_item_reasons(doc):
            reason = cause["reason"]
            opposing = _POSITIVE if cause["direction"] == "小于" else _NEGATIVE
            consistent = _NEGATIVE if cause["direction"] == "小于" else _POSITIVE
            if not opposing.search(reason) or consistent.search(reason) or _QUALIFIED.search(reason):
                continue
            claimed = list(declarations.finditer(text.compact, item.end(), cause.start()))
            values = {entry["label"]: amount(entry["value"], entry["unit"]) for entry in claimed}
            budget, actual = values.get("年初预算"), values.get("支出决算")
            if budget is None or actual is None or len(claimed) != 2 or abs(actual - budget) <= Decimal(".01"):
                continue
            if (actual < budget) != (cause["direction"] == "小于"):
                continue  # 金额与文字的直接矛盾由既有勾稽先处理。
            refs = text.refs(item.start(), item.end(), "功能科目及项目")
            for declaration in claimed:
                refs += text.refs(declaration.start(), declaration.end(), declaration["label"])
            finding = text_issue(
                self, text, cause.start(), cause.end(),
                "该事项的预算执行方向与原因描述方向不同。请核对预算调整、支付进度及抵减事项后裁定。",
                evidence=refs, budget_wan=str(budget), actual_wan=str(actual), difference_wan=str(actual - budget),
            )
            if finding:
                result.append(finding)
        return result


class N06_GenericReason(Rule):
    code, severity = "N-06", "manual_review"
    desc = "决算同项变动仅泛化原因待核实"

    def apply(self, doc: Document) -> list[Issue]:
        from .final_remediation_rules import AMOUNT, amount, text_issue

        result = []
        for text, item, cause, item_end in _same_item_reasons(doc):
            reason = cause["reason"]
            if not reason or not _GENERIC.fullmatch(reason):
                continue
            after = text.compact[cause.end():min(item_end, cause.end() + 260)]
            if re.match(r"(?:具体|其中|主要体现在|因|原因|例如|涉及|包括|由于)", after):
                continue
            values = list(re.finditer(rf"(?:年初预算|支出决算)(?:数)?(?:为|是)?{AMOUNT}",
                                      text.compact[item.end():cause.start()]))
            parsed = [amount(value["value"], value["unit"]) for value in values]
            if len(parsed) != 2 or any(value is None for value in parsed) or abs(parsed[1] - parsed[0]) <= Decimal(".01"):
                continue
            refs = text.refs(item.start(), item.end(), "功能科目及项目")
            finding = text_issue(
                self, text, cause.start(), cause.end(),
                "同项原因只说明按实际支出或概括变化方向，请核对原件相邻说明或补充可核实的业务原因。",
                evidence=refs, budget_wan=str(parsed[0]), actual_wan=str(parsed[1]),
            )
            if finding:
                result.append(finding)
        return result


ALL_RULES.extend([N04_SectionMismatch(), N05_DirectionReason(), N06_GenericReason()])
