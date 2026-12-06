"""按真实操作数及同一原文声明合并重复审校问题。

只合并已明确属于同一种算式的规则族；相同数字、差额或页码不足以去重。
各规则的执行回执仍分别保留，多个失败回执可指向同一交付问题。
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import unicodedata

from .fact_context import _canonical_budget_stage, operand_rejection_reason
from .native_narrative_checks import _Text


_SUM_FAMILIES = ({'V33-117', 'V33-243'}, {'V33-120', 'V33-241'}, {'V33-101', 'V33-115'})
#: “合计 = Σ明细”类规则。分组键是合计原格 + 明细原格的事实身份，与规则族无关：
#: V33-005（各表通用的合计↔明细）与上面各族就同一组原格各报一次时是同一个算式。
_SUM_RULES = frozenset().union(*_SUM_FAMILIES) | {'V33-005', 'V33-233'}
#: 同一张表“缺失 / 为空表而无空表说明”的根缺陷：不同规则各报一次时只保留一条，
#: 其余作为附注（related_findings）留在主条里。按表身份分组，不按文字相似。
_TABLE_DEFECT_RULES = {
    'V33-002': 'table_missing', 'V33-201': 'table_missing',
    'V33-109': 'empty_table_statement', 'V33-114': 'empty_table_statement',
}
#: 根缺陷组的主条：缺表取“缺失表：X”（V33-201 的“T3缺失，无法勾稽”只是后果）；
#: 空表取 V33-114（带表字段与建议语句，表名按原件；V33-109 用九表规范名）。
_TABLE_DEFECT_PRIMARY = ('V33-002', 'V33-114')
_YOY = {'V33-234', 'CMM-007'}
_TEXT = {'CMM-001', 'V33-108', 'V33-105', 'V33-221', 'V33-224', 'V33-222'}
_UNIT_MAGNITUDE = {'V33-222', 'V33-251', 'CMM-011'}
_NUMBER = r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
_DECISION_LITERAL = re.compile(
    rf'(?:支\s*出\s*决\s*算(?:\s*数)?|决\s*算\s*数)(?:\s*为|\s*是)?\s*'
    rf'(?P<amount>{_NUMBER})\s*(?P<unit>亿元|万元|元)'
)
_YUAN_LITERAL = re.compile(rf'(?<![\d.,，])(?P<amount>{_NUMBER})\s*(?P<unit>元)(?![/／每])')

#: 缺陷等价关系必须显式声明，不能只因金额相同就合并。
DEFECT_AMOUNT_UNIT_MISSING_WAN = "amount_unit_missing_wan"
DEFECT_AMOUNT_UNIT_DUPLICATED = "amount_unit_duplicated"
PROBLEM_GROUP_ID_PREFIX = "pg-"
_CHANGE = re.compile(rf'(?:增加|减少){_NUMBER}(?:亿元|万元|元)[，,]?(?:增长|下降|增加|减少){_NUMBER}[%％]')
_THREE_TOTAL = re.compile(
    rf'三公经费(?:财政拨款)?(?:支出)?(?:年初预算|全年预算|调整后预算|支出决算(?:数)?|决算数)'
    rf'(?:为|共计|合计为|是)?{_NUMBER}(?:亿元|万元|元)')
_BUSINESS = (
    ('vehicle_purchase_operation', r'公务用车购置及运行(?:维护)?费?'),
    ('vehicle_purchase', r'公务用车购置费?'),
    ('vehicle_operation', r'公务用车运行(?:维护)?费?'),
    ('overseas', r'因公出国(?:\(境\))?费?'),
    ('reception', r'公务接待费?'),
    ('general_public_expenditure', r'一般公共预算(?:财政拨款)?(?:支出)?'),
    ('fiscal_income_expenditure', r'财政拨款收入支出(?:总计|合计|总额)?'),
    ('income_expenditure', r'收入支出(?:总计|合计|总额)'),
    ('running_cost', r'机关运行经费(?:支出)?'),
    ('income', r'本年收入(?:合计|总计|总额)'),
    ('expenditure', r'本年支出(?:合计|总计|总额)'),
    ('three_public_total', r'三公经费'),
)


def _get(item, key, default=None):
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def _set(item, key, value):
    if isinstance(item, dict):
        item[key] = value
    elif hasattr(type(item), 'model_fields') and key not in type(item).model_fields:
        # IssueItem has a fixed public schema; additive relation metadata is
        # always carried in location as well, so it survives that adapter.
        return
    else:
        setattr(item, key, value)


def _rule(item):
    return str(_get(item, 'rule_id') or _get(item, 'rule') or '')


def _location(item):
    value = _get(item, 'location')
    return value if isinstance(value, dict) else {}


def _compact(text):
    return re.sub(r'[\s“”"「」]', '', unicodedata.normalize('NFKC', str(text or '')))


def _decimal(value):
    try:
        number = Decimal(str(value).replace(',', '').strip())
        return number if number.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _unique(items):
    result, seen = [], set()
    for item in items:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
        if key not in seen:
            seen.add(key)
            result.append(deepcopy(item))
    return result


def _resolve_ref(ref, context):
    """需要 fact 身份或唯一完整业务身份；数字不能充当查找键。"""
    if not isinstance(ref, dict):
        return None
    uid = str(ref.get('fact_uid') or '')
    if context is not None:
        if uid:
            candidates = [f for f in context.facts if f.fact_uid == uid]
        else:
            if not all(ref.get(k) for k in ('table_code', 'indicator', 'budget_stage')):
                return None
            if ref.get('subject_code') is None and not ref.get('subject_name'):
                return None
            candidates = [f for f in context.facts if f.table_code == ref['table_code']
                          and f.indicator == ref['indicator']
                          and _canonical_budget_stage(f.budget_stage) == _canonical_budget_stage(ref['budget_stage'])
                          and (f.subject_code == ref['subject_code'] if ref.get('subject_code') is not None
                               else f.subject_name == ref['subject_name'])
                          and (not ref.get('instance_uid') or f.instance_uid == ref['instance_uid'])]
        if len(candidates) != 1:
            return None
        fact = candidates[0]
        if operand_rejection_reason(fact, context.org_name):
            return None
        if context.fiscal_year is not None and fact.fiscal_year != context.fiscal_year:
            return None
        for key in ('table_code', 'indicator', 'instance_uid', 'subject_code'):
            if ref.get(key) is not None and ref[key] != getattr(fact, key):
                return None
        if (ref.get('budget_stage') and _canonical_budget_stage(ref['budget_stage'])
                != _canonical_budget_stage(fact.budget_stage)):
            return None
        if 'value' in ref and _decimal(ref['value']) != fact.normalized_value:
            return None
        return (fact.fact_uid, fact.table_code, fact.instance_uid, fact.indicator,
                _canonical_budget_stage(fact.budget_stage), fact.fiscal_year,
                fact.org_name, fact.org_scope, fact.fund_scope)
    # Post-binding reports can be merged without an in-memory context only
    # when they already carry both a fact UID and its semantic identity.
    if not uid or not all(ref.get(k) for k in ('table_code', 'instance_uid', 'indicator', 'budget_stage')):
        return None
    return (uid, ref['table_code'], ref['instance_uid'], ref['indicator'],
            _canonical_budget_stage(ref['budget_stage']), ref.get('fiscal_year'),
            ref.get('org_name'), ref.get('org_scope'), ref.get('fund_scope'))


def _version(item, context):
    version = _get(item, 'fact_version') or _location(item).get('fact_context_version_token')
    if context is not None and version and version != context.version_token:
        return None
    return str(version or getattr(context, 'version_token', '') or '')


def _sum_key(item, context, doc=None):
    location = _location(item)
    if _version(item, context) is None:
        return None
    bundle = location.get('relations') or []
    if bundle:
        # 只合并完整且完全等价的一组算式；共享一式不足以吞并其他独立关系。
        members = [_sum_key({'location': relation.get('location', {})}, context, doc)
                   for relation in bundle if isinstance(relation, dict)]
        if len(members) != len(bundle) or any(key is None for key in members):
            return None
        return ('sum_bundle', tuple(sorted(set(members), key=repr)), _version(item, context))
    refs = list(location.get('operand_refs') or [])
    blank_operands = location.get('native_blank_operands') or []
    if len(refs) + len(blank_operands) < 2 or _version(item, context) is None:
        return None
    # A pooled info finding may contain many independent relations. It must
    # not be mistaken for a single large sum with its first amount as parent.
    relations = {ref.get('relation_id') for ref in [*refs, *blank_operands]
                 if isinstance(ref, dict) and ref.get('relation_id')}
    if len(relations) > 1:
        return None
    identities = [_resolve_ref(ref, context) for ref in refs]
    blank_ids = []
    required = ('file_hash', 'parse_run_uid', 'table_code', 'instance_uid',
                'source_cell_id', 'indicator', 'subject_code', 'budget_stage')
    for observation in location.get('native_blank_sources') or []:
        if context is None or not isinstance(observation, dict):
            return None
        # 原格集合也是算式身份；金额相同、相同页码或空白数量不能替代它。
        if (any(observation.get(key) is None for key in required)
                or observation['file_hash'] != context.file_hash
                or observation['parse_run_uid'] != context.parse_run_uid
                or observation.get('presence') != 'blank'
                or observation.get('calculation') is not True):
            return None
        from .native_empty_operands import valid_blank_observation
        artifact = getattr(doc, 'parse_artifact', None)
        if artifact is None or not valid_blank_observation(artifact, context, observation,
                                                         getattr(doc, 'page_texts', None)):
            return None
        blank_ids.append(tuple(str(observation[key]) for key in required))
    if len(set(blank_ids)) != len(blank_ids):
        return None
    # 空白合计本身也能是 parent；旧逻辑先要求两个数值事实，因而同一算式的
    # “空白父项 + 一个非零子项”被多条规则各报一次。角色必须来自原始操作数记录。
    used_blank_ids = []
    for term in blank_operands:
        observation = term.get('observation') if isinstance(term, dict) else None
        if not isinstance(observation, dict):
            return None
        identity = tuple(str(observation.get(key)) for key in required)
        if identity not in blank_ids:
            return None
        used_blank_ids.append(identity)
        identities.append(('native_blank', *identity))
        refs.append(term)
    if sorted(used_blank_ids) != sorted(blank_ids):
        return None
    if any(value is None for value in identities) or len(set(identities)) != len(identities):
        return None
    parents = [i for i, ref in enumerate(refs) if ref.get('role') in ('parent', '合计', 'expense_total', 'income_total')]
    if not parents:
        parents = [i for i, ref in enumerate(refs) if str(ref.get('role') or '').endswith(':0')]
    if len(parents) != 1:
        return None
    parent = parents[0]
    children = [value for index, value in enumerate(identities) if index != parent]
    return ('sum', identities[parent], tuple(sorted(children, key=repr)),
            tuple(sorted(blank_ids)), _version(item, context))


_DUP_UNIT_RE = re.compile(r"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*(?P<bad_unit>万万元|亿亿元|元元|万元万)")


def _duplicate_unit_anchor(item, page, page_text):
    """同一处“万万元/元元”等重复单位锚点：页 + 最小字面量 + 唯一原文区间。

    只用于 V33-222 / V33-251 / CMM-011 已经报出的重复单位问题，不据金额
    相同合并其他缺陷；CMM-011 的“缺少万元”不在此列。
    """
    rule = _rule(item)
    if rule not in _UNIT_MAGNITUDE:
        return None
    message = str(_get(item, "message") or _get(item, "title") or "")
    literal_match = re.search(r"[“\"](?P<literal>[^”\"]*?(?:万万元|亿亿元|元元|万元万))[”\"]", message)
    if literal_match is None:
        # CMM-011 的“缺少万元”可能是同一处“万万元”引出的连带误报：
        # 原文金额后紧接重复单位时，归入重复单位主问题，不再单独逐条处理。
        if rule == "CMM-011" and "缺少单位" in message:
            amount_match = re.search(r"[“\"][^”\"]*?(?P<amount>\d[\d,]*(?:\.\d+)?)[”\"]", message)
            if amount_match is None:
                return None
            amount_raw = amount_match.group("amount")
            amount = amount_raw.replace(",", "")
            compact_page = re.sub(r"\s+", "", unicodedata.normalize("NFKC", page_text))
            needle_match = re.search(
                re.escape(amount_raw) + r"(万万元|亿亿元|元元|万元万)", compact_page
            )
            if needle_match is None:
                return None
            needle = needle_match.group(0)
            if compact_page.count(needle) != 1:
                return None
            text = _Text.from_pages([page_text])
            if text.compact.count(needle) != 1:
                return None
            start = text.compact.index(needle)
            return {
                "physical_page": page,
                "literal": needle,
                "literal_amount": amount,
                "literal_unit": needle_match.group(1),
                "text_span": [
                    text.positions[start],
                    text.positions[start + len(needle) - 1] + 1,
                ],
                "defect_type": DEFECT_AMOUNT_UNIT_DUPLICATED,
            }
        return None
    literal = re.sub(r"\s+", "", unicodedata.normalize("NFKC", literal_match.group("literal")))
    amount_match = _DUP_UNIT_RE.search(literal)
    if amount_match is None:
        return None
    needle = f"{amount_match.group('amount')}{amount_match.group('bad_unit')}"
    text = _Text.from_pages([page_text])
    if text.compact.count(needle) != 1:
        return None
    start = text.compact.index(needle)
    raw_start = text.positions[start]
    raw_end = text.positions[start + len(needle) - 1] + 1
    return {
        "physical_page": page,
        "literal": needle,
        "literal_amount": amount_match.group("amount").replace(",", ""),
        "literal_unit": amount_match.group("bad_unit"),
        "text_span": [raw_start, raw_end],
        "defect_type": DEFECT_AMOUNT_UNIT_DUPLICATED,
    }


def _unit_magnitude_anchor(item, doc=None):
    """V33-222/CMM-011 的同一原文字面量锚点。

    只接受“原文以元列示、表格为同额万元”的窄场景：同一文件哈希、同一物理页、
    同一最小字面量（金额+元）和同一原文中的唯一出现区间，才声明缺陷等价。
    金额相同、同页或区间部分重叠都不够。

    去重发生在证据序列化之前：V33-222 的 location 只有说明句 span，
    CMM-011 只有 pos/消息字面量；两边都先回到原页文本，再取同一个
    “金额+元”区间，不能依赖展示用 bbox 或事实 UID。
    """
    rule = _rule(item)
    location = _location(item)
    page = location.get("page")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        return None
    pages = getattr(doc, "page_texts", None) if doc is not None else None
    if not pages or page > len(pages):
        return None
    page_text = str(pages[page - 1] or "")
    duplicated = _duplicate_unit_anchor(item, page, page_text)
    if duplicated is not None:
        file_hash = ""
        context = getattr(doc, "fact_context", None)
        if context is not None:
            file_hash = str(getattr(context, "file_hash", "") or "")
        if not file_hash:
            for ref in location.get("table_refs") or []:
                if isinstance(ref, dict) and ref.get("file_hash"):
                    file_hash = str(ref["file_hash"])
                    break
        if not file_hash:
            return None
        duplicated["file_hash"] = file_hash
        return duplicated
    if rule == "V33-222":
        if location.get("unit_magnitude_error") is not True:
            return None
        if str(location.get("declared_unit") or "") != "元":
            return None
        spans = [
            str(ref.get("span") or ref.get("quote"))
            for ref in location.get("table_refs") or []
            if isinstance(ref, dict)
            and str(ref.get("role") or "") == "原文决算金额声明"
            and (ref.get("span") or ref.get("quote"))
        ]
        if len(spans) != 1:
            return None
        span = spans[0]
        if page_text.count(span) != 1:
            return None
        span_start = page_text.find(span)
        matches = list(_DECISION_LITERAL.finditer(span))
        if len(matches) != 1:
            return None
        match = matches[0]
        amount = match.group("amount").replace(",", "")
        if match.group("unit") != "元":
            return None
        start = span_start + match.start("amount")
        end = span_start + match.end("unit")
    elif rule == "CMM-011":
        message = str(_get(item, "message") or "")
        literal_match = re.search(r"[“\"]([\d.,]+)元[”\"]", message)
        if literal_match is None or "." not in literal_match.group(1):
            return None
        amount = literal_match.group(1).replace(",", "")
        pattern = re.compile(re.escape(amount) + r"\s*元")
        matches = list(pattern.finditer(page_text))
        # 必须在原页唯一出现；多个出现位置无法证明两条规则指向同一处。
        if len(matches) != 1:
            return None
        start, end = matches[0].start(), matches[0].end()
    else:
        return None
    file_hash = ""
    context = getattr(doc, "fact_context", None)
    if context is not None:
        file_hash = str(getattr(context, "file_hash", "") or "")
    if not file_hash:
        for ref in location.get("table_refs") or []:
            if isinstance(ref, dict) and ref.get("file_hash"):
                file_hash = str(ref["file_hash"])
                break
    if not file_hash:
        return None
    literal = _compact(f"{amount}元")
    return {
        "file_hash": file_hash,
        "physical_page": page,
        "literal": literal,
        "literal_amount": amount,
        "literal_unit": "元",
        "text_span": [start, end],
        "defect_type": DEFECT_AMOUNT_UNIT_MISSING_WAN,
    }


def _unit_magnitude_key(item, doc=None):
    anchor = _unit_magnitude_anchor(item, doc)
    if anchor is None:
        return None
    return (
        anchor["defect_type"],
        anchor["file_hash"],
        anchor["physical_page"],
        anchor["literal"],
        tuple(anchor["text_span"]),
    )


def problem_group_id(key) -> str:
    """稳定组 ID：只由缺陷类别、文件哈希、物理页、最小字面量与原文区间构成。

    不含随机 UUID、标题、提示语或展示 bbox；原文提取基准变化时必须重新
    验证唯一重定位，不能承诺无条件稳定。
    """
    payload = json.dumps(list(key), ensure_ascii=False, separators=(",", ":"))
    return PROBLEM_GROUP_ID_PREFIX + hashlib.sha256(payload.encode()).hexdigest()[:20]


def _source_spans(item):
    refs = _location(item).get('table_refs') or []
    result = [str(ref.get('span') or ref.get('quote') or '') for ref in refs if isinstance(ref, dict)]
    if not any(result):
        # The literal source quote is usable; calculated explanations without
        # a recognizable business declaration will not satisfy the patterns.
        result = [str(_get(item, 'evidence_text') or '')]
    return ''.join(_compact(value) for value in result)


def _dedupe_refs_by_identity(field, refs):
    """展示引用按物理格去重，计算引用还须保留每条关系中的操作数身份。"""
    result, seen = [], set()
    for item in refs:
        if not isinstance(item, dict):
            continue
        identity = None
        if field == 'operand_refs':
            uid = item.get('fact_uid')
            if uid:
                identity = ('uid', uid, item.get('role') or '')
        elif field == 'table_refs':
            page = item.get('physical_page') or item.get('page')
            bbox = item.get('bbox')
            role = item.get('role') or item.get('operand_role') or ''
            if page and isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
                identity = ('box', int(page), role, tuple(round(float(x), 1) for x in bbox[:4]))
            elif page and (item.get('span') or item.get('quote')):
                identity = ('span', int(page), role, _compact(item.get('span') or item.get('quote')))
        elif field == 'native_blank_sources':
            page = item.get('physical_page') or item.get('page')
            cell_id = item.get('source_cell_id')
            if page and cell_id:
                identity = ('blank_src', int(page), cell_id, item.get('indicator') or '')
        elif field == 'native_blank_operands':
            obs = item.get('observation') if isinstance(item.get('observation'), dict) else {}
            page = obs.get('physical_page') or item.get('physical_page')
            cell_id = obs.get('source_cell_id') or item.get('source_cell_id')
            if page and cell_id:
                identity = ('blank_op', int(page), cell_id, item.get('role') or '',
                            item.get('relation_id') or '', item.get('operand_id') or '')
        if identity is None:
            identity = ('json', json.dumps(item, sort_keys=True, ensure_ascii=False, default=str))
        if identity not in seen:
            seen.add(identity)
            result.append(deepcopy(item))
    return result


def _claim_position(item, token, doc, *, source_refs=None):
    """相同声明必须定位到同一个原文出现位置，不能仅靠相同页码。"""
    pages = getattr(doc, 'page_texts', None) if doc is not None else None
    if not pages:
        return None
    text = _Text.from_pages(pages)
    # _Text preserves quotes, whereas statement extraction often omits them.
    # Normalize once and retain a map to the original compact offsets.
    positions, chars = [], []
    for index, char in enumerate(text.compact):
        if char not in '“”"「」':
            positions.append(index)
            chars.append(char)
    source = ''.join(chars)
    matches = [match for match in re.finditer(re.escape(token), source)]
    if len(matches) == 1:
        match = matches[0]
        raw_start = text.positions[positions[match.start()]]
        raw_end = text.positions[positions[match.end() - 1]] + 1
        return raw_start, raw_end
    if len(matches) > 1:
        # 同一增减句在多段出现时（如一、总表说明与四、财政拨款说明），用本条证据的更大唯一上下文 span 消歧。
        refs = (_location(item).get('table_refs') or []) if source_refs is None else source_refs
        ref_spans = [
            ''.join(c for c in _compact(ref.get('span') or ref.get('quote')) if c not in '“”"「」')
            for ref in refs
            if isinstance(ref, dict) and (ref.get('span') or ref.get('quote'))
        ]
        candidates = list(ref_spans)
        if len(ref_spans) >= 2:
            candidates.append(''.join(ref_spans))
        for span in candidates:
            if not span or token not in span or source.count(span) != 1:
                continue
            span_start = source.index(span)
            inner_idx = span.index(token)
            tok_start = span_start + inner_idx
            tok_end = tok_start + len(token)
            raw_start = text.positions[positions[tok_start]]
            raw_end = text.positions[positions[tok_end - 1]] + 1
            return raw_start, raw_end
    return None


def _business(item, source, claim_start):
    indicator = _compact(_location(item).get('indicator'))
    if indicator:
        for key, pattern in _BUSINESS:
            if indicator == key or re.fullmatch(pattern, indicator):
                return key
    prefix = source[:claim_start]
    matches = []
    for key, pattern in _BUSINESS:
        matches.extend((match.end(), len(match.group()), key) for match in re.finditer(pattern, prefix))
    return max(matches)[2] if matches else None


def _yoy_key(item, doc):
    location = _location(item)
    source = _source_spans(item)
    matches = list(_CHANGE.finditer(source))
    if len(matches) != 1:
        return None
    match = matches[0]
    business = _business(item, source, match.start())
    position = _claim_position(item, match.group(), doc)
    current = _decimal(location.get('current_amount_wan', location.get('current_amount')))
    delta = _decimal(location.get('change_amount_wan', location.get('delta_amount')))
    declared = _decimal(location.get('declared_percent'))
    year = location.get('current_year', location.get('fiscal_year'))
    if None in (business, position, current, delta, declared, year):
        return None
    # CMM-007 values retain the original amount unit; V33-234 uses 万元.
    if 'current_amount_wan' not in location:
        factor = {'元': Decimal('.0001'), '万元': Decimal('1'), '亿元': Decimal('10000')}.get(location.get('unit'))
        delta_factor = {'元': Decimal('.0001'), '万元': Decimal('1'), '亿元': Decimal('10000')}.get(location.get('delta_unit') or location.get('unit'))
        if factor is None or delta_factor is None:
            return None
        current, delta = current * factor, delta * delta_factor
    direction = _compact(location.get('direction'))
    if direction not in ('增加', '减少'):
        return None
    # Cross-rule scope labels are different headings for the same original
    # claim; its exact original position and business identify the relation.
    return ('yoy', position, business, str(year), direction, current, delta, declared)


def _text_key(item, doc, context):
    refs = _location(item).get('operand_refs') or []
    observations = _location(item).get('native_blank_sources') or []
    blank_refs = _location(item).get('native_blank_operands') or []
    if (not refs and len(observations) == 1 and isinstance(observations[0],dict) and blank_refs
            and all(isinstance(term,dict) and term.get('observation') == observations[0] and term.get('role') == 'parent'
                    and term.get('relation_id') and term.get('operand_id') for term in blank_refs)):
        # 空白观察项没有财政 fact_uid；只为本次分组构造业务身份，不写入金额事实。
        refs = [{**observations[0], 'value': '0'}]
    if len(refs) != 1 or _version(item, context) is None:
        return None
    identity = _resolve_ref(refs[0], context)
    if identity is None and doc is not None and context is not None:
        from .native_empty_operands import blank_term, independent_blank_zero
        ref = refs[0]
        if not isinstance(ref,dict):
            return None
        if len(observations) == 1 and all(ref.get(k) for k in ('table_code','indicator','budget_stage','instance_uid')):
            term = blank_term(doc, ref['table_code'], ref['indicator'],
                              code=ref.get('subject_code'), stage=ref['budget_stage'])
            if (term is not None and independent_blank_zero(doc, term)
                    and observations[0] == term.extra_dims['native_blank_observation']
                    and ref['instance_uid'] == term.instance_uid
                    and _decimal(ref.get('value')) == term.normalized_value):
                identity = ('native_blank:' + observations[0]['source_cell_id'], term.table_code,
                            term.instance_uid, term.indicator, _canonical_budget_stage(term.budget_stage),
                            term.fiscal_year, term.org_name, term.org_scope, term.fund_scope)
    if identity is None:
        return None
    if identity[1] == 'FIN_07_three_public' and identity[3] == 'total_actual':
        pattern = _THREE_TOTAL
    elif identity[1] == 'FIN_04_fiscal_grant_total' and identity[3] == 'expenditure_actual':
        pattern = re.compile(rf'(?:财政拨款)?(?:收入支出|收支)(?:总计|合计|总额)'
                             rf'(?:为|共计|是)?{_NUMBER}(?:亿元|万元|元)')
    elif identity[1] == 'FIN_07_three_public':
        business = next((pattern for key, pattern in _BUSINESS if key == identity[3]), None)
        if business is None or identity[4] != '决算':
            return None
        pattern = re.compile(rf'{business}(?:支出决算(?:数)?|决算(?:数)?|支出)(?:为|是)?{_NUMBER}(?:亿元|万元|元)')
    elif identity[1] == 'FIN_05_general_public_expenditure' and identity[3] == 'total_actual' and identity[4] == '决算':
        pattern = _DECISION_LITERAL
    else:
        return None
    literal_refs = [ref for ref in _location(item).get('table_refs') or []
                    if isinstance(ref, dict) and (ref.get('span') or ref.get('quote'))
                    and not ref.get('fact_uid') and not ref.get('source_cell_id')]
    if not literal_refs or any(_literal_ref_position(ref, doc) is None for ref in literal_refs):
        return None
    if str(identity[0]).startswith('native_blank:'):
        # 同一认证原格与同一显式金额在多处冲突，只产生一个整改事项，
        # 每条原文引用和独立失败回执仍全部保留。仅金额相同不能进入此分支。
        claims = []
        for ref in literal_refs:
            matches = list(pattern.finditer(_compact(ref.get('span') or ref.get('quote'))))
            if len(matches) != 1:
                return None
            amount = re.search(rf'(?P<amount>{_NUMBER})(?P<unit>亿元|万元|元)$',matches[0].group())
            if amount is None:
                return None
            claims.append(_decimal(amount['amount']) * {'元':Decimal('.0001'),'万元':Decimal('1'),'亿元':Decimal('10000')}[amount['unit']])
        if len(set(claims)) != 1:
            return None
        return ('text_vs_blank_table',identity,str(claims[0].normalize()),_version(item,context))
    # 已附带的总体说明只提供第二处原文证据，比较关系仍锚定具体说明原句。
    # 否则同一张卡上的两处金额会破坏原来的跨规则合并键。
    primary_refs = [ref for ref in literal_refs if ref.get('role') != '总体说明同一错误金额']
    primary_source = (_source_spans(item) if len(primary_refs) == len(literal_refs)
                      else ''.join(_compact(ref.get('span') or ref.get('quote')) for ref in primary_refs))
    matches = list(pattern.finditer(primary_source))
    if len(matches) != 1:
        return None
    position = _claim_position(item, matches[0].group(), doc, source_refs=primary_refs)
    return ('text_vs_table', identity, position, _version(item, context)) if position is not None else None


def _literal_ref_position(ref, doc):
    """证明某条引用在其声称物理页唯一存在；不是按相同金额找位置。"""
    pages = getattr(doc, 'page_texts', None)
    page = ref.get('physical_page') or ref.get('page')
    span = ref.get('span') or ref.get('quote')
    if not pages or type(page) is not int or not 1 <= page <= len(pages) or not span:
        return None
    token = _compact(span)
    original = _compact(pages[page - 1])
    if not token or original.count(token) != 1:
        return None
    return page, original.index(token), len(token)


def _detail_sum_key(item, doc, context):
    """同一节的预算/决算加总归为一件整改事项，各口径并不互相抵销。"""
    location = _location(item)
    if context is None or not context.file_hash or _version(item, context) is None:
        return None
    kind = {'C-11': 'budget', 'C-12': 'final'}.get(location.get('checklist_item'))
    included = location.get('included_items') or []
    if (kind is None or location.get('completeness') != 'complete' or not included
            or location.get('not_included_items') or location.get('withheld_items')):
        return None
    if any(not isinstance(ref, dict) or ref.get('kind') != kind for ref in included):
        return None
    values = [_decimal(ref.get('value_wan')) for ref in included]
    stated, subtotal, difference = [_decimal(location.get(k)) for k in
                                  ('stated_total_wan', 'included_subtotal_wan', 'difference_wan')]
    if (None in values or None in (stated, subtotal, difference)
            or sum(values, Decimal(0)) != subtotal or subtotal - stated != difference):
        return None
    anchor = location.get('detail_section_anchor')
    position = _literal_ref_position(anchor, doc) if isinstance(anchor, dict) else None
    if position is None:
        return None
    return ('detail_section_sum', context.file_hash, position, _version(item, context))


def _name_key(item, doc, context):
    location = _location(item)
    code = str(location.get('code') or '')
    expected, actual = _compact(location.get('expected_name')), _compact(location.get('actual_name'))
    if (context is None or not context.file_hash or not re.fullmatch(r'\d{3}(?:\d{2}){0,2}', code)
            or not actual or not expected or actual == expected or _version(item, context) is None):
        return None
    facts = [fact for fact in context.facts if fact.table_code == 'FIN_05_general_public_expenditure'
             and fact.subject_code == code and _compact(fact.subject_name) == expected
             and not operand_rejection_reason(fact, context.org_name)
             and fact.fiscal_year == context.fiscal_year]
    if not facts:
        return None
    level = str(location.get('code_level') or '')
    refs = [ref for ref in location.get('table_refs') or [] if isinstance(ref, dict)
            and ref.get('role') == '说明5']
    if (not refs or any(_literal_ref_position(ref, doc) is None for ref in refs)
            or not all(
                f'{actual}({level})' in _compact(ref.get('span') or ref.get('quote'))
                or actual in _compact(ref.get('span') or ref.get('quote'))
                for ref in refs
            )):
        return None
    # 多处同一编码、相同错名和正确名只需一次修改事项；所有出现位置仍留在主卡片。
    return ('name_discrepancy', context.file_hash, 'FIN_05_general_public_expenditure', code,
            level, expected, actual, _version(item, context))


def _repeat_text_keys(item, doc, context):
    location = _location(item)
    if (context is None or location.get('measure') != '本年支出决算'
            or location.get('fiscal_year') != context.fiscal_year or _version(item, context) is None):
        return []
    indicator = _compact(location.get('indicator'))
    candidates = [fact for fact in context.facts if fact.table_code == 'FIN_05_general_public_expenditure'
                  and fact.indicator == 'total_actual' and _compact(fact.subject_name) == indicator
                  and _canonical_budget_stage(fact.budget_stage) == '决算'
                  and fact.fiscal_year == context.fiscal_year
                  and not operand_rejection_reason(fact, context.org_name)]
    if len(candidates) != 1:
        return []
    fact = candidates[0]
    identity = _resolve_ref({'fact_uid': fact.fact_uid}, context)
    nominal_values = [_decimal(location.get('value_a')), _decimal(location.get('value_b'))]
    if identity is None or None in nominal_values:
        return []
    refs = [ref for ref in location.get('table_refs') or [] if isinstance(ref, dict)
            and ref.get('role') in {'披露A', '披露B'}]
    if len(refs) != 2 or {ref['role'] for ref in refs} != {'披露A', '披露B'}:
        return []
    by_role = {ref['role']: ref for ref in refs}
    values = []
    for index, role in enumerate(('披露A', '披露B')):
        ref = by_role[role]
        span = _compact(ref.get('span') or ref.get('quote'))
        # value_a/value_b 是原文字面值。必须按各侧经定位的原文单位比较，
        # 才能将“11.02 元”与“11.02 万元”的同一处缺陷归并。
        matches = {
            nominal_values[index] * {'元': Decimal('.0001'), '万元': Decimal(1), '亿元': Decimal(10000)}[match['unit']]
            for match in re.finditer(rf'(?P<amount>{_NUMBER})(?P<unit>亿元|万元|元)', span)
            if _decimal(match['amount']) == nominal_values[index]
        }
        if _literal_ref_position(ref, doc) is None or len(matches) != 1:
            return []
        values.append(matches.pop())
    if values[0] == values[1] or values.count(fact.normalized_value) != 1:
        return []
    unchanged = values.index(fact.normalized_value)
    same_item = by_role[('披露A', '披露B')[unchanged]]
    if indicator not in _compact(same_item.get('span') or same_item.get('quote')):
        return []
    changed = values.index(next(value for value in values if value != fact.normalized_value))
    source = _compact(by_role[('披露A', '披露B')[changed]].get('span') or by_role[('披露A', '披露B')[changed]].get('quote'))
    claims = list(_DECISION_LITERAL.finditer(source))
    if len(claims) != 1:
        return []
    position = _claim_position(item, claims[0].group(), doc)
    return [('text_vs_table', identity, position, _version(item, context))] if position else []


def _table_defect_key(item):
    """缺表/空表无说明的根缺陷键：(类型, 表代码)；认不出唯一表身份时 None。"""
    rule = _rule(item)
    kind = _TABLE_DEFECT_RULES.get(rule)
    if kind is None:
        return None
    message = str(_get(item, 'message') or _get(item, 'title') or '')
    table = str(_location(item).get('table') or '')
    if rule == 'V33-002':
        match = re.search(r'缺失表[:：]\s*(?P<name>[^，。；,;\s]+)', message)
        name = table or (match.group('name') if match else '')
    elif rule == 'V33-201':
        # 只有“T3(支出决算表)缺失，无法勾稽”这一句是缺表的后果；金额不一致是独立问题。
        name = '支出决算表' if re.search(r'T3[（(]支出决算表[)）]缺失', message) else ''
    elif rule == 'V33-109':
        match = re.search(r'【(?P<name>[^】]+)】为空表', message)
        name = match.group('name') if match else ''
    else:
        match = re.search(r'空表缺少说明[:：](?P<name>.+?)为空表', message)
        name = table or (match.group('name') if match else '')
    if not name:
        return None
    from src.services.obligation_finding_coverage import _table_codes_in
    codes = _table_codes_in(name)
    return (kind, codes.pop()) if len(codes) == 1 else None


def _orphan_classification_key(item, context):
    """同一原件内同一码、同名、同主体年度的孤立层级，在不同表只处理一次。"""
    location = _location(item)
    if (_rule(item) != 'V33-005' or location.get('check_type') != 'orphan_classification'
            or context is None or _version(item, context) is None):
        return None
    codes, all_refs = location.get('orphan_codes') or [], location.get('operand_refs') or []
    refs = [ref for ref in all_refs if ref.get('role') == '孤立款项原行']
    if not codes or len(codes) != len(refs) or len(set(codes)) != len(codes):
        return None
    if not all(_resolve_ref(ref, context) is not None for ref in all_refs):
        return None
    mirrors = location.get('classification_mirrors') or []
    if len(mirrors) != len(codes) or {m.get('raw_code') for m in mirrors} != set(codes):
        return None
    proof_codes = {ref.get('subject_code') for ref in all_refs}
    if any(not all(m.get(key) in proof_codes for key in ('mirror_code','class_code','parent_code'))
           or m['mirror_code'][:5] != m['parent_code'] or m['mirror_code'][:3] != m['class_code']
           for m in mirrors):
        return None
    signatures = []
    for ref in refs:
        if _resolve_ref(ref, context) is None:
            return None
        facts = [fact for fact in context.facts if fact.fact_uid == ref.get('fact_uid')]
        if len(facts) != 1 or facts[0].subject_code not in codes or not facts[0].subject_name:
            return None
        fact = facts[0]
        signatures.append((fact.subject_code, fact.subject_name, fact.org_name, fact.org_scope,
                           fact.fiscal_year, _canonical_budget_stage(fact.budget_stage)))
    if {signature[0] for signature in signatures} != set(codes):
        return None
    mirror_signature = tuple(sorted((m['raw_code'],m['mirror_code'],m['class_code'],m['parent_code']) for m in mirrors))
    return ('orphan_classification', tuple(sorted(signatures, key=repr)), mirror_signature, _version(item, context))


def _keys(item, doc, context):
    """该问题的全部分组键；共享任一键的问题合并为一条（可传递）。"""
    severity = str(_get(item, 'severity') or '')
    if severity == 'manual_review':
        return []
    orphan = _orphan_classification_key(item, context)
    if orphan is not None:
        return [orphan]
    table_defect = _table_defect_key(item)
    if table_defect is not None:
        return [table_defect]
    rule = _rule(item)
    keys = []
    if rule in _SUM_RULES:
        key = _sum_key(item, context, doc)
        if key is None and severity != 'info':
            return []
        if key is not None:
            keys.append(key)
    if severity == 'info':
        # 同一组原格的取整提示：合计↔明细规则按算式键，其余按原格事实集合键；
        # 两键都算，V33-005 与 V33-120/V33-241 就同一处 0.02 各报一次时合成一条。
        pooled = _pooled_info_key(item, context)
        return keys + ([pooled] if pooled is not None else [])
    if keys:
        return keys
    if rule in _YOY:
        key = _yoy_key(item, doc)
        if key is not None:
            keys.append(key)
    if rule in _TEXT:
        key = _text_key(item, doc, context)
        if key is not None:
            keys.append(key)
    if rule in _UNIT_MAGNITUDE:
        key = _unit_magnitude_key(item, doc)
        if key is not None:
            keys.append(key)
    if rule == 'V33-227':
        key = _name_key(item, doc, context)
        if key is not None:
            keys.append(key)
    if rule == 'V33-251':
        key = _detail_sum_key(item, doc, context)
        if key is not None:
            keys.append(key)
    if rule == 'V33-NARRATIVE-INDICATOR-REPEAT':
        keys.extend(_repeat_text_keys(item, doc, context))
    return keys


def _key(item, doc, context):
    """单键视图（兼容旧调用）：取 :func:`_keys` 的第一个键。"""
    keys = _keys(item, doc, context)
    return keys[0] if keys else None


def _pooled_info_key(item, context):
    """提示级问题：多条规则就同一组原格事实各报一次（如同一处 0.01 取整差），按事实集合合并。

    每个操作数都须带事实身份、且集合完全相同才算同一处；身份不全时不合并。
    """
    refs = [ref for ref in _location(item).get('operand_refs') or [] if isinstance(ref, dict)]
    uids = [ref.get('fact_uid') for ref in refs]
    version = _version(item, context)
    if len(uids) < 2 or not all(uids) or version is None:
        return None
    return ('info', tuple(sorted(set(uids))), version)


def _quality(item):
    location = _location(item)
    exact = location.get('location_level') in ('exact_cell', 'exact_span')
    verified = location.get('verification_status') == 'verified'
    source_refs = [r for r in location.get('table_refs') or [] if isinstance(r, dict)]
    exact_refs = sum(bool(r.get('bbox') and r.get('verification_status') == 'verified') for r in source_refs)
    identity_refs = sum(bool(r.get('fact_uid')) for r in location.get('operand_refs') or [] if isinstance(r, dict))
    return (bool(exact and verified and location.get('bbox')), exact_refs,
            bool(location.get('page')), identity_refs, len(source_refs))


def _relation_ids(item):
    return list(dict.fromkeys(str(value) for value in [
        _get(item, 'check_relation_id'), _location(item).get('check_relation_id'),
        *(_get(item, 'check_relation_ids') or []),
        *(_location(item).get('check_relation_ids') or [])] if value))


def _repair_literal_refs(refs, doc):
    if doc is None or not getattr(doc, 'page_texts', None):
        return refs
    text = _Text.from_pages(doc.page_texts)
    result = []
    for ref in refs:
        span = ref.get('span')
        needle = re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(span or '')))
        if len(needle) >= 8 and text.compact.count(needle) == 1:
            start = text.compact.index(needle)
            for source in text.refs(start, start + len(needle), ref.get('role')):
                result.append({**ref, **source})
        else:
            result.append(ref)
    return _unique(result)


def _merged(group, doc=None, *, key=None):
    if key is not None and key and key[0] in set(_TABLE_DEFECT_RULES.values()):
        # 根缺陷组：主条按规则身份取（缺失表/空表说明本身），证据质量其次。
        primary = max(group, key=lambda item: (_rule(item) in _TABLE_DEFECT_PRIMARY, _quality(item)))
    elif key and key[0] == "remediation_edit":
        primary = next(item for item in group if _rule(item).startswith("N-"))
    elif key and key[0] == 'text_vs_table':
        primary = max(group, key=lambda item: (bool(_location(item).get('unit_magnitude_error')), _quality(item)))
    else:
        primary = max(group, key=_quality)
    result = deepcopy(primary)
    location = deepcopy(_location(primary))
    rules = list(dict.fromkeys(rule for item in group for rule in [
        _rule(item), *(_get(item, 'related_rule_ids') or []),
        *(_location(item).get('related_rule_ids') or [])] if rule))
    relations = list(dict.fromkeys(relation for item in group for relation in _relation_ids(item)))
    aliases = list(dict.fromkeys(str(value) for item in group for value in [
        _get(item, 'id'), *(_get(item, 'merged_issue_ids') or []),
        *(_location(item).get('merged_issue_ids') or []),
        _location(item).get('pre_group_issue_id')] if value))
    # 缺表是根缺陷，V33-201 的跨表引用只是无法核对的后果，并不是“缺表”的证据。
    # 混入这些无 span 的引用会让双模式适配后的原文绑定整体失效；保留主规则证据，
    # 后果的完整定位仍留在 related_findings 中。算式类仍须合并全部操作数证明。
    proof_members = [primary] if key and key[0] == 'table_missing' else group
    for field in ('operand_refs', 'table_refs', 'native_blank_sources', 'native_blank_operands'):
        refs = _dedupe_refs_by_identity(field, [ref for item in proof_members for ref in _location(item).get(field) or []])
        if refs:
            location[field] = _repair_literal_refs(refs, doc) if field == 'table_refs' else refs
        elif field == 'operand_refs' and all(isinstance(_location(item).get(field),list) for item in proof_members):
            # [] 是“仅空白观察项”的显式证明合同；不能在并组时删除，
            # 否则来源绑定会退回只验证文字而跳过原格复验。
            location[field] = []
        else:
            location.pop(field, None)
    pages = {page for item in group for page in [
        _location(item).get('page'), *(_location(item).get('pages') or [])]
             if isinstance(page, int) and not isinstance(page, bool) and page > 0}
    if pages:
        location['pages'] = sorted(pages)
    location.update(related_rule_ids=rules, check_relation_ids=relations, merged_issue_ids=aliases,
                    related_findings=[{'rule_id': _rule(item), 'message': _get(item, 'message'),
                                       'check_relation_id': _get(item, 'check_relation_id'),
                                       'location': deepcopy(_location(item))} for item in group])
    if key is not None and key and key[0] in {DEFECT_AMOUNT_UNIT_MISSING_WAN, DEFECT_AMOUNT_UNIT_DUPLICATED}:
        anchor = None
        for item in group:
            candidate = _unit_magnitude_anchor(item, doc)
            if candidate is not None:
                anchor = candidate
                break
        if anchor is not None:
            location["problem_group_id"] = problem_group_id(key)
            location["source_anchor"] = anchor
            location["defect_type"] = key[0]
            location["member_issue_ids"] = aliases
            location["member_rules"] = rules
            # 成员各自的证据与回执原样保留；主卡片采用质量最高的成员。
            location["member_evidence"] = [
                {
                    "rule_id": _rule(item),
                    "issue_id": _get(item, "id"),
                    "check_relation_id": _get(item, "check_relation_id"),
                    "message": _get(item, "message"),
                    "evidence": deepcopy(_get(item, "evidence", []) or []),
                }
                for item in group
            ]
    if key is not None and key[0] == 'name_discrepancy':
        page_text = '、'.join(map(str, sorted(pages)))
        _set(result, 'message', f'同一科目名称不一致（编码{key[3]}）：表内“{key[5]}”，说明“{key[6]}”；共{len(group)}处，见第{page_text}页。')
    if key is not None and key[0] == 'detail_section_sum':
        # 共享整改卡片，不把两个口径误写成一套计算；完整成员与失败回执继续保留。
        ordered = sorted(group, key=lambda item: _location(item).get('checklist_item', ''))
        title = '支出决算具体情况的分项合计与总额不一致'
        _set(result, 'message', title + '。\n' + '\n'.join(str(_get(item, 'message') or '') for item in ordered))
        _set(result, 'title', title)
        _set(result, 'difference', None)
        location['detail_sum_checks'] = [deepcopy(_location(item)) for item in ordered]
    if key is not None and key[0] == 'orphan_classification':
        # 多处错码共享同一原生镜像链时，主卡只展示一次同一原格/角色；
        # 每处关系的完整证明及独立回执仍保留在 related_findings 中。
        location['operand_refs'] = list({(ref['fact_uid'],ref.get('role')):ref
                                        for ref in location['operand_refs']}.values())
        codes = '、'.join(location['orphan_codes'])
        places = '；'.join(f"{_location(item).get('table')}第{_location(item).get('page')}页" for item in group)
        title = f'同一科目编码层级不一致（{codes}）'
        _set(result, 'title', title)
        mirror_codes = '、'.join(sorted({p['mirror_code'] for p in location['classification_mirrors']}))
        _set(result, 'message', f'{title}：{places}；同原件完整原生表的同名项编码为{mirror_codes}。'
             '类/款/项名称链一致而原印编码前缀不一致，不能将该项再作为独立根重复累加；'
             '原编码与金额保留，请核实各处表间编码。')
        location['source_refs'] = _unique([ref for item in group for ref in _location(item).get('source_refs') or []])
    _set(result, 'location', location)
    for key in ('fact_ids', 'evidence_ids', 'tags'):
        members = group if key == 'tags' else proof_members
        values = list(dict.fromkeys(value for item in members for value in _get(item, key, []) or []))
        if values:
            _set(result, key, values)
    _set(result, 'evidence', _unique([ref for item in proof_members for ref in _get(item, 'evidence', []) or []]))
    for key, values in (('related_rule_ids', rules), ('check_relation_ids', relations), ('merged_issue_ids', aliases)):
        _set(result, key, values)
    priorities = {'critical': 6, 'high': 5, 'error': 5, 'warn': 4, 'warning': 4,
                  'medium': 3, 'low': 2, 'info': 1}
    strongest = max(group, key=lambda item: priorities.get(str(_get(item, 'severity')), 0))
    _set(result, 'severity', _get(strongest, 'severity'))
    return result


def link_merged_issue_receipts(issues, receipts):
    """已赋报告id后，把每条独立失败回执关联到保留的问题id。"""
    by_relation, aliases = {}, {}
    for issue in issues:
        issue_id = str(_get(issue, 'id') or '')
        if not issue_id:
            continue
        for relation in _relation_ids(issue):
            by_relation.setdefault(relation, []).append(issue_id)
        for old in _get(issue, 'merged_issue_ids', []) or _location(issue).get('merged_issue_ids') or []:
            aliases[str(old)] = issue_id
    for receipt in receipts or []:
        if not isinstance(receipt, dict):
            continue
        existing = [aliases.get(str(old), str(old)) for old in receipt.get('issue_refs') or []]
        if receipt.get('status') == 'fail':
            relation = f"{receipt.get('rule_id') or ''}:{receipt.get('sub_check_id') or ''}"
            existing += by_relation.get(relation, [])
        receipt['issue_refs'] = list(dict.fromkeys(existing))


def _remediation_quote(issue):
    quote = _get(issue, "evidence_text")
    if not quote:
        refs = _get(issue, "evidence") or []
        if refs and isinstance(refs[0], dict):
            quote = refs[0].get("text") or refs[0].get("quote")
    return _compact(quote)


def _join_remediation_evidence(issues, doc, join):
    """在规则标识、原句和修改动作相交时，复用规则证据合并。"""
    by_page = {}
    for index, issue in enumerate(issues):
        loc = _location(issue)
        page = loc.get("page")
        if page:
            by_page.setdefault(page, []).append((index, issue))
    for page, entries in by_page.items():
        if not 0 < page <= len(doc.page_texts):
            continue
        original = _compact(doc.page_texts[page - 1])
        for index, issue in entries:
            rule = _rule(issue)
            if rule not in {"N-03", "N-08", "N-09"}:
                continue
            location = _location(issue)
            quote = _remediation_quote(issue)
            if not quote or original.count(quote) != 1:
                continue
            matched = []
            for other_index, other in entries:
                other_rule, other_location = _rule(other), _location(other)
                other_quote = _remediation_quote(other)
                if len(other_quote) < 4 or original.count(other_quote) != 1:
                    continue
                if rule == "N-03":
                    if (_get(issue, "severity") == "manual_review" or other_rule != "CMM-020"
                            or "share_total" not in other_location or other_quote not in quote):
                        continue
                    if not location.get("components"):
                        continue
                else:
                    edit = location.get("remediation_edit") or {}
                    if other_rule not in {"CMM-005", "CMM-008", "CMM-009"} or quote not in other_quote:
                        continue
                    message = _compact(_get(other, "message"))
                    if not all(edit.get(key) and _compact(edit[key]) in message for key in ("original", "replacement")):
                        continue
                matched.append(other_index)
            for other_index in matched:
                join(index, other_index, ("remediation_edit", index))


def deduplicate_native_issues(issues, doc=None, *, receipts=None):
    """输入 Issue、IssueItem 或已序列化字典；保持顺序和各条独立回执。

    建议在全部规则执行完成、报告id分配完成之后调用。文段关系需要原页
    文本唯一定位；缺文本/缺身份时保留原问题，不能猜测它们是同一问题。
    """
    context = getattr(doc, 'fact_context', None) if doc is not None else None
    # 共享任一分组键的问题并为一组（并查集，按首次出现的位置排序）。
    parent = list(range(len(issues)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    owner, item_keys = {}, []
    for index, item in enumerate(issues):
        # 记录“未并组时该条会得到的报告 id”。旧链接/旧客户端仍可按它查询，
        # 但只在当前分析的问题集合内解析，不跨版本。
        rule = _rule(item)
        # 同一名称缺陷也保留成员别名；合并依据是编码和双侧原文，不是展示序号。
        if rule:
            location = _location(item)
            location.setdefault("pre_group_issue_id", f"{rule}-{index + 1}")
            _set(item, "location", location)
        keys = _keys(item, doc, context)
        item_keys.append(keys)
        for key in keys:
            if key in owner:
                left, right = find(owner[key]), find(index)
                if left != right:
                    parent[max(left, right)] = min(left, right)
            else:
                owner[key] = index
    def join_remediation(left, right, key):
        parent_left, parent_right = find(left), find(right)
        if parent_left != parent_right:
            parent[max(parent_left, parent_right)] = min(parent_left, parent_right)
            item_keys[left].insert(0, key)

    if doc is not None and getattr(doc, "report_kind", None) == "final":
        _join_remediation_evidence(issues, doc, join_remediation)
    members = {}
    for index in range(len(issues)):
        members.setdefault(find(index), []).append(index)
    result = []
    for root in sorted(members):
        indices = members[root]
        if len(indices) == 1:
            result.append(issues[indices[0]])
            continue
        group = [issues[index] for index in indices]
        keys = [key for index in indices for key in item_keys[index]]
        key = next((k for k in keys if k and k[0] in {
            DEFECT_AMOUNT_UNIT_MISSING_WAN, DEFECT_AMOUNT_UNIT_DUPLICATED, 'remediation_edit'}), keys[0])
        result.append(_merged(group, doc, key=key))
    _link_related_symptoms(result)
    receipt_list = receipts if receipts is not None else getattr(doc, 'fact_receipts', None)
    if receipt_list is not None:
        link_merged_issue_receipts(result, receipt_list)
        _annotate_unit_recoveries(result, receipt_list)
    _annotate_manual_text_corrections(result, doc)
    _annotate_t5_bijection_verifications(result, doc, receipt_list)
    return result


def _annotate_t5_bijection_verifications(issues, doc, receipts) -> None:
    """将 V33-222 同款 1 对 1 双射金额核对结论标注到对应的唯一 V33-227 名称问题上，不新增重复问题。"""
    verifications = {}
    doc_store = getattr(doc, '_t5_bijection_verifications', None) if doc is not None else None
    if isinstance(doc_store, dict):
        for key, info in doc_store.items():
            if isinstance(key, tuple) and len(key) == 2 and isinstance(info, dict):
                verifications[key] = info
    if not verifications and receipts:
        for receipt in receipts:
            if not isinstance(receipt, dict) or receipt.get('rule_id') != 'V33-222':
                continue
            for src in receipt.get('disclosure_sources') or []:
                if not isinstance(src, dict):
                    continue
                if src.get('role') not in {'native_near_name_leaf', 'native_unique_remaining_leaf'}:
                    continue
                tier = src.get('binding_tier')
                code = str(src.get('subject_code') or '')
                actual = _compact(src.get('narrative_name'))
                if tier and code and actual:
                    verifications[(code, actual)] = {
                        'binding_tier': tier,
                        'has_name_relation': bool(src.get('has_name_relation')),
                        'kuan_closed': bool(src.get('kuan_closed')),
                    }
    if not verifications:
        return
    for issue in issues:
        if _rule(issue) != 'V33-227':
            continue
        loc = _location(issue)
        code = str(loc.get('code') or '')
        actual = _compact(loc.get('actual_name'))
        info = verifications.get((code, actual))
        if not info:
            continue
        tier = info.get('binding_tier')
        if tier not in {'tier1_amount_match', 'tier2a_amount_mismatch'}:
            continue
        loc['binding_tier'] = tier
        loc['has_name_relation'] = bool(info.get('has_name_relation'))
        loc['kuan_closed'] = bool(info.get('kuan_closed'))
        _set(issue, 'location', loc)
        note = (
            '已按同款唯一对应完成金额核对（金额一致），仅科目名称需修正'
            if tier == 'tier1_amount_match'
            else '已按同款唯一对应完成金额核对（表文金额亦不一致），请同步修正科目名称与金额'
        )
        msg = str(_get(issue, 'message') or '')
        if note not in msg:
            _set(issue, 'message', f"{msg.rstrip('。')}；{note}。")


def _annotate_manual_text_corrections(issues, doc) -> None:
    """正文金额人工校正后，材料问题仍按原文保留，同时标明重算所用校正值。"""
    corrections = list(getattr(doc, "text_corrections", None) or [])
    if not corrections:
        return
    for issue in issues:
        if _rule(issue) not in {"CMM-011", "V33-251", "V33-222"}:
            continue
        location = _location(issue)
        page = location.get("page")
        if not isinstance(page, int) or isinstance(page, bool):
            continue
        if location.get("manual_correction"):
            continue
        message = str(_get(issue, "message") or "")
        compact_message = _compact(message)
        matched = None
        for correction in corrections:
            if int(correction.get("page") or 0) != page:
                continue
            span = _compact(correction.get("span") or "")
            amount_match = re.search(r"\d[\d,]*(?:\.\d+)?", span)
            amount = amount_match.group(0) if amount_match else ""
            # 有原文区间时只认区间命中；金额单独不足以把校正挂到某条问题。
            if span and span in compact_message:
                matched = correction
                break
            if not span and amount and _compact(amount) in compact_message:
                matched = correction
                break
        if matched is None:
            continue
        detail = {
            "correction_id": matched.get("correction_id"),
            "field": matched.get("field"),
            "value": matched.get("value"),
            "original_text": matched.get("span"),
            "actor": matched.get("actor"),
            "analysis_basis_token": matched.get("analysis_basis_token"),
            "note": "已按人工校正值重算；原 PDF 未改写，材料缺陷仍按原文保留",
        }
        location["manual_correction"] = detail
        if _rule(issue) == "CMM-011":
            location.setdefault("display_title", "金额缺少单位“万元”")
        _set(issue, "location", location)
        note = (
            f"已采用人工校正：{matched.get('field')}={matched.get('value')}"
            "（原 PDF 未改写，材料缺陷仍按原文保留）"
        )
        if note not in message:
            _set(issue, "message", f"{message}；{note}。")


def _annotate_unit_recoveries(issues, receipts) -> None:
    """漏单位问题保留在材料问题清单，同时附上实际核算结论。

    2026-11-19 验收要求：原文漏写“万元”仍按 CMM-011 报一次；同一笔金额若
    已由 V33-251 依同科目原表决算格恢复单位并计入分项加总，问题必须显示
    “已按第X页核对，已纳入N项加总”，不能与核算结论互相矛盾。
    """
    recoveries = []
    for receipt in receipts or []:
        if not isinstance(receipt, dict):
            continue
        if receipt.get("status") not in {"pass", "fail"}:
            continue
        evidence = receipt.get("calculation_evidence") or {}
        for item in evidence.get("included") or []:
            basis = item.get("basis") if isinstance(item, dict) else None
            if not isinstance(basis, dict):
                continue
            # 只认由原表科目身份恢复单位的条目，不把普通表格取数当成单位凭证。
            if basis.get("role") != "same_subject_table_basis":
                continue
            recoveries.append((receipt, evidence, item, basis))
    if not recoveries:
        return
    for issue in issues:
        if _rule(issue) != "CMM-011":
            continue
        location = _location(issue)
        page = location.get("page")
        message = str(_get(issue, "message") or "")
        if not isinstance(page, int) or isinstance(page, bool):
            continue
        if location.get("verified_by"):
            continue
        compact_message = _compact(message)
        candidates = []
        for receipt, evidence, item, basis in recoveries:
            if item.get("page") != page:
                continue
            raw = _compact(item.get("raw") or "")
            if not raw:
                continue
            # 只认同一页码上的同一原文金额；金额相同不足以跨页合并。
            if raw in compact_message or (
                item.get("span") and _compact(item["span"]) in compact_message
            ):
                candidates.append((receipt, evidence, item, basis))
        if not candidates:
            continue
        # 同页同额多处时，优先用逐字原文区间唯一命中的那一条；仍不唯一
        # 就保持待核，不能把一笔核算结论挂到另一处同名同额条目上。
        span_matches = [
            candidate for candidate in candidates
            if candidate[2].get("span")
            and _compact(candidate[2]["span"]) in compact_message
        ]
        if len(span_matches) == 1:
            matched = span_matches[0]
        elif len(candidates) == 1:
            matched = candidates[0]
        else:
            continue
        receipt, evidence, item, basis = matched
        basis_page = basis.get("page")
        table_value = basis.get("quote") or basis.get("normalized_value")
        included_count = evidence.get("included_count")
        subtotal = evidence.get("subtotal_wan")
        item_difference = _decimal(item.get("value_wan"))
        table_amount = _decimal(basis.get("normalized_value"))
        if item_difference is not None and table_amount is not None:
            item_difference = item_difference - table_amount
        note = f"已按第{basis_page}页核对"
        if basis.get("subject_name") or basis.get("subject_code"):
            note += f"（{basis.get('subject_name') or ''}"
            note += f"{'，' if basis.get('subject_name') else ''}科目{basis.get('subject_code') or '未识别'}）"
        if table_value:
            note += f"原表决算{_compact(str(table_value))}{basis.get('unit') or ''}"
        if item_difference is not None and item_difference != 0:
            direction = "少" if item_difference < 0 else "多"
            raw_unit_text = (
                f"{item.get('raw')}{item.get('unit_original')}"
                if item.get("unit_original")
                else f"披露{item.get('raw')}（未写单位，按{basis.get('unit') or '万元'}核算）"
            )
            note += (
                f"；正文{raw_unit_text}"
                f"{direction}{format(abs(item_difference), 'f')}万元"
            )
        if included_count is not None and subtotal:
            note += f"，已纳入{included_count}项支出决算分项加总（合计{subtotal}万元"
            difference = _decimal(evidence.get("difference_wan"))
            if receipt.get("status") != "pass" and difference is not None and difference != 0:
                direction = "少" if difference < 0 else "多"
                note += f"，较总额{direction}{format(abs(difference), 'f')}万元"
            note += "）"
        verification = {
            "rule_id": "V33-251",
            "sub_check_id": receipt.get("sub_check_id"),
            "outcome": receipt.get("status"),
            "text_page": page,
            "text_span": item.get("span"),
            "text_amount": item.get("raw"),
            "table_page": basis_page,
            "table_code": basis.get("table_code"),
            "subject_code": basis.get("subject_code"),
            "subject_name": basis.get("subject_name"),
            "table_value": table_value,
            "table_unit": basis.get("unit"),
            "included_count": included_count,
            "subtotal_wan": subtotal,
            "item_difference_wan": (
                format(item_difference, "f") if item_difference is not None else None
            ),
            "counts_as_pass": receipt.get("status") == "pass",
            "note": note,
        }
        # 两端证据：正文原句（原有 evidence_text，交给证据门核验）+ 同科目
        # 原表金额。原表侧不能塞进 table_refs：多 ref 路径会把整条问题标成
        # unverified，反而把正式问题降级为参考。原表页/bbox/格随 verified_by
        # 携带，复核页据此提供“查看第16页原表”的独立跳转。
        if basis_page and table_value:
            verification["table_quote"] = str(table_value)
            verification["table_bbox"] = basis.get("bbox")
            verification["table_source_cell_id"] = basis.get("source_cell_id")
            verification["table_file_hash"] = basis.get("file_hash")
            location["pages"] = sorted({
                item for item in [location.get("page"), basis_page]
                if isinstance(item, int) and not isinstance(item, bool)
            })
        location["verified_by"] = verification
        location.setdefault("display_title", "金额缺少单位“万元”")
        _set(issue, "location", location)
        if note not in message:
            _set(issue, "message", f"{message}；{note}。")


def _link_related_symptoms(issues) -> None:
    """V33-251 等关联症状只建立引用，不并入单位缺陷组。

    关联依据是同一原文锚点（物理页 + 最小字面量），不是金额相近；
    症状仍需独立处理和独立回执。
    """
    groups = {}
    for item in issues:
        location = _location(item)
        anchor = location.get("source_anchor")
        group_id = location.get("problem_group_id")
        if not isinstance(anchor, dict) or not group_id:
            continue
        key = (anchor.get("physical_page"), anchor.get("literal"))
        groups.setdefault(key, []).append(group_id)
    if not groups:
        return
    for item in issues:
        location = _location(item)
        related = location.get("related_problem_group_ids")
        if isinstance(related, list) and related:
            continue
        anchors = location.get("unit_normalized_items") or []
        found = []
        for anchor in anchors:
            if not isinstance(anchor, dict):
                continue
            key = (anchor.get("page"), _compact(f"{anchor.get('amount')}{anchor.get('unit')}"))
            for group_id in groups.get(key, []):
                if group_id not in found:
                    found.append(group_id)
        if found:
            location["related_problem_group_ids"] = found
            _set(item, "location", location)
