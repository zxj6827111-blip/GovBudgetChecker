from src.engine.final_remediation_rules import (
    N01_ProcurementReserves,
    N02_ThreePublicChange,
    N03_ClassShares,
    N10_FunctionCodes,
    N11_CurrentAssetYear,
)
from src.engine.rule_registry import select_rules
from src.engine.rules_v33 import build_document


def document(*pages, tables=()):
    return build_document("甲单位2025年度单位决算.pdf", ["甲单位\n2025年度单位决算", *pages], [[], *tables], 1)


def test_final_rules_registered_only_in_final():
    final_rules = {rule.code for rule in select_rules("final")}
    budget_rules = {rule.code for rule in select_rules("budget")}
    assert {"N-01", "N-02", "N-03", "N-10", "N-11"} <= final_rules - budget_rules


def test_three_public_narrative_heading_distinguishes_wording_missing_and_unreadable_body():
    import pytest

    from src.engine.checklist_content_rules import CMM023_SectionTemplate
    from src.engine.rule_outcome import RuleDeferred

    title = "七、财政拨款“三公”经费支出决算情况说明"
    third = "第三部分 甲单位2025年度决算情况说明\n二、收入决算情况说明\n财政拨款100万元。"

    def report(*body):
        return document(f"目录\n{title}\n第四部分 名词解释",
                        "第二部分 甲单位2025年度决算表\n财政拨款“三公”经费支出决算表", *body)

    def target(doc):
        return [item for item in CMM023_SectionTemplate().apply(doc) if item.location.get("three_public_requirement")]

    [missing] = target(report(third))
    assert missing.location["page"] == 4 and missing.location["three_public_requirement"] == "missing_section"
    variant = title.replace("财政拨款", "一般公共预算财政拨款")
    [wording] = target(report(third + "\n" + variant + "\n本年度无三公经费支出。"))
    assert wording.location["actual"] == variant and wording.location["expected"] == title
    assert not target(report(third + "\n" + title + "\n本年度无三公经费支出。"))
    with pytest.raises(RuleDeferred, match="结构证据未齐") as deferred:
        CMM023_SectionTemplate().apply(report(third, ""))
    assert not any(item.location.get("three_public_requirement") for item in deferred.value.partial_issues)


def test_townwide_finance_keeps_both_department_template_obligations_pending(monkeypatch):
    import asyncio
    import pytest

    from api.main import _evaluate_quality_gate
    from src.engine.check_obligations import attach_obligation_ids, build_check_receipts, build_obligation_ledger
    from src.engine.checklist_content_rules import CMM021_TableTitleNormative, CMM023_SectionTemplate
    from src.engine.pipeline import build_issues_payload
    from src.engine.rule_outcome import RuleDeferred
    from src.schemas.issues import AnalysisConfig, JobContext
    from src.schemas.review_report import build_review_report
    from src.services.engine_rule_runner import EngineRuleRunner
    from src.services.report_confirmation_gate import build_report_confirmation

    doc = build_document(
        "甲镇2025年决算.pdf",
        ["上海市甲区甲镇\n2025年决算\n甲镇财政所编制",
         "目 录\n一、一般公共预算财政决算及其说明\n1．甲镇一般公共预算收入决算表\n"
         "2．甲镇一般公共预算支出决算表\n二、政府性基金预算财政决算及其说明",
         "甲镇2025年社会保险基金收入决算表\n收入100万元",
         "甲镇2025年社会保险基金支出决算表\n支出100万元",
         "甲镇2025年“三公”经费决算表\n项目 预算数 决算数\n合计 5.00 3.00\n"
         "注：\n“三公”经费决算数3.00万元，比预算数\n减少2.00万元。"],
        [[], [], [], [], [[["项目", "预算数", "决算数"], ["合计", "5.00", "3.00"]]]], 1,
    )
    rules = [CMM021_TableTitleNormative(), CMM023_SectionTemplate()]
    for rule in rules:
        with pytest.raises(RuleDeferred, match="镇级公开模板") as deferred:
            rule.apply(doc)
        [item] = deferred.value.partial_issues
        assert item.severity == "manual_review"

    payload = build_issues_payload(doc, report_kind="final", rules=rules)
    runner = EngineRuleRunner()
    monkeypatch.setattr(runner, "_select_rule_set", lambda *_: rules)

    async def prepared_document(_):
        return doc

    monkeypatch.setattr(runner, "_prepare_document", prepared_document)
    context = JobContext(job_id="town-test", pdf_path="甲镇2025年决算.pdf", pages=5, filesize=1)
    asyncio.run(runner.run_rules(context, [], AnalysisConfig(enable_ai_analysis=False)))
    assert runner.get_rule_execution_summary()["unresolved_rules"] == payload["rule_execution_summary"]["unresolved_rules"]
    findings = payload["issues"]["all"]
    by_rule = {issue["rule_id"]: issue for issue in findings}
    assert {ref["span"] for ref in by_rule["CMM-021"]["location"]["table_refs"]
            if ref["role"] == "现有收支表目录条目"} == {
        "1．甲镇一般公共预算收入决算表", "2．甲镇一般公共预算支出决算表",
    }
    three_public_refs = by_rule["CMM-023"]["location"]["table_refs"]
    assert [ref["page"] for ref in three_public_refs if ref["role"].startswith("三公")] == [5, 5]
    assert "决算数3.00万元，比预算数\n减少2.00万元" in three_public_refs[-1]["span"]

    result = {"rule_findings": findings}
    attach_obligation_ids(result)
    coverage = build_obligation_ledger(None, report_kind="final", rule_execution_summary=payload["rule_execution_summary"])
    receipts = build_check_receipts(result, report_kind="final", obligation_coverage=coverage,
                                    rule_execution_summary=payload["rule_execution_summary"])
    obligation_ids = {"OBL-STRUCT-TABLE-NAMES", "OBL-STRUCT-SECTIONS"}
    assert {receipt["obligation_id"] for receipt in receipts if receipt.get("business_review")} == obligation_ids
    for receipt in (item for item in receipts if item.get("business_review")):
        assert receipt["next_action"] == "human_confirm"
        assert receipt["issue_refs"] == [by_rule[receipt["rule_id"]]["id"]]
        assert receipt["disclosure_sources"] == by_rule[receipt["rule_id"]]["evidence"]
    quality = _evaluate_quality_gate(
        {"page_coverage": 1}, "final", 2025, False, False, 0, result_row=result,
        rule_execution_summary=payload["rule_execution_summary"], obligation_coverage=coverage,
    )
    assert quality["quality_status"] == "review_required"
    reasons = quality["review_reasons"]
    assert [row["code"] for row in reasons].count("rule_business_review") == 2
    assert not any(obligation_ids.intersection(reason.get("blocking_obligation_ids", [])) for reason in reasons)
    report = build_report_confirmation({"review_reasons": reasons, "result": result})
    assert report["counts"] == {
        "confirmed_material_issues": 0, "genuine_ambiguities": 2, "system_incomplete": 0,
    }
    routed = {item["rule_id"]: item for item in report["categories"]["genuine_ambiguities"]}
    for rule_id, finding in by_rule.items():
        assert routed[rule_id]["id"] == finding["id"]
        assert routed[rule_id]["next_action"] == "human_confirm"
        assert routed[rule_id]["business_review"] == finding["location"]["business_review"]
        assert routed[rule_id]["business_review"]["owner"] == "区财政"
    assert routed["CMM-021"]["business_review"]["key"] != routed["CMM-023"]["business_review"]["key"]
    report_payload = {"review_reasons": reasons, "result": result, "check_coverage": coverage}
    confirmation = build_report_confirmation(report_payload)
    assert not any(row.get("rule_id") in obligation_ids for row in confirmation["categories"]["system_incomplete"])
    canonical = build_review_report(report_payload, resolve_pdf_bboxes=False)
    assert sum(bool(row.get("business_review")) for row in canonical["manual_review"]) == 2
    assert not any(row.get("obligation_id") in obligation_ids or row.get("code") == "rule_business_review"
                   for row in canonical["unfinished_checks"])


def test_bare_final_cover_does_not_direct_scope_replacement_against_mixed_body_evidence():
    from types import SimpleNamespace

    import pytest

    from src.engine.checklist_identity_rules import CMM018_ScopeTerminology
    from src.engine.rule_outcome import RuleDeferred

    doc = build_document(
        "甲区甲局2025年度部门决算.pdf",
        ["甲区甲局\n2025年度决算",
         "第二部分 甲区甲局2025年度部门决算表\n注：本表反映单位本年度的总收支。",
         "第三部分 甲区甲局2025年度部门决算情况说明\n领导参与本部门预算绩效管理工作。"], [], 1,
    )
    with pytest.raises(RuleDeferred, match="编报范围") as deferred:
        CMM018_ScopeTerminology().apply(doc)
    [item] = deferred.value.partial_issues
    assert item.severity == "manual_review"
    assert item.location["writing_basis"] == "conflicting_original_scope"
    assert {r["page"] for r in item.location["table_refs"]} == {1, 2, 3}
    doc.document_profile = SimpleNamespace(writing_scope={"status": "confirmed",
                                                         "source": "archive", "value": "department"})
    with pytest.raises(RuleDeferred, match="编报范围") as archived:
        CMM018_ScopeTerminology().apply(doc)
    assert archived.value.partial_issues[0].location["writing_basis"] == "conflicting_original_scope"
    [diagnostic] = archived.value.diagnostics
    assert diagnostic["reason_codes"] == ["subject_conflict"]
    assert diagnostic["next_action"] == "human_confirm"
    assert diagnostic["business_review"] == archived.value.partial_issues[0].location["business_review"]
    assert diagnostic["business_review"]["owner"] == "编报单位说明编报范围，区财政复核"
    assert diagnostic["missing_operands"][0]["role"] == "本稿属于部门汇总还是本级单位决算的编报范围确认"
    doc.document_profile.writing_scope["source"] = "human_confirmation"
    [confirmed] = CMM018_ScopeTerminology().apply(doc)
    assert confirmed.severity == "warn" and "本部门/部门" in confirmed.message


def test_procurement_child_exceeds_parent_but_contract_is_not_the_budget():
    doc = document(
        "十一、政府采购支出情况。政府采购金额（以合同签订为准）为6.58万元。"
        "2025年度本部门面向中小企业预留政府采购项目预算金额0万元，"
        "面向小微企业预留政府采购项目预算金额10万元。"
    )
    [issue] = N01_ProcurementReserves().apply(doc)
    assert issue.severity == "high"
    assert issue.location["comparisons"] == [{"value": "小微", "limit": "中小", "difference_wan": "10.00"}]
    assert issue.location["missing_operands"] == ["总预算同口径金额"]


def test_procurement_accepts_exact_boundary_and_compares_scoped_total():
    body = (
        "十一、政府采购支出情况。政府采购预算总额为15万元。"
        "2025年度本部门面向中小企业预留政府采购项目预算金额15.01万元，"
        "面向小微企业预留政府采购项目预算金额{}万元。"
    )
    assert not N01_ProcurementReserves().apply(document(body.format("15.01")))
    [issue] = N01_ProcurementReserves().apply(document(body.format("15.02")))
    assert issue.location["comparisons"] == [{"value": "小微", "limit": "总预算", "difference_wan": "0.02"}]


def test_procurement_requires_same_year_subject_and_fund_for_each_comparison():
    heading = "十一、政府采购支出情况。"
    reserves = ("2025年度本部门面向中小企业预留政府采购项目预算金额20万元，"
                "面向小微企业预留政府采购项目预算金额18万元。")
    for total in ("2024年度", "上年度", "2025年度本级", "2025年度所属各预算单位",
                  "2025年度乙单位", "2025年度政府性基金预算", "2025年度非财政拨款"):
        [issue] = N01_ProcurementReserves().apply(document(heading + total + "政府采购预算总额为15万元。" + reserves))
        assert issue.severity == "manual_review", total
        assert issue.location["comparisons"] == []
        assert sorted(issue.location["missing_comparisons"]) == ["中小与总预算", "小微与总预算"]
    [issue] = N01_ProcurementReserves().apply(document(heading + "2025年度政府采购预算总额为15万元。" + reserves))
    assert issue.severity == "high"
    assert [result["difference_wan"] for result in issue.location["comparisons"]] == ["3.00", "5.00"]


def test_yoy_exact_tolerance_and_missing_prior_amount():
    prefix = "三公经费财政拨款支出决算数比2024年度减少3.59万元，下降15.31%，其中："
    tail = "公务用车购置及运行维护费支出决算减少3.59万元；公务接待费支出决算增加{}万元。"
    overseas = "因公出国（境）费支出决算与2024年度持平；"
    assert not N02_ThreePublicChange().apply(document(prefix + overseas + tail.format("0.02")))
    [issue] = N02_ThreePublicChange().apply(document(prefix + overseas + tail.format("0.03")))
    assert issue.severity == "high"
    [issue] = N02_ThreePublicChange().apply(document(prefix + tail.format("0.30")))
    assert issue.severity == "manual_review"
    assert issue.location["known_sum_wan"] == "-3.29"


def test_yoy_cross_page_direction_residue_keeps_both_evidence_pages_and_no_definite_delta():
    intro = "三公经费财政拨款支出决算数比2024年度"
    detail = ("19.51万元，减少97.94%，其中：因公出国（境）费支出决算减少0万元，"
              "公务用车购置及运行维护费支出决算减少19.51万元，公务接待费支出决算减少0万元。")
    [ambiguous] = N02_ThreePublicChange().apply(document(intro + "减", "增加" + detail))
    assert ambiguous.severity == "manual_review"
    assert ambiguous.location["total_change_wan"] is None
    assert "39.02" not in ambiguous.message
    assert {ref["page"] for ref in ambiguous.location["table_refs"]} == {2, 3}
    assert not N02_ThreePublicChange().apply(document(intro + "减少" + detail))


def test_class_share_uses_table_amount_and_keeps_correct_percentage():
    table = [["功能分类科目编码", "科目名称", "合计"], ["221", "住房保障支出", "149.72"],
             ["合计", "", "4,006.83"]]
    table_text = "一般公共预算财政拨款支出决算表\n单位：万元\n221 住房保障支出 149.72\n合计 4,006.83"
    text = "（二）一般公共预算财政拨款支出决算结构情况\n一般公共预算财政拨款支出4,006.83万元，住房保障支出（类）194.50万元，占3.74%。"
    [issue] = N03_ClassShares().apply(document(table_text, text, tables=([table], [])))
    [component] = issue.location["components"]
    assert component["action"] == "correct_amount_keep_percent"
    assert component["table_amount_wan"] == "149.72"
    assert component["table_percent"] == "3.74"
    assert issue.suggestion == "将住房保障支出金额‘194.50万元’改为‘149.72万元’，保留3.74%。"
    [wrong_unit] = N03_ClassShares().apply(document(
        table_text, text.replace("194.50万元", "149.72元"), tables=([table], []),
    ))
    [component] = wrong_unit.location["components"]
    assert component["action"] == "correct_unit_keep_amount_and_percent"
    assert (component["text_value"], component["text_unit"], component["text_amount_wan"]) == ("149.72", "元", "0.01")
    assert "原列149.72 元" in wrong_unit.message and "换算值为0.01万元" in wrong_unit.message
    assert wrong_unit.suggestion == "将‘149.72 元’改为‘149.72 万元’，保留 3.74%。"
    [manual] = N03_ClassShares().apply(document(text.replace("4,006.83", "0")))
    assert manual.severity == "manual_review"


def test_functional_code_check_excludes_same_row_in_economic_table():
    economic = [["经济分类科目编码", "科目名称", "决算数"], ["301", "工资福利支出", "17.00"]]
    functional = [["功能分类科目编码", "科目名称", "合计"], ["208", "", "", "教育支出", "17.00"],
                  ["208", "05", "02", "事业单位离退休", "17.00"]]
    doc = document("一般公共预算财政拨款基本支出决算表\n301 工资福利支出 17.00",
                   "支出决算表\n208 教育支出 17.00\n208 05 02 事业单位离退休 17.00",
                   tables=([economic], [functional]))
    [issue] = N10_FunctionCodes().apply(doc)
    assert issue.location["subject_code"] == "208"
    assert issue.location["expected_class_name"] == "社会保障和就业支出"


def test_functional_debt_classes_use_2025_mapping_and_unknown_stays_manual():
    checked = {"231": "债务还本支出", "232": "债务付息支出", "233": "债务发行费用支出"}

    def check(code, name):
        table = [["功能分类科目编码", "科目名称", "合计"], [code, name, "17.00"]]
        return N10_FunctionCodes().apply(document(f"支出决算表\n{code} {name} 17.00", tables=([table],)))

    for code, name in checked.items():
        assert not check(code, name)
        for other in set(checked.values()) - {name}:
            [issue] = check(code, other)
            assert issue.location["expected_class_name"] == name
            assert issue.severity == "warn"
    [unknown] = check("229", "其他支出")
    assert unknown.severity == "manual_review"


def test_current_asset_year_ignores_explicit_comparison():
    section = "七、财政拨款“三公”经费支出决算情况说明\n"
    comparison = "与2024年度相比，公务用车保有量为0辆。"
    claim = "2024年，甲单位开支财政拨款的公务用车保有量为0辆。"
    [issue] = N11_CurrentAssetYear().apply(document(section + comparison + claim))
    assert issue.location["reported_year"] == 2024
    assert comparison not in issue.evidence_text


def test_asset_subsection_marks_current_snapshot_year_and_ends_at_next_subsection():
    body = ("十一、其他重要事项的情况说明\n（三）国有资产占有使用情况说明\n"
            "截至{}年12月31日，本单位共有车辆0辆。2024年购入1辆，已处置。\n"
            "（四）其他事项\n截至2024年12月31日本单位共有车辆0辆。")
    assert not N11_CurrentAssetYear().apply(document(body.format(2025)))
    [issue] = N11_CurrentAssetYear().apply(document(body.format(2024)))
    assert "截至2024年12月31日" in issue.evidence_text
    assert issue.location["reported_year"] == 2024


def test_template_only_removes_complete_repeated_word():
    from src.engine.final_text_remediation import N09_TemplateResidue

    correct = "财政部门安排的行政单位基本医疗保险缴费经费。事业单位缴费经费。"
    assert not N09_TemplateResidue().apply(document(correct))
    [issue] = N09_TemplateResidue().apply(document("按规定安排医疗保险缴费经费经费。"))
    edit = issue.location["remediation_edit"]
    assert "医疗保险缴费经费经费".replace(edit["original"], edit["replacement"]) == "医疗保险缴费经费"


def test_fixed_spelling_requires_context_and_keeps_separate_source_occurrences():
    from src.engine.final_text_remediation import N08_FixedSpelling, N09_TemplateResidue

    doc = document("公务用车支出增加的主要原因是公用用车加油及维修增加。"
                   "《公用用车加油》是引用标题。根据实际工作实际情况支出。"
                   "另一个项目也根据实际工作实际情况支出。设置设备。")
    [typo] = N08_FixedSpelling().apply(doc)
    assert typo.location["remediation_edit"]["replacement"] == "公务用车加油"
    template = N09_TemplateResidue().apply(doc)
    assert len(template) == 2
    assert template[0].location["pos"] != template[1].location["pos"]


def test_whitelist_uses_original_complete_definition_and_keeps_missing_content():
    from src.services.final_ai_noise import FinalNoiseReview, STANDARD_DEFINITION

    original = STANDARD_DEFINITION.replace(":", "：")
    issue = {"id": "ai-one", "rule_id": "AI-TEXT-001", "tags": ["文字规范", "missing_char"],
             "evidence": [{"page": 2, "quote": "在专业活动及辅助活动之外"}],
             "suggestion": "建议改为“在专业业务活动及其辅助活动之外”。"}
    main = ["2025年度单位决算", f"第四部分 名词解释\n九、{original}"]
    assert FinalNoiseReview(main).action(issue)[0] == "suppress"
    split = ["第四部分 名词解释\n九、经营支出：指事业单位在专业活动", "及辅助活动之外开展非独立核算经营活动发生的支出。"]
    full_quote = {**issue, "evidence": [{"page": 2, "quote": original}]}
    assert FinalNoiseReview(split).action(full_quote)[0] == "suppress"

    incomplete = [main[0], main[1].replace("及辅助活动", "")]
    real = {**issue, "evidence": [{"page": 2, "quote": "在专业活动之外"}],
            "suggestion": "补充辅助活动口径。"}
    assert FinalNoiseReview(incomplete).action(real)[0] == "keep"
    unrelated = {**issue, "suggestion": "改为“指行政单位在专业业务活动及其辅助活动之外开展”。"}
    assert FinalNoiseReview(main).action(unrelated)[0] == "keep"


def test_two_qualified_endpoints_and_same_quote_duplicate_rules():
    from src.services.final_ai_noise import FinalNoiseReview

    values = ["2025年公务接待费决算0.30万元。", "2025年公务接待费决算0.31万元。"]
    review = FinalNoiseReview(values)
    issue = {"id": "ai-a", "tags": ["cross_section_conflict"], "severity": "high",
             "suggestion": "核对公务接待费。", "evidence": [{"page": 1, "quote": values[0]}]}
    assert review.action(issue)[0] == "manual_review"
    issue["location"] = {"evidence_pairs": [
        {"page": page, "quote": quote, "table_or_section": "三公经费决算数"}
        for page, quote in enumerate(values, 1)]}
    assert review.action(issue)[0] == "keep"
    same = {**issue, "id": "ai-b"}
    another = {**issue, "id": "ai-c", "suggestion": "核对分项资金范围。"}
    kept, ledger = review.apply([issue, same, another])
    assert [item["id"] for item in kept] == ["ai-a", "ai-c"]
    assert ledger[0]["representative_id"] == "ai-a"


def test_section_scope_preserves_next_page_note_and_flags_foreign_subheading():
    from src.engine.final_semantic_rules import N04_SectionMismatch

    overview = "第三部分 甲单位2025年度决算情况说明"
    seven = "七、财政拨款“三公”经费支出决算情况说明"
    eight = "八、政府性基金预算财政拨款收入支出决算情况说明"
    nine = "九、国有资本经营预算财政拨款收入支出决算情况说明"
    wrong = "（一）“三公”经费财政拨款支出决算总体情况说明。因公出国和公务用车支出均为0万元。"
    note = "甲单位2025年度无政府性基金预算财政拨款收入和支出。"
    [issue] = N04_SectionMismatch().apply(document(f"{overview}\n{seven}\n无三公支出。\n{eight}\n{wrong}",
                                                  f"{note}\n{nine}\n无国资支出。"))
    assert issue.severity == "manual_review"
    assert any(ref["page"] == 3 and ref["span"] == note for ref in issue.location["table_refs"])
    assert not N04_SectionMismatch().apply(document(f"{overview}\n{seven}\n{wrong}\n{eight}", f"{note}\n{nine}"))


def test_reason_rules_use_same_item_and_do_not_assert_why_payments_decreased():
    from src.engine.final_semantic_rules import N05_DirectionReason, N06_GenericReason

    prefix = ("第三部分 甲单位2025年度决算情况说明\n五、一般公共预算财政拨款支出决算情况说明\n"
              "1、城乡社区支出（类）管理事务（款）示范工程（项）。年初预算为92.35万元，支出决算为90.35万元。"
              "决算数小于预算数的主要原因：")
    [direction] = N05_DirectionReason().apply(document(prefix + "年中新增示范工程项目。"))
    assert direction.severity == "manual_review"
    assert not N05_DirectionReason().apply(document(prefix + "年中新增项目，但原工程款延期支付。"))
    [generic] = N06_GenericReason().apply(document(prefix + "按项目实际支出。"))
    assert generic.severity == "manual_review"
    assert not N06_GenericReason().apply(document(prefix + "按项目实际支出。", "具体原因是原施工款延期。"))


def test_audit_quote_cannot_cut_decimal_digits_or_the_unit():
    from src.engine.ai.audit_contract import validate_audit_items

    text = "住房保障支出194.50万元，占3.74%。"
    for quote in ("94.50万元", "住房保障支出194.5", "住房保障支出194.50"):
        parsed = validate_audit_items([{"quote": quote, "problem_type": "ratio_recalc",
                                       "confidence": .95, "severity": "medium", "suggestion": "核对分母"}],
                                      window_text=text)
        assert parsed.reasons == {"partial_numeric_quote": 1}
    full = validate_audit_items([{"quote": text, "problem_type": "ratio_recalc",
                                 "confidence": .95, "severity": "medium", "suggestion": "核对分母"}],
                                window_text=text)
    assert full.status == "ok"


def test_final_window_plan_covers_long_text_without_truncating_at_legacy_limit():
    from src.services.ai_window_builder import final_audit_plan, uncovered_ranges

    pages = ["2025年度单位决算"] + ["跨页续行内容。" * 2000] * 28
    full, _, windows = final_audit_plan(pages)
    assert len(windows) > 12
    assert all(len(window.text) <= 24000 for window in windows)
    assert not uncovered_ranges(windows, len(full))
    assert {page for window in windows for page in window.pages} == set(range(1, len(pages) + 1))


def test_final_specialty_retry_preserves_valid_part_of_partial_response():
    import asyncio
    from unittest.mock import patch

    from src.engine.ai.extractor_client import AuditOutcome, ExtractorClient, ExtractorConfig

    first = AuditOutcome(status="partial", issues=[{"quote": "有效原文"}],
                         rejection_reasons={"quote_not_in_window": 1}, attempts_log=[{"attempt": 1}])
    second = AuditOutcome(status="empty", attempts_log=[{"attempt": 2}], calls=[{"status": "empty"}])
    client = ExtractorClient(ExtractorConfig(enabled=True, recover_incomplete_audit=True,
                                            specialty_retries=1, specialty_retry_delay=0))
    with patch.object(client, "_run_direct_specialty", side_effect=[first, second]) as run:
        result = asyncio.run(client._run_direct_specialty_with_retry("全文页段", "", "narrative_consistency"))
    assert result.status == "ok"
    assert result.issues == first.issues
    assert result.calls[0]["first_rejection_reasons"] == {"quote_not_in_window": 1}
    assert [call.args[2] for call in run.call_args_list] == ["narrative_consistency"] * 2


def test_main_heading_wrap_does_not_hide_child_chapters():
    from src.engine.final_sections import final_headings

    for title in ("2025 年度部门决算情\n况说明", "2025 年度决\n算情况说明",
                  "2025 年\n度决算情况说明", "2025 年度\n单位决算情况说明"):
        headings = final_headings([
            "2025年度决算",
            f"第三部分 甲单位 {title}\n七、财政拨款“三公”经费支出决算情况说明\n本年无三公支出。",
        ])
        assert [heading.kind for heading in headings] == ["part_three", "three_public"]


def test_deadline_keeps_completed_specialty_in_the_same_window(monkeypatch):
    import asyncio

    from src.engine.ai.audit_prompts import SPECIALTIES
    from src.engine.ai.extractor_client import AuditOutcome
    from src.schemas.issues import AnalysisConfig
    from src.services.ai_findings import AIFindingsService
    from src.services.ai_window_builder import final_audit_plan

    service = AIFindingsService(AnalysisConfig())
    service._final_audit = True
    service.ai_client.config.enabled = True
    service.ai_client.config.specialty_retries = 0
    full_text, offsets, windows = final_audit_plan(["一段已经处理的决算说明。"])
    service.page_offsets = offsets
    monkeypatch.setattr("src.services.ai_model_settings.audit_time_budget", lambda *args, **kw: 10.02)

    async def direct(text, structured_context, specialty, *, attempt):
        if specialty == SPECIALTIES[1]:
            await asyncio.Event().wait()
        issue = {"problem_type": "grammar", "quote": text, "span": [0, len(text)]}
        return AuditOutcome(status="ok", specialty=specialty, issues=[issue], accepted_count=1,
                            calls=[{"specialty": specialty, "status": "ok", "attempts": attempt}])

    monkeypatch.setattr(service.ai_client, "_run_direct_specialty", direct)
    [result] = asyncio.run(service._run_window_audits(windows, "recheck", len(full_text)))
    assert [item["quote"] for item in result["issues"]] == [full_text]
    assert [(call["specialty"], call["status"]) for call in result["outcome"]["calls"]] == [
        (SPECIALTIES[0], "ok"), (SPECIALTIES[1], "partial"),
    ]


def test_resumed_specialty_reconciles_receipt_counters(tmp_path, monkeypatch):
    import asyncio
    import hashlib

    from src.engine.ai.audit_prompts import SPECIALTIES
    from src.engine.ai.extractor_client import AuditOutcome
    from src.schemas.issues import AnalysisConfig, JobContext
    from src.services.ai_findings import AIFindingsService
    from src.services.ai_window_builder import final_audit_plan

    file = tmp_path / "replay.pdf"
    file.write_bytes(b"checkpoint identity")
    pages = ["一段决算说明。"]
    full_text, _, [window] = final_audit_plan(pages)
    service = AIFindingsService(AnalysisConfig())
    context = JobContext(job_id="replay", pdf_path=str(file), page_texts=pages, pages=1)
    previous = {
        "pdf_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
        "ai_issues": [],
        "coverage": {
            "status": "partial", "reason": "window_or_call_incomplete", "planned_calls": 2,
            "succeeded_calls": 1, "valid_finding_calls": 1, "valid_empty_calls": 0,
            "failed_calls": 0, "partial_calls": 1, "attempts_total": 2, "retry_attempts": 0,
            "failed_units": [{"specialty": SPECIALTIES[1], "window_id": 0, "status": "partial", "attempts": 1}],
            "windows": [window.to_dict(full_text)], "uncovered_ranges": [],
        },
    }

    async def complete(*args, **kwargs):
        return AuditOutcome(status="empty", specialty=SPECIALTIES[1])

    monkeypatch.setattr(service.ai_client, "audit_specialty_once", complete)
    result = asyncio.run(service.resume_failed_units(context, previous))
    coverage = result["coverage"]
    assert coverage["status"] == "complete"
    assert coverage["reason"] == "all_planned_calls_valid"
    assert coverage["succeeded_calls"] == 2
    assert coverage["valid_empty_calls"] == 1 and coverage["valid_finding_calls"] == 1
    assert coverage["partial_calls"] == 0 and coverage["failed_units"] == []
    assert coverage["attempts_total"] == 3 and coverage["retry_attempts"] == 1
    assert all(row["fully_covered_physical_pages"] == [1] for row in coverage["specialty_coverage"].values())


def test_deadline_during_specialty_retry_keeps_first_attempt_findings(monkeypatch):
    import asyncio

    from src.engine.ai.audit_prompts import SPECIALTIES
    from src.engine.ai.extractor_client import AuditOutcome
    from src.schemas.issues import AnalysisConfig
    from src.services.ai_findings import AIFindingsService
    from src.services.ai_window_builder import final_audit_plan

    service = AIFindingsService(AnalysisConfig())
    service._final_audit = True
    service.audit_max_concurrency = 1
    service.ai_client.config.enabled = True
    service.ai_client.config.recover_incomplete_audit = True
    service.ai_client.config.specialty_retries = 1
    service.ai_client.config.specialty_retry_delay = 0
    full_text, offsets, windows = final_audit_plan(["一段仍需复核的决算说明。" * 30], window_chars=200)
    service.page_offsets = offsets
    monkeypatch.setattr("src.services.ai_model_settings.audit_time_budget", lambda *args, **kw: 10.02)

    async def direct(text, structured_context, specialty, *, attempt):
        if attempt == 2:
            await asyncio.Event().wait()
        issue = {"problem_type": "grammar", "quote": text, "span": [0, len(text)]}
        return AuditOutcome(status="partial", specialty=specialty, issues=[issue], accepted_count=1,
                            calls=[{"specialty": specialty, "status": "partial", "attempts": attempt}])

    monkeypatch.setattr(service.ai_client, "_run_direct_specialty", direct)
    first, *unstarted = asyncio.run(service._run_window_audits(windows, "recheck", len(full_text)))
    assert [item["quote"] for item in first["issues"]] == [windows[0].text]
    assert [(call["specialty"], call["attempts"]) for call in first["outcome"]["calls"]] == [
        (SPECIALTIES[0], 2), (SPECIALTIES[1], 0),
    ]
    assert unstarted and all(unit["outcome"]["attempts"] == 0 for unit in unstarted)


def test_resume_keeps_distinct_edits_on_the_same_quote(tmp_path, monkeypatch):
    import asyncio
    import hashlib

    from src.engine.ai.audit_prompts import SPECIALTIES
    from src.engine.ai.extractor_client import AuditOutcome
    from src.schemas.issues import AnalysisConfig, JobContext
    from src.services.ai_findings import AIFindingsService
    from src.services.ai_window_builder import final_audit_plan

    path = tmp_path / "replay.pdf"
    path.write_bytes(b"same report")
    quote = "补助补助支出决算情。"
    full, offsets, [window] = final_audit_plan([quote])
    service = AIFindingsService(AnalysisConfig())
    context = JobContext(job_id="same-report", pdf_path=str(path), page_texts=[quote], pages=1)
    first = {"problem_type": "grammar", "quote": quote, "span": [0, len(quote)], "confidence": .95,
             "page": 1, "severity": "low", "suggestion": "删除重复的“补助”。"}
    second = {**first, "suggestion": "在“决算情”后补“况”。"}
    kept = service._convert_semantic_issues_to_items([first], context, offsets)[0].model_dump(mode="json")
    previous = {
        "pdf_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "ai_issues": [kept],
        "coverage": {
            "planned_calls": 2, "succeeded_calls": 1, "windows": [window.to_dict(full)],
            "failed_units": [{"specialty": SPECIALTIES[1], "window_id": 0, "status": "partial", "attempts": 1}],
        },
    }

    async def complete(*args, **kwargs):
        return AuditOutcome(status="ok", specialty=SPECIALTIES[1], issues=[dict(first), dict(second)])

    monkeypatch.setattr(service.ai_client, "audit_specialty_once", complete)
    result = asyncio.run(service.resume_failed_units(context, previous))
    assert result["ai_issues"][0] == kept
    assert len(result["ai_issues"]) == 2
    assert "况" in result["ai_issues"][1]["suggestion"]
