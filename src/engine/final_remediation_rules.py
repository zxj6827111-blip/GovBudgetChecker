"""部门及单位决算的补充检查。金额、口径与原文证据一起保留。"""
from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from .checklist_content_rules import table_code_rows
from .checklist_support import compact, is_toc_page, unique_quote
from .fiscal_lexeme import lex_numeric
from .native_narrative_checks import _Text
from .rules_v33 import ALL_RULES, Document, Issue, Rule

VERSION = "final-remediation-2026-12"
NUMBER = r"[+\-−]?\d[\d,]*(?:\.\d+)*"
UNIT = r"亿元|万元|元"
AMOUNT = rf"(?P<value>{NUMBER})(?P<unit>{UNIT})"
CENT = Decimal(".01")
FUNDS = "一般公共预算财政拨款"
GENERAL_TABLE = f"{FUNDS}支出决算表"
CLASS_NAMES = {
    "201": "一般公共服务支出", "202": "外交支出", "203": "国防支出", "204": "公共安全支出",
    "205": "教育支出", "206": "科学技术支出", "207": "文化旅游体育与传媒支出",
    "208": "社会保障和就业支出", "210": "卫生健康支出", "211": "节能环保支出",
    "212": "城乡社区支出", "213": "农林水支出", "214": "交通运输支出",
    "215": "资源勘探工业信息等支出", "216": "商业服务业等支出", "217": "金融支出",
    "219": "援助其他地区支出", "220": "自然资源海洋气象等支出", "221": "住房保障支出",
    "222": "粮油物资储备支出", "224": "灾害防治及应急管理支出",
    "231": "债务还本支出", "232": "债务付息支出", "233": "债务发行费用支出",
}
CLASS_CODES = {name: code for code, name in CLASS_NAMES.items()}


def amount(value, unit="万元"):
    lexeme = lex_numeric(value)
    if lexeme.kind != "number" or lexeme.value is None:
        return None
    return lexeme.value * {"元": Decimal(".0001"), "万元": Decimal(1), "亿元": Decimal(10000)}[unit]


def display(value):
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def final_text(doc):
    return _Text.from_pages(["" if is_toc_page(page) else page for page in doc.page_texts])


def cover_year(doc):
    if not doc.page_texts:
        return None
    years = set(re.findall(r"(20\d{2})年度?(?:部门|单位)?决算", compact(doc.page_texts[0])))
    return int(years.pop()) if len(years) == 1 else None


def text_issue(rule, text, begin, end, message, *, evidence=(), missing=(), suggestion=None, **details):
    refs = text.refs(begin, end, "整改位置", unique_context=True)
    if not refs:
        return None
    issue = rule._issue(
        message, {"page": refs[0]["page"], "pos": text.positions[begin] - text.pages[refs[0]["page"] - 1][0],
                  "table_refs": [*refs, *evidence],
                  "remediation_rule_version": VERSION, "missing": list(missing), **details},
        severity="manual_review" if missing else None,
        evidence_text=refs[0]["span"],
    )
    issue.suggestion = suggestion
    return issue


def usable_tables(doc):
    """续表只继承相邻同列且没有相冲突表头的上页表。"""
    prior = None
    titles = re.compile(
        r"^(?:\d{4}年度?)?(收入决算表|支出决算表|一般公共预算财政拨款(?:基本)?支出决算表|"
        r"(?:政府性基金|国有资本经营)预算财政拨款(?:收入)?支出决算表)"
    )
    for page, tables in enumerate(doc.page_tables, 1):
        text = doc.page_texts[page - 1] if page <= len(doc.page_texts) else ""
        head = compact("\n".join(text.splitlines()[:5]))
        match = titles.match(head)
        current = None
        for table in tables:
            if not table:
                continue
            cols = max(map(len, table))
            header = compact("".join(str(cell or "") for row in table[:3] for cell in row))
            kind = ("functional" if "功能分类" in header else
                    "economic" if "经济分类" in header else None)
            title = match[1] if match else None
            unit_match = re.search(r"单位[:：](万元|亿元|元)", head)
            unit = unit_match[1] if unit_match else None
            if not kind and prior and prior[0] == page - 1 and not title and cols == prior[3]:
                # 先验证首行确属编码或合计，避免把紧邻的其他表接入。
                first = compact(str(table[0][0] or "")) if table[0] else ""
                if re.fullmatch(r"\d{3,7}|合计", first):
                    _, kind, title, _, unit = prior
            elif kind == "economic" and title is None and "决算数" in header:
                title = "基本支出经济分类"
            if not kind or not title:
                continue
            current = (page, kind, title, cols, unit)
            yield page, kind, title, unit, table
        prior = current


def row_ref(doc, page, segments, name, *, raw_value=None):
    original = doc.page_texts[page - 1]
    escaped = r"\s*".join(map(re.escape, name))
    code_pattern = r"(?<!\d)" + r"\s*".join(map(re.escape, segments)) + r"\s*" if segments else ""
    if raw_value is not None:
        escaped += r"\s*" + r"\s*".join(map(re.escape, raw_value)) + r"(?![\d.,])"
    hits = list(re.finditer(code_pattern + escaped, original))
    if len(hits) == 1:
        begin, end = hits[0].span()
    elif not hits and segments and raw_value is None:
        # 2026-12-07：双栏表单元格折行时（如 e65197ed P13“因公出国（境）\n费用”被夹到编码行上下，
        # 或 403b070d P21 类码折行），在编码所在行 ±1 行窗口内检查能否唯一拼出完整 name。
        offsets = list(re.finditer(r"[^\n]+", original))
        candidates = []
        sub_code_pattern = code_pattern
        code_lines = [idx for idx, ln in enumerate(offsets) if re.search(sub_code_pattern, ln[0])]
        if not code_lines and len(segments) >= 2 and re.fullmatch(r"\d{2}", segments[-1]):
            tail_re = r"(?<!\d)" + re.escape(segments[-1]) + r"\s*" + r"\s*".join(map(re.escape, name[:2]))
            code_lines = [idx for idx, ln in enumerate(offsets) if re.search(tail_re, ln[0])]
        for idx in code_lines:
            win_lo = max(0, idx - 1)
            win_hi = min(len(offsets), idx + 2)
            win_text = compact("\n".join(offsets[k][0] for k in range(win_lo, win_hi)))
            if name in win_text:
                candidates.append((offsets[win_lo].start(), offsets[win_hi - 1].end()))
                continue
            # 另一栏文字插在两行折行之间时（左栏在中间，右栏头部在上一行末尾、尾部在下一行末尾）：
            # 要求 name 可拆为 ≥2 字非空前缀与非空后缀，前缀在 idx-1/idx 行、后缀在 idx/idx+1 行。
            matched_split = False
            for cut in range(2, len(name) - 1):
                head_part, tail_part = name[:cut], name[cut:]
                row_head = [k for k in range(win_lo, idx + 1) if head_part in compact(offsets[k][0])]
                row_tail = [k for k in range(idx, win_hi) if tail_part in compact(offsets[k][0])]
                if row_head and row_tail and row_head[-1] <= row_tail[0]:
                    s_idx, e_idx = row_head[-1], row_tail[0]
                    candidates.append((offsets[s_idx].start(), offsets[e_idx].end()))
                    matched_split = True
                    break
            if matched_split:
                continue
        if len(candidates) != 1:
            return None
        begin, end = candidates[0]
    elif not hits and segments and raw_value is not None:
        # 三行中的名称头、名称尾与中间的编码/金额必须共同还原同一个表格行。
        offsets = list(re.finditer(r"[^\n]+", original))
        candidates = []
        money_pattern = re.escape(raw_value) + r"(?![\d.,])"
        for index, line in enumerate(offsets):
            match = re.fullmatch(
                code_pattern + r"(?P<name>[^\d]*?)\s*" + money_pattern + r"(?:\s+[\d.,+-]+)*",
                line[0].strip(),
            )
            if not match:
                continue
            head = offsets[index - 1] if index else None
            tail = offsets[index + 1] if index + 1 < len(offsets) else None
            stem = compact(match["name"])
            prefix = compact(head[0]) if head and re.fullmatch(r"[\u4e00-\u9fff（）()\s]+", head[0]) else ""
            suffix = compact(tail[0]) if tail and re.fullmatch(r"[\u4e00-\u9fff（）()\s]+", tail[0]) else ""
            if prefix + stem + suffix == name:
                candidates.append((head.start() if prefix else line.start(),
                                   tail.end() if suffix else line.end()))
            elif prefix and prefix + stem == name:
                candidates.append((head.start(), line.end()))
            elif suffix and stem + suffix == name:
                candidates.append((line.start(), tail.end()))
        if not candidates:
            for line_index, line in enumerate(offsets):
                marker = re.match(code_pattern, line[0].strip())
                if not marker:
                    continue
                # 另一种排版把金额单独放到编码行和名称续行之间。
                window = offsets[line_index:line_index + 4]
                parts = [line[0].strip()[marker.end():]]
                first_amount = None
                for wrapped in window[1:]:
                    part = wrapped[0].strip()
                    if re.match(r"\d{3,7}\s+[\u4e00-\u9fff]", part):
                        break
                    if re.fullmatch(r"[\d.,+\-]+(?:\s+[\d.,+\-]+)*", part):
                        first_amount = first_amount or part.split()[0]
                    elif re.fullmatch(r"[\u4e00-\u9fff（）()\s]+", part):
                        parts.append(part)
                    else:
                        break
                    if first_amount == raw_value and compact("".join(parts)) == name:
                        candidates.append((line.start(), wrapped.end()))
                        break
        if len(candidates) != 1:
            return None
        begin, end = candidates[0]
    else:
        return None
    return {"page": page, "span": unique_quote(original, begin, end), "role": "原表对应行"}


_RESERVE = re.compile(
    rf"面向(?P<group>中小|小微)企业预留(?:的)?政府采购(?:项目)?预算(?:总)?金额(?:为|:)?{AMOUNT}"
)
_PROC_TOTAL = re.compile(rf"(?<!预留)政府采购(?:项目)?预算总(?:金额|额)(?:为|:)?{AMOUNT}")
_PROC_CLAUSE = re.compile(r"政府采购(?:支出)?情况|政府采购(?:支出)?金额")
_PROC_SCOPE = re.compile(
    r"(?P<limited>不同口径|非财政拨款|非预算资金)|"
    r"(?P<subunits>所属(?:各)?(?:预算)?单位|下属(?:预算)?单位)|(?P<own>本级|本单位|本部门)|"
    r"(?P<fund>一般公共预算|政府性基金预算|国有资本经营预算|财政拨款|自有资金|专项资金)"
)
_PROC_ORG = re.compile(r"[\u4e00-\u9fff]{1,40}(?:单位|部门|人民政府|委员会|办公室|办事处|管理中心|学校|医院|局|馆)")


def _procurement_scope(clause, report_year, cover, inherited=None):
    years = {int(year) for year in re.findall(r"(20\d{2})年", clause)}
    if ("上年度" in clause or "上年" in clause) and report_year is not None:
        years.add(report_year - 1)
    qualifiers = list(_PROC_SCOPE.finditer(clause))
    subjects = {("本级" if m[0] == "本级" else "所属单位" if m["subunits"] else "报告主体")
                for m in qualifiers if m["subunits"] or m["own"]}
    if not subjects:
        named_scope = re.sub(r"20\d{2}年度?|上年度?|本年度?|其中|上述|本年", "", clause)
        org = _PROC_ORG.search(named_scope)
        if org:
            subjects.add("报告主体" if org[0] in cover else org[0])
    funds = {m["fund"] for m in qualifiers if m["fund"]}
    if report_year is None or any(m["limited"] for m in qualifiers):
        return None
    if funds - {"财政拨款"}:
        funds.discard("财政拨款")
    if len(years) > 1 or len(subjects) > 1 or len(funds) > 1:
        return None
    base = inherited or (report_year, "报告主体", "全部采购")
    return (next(iter(years), base[0]), next(iter(subjects), base[1]), next(iter(funds), base[2]))


class N01_ProcurementReserves(Rule):
    code, severity = "N-01", "high"
    desc = "政府采购预留包含关系与同口径预算上限"

    def apply(self, doc: Document) -> list[Issue]:
        text = final_text(doc)
        year = cover_year(doc)
        cover = compact(doc.page_texts[0]) if doc.page_texts else ""
        findings = []
        for reserve in re.finditer(r"[^。；]{0,75}面向(?:中小|小微)企业预留(?:的)?政府采购(?:项目)?预算[^。]{0,420}", text.compact):
            matches = list(_RESERVE.finditer(reserve[0]))
            # 段中不同期间或资金/主体范围可能各有一组预留，不互相填补。
            if not matches or len({m["group"] for m in matches}) != len(matches):
                continue
            prefix = text.compact[reserve.start():reserve.start() + matches[0].start()]
            context_start = max((m.start() for m in _PROC_CLAUSE.finditer(
                text.compact, max(0, reserve.start() - 520), reserve.start())), default=reserve.start())
            if context_start == reserve.start() and not _PROC_CLAUSE.search(prefix):
                continue
            area = text.compact[context_start:reserve.start() + matches[0].start()]
            budget_entries = list(_PROC_TOTAL.finditer(area))
            fields, scopes = {}, {}
            for index, match in enumerate(matches):
                lead = reserve[0][matches[index - 1].end() if index else 0:match.start()]
                inherited = scopes.get(matches[index - 1]["group"]) if index else None
                if not index:
                    prior_amount = list(_PROC_TOTAL.finditer(lead))
                    if prior_amount:
                        lead = lead[prior_amount[-1].end():]
                # 并列预留可以省略同一句的主体、年度和资金范围。
                scopes[match["group"]] = (
                    _procurement_scope(lead, year, cover, inherited) if not index or inherited is not None else None
                )
                fields[match["group"]] = amount(match["value"], match["unit"])
            # 签约额、成交额、授予额均不进入总预算。
            if len(budget_entries) == 1:
                m = budget_entries[0]
                clause = re.split(r"[。；;]", area[:m.start()])[-1]
                scopes["总预算"] = _procurement_scope(clause, year, cover)
                fields["总预算"] = amount(m["value"], m["unit"])
            comparisons = []
            missing_comparisons = []
            for child, limit in (("小微", "中小"), ("小微", "总预算"), ("中小", "总预算")):
                a, b = fields.get(child), fields.get(limit)
                scope = scopes.get(child)
                if scope is None or scope[0] != year or scope != scopes.get(limit) or a is None or b is None:
                    missing_comparisons.append(f"{child}与{limit}")
                elif a - b > CENT:
                    comparisons.append({"value": child, "limit": limit, "difference_wan": display(a - b)})
            missing = [f"{name}同口径金额" for name in ("中小", "小微", "总预算") if fields.get(name) is None]
            if missing_comparisons and not missing:
                missing = [f"{name}的同年度、同主体、同资金范围" for name in missing_comparisons]
            if not comparisons and not missing:
                continue
            msg = "政府采购预留超限：" + "；".join(
                f"{item['value']}预留超过{item['limit']}{item['difference_wan']}万元" for item in comparisons
            ) if comparisons else "政府采购预留的上限或包含关系待核实"
            first, last = matches[0], matches[-1]
            refs = []
            if budget_entries:
                budget_start = area.rfind("。", 0, budget_entries[0].start()) + 1
                refs = text.refs(context_start + budget_start,
                                 context_start + budget_entries[0].end(), "政府采购预算总额")
            finding = text_issue(
                self, text, reserve.start() + first.start(), reserve.start() + last.end(),
                msg + ("。请补核" + "、".join(missing) + "及采购预算台账。" if missing else "。"),
                evidence=refs, missing=missing if not comparisons else (),
                missing_operands=missing, comparisons=comparisons, missing_comparisons=missing_comparisons,
                amounts_wan={key: str(val) for key, val in fields.items() if val is not None},
                operand_scopes=scopes,
                tolerance_wan=str(CENT), fiscal_year=year,
            )
            if finding:
                findings.append(finding)
        return findings


_TP_NAMES = r"因公出国\(境\)费|公务用车购置及运行(?:维护)?费|公务接待费"
_TP_TOTAL = re.compile(
    r"[“\"]?三公[”\"]?经费(?:财政拨款)?支出决算(?:数)?(?:比|较|与)"
    r"(?P<prior>20\d{2}年度?|上年(?:度)?)(?:相比)?(?P<change>[^。；:;]{1,50})"
)
_TP_PART = re.compile(
    rf"(?P<name>{_TP_NAMES})(?:支出)?(?:决算(?:数)?)?"
    rf"(?P<change>(?:(?!(?:{_TP_NAMES}))[^。；;]){{1,78}})"
)
_DELTA = re.compile(rf"(?P<direction>增加|增长|减少|下降)(?P<value>{NUMBER})万元")
_DELTA_PERCENT = re.compile(rf"(?P<direction>增加|增长|减少|下降){NUMBER}%")
_DELTA_POSITIVE = {"增加", "增长"}


def signed_delta(text):
    matches = list(_DELTA.finditer(text))
    match = matches[0] if len(matches) == 1 else None
    if match:
        prefix = text[:match.start()]
        if re.search(r"(?:增|减|升|降)(?:[(/、,和或)]*)$", prefix):
            return None
        positive = match["direction"] in _DELTA_POSITIVE
        if any((percent["direction"] in _DELTA_POSITIVE) != positive
               for percent in _DELTA_PERCENT.finditer(text, match.end())):
            return None
        value = amount(match["value"])
        if value is not None and value >= 0:
            return value if positive else -value
    if not matches and re.search(r"(?:与(?:20\d{2}年度?|上年(?:度)?)|同比)?持平", text):
        return Decimal(0)
    return None


class N02_ThreePublicChange(Rule):
    code, severity = "N-02", "high"
    desc = "三公经费同比总变动与有符号分项变动"

    def apply(self, doc: Document) -> list[Issue]:
        text = final_text(doc)
        findings = []
        for total_claim in _TP_TOTAL.finditer(text.compact):
            intro = total_claim[0].find("其中")
            if intro < 0:
                continue
            total_end = total_claim.start() + intro
            total = signed_delta(text.compact[total_claim.start("change"):total_end])
            year = cover_year(doc)
            prior = total_claim["prior"]
            if year and prior[:4].isdigit() and int(prior[:4]) != year - 1:
                continue
            stop = text.compact.find("。", total_end)
            if stop < 0 or stop - total_end > 600:
                continue
            parts = defaultdict(list)
            refs = []
            for item in _TP_PART.finditer(text.compact, total_end, stop):
                # 略写“与上年持平”仍须在同一句总额同比的范围内。
                part_year = re.search(r"20\d{2}(?=年度?)", item["change"])
                if part_year and year and int(part_year[0]) != year - 1:
                    continue
                label = "公务用车购置及运行维护费" if item["name"].startswith("公务用车") else item["name"]
                parts[label].append(signed_delta(item["change"]))
                refs.extend(text.refs(item.start(), item.end(), label, unique_context=True))
            if not parts:
                continue
            values = {key: entries[0] for key, entries in parts.items()
                      if len(entries) == 1 and entries[0] is not None}
            missing = [f"{key}同比变动或上年同口径底数" for key in
                       ("因公出国(境)费", "公务用车购置及运行维护费", "公务接待费") if key not in values]
            if total is None:
                missing.append("总变动额及增减方向（须核两年同口径底数）")
            subtotal = sum(values.values(), Decimal(0))
            tolerance = Decimal(".02")
            if not missing and abs(subtotal - total) <= tolerance:
                continue
            message = f"已列三公经费分项同比变动合计{display(subtotal)}万元"
            if total is not None:
                message += f"，披露总变动{display(total)}万元"
                if not missing:
                    message += f"，差{display(abs(subtotal - total))}万元"
                else:
                    message += f"，与已披露分项暂差{display(abs(subtotal - total))}万元"
            if missing:
                message += "。待核实：" + "、".join(missing) + "。"
                if len(values) < 3:
                    message += "当年零支出不足以推定同比持平。"
            else:
                message += "。请核对同比总额与分项。"
            finding = text_issue(
                self, text, total_claim.start(), total_end, message, evidence=refs, missing=missing,
                total_change_wan=str(total) if total is not None else None, known_sum_wan=str(subtotal),
                changes_wan={key: str(value) for key, value in values.items()},
                tolerance_wan=str(tolerance), fiscal_year=year, prior_year=prior,
            )
            if finding:
                findings.append(finding)
        return findings


_SHARE_SECTION = re.compile(r"\(二\)一般公共预算(?:财政拨款)?支出决算结构情况")
_SHARE_BOUNDARY = re.compile(r"\([三四]\)|[六七]、")
_SHARE_TOTAL = re.compile(rf"{FUNDS}支出(?:为)?{AMOUNT}")
_SHARE_ITEM = re.compile(rf"(?P<name>[\u4e00-\u9fff]{{2,28}}支出)\(类\){AMOUNT},占(?P<percent>{NUMBER})%")


def general_table_amounts(doc):
    found = defaultdict(dict)
    for page, kind, title, unit, table in usable_tables(doc):
        if kind != "functional" or title != GENERAL_TABLE or unit is None:
            continue
        for row in table:
            cells = [compact(str(cell or "")) for cell in row]
            entries = table_code_rows(row)
            if len(entries) == 1 and re.fullmatch(r"2\d\d", entries[0][0]):
                code, segments, name = entries[0]
                if CLASS_NAMES.get(code) != name:
                    continue
                name_index = cells.index(name)
            elif cells and cells[0] == "合计":
                code, segments, name, name_index = "total", [], "合计", 0
                while name_index + 1 < len(cells) and not cells[name_index + 1]:
                    name_index += 1
            else:
                continue
            raw = cells[name_index + 1] if name_index + 1 < len(cells) else ""
            value = amount(raw, unit)
            ref = row_ref(doc, page, segments, name, raw_value=raw) if value is not None else None
            if ref:
                found[code][(page, ref["span"])] = (value, ref)
    return {code: next(iter(values.values())) for code, values in found.items() if len(values) == 1}


class N03_ClassShares(Rule):
    code, severity = "N-03", "warn"
    desc = "一般公共预算支出结构同段分项占比及表文取数"

    def apply(self, doc: Document) -> list[Issue]:
        text = final_text(doc)
        if not _SHARE_SECTION.search(text.compact):
            return []
        table = general_table_amounts(doc)
        findings = []
        for heading in _SHARE_SECTION.finditer(text.compact):
            boundary = _SHARE_BOUNDARY.search(text.compact, heading.end())
            end = min(boundary.start() if boundary else len(text.compact), heading.end() + 1800)
            total_claim = _SHARE_TOTAL.search(text.compact, heading.end(), end)
            matches = list(_SHARE_ITEM.finditer(text.compact, heading.end(), end))
            if not matches:
                continue
            denominator = amount(total_claim["value"], total_claim["unit"]) if total_claim else None
            table_total, total_ref = table.get("total", (None, None))
            refs = [total_ref] if total_ref else []
            verdicts = []
            missing = []
            if denominator is None or denominator <= 0:
                missing.append("正文同口径有效分母")
            if table_total is None or table_total <= 0:
                missing.append("一般公共预算拨款支出决算表合计")
            elif denominator is not None and abs(table_total - denominator) > CENT:
                missing.append("正文与表内合计的资金口径")
            for claim in matches:
                result, evidence, gap = self._compare(claim, denominator, table_total, table)
                if result:
                    verdicts.append(result)
                    if evidence:
                        refs.append(evidence)
                if gap:
                    missing.append(gap)
            if not verdicts and not missing:
                continue
            first = total_claim.start() if total_claim else matches[0].start()
            last = matches[-1].end()
            messages, suggestions = [], []
            for row in verdicts:
                name, percent = row["name"], row["text_percent"]
                value, unit = row["text_value"], row["text_unit"]
                action = row["action"]
                original_amount = f"{row['text_amount_wan']}万元" if unit == "万元" else f"{value}{unit}"
                if action == "correct_unit_keep_amount_and_percent":
                    advice = f"将‘{value} {unit}’改为‘{value} 万元’，保留 {percent}%"
                    messages.append(f"{name}原列{value} {unit}、{percent}%（金额换算值为{row['text_amount_wan']}万元），{advice}")
                    suggestions.append(advice)
                elif action == "correct_amount_keep_percent":
                    advice = f"应改金额为{row['table_amount_wan']}万元，保留{percent}%"
                    messages.append(f"{name}原列{original_amount}、{percent}%，{advice}")
                    suggestions.append(f"将{name}金额‘{value}{unit}’改为‘{row['table_amount_wan']}万元’，保留{percent}%")
                else:
                    messages.append(f"{name}原列{original_amount}、{percent}%，表内{row['table_amount_wan']}万元，"
                                    f"按同口径合计复算{row['table_percent']}%")
            message = "一般公共预算财政拨款支出结构" + ("：" + "；".join(messages) if messages else "")
            if missing:
                message += "。待核实：" + "、".join(dict.fromkeys(missing))
            finding = text_issue(
                self, text, first, last, message + "。", evidence=refs, missing=list(dict.fromkeys(missing)),
                section="一般公共预算财政拨款支出决算结构情况",
                fiscal_year=cover_year(doc), fund_scope="general_public",
                text_total_wan=str(denominator) if denominator is not None else None,
                table_total_wan=str(table_total) if table_total is not None else None,
                components=verdicts,
                suggestion="；".join(suggestions) + "。" if suggestions and len(suggestions) == len(verdicts) and not missing else None,
            )
            if finding:
                findings.append(finding)
        return findings

    @staticmethod
    def _compare(claim, denominator, table_total, table):
        name = claim["name"]
        declared = amount(claim["value"], claim["unit"])
        percent = amount(claim["percent"])
        operand, evidence = table.get(CLASS_CODES.get(name), (None, None))
        if denominator is None or denominator <= 0 or declared is None or percent is None:
            return None, None, f"{name}原文的金额、单位或占比"
        tolerance = Decimal(".1") if "." in claim["percent"] else Decimal(".5")
        ratio = declared * 100 / denominator
        if operand is None:
            return None, None, f"原表{name}唯一同口径金额"
        if table_total is None or table_total <= 0:
            return None, None, None
        correct_ratio = operand * 100 / table_total
        # 单项占比检查吸收同段比例问题；表文金额各自仍受既有金额规则完整检查。
        if abs(ratio - percent) <= tolerance and abs(correct_ratio - percent) <= tolerance:
            return None, None, None
        only_amount = abs(correct_ratio - percent) <= tolerance and abs(declared - operand) > CENT
        action = "verify_amount_and_percent"
        if only_amount:
            # 只有原写数字与原表万元值相等、分母同口径时，才保留数字并改单位。
            unit_only = (claim["unit"] != "万元" and amount(claim["value"]) == operand
                         and abs(denominator - table_total) <= CENT)
            action = "correct_unit_keep_amount_and_percent" if unit_only else "correct_amount_keep_percent"
        return {
            "name": name, "text_amount_wan": display(declared), "text_percent": claim["percent"],
            "text_value": claim["value"], "text_unit": claim["unit"],
            "text_recomputed_percent": display(ratio), "table_amount_wan": display(operand),
            "table_percent": display(correct_ratio), "difference_pp": str(abs(ratio - percent)),
            "tolerance_pp": str(tolerance),
            "action": action,
        }, evidence, None


class N10_FunctionCodes(Rule):
    code, severity = "N-10", "warn"
    desc = "功能分类编码层级格式与许可类级映射"

    def apply(self, doc: Document) -> list[Issue]:
        rows = []
        for page, kind, title, _, table in usable_tables(doc):
            if kind != "functional":
                continue
            for row in table:
                for code, segments, name in table_code_rows(row):
                    ref = row_ref(doc, page, segments, name)
                    if ref:
                        rows.append((page, title, code, segments, name, ref))
        issues = []
        for page, title, code, segments, name, ref in rows:
            level_ok = bool(re.fullmatch(rf"2\d{{{2 * len(segments)}}}", code))
            expected = CLASS_NAMES.get(code)
            if level_ok and (len(code) != 3 or name == expected):
                continue
            missing = level_ok and (expected is None or name not in CLASS_CODES)
            mirrors = [row[5] for row in rows if row[0] != page and row[2] == code and row[4] == expected]
            if missing:
                message = f"《{title}》类级科目“{code} {name}”不在限定映射中，请人工核定原件编码和类名。"
            elif not level_ok:
                message = f"《{title}》功能分类编码“{' '.join(segments)} {name}”格式不符，请逐级核对原表。"
            else:
                message = (f"《{title}》类级科目“{code} {name}”与许可名称“{expected}”不符。"
                           + (f"第{mirrors[0]['page']}页同码对应许可名称，核实资金归属后校正。"
                              if mirrors else "请核对编码与名称两侧，确认该行归属后修改。"))
            issues.append(self._issue(
                message, {"page": page, "table": title, "subject_code": code, "subject_name": name,
                          "expected_class_name": expected, "table_refs": [ref, *mirrors],
                          "remediation_rule_version": VERSION},
                severity="manual_review" if missing else None, evidence_text=ref["span"],
            ))
        return issues


_ASSET_SCOPE = re.compile(
    r"^(?:(?P<major>[一二三四五六七八九十]+)、|\([一二三四五六七八九十]+\))"
    r"(?:财政拨款[“\"]?三公[”\"]?经费支出决算情况说明|国有资产占有使用情况(?:说明)?)"
)
_ASSET_BOUNDARY = re.compile(r"^(第[一二三四五六七八九十]+部分|[一二三四五六七八九十]+、|\([一二三四五六七八九十]+\))")
_ASSET_CURRENT = re.compile(
    r"(?:截至)?(?P<year>20\d{2})年度?(?:12月31日|末|年底)?[,、]?"
    r"[^。；;]{0,70}?(?:保有量(?:为)?|共有(?:公务)?车辆|设备(?:共|为))\d+(?:辆|台|套)"
)
_ASSET_HISTORY = re.compile(r"比较|相比|较上|同比|年初|期初|历史|上年|往年|购入|以前年度|新增|购置[于时]")


class N11_CurrentAssetYear(Rule):
    code, severity = "N-11", "warn"
    desc = "资产与三公保有量现状的报告年度"

    def apply(self, doc: Document) -> list[Issue]:
        year = cover_year(doc)
        if year is None:
            return []
        text = final_text(doc)
        cover = re.search(rf"{year}年度?(?:部门|单位)?决算", text.compact)
        evidence = text.refs(cover.start(), cover.end(), "封面报告年度") if cover else []
        findings = []
        # 只接受物理行起点的标题，三公节包含各三级小节，资产子节止于同级标题。
        headings = []
        for line in re.finditer(r"[^\n\r]+", text.raw):
            start, stop = text.compact_range(*line.span())
            marker = _ASSET_BOUNDARY.match(text.compact[start:stop])
            if marker:
                headings.append((start, stop, marker[0].startswith("(")))
        for index, (start, line_end, is_subsection) in enumerate(headings):
            heading = _ASSET_SCOPE.match(text.compact[start:line_end])
            if not heading:
                continue
            stop = next((pos for pos, _, sub in headings[index + 1:] if is_subsection or not sub), len(text.compact))
            body_start = start + heading.end()
            for claim in _ASSET_CURRENT.finditer(text.compact, body_start, stop):
                sentence_start = text.compact.rfind("。", body_start, claim.start()) + 1
                sentence_end = text.compact.find("。", claim.end(), stop)
                whole = text.compact[max(body_start, sentence_start):sentence_end if sentence_end >= 0 else stop]
                if int(claim["year"]) == year or _ASSET_HISTORY.search(whole):
                    continue
                out = text_issue(
                    self, text, claim.start(), claim.end(),
                    f"报告期保有量写为{claim['year']}年，封面为{year}年度。请按报告期同时复核年份与数量。",
                    evidence=evidence, fiscal_year=year, reported_year=int(claim["year"]),
                )
                if out:
                    findings.append(out)
        return findings


P0_FINAL_RULES = [
    N01_ProcurementReserves(), N02_ThreePublicChange(), N03_ClassShares(),
    N10_FunctionCodes(), N11_CurrentAssetYear(),
]

ALL_RULES.extend(P0_FINAL_RULES)
