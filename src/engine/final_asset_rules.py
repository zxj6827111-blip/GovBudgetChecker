"""国有资产占有使用情况中车辆总数与八类分项合计的勾稽。"""
from __future__ import annotations

import re

from .rules_v33 import ALL_RULES, Document, Issue, Rule

_VEHICLE_CATEGORIES = (
    "部级领导干部用车", "主要领导干部用车", "机要通信用车", "应急保障用车",
    "执法执勤用车", "特种专业技术用车", "离退休干部用车", "其他用车",
)
_VEHICLE_TOTAL = re.compile(r"(?P<subject>[^。；;，,]{2,80}?)共有(?:公务)?车辆\s*(?P<total>\d+)\s*辆")
_VEHICLE_STOCK = re.compile(
    r"(?P<subject>[^。；;，,]{2,80}?)(?:车辆保有量|公务用车保有量)\s*(?:为)?\s*(?P<total>\d+)\s*辆"
)
_VEHICLE_ITEM = re.compile(r"(?P<name>[\u4e00-\u9fff]{2,14}用车)\s*(?P<count>\d+)\s*辆")
_VEHICLE_DETAIL_START = re.compile(r"[\s，,、；;：:（(]*其中[\s：:，,、]*")
_VEHICLE_DETAIL_SEPARATOR = re.compile(r"[\s，,、；;及和]+")
_AS_OF = re.compile(r"(?P<date>20\d{2}年\d{1,2}月\d{1,2}日)")


class N13_VehicleTotalCategories(Rule):
    code, severity = "N-13", "high"
    desc = "国有资产车辆总数与八类分项合计"

    def apply(self, doc: Document) -> list[Issue]:
        from .final_remediation_rules import (
            _ASSET_BOUNDARY,
            _ASSET_SCOPE,
            final_text,
            text_issue,
        )

        text = final_text(doc)
        findings = []
        lines = []
        for line in re.finditer(r"[^\n\r]+", text.raw):
            start, stop = text.compact_range(*line.span())
            lines.append((start, stop, text.compact[start:stop]))
        for index, (start, stop, literal) in enumerate(lines):
            if not _ASSET_SCOPE.match(literal):
                continue
            body_start = stop
            body_end = min(len(text.compact), body_start + 2000)
            for later_start, _, later_literal in lines[index + 1:]:
                if _ASSET_BOUNDARY.match(later_literal):
                    body_end = min(body_end, later_start)
                    break
            for sentence in re.finditer(r"[^。]{1,600}。", text.compact[body_start:body_end]):
                raw = sentence[0]
                all_totals = sorted(
                    list(_VEHICLE_TOTAL.finditer(raw)) + list(_VEHICLE_STOCK.finditer(raw)),
                    key=lambda m: (m.start(), m.end()),
                )
                all_items = list(_VEHICLE_ITEM.finditer(raw))
                if not all_totals or len(all_items) < len(_VEHICLE_CATEGORIES):
                    continue
                expected_categories = set(_VEHICLE_CATEGORIES)
                for idx_tot, total in enumerate(all_totals):
                    seg_start = total.end()
                    seg_end = all_totals[idx_tot + 1].start() if idx_tot + 1 < len(all_totals) else len(raw)
                    seg_items = [
                        it for it in all_items
                        if seg_start <= it.start() < seg_end
                    ]
                    if (
                        len(seg_items) != len(_VEHICLE_CATEGORIES)
                        or {it["name"] for it in seg_items} != expected_categories
                    ):
                        continue
                    list_start = seg_items[0].start()
                    bridge = raw[seg_start:list_start]
                    if not _VEHICLE_DETAIL_START.fullmatch(bridge):
                        continue
                    # 同一主体可用分号分组，跨单位说明不能夹在同一份明细中。
                    if any(
                        not _VEHICLE_DETAIL_SEPARATOR.fullmatch(raw[left.end():right.start()])
                        for left, right in zip(seg_items, seg_items[1:], strict=False)
                    ):
                        continue
                    counts = {item["name"]: int(item["count"]) for item in seg_items}
                    category_sum = sum(counts.values())
                    total_count = int(total["total"])
                    if category_sum == total_count:
                        continue
                    begin = body_start + sentence.start()
                    end = body_start + sentence.end()
                    sentence_refs = text.refs(begin, end, "车辆总数及分类原句")
                    heading_refs = text.refs(start, stop, "国有资产占有使用情况标题")
                    if len(sentence_refs) != 1 or len(heading_refs) != 1:
                        continue
                    as_of = _AS_OF.search(raw)
                    detail = "、".join(f"{name}{count}辆" for name, count in counts.items())
                    difference = total_count - category_sum
                    finding = text_issue(
                        self, text, begin, end,
                        f"国有资产车辆总数与八类分项合计不一致：总数{total_count}辆，八类合计{category_sum}辆，"
                        f"差{abs(difference)}辆（{detail}）。请编报单位核对总数及分项。",
                        evidence=heading_refs, total_vehicles=total_count,
                        category_counts=counts, category_sum=category_sum,
                        difference=difference,
                        subject=total["subject"].strip(),
                        as_of=as_of["date"] if as_of else None,
                        suggestion=(f"核定车辆总数{total_count}辆与八类分项合计{category_sum}辆的差额"
                                    f"{abs(difference)}辆，按车辆台账修正总数或分项后统一。"),
                    )
                    if finding:
                        findings.append(finding)
        return findings


ALL_RULES.extend([N13_VehicleTotalCategories()])
