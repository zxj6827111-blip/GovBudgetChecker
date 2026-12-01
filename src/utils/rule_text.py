from __future__ import annotations

import re
from typing import Optional


_LIST_PREFIX_RE = re.compile(r"^\s*[一二三四五六七八九十\d]+[、.)]\s*")

_RULE_TITLE_OVERRIDES = {
    "BUD-109": "预算编制说明功能分类类款项名称与T5不一致",
    "V33-227": "说明5功能分类类款项名称与T5不一致",
    "V33-CROSS-SAN-GONG-ECON": "基本支出三公分项超过三公经费表同项决算数",
    "V33-TXT-FUND-DETAIL": "基金/国资决算表与对应说明同一功能分类项金额不一致",
    "V33-NARRATIVE-INDICATOR-REPEAT": "文内同一指标重复披露金额不一致",
    "CMM-007": "同比零基数/增减额与增长百分比复算不一致",
    "V33-TREND-COMPLETION-RATE": "预算完成率分母为0/分母身份/复算不一致",
}


def strip_list_prefix(message: str) -> str:
    return _LIST_PREFIX_RE.sub("", message or "").strip()


def _split_top_level(text: str, delimiters: tuple[str, ...]) -> Optional[str]:
    """Split on the first delimiter outside nested quotes/brackets so titles never truncate mid-quote."""
    stack: list[str] = []
    symmetric = {'"': '"', "'": "'"}
    pairs = {"“": "”", "「": "」", "《": "》", "【": "】", "（": "）", "(": ")"}
    closers = set(pairs.values())
    for idx, ch in enumerate(text):
        if stack and ch == stack[-1]:
            stack.pop()
            continue
        if not stack and ch in delimiters and idx > 0:
            head = text[:idx].strip()
            if head:
                return head[:80]
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in symmetric:
            if stack and stack[-1] == symmetric[ch]:
                stack.pop()
            else:
                stack.append(symmetric[ch])
        elif stack and ch in closers and stack[-1] == ch:
            stack.pop()
    return None


def infer_rule_title(rule_code: str, message: str) -> str:
    normalized_rule = str(rule_code or "").strip().upper()
    override = _RULE_TITLE_OVERRIDES.get(normalized_rule)
    if override:
        return override

    clean = strip_list_prefix(message)
    if not clean:
        return rule_code or "规则命中"
    clean = clean.split("\n", 1)[0].strip()
    clean = re.sub(r"[；;]?\s*差异位置[：:].*$", "", clean).strip()
    clean = re.sub(r"[；;]?\s*以下原件空白格按0参与计算.*$", "", clean).strip()
    clean = re.sub(r"[；;]?\s*依据[：:]\s*确认单.*$", "", clean).strip()
    # 先按顶层冒号切出短标题，防止引号内部冒号（如“单位：万元”）或后文科目名括号抢先切分导致半句截断。
    if "：" in clean:
        split = _split_top_level(clean, ("：",))
        if split:
            return split
    if ":" in clean:
        split = _split_top_level(clean, (":",))
        if split:
            return split
    if "（" in clean and len(clean) > 40:
        split = _split_top_level(clean, ("（",))
        if split:
            return split
    return clean[:80]


def default_rule_suggestion(rule_code: str, page: Optional[int]) -> str:
    normalized_rule = str(rule_code or "").strip().upper()
    page_hint = f"（第{page}页）" if page else ""

    if normalized_rule == "BUD-109":
        return (
            "请以 T5 一般公共预算支出功能分类预算表为准，核对预算编制说明中同编码的类/款/项名称"
            f"{page_hint}；如说明沿用旧口径名称，请统一改为表格口径并同步全文。"
        )
    if normalized_rule == "V33-227":
        return (
            "请以 T5 一般公共预算财政拨款支出决算表为准，核对说明5中同编码的类/款/项名称"
            f"{page_hint}；如说明沿用旧口径名称，请统一改为表格口径并同步全文。"
        )
    if normalized_rule == "CMM-001":
        return (
            f"请逐项核对“三公”表与“其他相关情况说明”金额口径{page_hint}，"
            "尤其确认公务用车运行费是否一致，再统一正文与表格。"
        )
    if normalized_rule == "V33-TXT-FUND-DETAIL":
        return (
            "请对照《政府性基金预算财政拨款收入支出决算表》/《国有资本经营预算财政"
            f"拨款收入支出决算表》与对应情况说明{page_hint}：以表内同一功能分类项"
            "（类/款/项编码与名称逐级核对）的本年支出决算数为准，复核说明中该业务项"
            "金额及说明自述收支总额，再统一表与说明。"
        )
    if normalized_rule == "V33-NARRATIVE-INDICATOR-REPEAT":
        return (
            "请对照两处披露原文核对同一指标的本年支出决算口径：先确认两处是否"
            "同一业务项、同一期间、同一单位（不得拿预算数/上年数/增减额互比），"
            "再翻底稿确认正确金额并同步修改两处披露"
            "（系统只能确认两处不能同时成立，不能自动判断哪一处正确）。"
        )
    if normalized_rule == "V33-TREND-COMPLETION-RATE":
        return (
            "请按「完成率=支出决算÷声明分母×100」复算：若声明的年初预算为 0，"
            "删除或改写「完成年初预算的X%」（分母为 0 时完成率不存在定义），"
            "如实际按全年/调整预算口径计算，应改写声明中的分母表述；若分母非 0，"
            "用声明分母复算百分比并核对数值。系统只能确认分母、支出决算与完成率"
            "三者不能同时成立，不能自动判断哪一处正确。"
        )
    if normalized_rule == "CMM-007":
        return (
            "请按“基期=本期−增加额（或本期+减少额）”复算：若基期为 0，删除或改写"
            "“增长/下降X%”这类有限百分比（同比百分比在基期为 0 时不存在定义）；"
            "若基期非 0，用 (本期−基期)/基期 复算百分比并核对方向。系统只能确认"
            "本期金额、增减额与百分比三者不能同时成立，不能自动判断哪一处正确。"
        )
    if normalized_rule == "V33-CROSS-SAN-GONG-ECON":
        return (
            f"请对照《财政拨款“三公”经费支出决算表》与《一般公共预算财政拨款基本支出决算表》"
            f"同一业务项{page_hint}：基本支出经济分类金额不应大于三公经费决算数，"
            "两表逐项核对后判断是基本支出经济分类行金额有误，还是三公表分项/合计漏计"
            "（不得只改一侧）。"
        )
    if normalized_rule:
        return f"请按 {normalized_rule} 规则复核原表与说明文字{page_hint}，必要时修订披露口径。"
    return f"请复核原表与说明文字{page_hint}，确认口径与数值一致。"
