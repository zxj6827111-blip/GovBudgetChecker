import assert from "node:assert/strict";

import {
  cellLocation,
  countCorrectionTargets,
  describePending,
  describeReadingReason,
  describeSubmitError,
  resolveCellEvidenceLocation,
  toCorrectionChanges,
  upsertPending,
  validateCellValue,
  type CorrectionTable,
  type CorrectionTargets,
  type PendingCorrection,
} from "../app/components/review-workbench/correctionAdapters";

// 「读取校正」页签纯逻辑：证据位置的取用顺序、提交载荷、金额校验与失败原因。
const table: CorrectionTable = {
  fragment_uid: "t1", instance_uid: "t1", table_code: "FIN_02_income", title: "收入决算表", page: 8,
  bbox: [10, 10, 500, 700], header_row_count: 1, extraction_method: "ocr", scope: "core",
  mapping_status: "mapping_incomplete", column_mappings: [{ source_col_idx: 2, canonical_measure: "total_actual" }],
  rows: [["编码", "名称", "合计"], ["206", "科学技术支出", "6,194,400"], ["221", "", ""]],
  row_boxes: [null, null, { page: 9, bbox: [10, 40, 500, 60] }],
  unresolved_money_cells: [],
  unqualified_ocr_cells: [{ row: 1, column: 2, raw_text: "6,194,400", page: 8, bbox: [300, 20, 400, 30] }],
  arithmetic_conflicts: [], measure_options: [{ measure: "total_actual", label: "合计" }],
};

// 位置：格自身坐标 → 所在行的原页区域（续页行落在第 9 页）→ 整张表。
assert.deepEqual(cellLocation(table, 1, 2), { physical_page: 8, bbox: [300, 20, 400, 30] });
assert.deepEqual(cellLocation(table, 2, 1), { physical_page: 9, bbox: [10, 40, 500, 60] });
assert.deepEqual(cellLocation(table, 0, 0), { physical_page: 8, bbox: [10, 10, 500, 700] });
assert.equal(cellLocation({ ...table, bbox: null }, 0, 0), null);

// 单格证据位置：新框选必须优先于旧解析坐标（旧坐标可能错位/跨行偏移）。
const picked = { physical_page: 8, bbox: [280, 18, 398, 32] };
const draftLocation = { physical_page: 8, bbox: [300, 20, 400, 30] };
const own = cellLocation(table, 1, 2);
assert.deepEqual(resolveCellEvidenceLocation(picked, draftLocation, own), picked);
assert.deepEqual(resolveCellEvidenceLocation(null, draftLocation, own), draftLocation);
assert.deepEqual(resolveCellEvidenceLocation(null, null, own), own);
assert.equal(resolveCellEvidenceLocation(null, null, null), null);

const cell: PendingCorrection = {
  kind: "cell", tableUid: "t1", tableTitle: "收入决算表", row: 2, column: 1, previous: "", value: " 住房保障支出 ",
  location: { physical_page: 9, bbox: [10, 40, 500, 60] },
};
// 同一格只保留最后一次修改。
const pending = upsertPending(upsertPending([], { ...cell, value: "错" }), cell);
assert.equal(pending.length, 1);
// 同页两格同额：按 (表, 行, 列) 区分，不得因金额相同而合并。
const sameAmountA = { ...cell, row: 1, column: 2, value: "100" };
const sameAmountB = { ...cell, row: 2, column: 2, value: "100" };
const twoCells = upsertPending(upsertPending([], sameAmountA), sameAmountB);
assert.equal(twoCells.length, 2);
assert.deepEqual(toCorrectionChanges(pending), [{
  target_type: "table_instance", target_id: "t1", field: "cell_value",
  value: { row_idx: 2, col_idx: 1, raw_value: "住房保障支出" }, location: { physical_page: 9, bbox: [10, 40, 500, 60] },
}]);

assert.equal(validateCellValue("1,234.56", true), null);
assert.equal(validateCellValue("-12", true), null);
assert.match(String(validateCellValue("一千", true)), /只能填写数字/);
assert.equal(validateCellValue("住房保障支出", false), null);
assert.match(String(validateCellValue("  ", false)), /请填写/);

assert.match(describeReadingReason("rule_admission_blocked", "候选事实的完整业务身份未确认"), /补录数字无法解决/);
assert.equal(describeReadingReason("source_label_missing"), "这一行缺少科目名称");
assert.equal(describeSubmitError(409, { detail: { message: "提交基于旧分析版本，请刷新后重新校正" } }),
  "提交基于旧分析版本，请刷新后重新校正");
assert.equal(describeSubmitError(422, { detail: "manual_location bbox exceeds the physical page" }),
  "manual_location bbox exceeds the physical page");

const targets: CorrectionTargets = {
  job_id: "j", analysis_basis_token: "j:r", tables: [table], orphaned_amounts: [], history: [],
  gaps: [{ id: "a", page: 8, reason: "native_amount_not_extracted", bbox: null, affected_fragment_uids: ["t1"] },
         { id: "b", page: 3, reason: "image_region_not_structured", bbox: null, affected_fragment_uids: [] }],
};
assert.equal(countCorrectionTargets(targets), 2);

console.log("correctionAdapters.test.ts passed");

import { knownAmountColumns, needsTableIdentity, parseDraftRows, tableLocation, validateDraftRows } from "../app/components/review-workbench/correctionAdapters";

const rowsPending: PendingCorrection = {
  kind: "rows", tableUid: "t1", tableTitle: "收入决算表", mode: "append_rows",
  rows: [{ cells: { 0: "221", 1: "住房保障支出", 2: "200" } }],
  location: { physical_page: 8, bbox: [10, 10, 500, 700] },
};
assert.deepEqual(toCorrectionChanges([rowsPending]), [{
  target_type: "table_instance", target_id: "t1", field: "table_rows",
  value: { mode: "append_rows", rows: [{ cells: { 0: "221", 1: "住房保障支出", 2: "200" } }] },
  location: { physical_page: 8, bbox: [10, 10, 500, 700] },
}]);
assert.match(describePending(rowsPending), /新增 1 行/);

const identityPending: PendingCorrection = {
  kind: "identity", tableUid: "t1", tableTitle: "收入决算表", tableCode: "FIN_02_income",
  tableCodeLabel: "收入决算表", originalHeaderMissing: true,
  location: { physical_page: 8, bbox: [10, 10, 500, 700] },
};
assert.deepEqual(toCorrectionChanges([identityPending]), [{
  target_type: "table_instance", target_id: "t1", field: "table_identity",
  value: { table_code: "FIN_02_income", original_header_missing: true },
  location: { physical_page: 8, bbox: [10, 10, 500, 700] },
}]);
assert.match(describePending(identityPending), /原件缺表头/);

assert.equal(needsTableIdentity({ ...table, table_code: "UNKNOWN" }), true);
// 解析器真实产出带页码后缀，界面必须同样给出表种确认入口。
assert.equal(needsTableIdentity({ ...table, table_code: "UNKNOWN_P1_T0" }), true);
assert.equal(needsTableIdentity({ ...table, table_code: "UNKNOWN_P25_T0" }), true);
assert.equal(needsTableIdentity({ ...table, table_code: "FIN_02_income" }), false);
assert.equal(needsTableIdentity(table), false);
assert.deepEqual(tableLocation(table), { physical_page: 8, bbox: [10, 10, 500, 700] });
assert.deepEqual(Array.from(knownAmountColumns(table)).sort((a, b) => a - b), [2]);

const draft = parseDraftRows("221 | 住房保障支出 | 200\n\n206\t科学技术支出\t300", 3);
assert.equal(draft.error, null);
assert.deepEqual(draft.rows, [
  { cells: { 0: "221", 1: "住房保障支出", 2: "200" } },
  { cells: { 0: "206", 1: "科学技术支出", 2: "300" } },
]);
assert.match(String(parseDraftRows("1|2|3|4", 3).error), /最多 3 列/);
assert.match(String(parseDraftRows("  ", 3).error), /至少一行/);
assert.match(String(validateDraftRows([{ cells: { 1: "住房保障支出", 2: "两百" } }], new Set([2]), new Set([2]))), /只能填写数字/);

const withStatements: CorrectionTargets = {
  ...targets,
  text_statements: [
    {
      target_id: "txt-1",
      page: 26,
      subject: { code: "2011350", name: "事业运行" },
      span: "支出决算为 5,465.41",
      amount_raw: "5,465.41",
      unit_current: "万元",
      effective_value: "5455.41",
      effective_source: "manual_correction",
      effective_correction_id: "cor-2",
    },
  ],
};
assert.equal(withStatements.text_statements?.length, 1);
assert.equal(withStatements.text_statements?.[0].effective_value, "5455.41");

console.log("correctionAdapters rows/identity test passed");
