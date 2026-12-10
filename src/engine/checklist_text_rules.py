"""检查点清单：预决算通用的文字类规则（全系统默认检查指标，2026-10-22）。

| 规则 | 清单条目 | 内容 |
|------|----------|------|
| CMM-002（扩展） | D-02/D-03/D-04 | 词组重复、单字重复、标点重复与配对、文号格式 |
| CMM-008 | D-05/D-06、A-03/A-12 提示语 | 模板二选一残留、编辑批注、模板提示语、X0 误植 |
| CMM-009 | D-01/D-03/D-08 | 高精度错别字/漏字/病句词表（其余交 AI 语义复核） |
| CMM-010 | C-15 | 金额数字格式（全角逗号、句点分隔、双小数点、千分位错位、小数位） |
| CMM-011 | C-14 | 金额单位应为“万元”（漏写“万”字、整数元金额） |
| CMM-012 | B-05 | 年度表述（畸形年份、比较年度写成本年度、报告语境年度错误） |

全部只看叙述行（表格行、目录页跳过），引文用 ``unique_quote`` 取本页唯一片段，
满足证据守卫“原文在所称页面唯一命中”的要求。
"""
from __future__ import annotations

import re
from typing import Dict, List, Sequence, Tuple

from .checklist_support import (
    CJK,
    flat_span,
    issue_at,
    unique_quote,
    iter_pages,
    page_flat,
    page_narrative,
    page_has_table,
    report_kind,
    report_year,
)
from .rule_outcome import RuleDeferred
from .rules_v33 import Document, Issue, Rule

# ---------------------------------------------------------------------------
# CMM-002 扩展：重复与标点（清单 D-02 / D-03 / D-04）
# ---------------------------------------------------------------------------

#: 两字词组叠用只认财政语境高频词（“监测预测预警”里“测预测预”不是重复）。
_DOUBLED_WORDS = frozenset(
    "支出 收入 预算 决算 人员 培训 经费 项目 资金 单位 部门 财政 拨款 主要 用于 原因 增加 减少"
    " 公务 接待 合计 其中 本年 情况 说明 安排 基本 车辆 采购 政府 年度 绩效 目标 机关 贯彻".split()
)
_ADJACENT_REPEAT_RE = re.compile(rf"([{CJK}][{CJK}0-9A-Za-z“”\"（）()]{{1,15}}?)\1")
_SAFE_EXTRA_DOUBLES: Sequence[Tuple[re.Pattern[str], str]] = (
    (re.compile(r"(?<![原副本写])本本(?=年度?)"), "本"),
    (re.compile(r"无无(?=预算|开支|支出|资金|收入|政府|国有)"), "无"),
    (re.compile(r"财财(?=政)"), "财"),
    (re.compile(r"纳入\s*入"), "入"),
    (re.compile(r"信息化\s*化"), "化"),
    (re.compile(r"贯彻\s*贯彻"), "贯彻"),
)
#: 冒号分隔的重复（“主要用于：主要用于：”）；逗号分隔只认介词/关联词开头的短语
#: （“与2024年度相比，与2024年度相比”），“未安排政府性基金预算，政府性基金预算
#: 支出情况……”这类主题复指不算重复。
_COLON_REPEAT_RE = re.compile(rf"([{CJK}][^\s，,：:；;。、]{{2,20}}?)[：:]\s*\1")
_COMMA_REPEAT_RE = re.compile(
    r"((?:与|比|较|同|对|在|按|根据|其中|主要|经|由)[^\s，,：:；;。、]{2,18}?)[，,]\s*\1"
)
#: 单字叠用：决算 V33-113 已覆盖虚词表，这里补“于/费”，预算侧补全虚词表。
_SINGLE_DOUBLE_ALWAYS = "于费"
_SINGLE_DOUBLE_BUDGET = "是的了在与和或及并经由按据对从向"
_SINGLE_DOUBLE_GUARD = r"(?<!现)(?<!实)(?<!正)(?<!参)(?<!不)(?<!未)(?<!收)"

_DUP_PUNCT_RE = re.compile(r"([，。！？；：])\1+")
_MIXED_PUNCT_RE = re.compile(r"([，。！？；：])\s*(?!\1)([，。！？；：])")
_ENGLISH_PERIOD_RE = re.compile(rf"(?<=[{CJK}）”])\.(?=\s*$)", re.M)
#: 文号年份缺右六角括号：“〔2019126号”（应为“〔2019〕126号”）。
_DOC_NUMBER_RE = re.compile(r"[〔\[［]\s*(?:19|20)\d{2}\s*\d{1,4}\s*号")
_ENUM_RIGHT_PAREN_RE = re.compile(r"(?:^|[\s。；;：:，,])(?:\d{1,2}|[a-zA-Z]|[一二三四五六七八九十]{1,3})$")
_HEADING_LINE_RE = re.compile(r"^\s*(?:[一二三四五六七八九十]+、|第[一二三四五六七八九十]+部分|[（(][一二三四五六七八九十]+[)）])")
_PAREN_WINDOW = 320


def _doubled_word_issues(rule: Rule, doc: Document, kind: str) -> List[Issue]:
    issues: List[Issue] = []
    singles = _SINGLE_DOUBLE_ALWAYS + (_SINGLE_DOUBLE_BUDGET if kind != "final" else "")
    single_re = re.compile(_SINGLE_DOUBLE_GUARD + f"([{singles}])\\1(?!\\1)")
    for page, text in iter_pages(doc):
        spans: List[Tuple[int, int, str]] = []
        for offset, line in page_narrative(doc, page, text):
            for match in _ADJACENT_REPEAT_RE.finditer(line):
                unit = match.group(1)
                cjk = re.findall(f"[{CJK}]", unit)
                if len(cjk) < 2 or len(set(unit)) == 1:
                    continue
                if len(unit) == 2 and unit not in _DOUBLED_WORDS:
                    continue
                spans.append((offset + match.start(), offset + match.end(), unit))
            for pattern in (_COLON_REPEAT_RE, _COMMA_REPEAT_RE):
                for match in pattern.finditer(line):
                    spans.append((offset + match.start(), offset + match.end(), match.group(1)))
            for match in single_re.finditer(line):
                if match.group(1) == "费" and line[match.end():match.end() + 1] in ("用", "率"):
                    continue
                spans.append((offset + match.start(), offset + match.end(), match.group(1)))
            for pat, unit in _SAFE_EXTRA_DOUBLES:
                for match in pat.finditer(line):
                    spans.append((offset + match.start(), offset + match.end(), unit))
        if not page_has_table(doc, page - 1):
            flat, positions = page_flat(doc, page, text)
            for match in _ADJACENT_REPEAT_RE.finditer(flat):
                unit = match.group(1)
                if len(unit) < 2 or unit not in _DOUBLED_WORDS:
                    continue
                s, e = flat_span(positions, match.start(), match.end())
                spans.append((s, e, unit))
            for pat, unit in _SAFE_EXTRA_DOUBLES:
                for match in pat.finditer(flat):
                    s, e = flat_span(positions, match.start(), match.end())
                    spans.append((s, e, unit))
        seen: List[Tuple[int, int]] = []
        for start, end, unit in sorted(spans, key=lambda s: (s[0], -(s[1] - s[0]))):
            if any(start < e and s < end for s, e in seen):
                continue
            seen.append((start, end))
            issues.append(issue_at(
                rule, f"疑似重复词：“{unit}”连续出现（{text[start:end].strip()}），请删除多余部分。",
                page, text, start, end, severity="warn", checklist_item="D-02",
            ))
    return issues


def _punctuation_issues(rule: Rule, doc: Document, kind: str) -> List[Issue]:
    issues: List[Issue] = []
    for page, text in iter_pages(doc):
        for offset, line in page_narrative(doc, page, text):
            if kind != "final":
                # 决算侧由 V33-113 报重复/混用标点；CMM-002 原有“。。”“；。”保持不变。
                for match in _DUP_PUNCT_RE.finditer(line):
                    if match.group(0) == "。。":
                        continue
                    issues.append(issue_at(
                        rule, f"重复标点：“{match.group(0)}”，请保留一个。",
                        page, text, offset + match.start(), offset + match.end(),
                        severity="warn", checklist_item="D-04",
                    ))
                for match in _MIXED_PUNCT_RE.finditer(line):
                    pair = match.group(1) + match.group(2)
                    if pair in ("；。", ";。"):
                        continue
                    issues.append(issue_at(
                        rule, f"标点连用：“{pair}”，请保留一个。",
                        page, text, offset + match.start(), offset + match.end(),
                        severity="warn", checklist_item="D-04",
                    ))
            for match in _ENGLISH_PERIOD_RE.finditer(line):
                issues.append(issue_at(
                    rule, "句末使用了英文句点“.”，应为中文句号“。”。",
                    page, text, offset + max(0, match.start() - 12), offset + match.end(),
                    severity="info", checklist_item="D-04",
                ))
            for match in _DOC_NUMBER_RE.finditer(line):
                issues.append(issue_at(
                    rule, f"文号格式有误：“{match.group(0)}”，年份应以六角括号“〔〕”括起（如〔2019〕126号）。",
                    page, text, offset + match.start(), offset + match.end(),
                    severity="info", checklist_item="D-04",
                ))
    issues.extend(_paren_balance_issues(rule, doc))
    return issues


def _paren_balance_issues(rule: Rule, doc: Document) -> List[Issue]:
    """括号配对：跨行、跨页按叙述流配对；新章节标题或超过窗口仍未闭合才报。

    逐段配对会把“（其中，……0个。绩效自评……0个）。”这类跨句括注误判成
    不配对，所以按叙述流走：右括号前若是“1）”这类序号写法不算缺左括号。
    """
    issues: List[Issue] = []
    stack: List[Tuple[int, int, int]] = []  # (page, page_offset, stream_pos)
    stream_pos = 0
    texts = {page: text for page, text in iter_pages(doc)}

    def _flush_open() -> None:
        for page, pos, _ in stack:
            text = texts[page]
            issues.append(issue_at(
                rule, "括号未闭合：左括号“（”后缺少对应的右括号“）”。",
                page, text, pos, pos + 1, severity="info", checklist_item="D-04",
            ))
        stack.clear()

    for page, text in texts.items():
        if page_has_table(doc, page - 1):
            # 表格页的单元格折行（“…中心（上海市”/“保险)”）无法按叙述流配对，整页跳过。
            _flush_open()
            continue
        for offset, line in page_narrative(doc, page, text):
            if _HEADING_LINE_RE.match(line):
                _flush_open()
            for index, char in enumerate(line):
                position = stream_pos + index
                if stack and position - stack[0][2] > _PAREN_WINDOW:
                    _flush_open()
                if char in "（(":
                    stack.append((page, offset + index, position))
                elif char in "）)":
                    if stack:
                        stack.pop()
                        continue
                    before = line[:index].rstrip()
                    if _ENUM_RIGHT_PAREN_RE.search(before) or not before:
                        continue
                    issues.append(issue_at(
                        rule, "括号未配对：右括号“）”前缺少对应的左括号“（”。",
                        page, text, offset + index, offset + index + 1,
                        severity="info", checklist_item="D-04",
                    ))
            stream_pos += len(line) + 1
    _flush_open()
    return issues


def _primary_hit(hits: List[Tuple[int, str, int, int]], pad: int = 24):
    """取第一条能生成唯一引文的命中，保证证据守卫可验证。"""
    for page, text, start, end in hits:
        left, right = max(0, start - pad), min(len(text), end + pad)
        if unique_quote(text, left, right):
            return page, text, left, right
    return hits[0]


def _format_punctuation_issues(rule: Rule, doc: Document, kind: str) -> List[Issue]:
    """R22 / R9-半角冒号 / R28：中文语境半角标点与文号括号，按类聚合。"""
    colon = re.compile(r"(?<=[一-鿿）)]):(?!//)")
    final = kind == "final"
    # 同类排版问题统一进入既有参考项，不为一组按同样方式修订的标点另起多张卡。
    half_comma_pattern = r"(?<=[一-鿿])[,;]|[,;](?=[一-鿿])"
    if final:
        half_comma_pattern += r"|(?<=[%％])(?:[,，]；|[,，]?;)"
    half_comma = re.compile(half_comma_pattern)
    # 中文语境的句末半角句点：紧跟在汉字或百分号后，且不是小数/编号分隔。
    half_period = re.compile(r"(?<=[一-鿿%％])\.(?![0-9A-Za-z])")
    doc_number = re.compile(r"[一-鿿]{1,12}[\[【（(]\s*(?:19|20)\d{2}\s*[\]】）)]\s*\d+号")
    issues: List[Issue] = []
    # 半角冒号/逗号分号/句点属于排版习惯差异，降级为 info（进「参考」栏、不进入「必须处理」）；
    # 文号六角括号规范错误保留 low。
    classes = {
        "half_colon": (colon, "中文语境使用半角冒号“:”，应使用全角“：”。", "info"),
        "half_comma": (half_comma, "中文语境使用半角逗号/分号，应使用全角“，”/“；”。", "info"),
        "half_period": (half_period, "中文语境使用半角句点“.”，应使用全角“。”。", "info"),
        "doc_number": (doc_number, "文号年份应使用六角括号“〔〕”，当前使用方括号/尖括号。", "low"),
    }
    # 定义/释义段（名词解释、第四部分）与目录不参与标点格式检查：
    # 这些页面的大段释义性文字允许半角符号，且不属于“说明正文”。
    page_texts = list(doc.page_texts or [])
    part4_candidates = [index for index, text in enumerate(page_texts, start=1)
                        if "第四部分" in str(text or "") or "名词解释" in str(text or "")]
    part4_start = max(part4_candidates) if part4_candidates else None
    colon_prefix = re.compile(
        r"(?:主要用于|主要原因|如下|说明|情况|完成预算|原因" + (r"|其中" if final else "") + r")$"
    )
    for key, (pattern, message, item_severity) in classes.items():
        hits: List[Tuple[int, str, int, int]] = []
        for page, text in iter_pages(doc):
            if key == "half_colon" and part4_start is not None and page >= part4_start:
                continue
            if "目录" in str(text or "")[:80]:
                continue
            flat, positions = page_flat(doc, page, text)
            for match in pattern.finditer(flat):
                if key == "half_colon":
                    before = flat[max(0, match.start() - 10):match.start()]
                    if not colon_prefix.search(before):
                        continue
                start, end = flat_span(positions, match.start(), match.end())
                # 行末标点后只剩独立页码（页脚）时不是金额/正文标点。
                if re.fullmatch(r"[ \t\r\n]*\d{1,4}[ \t\r\n]*", text[end:]):
                    continue
                hits.append((page, text, start, end))
        if not hits:
            continue
        page, text, start, end = _primary_hit(hits)
        sample = text[start:end].strip()
        issues.append(issue_at(
            rule, f"{message}全文共 {len(hits)} 处（如“{sample}”）。",
            page, text, start, end, severity=item_severity, checklist_item="D-04", occurrences=len(hits),
            table_refs=[{"page": p, "span": unique_quote(t, a, b), "role": "occurrence"} for p, t, a, b in hits],
        ))
    return issues


def checklist_text_anomaly_issues(rule: Rule, doc: Document) -> List[Issue]:
    """CMM-002 的清单扩展入口（重复与标点）。"""
    kind = report_kind(doc)
    return (_doubled_word_issues(rule, doc, kind) + _punctuation_issues(rule, doc, kind)
            + _format_punctuation_issues(rule, doc, kind))


# ---------------------------------------------------------------------------
# CMM-008 模板残留与编辑批注（清单 D-05 / D-06 / A-03 / A-12）
# ---------------------------------------------------------------------------

_TEMPLATE_PATTERNS: Sequence[Tuple[re.Pattern[str], str]] = (
    # “增加（减少）/减少（增加）”由 CMM-005 报告，这里只收其余二选一写法。
    (re.compile(r"(?:增长|下降)\s*[（(]\s*(?:下降|增长|减少|增加)\s*[)）]"
                r"|(?:增加|减少)\s*[（(]\s*(?:增长|下降|持平)\s*[)）]"
                r"|(?:大于|小于|高于|低于)\s*[（(]\s*(?:小于|大于|低于|高于|等于)\s*[)）]"),
     "二选一模板语未处理"),
    (re.compile(r"(?<=万元)\s*[（(]\s*(?:持平|增加|减少|增长|下降)\s*[)）]"), "金额后保留了模板括注"),
    (re.compile(r"[（(]\s*(?:下降|增长|增加|减少)\s*[)）]\s*[（(]\s*(?:下降|增长|增加|减少)\s*[)）]"),
     "二选一模板语并列出现"),
    (re.compile(r"[（(]\s*(?:增加|删除|修改|新增|补充)内容\s*[)）]"), "残留编辑批注"),
    (re.compile(r"由(?:单位|部门)根据三定方案|根据三定方案等相关规定中有关|中有关主要职能填写"), "残留模板提示语"),
    (re.compile(r"[（(][^（）()\n]{0,40}?(?:绩效目标管理工作情况|说明项目的总体情况|立项目的等|编报绩效目标的项目数量)"
                r"[^（）()\n]{0,60}[)）]"), "残留模板提示语"),
    (re.compile(r"[（(]\s*(?:简要)?(?:填写|说明)[^（）()\n]{2,40}[)）]"), "残留模板提示语"),
    (re.compile(r"[（(]仅有一个单位的部门[^（）()]{0,40}机构设置[^（）()]{0,12}[)）]"), "残留模板提示语"),
    (re.compile(r"[（(]无[^（）()]{1,14}收入的单位保留[^（）()]{4,50}[)）]"), "残留模板提示语"),
    (re.compile(r"[（(]不涉及的?不列[)）]"), "残留模板提示语"),
    (re.compile(r"[（(]制度名称[)）]"), "残留模板提示语"),
    (re.compile(r"(?:决算数|较[上20\d{2}年]*|同比)(?:大于小于|小于大于|增加减少|减少增加|增长下降|下降增长)"), "二选一模板语未处理"),
    (re.compile(r"列明公务接待\s*\d+\s*批次"), "疑似保留模板填报引导动词“列明”"),
)
#: “部门（单位）”只在指代本报告主体时算残留；“批复部门（单位）的年度预决算”、
#: 名词解释里的泛指都是正常用语。
_SCOPE_TEMPLATE_RE = re.compile(
    r"(?P<pre>本|年[，,]?|年度|局|委|会|办公室|中心|部|院|所|馆|站|队|处|室|校|园|街道办事处|政府)?"
    r"(?P<hit>部门\s*[（(]\s*单位\s*[)）]|单位\s*[（(]\s*部门\s*[)）])"
    r"(?P<post>共有|收支|政府采购|面向中小企业|一般公共预算财政拨款|预算公开表|决算公开表|无机关运行经费|编报绩效)?"
)
_X_DIGIT_RE = re.compile(r"(?<![A-Za-z0-9])[XxＸｘ×]\s?[0-9](?=\s*(?:辆|台|个|人|家|万元|元|%|项|次|批|套))")


def _narrative_flat_blocks(doc: Document, page: int, text: str) -> List[Tuple[str, List[int]]]:
    """把同页相邻的叙述行拼成无空白字符块并保留原文索引，兼顾跨行换行与跳过表格区。"""
    blocks: List[Tuple[str, List[int]]] = []
    cur_chars: List[str] = []
    cur_pos: List[int] = []
    prev_end: int | None = None
    for offset, line in page_narrative(doc, page, text):
        if prev_end is not None and offset - prev_end > 4 and cur_chars:
            blocks.append(("".join(cur_chars), cur_pos))
            cur_chars, cur_pos = [], []
        for idx, ch in enumerate(line):
            if not ch.isspace():
                cur_chars.append(ch)
                cur_pos.append(offset + idx)
        prev_end = offset + len(line)
    if cur_chars:
        blocks.append(("".join(cur_chars), cur_pos))
    return blocks


class CMM008_TemplateResidue(Rule):
    code, severity = "CMM-008", "warn"
    desc = "模板残留、编辑批注与占位误植（预/决算通用，清单 D-05/D-06）"

    def apply(self, doc: Document) -> List[Issue]:
        from .checklist_identity_rules import canonical_org_name, name_mentions

        canon = canonical_org_name(doc, name_mentions(doc)) or ""
        canon_variants: List[str] = []
        if canon:
            base = re.sub(r"[（(](?:本级|本部)[)）]$", "", canon)
            for candidate in (canon, base, re.split(r"[（(]", base, maxsplit=1)[0]):
                if candidate and len(candidate) >= 4 and candidate not in canon_variants:
                    canon_variants.append(candidate)
        org_suffix_re = (
            re.compile(
                r"(?P<org>" + "|".join(re.escape(v) for v in sorted(canon_variants, key=len, reverse=True)) + r")"
                r"(?:[（(](?:本级|本部)[)）])?"
                r"(?P<hit>[（(](?:部门|单位)[)）]|(?:部门|单位))"
                r"(?=共有|设[\d０-９一二三四五六七八九十百]+|设下列|内设|实有|没有|无(?![锡关])|年度)"
            )
            if canon_variants
            else None
        )
        issues: List[Issue] = []
        for page, text in iter_pages(doc):
            hits: List[Tuple[int, int, str, str]] = []
            for offset, line in page_narrative(doc, page, text):
                for pattern, label in _TEMPLATE_PATTERNS:
                    for match in pattern.finditer(line):
                        hits.append((offset + match.start(), offset + match.end(), label, "line"))
                for match in _SCOPE_TEMPLATE_RE.finditer(line):
                    if match.group("pre") or match.group("post"):
                        hits.append((offset + match.start("hit"), offset + match.end("hit"), "部门/单位二选一模板语未处理", "line"))
                for match in _X_DIGIT_RE.finditer(line):
                    hits.append((offset + match.start(), offset + match.end(), "疑似误植字符", "line"))
            for block_flat, block_pos in _narrative_flat_blocks(doc, page, text):
                for pattern, label in _TEMPLATE_PATTERNS:
                    for match in pattern.finditer(block_flat):
                        s, e = flat_span(block_pos, match.start(), match.end())
                        hits.append((s, e, label, "flat"))
                if org_suffix_re is not None:
                    for match in org_suffix_re.finditer(block_flat):
                        s, e = flat_span(block_pos, match.start("hit"), match.end("hit"))
                        hits.append((s, e, "主体全称后残留模板“部门/单位”字样", "flat"))
            taken: List[Tuple[int, int]] = []
            for start, end, label, _src in sorted(hits, key=lambda h: (h[0], -(h[1] - h[0]))):
                if any(start < e and s < end for s, e in taken):
                    continue
                taken.append((start, end))
                phrase = text[start:end].strip()
                tail = text[end:end + 8]
                line_start = text.rfind("\n", 0, start) + 1
                line_head = text[line_start:end + 8]
                issues.append(issue_at(
                    self, f"{label}：“{phrase}”，请按实际情况择一保留或删除。",
                    page, text, start, end,
                    severity=("info" if (re.search(r"(?:预算|决算)公开表", tail)
                                         or (label.startswith("部门/单位") and _HEADING_LINE_RE.match(line_head)))
                              else "warn"),
                    checklist_item="D-05" if label != "疑似误植字符" else "D-06",
                ))
        if report_kind(doc) == "final" or (getattr(getattr(doc,"document_profile",None),"writing_scope",{}) or {}).get("domain")=="budget":
            from src.services.material_writing import identity_document
            template_doc=identity_document(doc)
            resolution = getattr(getattr(doc, "document_profile", None), "writing_scope", {}) or {}
            snapshot = resolution.get("snapshot") or {}
            if snapshot.get("available") and (snapshot.get("capability_scope") or {}).get("residue"):
                prompts = (snapshot.get("effective_config") or (snapshot.get("content") or {}).get("config") or {}).get("prompts") or []
                if report_kind(doc) == "final":
                    # 决算条件表提示语由 V33-234 按两张条件表成组报告；同源问题不重复确认。
                    from .native_disclosure_semantics import _TEMPLATE as _CONDITIONAL_TABLE_PROMPT
                    prompts = [p for p in prompts if not _CONDITIONAL_TABLE_PROMPT.fullmatch(p)]
                for page, text in iter_pages(template_doc):
                    flat, positions = page_flat(template_doc, page, text)
                    for prompt in prompts:
                        for match in re.finditer(re.escape(prompt), flat):
                            prefix = flat[max(0,match.start()-20):match.start()]
                            # 正常引用和示例不直接认定为残留；完整提示语才参与正式检查。
                            if re.search(r"(?:示例|引用|例如|说明模板)[^。]*$", prefix) or (prefix.count('“') > prefix.count('”')):
                                continue
                            start, end = flat_span(positions,match.start(),match.end())
                            if any(i.location.get("page")==page and start<=i.location.get("pos",-1)<end for i in issues):
                                continue
                            issues.append(issue_at(self, "已审核模板的编报提示语未清理：“"+prompt+"”。",
                                page,text,start,end,severity="warn",checklist_item="D-05",template_package=snapshot.get("package_id"),template_anchor=prompt))
        return issues


# ---------------------------------------------------------------------------
# CMM-009 错别字/漏字/病句高精度词表（清单 D-01 / D-03 / D-08）
# ---------------------------------------------------------------------------

#: (正则, 问题描述, 建议)。只收财政公开材料里确定无歧义的写法，其余交 AI 语义复核。
_TYPO_LEXICON: Sequence[Tuple[re.Pattern[str], str, str]] = (
    (re.compile(r"咨询付(?![费款])"), "错别字", "“咨询付”应为“咨询费”"),
    (re.compile(r"(?:补贴|资金|工资|奖金|补助|津贴|经费|抚恤金)放发|放发(?=补贴|资金|工资|奖金|补助|津贴|经费|抚恤金)"),
     "错别字", "“放发”应为“发放”"),
    (re.compile(r"科技技术(?=普及|研究|服务)"), "错别字", "“科技技术”应为“科学技术”"),
    (re.compile(r"公务车(?=购置|运行|用车)"), "错别字", "应为“公务用车”"),
    (re.compile(r"(?<=预算)拨(?=支出)"), "漏字", "“预算拨支出”漏“款”字，应为“预算拨款支出”"),
    (re.compile(r"(?<![行])政事业单位(?=养老|医疗|离退休)"), "漏字", "“政事业单位”漏“行”字"),
    (re.compile(r"(?<=其他)行政事业(?=养老|医疗)"), "漏字", "“行政事业养老/医疗”漏“单位”二字"),
    (re.compile(r"(?:事业|拨款|其他|经营|补助|上缴)收(?=\s*\d[\d,]*(?:\.\d+)?\s*万?元)"), "漏字", "“收”后漏“入”字"),
    (re.compile(r"主要用(?=由|人口|扶持|发放|支付|保障|开展|购买|购置|补助)"), "漏字", "“主要用”后漏“于”字"),
    (re.compile(r"主要用于\s*[:：]?\s*无\s*[,，。；;]"), "语句不通", "“主要用于无”语义不通，请改写"),
)


class CMM009_TypoLexicon(Rule):
    code, severity = "CMM-009", "warn"
    desc = "错别字、漏字与病句（高精度词表，预/决算通用，清单 D-01/D-03/D-08）"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        for page, text in iter_pages(doc):
            flat, positions = page_flat(doc, page, text)
            for pattern, kind, advice in _TYPO_LEXICON:
                for match in pattern.finditer(flat):
                    start, end = flat_span(positions, match.start(), match.end())
                    issues.append(issue_at(
                        self, f"{kind}：{advice}。", page, text, start, end,
                        severity="warn", checklist_item="D-01" if kind == "错别字" else "D-03",
                    ))
        return issues


# ---------------------------------------------------------------------------
# CMM-010 金额数字格式（清单 C-15）
# ---------------------------------------------------------------------------

_UNIT = r"\s*(?:万元|亿元|元)"
_FORMAT_PATTERNS: Sequence[Tuple[re.Pattern[str], str]] = (
    (re.compile(r"(?<![\d.,，])\d+\.\d{1,3}\.\d+" + _UNIT), "用句点作千分位分隔"),
    (re.compile(r"(?<![\d.])\d[\d,]*\.\d+\." + _UNIT), "金额后多一个点号"),
    (re.compile(r"(?<![\d.])\d+\.\.\d+"), "双小数点"),
    (re.compile(r"(?<![\d.])\d{1,3}[，﹐]\d{3}(?:[，﹐,]\d{3})*(?:\.\d+)?" + _UNIT), "千分位使用了中文全角逗号"),
    (re.compile(r"(?<![\d,，.])\d{1,3}(?:,\d{3})*,(?:\d{1,2}|\d{4,})(?:\.\d+)?" + _UNIT), "千分位错位"),
    (re.compile(r"(?<![\d,，.])\d{4,}(?:,\d{3})+(?:\.\d+)?" + _UNIT), "千分位错位"),
)
_MANY_DECIMALS_RE = re.compile(r"(?<![\d.])\d[\d,]*\.\d{3,}(?=\s*(?:万元|亿元))")
#: 预算侧百分比小数位（清单 C-09）；决算侧由 V33-232 报告。
_PERCENT_DECIMALS_RE = re.compile(r"(?<![\d.])\d+\.\d{3,}(?=\s*[%％])")


class CMM010_AmountFormat(Rule):
    code, severity = "CMM-010", "warn"
    desc = "金额数字格式规范（预/决算通用，清单 C-15）"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        decimals: List[Tuple[int, str, int, int]] = []
        for page, text in iter_pages(doc):
            flat, positions = page_flat(doc, page, text)
            taken: List[Tuple[int, int]] = []
            for pattern, label in _FORMAT_PATTERNS:
                for match in pattern.finditer(flat):
                    span = (match.start(), match.end())
                    if any(span[0] < e and s < span[1] for s, e in taken):
                        continue
                    taken.append(span)
                    start, end = flat_span(positions, *span)
                    issues.append(issue_at(
                        self, f"金额数字格式不规范（{label}）：“{match.group(0).strip()}”，"
                        "应使用半角逗号作千分位、保留一个小数点（如 7,985.49万元）。",
                        page, text, start, end, severity="warn", checklist_item="C-15",
                        defect_type="invalid_text_number_format",
                        raw_value=match.group(0).strip(),
                    ))
            for match in _MANY_DECIMALS_RE.finditer(flat):
                if not any(match.start() < e and s < match.end() for s, e in taken):
                    start, end = flat_span(positions, match.start(), match.end())
                    decimals.append((page, text, start, end))
        # 表格单元格内不重复印“万元”，但仍可能出现句点作千分位分隔（如“2.359.46”）或双小数点：
        # 按原件表格单元格补扫非法金额格式，交付正式格式缺陷并供下游 cell_unbound 连带归并。
        artifact = getattr(doc, "parse_artifact", None)
        if artifact is not None:
            _TABLE_INVALID_NUM_RE = re.compile(
                r"^-?(?:\d{1,3}(?:\.\d{3})+\.\d{1,2}|\d[\d,]*\.\.\d+"
                r"|\d{1,3}(?:,\d{3})*,(?:\d{1,2}|\d{4,})\.\d{1,2}|\d{4,}(?:,\d{3})+\.\d{1,2})$"
            )
            _COL_CELL_REF_RE = re.compile(r"^([^:]+):r\d+c(\d+)$")
            _HEADER_TO_INDICATOR = {
                "基本支出": "basic_actual",
                "项目支出": "project_actual",
                "本年支出合计": "total_actual",
                "支出合计": "total_actual",
                "合计": "total_actual",
                "上缴上级支出": "to_superior_actual",
                "经营支出": "operational_actual",
                "对附属单位补助支出": "subsidiary_actual",
            }
            fact_col_indicators: Dict[Tuple[str, str, int], set[str]] = {}
            fuid_col_indicators: Dict[Tuple[str, int], set[str]] = {}
            fc_obj = getattr(doc, "fact_context", None)
            for fact in (getattr(fc_obj, "facts", None) or ()):
                ftable = str(getattr(fact, "table_code", "") or "")
                findicator = str(getattr(fact, "indicator", "") or "").strip()
                if not ftable or not findicator:
                    continue
                for ref in (getattr(fact, "extra_dims", None) or {}).get("evidence_refs") or ():
                    if not isinstance(ref, dict):
                        continue
                    ref_cid = str(ref.get("source_cell_id") or "").strip()
                    m_cid = _COL_CELL_REF_RE.match(ref_cid)
                    if m_cid:
                        col_idx = int(m_cid.group(2))
                        fact_col_indicators.setdefault(
                            (ftable, m_cid.group(1), col_idx), set()
                        ).add(findicator)
                        fuid_col_indicators.setdefault(
                            (m_cid.group(1), col_idx), set()
                        ).add(findicator)
            seen_table_cells: set[Tuple[int, str, str]] = set()
            all_frags = list(getattr(artifact, "table_fragments", []) or []) + list(
                getattr(artifact, "physical_fragments", []) or []
            )
            for frag in all_frags:
                tcode = str(getattr(frag, "table_code", "") or "")
                fuid = str(getattr(frag, "fragment_uid", "") or "")
                for cell in getattr(frag, "cells", []) or []:
                    if getattr(cell, "is_header", False):
                        continue
                    raw = str(getattr(cell, "raw_text", "") or "").strip()
                    if not raw or not _TABLE_INVALID_NUM_RE.fullmatch(raw):
                        continue
                    c_page = int(getattr(cell, "page_number", 0) or 0)
                    if c_page <= 0:
                        continue
                    orig_fuid = str(getattr(cell, "origin_fragment_uid", None) or fuid)
                    raw_orig_row = getattr(cell, "origin_row_idx", None)
                    orig_row = raw_orig_row if raw_orig_row is not None else cell.row_idx
                    raw_orig_col = getattr(cell, "origin_col_idx", None)
                    orig_col = raw_orig_col if raw_orig_col is not None else cell.col_idx
                    cid = f"{orig_fuid}:r{orig_row}c{orig_col}"
                    dedup_key = (c_page, cid, raw)
                    if dedup_key in seen_table_cells:
                        continue
                    seen_table_cells.add(dedup_key)
                    col_indicators = fact_col_indicators.get((tcode, orig_fuid, int(orig_col)))
                    if not col_indicators:
                        col_indicators = fuid_col_indicators.get((orig_fuid, int(orig_col)))
                    col_indicator = (
                        next(iter(col_indicators))
                        if col_indicators and len(col_indicators) == 1
                        else ""
                    )
                    if not col_indicator:
                        header_texts = [
                            re.sub(r"\s+", "", str(getattr(hc, "raw_text", "") or ""))
                            for hc in (getattr(frag, "cells", []) or [])
                            if getattr(hc, "is_header", False) and hc.col_idx == cell.col_idx
                        ]
                        if not header_texts:
                            for hdr_row in (getattr(frag, "rows", []) or [])[:3]:
                                if 0 <= cell.col_idx < len(hdr_row):
                                    val = re.sub(r"\s+", "", str(hdr_row[cell.col_idx] or ""))
                                    if val:
                                        header_texts.append(val)
                        for ht in reversed(header_texts):
                            if ht in _HEADER_TO_INDICATOR:
                                col_indicator = _HEADER_TO_INDICATOR[ht]
                                break
                    row_label = ""
                    row_code = ""
                    if 0 <= cell.row_idx < len(getattr(frag, "rows", []) or []):
                        raw_row = frag.rows[cell.row_idx]
                        first_cell = re.sub(r"\s+", "", str(raw_row[0] or "")) if raw_row else ""
                        code_m = re.match(r"^(\d{3,9})(?:$|[^\d])", first_cell)
                        if code_m:
                            row_code = code_m.group(1)
                        row_vals = [
                            re.sub(r"\s+", "", str(v or ""))
                            for v in raw_row[:2]
                            if str(v or "").strip()
                        ]
                        if row_vals:
                            row_label = " ".join(row_vals)
                    if not row_code and row_label:
                        code_m = re.match(r"^\s*(\d{3,9})(?:\s|$)", row_label)
                        if code_m:
                            row_code = code_m.group(1)
                    row_hint = f"「{row_label}」" if row_label else ""
                    issues.append(self._issue(
                        f"表格金额数字格式非法（用句点作千分位分隔或双小数点）：{row_hint}“{raw}”（第{c_page}页），"
                        "应使用半角逗号作千分位、保留一个小数点（如 2,359.46）。",
                        {
                            "page": c_page, "checklist_item": "C-15",
                            "defect_type": "invalid_table_number_format",
                            "table_code": tcode or None, "source_cell_id": cid,
                            "raw_value": raw, "row": row_label or None,
                            "row_code": row_code or None, "column": col_indicator or None,
                        },
                        evidence_text=raw,
                    ))
        if report_kind(doc) == "budget":
            percents = []
            for page, text in iter_pages(doc):
                flat, positions = page_flat(doc, page, text)
                for match in _PERCENT_DECIMALS_RE.finditer(flat):
                    percents.append((page, text, *flat_span(positions, match.start(), match.end())))
            if percents:
                page, text, start, end = percents[0]
                issues.append(issue_at(
                    self, f"百分比小数位不统一：全文共 {len(percents)} 处百分比超过两位小数（如“{text[start:end]}%”），"
                    "应统一保留两位小数。", page, text, start, end, severity="info", checklist_item="C-09",
                    occurrences=len(percents),
                ))
        if decimals:
            # 整篇统一按 4~6 位小数书写的材料逐处报会淹没其他问题，汇总成一条。
            # 清单 C-15 把小数位不统一列为可复核的格式问题（low），不是纯提示；
            # 逐处引用一并给出，避免只用第一处代表全部出现点。
            page, text, start, end = decimals[0]
            sample = text[start:end]
            issues.append(issue_at(
                self, f"金额小数位不统一：全文共 {len(decimals)} 处万元金额超过两位小数（如“{sample}万元”），"
                "应统一四舍五入保留两位小数。",
                page, text, start, end, severity="low", checklist_item="C-15",
                occurrences=len(decimals),
                table_refs=[{"page": p, "span": unique_quote(t, a, b), "role": "occurrence"}
                            for p, t, a, b in decimals],
            ))
        issues.extend(self._zero_one_decimal_issues(doc))
        issues.extend(self._missing_thousands_issues(doc))
        return issues

    def _zero_one_decimal_issues(self, doc: Document) -> List[Issue]:
        """R9-小数位：0/1 位小数的金额与百分比也属“未保留两位”。

        整数金额不限于“万元”：正文“年初预算为0 元”“采购金额0 元”同样
        未保留两位小数；单位后允许换行/空白（“0\\n元”）。
        """
        one_dec_amount = re.compile(r"(?<![\d.,，])(\d[\d,]*)\.(\d)\s*(万元|元)(?![/／每])")
        int_amount = re.compile(r"(?<![\d.,，])(\d{1,3}(?:,\d{3})+|\d+)\s*(?:万元|元)(?![/／每])")
        one_dec_pct = re.compile(r"(?<![\d.,，])(\d+)\.(\d)\s*[%％]")
        int_pct = re.compile(r"(?<![\d.,，])(\d+)\s*[%％]")
        hits: List[Tuple[int, str, int, int]] = []
        rate_ctx = re.compile(r"(?:单价|标准|每人|每天|每月|每年|人均|每次|每台|每平方米)\S{0,6}$")
        for page, text in iter_pages(doc):
            flat, positions = page_flat(doc, page, text)
            for pattern in (one_dec_amount, int_amount, one_dec_pct, int_pct):
                for match in pattern.finditer(flat):
                    before = flat[max(0, match.start() - 14):match.start()]
                    if pattern is not one_dec_pct and rate_ctx.search(before):
                        continue
                    hits.append((page, text, *flat_span(positions, match.start(), match.end())))
        if not hits:
            return []
        page, text, start, end = _primary_hit(hits)
        sample = text[start:end].strip()
        return [issue_at(
            self, f"金额或百分比小数位不统一：全文共 {len(hits)} 处未保留两位小数（如“{sample}”），"
            "金额与百分比均应统一保留两位小数。",
            page, text, start, end, severity="low", checklist_item="C-15", occurrences=len(hits),
            table_refs=[{"page": p, "span": unique_quote(t, a, b), "role": "occurrence"} for p, t, a, b in hits],
        )]

    def _missing_thousands_issues(self, doc: Document) -> List[Issue]:
        """R9-千分位：金额 ≥1000 未按半角逗号分千分位。

        单位支持“万元/元”且允许跨行；正文“年初预算为7750.99\\n元”也是
        金额，不因单位在下一行或不是表格而漏检。
        """
        pattern = re.compile(r"(?<![\d.,，])(\d{4,})(?:\.\d+)?\s*(?:万元|元)(?![/／每])")
        hits: List[Tuple[int, str, int, int]] = []
        for page, text in iter_pages(doc):
            flat, positions = page_flat(doc, page, text)
            for match in pattern.finditer(flat):
                hits.append((page, text, *flat_span(positions, match.start(), match.end())))
        if not hits:
            return []
        page, text, start, end = _primary_hit(hits)
        sample = text[start:end].strip()
        return [issue_at(
            self, f"金额未按半角逗号分千分位：全文共 {len(hits)} 处（如“{sample}”），"
            "应写作 1,234.56 万元。",
            page, text, start, end, severity="low", checklist_item="C-15", occurrences=len(hits),
            table_refs=[{"page": p, "span": unique_quote(t, a, b), "role": "occurrence"} for p, t, a, b in hits],
        )]


# ---------------------------------------------------------------------------
# CMM-011 金额单位应为万元（清单 C-14，AGENTS.md R001）
# ---------------------------------------------------------------------------

_YUAN_AMOUNT_RE = re.compile(r"(?<![\d.,，])(\d[\d,]*(?:\.\d+)?)\s*元(?![/／每])")
_YUAN_RATE_CONTEXT_RE = re.compile(r"(?:单价|标准|每人|每天|每月|每年|人均|每次|每台|补助标准|收费)\S{0,6}$")

# 2A：正文金额漏写单位“万元”——金额带小数、后接“占X%”，且同段存在万元金额。
# R3（2026-11-20 复审）：异常字串（"54,65.41"、"5,465.41.00"）必须整段保留，
# 引文与校正目标不得截成合法前缀，所以小数组用 + 允许多个小数点连写。
_MISSING_UNIT_RE = re.compile(r"(?<![\d.,，])(\d[\d,]*(?:\.\d+)+)\s*(?=[，,；;]?\s*占)")
_SIBLING_WAN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?\s*万元")
_MISSING_UNIT_SUBJECT_RE = re.compile(r"(?:支出|收入|预算|决算)[^，。；]{0,12}$")
# 2A：零值金额写作“0 元”，但同段其余金额以万元列示。
_ZERO_YUAN_RE = re.compile(r"(?<![\d.,，])0(?:\.0+)?\s*元")
_ZERO_UNIT_BEFORE_RE = re.compile(
    r"(?:年初预算|预算数|支出决算|收入决算|决算数|经费支出|费支出)为?\s*$"
    r"|(?:均为|因公出国[（(]境[）)]费支出|公务用车购置(?:及运行(?:维护)?费)?支出|公务接待费支出)\s*$"
)
# D0 RC-3b：带小数的金额直接跟在“年初预算为/支出决算为/决算数为”等金额
# 语境词后且不带任何单位——同段其余金额以万元列示时判漏写“万元”
# （宜川部门决算 P29"支出决算为 4.19。"实证）。
# R3（2026-11-20 复审）：小数组 + 允许捕获完整异常字串（"5,465.41.00"），
# 引文不得停在第一个小数点截成合法前缀。
# 2026-12-07：扩展整数 0 与三公经费头（如“年初预算为 0”“公务接待费为 0.00”），
# 以及项目延期/追加后的小数裸金额（“项目延期 3,795.25。”）。
_AFTER_HEAD_AMOUNT_RE = re.compile(
    r"(?:(?:年初预算|预算数|支出决算|收入决算|决算数|决算|预算"
    r"|公务接待费|因公出国[（(]境[）)]费|公务用车购置及运行(?:维护)?费)为?是?"
    r"|(?:延期|追加|压减|调增|调减))\s*"
    r"(?P<amount>\d[\d,]*(?:\.\d+)+|0)(?![\d.%．])"
)


_DUPLICATED_UNIT_RE = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)\s*(万万元|亿亿元|元元|万元万)"
)

# 2026-12-07：金额后只写“万”再接标点（司法干部学校 P21“国内公务接待支出
# 0.08 万（含外宾接待支出 0 万元）”），或明确金额语境后单写“万”再接“以上/以下/经费/采购”。
# 完整“万元/万人/万件/万吨”及非金额人口/面积/数量场景不在此列；跨页把“元”切到下一页时另行排除。
_LONE_WAN_RE = re.compile(
    r"(?<![\d.,，])(?P<amount>\d[\d,]*(?:\.\d+)?)万"
    r"(?=\s*(?:[，,。．.；;、：:！!？?）)\]】」』”\"’'（(《》〈〉]|$))"
)
_LONE_WAN_CONTEXT_RE = re.compile(
    r"(?:"
    r"(?:单价|设备|价值|资产|金额)\s*(?P<a1>\d[\d,]*(?:\.\d+)?)万(?=\s*(?:[（(]?含[）)]?)?(?:以上|以下|以内))"
    r"|(?:项目|新增|追加|节约|安排|经费|资金|支出|预算|决算)[^。；，：:\n]{0,26}?(?<![\d.,，])(?P<a2>\d[\d,]*(?:\.\d+)?)万"
    r"(?=\s*(?:出国经费|经费|政府采购|采购|资金|预算|决算|支出))"
    r")"
)
_NON_MONETARY_BEFORE_RE = re.compile(
    r"(?P<unit_obj>人口|人数|人次|面积|平方米|平米|公顷|亩|馆藏|藏书|图书|件数|访问量|点击量|"
    r"浏览量|阅读量|用户|观众|游客|学生|学员|病人|患者|病例|里程|公里|千米|吨|千瓦时|"
    r"度电|立方米|册|份|条|项(?!目)|笔|次|(?<![个法])人(?!员|民))\S{0,10}\s*$"
)
_MONETARY_HINT_RE = re.compile(
    r"(?:支出|预算|决算|金额|经费|费用|收入|拨款|资金|资产|价值|单价|采购|拨付|补助|(?<!免)费)"
)


def _is_non_monetary_context(before: str) -> bool:
    """按当前分句末尾数字所指代的对象判定是否为计数/非金额语境（保留冒号前对象）。"""
    clause = re.split(r"[，,。；;\n]", before)[-1]
    non_m = _NON_MONETARY_BEFORE_RE.search(clause)
    if not non_m:
        return False
    tail_after_obj = clause[non_m.end("unit_obj"):]
    return not bool(_MONETARY_HINT_RE.search(tail_after_obj))
_MISPLACED_WAN_RE = re.compile(
    r"(?:金额|预算|决算|支出|收入|经费|费用)万\s*(?P<amount>\d[\d,]*(?:\.\d+)?)\s*元"
)


class CMM011_AmountUnitWan(Rule):
    code, severity = "CMM-011", "warn"
    desc = "说明正文金额单位应为万元（预/决算通用，清单 C-14 / R001）"

    def apply(self, doc: Document) -> List[Issue]:
        issues: List[Issue] = []
        integer_hits: List[Tuple[int, str, int, int]] = []
        flat_pages = [
            (page, text, *page_flat(doc, page, text))
            for page, text in iter_pages(doc)
        ]
        for idx, (page, text, flat, positions) in enumerate(flat_pages):
            next_flat = (
                flat_pages[idx + 1][2]
                if idx + 1 < len(flat_pages) and flat_pages[idx + 1][0] == page + 1
                else ""
            )
            for match in _DUPLICATED_UNIT_RE.finditer(flat):
                start, end = flat_span(positions, match.start(), match.end())
                literal = text[start:end].strip()
                issues.append(issue_at(
                    self, f"金额单位书写有误（重复单位）：“{literal}”，请核对并修正原文单位。",
                    page, text, start, end, severity="warn", checklist_item="C-14",
                ))
            for match in _LONE_WAN_RE.finditer(flat):
                # 页末“万”接下一页“元/人/件…”时属于跨页折行，不是漏“元”。
                if match.end() == len(flat) and next_flat[:1] in {"元", "人", "件", "吨", "亩", "台", "辆", "次"}:
                    continue
                before = flat[max(0, match.start() - 24):match.start()]
                if _is_non_monetary_context(before):
                    continue
                start, end = flat_span(positions, match.start(), match.end())
                literal = text[start:end].strip()
                issues.append(issue_at(
                    self, f"金额单位漏写“元”字：“{literal}”，金额应以“万元”为单位。",
                    page, text, start, end, severity="warn", checklist_item="C-14",
                ))
            for match in _LONE_WAN_CONTEXT_RE.finditer(flat):
                num_group = "a1" if match.group("a1") else "a2"
                val_start = match.start(num_group)
                val_end = match.end()
                before = flat[max(0, val_start - 24):val_start]
                if _is_non_monetary_context(before):
                    continue
                start, end = flat_span(positions, val_start, val_end)
                literal = text[start:end].strip()
                issues.append(issue_at(
                    self, f"金额单位漏写“元”字：“{literal}”，金额应以“万元”为单位。",
                    page, text, start, end, severity="warn", checklist_item="C-14",
                ))
            misplaced_spans: List[Tuple[int, int]] = []
            for match in _MISPLACED_WAN_RE.finditer(flat):
                misplaced_spans.append((match.start(), match.end()))
                start, end = flat_span(positions, match.start(), match.end())
                literal = text[start:end].strip()
                issues.append(issue_at(
                    self, f"金额单位位置错置：“{literal}”，应将“万”字置于“元”之前写作“{match.group('amount')}万元”。",
                    page, text, start, end, severity="warn", checklist_item="C-14",
                ))
            for match in _YUAN_AMOUNT_RE.finditer(flat):
                if any(ms <= match.start() < me for ms, me in misplaced_spans):
                    continue
                before = flat[max(0, match.start() - 12):match.start()]
                if re.search(r"[万亿千百]$", before) or _YUAN_RATE_CONTEXT_RE.search(before):
                    continue
                raw = match.group(1).replace(",", "")
                try:
                    value = float(raw)
                except ValueError:
                    continue
                if value == 0:
                    continue
                start, end = flat_span(positions, match.start(), match.end())
                if "." in raw:
                    issues.append(issue_at(
                        self, f"金额单位疑似漏写“万”字：“{match.group(0).strip()}”，说明正文金额应以万元为单位。",
                        page, text, start, end, severity="warn", checklist_item="C-14",
                    ))
                else:
                    integer_hits.append((page, text, start, end))
            # 2A：同段（按句号切段，含并列分项）内存在万元金额时，
            # 缺失单位的金额与“0 元”才判定为漏写万元，避免单价/人数/编码误判。
            for paragraph in re.finditer(r"[^。]{0,800}。?", flat):
                chunk = paragraph.group(0)
                if not _SIBLING_WAN_RE.search(chunk):
                    continue
                for match in _MISSING_UNIT_RE.finditer(chunk):
                    before = chunk[max(0, match.start() - 24):match.start()]
                    subject = _MISSING_UNIT_SUBJECT_RE.search(before)
                    if not subject:
                        continue
                    if "." not in match.group(1):
                        continue
                    # 引文连同“支出/收入…”科目名一起给出：只引金额无法说明是
                    # 哪一项漏了万元，也无法与金标的“科目+金额”出现点对齐。
                    # 科目名常是“自然资源海洋气象等支出”这类长词，subject
                    # 只命中末尾“支出”，需要继续向前并入连续汉字。
                    prefix = re.search(r"[\u4e00-\u9fff]{2,20}$", before[:subject.start()])
                    extend = (subject.end() - subject.start()) + (
                        len(prefix.group(0)) if prefix else 0)
                    offset = paragraph.start() + match.start() - extend
                    start, end = flat_span(positions, offset,
                                           paragraph.start() + match.end())
                    literal = text[start:end].strip()
                    issues.append(issue_at(
                        self, f"金额缺少单位“万元”：“{literal}”，同段其余金额均以万元列示。",
                        page, text, start, end, severity="warn", checklist_item="C-14",
                    ))
                # D0 RC-3b：金额语境词后的小数金额或“0”缺单位（同段有万元依据）
                for match in _AFTER_HEAD_AMOUNT_RE.finditer(chunk):
                    if match.group(0).startswith(("延期", "追加", "压减", "调增", "调减")) and "." not in match.group("amount"):
                        continue
                    before = chunk[max(0, match.start() - 14):match.start()]
                    if re.search(r"[万亿千百]$", before):
                        continue
                    abs_end = paragraph.start() + match.end("amount")
                    if abs_end + 6 > len(flat) and next_flat:
                        # 跨页折行把“万元”切到下一页页首时，拼接相邻下一页首部再判单位。
                        after = flat[abs_end:] + next_flat[:8]
                    else:
                        after = flat[abs_end:abs_end + 8]
                    # 2026-11-16：后接“万万元/元元”等重复单位时，缺单位问题
                    # 由重复单位检查独立报出；同一处不能再追加一条“缺少万元”。
                    if re.match(
                        r"\s*(?:万万元|亿亿元|元元|万元万|元|万元|亿元|％|%"
                        r"|万(?=\s*[，,。．.；;、：:！!？?）)\]】」』”\"’'（(《》〈〉]|$)"
                        r"|辆|个|台|次|批|人|名|项|件|份)",
                        after,
                    ):
                        # “支出决算为 0.13 万（…”由 CMM-011 漏“元”检查
                        # 精确指向“0.13 万”，此处不再重复报“缺单位”。
                        continue
                    # 引文含金额语境词起点，能说明是哪个槽位漏了万元
                    head_start, end = flat_span(positions,
                                                paragraph.start() + match.start(),
                                                paragraph.start() + match.end("amount"))
                    literal = text[head_start:end].strip()
                    issues.append(issue_at(
                        self, f"金额缺少单位“万元”：“{literal}”，同段其余金额均以万元列示。",
                        page, text, head_start, end, severity="warn", checklist_item="C-14",
                    ))
                for match in _ZERO_YUAN_RE.finditer(chunk):
                    before = chunk[max(0, match.start() - 24):match.start()]
                    if not _ZERO_UNIT_BEFORE_RE.search(before):
                        continue
                    start, end = flat_span(positions, paragraph.start() + match.start(),
                                           paragraph.start() + match.end())
                    literal = text[start:end].strip()
                    issues.append(issue_at(
                        self, f"零值金额单位写作“元”：“{literal}”，同段其余金额均以万元列示，应统一为“0万元”。",
                        page, text, start, end, severity="warn", checklist_item="C-14",
                    ))
        if integer_hits:
            page, text, start, end = integer_hits[0]
            issues.append(issue_at(
                self, f"说明正文共 {len(integer_hits)} 处金额以“元”为单位（如“{text[start:end].strip()}”），"
                "按规范应统一换算为万元并保留两位小数。",
                page, text, start, end, severity="info", checklist_item="C-14",
                occurrences=len(integer_hits),
            ))
        return issues


# ---------------------------------------------------------------------------
# CMM-012 年度表述（清单 B-05）
# ---------------------------------------------------------------------------

_FIVE_DIGIT_YEAR_RE = re.compile(r"(?<!\d)20\d{3}(?=年)")
_THREE_DIGIT_YEAR_RE = re.compile(r"(?<![\d.])20\d(?=年度?(?:部门|单位)?(?:预算|决算|“|\"))")
_MISSING_YEAR_UNIT_RE = re.compile(r"(?<!\d)(20[12]\d)度(?![量温湿角速强密浓纯精度假°℃])")
_COMPARE_RE = re.compile(r"(?:比|较|与|同)(20\d{2})年(度)?(年初|全年|调整|预算|决算|执行|相比|同期|比较|实际|增加|减少|增长|下降)?")
_FINAL_CONTEXT_RE = re.compile(
    r"(?<![比较与同至])(20\d{2})年度?(?:部门|单位)?(?:决算(?:编制范围|表|情况说明|报告)"
    r"|无(?:政府性基金|国有资本经营)预算"
    r"|无(?:财政拨款)?(?:[“\"]?三公[”\"]?经费|机关运行经费)(?:财政拨款)?(?:支出|开支)?"
    r"|[“\"]?三公[”\"]?经费(?:财政拨款)?支出决算)"
)
_EVAL_PROJ_YEAR_RE = re.compile(r"(?:编报绩效目标|绩效跟踪评价|绩效自评)的?(20\d{2})年度?项目")
_BUDGET_CONTEXT_RE = re.compile(
    r"(?<![比较与同至])(20\d{2})年(?:本部门|本单位)?(?:政府采购预算|[“\"]?三公[”\"]?经费预算|机关运行经费预算"
    r"|(?:单位|部门)?预算安排购置车辆)"
)


class CMM012_YearExpression(Rule):
    code, severity = "CMM-012", "warn"
    desc = "年度表述与报告年度一致（预/决算通用，清单 B-05）"

    def apply(self, doc: Document) -> List[Issue]:
        kind = report_kind(doc)
        year = report_year(doc)
        issues: List[Issue] = []
        for page, text in iter_pages(doc, skip_toc=False):
            flat, positions = page_flat(doc, page, text)

            def _emit(match: "re.Match[str]", message: str, severity: str = "warn",
                      *, _page=page, _text=text, _positions=positions) -> None:
                start, end = flat_span(_positions, match.start(), match.end())
                issues.append(issue_at(self, message, _page, _text, start, end,
                                       severity=severity, checklist_item="B-05"))

            for match in _FIVE_DIGIT_YEAR_RE.finditer(flat):
                _emit(match, f"年份书写有误：“{match.group(0)}年”不是有效年份，疑似笔误。")
            for match in _THREE_DIGIT_YEAR_RE.finditer(flat):
                _emit(match, f"年份书写有误：“{match.group(0)}年”缺位，疑似漏写数字。")
            for match in _MISSING_YEAR_UNIT_RE.finditer(flat):
                _emit(match, f"年份漏写“年”字：“{match.group(0)}”，应写作“{match.group(1)}年度”。")
            if year is None or kind not in {"budget", "final"}:
                continue
            for match in _COMPARE_RE.finditer(flat):
                compared_year = int(match.group(1))
                follower = match.group(3) or ""
                if compared_year == year:
                    if kind == "final" and follower in {"年初", "全年", "调整", "预算"}:
                        continue  # 决算数与本年度预算数对比是正常口径
                    _emit(match, f"比较年度有误：本报告为{year}年度，“{match.group(0)}”的比较年度应为{year - 1}年。")
                elif compared_year > year:
                    _emit(match, f"比较年度有误：本报告为{year}年度，“{match.group(0)}”不得晚于报告年度（应为{year - 1}年）。")
                elif compared_year < year - 1:
                    tail = flat[match.end():match.end() + 16]
                    yoy_verb = follower in {"增加", "减少", "增长", "下降", "同期", "相比", "比较"} or (
                        match.group(0).startswith(("比", "较"))
                        and follower in {"", "预算", "决算", "年初", "全年", "执行", "实际"}
                        and re.search(r"^(?:度)?[^\n。；;]{0,12}(?:增加|减少|增长|下降|持平)", tail)
                    )
                    if yoy_verb:
                        _emit(match, f"比较年度有误：本报告为{year}年度，“{match.group(0)}”的比较年度应为{year - 1}年。")
            context_re = _FINAL_CONTEXT_RE if kind == "final" else _BUDGET_CONTEXT_RE
            for match in context_re.finditer(flat):
                if int(match.group(1)) == year:
                    continue
                _emit(match, f"年度表述与报告年度不一致：本报告为{year}年度，正文写作“{match.group(0)}”。")
            eval_matches = list(_EVAL_PROJ_YEAR_RE.finditer(flat))
            has_current_eval = any(int(m.group(1)) == year for m in eval_matches)
            for match in eval_matches:
                ey = int(match.group(1))
                if ey > year or (ey < year - 1 and has_current_eval):
                    _emit(match, f"绩效评价年度表述异常：本报告为{year}年度，正文写作“{match.group(0)}”。")
        if year is None and kind in {"budget", "final"}:
            raise RuleDeferred(
                self.code, detail="未识别到报告年度，比较年度与报告语境年度无法核对",
                partial_issues=issues, unresolved_reasons=["未识别到报告年度"],
            )
        return issues


__all__ = [
    "CMM008_TemplateResidue",
    "CMM009_TypoLexicon",
    "CMM010_AmountFormat",
    "CMM011_AmountUnitWan",
    "CMM012_YearExpression",
    "checklist_text_anomaly_issues",
]
