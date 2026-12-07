"""空表说明属于披露证据，不是金额为零的财政事实。"""
from __future__ import annotations

import re

from .native_empty_operands import blank_term
from .rule_outcome import RuleDeferred, RuleNotApplicable


def empty_three_public_evidence(doc):
    """须同时具备原页无支出说明和十二个可核验的原生空格。"""
    context = getattr(doc, 'fact_context', None)
    if context is None:
        return None
    terms = []
    for stage in ('年初预算', '决算'):
        for indicator in ('total_actual', 'overseas', 'vehicle_purchase_operation',
                          'vehicle_purchase', 'vehicle_operation', 'reception'):
            term = blank_term(doc, 'FIN_07_three_public', indicator, code='total', stage=stage, calculation=False)
            if term is None:
                return None
            terms.append(term)
    pages = {term.extra_dims['native_blank_observation']['physical_page'] for term in terms}
    from .native_narrative_checks import _Text, _foreign_owner
    from .native_table_text import _inside_full_quotation
    from .narrative_zero_evidence import _frame_scope_spans, _is_assertive_context
    text = _Text.from_pages(getattr(doc, 'page_texts', []) or [])
    frames = _frame_scope_spans(text)
    # 表种、主体、年度和十二个原格均已在上方认证，表下等效措辞可省略
    # “财政拨款”“支出”；仍必须明确写“故本表无数据”，正文无支出不能代替。
    pattern = re.compile(
        r'(?:说明[：:]|注[：:])?[^。；]{0,100}(?:本年度|本年|20\d{2}年(?:度)?)(?:没有|无|未安排|未发生)'
        r'(?:一般公共预算)?(?:财政拨款)?["“”]?三公["“”]?经费'
        r'(?:(?:财政拨款)?(?:的)?(?:支出|预算|安排|拨款)*)*[，,]故本表无数据[。]?'
    )
    for match in pattern.finditer(text.compact):
        refs = text.refs(match.start(), match.end(), '原表明确无三公支出说明')
        clause_start = max(text.compact.rfind(ch, 0, match.start()) for ch in '。；;') + 1
        clause_end = (match.end() if text.compact[match.end() - 1] == '。' else
                      next((i + match.end() for i, ch in enumerate(text.compact[match.end():])
                            if ch in '。；;'), len(text.compact)))
        clause = text.compact[clause_start:clause_end]
        anchor_offset = max(
            match.group().rfind('本年'),
            match.group().rfind('没有'),
            match.group().rfind('无'),
            0,
        )
        rel_start = max(0, (match.start() + anchor_offset) - clause_start)
        rel_end = min(len(clause), match.end() - clause_start)
        if (not refs or any(ref['page'] not in pages for ref in refs)
                or _foreign_owner(match.group(), context.org_name)
                or any(int(y) != context.fiscal_year for y in re.findall(r'20\d{2}(?=年)', match.group()))
                or re.search(r'并非|不是|不代表|不能说明|暂无|可能|预计|计划|未必|不一定|截至|截止', clause)
                or not _is_assertive_context(text.compact, clause_start, clause, frames)
                or _inside_full_quotation(clause, rel_start, rel_end)):
            continue
        return terms, [{**ref, 'file_hash': context.file_hash} for ref in refs]
    return None


def budget_empty_three_public_evidence(doc):
    """预算材料：T9 原件金额格全空，且同页明示“无三公经费和机关运行经费预算，故本表为空表”。

    决算沿用 :func:`empty_three_public_evidence`（十二格跨两阶段）。预算 T9 只有
    年初预算一列组，且 AGENTS 2026-11-08 已确认：金额表原件空白（格内无文字）
    表示无发生额。这里只认“原生网格 + 逐格认证空白 + 表页明示空表”，
    横线/无/扫描件/OCR 仍返回 None，保持待人工复核。
    """
    from types import SimpleNamespace

    from src.schemas.parse_artifact import CellPresence

    from .fact_context import (
        _column_mappings_for_instance,
        _fragment_for_instance,
        _owner_rejection_reason,
    )

    context = getattr(doc, 'fact_context', None)
    artifact = getattr(doc, 'parse_artifact', None)
    if context is None or artifact is None:
        return None
    if str(getattr(context, 'report_kind', '') or '') != 'budget':
        return None
    if (not context.file_hash or not context.parse_run_uid
            or context.file_hash != artifact.source_file_hash
            or context.parse_run_uid != artifact.parse_run_uid
            or not context.org_name or context.fiscal_year is None):
        return None
    pairs = [(instance, _fragment_for_instance(artifact, instance))
             for instance in getattr(artifact, 'logical_tables', [])
             if instance.table_code == 'FIN_07_three_public']
    pairs = [(instance, table) for instance, table in pairs
             if table is not None and table.extraction_method in {'lines', 'lines_strict'}]
    if len(pairs) != 1:
        return None
    instance, table = pairs[0]
    if (getattr(instance, 'identity_conflict', False) or table.confidence < .8
            or len({len(row) for row in table.rows}) != 1
            or table.unit_hint not in {'元', '万元', '亿元', '千元', '百万元'}
            or _owner_rejection_reason(SimpleNamespace(org_name=instance.org_name,
                 extra_dims={'source_table_title': table.title}), context.org_name)):
        return None
    mappings = _column_mappings_for_instance(instance, table)
    amount_columns = {int(mapping['source_col_idx']) for mapping in mappings
                      if mapping.get('canonical_measure')}
    if not amount_columns:
        return None
    source_cells = {(cell.row_idx, cell.col_idx): cell for cell in table.cells}
    if len(source_cells) != len(table.cells):
        return None
    if any(f.instance_uid == instance.instance_uid and f.table_code == 'FIN_07_three_public'
           and f.normalized_value not in (None, 0) for f in context.facts):
        return None
    # 表头行之后可能没有独立数据行（原件整表为空，末行空白被并入表头）。
    # 此时仍要求全表金额列没有任何数值；有数据行则逐格认证空白。
    if any(cell.numeric_value is not None for cell in table.cells
           if cell.col_idx in amount_columns and not cell.is_header):
        return None
    for row_idx in range(table.header_row_count, len(table.rows)):
        for col_idx in amount_columns:
            cell = source_cells.get((row_idx, col_idx))
            if cell is None or cell.is_header or str(cell.raw_text or '').strip():
                return None
            if (cell.numeric_value is not None
                    or not getattr(cell, 'native_blank_verified', False)
                    or cell.presence != CellPresence.BLANK
                    or not cell.bbox
                    or cell.extraction_method not in {'lines', 'lines_strict'}):
                return None
    texts = getattr(doc, 'page_texts', []) or []
    if not texts:
        return None
    pages = {cell.page_number for cell in table.cells if cell.page_number} | {table.page_number}
    from .native_narrative_checks import _Text, _foreign_owner

    text = _Text.from_pages(texts)
    pattern = re.compile(
        r'(?:注|说明)?[：:]?[^。；]{0,80}?'
        r'(?:本年度|本年|20\d{2}年(?:度)?)?[^。；]{0,12}?'
        r'(?:没有|无|未安排|未发生)[^。；]{0,12}?["“”]?三公["“”]?经费'
        r'[^。；]{0,40}?机关运行经费[^。；]{0,40}?'
        r'(?:故)?本表(?:为)?(?:空表|无数据)'
    )
    for match in pattern.finditer(text.compact):
        clause_start = max(text.compact.rfind(ch, 0, match.start()) for ch in '。；;') + 1
        clause = text.compact[clause_start:match.end()]
        if any(word in clause for word in ('并非', '不是', '不代表', '不能说明', '暂无', '可能', '预计')):
            continue
        years = [int(year) for year in re.findall(r'(20\d{2})(?=年)', match.group())]
        if any(year != context.fiscal_year for year in years):
            continue
        if _foreign_owner(match.group(), context.org_name):
            continue
        refs = [
            {**ref, 'file_hash': context.file_hash,
             'basis': 'literal no-activity disclosure + certified native blank grid'}
            for ref in text.refs(match.start(), match.end(), '原表明确无三公经费和机关运行经费预算')
        ]
        if not refs or any(ref['page'] not in pages for ref in refs):
            continue
        return [], refs
    return None


def require_no_activity_disposition(rule, doc):
    """空表没有数字可复算；正数披露或百分比声明仍须核对，不能被无支出说明覆盖。"""
    proof = empty_three_public_evidence(doc)
    if proof is None:
        return
    from .native_table_text import sections, context_guard
    from .native_narrative_checks import _NUMBER, _UNIT, _wan
    from .native_table_arithmetic import receipt
    text, ranges = sections(doc, lambda title: '三公' in title and '决算' in title)
    conflict = False
    for _title, begin, end in ranges:
        for match in re.finditer(rf'(?P<amount>{_NUMBER})(?P<unit>{_UNIT})', text.compact[begin:end]):
            start, finish = begin + match.start(), begin + match.end()
            if not context_guard(doc, text.compact, start, finish) and _wan(match['amount'], match['unit']) > 0:
                conflict = True
        # D0 RC-8a：完成率/占比类百分比声明不再在此记冲突——表为可证零
        # （空表说明+原件网格认证）时，0 分母上的有限百分比由
        # V33-TREND-COMPLETION-RATE / native ratios 专项复算并交付确定性
        # finding（党群实证：4 条"分母为0无数学定义"已交付）；本规则的
        # insufficient 只会造成同一现象的双重人工复核。正数金额冲突保留：
        # 说明写正数而表内十二格留空仍是真矛盾。
    terms, sources = proof
    reason = ('原表明确无三公支出且十二格原件留空，但说明存在正数或百分比，需核对披露'
              if conflict else '原表明确本年度无三公支出且十二格原件留空，金额复算不适用')
    receipt(rule, doc, 'three_public:explicit_empty', terms,
            status='insufficient_data' if conflict else 'not_applicable',
            formula='literal no-activity disclosure + certified native blank grid',
            reason=reason, disclosure_sources=sources)
    if conflict:
        raise RuleDeferred(rule.code, detail=reason)
    raise RuleNotApplicable(rule.code, detail=reason)
