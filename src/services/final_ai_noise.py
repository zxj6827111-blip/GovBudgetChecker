"""对决算 AI 候选执行可重放、有证据约束的降噪。"""
from __future__ import annotations

import re
import unicodedata

from src.services.ai_issue_interpreter import saved_problem_kind

POLICY_VERSION = "final-ai-noise-2026-12"
STANDARD_DEFINITION = "经营支出:指事业单位在专业活动及辅助活动之外开展非独立核算经营活动发生的支出。"
_ALLOWED_VARIATION = re.compile(r"专业(?:业务)?活动及(?:其)?辅助活动(?:之外)?")
_FIXED_PURPOSE = re.compile(r"主要用于:?(?:项目经费支出|日常公用经费支出|人员经费支出)。(?:$|[^。])")
_NUMERIC = re.compile(r"(?<!\d)\d[\d,]*(?:\.\d+)?(?:万元|亿元|元|%|辆|人|台|批|次)")
_GLOSSARY = re.compile(r"(?m)^\s*第\s*四\s*部\s*分\s*名\s*词\s*解\s*释\s*$")


def normalized(value):
    return "".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _normalize_variation(value):
    return _ALLOWED_VARIATION.sub(lambda match: match[0].replace("业务", "").replace("其", ""), value)


def literal_evidence(item):
    evidence = item.get("evidence") or []
    if not evidence:
        return item.get("page_number"), ""
    ref = evidence[0]
    return ref.get("physical_page") or ref.get("page") or item.get("page_number"), (
        ref.get("quote") or ref.get("text") or ref.get("text_snippet") or ""
    )


class FinalNoiseReview:
    def __init__(self, pages, tables=()):
        self.pages = [normalized(text) for text in pages]
        self.tables = tables
        self.glossary = max((i for i, text in enumerate(pages, 1)
                             if _GLOSSARY.search(text or "") and "目录" not in normalized(text)[:25]), default=0)

    def _page(self, page):
        return self.pages[page - 1] if type(page) is int and 0 < page <= len(self.pages) else ""

    def _definition(self, item, kind, page, quote):
        if ((kind != "missing_char" and "missing_char" not in (item.get("tags") or [])) or not self.glossary or type(page) is not int
                or page < self.glossary
                or "专业活动及辅助活动之外" not in quote):
            return False
        if re.sub(r"^[一二三四五六七八九十]+、", "", quote) not in STANDARD_DEFINITION:
            return False
        left, current, right = (self._page(index) for index in (page - 1, page, page + 1))
        evidence = left + current + right
        quote_start = evidence.find(quote)
        if (quote_start < 0 or evidence.count(quote) != 1
                or quote_start >= len(left) + len(current) or quote_start + len(quote) <= len(left)
                or evidence.count(STANDARD_DEFINITION) != 1):
            return False
        suggestion = normalized(item.get("suggestion"))
        rewritten = [match[0] for match in _ALLOWED_VARIATION.finditer(suggestion)]
        if ("专业业务活动" not in suggestion and not any("其" in match for match in rewritten)
                and not re.search(
            r"补(?:充|上|入)?[“\"‘']?(?:业务|其)", suggestion
        )):
            return False
        # 一条模型建议可能同时改金额、主体或定义的其他实词。只有目标词组可变。
        expected = normalized(item.get("expected"))
        actual = normalized(item.get("actual"))
        if expected and actual:
            left, right = _normalize_variation(expected), _normalize_variation(actual)
            if left != right and (left.strip("。.,") not in STANDARD_DEFINITION
                                  or right.strip("。.,") not in STANDARD_DEFINITION):
                return False
        replacements = re.findall(r"(?:改为|应为|改成|更正为)[“\"‘']([^”\"’']+)", suggestion)
        for replacement in replacements:
            changed = _normalize_variation(replacement).rstrip("。.…")
            if changed not in STANDARD_DEFINITION and changed not in {"专业业务活动", "专业活动", "及其", "其", "业务"}:
                return False
        return True

    def _empty_table(self, page, quote):
        if "故本表无数据" not in quote or not (0 < page <= len(self.tables)):
            return False
        page_text = self._page(page)
        names = [name for name in ("三公", "政府性基金", "国有资本经营") if name in quote]
        if len(names) != 1 or names[0] not in page_text[:90] or not re.search(r"没有|本年度无|未发生", quote):
            return False
        if page_text.count(quote) != 1:
            return False
        # 数字、横线及原生空白在这里分别处理。非零或无法确认的网格保留检查。
        from src.engine.fiscal_lexeme import lex_numeric

        page_tables = self.tables[page - 1]
        if len(page_tables) != 1:
            return False
        zero = False
        for row in page_tables[0]:
            for cell in row:
                raw = normalized(cell)
                if raw in {"-", "—", "--", "无"}:
                    return False
                lexeme = lex_numeric(raw)
                if lexeme.value is not None:
                    if lexeme.value != 0:
                        return False
                    if lexeme.value == 0:
                        zero = True
        return zero or not re.search(r"\d[\d,]*\.\d+", page_text)

    def _qualified_pairs(self, item):
        pairs = (item.get("location") or {}).get("evidence_pairs") or (item.get("metrics") or {}).get("evidence_pairs") or []
        good = set()
        for ref in pairs:
            if not isinstance(ref, dict):
                continue
            page = ref.get("physical_page") or ref.get("page")
            quote = normalized(ref.get("quote") or ref.get("text"))
            section = normalized(ref.get("table_or_section"))
            if len(quote) < 8 or self._page(page).count(quote) != 1 or not section:
                continue
            # 数值须连同单位或明确的列说明出现。单个裸金额无法说明比较对象。
            has_subject = bool(re.search(r"[\u4e00-\u9fff]{2,}", quote))
            has_number = bool(_NUMERIC.search(quote) or (
                re.search(r"万元|亿元|决算数|预算数|合计列", section)
                and re.search(r"\d+\.\d+", quote)))
            if has_subject and has_number:
                good.add((page, quote))
        return good

    def action(self, item):
        page, raw = literal_evidence(item)
        quote, kind = normalized(raw), saved_problem_kind(item)
        if self._definition(item, kind, page, quote):
            return "suppress", "N-12 标准经营支出定义的许可词序"
        if kind in {"fiscal_usage_error", "cost_purpose_mismatch", "code_subject_mismatch"} and type(page) is int:
            claims = any(item.get(key) for key in ("actual", "expected", "difference"))
            if not claims and not self._qualified_pairs(item) and len(quote) >= 10:
                if _FIXED_PURPOSE.fullmatch(quote) and self._page(page).count(quote) == 1:
                    return "suppress", "标准用途原句"
                if self._empty_table(page, quote):
                    return "suppress", "本表无数据的原表说明与表格一致"
        cross_section = kind == "cross_section_conflict" or (
            kind in {None, "generic"} and "跨段" in str(item.get("check") or item.get("title") or "")
        )
        if cross_section and len(self._qualified_pairs(item)) < 2:
            return "manual_review", "缺少两端可定位的科目、金额和比较口径，实质核算由结构化表格规则继续检查"
        return "keep", ""

    def apply(self, items):
        kept, decisions, representatives = [], [], {}
        for item in items:
            action, reason = self.action(item)
            page, raw = literal_evidence(item)
            source = {"id": item.get("id"), "rule_id": item.get("rule_id"), "page": page,
                      "quote": raw, "suggestion": item.get("suggestion"),
                      "model_version": item.get("model_version"), "prompt_version": item.get("prompt_version")}
            if action == "suppress":
                decisions.append({**source, "action": action, "reason": reason, "version": POLICY_VERSION})
                continue
            current = dict(item)
            if action == "manual_review":
                current["severity"] = "manual_review"
                current["severity_label"] = "待人工复核"
                current["location"] = {**(item.get("location") or {}), "final_noise_review": reason}
                decisions.append({**source, "action": action, "reason": reason, "version": POLICY_VERSION})
            kind, quote = saved_problem_kind(item), normalized(raw)
            # 同页必须只有一个逐字位置，而且论点、两端声明与整改提议都完全一致。
            key = (page, quote, kind, *(normalized(item.get(name)) for name in
                   ("actual", "expected", "difference", "check", "suggestion")),
                   tuple(sorted(self._qualified_pairs(item), key=str)))
            previous = representatives.get(key) if kind and len(quote) >= 6 and self._page(page).count(quote) == 1 else None
            if previous is not None and normalized(item.get("suggestion")):
                previous["metrics"] = {**(previous.get("metrics") or {})}
                previous["metrics"].setdefault("final_noise_source_members", []).append({
                    **source, "evidence": item.get("evidence"), "location": item.get("location"),
                })
                decisions.append({**source, "action": "merge", "representative_id": previous["id"],
                                  "reason": "同一原页唯一位置、事实类型和整改动作", "version": POLICY_VERSION})
                continue
            if kind and len(quote) >= 6 and self._page(page).count(quote) == 1:
                representatives[key] = current
            kept.append(current)
        return kept, decisions
