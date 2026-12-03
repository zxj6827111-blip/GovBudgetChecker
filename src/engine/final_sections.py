"""决算报告正文的标题与连续物理页范围。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .checklist_support import is_toc_page

_PART = re.compile(r"(?m)^[ \t]*第[ \t]*([一二三四])[ \t]*部分[^\n]*")
_MAIN = re.compile(r"(?m)^[ \t]*(十一|十二|十三|[一二三四五六七八九十])[ \t]*[、．.][ \t]*([^\r\n]{2,100})")
_BODY_HEADS = {
    "一": ("income_expense", r"收入支出决算(?:总体)?情况说明"),
    "二": ("income", r"收入决算情况说明"),
    "三": ("expense", r"支出决算情况说明"),
    "四": ("appropriation", r"财政拨款收入支出决算(?:总体)?情况说明"),
    "五": ("general_public", r"一般公共预算财政拨款支出决算情况说明"),
    "六": ("basic", r"一般公共预算财政拨款基本支出决算情况说明"),
    "七": ("three_public", r"(?:一般公共预算)?财政拨款[“”\"「」]?三公[“”\"「」]?经费支出决算情况说明"),
    "八": ("gov_fund", r"政府性基金预算财政拨款(?:收入)?支出决算情况说明"),
    "九": ("capital", r"国有资本经营预算财政拨款(?:收入)?支出决算情况说明"),
    "十": ("performance", r"预算绩效管理情况|绩效管理情况"),
    "十一": ("other", r"其他重要事项(?:的)?情况说明"),
}


@dataclass(frozen=True)
class FinalHeading:
    kind: str
    title: str
    page: int
    start: int
    body_start: int
    end: int


def has_townwide_final_tables(pages):
    """用封面、目录和镇级分资金决算表共同区分镇政府总决算与镇属部门决算。"""
    if not pages:
        return False
    cover = re.sub(r"\s+", "", pages[0])
    if not re.match(r"^[\u4e00-\u9fff]{2,40}镇(?:人民政府)?20\d{2}年度?决算(?!表)", cover):
        return False
    if not any(is_toc_page(page) and "一般公共预算财政决算及其说明" in re.sub(r"\s+", "", page)
               for page in pages[1:4]):
        return False
    tables = {kind for page in pages[2:] for kind in
              re.findall(r"社会保险基金(收入|支出)决算(?:情况)?表", re.sub(r"\s+", "", page)[:170])}
    return tables == {"收入", "支出"}


def final_headings(pages):
    """标题按行识别，位移始终对应系统拼接的原文，续页保留到下一同级标题。"""
    records = []
    cursor = 0
    in_body = False
    found_body = False
    for page, content in enumerate(pages, 1):
        if is_toc_page(content):
            cursor += len(content) + 1
            continue
        for entry in sorted([*_PART.finditer(content), *_MAIN.finditer(content)], key=lambda m: m.start()):
            if entry.re is _PART:
                part = entry[1]
                original = entry[0].strip()
                suffixes = {"二": r"决算表", "三": r"决算(?:情况)?说明", "四": r"名词解释"}
                marker = suffixes.get(part)
                tail = re.match(r"\r?\n[ \t]*([^\r\n]{1,40})", content[entry.end():])
                raw = re.sub(r"\s+", "", original)
                body = cursor + entry.end()
                heading = original
                if marker and tail and not re.search(marker + r"$", raw):
                    continuation = re.sub(r"\s+", "", tail[1])
                    if re.search(marker + r"$", raw + continuation) and not re.match(
                        r"[一二三四五六七八九十]+、|第[一二三四]部分", continuation
                    ):
                        heading += " " + tail[1].strip()
                        body += tail.end()
                        raw += continuation
                if part == "三" and re.search(r"决算(?:情况)?说明", raw):
                    # 目录续页允许带“第三部分”，正文应在实际决算表后。
                    if not found_body:
                        records = [row for row in records if row[0] == "part_two"]
                    in_body = found_body = True
                    records.append(("part_three", heading, page, cursor + entry.start(), body))
                elif part == "四" and "名词解释" in raw and in_body:
                    in_body = False
                    records.append(("glossary", heading, page, cursor + entry.start(), body))
                elif part == "二" and "决算表" in raw and not in_body:
                    records.append(("part_two", heading, page, cursor + entry.start(), body))
                continue
            if not in_body or entry[1] not in _BODY_HEADS:
                continue
            kind, title_pattern = _BODY_HEADS[entry[1]]
            title, after = entry[2], entry.end()
            compact = re.sub(r"\s+", "", title).rstrip("。:：")
            if not re.fullmatch(title_pattern, compact):
                # 只允许后续短行补全标题，避免吞入正文或误用跨页孤立小标题。
                tail = re.match(r"\r?\n[ \t]*([^\r\n]{1,8})(?=\r?\n|$)", content[after:])
                if tail is None or not re.fullmatch(title_pattern, compact + re.sub(r"\s+", "", tail[1])):
                    continue
                title += tail[1]
                after += tail.end()
            records.append((kind, title, page, cursor + entry.start(), cursor + after))
        cursor += len(content) + 1
    if not found_body:
        return []
    # 同一级“第三部分”在目录续页或原样重复时，只保留最后进入正文的一组。
    begin = max(i for i, row in enumerate(records) if row[0] == "part_three")
    tables = [row for row in records[:begin] if row[0] == "part_two"]
    selected = [*tables[-1:], *records[begin:]]
    return [FinalHeading(kind, title, page, start, body,
                         selected[index + 1][3] if index + 1 < len(selected) else max(0, cursor - 1))
            for index, (kind, title, page, start, body) in enumerate(selected)]
