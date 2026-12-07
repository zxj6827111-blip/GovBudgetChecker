"""规则显式声明身份维度；仅材料内已确认关系的勾稽可不依赖汇总口径。"""

from contextlib import contextmanager
from contextvars import ContextVar

FULL_IDENTITY = ("organization", "year", "fund_scope", "budget_stage", "instance_uid", "org_scope")
INTERNAL_RELATION_RULES = frozenset(
    {
        "CMM-001",
        "V33-005",
        "V33-103",
        "V33-104",
        "V33-119",
        "V33-120",
        "V33-122",
        "V33-214",
        "V33-240",
        "V33-241",
        "V33-248",
        "V33-249",
        "BUD-107",
        "V33-001",
        "V33-002",
        "V33-003",
        "V33-004",
        "V33-101",
        "V33-102",
        "V33-105",
        "V33-106",
        "V33-107",
        "V33-108",
        "V33-109",
        "V33-110",
        "V33-111",
        "V33-112",
        "V33-113",
        "V33-114",
        "V33-115",
        "V33-117",
        "V33-121",
        "V33-200",
        "V33-201",
        "V33-202",
        "V33-203",
        "V33-204",
        "V33-220",
        "V33-221",
        "V33-222",
        "V33-223",
        "V33-224",
        "V33-225",
        "V33-226",
        "V33-227",
        "V33-230",
        "V33-232",
        "V33-233",
        "V33-235",
        "V33-242",
        "V33-243",
        "V33-244",
        "V33-246",
        "V33-250",
        "V33-251",
        "V33-252",
        "V33-SG-COMPLETION",
        "V33-CROSS-SAN-GONG-ECON",
        "V33-TXT-FUND-DETAIL",
        "V33-NARRATIVE-INDICATOR-REPEAT",
        "V33-TREND-COMPLETION-RATE",
        "V33-DISCLOSURE-PERCENT-UNIT",
        "CMM-002",
        "CMM-003",
        "CMM-004",
        # 仅比较同一材料内的明确语句，主体、年度等准入维度仍保留。
        "CMM-005",
        "CMM-006",
        "CMM-007",
        "V33-234",
        "V33-245",
        # 是否需要口径由规则按实际命中的“决算安排”表达判定。
        "V33-236",
        "CMM-008",
        "CMM-009",
        "CMM-010",
        "CMM-011",
        "CMM-012",
        "CMM-013",
        "CMM-014",
        "CMM-015",
        "CMM-016",
        "CMM-017",
        "CMM-019",
        "CMM-020",
        "CMM-021",
        "CMM-022",
        "CMM-023",
        "CMM-024",
        "CMM-025",
        "CMM-026",
        "CMM-027",
        # 表题/表注与车辆总数/八类分项均只比较同一材料同一页或同一资产段。
        "N-12",
        "N-13",
    }
)
# 规则外统计只判断原始事实能否供材料内检查使用；执行时再套用规则自己的全部声明。
ACTIVE_IDENTITY = ContextVar(
    "rule_required_identity", default=tuple(dim for dim in FULL_IDENTITY if dim != "org_scope")
)


def required_identity_dimensions(rule_id):
    return (
        tuple(dim for dim in FULL_IDENTITY if dim != "org_scope")
        if rule_id in INTERNAL_RELATION_RULES
        else FULL_IDENTITY
    )


LEGACY_TABLE_INPUTS = {
    "V33-004": None,
    "V33-005": None,
    "V33-101": {"FIN_01_income_expenditure_total"},
    "V33-103": {"FIN_02_income"},
    "V33-104": {"FIN_03_expenditure"},
    "V33-109": {"FIN_08_gov_fund", "FIN_09_state_capital"},
    "V33-114": {"FIN_07_three_public", "FIN_08_gov_fund", "FIN_09_state_capital"},
    "V33-119": {"FIN_04_fiscal_grant_total"},
    "V33-120": {"FIN_02_income", "FIN_03_expenditure", "FIN_05_general_public_expenditure"},
    "V33-122": {"FIN_04_fiscal_grant_total", "FIN_08_gov_fund", "FIN_09_state_capital"},
    "V33-240": {"FIN_02_income"},
    "V33-241": {"FIN_03_expenditure"},
}


def effective_legacy_table_inputs(rule_id, context):
    codes = LEGACY_TABLE_INPUTS.get(rule_id)
    if rule_id == "V33-005" and getattr(context, "report_kind", None) == "final":
        # 决算表一/表四/表六/表七由各自专属规则（V33-214/119/117/243/115）校验；
        # V33-005 仅消费 DETAIL_TABLES，避免表六/表七局部缺口误阻断其余明细表的合计核对。
        return {
            "FIN_02_income",
            "FIN_03_expenditure",
            "FIN_05_general_public_expenditure",
            "FIN_08_gov_fund",
            "FIN_09_state_capital",
        }
    return codes


def enforce_legacy_table_admission(document, rule_id):
    artifact = getattr(document, "parse_artifact", None)
    if artifact is None or rule_id not in LEGACY_TABLE_INPUTS:
        return
    from .rule_outcome import RuleDeferred

    context = getattr(document, "fact_context", None)
    if context is None:
        if rule_id == "V33-004":
            return  # 只校验不依赖财政表身份的原生数字格。
        raise RuleDeferred(rule_id, "已解析表格没有当前财政事实上下文，不能绕过事实准入检查")
    cache_key = (artifact.source_file_hash, artifact.parse_run_uid, context.version_token)
    cached = getattr(document, "_table_admission_receipt", None)
    if not cached or cached[0] != cache_key:
        from src.services.table_import_receipt import build_table_import_receipt

        cached = (
            cache_key,
            build_table_import_receipt(artifact, context.facts, org_name=context.org_name),
        )
        document._table_admission_receipt = cached
    codes = effective_legacy_table_inputs(rule_id, context)
    blocked = [
        table
        for table in cached[1].get("mapping_incomplete_tables", [])
        if (codes is None and str(table["table_code"]).startswith(("FIN_", "BUD_")))
        or (codes is not None and table["table_code"] in codes)
    ]
    if blocked:
        from .table_admission_policy import check_unblocked_table_scopes, has_cell_scoped_table

        # 表文核对只使用独立确认的合计行事实，缺格由各子检查自行决定。
        if rule_id in {"V33-103", "V33-104"} and has_cell_scoped_table(document, blocked[0]["table_code"]):
            return
        partial, unresolved = check_unblocked_table_scopes(document, rule_id, blocked)
        detail = "来源表映射/读取未完成：" + "；".join(
            f"第{table['page']}页{table['table_code']} {table['reasons']}" for table in blocked
        )
        raise RuleDeferred(
            rule_id,
            detail,
            partial_issues=partial,
            unresolved_reasons=[detail, *unresolved],
        )


@contextmanager
def rule_identity_requirements(document, rule_id):
    required = required_identity_dimensions(rule_id)
    if rule_id == "CMM-018" and (getattr(getattr(document, "document_profile", None), "kind", None) == "final" or ((getattr(getattr(document, "document_profile", None), "writing_scope", {}) or {}).get("domain") == "budget")):
        required = tuple(dim for dim in required if dim != "org_scope")
    context = getattr(document, "fact_context", None)
    if (
        context is not None
        and any(f.extra_dims.get("org_scope_pending") for f in context.facts)
        and "org_scope" in required
    ):
        from .rule_outcome import RuleDeferred

        partial = []
        if rule_id == "CMM-005":
            from .common_rules import CMM005_ComparativeNarrativeLogic
            # 同一条规则还负责纯文字模板残留；缺口径不能把已有原文问题一起压掉。
            partial = CMM005_ComparativeNarrativeLogic().scope_independent_issues(document)
        raise RuleDeferred("org_scope_pending", "材料汇总口径待确认；本规则依赖该维度，未完成检查",
                           partial_issues=partial)
    token = ACTIVE_IDENTITY.set(required)
    try:
        enforce_legacy_table_admission(document, rule_id)
        yield
    finally:
        ACTIVE_IDENTITY.reset(token)
