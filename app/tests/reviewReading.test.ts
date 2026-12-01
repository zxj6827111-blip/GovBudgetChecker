import assert from "node:assert/strict";

import { toUiProblems } from "../lib/uiAdapters";
import {
  buildAmountComparison,
  buildCalculationGroups,
  buildEvidenceRefDisplay,
  buildExpenditureTableView,
  buildHorizontalReconciliationView,
  buildPdfCalculationHighlights,
  buildPdfCheckGuidance,
  buildStructuredIssueBreakdown,
  cleanReadableTitle,
  detailSummary,
  evidenceRoleLabel,
  findRelatedRootCauseLinks,
  formatEvidenceBadgeLabel,
  humanizeSuggestion,
  selectCardEvidenceRefs,
  splitBlankZeroSummary,
} from "../app/components/review-workbench/reviewReadingAdapters";
import {
  composeDecisionNote,
  isIgnoreReasonComplete,
  parseDecisionNote,
  stripIgnoreReason,
} from "../app/components/review-workbench/reviewDecisionNotes";

// 与真实 V33-244 落库结果同形：合计与三个分项都带 current_value 和精确坐标。
function cell(role: string, operand: number, field: string, value: string) {
  return {
    role,
    relation_id: "three_public:决算:total_actual:sum",
    operand_id: `three_public:决算:total_actual:sum:${operand}`,
    current_value: value,
    table: "FIN_07_three_public",
    row: "合计",
    field,
    subject_code: "total",
    subject_name: "合计",
    physical_page: 15,
    page: 15,
    bbox: [129.6, 218.7, 187.7, 247.1],
    location_level: "exact_cell",
    verification_status: "verified",
  };
}

const sumIssue = {
  id: "issue-v33-244",
  rule_id: "V33-244",
  source: "rule",
  severity: "info",
  title: "三公经费决算total_actual分项合计",
  message: "三公经费决算total_actual分项合计：表内合计41.24万元，分项之和41.23万元，差额0.01万元。可能为取整误差。",
  location: {
    page: 15,
    table_refs: [
      cell("parent", 0, "total_actual", "41.24"),
      cell("child", 1, "overseas", "29.31"),
      cell("child", 2, "vehicle_purchase_operation", "9.12"),
      cell("child", 3, "reception", "2.80"),
    ],
  },
  evidence_verification: { status: "verified", source_identity_complete: true },
};

function mapOne(issue: Record<string, unknown>) {
  const detail: any = {
    job_id: "job-reading",
    result: {
      merged: { merge_policy_version: "fact-check-relation-v1", merged_ids: [issue.id] },
      rule_findings: [issue],
      ai_findings: [],
    },
    structured_ingest: {},
    ignored_issue_ids: [],
  };
  const [problem] = toUiProblems(detail);
  assert.ok(problem);
  return problem;
}

const sumProblem = mapOne(sumIssue);
const groupedDetailProblem = mapOne({ ...sumIssue, rule_id: "V33-251",
  title: "支出决算具体情况的分项合计与总额不一致",
  message: "年初预算分项合计不一致；支出决算分项合计不一致。",
  display: { summary: "支出决算具体情况逐项列示的年初预算合计" },
  location: { ...sumIssue.location, detail_sum_checks: [{ checklist_item: "C-11" }, { checklist_item: "C-12" }] },
});
assert.equal(groupedDetailProblem.title, "支出决算具体情况的分项合计与总额不一致");
assert.match(groupedDetailProblem.description, /年初预算.*支出决算/);
const groups = buildCalculationGroups(sumProblem);
assert.equal(groups.length, 1);
const [group] = groups;
assert.equal(group.total.valueText, "41.24");
assert.deepEqual(group.items.map((item) => item.valueText), ["29.31", "9.12", "2.80"]);
assert.equal(group.itemsSum, "41.23");
assert.equal(group.difference, "0.01");
// 各项标签只保留区分它们的部分，不重复表名和“合计”行名。
assert.equal(new Set(group.items.map((item) => item.label)).size, 3);
for (const row of [group.total, ...group.items]) {
  assert.ok(!row.label.includes("合计 · "), row.label);
  assert.equal(row.page, 15);
  assert.equal(row.located, true);
}
// 每一行都能回到原文：key 必须是问题证据引用里的 key。
const refKeys = new Set(sumProblem.evidenceRefs?.map((ref) => ref.key));
for (const row of [group.total, ...group.items]) assert.ok(refKeys.has(row.key));

assert.deepEqual(buildAmountComparison(sumProblem, groups), {
  labels: ["表内合计", "明细合计", "差额"],
  values: ["41.24", "41.23", "0.01"],
});

// 认证空白是可定位的计算0；不同规则引用同一组原格时只展一组。
const blankRefs = sumIssue.location.table_refs.map((ref, index) => ({
  ...ref, source_cell_id: `native:r1c${index}`, current_value: index === 3 ? "0.00" : ref.current_value,
  blank_as_zero: index === 3,
}));
const duplicateRefs = blankRefs.map((ref, index) => ({ ...ref,
  relation_id: "other-rule:same-formula", operand_id: `other:${index}`,
}));
const [blankGroup] = buildCalculationGroups(mapOne({ ...sumIssue,
  location: { table_refs: [...blankRefs, ...duplicateRefs] },
}));
assert.equal(buildCalculationGroups(mapOne({ ...sumIssue,
  location: { table_refs: [...blankRefs, ...duplicateRefs] },
})).length, 1);
assert.equal(blankGroup.items[2].blankAsZero, true);
assert.equal(blankGroup.items[2].located, true);
assert.equal(blankGroup.itemsSum, "38.43");
const otherColumn = duplicateRefs.map((ref) => ({ ...ref, field: `${ref.field}_different`, source_cell_id: `${ref.source_cell_id}-different` }));
assert.equal(buildCalculationGroups(mapOne({ ...sumIssue,
  location: { table_refs: [...blankRefs, ...otherColumn] },
})).length, 2);

// 同一原行的三列并排，201的基本空白0和项目3不能互相替代。
const columnCell = (code: string, indicator: string, value: string, blank = false) => ({
  key: `expenditure:T3:${code}:${indicator}`, indicator, value, page: 12,
  bbox: [10, 20, 30, 40], blank_as_zero: blank,
});
const threeColumnContext = {
  verified: true, checked_indicator: "basic_actual",
  rows: [
    { code: "total", name: "合计", row_status: "mismatch", row_difference: "-1", cells: [
      columnCell("total", "total_actual", "10"), columnCell("total", "basic_actual", "8"), columnCell("total", "project_actual", "3")] },
    { code: "201", name: "一般公共服务支出", row_status: "ok", row_difference: "0", cells: [
      columnCell("201", "total_actual", "3"), columnCell("201", "basic_actual", "0", true), columnCell("201", "project_actual", "3")] },
    { code: "208", name: "社会保障和就业支出", row_status: "ok", row_difference: "0", cells: [
      columnCell("208", "total_actual", "7"), columnCell("208", "basic_actual", "7"), columnCell("208", "project_actual", "0", true)] },
  ],
  columns: [
    { indicator: "total_actual", actual: "10", computed: "10", difference: "0", status: "ok" },
    { indicator: "basic_actual", actual: "8", computed: "7", difference: "1", status: "mismatch" },
    { indicator: "project_actual", actual: "3", computed: "3", difference: "0", status: "ok" },
  ],
};
const columnsProblem = mapOne({ ...sumIssue, location: { ...sumIssue.location, expenditure_context: threeColumnContext } });
assert.equal(columnsProblem.expenditureContext?.rows.length, 3);
assert.equal(columnsProblem.expenditureContext?.rows[1].cells[1].blankAsZero, true);
assert.equal(columnsProblem.expenditureContext?.rows[1].cells[2].value, "3");
for (const row of columnsProblem.expenditureContext!.rows) for (const cell of row.cells)
  assert.ok(columnsProblem.evidenceRefs?.some((ref) => ref.key === cell.key && ref.page === cell.page && ref.bbox));
assert.equal(mapOne({ ...sumIssue, location: { expenditure_context: { ...threeColumnContext, verified: false } } }).expenditureContext, undefined);

// 任一金额无法解析时不给出半截加总。
const brokenProblem = mapOne({
  ...sumIssue,
  id: "issue-broken",
  location: { page: 15, table_refs: [cell("parent", 0, "total_actual", "41.24"), cell("child", 1, "overseas", "—")] },
});
const [brokenGroup] = buildCalculationGroups(brokenProblem);
assert.equal(brokenGroup.itemsSum, null);
assert.equal(brokenGroup.difference, null);
assert.equal(buildAmountComparison(brokenProblem, [brokenGroup]), null);

// 只有总额定位、没有逐项操作数的规则（如 V33-251）不生成计算明细。
const textOnly = mapOne({
  id: "issue-v33-251",
  rule_id: "V33-251",
  source: "rule",
  severity: "medium",
  title: "支出决算具体情况逐项列示的年初预算合计31743.94万元，与该部分所列年初预算总额32043.94万元不一致，相差300.00万元",
  message: "支出决算具体情况逐项列示的年初预算合计31743.94万元，与该部分所列年初预算总额32043.94万元不一致，相差300.00万元（可能漏列科目）。",
  location: { page: 19, table_refs: [{ role: "原文位置1", page: 19, span: "年初预算为 32043.94 万元，" }] },
});
assert.deepEqual(buildCalculationGroups(textOnly), []);
assert.equal(buildAmountComparison(textOnly, []), null);
assert.equal(detailSummary(textOnly.title, textOnly.description), "可能漏列科目");

// 问题自带当前值/应为/差额时优先使用。
assert.deepEqual(buildAmountComparison({ ...textOnly, actual: "141.12", expected: "165.80", difference: "-24.68" }, []), {
  labels: ["当前值", "应为", "差额"],
  values: ["141.12", "165.80", "-24.68"],
});

assert.equal(detailSummary("重复词", "重复词"), "");
assert.equal(detailSummary("重复词", "重复词。"), "");
assert.equal(detailSummary("标题", "完全不同的说明。"), "完全不同的说明。");

// 忽略理由写在 note 开头，补充意见原样保留。
const note = composeDecisionNote({ label: "口径不同", detail: "第 19 页按\n全口径列示" }, "已与单位电话核实");
assert.equal(note, "忽略理由：口径不同\n说明：第 19 页按 全口径列示\n\n已与单位电话核实");
assert.deepEqual(parseDecisionNote(note), {
  ignoreReason: { label: "口径不同", detail: "第 19 页按 全口径列示" },
  userNote: "已与单位电话核实",
});
assert.equal(stripIgnoreReason(note), "已与单位电话核实");
assert.equal(composeDecisionNote({ label: "取整误差", detail: "" }, ""), "忽略理由：取整误差");
assert.deepEqual(parseDecisionNote("忽略理由：取整误差"), { ignoreReason: { label: "取整误差", detail: "" }, userNote: "" });
assert.deepEqual(parseDecisionNote("普通意见\n第二行"), { ignoreReason: null, userNote: "普通意见\n第二行" });
assert.deepEqual(parseDecisionNote(null), { ignoreReason: null, userNote: "" });

assert.equal(isIgnoreReasonComplete("rounding", ""), true);
assert.equal(isIgnoreReasonComplete("other", "  "), false);
assert.equal(isIgnoreReasonComplete("other", "已在附表说明"), true);
assert.equal(isIgnoreReasonComplete("unknown", "x"), false);

// 多条原文对照证据（如 CMM-007）必须把技术角标换成人话，并保留每条自带的原文片段。
assert.equal(evidenceRoleLabel("增减句"), "同比增减说明（增减额与百分比）");
assert.equal(evidenceRoleLabel("本期披露"), "本期金额说明（用于推算上年基期）");
assert.equal(evidenceRoleLabel("occurrence"), "原文出现位置");
assert.equal(evidenceRoleLabel("原文位置2"), "原文");

const cmm007Problem = mapOne({
  id: "CMM-007-9",
  rule_id: "CMM-007",
  source: "rule",
  severity: "error",
  title: "同比零基数/增减额与增长百分比复算不一致",
  message: "本期 11.67 万元、减少 1.92 万元，复算基期 13.59 万元。",
  evidence: [{ page: 19, text: "因公出国（境）费支出决算\n减少 1.92 万元，下降 16.45%；" }],
  evidence_verification: { status: "verified", source_identity_complete: true },
  location: {
    page: 19,
    table_refs: [
      {
        role: "增减句",
        page: 19,
        physical_page: 19,
        section: "七、财政拨款“三公”经费支出决算情况说明",
        quote: "因公出国（境）费支出决算\n减少 1.92 万元，下降 16.45%；",
        bbox: [89.88, 486.11, 505.44, 532.31],
        location_level: "exact_span",
        verification_status: "verified",
      },
      {
        role: "本期披露",
        page: 19,
        physical_page: 19,
        section: "七、财政拨款“三公”经费支出决算情况说明",
        quote: "因公出国（境）\n费决算为 11.67 万元，完成预算的 233.40%；",
        bbox: [89.88, 267.71, 506.04, 313.91],
        location_level: "exact_span",
        verification_status: "verified",
      },
    ],
  },
});

const cmmRefs = cmm007Problem.evidenceRefs ?? [];
assert.equal(cmmRefs.length, 2);
assert.equal(cmmRefs[0].quoteText, "因公出国（境）费支出决算减少 1.92 万元，下降 16.45%；");
assert.equal(cmmRefs[1].quoteText, "因公出国（境）费决算为 11.67 万元，完成预算的 233.40%；");
assert.deepEqual(
  buildEvidenceRefDisplay(cmmRefs[0], cmmRefs.length, "", true),
  {
    roleLabel: "同比增减说明（增减额与百分比）",
    heading: "同比增减说明（增减额与百分比）",
    body: "“因公出国（境）费支出决算减少 1.92 万元，下降 16.45%；”",
  },
);
assert.deepEqual(
  buildEvidenceRefDisplay(cmmRefs[1], cmmRefs.length, "", true),
  {
    roleLabel: "本期金额说明（用于推算上年基期）",
    heading: "本期金额说明（用于推算上年基期）",
    body: "“因公出国（境）费决算为 11.67 万元，完成预算的 233.40%；”",
  },
);
assert.deepEqual(
  buildEvidenceRefDisplay(textOnly.evidenceRefs![0], 1, "“年初预算为 32043.94 万元，”", true),
  {
    roleLabel: "原文",
    body: "“年初预算为 32043.94 万元，”",
  },
);
assert.deepEqual(
  buildEvidenceRefDisplay({ role: "child", valueText: "9.12" }, 2, "", true),
  {
    roleLabel: "明细项",
    body: "明细项 · 9.12 万元",
  },
);

// 1. 支出三列复算：左侧计算高亮只画当前校验列（跳过其余列），且右侧证据列表已排除 calcKeys 不重复出蓝框。
const expRowCell = (code: string, rowIndex: number, indicator: string, value: string, blank = false) => ({
  key: `expenditure:T3:${code}:${indicator}`,
  indicator,
  value,
  page: 12,
  bbox: [10, 20 + rowIndex * 30, 30, 40 + rowIndex * 30],
  blank_as_zero: blank,
});
const expHighlightProblem = mapOne({
  ...sumIssue,
  location: {
    ...sumIssue.location,
    expenditure_context: {
      verified: true,
      checked_indicator: "basic_actual",
      rows: [
        { code: "total", name: "合计", row_status: "mismatch", row_difference: "-1", cells: [
          expRowCell("total", 0, "total_actual", "10"), expRowCell("total", 0, "basic_actual", "8"), expRowCell("total", 0, "project_actual", "3")] },
        { code: "201", name: "一般公共服务支出", row_status: "ok", row_difference: "0", cells: [
          expRowCell("201", 1, "total_actual", "3"), expRowCell("201", 1, "basic_actual", "0", true), expRowCell("201", 1, "project_actual", "3")] },
        { code: "208", name: "社会保障和就业支出", row_status: "ok", row_difference: "0", cells: [
          expRowCell("208", 2, "total_actual", "7"), expRowCell("208", 2, "basic_actual", "7"), expRowCell("208", 2, "project_actual", "0", true)] },
      ],
      columns: threeColumnContext.columns,
    },
  },
});
const expHighlights = buildPdfCalculationHighlights(expHighlightProblem);
assert.equal(expHighlights.length, 3);
assert.ok(expHighlights.every((h) => h.key.endsWith(":basic_actual")));
assert.equal(expHighlights[0].tone, "total");
assert.equal(expHighlights[0].badge, "=");
assert.equal(expHighlights[1].tone, "blank_item");
assert.equal(expHighlights[1].badge, "空=0");
assert.equal(expHighlights[2].tone, "item");
assert.equal(expHighlights[2].badge, "+");
assert.match(buildPdfCheckGuidance(expHighlightProblem, 12) ?? "", /红框【= 总计 8】应等于同列蓝框【\+ 类科目】之和/);

// 2. V33-222 table_refs + fact_source_refs 同页同 bbox 重叠格只保留 1 条，并替换为可读角色。
const overlapProblem = mapOne({
  id: "v33-222-overlap",
  rule_id: "V33-222",
  source: "rule",
  severity: "error",
  title: "一般公共预算支出合计表文金额不一致",
  message: "原文474.77万元，表内62591.75万元",
  evidence_verification: { status: "verified", source_identity_complete: true },
  location: {
    page: 12,
    table_refs: [
      {
        role: "final_disclosure_amount:0",
        page: 12,
        physical_page: 12,
        quote: "62591.75",
        bbox: [307.9, 721.7, 364.4, 746.2],
        location_level: "exact_cell",
        verification_status: "verified",
      },
      {
        role: "原文决算金额声明",
        page: 17,
        physical_page: 17,
        quote: "一般公共预算财政拨款支出 474.77 万元",
        bbox: [119.8, 704.1, 384.2, 719.1],
        location_level: "exact_span",
        verification_status: "verified",
      },
    ],
    fact_source_refs: [
      {
        role: "原始表格金额",
        page: 12,
        physical_page: 12,
        span: "62591.75",
        bbox: [307.9, 721.7, 364.4, 746.2],
        location_level: "exact_cell",
        verification_status: "verified",
      },
    ],
  },
});
const overlapRefs = selectCardEvidenceRefs(overlapProblem);
assert.equal(overlapRefs.length, 2);
assert.equal(overlapRefs[0].role, "原始表格金额");
assert.equal(evidenceRoleLabel("final_disclosure_amount:0"), "原表决算金额");

// 3. 超 26 条证据改用数字编号，不绕回 A/B。
assert.equal(formatEvidenceBadgeLabel(0, 26), "A");
assert.equal(formatEvidenceBadgeLabel(25, 26), "Z");
assert.equal(formatEvidenceBadgeLabel(26, 28), "27");

// 4. 存量脏标题、英文指标、空白格约定刷屏与同比区分标签清洗。
assert.equal(
  cleanReadableTitle(
    "经济分类303明细归集：表内合计33.43万元，分项之和33.28万元，差额0.15万元。超过金额容差。；以下原件空白格按0参与计算：第14页 科目30301 ",
    "",
    "V33-243",
  ),
  "经济分类303明细归集",
);
assert.equal(cleanReadableTitle("层级校验失败(208/project_actual)", "", "V33-005"), "科目 208 层级校验失败（项目支出）");
assert.equal(
  cleanReadableTitle(
    "同比比例与同条金额不一致",
    "本年1641.81万元",
    "V33-234",
    "四、财政拨款收入支出决算总体情况说明 收入支出总计1,641.81万元",
  ),
  "同比比例与同条金额不一致 · 财政拨款收支总计",
);
assert.equal(
  cleanReadableTitle(
    "同比零基数/增减额与增长百分比复算不一致",
    "增减额与同比百分比复算不一致（收入支出总计）：本期 1641.81",
    "CMM-007",
    "四、财政拨款收入支出决算总体情况说明 收入支出总计1,641.81万元",
  ),
  "同比零基数/增减额与增长百分比复算不一致 · 财政拨款收支总计",
);
assert.equal(cleanReadableTitle("支出决算具体情况未细化到项：“8.卫生健康支出", "", "V33-251"), "支出决算具体情况未细化到项");
assert.equal(
  cleanReadableTitle("说明5功能分类类款项名称与T5不一致", "说明5款级科目名称与T5不一致（208-08）", "V33-227"),
  "说明5功能分类类款项名称与《一般公共预算财政拨款支出决算表》不一致 · 科目 208-08",
);
const blankSplit = splitBlankZeroSummary(
  "表内合计33.43万元，分项之和33.28万元，差额0.15万元；以下原件空白格按0参与计算：第14页 科目30301 离休费/决算金额，依据约定U-5-verified-blank-zero-20261108；第14页 科目30303 退职（役）费/决算金额，依据约定U-5-verified-blank-zero-20261108",
);
assert.equal(blankSplit.mainText, "表内合计33.43万元，分项之和33.28万元，差额0.15万元");
assert.equal(blankSplit.blankNotes.length, 2);
assert.equal(blankSplit.conventionId, "U-5-verified-blank-zero-20261108");
// 多行勾稽（如 V33-233）逐行剥离空白格约定尾巴，不能把第 2、3 行主结论吞掉。
const multiLineBlankSplit = splitBlankZeroSummary(
  "科目208横向合计：差额169.97万元。；以下原件空白格按0参与计算：第13页 科目208/项目支出，依据约定U-5-verified-blank-zero-20261108\n科目2109900横向合计：差额7.16万元。；以下原件空白格按0参与计算：第13页 科目2109900/基本支出，依据约定U-5-verified-blank-zero-20261108",
);
assert.equal(multiLineBlankSplit.mainText, "科目208横向合计：差额169.97万元。\n科目2109900横向合计：差额7.16万元。");
assert.equal(multiLineBlankSplit.blankNotes.length, 2);

// 5. 同表同差额级联根因关联（如支出决算表差额 169.97 万 <-> 科目 208 层级校验差额 169.97 万）。
const colTotalProblem = mapOne({
  id: "col-total-1",
  rule_id: "V33-005",
  source: "rule",
  severity: "error",
  title: "支出决算表本年支出合计列合计不一致",
  message: "表内总计1641.81万元，各类科目合计1471.84万元，差额169.97万元。",
  location: {
    page: 9,
    table_code: "FIN_03_expenditure",
    column: "total_actual",
    expenditure_context: {
      ...threeColumnContext,
      checked_indicator: "total_actual",
      columns: [
        { indicator: "total_actual", actual: "1641.81", computed: "1471.84", difference: "169.97", status: "mismatch" },
        { indicator: "basic_actual", actual: "1184.35", computed: "1184.35", difference: "0", status: "ok" },
        { indicator: "project_actual", actual: "457.45", computed: "287.49", difference: "169.96", status: "mismatch" },
      ],
    },
  },
});
const hierarchyProblem = mapOne({
  id: "hier-208",
  rule_id: "V33-005",
  source: "rule",
  severity: "error",
  title: "层级校验失败(208)",
  message: "父级金额(144.34) != 子级之和(314.31)，差额169.97万元。",
  location: { page: 9, table_code: "FIN_03_expenditure", column: "total_actual" },
});
const rootLinks = findRelatedRootCauseLinks(colTotalProblem, [
  { problem: colTotalProblem, num: 1 },
  { problem: hierarchyProblem, num: 3 },
]);
assert.equal(rootLinks.length, 1);
assert.equal(rootLinks[0].problemId, "hier-208");
assert.equal(rootLinks[0].relation, "cause");

// 6. 支出三列逐类复算表尾视图模型：无横向差错时隐藏右侧干扰列，表尾直接对齐各类合计/表内总计/列内核对。
const cleanTableView = buildExpenditureTableView({
  ...colTotalProblem.expenditureContext!,
  rows: colTotalProblem.expenditureContext!.rows.map((r) =>
    r.code === "total" ? { ...r, rowStatus: "rounding_hint", rowDifference: "0.01" } : r,
  ),
});
assert.equal(cleanTableView.showRowCheckColumn, false);
assert.equal(cleanTableView.totalRow?.code, "total");
assert.deepEqual(
  cleanTableView.classRows.map((r) => r.code),
  ["201", "208"],
);
assert.deepEqual(
  cleanTableView.columnSummaries.map((c) => c.verdictText),
  ["相差 169.97", "相符", "相差 169.96"],
);
assert.equal(cleanTableView.columnSummaries[0].computedFormatted, "1,471.84");
assert.equal(cleanTableView.columnSummaries[0].actualFormatted, "1,641.81");
assert.equal(cleanTableView.columnSummaries[0].totalCell?.key, "expenditure:T3:total:total_actual");
assert.equal(cleanTableView.columnSummaries[0].isChecked, true);

// 当任意行存在横向 mismatch 时自动显示右侧横向核对列，不丢失横向不平线索。
const rowMismatchTableView = buildExpenditureTableView(colTotalProblem.expenditureContext!);
assert.equal(rowMismatchTableView.showRowCheckColumn, true);

// 7. 纵向层级校验（#3/#4 形态）：跨页子科目按编码升序排列，并给出“相差 ...（原表少计）”表尾结论。
const hierWithChildren = mapOne({
  id: "hier-208-proj",
  rule_id: "V33-005",
  source: "rule",
  severity: "error",
  title: "层级校验失败(208/project_actual)",
  message: "父级金额(0.00) != 子级之和(169.97)，差额169.97万元。",
  location: {
    page: 10,
    table_code: "FIN_03_expenditure",
    column: "project_actual",
    table_refs: [
      {
        role: "child",
        relation_id: "FIN_03_expenditure:208:project_actual",
        operand_id: "FIN_03_expenditure:208:project_actual:2",
        subject_code: "20808",
        subject_name: "抚恤",
        table: "FIN_03_expenditure",
        field: "project_actual",
        current_value: "169.97",
        physical_page: 10,
        bbox: [10, 20, 30, 40],
        location_level: "exact_cell",
        verification_status: "verified",
      },
    ],
    native_blank_calculation_refs: [
      {
        role: "parent",
        relation_id: "FIN_03_expenditure:208:project_actual",
        operand_id: "FIN_03_expenditure:208:project_actual:0",
        subject_code: "208",
        subject_name: "社会保障和就业支出",
        table: "FIN_03_expenditure",
        field: "project_actual",
        current_value: "0.00",
        blank_as_zero: true,
        source_cell_id: "c-parent",
        physical_page: 9,
        bbox: [10, 10, 30, 20],
        location_level: "exact_cell",
        verification_status: "verified",
      },
      {
        role: "child",
        relation_id: "FIN_03_expenditure:208:project_actual",
        operand_id: "FIN_03_expenditure:208:project_actual:1",
        subject_code: "20805",
        subject_name: "行政事业单位养老支出",
        table: "FIN_03_expenditure",
        field: "project_actual",
        current_value: "0.00",
        blank_as_zero: true,
        source_cell_id: "c-child-20805",
        physical_page: 9,
        bbox: [10, 30, 30, 40],
        location_level: "exact_cell",
        verification_status: "verified",
      },
    ],
  },
});
assert.equal(hierWithChildren.description.includes("≠"), true);
const [hierGroup] = buildCalculationGroups(hierWithChildren);
assert.equal(hierGroup.direction, "vertical");
assert.equal(hierGroup.columnLabel, "项目支出");
assert.deepEqual(hierGroup.distinctPages, [9, 10]);
assert.deepEqual(
  hierGroup.items.map((item) => item.subjectCode),
  ["20805", "20808"],
);
assert.equal(hierGroup.verdictStatus, "mismatch");
assert.equal(hierGroup.verdictText, "相差 169.97（原表少计）");

// 8. 多行横向勾稽（#5 V33-233 形态）：还原第 13 页真实列名（合计 / 基本支出 / 项目支出），提示漏填原因，PDF 用紧凑角标不遮挡原数字。
const hCell = (rel: string, idx: number, role: "parent" | "child", code: string, name: string, field: string, val: string, blank = false) => ({
  role,
  relation_id: rel,
  operand_id: `${rel}:${idx}`,
  subject_code: code,
  subject_name: name,
  table: "FIN_05_general_public_expenditure",
  field,
  current_value: val,
  blank_as_zero: blank,
  source_cell_id: `h-${code}-${field}`,
  physical_page: 13,
  bbox: [10, 20 + idx * 10 + (code === "2109900" ? 50 : 0), 30, 28 + idx * 10 + (code === "2109900" ? 50 : 0)],
  location_level: "exact_cell",
  verification_status: "verified",
});
const multiRowHorizontal = mapOne({
  id: "v33-233-multi",
  rule_id: "V33-233",
  source: "rule",
  severity: "error",
  title: "一般公共预算财政拨款支出决算表多行勾稽不平",
  message: "科目208横向合计不平；科目2109900横向合计不平",
  location: {
    page: 13,
    table_refs: [
      hCell("FIN_05:horizontal:208", 0, "parent", "208", "社会保障和就业支出", "total_actual", "314.32"),
      hCell("FIN_05:horizontal:208", 1, "child", "208", "社会保障和就业支出", "basic_actual", "144.35"),
      hCell("FIN_05:horizontal:2109900", 0, "parent", "2109900", "其他卫生健康支出", "total_actual", "7.16"),
    ],
    native_blank_calculation_refs: [
      hCell("FIN_05:horizontal:208", 2, "child", "208", "社会保障和就业支出", "project_actual", "0.00", true),
      hCell("FIN_05:horizontal:2109900", 1, "child", "2109900", "其他卫生健康支出", "basic_actual", "0.00", true),
      hCell("FIN_05:horizontal:2109900", 2, "child", "2109900", "其他卫生健康支出", "project_actual", "0.00", true),
    ],
  },
});
const hGroups = buildCalculationGroups(multiRowHorizontal);
assert.equal(hGroups.length, 2);
assert.ok(hGroups.every((g) => g.direction === "horizontal"));
const hView = buildHorizontalReconciliationView(hGroups);
assert.equal(hView.totalColumnLabel, "合计");
assert.deepEqual(
  hView.measureColumns.map((c) => c.label),
  ["基本支出", "项目支出"],
);
assert.equal(hView.rows.length, 2);
assert.deepEqual(hView.rows.map((r) => r.subjectLabel), ["208 社会保障和就业支出", "2109900 其他卫生健康支出"]);
assert.deepEqual(hView.rows.map((r) => r.verdictText), ["相差 169.97", "相差 7.16"]);
assert.deepEqual(hView.rows.map((r) => r.missingHint), ["项目支出漏填", "右侧分项全空漏填"]);
const hHighlights = buildPdfCalculationHighlights(multiRowHorizontal);
assert.equal(hHighlights.filter((h) => h.tone === "total").every((h) => h.badge === "="), true);
assert.equal(hHighlights.filter((h) => h.tone === "item").every((h) => h.badge === "+"), true);
assert.equal(hHighlights.filter((h) => h.tone === "blank_item").every((h) => h.badge === "空=0"), true);
assert.match(buildPdfCheckGuidance(multiRowHorizontal) ?? "", /横向逐行核对.*2 行不平/);

// 9. 非单元格类问题的结构化对账表（同比复算 / 表文金额 / 双列总分 / 科目名称 / 小数位）与具体修改建议。
const yoyNormal = buildStructuredIssueBreakdown(
  mapOne({
    id: "yoy-1",
    rule_id: "CMM-007",
    title: "同比零基数/增减额与增长百分比复算不一致",
    message: "增减额与同比百分比复算不一致（收入支出总计）：本期 1641.81 万元、增加 230 万元，复算基期 1411.81 万元，应为增长16.29%，声明 14.01%，相差 2.28 个百分点。",
    location: { page: 18, table_refs: [{ role: "增减句", page: 18, quote: "增加 230 万元，增长 14.01%" }] },
  }),
);
assert.equal(yoyNormal?.kind, "yoy");
assert.equal(yoyNormal?.rows[2].value, "1,411.81 万元");
assert.equal(yoyNormal?.footer?.verdictText, "相差 2.28 个百分点");

const yoyZero = buildStructuredIssueBreakdown(
  mapOne({
    id: "yoy-0",
    rule_id: "CMM-007",
    title: "同比零基数/增减额与增长百分比复算不一致",
    message: "同比零基数百分比无定义（公务接待费）：本期 3.85 万元，增加 3.85 万元，复算基期为 0，却声明「增长100%」。",
    location: { page: 22 },
  }),
);
assert.equal(yoyZero?.kind, "yoy");
assert.match(yoyZero?.footer?.verdictText ?? "", /上年基数为 0/);

const tableVsText = buildStructuredIssueBreakdown(
  mapOne({
    id: "tvt-1",
    rule_id: "V33-222",
    title: "机关事业单位基本养老保险缴费支出表文金额不一致",
    message: "原文38.63万元折合38.63万元，表内70.77万元，相差32.14万元。",
    location: {
      page: 20,
      table_refs: [
        { role: "final_disclosure_amount:0", table: "FIN_05_general_public_expenditure", current_value: "70.77", physical_page: 13 },
        { role: "原文决算金额声明", physical_page: 20, quote: "支出决算 38.63 万元" },
      ],
    },
  }),
);
assert.equal(tableVsText?.kind, "table_vs_text");
assert.equal(tableVsText?.rows[0].page, 20);
assert.equal(tableVsText?.rows[1].page, 13);
assert.equal(tableVsText?.footer?.verdictText, "相差 32.14万元");

const narrativeDual = buildStructuredIssueBreakdown(
  mapOne({
    id: "narr-1",
    rule_id: "V33-251",
    title: "支出决算具体情况的分项合计与总额不一致",
    message: "支出决算具体情况逐项列示的年初预算合计1654.663864万元（纳入12项），与该部分所列年初预算总额1646.00万元不一致，相差8.663864万元；其中1项原文以元列示，已按原文单位折算为万元；分项合计超出总额。\n支出决算具体情况逐项列示的支出决算合计1598.99万元（纳入12项），与该部分所列支出决算总额1641.81万元不一致，相差42.82万元；可能漏列科目。",
    location: { page: 19 },
  }),
);
assert.equal(narrativeDual?.kind, "narrative_sum");
assert.equal(narrativeDual?.rows[0].value, "1,654.663864");
assert.equal(narrativeDual?.rows[0].rightValue, "1,598.99");
assert.equal(narrativeDual?.footer?.verdictText, "相差 8.663864");
assert.equal(narrativeDual?.footer?.rightVerdictText, "相差 42.82");

const subjName = buildStructuredIssueBreakdown(
  mapOne({
    id: "subj-name-1",
    rule_id: "V33-227",
    title: "说明5功能分类类款项名称与T5不一致",
    message: "说明5类级科目名称与T5不一致（208）：表格“社会保障和就业支出”，说明“抚恤”",
    expected_name: "社会保障和就业支出",
    actual_name: "抚恤",
    code_level: "类级",
    location: {
      page: 21,
      table_refs: [
        { role: "功能分类说明原文", physical_page: 21, quote: "12.抚恤" },
        { role: "原表科目名称", physical_page: 13, quote: "社会保障和就业支出" },
      ],
    },
  }),
);
assert.equal(subjName?.kind, "subject_name");
assert.equal(subjName?.rows[0].value, "抚恤");
assert.equal(subjName?.rows[1].value, "社会保障和就业支出");

const decimalSamples = buildStructuredIssueBreakdown(
  mapOne({
    id: "cmm-10-dec",
    rule_id: "CMM-010",
    title: "金额或百分比小数位不统一：全文共 23 处未保留两位小数",
    message: "金额与百分比均应统一保留两位小数。",
    location: {
      page: 18,
      table_refs: [
        { role: "occurrence", physical_page: 18, quote: "2023年度收入支出总计1,641.81万元。增加 230 万元，增长 14.01%。" },
        { role: "occurrence", physical_page: 19, quote: "决算为 0.5 万元。" },
      ],
    },
  }),
);
assert.equal(decimalSamples?.kind, "text_norm");
assert.deepEqual(
  decimalSamples?.rows.map((r) => [r.label, r.value]),
  [
    ["230 万元", "230.00 万元"],
    ["0.5 万元", "0.50 万元"],
  ],
);

assert.match(
  humanizeSuggestion(mapOne({ ...hierWithChildren, suggestion: "请按 V33-005 规则复核原表与说明文字（第9页），必要时修订披露口径。" })),
  /跨页/,
);
assert.equal(
  humanizeSuggestion(mapOne({ ...hierWithChildren, suggestion: "自定义人工复核建议" })),
  "自定义人工复核建议",
);

// 10. 系统性清理：剥离旧报告中文序号并去重、#6 无 ·total 残留且关联 #8、CMM-011/折行 CMM-007/未细化到项/三公数量/完成率均有对账表。
assert.equal(
  detailSummary("科目 208 层级校验失败（项目支出）", "九、层级校验失败(208/project_actual): 父级金额(0.00) != 子级之和(169.97)，差额169.97万元。"),
  "本级金额(0.00) ≠ 下属子科目之和(169.97)，差额169.97万元",
);
const v117Problem = mapOne({
  id: "v33-117-pub",
  rule_id: "V33-117",
  source: "rule",
  severity: "error",
  title: "公用经费合计",
  message: "十六、公用经费合计：表内合计200.31万元，分项之和198.78万元，差额1.53万元。",
  location: {
    page: 14,
    table_code: "FIN_06_basic_expenditure",
    table_refs: [
      {
        role: "parent",
        relation_id: "economic:summary:公用经费合计",
        operand_id: "economic:summary:公用经费合计:0",
        subject_code: "total",
        subject_name: "公用经费合计",
        table: "FIN_06_basic_expenditure",
        field: "total_actual",
        current_value: "200.31",
        physical_page: 14,
        bbox: [10, 10, 20, 20],
        location_level: "exact_cell",
        verification_status: "verified",
      },
      {
        role: "child",
        relation_id: "economic:summary:公用经费合计",
        operand_id: "economic:summary:公用经费合计:1",
        subject_code: "302",
        subject_name: "商品和服务支出",
        table: "FIN_06_basic_expenditure",
        field: "total_actual",
        current_value: "198.78",
        physical_page: 14,
        bbox: [10, 20, 20, 30],
        location_level: "exact_cell",
        verification_status: "verified",
      },
    ],
  },
});
assert.equal(v117Problem.title, "公用经费合计与分项之和不一致");
const [v117Group] = buildCalculationGroups(v117Problem);
assert.equal(v117Group.total.displaySubject, "公用经费合计");
assert.equal(v117Group.columnLabel, "决算数");
const v243Problem = mapOne({
  id: "v33-243-310",
  rule_id: "V33-243",
  source: "rule",
  severity: "error",
  title: "经济分类310明细归集",
  message: "十九、经济分类310明细归集：表内合计0.00万元，分项之和1.54万元，差额1.54万元。",
  location: { page: 14, table_code: "FIN_06_basic_expenditure" },
});
const v117Links = findRelatedRootCauseLinks(v117Problem, [
  { problem: v117Problem, num: 6 },
  { problem: v243Problem, num: 8 },
]);
assert.equal(v117Links.length, 1);
assert.equal(v117Links[0].problemId, "v33-243-310");
assert.equal(v117Links[0].relation, "cause");

const cmm11Missing = buildStructuredIssueBreakdown(
  mapOne({
    id: "cmm-11-1",
    rule_id: "CMM-011",
    title: "金额缺少单位“万元”",
    message: "三十四、金额缺少单位“万元”：“支出决算 38.63”，同段其余金额均以万元列示。",
    location: { page: 20 },
  }),
);
assert.equal(cmm11Missing?.rows[0].label, "“支出决算 38.63”");
assert.match(cmm11Missing?.rows[0].value ?? "", /38\.63 万元/);

const cmm11Yuan = buildStructuredIssueBreakdown(
  mapOne({
    id: "cmm-11-2",
    rule_id: "CMM-011",
    title: "金额单位疑似漏写“万”字",
    message: "三十五、金额单位疑似漏写“万”字：“38.64元”，说明正文金额应以万元为单位。",
    location: { page: 20 },
  }),
);
assert.equal(cmm11Yuan?.rows[0].label, "“38.64元”");

const wrappedYoy = buildStructuredIssueBreakdown(
  mapOne({
    id: "yoy-wrapped",
    rule_id: "CMM-007",
    title: "同比零基数/增减额与增长百分比复算不一致",
    message: "四十二、增减额与同比百分比复算不一致（公务用车购置及运行维护费）：本期 6.02 万元、增加 0.51 万元，复算基期 5.51 万元，应为增\n长9.26%，声明 8.5%，相差 0.76 个百分点。",
    location: { page: 22 },
  }),
);
assert.equal(wrappedYoy?.kind, "yoy");
assert.equal(wrappedYoy?.footer?.verdictText, "相差 0.76 个百分点");

assert.equal(
  buildStructuredIssueBreakdown(
    mapOne({
      id: "v251-item",
      rule_id: "V33-251",
      title: "支出决算具体情况未细化到项",
      message: "三十六、支出决算具体情况未细化到项：“8.卫生健康支出（类）行政事业单位医疗（款）行政单位医疗”只列至类/款级科目。",
      location: { page: 20 },
    }),
  )?.kind,
  "text_norm",
);

assert.equal(
  buildStructuredIssueBreakdown(
    mapOne({
      id: "sg-qty",
      rule_id: "V33-SG-COMPLETION",
      title: "三公经费数量要素未披露",
      message: "四十一、三公经费数量要素未披露：公务接待费决算数3.85万元，但三公经费说明未披露公务接待批次。",
      location: { page: 22 },
    }),
  )?.kind,
  "text_norm",
);

assert.equal(
  buildStructuredIssueBreakdown(
    mapOne({
      id: "comp-rate",
      rule_id: "V33-TREND-COMPLETION-RATE",
      title: "预算完成率分母为0/分母身份/复算不一致",
      message: "十八、完成率复算不一致（一般公共）：年初预算524698.94 万元、支出决算865642.68 万元，按声明分母复算应为164.98%，当前写为 164.79%，相差 0.19 个百分点。",
      location: { page: 18 },
    }),
  )?.footer?.verdictText,
  "相差 0.19 个百分点",
);

// 过滤“材料年度”封面噪音后仅保留有效正文/表格证据。
const withCoverNoise = mapOne({
  id: "yoy-cover",
  rule_id: "V33-234",
  title: "同比比例与同条金额不一致",
  message: "本年1641.81万元，增加230.00万元，推导上年1411.81万元，按上年基数应为16.29%，原文为增长14.01%。",
  location: {
    page: 18,
    table_refs: [
      { role: "本年金额及同比声明", physical_page: 18, quote: "一般公共预算财政拨款支出 1,641.81 万元" },
      { role: "材料年度", physical_page: 1, quote: "2023 年度部门决算" },
    ],
  },
});
assert.equal(selectCardEvidenceRefs(withCoverNoise).length, 1);
assert.equal(selectCardEvidenceRefs(withCoverNoise)[0].page, 18);

// 11. 全局全库兼容：预算口径切换、技术缩写清洗、半截引号恢复与新增对账面板。
const budgetJobProblem = toUiProblems({
  job_id: "job-budget-global",
  report_kind: "budget",
  doc_type: "dept_budget",
  result: {
    merged: { merge_policy_version: "fact-check-relation-v1", merged_ids: ["bud-tbl-1", "bud-v222", "bud-109"] },
    rule_findings: [
      {
        id: "bud-tbl-1",
        rule_id: "BUD-001",
        source: "rule",
        severity: "error",
        title: "缺失预算表",
        message: "九、缺失预算表: 部门财务收支预算总表 (BUD_T1)；缺章节 BUD-SEC-001",
        location: { page: 5 },
      },
      {
        id: "bud-v222",
        rule_id: "V33-222",
        source: "rule",
        severity: "error",
        title: "一般公共预算支出合计表文金额不一致",
        message: "原文 200.00 万元，表内 180.00 万元，相差 20.00 万元。",
        suggestion: "请按 V33-222 规则复核原表与说明文字（第12页），必要时修订披露口径。",
        location: { page: 12, table_code: "BUD_T5" },
      },
      {
        id: "bud-109",
        rule_id: "BUD-109",
        source: "rule",
        severity: "warn",
        title: "预算编制说明功能分类类款项名称与T5不一致",
        message: "科目（208-05）：表格“行政事业单位养老支出”，说明“行政事业单位离退休”",
        expected_name: "行政事业单位养老支出",
        actual_name: "行政事业单位离退休",
        location: { page: 10 },
      },
    ],
    ai_findings: [],
  },
} as any, { includeEvidencePreview: false });
assert.equal(budgetJobProblem[0].reportKind, "budget");
assert.equal(budgetJobProblem[0].description.includes("BUD_T1"), false);
assert.equal(budgetJobProblem[0].description.includes("BUD-SEC-001"), false);
assert.match(budgetJobProblem[0].description, /财务收支预算总表.*《预算编制说明》/);
const budV222Bd = buildStructuredIssueBreakdown(budgetJobProblem[1]);
assert.equal(budV222Bd?.summaryTitle, "说明正文与预算表数字对照");
assert.equal(budV222Bd?.rows[1].label, "预算表原格金额");
assert.equal(humanizeSuggestion(budgetJobProblem[1]).includes("决算表"), false);
assert.match(budgetJobProblem[2].title, /一般公共预算支出功能分类预算表/);
assert.equal(buildStructuredIssueBreakdown(budgetJobProblem[2])?.rows[1].label, "预算表规范名称");

// 技术代码、另有N处空白尾与半截引号标题恢复
assert.equal(
  cleanReadableTitle("三公经费决算total_actual分项合计", "", "V33-244"),
  "三公经费决算合计与分项之和",
);
assert.equal(
  cleanReadableTitle("T5↔T6基本支出不一致", "T5=30388.05, T6=30388.03", "V33-203"),
  "《一般公共预算财政拨款支出决算表》与《一般公共预算财政拨款基本支出决算表》基本支出不一致",
);
assert.equal(
  cleanReadableTitle("第8页《支出决算表》表头缺失金额单位标注，应补标“单位", "第8页《支出决算表》表头缺失金额单位标注，应补标“单位：万元”。", "V33-001"),
  "第8页《支出决算表》表头缺失金额单位标注，应补标“单位：万元”",
);
assert.equal(
  cleanReadableTitle("三公经费披露完整性：「因公出国", "三公经费披露完整性：「因公出国（境）费」在三公经费支出决算情况说明中未细化披露。", "V33-SG-COMPLETION"),
  "三公经费披露完整性：「因公出国（境）费」在三公经费支出决算情况说明中未细化披露",
);
assert.equal(
  cleanReadableTitle("基本支出", "基本支出：表3876.66 ≠ 文本3876.43", "V33-104"),
  "基本支出表文金额不一致",
);
assert.equal(
  splitBlankZeroSummary("表内合计10.00万元；另有5处原件空白格按0参与计算（详见计算明细）（依据约定U-5-verified-blank-zero-20261108）").mainText,
  "表内合计10.00万元",
);

assert.equal(
  buildStructuredIssueBreakdown(mapOne({
    id: "cmm022-dup",
    rule_id: "CMM-022",
    title: "同一张表内科目编码重复",
    message: "同一张表内科目编码重复：“30208”同时对应“取暖费”与“物业管理费”。",
    location: { page: 14 },
  }))?.footer?.verdictText,
  "同一编码 30208 对应不同业务科目",
);
assert.equal(
  buildStructuredIssueBreakdown(mapOne({
    id: "cmm004-diff",
    rule_id: "CMM-004",
    title: "同一科目在收入决算表与支出决算表金额差异较大",
    message: "三、同一科目在收入决算表与支出决算表金额差异较大（21011 行政事业单位医疗）：收入171.40万元、支出1714.40万元，相差1543.00万元。",
    location: { page: 7, table_refs: [{ role: "income", physical_page: 7 }, { role: "expense", physical_page: 10 }] },
  }))?.rows[1].page,
  10,
);
assert.equal(
  buildStructuredIssueBreakdown(mapOne({
    id: "cmm020-pct",
    rule_id: "CMM-020",
    title: "并列列示的各项占比合计为94.15%，应为100%",
    message: "并列列示的各项占比合计为94.15%，应为100%（列示不全，共2项）。",
    location: { page: 18 },
  }))?.footer?.verdictText,
  "相差 5.85 个百分点",
);
assert.equal(
  buildStructuredIssueBreakdown(mapOne({
    id: "v203-cross",
    rule_id: "V33-203",
    title: "T5↔T6基本支出不一致",
    message: "T5=30388.05, T6=30388.03",
    location: { page: 13, table_refs: [{ role: "T5基本支出", physical_page: 13 }, { role: "T6人员经费合计", physical_page: 15 }] },
  }))?.footer?.verdictText,
  "相差 0.02 万元",
);

assert.equal(
  cleanReadableTitle(
    "同比零基数/增减额与增长百分比复算不一致",
    "三十、增减额与同比百分比复算不一致（因公出国(境)费）：本期 370.23 万元、增加 12.51 万元，复算基期 357.72 万元，应为增长3.50%，声明 10%",
    "CMM-007",
  ),
  "同比零基数/增减额与增长百分比复算不一致 · 因公出国(境)费",
);

// Round 2：整行错列对照、双向根因互链、千分位全库格式化、定向建议与模板提示区分
const shiftJobProblem = toUiProblems({
  job_id: "job-col-shift",
  report_kind: "final",
  result: {
    merged: { merge_policy_version: "fact-check-relation-v1", merged_ids: ["v33-005-col", "v33-241-shift"] },
    rule_findings: [
      {
        id: "v33-005-col",
        rule_id: "V33-005",
        source: "rule",
        severity: "error",
        title: "支出决算表本年支出合计列合计不一致",
        message: "表内总计141688.48万元，各类科目合计78916.73万元，差额62771.75万元。",
        location: { page: 9, table: "支出决算表", table_code: "FIN_03_expenditure" },
      },
      {
        id: "v33-241-shift",
        rule_id: "V33-241",
        source: "rule",
        severity: "error",
        title: "《支出决算表》明细行金额整体左错一列",
        message:
          "九、《支出决算表》明细行金额整体左错一列：明细「本年支出合计」列之和 78916.73 万元 = 合计行「基本支出」列 78916.73 万元；疑似源文件漏印「本年支出合计」列或整列错位。",
        location: {
          page: 9,
          table: "支出决算表",
          table_code: "FIN_03_expenditure",
          column_shift: {
            direction: "left",
            missing_label: "本年支出合计",
            blank_label: "对附属单位补助支出",
            rows_checked: 9,
            rows_mismatched: 9,
            pairs: [
              {
                detail_role: "total_actual",
                detail_label: "本年支出合计",
                detail_sum: "78916.73",
                total_role: "basic_actual",
                total_label: "基本支出",
                total: "78916.73",
              },
              {
                detail_role: "basic_actual",
                detail_label: "基本支出",
                detail_sum: "62771.75",
                total_role: "project_actual",
                total_label: "项目支出",
                total: "62771.75",
              },
            ],
          },
        },
      },
    ],
    ai_findings: [],
  },
} as any, { includeEvidencePreview: false });

const [colTotalProb, shiftProb] = shiftJobProblem;
const shiftBd = buildStructuredIssueBreakdown(shiftProb);
assert.equal(shiftBd?.kind, "column_shift");
assert.equal(shiftBd?.rows.length, 2);
assert.equal(shiftBd?.rows[0].value, "78,916.73");
assert.equal(shiftBd?.rows[0].rightValue, "基本支出");
assert.match(shiftBd?.leadSummary ?? "", /疑似漏印「本年支出合计」列.*向左错移 1 列.*「对附属单位补助支出」列整列为空/);
assert.match(humanizeSuggestion(shiftProb), /整体向右移回对应列位/);

const colLinks = findRelatedRootCauseLinks(colTotalProb, [
  { problem: colTotalProb, num: 3 },
  { problem: shiftProb, num: 6 },
]);
assert.equal(colLinks[0]?.problemId, "v33-241-shift");
assert.equal(colLinks[0]?.relation, "cause");

const shiftLinks = findRelatedRootCauseLinks(shiftProb, [
  { problem: colTotalProb, num: 3 },
  { problem: shiftProb, num: 6 },
]);
assert.equal(shiftLinks[0]?.problemId, "v33-005-col");
assert.equal(shiftLinks[0]?.relation, "effect");

const formattedYoyBd = buildStructuredIssueBreakdown(mapOne({
  id: "yoy-comma",
  rule_id: "CMM-007",
  title: "同比零基数/增减额与增长百分比复算不一致",
  message: "增减额与同比百分比复算不一致（一般公共）：本期 14168.48 万元、增加 2771.75 万元，复算基期 11396.73 万元，应为增长24.32%，声明 10%",
  location: { page: 18 },
}));
assert.equal(formattedYoyBd?.rows[0].value, "14,168.48 万元");
assert.equal(formattedYoyBd?.rows[2].value, "11,396.73 万元");

const rawCmm10Bd = buildStructuredIssueBreakdown(mapOne({
  id: "cmm10-raw",
  rule_id: "CMM-010",
  title: "金额格式不规范",
  message: "金额格式不规范：“3933.21万元”，应添加半角逗号千分位。",
  location: { page: 20 },
}));
assert.equal(rawCmm10Bd?.rows[0].label, "“3933.21万元”");

assert.match(
  humanizeSuggestion(mapOne({
    id: "v234-tpl",
    rule_id: "V33-234",
    title: "模板提示语未清理",
    message: "条件性空表仍保留“仍保留该表格式，并在本表下方作下述说明”等编制操作提示",
    location: { page: 16 },
  })),
  /删去空表下保留的编制模板\/操作提示语/,
);
assert.match(
  humanizeSuggestion(mapOne({ id: "v242-sug", rule_id: "V33-242", title: "财政拨款合计不平", message: "不成立", location: { page: 11 } })),
  /本年支出合计 \+ 年末结转和结余/,
);
assert.match(
  humanizeSuggestion(mapOne({ id: "cmm24-sug", rule_id: "CMM-024", title: "支出构成加总不一致", message: "总分不一致", location: { page: 18 } })),
  /总额，其中：各分项/,
);

// V33-251 跨页逐项明细与页码范围（兼容历史结果无 item_head 与新版含 item_head）
const narrativeSingleCrossPage = buildStructuredIssueBreakdown(
  mapOne({
    id: "narr-cross-25-29",
    rule_id: "V33-251",
    title: "支出决算具体情况逐项列示的支出决算合计130547.41万元",
    message: "支出决算具体情况逐项列示的支出决算合计130547.41万元（纳入21项），与该部分所列支出决算总额130544.80万元不一致，相差2.61万元；分项合计超出总额。",
    location: {
      page: 25,
      table_refs: [{ page: 25, span: "支出决算为 130,544.80 万元", quote: "支出决算为 130,544.80 万元" }],
      calculation_evidence: {
        included_count: 5,
        subtotal_wan: "130547.41",
        stated_total_wan: "130544.80",
        difference_wan: "2.61",
        included: [
          { page: 25, span: "支出决算为 83.94 万元。决 算数", raw: "83.94", unit: "万元", unit_original: "万元", kind: "final", value_wan: "83.94" },
          { page: 26, span: "支出决算为 21.10 万元。决算数", item_head: "6、社会保险补贴（项）", raw: "21.10", unit: "万元", unit_original: "万元", kind: "final", value_wan: "21.10" },
          { page: 27, span: "支出决算为 313.61 万元。", raw: "313.61", unit: "万元", unit_original: "万元", kind: "final", value_wan: "313.61" },
          { page: 28, span: "支出决算为 61,933.39 万元", raw: "61,933.39", unit: "万元", unit_original: "万元", kind: "final", value_wan: "61933.39" },
          { page: 29, span: "支出决算为 26,000.00", raw: "26,000.00", unit: "万元", unit_original: "万元", kind: "final", value_wan: "26000" },
        ],
      },
    },
  }),
);
assert.equal(narrativeSingleCrossPage?.kind, "narrative_sum");
assert.equal(narrativeSingleCrossPage?.rows[0].page, 25);
assert.equal(narrativeSingleCrossPage?.rows[0].pageLabel, "P25–P29");
assert.equal(narrativeSingleCrossPage?.rows[0].refKey, undefined);
assert.equal(narrativeSingleCrossPage?.rows[1].page, 25);
assert.ok(narrativeSingleCrossPage?.rows[1].refKey);
assert.equal(narrativeSingleCrossPage?.narrativeSumGroups?.length, 1);
assert.equal(narrativeSingleCrossPage?.narrativeSumGroups?.[0].pageRangeLabel, "P25–P29");
assert.equal(narrativeSingleCrossPage?.narrativeSumGroups?.[0].items[0].label, "支出决算为 83.94 万元");
assert.equal(narrativeSingleCrossPage?.narrativeSumGroups?.[0].items[1].label, "6、社会保险补贴（项）");
assert.equal(narrativeSingleCrossPage?.narrativeSumGroups?.[0].items[1].span, "支出决算为 21.10 万元");
assert.equal(narrativeSingleCrossPage?.narrativeSumGroups?.[0].items[4].page, 29);

const narrativeDualWithChecks = buildStructuredIssueBreakdown(
  mapOne({
    id: "narr-dual-checks",
    rule_id: "V33-251",
    title: "支出决算具体情况的分项合计与总额不一致",
    message:
      "支出决算具体情况逐项列示的年初预算合计100.00万元（纳入2项），与该部分所列年初预算总额120.00万元不一致，相差20.00万元；可能漏列科目。\n" +
      "支出决算具体情况逐项列示的支出决算合计90.00万元（纳入2项），与该部分所列支出决算总额110.00万元不一致，相差20.00万元；可能漏列科目。",
    location: {
      page: 19,
      detail_sum_checks: [
        {
          checklist_item: "C-11",
          calculation_evidence: {
            included_count: 2,
            included: [
              { page: 19, item_head: "1、行政运行（项）", span: "年初预算为 50.00 万元", raw: "50.00", unit: "万元", kind: "budget", value_wan: "50.00" },
              { page: 20, item_head: "2、一般行政管理事务（项）", span: "年初预算为 50.00 万元", raw: "50.00", unit: "万元", kind: "budget", value_wan: "50.00" },
            ],
          },
        },
        {
          checklist_item: "C-12",
          calculation_evidence: {
            included_count: 2,
            included: [
              { page: 19, item_head: "1、行政运行（项）", span: "支出决算为 45.00 万元", raw: "45.00", unit: "万元", kind: "final", value_wan: "45.00" },
              { page: 21, item_head: "2、一般行政管理事务（项）", span: "支出决算为 45.00 万元", raw: "45.00", unit: "万元", kind: "final", value_wan: "45.00" },
            ],
          },
        },
      ],
    },
  }),
);
assert.equal(narrativeDualWithChecks?.narrativeSumGroups?.length, 2);
assert.equal(narrativeDualWithChecks?.narrativeSumGroups?.[0].label, "年初预算");
assert.equal(narrativeDualWithChecks?.narrativeSumGroups?.[0].pageRangeLabel, "P19–P20");
assert.equal(narrativeDualWithChecks?.narrativeSumGroups?.[1].label, "支出决算");
assert.equal(narrativeDualWithChecks?.narrativeSumGroups?.[1].pageRangeLabel, "P19、21");
assert.equal(narrativeDualWithChecks?.rows[0].pageLabel, "P19–P21");

console.log("reviewReading tests passed");
