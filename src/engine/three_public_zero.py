"""三公经费说明中的明示零值。

预算/决算说明常见两种写法：

- 「无公务用车购置及运行费」「未安排公务接待费」「不涉及因公出国（境）费」；
- 「公务接待费为0」「政府性基金拨款支出预算为0」。

这类句子是**原文证据**，可以直接证明对应分项为 0；表格里因没有金额而空白
的格子也应按 0 参与勾稽（2026-11-08 用户确认的空白值口径）。本模块只做
“说明明示零”的识别，不猜表内空白，也不改动原表。

识别结果按三公字段返回：``abroad`` / ``car_total`` / ``car_buy`` /
``car_run`` / ``reception``。写明“无公务用车购置及运行费”时同时认定购置、
运行两个子项为 0。
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Iterable, Optional

_LABELS = {
    "abroad": r"因公出国(?:（境）|\(境\))?费",
    "car_total": r"公务用车购置及运行(?:维护)?费",
    "car_buy": r"公务用车购置费",
    "car_run": r"公务用车运行(?:维护)?费",
    "reception": r"公务接待费",
    "org_run": r"机关运行经费",
}

_NEGATION_RE = r"(?:无|未安排|不涉及|没有|未发生|未开展|未组织|未购置)"
_CLAUSE = r"[^。；;，,\d\n]"


def _compact(value: str) -> str:
    text = re.sub(r"\s+", "", str(value or ""))
    # 预算材料高频错字：公务车用车运行费 / 公务车购置费。
    return (
        text.replace("公务车用车", "公务用车")
        .replace("公务车购置", "公务用车购置")
        .replace("公务车运行", "公务用车运行")
    )


def explicit_zero_fields(text: str) -> set[str]:
    """返回说明中明确为零的三公字段集合。"""
    compact = _compact(text)
    if not compact:
        return set()
    fields: set[str] = set()
    for key, label in _LABELS.items():
        if re.search(_NEGATION_RE + _CLAUSE + r"{0,8}" + label, compact):
            fields.add(key)
            continue
        if re.search(
            label + _CLAUSE + r"{0,6}(?:为|是)?0(?:\.0+)?(?:万元)?(?![0-9.])",
            compact,
        ):
            fields.add(key)
    if "car_total" in fields:
        fields.update({"car_buy", "car_run"})
    return fields


def zero_statement_evidence(texts: Iterable[str], key: str) -> Optional[dict]:
    """定位某字段零声明所在页；返回 ``{"page", "text"}`` 或 None。"""
    for page, text in enumerate(list(texts or []), 1):
        if key in explicit_zero_fields(text):
            compact = _compact(text)
            label = _LABELS.get(key, "")
            match = re.search(_NEGATION_RE + _CLAUSE + r"{0,8}" + label, compact) if label else None
            return {
                "page": page,
                "text": (match.group(0) if match else compact[:120]),
                "note": "explicit_zero_statement",
            }
    return None


def _decimal(value) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def derived_components(values: dict) -> dict:
    """由同表两个/三个已知项推导缺失分项。

    - 公务用车小计 = 购置费 + 运行费；
    - 三公合计 = 因公出国费 + 公务用车小计 + 公务接待费。

    只有缺失项没有值、其余项齐全、推导结果非负（容差 0.01 万元）时才返回。
    这是同表算术，不是跨材料猜测；推导结果仍以原表数值为证据。
    """
    out: dict[str, Decimal] = {}
    tolerance = Decimal("0.01")

    sub_key = "car_sub" if "car_sub" in values else "car_total"
    sub = _decimal(values.get(sub_key))
    buy = _decimal(values.get("car_buy"))
    run = _decimal(values.get("car_run"))
    if sub is not None:
        if buy is not None and run is None:
            value = sub - buy
            if value >= -tolerance:
                out["car_run"] = max(value, Decimal(0))
        elif run is not None and buy is None:
            value = sub - run
            if value >= -tolerance:
                out["car_buy"] = max(value, Decimal(0))

    total = _decimal(values.get("total"))
    abroad = _decimal(values.get("abroad"))
    car_total = _decimal(values.get("car_total") or values.get("car_sub"))
    reception = _decimal(values.get("reception"))
    if total is not None:
        components = {"abroad": abroad, "car_total": car_total, "reception": reception}
        missing = [key for key, value in components.items() if value is None]
        if len(missing) == 1:
            known = sum(value for value in components.values() if value is not None)
            value = total - known
            if value >= -tolerance:
                out[missing[0]] = max(value, Decimal(0))
    return out


def derived_zero_components(values: dict) -> set[str]:
    """兼容旧调用：只返回推导结果恰为零的字段。"""
    return {key for key, value in derived_components(values).items() if value == 0}
