/**
 * 问题解释区的纯数据整理：计算明细、金额对照、摘要去重、证据角色名。
 *
 * 计算明细只来自问题自带的证据引用（table_refs 里 role=parent/child 且带
 * current_value 的勾稽操作数），不从标题文字里抠数字、不补造明细：规则没有
 * 输出逐项操作数时，界面明确说明“本条未提供逐项明细”。
 */
import type { ExpenditureContext, Problem, ProblemEvidenceRef } from "../../../lib/mock";
import { dedupeEvidenceRefsForDisplay } from "./reviewWorkbenchAdapters";

export interface CalculationRow {
  key: string;
  label: string;
  page: number;
  valueText: string;
  located: boolean;
  blankAsZero?: boolean;
  subjectCode?: string;
  subjectName?: string;
  measureCode?: string;
  measureName?: string;
  displaySubject?: string;
}

export interface CalculationGroup {
  relationId: string;
  direction: "vertical" | "horizontal";
  tableName?: string;
  columnLabel?: string;
  distinctPages: number[];
  firstPage?: number;
  total: CalculationRow;
  items: CalculationRow[];
  /** 明细合计；任一金额无法解析时为 null，不给出半截加总。 */
  itemsSum: string | null;
  /** 表内合计 − 明细合计。 */
  difference: string | null;
  verdictStatus: "mismatch" | "rounding_hint" | "ok" | "unknown";
  verdictText: string;
  roundingSummary: string | null;
}

export interface AmountComparison {
  labels: [string, string, string];
  values: [string, string, string];
}

const AMOUNT_RE = /^-?\d+(?:\.\d+)?$/;
const SCALE = 10000;

function parseAmount(text: string): { scaled: number; decimals: number } | null {
  const normalized = text.replace(/[,，\s]/g, "").replace(/万元$/, "");
  if (!AMOUNT_RE.test(normalized)) return null;
  const decimals = normalized.includes(".") ? normalized.split(".")[1].length : 0;
  if (decimals > 4) return null;
  return { scaled: Math.round(Number(normalized) * SCALE), decimals };
}

function formatScaled(value: number, decimals: number): string {
  return (value / SCALE).toFixed(decimals);
}

const EVIDENCE_ROLE_LABELS: Record<string, string> = {
  parent: "合计项",
  child: "明细项",
  // CMM-007 同比复算两条相互印证的原文角色，用业务语言替代代码缩写。
  "增减句": "同比增减说明（增减额与百分比）",
  "本期披露": "本期金额说明（用于推算上年基期）",
  // 跨处/占比/表文对照类规则引用角色。
  "披露A": "第一处原文表述",
  "披露B": "第二处原文表述",
  occurrence: "原文出现位置",
  denominator: "占比分母（基准总额）",
  numerator: "占比/完成率分子",
  ratio: "占比/比例表述",
  component: "构成明细项",
  expense_component: "支出构成明细项",
  income_component: "收入构成明细项",
  expense_total: "支出合计",
  income_total: "收入合计",
  income: "收入表对应科目",
  expense: "支出表对应科目",
  duplicate_row: "重复列示的科目行",
  "total_sheet:text": "总表对应说明正文",
  target: "被核对目标指标",
  source_zero: "说明“无三公支出”表述",
  total: "合计项",
  "说明5": "正文具体情况说明",
  "T5": "一般公共预算支出表",
  "T4": "财政拨款收入支出总表",
  "表格": "表格数据",
  "情况说明": "正文情况说明",
  "占比声明": "占比表述",
  "完成率声明": "预算完成率表述",
  "材料年度": "封面/材料年度",
  "同一行列间对照": "同表对照单元格",
};

const FINAL_SHORT_TABLE_NAMES: Record<string, string> = {
  "1": "收入支出决算总表",
  "2": "收入决算表",
  "3": "支出决算表",
  "4": "财政拨款收入支出决算总表",
  "5": "一般公共预算财政拨款支出决算表",
  "6": "一般公共预算财政拨款基本支出决算表",
  "7": "财政拨款“三公”经费支出决算表",
  "8": "政府性基金预算财政拨款收入支出决算表",
  "9": "国有资本经营预算财政拨款收入支出决算表",
};

const BUDGET_SHORT_TABLE_NAMES: Record<string, string> = {
  "1": "财务收支预算总表",
  "2": "收入预算总表",
  "3": "支出预算总表",
  "4": "财政拨款收支预算总表",
  "5": "一般公共预算支出功能分类预算表",
  "6": "政府性基金预算支出功能分类预算表",
  "7": "国有资本经营预算支出功能分类预算表",
  "8": "一般公共预算基本支出部门预算经济分类预算表",
  "9": "“三公”经费和机关运行经费预算表",
};

const TECHNICAL_TABLE_LABELS: Record<string, string> = {
  FIN_01_income_expenditure_total: "收入支出决算总表",
  FIN_02_income: "收入决算表",
  FIN_03_expenditure: "支出决算表",
  FIN_04_fiscal_grant_total: "财政拨款收入支出决算总表",
  FIN_05_general_public_expenditure: "一般公共预算财政拨款支出决算表",
  FIN_06_basic_expenditure: "一般公共预算财政拨款基本支出决算表",
  FIN_07_three_public: "财政拨款“三公”经费支出决算表",
  FIN_08_gov_fund: "政府性基金预算财政拨款收入支出决算表",
  FIN_09_state_capital: "国有资本经营预算财政拨款收入支出决算表",
  BUD_T1: "财务收支预算总表",
  BUD_T2: "收入预算总表",
  BUD_T3: "支出预算总表",
  BUD_T4: "财政拨款收支预算总表",
  BUD_T5: "一般公共预算支出功能分类预算表",
  BUD_T6: "政府性基金预算支出功能分类预算表",
  BUD_T7: "国有资本经营预算支出功能分类预算表",
  BUD_T8: "一般公共预算基本支出部门预算经济分类预算表",
  BUD_T9: "“三公”经费和机关运行经费预算表",
  BUD_01_income_expenditure_total: "财务收支预算总表",
  BUD_02_income: "收入预算总表",
  BUD_03_expenditure: "支出预算总表",
  BUD_04_fiscal_grant_total: "财政拨款收支预算总表",
  BUD_05_general_public_expenditure: "一般公共预算支出功能分类预算表",
  BUD_06_gov_fund: "政府性基金预算支出功能分类预算表",
  BUD_07_state_capital: "国有资本经营预算支出功能分类预算表",
  BUD_08_basic_expenditure: "一般公共预算基本支出部门预算经济分类预算表",
  BUD_09_three_public: "“三公”经费和机关运行经费预算表",
};

const BUDGET_SECTION_LABELS: Record<string, string> = {
  "BUD-SEC-001": "《预算编制说明》",
  "BUD-SEC-002": "《其他相关情况说明》",
  "BUD-SEC-003": "《“三公”经费预算情况说明》",
  "BUD-SEC-004": "《机关运行经费预算说明》",
};

const TECHNICAL_MEASURE_LABELS: Record<string, string> = {
  total_actual: "决算金额",
  basic_actual: "基本支出",
  project_actual: "项目支出",
  income_actual: "收入决算",
  expenditure_actual: "支出决算",
  economic_actual: "经济分类决算",
  total_budget: "预算金额",
  budget_amount: "预算金额",
  basic_budget: "基本支出预算",
  project_budget: "项目支出预算",
  income_budget: "收入预算",
  expenditure_budget: "支出预算",
  fiscal_allocation: "财政拨款收入",
  superior_subsidy_income: "上级补助收入",
  business_income: "事业收入",
  operational_income: "经营收入",
  subsidiary_income: "附属单位上缴收入",
  other_income: "其他收入",
  general_public_budget: "一般公共预算",
  government_fund_budget: "政府性基金预算",
  state_capital_budget: "国有资本经营预算",
  to_superior_actual: "上缴上级支出",
  operational_actual: "经营支出",
  subsidiary_actual: "对附属单位补助支出",
  overseas: "因公出国（境）费",
  vehicle_purchase_operation: "公务用车购置及运行费",
  vehicle_subtotal: "公务用车购置及运行费",
  vehicle_purchase: "公务用车购置费",
  vehicle_operation: "公务用车运行费",
  reception: "公务接待费",
};

export function isBudgetProblem(problem: Pick<Problem, "reportKind" | "ruleId" | "tableCode">): boolean {
  if (problem.reportKind === "budget") return true;
  const rule = String(problem.ruleId ?? "").trim().toUpperCase();
  const tbl = String(problem.tableCode ?? "").trim().toUpperCase();
  return rule.startsWith("BUD-") || rule.startsWith("BUD_") || tbl.startsWith("BUD_");
}

export function evidenceRoleLabel(role: string): string {
  const mapped = EVIDENCE_ROLE_LABELS[role];
  if (mapped) return mapped;
  if (TECHNICAL_MEASURE_LABELS[role]) return TECHNICAL_MEASURE_LABELS[role];
  if (TECHNICAL_TABLE_LABELS[role]) return TECHNICAL_TABLE_LABELS[role];
  if (/^final_disclosure_amount(?::\d+)?$/i.test(role)) return "原表决算金额";
  if (/^budget_disclosure_amount(?::\d+)?$/i.test(role)) return "原表预算金额";
  if (/^narrative_amount(?::\d+)?$/i.test(role)) return "正文金额说明";
  if (/^final_expenditure_share(?::\d+)?$/i.test(role)) return "正文支出占比";
  if (/^grant:text:total(?::\d+)?$/i.test(role)) return "财政拨款总计正文";
  if (/^V33-227:leaf_class:/i.test(role)) return "科目名称核对位置";
  const sanGongDetail = /^three_public:detail:([a-z_]+)(?::\d+)?$/i.exec(role);
  if (sanGongDetail) return `${TECHNICAL_MEASURE_LABELS[sanGongDetail[1]] ?? sanGongDetail[1]}明细`;
  const sanGongText = /^three_public:text:([^:]+)(?::\d+)?$/i.exec(role);
  if (sanGongText) return `三公经费${sanGongText[1]}说明`;
  const incText = /^income:text:([a-z_]+)(?::\d+)?$/i.exec(role);
  if (incText) return `${TECHNICAL_MEASURE_LABELS[incText[1]] ?? incText[1]}正文`;
  const shortTbl = /^T([1-9])(.*)$/.exec(role);
  if (shortTbl) {
    const tblName = FINAL_SHORT_TABLE_NAMES[shortTbl[1]] ?? `表${shortTbl[1]}`;
    const rest = shortTbl[2]?.trim();
    return rest ? `${tblName} · ${rest}` : tblName;
  }
  // 规则按序号命名的“原文位置1/2”对审核员没有区分意义。
  if (/^原文位置\d*$/.test(role)) return "原文";
  return role;
}

/** 将历史/规则输出中的表码、指标代码、内部编号与叠字清洗为业务可读中文。 */
export function humanizeTechnicalText(text: string, isBudget = false): string {
  if (!text) return "";
  const shortTblMap = isBudget ? BUDGET_SHORT_TABLE_NAMES : FINAL_SHORT_TABLE_NAMES;
  const tblRef = (num: string) => (shortTblMap[num] ? `《${shortTblMap[num]}》` : `表${num}`);
  let out = text;
  for (const [code, label] of Object.entries(TECHNICAL_TABLE_LABELS)) {
    out = out.split(code).join(label);
  }
  for (const [code, label] of Object.entries(BUDGET_SECTION_LABELS)) {
    out = out.split(code).join(label);
  }
  out = out
    .replace(/UNKNOWN_P(\d+)_FOOTER\b/gi, "第 $1 页跨页续表")
    .replace(/UNKNOWN_P(\d+)_[A-Za-z0-9_]+/gi, "第 $1 页未识别表格")
    .replace(/三公经费(决算|年初预算|预算)total_actual分项合计/g, "三公经费$1合计与分项之和")
    .replace(/三公经费(决算|年初预算|预算)vehicle_purchase_operation分项合计/g, "三公经费$1公务用车购置及运行维护费分项合计")
    .replace(/科目None\s*/g, "")
    .replace(/(?<=表|总表)\s*[（(](?:BUD_)?T([1-9])[)）]/g, "")
    .replace(/(@?@P(\d+))/g, "（第$2页）")
    .replace(/\(@P(\d+)\)/g, "（第$1页）")
    .replace(/[；;]?\s*依据[：:]\s*确认单[0-9a-fA-F]+[^\n]*/g, "")
    .replace(/说明(\d+)\s*↔\s*T([1-9])/g, (_, sec: string, tbl: string) => `说明${sec}与${tblRef(tbl)}`)
    .replace(/\bT([1-9])\s*↔\s*T([1-9])/g, (_, t1: string, t2: string) => `${tblRef(t1)}与${tblRef(t2)}`)
    .replace(/\bT([1-9])\(([^)]+)\)/g, "《$2》")
    .replace(/请以\s*T([1-9])\s*([^\s，,；;（(]+?)\s*为准/g, "请以《$2》为准")
    .replace(/与T([1-9])不一致/g, (_, tbl: string) => `与${tblRef(tbl)}不一致`)
    .replace(/(?<![A-Za-z0-9_-])T([1-9])=/g, (_, tbl: string) => `${tblRef(tbl)}=`)
    .replace(/(?<![A-Za-z0-9_-])T([1-9])(?=[\u4e00-\u9fff]|$)/g, (_, tbl: string) => tblRef(tbl))
    .replace(/层级校验失败\(([0-9A-Za-z_]+)\/([a-z_]+)\)/g, (_, subj: string, ind: string) => {
      const subjLabel = subj === "total" ? "合计行" : `科目 ${subj}`;
      const indLabel = TECHNICAL_MEASURE_LABELS[ind] ?? ind;
      return `${subjLabel} 层级校验失败（${indLabel}）`;
    })
    .replace(/层级校验失败\(([0-9A-Za-z_]+)\)/g, (_, subj: string) =>
      subj === "total" ? "合计行 层级校验失败" : `科目 ${subj} 层级校验失败`,
    )
    .replace(/合计行列校验失败\(([a-z_]+)\)/g, (_, ind: string) => {
      const indLabel = TECHNICAL_MEASURE_LABELS[ind] ?? ind;
      return `合计行列校验失败（${indLabel}）`;
    })
    .replace(/科目total\/([a-z_]+)/g, (_, ind: string) => `合计行（${TECHNICAL_MEASURE_LABELS[ind] ?? ind}）`)
    .replace(/科目total\b/g, "合计行")
    .replace(/\/(total_actual|basic_actual|project_actual|income_actual|expenditure_actual|economic_actual|fiscal_allocation|superior_subsidy_income|business_income|operational_income|subsidiary_income|other_income|to_superior_actual|operational_actual|subsidiary_actual|overseas|vehicle_purchase_operation|vehicle_purchase|vehicle_operation|reception|general_public_budget|government_fund_budget|state_capital_budget|total_budget|budget_amount|basic_budget|project_budget)\b/g, (_, ind: string) => `/${TECHNICAL_MEASURE_LABELS[ind] ?? ind}`)
    .replace(/(?<![A-Za-z0-9_-])(total_actual|basic_actual|project_actual|income_actual|expenditure_actual|economic_actual|fiscal_allocation|superior_subsidy_income|business_income|operational_income|subsidiary_income|other_income|to_superior_actual|operational_actual|subsidiary_actual|overseas|vehicle_purchase_operation|vehicle_purchase|vehicle_operation|reception|general_public_budget|government_fund_budget|state_capital_budget|total_budget|budget_amount|basic_budget|project_budget)(?![A-Za-z0-9_-])/g, (_, ind: string) => TECHNICAL_MEASURE_LABELS[ind] ?? ind)
    .replace(/合计合计(?=\d)/g, "合计")
    .replace(/父级金额/g, "本级金额")
    .replace(/子级之和/g, "下属子科目之和")
    .replace(/\s*!=\s*/g, " ≠ ")
    .replace(/([\d,.]+)\s*万元折合\s*\1\s*万元/g, "$1万元")
    .replace(/（字段([a-z_]+)）/g, (_, ind: string) => `（${TECHNICAL_MEASURE_LABELS[ind] ?? ind}）`)
    .replace(/字段([a-z_]+)/g, (_, ind: string) => `字段${TECHNICAL_MEASURE_LABELS[ind] ?? ind}`);
  return out;
}

/** 将“请按 XXX 规则复核原表与说明文字”及泛化兜底套话升级为可直接执行的业务核对指引。 */
export function humanizeSuggestion(problem: Problem): string {
  const budgetMode = isBudgetProblem(problem);
  const tableKindWord = budgetMode ? "预算表" : "决算表";
  const detailSecName = budgetMode ? "预算编制说明" : "支出决算具体情况";
  const cleanedRaw = humanizeTechnicalText(String(problem.suggestion ?? "").trim(), budgetMode);
  const isGenericBoilerplate =
    !cleanedRaw
    || /^请按\s+[A-Za-z0-9_-]+\s+规则复核/.test(cleanedRaw)
    || /^请结合表格与说明原文复核后修正[。.]?$/.test(cleanedRaw)
    || /^请复核原表与说明文字/.test(cleanedRaw);
  if (!isGenericBoilerplate) {
    return cleanedRaw;
  }
  const titleAndDesc = `${problem.title} ${problem.description}`;
  if (isColumnShiftIssue(problem)) {
    const dirZh = problem.columnShift?.direction === "right" || /右错一列/.test(titleAndDesc) ? "右" : "左";
    const fixDir = dirZh === "左" ? "右" : "左";
    const missingMatch = /漏印[「“]([^」”]+)[」”]列/.exec(titleAndDesc);
    const missingLabel = problem.columnShift?.missingLabel || missingMatch?.[1] || "首列合计";
    const tableLabel = inferProblemTableLabel(problem) || tableKindWord;
    return `请回源文件核对《${tableLabel}》明细行是否漏印「${missingLabel}」列导致右侧各列整体向${dirZh}错移 1 列；将明细行各列数据整体向${fixDir}移回对应列位并补齐空缺列后重新导出 PDF。`;
  }
  if (problem.ruleId === "BUD-001") {
    if (/缺失预算表/.test(titleAndDesc)) {
      return "请核查第二部分预算表是否漏附该表；若本年度确无该类资金安排，也须保留空表格式并在表下注明空表原因。";
    }
    return "请对照预算公开结构要求补齐缺失说明章节（包含预算编制说明、三公经费预算说明、机关运行经费预算说明等）。";
  }
  if (problem.ruleId === "BUD-002") {
    return "请排查正文或表下说明中的省略号“……”或占位符号，补全实际单位名称、金额与原因表述后再公开。";
  }
  if (problem.ruleId === "BUD-109") {
    return "请以《一般公共预算支出功能分类预算表》中的法定科目编码与名称为准，逐项统一预算编制说明中的类、款、项名称。";
  }
  if (problem.expenditureContext || /列合计不一致|合计行列校验失败/.test(titleAndDesc)) {
    return "请按表中各“类”科目（注意是否跨页续表）逐行复算，核对“表内总计”是否漏加或错加跨页子科目（可参考上方关联根因线索）。";
  }
  if (problem.ruleId === "V33-005" || /层级校验失败|纵向汇总不平/.test(titleAndDesc)) {
    return "请检查本级科目与全部下级子科目（注意跨页续表子科目），确认是否漏计或错归级导致“原表本级金额 ≠ 下级明细合计”。";
  }
  if (problem.ruleId === "V33-233" || /横向合计|多行勾稽不平|行内合计/.test(titleAndDesc)) {
    return `请逐行核对表格左侧“${budgetMode ? "预算合计" : "决算金额（合计列）"}”与右侧分项之和是否一致（空白格按 0 计），修正错行或漏填数据。`;
  }
  if (problem.ruleId === "V33-243" || problem.ruleId === "V33-117" || problem.ruleId === "V33-119" || /经济分类|公用经费合计|人员经费合计/.test(titleAndDesc)) {
    if (problem.ruleId === "V33-119") {
      return `请核对${tableKindWord}该行各资金来源分项是否相加等于本行合计数（空白格按 0 计），排查漏列或错行。`;
    }
    return "请核对经济分类各“款”级明细之和是否等于所属“类”级或人员/公用经费合计数，排查漏列或串行。";
  }
  if (problem.ruleId === "V33-244" || problem.ruleId === "CMM-001") {
    return `请对照“三公”经费${tableKindWord}与对应情况说明，逐项复核总计与因公出国（境）费、公务用车购置及运行费、公务接待费三项之和是否一致。`;
  }
  if (problem.ruleId === "V33-234") {
    if (/模板提示|编制操作提示|条件性空表/.test(titleAndDesc)) {
      return "请删去空表下保留的编制模板/操作提示语（如“仍保留该表格式，并在本表下方作下述说明”），仅保留本年度无该项收支的事实说明。";
    }
    if (/政府采购/.test(titleAndDesc)) {
      return "请核对政府采购预算/支出说明中的总额与货物、工程、服务三项分项金额（无发生额的分项须明示 0.00 万元或“无XX采购”）。";
    }
    if (/完成率/.test(titleAndDesc)) {
      return "请按公式（完成率 = 支出决算 ÷ 年初预算 × 100%）重算并统一正文完成率数值或分母口径。";
    }
  }
  if (problem.ruleId === "V33-234" || problem.ruleId === "CMM-007" || /同比|增长率/.test(titleAndDesc)) {
    return "请按公式（增长率 = 增减额 ÷ 上年基数 × 100%）与底稿核对；若上年基数为 0 则不应写“增长 100%”，请据此修订同比表述。";
  }
  if (problem.ruleId === "V33-222") {
    return `请以${tableKindWord}原格实际数字为准，核对并修订正文“${detailSecName}”中的对应金额（容差 0.01 万元）。`;
  }
  if (["V33-102", "V33-103", "V33-104", "V33-106", "V33-107", "V33-220", "V33-221", "V33-223", "V33-226", "V33-248", "CMM-020", "V33-249", "V33-110"].includes(problem.ruleId)) {
    return `请以${tableKindWord}实际数据重算总额、分项或比例，并同步修订正文情况说明中的对应文字。`;
  }
  if (problem.ruleId === "CMM-024") {
    return "请逐项加总正文“总额，其中：各分项”所列数字，排查是否漏列分项、误把部分分项写成全部或抄录有误，使分项之和等于所写总额。";
  }
  if (problem.ruleId === "V33-242") {
    return `请核对《${budgetMode ? "财政拨款收支预算总表" : "财政拨款收入支出决算总表"}》各资金栏纵向总计，确认是否等于“本年支出合计 + 年末结转和结余”（注意跨页续表及空表行）。`;
  }
  if (problem.ruleId === "V33-101" || problem.ruleId === "V33-115" || problem.ruleId === "V33-214") {
    return `请核对《${budgetMode ? "财务收支预算总表" : "收入支出决算总表"}》平衡公式：收入总计须等于支出总计，且支出总计等于“本年支出合计 + 结余分配 + 年末结转和结余”。`;
  }
  if (problem.ruleId === "V33-240" || problem.ruleId === "V33-241") {
    if (/横向/.test(titleAndDesc)) {
      return `请逐行核对${tableKindWord}左侧合计列与右侧分项之和（空白格按 0 计），修正错行或漏填；若同表伴随多列合计不平，优先检查明细行是否整行错列。`;
    }
    return `请核对${tableKindWord}该科目本级与下级明细汇总（注意跨页续表），排查漏加、错归级或整行错列导致层级不平。`;
  }
  if (problem.ruleId === "V33-227") {
    return `请对照《${budgetMode ? "一般公共预算支出功能分类预算表" : "一般公共预算财政拨款支出决算表"}》中的法定科目编码与名称，统一正文中的类、款、项名称。`;
  }
  if (problem.ruleId === "V33-251") {
    if (/语序/.test(titleAndDesc)) return "请修正语序，将“为”字移到金额之前（如“支出决算为 38.63 万元”）。";
    if (/未细化|合并列示/.test(titleAndDesc)) return "请按规范将该项说明补充完整或拆分为独立“项”级科目名称及对应金额。";
    if (/未按标准模板/.test(titleAndDesc)) return "请补充该节开头的年初预算、支出决算总额、预算完成率及增减变动原因等标准说明要素。";
    if (/格式异常/.test(titleAndDesc)) return "请核对原稿并修正异常数字格式（如重复小数点），再重新核算本节合计。";
    return "请逐项加总说明中列示的年初预算与支出决算金额，排查漏列科目或把“元”误作“万元”填报，使逐项之和等于本节总额。";
  }
  if (problem.ruleId === "V33-235" || problem.ruleId === "V33-NARRATIVE-INDICATOR-REPEAT") {
    return "请核对原始财务底稿，确认该指标在本年口径下的唯一准确数值后，统一文中两处不一致的数字。";
  }
  if (["V33-200", "V33-201", "V33-202", "V33-203", "V33-122", "V33-CROSS-SAN-GONG-ECON"].includes(problem.ruleId)) {
    return `请对照上述两张关联${tableKindWord}的同一口径合计数，排查其中一张表是否漏计跨页子科目、整行错列或空表口径不一致。`;
  }
  if (["V33-252", "V33-TXT-FUND-DETAIL"].includes(problem.ruleId)) {
    return `请逐格核对正文与对应${tableKindWord}中的资金明细口径，排查漏计、重复计数或跨页行数遗漏。`;
  }
  if (problem.ruleId === "V33-108" || problem.ruleId === "V33-224" || problem.ruleId === "V33-245") {
    return `请对照“三公”经费${tableKindWord}与“三公”经费情况说明，核实年初预算/决算口径、占比分母与同比“增减/持平”表述，清理模板残留语句。`;
  }
  if (problem.ruleId === "CMM-022") {
    return "请对照政府收支分类科目编码，排查经济分类编码类别写错（如将 301/302/303 错写成 310/320）或同表重复编码，修正表内编码后再行勾稽。";
  }
  if (problem.ruleId === "CMM-004") {
    return "请对比同一科目在收入表与支出表的金额差额，确认是否由上年结转结余或跨年资金支出引起，属实则无需改表，否则修正对应表金额。";
  }
  if (problem.ruleId === "CMM-010") {
    if (/千分位/.test(titleAndDesc)) return "请按标准格式在千位添加半角英文逗号分隔（如“1,184.35 万元”），避免中文全角逗号或双小数点。";
    return "请统一将正文中的金额与百分比保留两位小数（如“230 万元”改为“230.00 万元”，“0.5 万元”改为“0.50 万元”）。";
  }
  if (problem.ruleId === "CMM-011") {
    return "正文金额统一以“万元”为单位，请补齐缺失单位或将误写为“元”的表述按实际量级修正。";
  }
  if (problem.ruleId === "CMM-002" || problem.ruleId === "CMM-005" || problem.ruleId === "V33-113" || problem.ruleId === "V33-114" || problem.ruleId === "CMM-023" || problem.ruleId === "V33-250") {
    if (/六角括号/.test(titleAndDesc)) return "文号年份请统一使用标准六角括号“〔〕”（如“〔2024〕”），替换方括号或尖括号。";
    if (/括号/.test(titleAndDesc)) return "请检查并补全未闭合或未配对的左右括号，避免语句断层。";
    if (/半角逗号|分号|标点/.test(titleAndDesc)) return "中文语境请统一使用全角中文标点（“，”“；”“。”），删除多余或混用的半角符号。";
    if (/重复/.test(titleAndDesc)) return "请删除相邻重复的字词或重复短语，理顺语句后再公开。";
    return "请核对正文或表下文字的用词准确性、模板完整性及标点配对，按规范表述修正。";
  }
  if (problem.ruleId === "CMM-008" || problem.ruleId === "V33-112") {
    return "请删除正文或表注中残留的模板提示语、二选一括号（如“增长（下降）”“部门（单位）”）及“XX”占位符，填写完整实情。";
  }
  if (problem.ruleId === "CMM-009" || problem.ruleId === "V33-105") {
    return "请按指出的错别字、漏字或规范用语（如“公务用车”“主要用于”“总计”）逐处修订正文表述。";
  }
  if (problem.ruleId === "CMM-012" || problem.ruleId === "V33-001") {
    return "请核对封面、目录、表头及正文中的报告年度、上一年度比较年份与表头金额单位“单位：万元”，修正年份错位或缺失单位。";
  }
  if (problem.ruleId === "CMM-013" || problem.ruleId === "CMM-014" || problem.ruleId === "CMM-021" || problem.ruleId === "V33-002") {
    return `请对照规范公开模板补全或统一目录与正文标题、“第X部分”前缀、条目序号连续性、标准表名及${tableKindWord}排列顺序，补齐缺失附表。`;
  }
  if (problem.ruleId === "CMM-015") {
    return "请删除多余空白页并重新导出连续页码的正式 PDF，确保目录页码与正文印刷页码一致。";
  }
  if (problem.ruleId === "CMM-018" || problem.ruleId === "CMM-019") {
    return "请统一封面、表注与正文中的“本部门/本单位”口径，并在封面、目录及表头使用经规范核准的单位全称。";
  }
  if (problem.ruleId === "CMM-017") {
    return "请按封面全称统一正文及页眉中的单位名称（补齐漏字或删去多字）。";
  }
  if (problem.ruleId === "V33-109" || problem.ruleId === "CMM-026") {
    return "空表须保留标准表格并在表下写明对应空表说明；若表内已有非零数据，则须删除“本表无数据/空表”说明。";
  }
  if (problem.ruleId === "V33-004") {
    return "请对照财务底稿核实该负数的业务依据（如结余/调整减少是否为真实业务发生），确认非符号录入错误。";
  }
  if (problem.ruleId === "V33-SG-COMPLETION" || problem.ruleId === "V33-246") {
    return "请逐项核对三公经费说明中的披露金额及数量要素（因公出国团组数与人数、公务用车购置数与保有量、公务接待批次与人次），缺失项按实补全。";
  }
  if (problem.ruleId === "V33-TREND-COMPLETION-RATE") {
    return "请核对完成率分子与分母口径：年初预算为 0 时不可写“完成年初预算的 X%”，请据此改写分母口径或修正百分比。";
  }
  return cleanedRaw && !/^请按/.test(cleanedRaw) ? cleanedRaw : "请核对对应原文位置、数字口径及文字规范要求并修正。";
}

function extractYoyTopicSuffix(description: string, firstQuote?: string): string {
  const quoteSrc = (firstQuote ?? "").replace(/\s+/g, " ").trim();
  if (/四[、.]\s*财政拨款收入支出/.test(quoteSrc) || /财政拨款收入支出/.test(quoteSrc)) return "财政拨款收支总计";
  if (/一[、.]\s*收入支出决算总体/.test(quoteSrc)) return "收入支出总计";
  if (/一般公共预算财政拨款/.test(quoteSrc)) return "一般公共预算财政拨款";
  const fromDesc = /复算不一致[（(]([^\n]{2,20}?)[)）](?=[：:，,\s]|$)/.exec(description)?.[1]?.trim();
  if (fromDesc && !hasUnbalancedDelimiter(fromDesc)) return fromDesc;
  const src = (firstQuote ?? description).replace(/\s+/g, " ").trim();
  if (/一般公共预算财政拨款/.test(src)) return "一般公共预算财政拨款";
  if (/财政拨款收入支出/.test(src)) return "财政拨款收支总计";
  if (/收入支出总计/.test(src)) return "收入支出总计";
  if (/机关运行经费/.test(src)) return "机关运行经费";
  if (/公务用车购置及运行/.test(src)) return "公务用车运行费";
  if (/公务接待/.test(src)) return "公务接待费";
  if (/因公出国/.test(src)) return "因公出国（境）费";
  if (/本年收入/.test(src)) return "本年收入";
  if (/本年支出/.test(src)) return "本年支出";
  return "";
}

function hasUnbalancedDelimiter(text: string): boolean {
  const pairs: Array<[string, string]> = [
    ["“", "”"],
    ["「", "」"],
    ["《", "》"],
    ["【", "】"],
    ["（", "）"],
    ["(", ")"],
  ];
  for (const [open, close] of pairs) {
    const opens = text.split(open).length - 1;
    const closes = text.split(close).length - 1;
    if (opens > closes) return true;
  }
  return /[，、：（(]$/.test(text);
}

function firstCompleteSentence(text: string): string {
  const stack: string[] = [];
  const pairs: Record<string, string> = { "“": "”", "「": "」", "《": "》", "【": "】", "（": "）", "(": ")" };
  const closers = new Set(Object.values(pairs));
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (stack.length > 0 && ch === stack[stack.length - 1]) {
      stack.pop();
      continue;
    }
    if (pairs[ch]) {
      stack.push(pairs[ch]);
      continue;
    }
    if (closers.has(ch) && stack[stack.length - 1] === ch) {
      stack.pop();
      continue;
    }
    if (stack.length === 0 && (ch === "。" || ch === "\n" || ch === "；" || ch === ";")) {
      return text.slice(0, i).trim();
    }
  }
  return text.trim();
}

function balanceTruncatedTitle(title: string, cleanDesc: string): string {
  let out = title.trim();
  if (!hasUnbalancedDelimiter(out)) return out;

  // 若正文首句刚好给出完整闭合的短句（如“括号未闭合：左括号“（”后缺少对应的右括号“）””），优先恢复。
  const descHead = firstCompleteSentence(
    cleanDesc.replace(/^[一二三四五六七八九十百零]+[、.．]\s*(?=.{4,})/, ""),
  );
  if (descHead && descHead.startsWith(out) && !hasUnbalancedDelimiter(descHead) && descHead.length <= 44) {
    return descHead;
  }

  // 若包含「因公出国 这类在说明里有完整「...」/“...”实体名，提取完整名称组成干净标题。
  const lastOpenerMatch = /(.*?)[：:，,]\s*([“「《【（(][^”」》】）)]*)$/.exec(out);
  if (lastOpenerMatch && lastOpenerMatch[1].trim().length >= 4) {
    const prefix = lastOpenerMatch[1].trim();
    const quotedInDesc = new RegExp(`[“「](${lastOpenerMatch[2].slice(1).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}[^”」]{0,24})[”」]`).exec(cleanDesc);
    if (quotedInDesc && quotedInDesc[1].length <= 24) {
      const candidate = `${prefix} · ${quotedInDesc[1]}`;
      if (!hasUnbalancedDelimiter(candidate)) return candidate;
    }
    if (!hasUnbalancedDelimiter(prefix)) {
      return prefix
        .replace(/支出决算具体情况中多个项级科目合并列示年初预算、支出决算金额，未逐项细化到项/, "支出决算具体情况多科目合并列示未逐项细化到项")
        .trim();
    }
  }

  // 最后兜底：剥除结尾未闭合的引号/括号半句，或删去未配对尾符号。
  out = out.replace(/[“「《【（(][^”」》】）)]*$/, "").replace(/[：:；;，,\s]+$/, "").trim();
  if (out && !hasUnbalancedDelimiter(out)) return out;
  return title.replace(/[“「《【（(”」》】）)]/g, "").replace(/[：:；;，,\s]+$/, "").trim();
}

/**
 * 清洗标题中的换行、截断长尾、未闭合引号、内部单号与英文代码，保持正常短标题原样不变。
 */
export function cleanReadableTitle(
  rawTitle: string,
  description: string,
  ruleId: string,
  firstQuote?: string,
  isBudget = false,
): string {
  const trimmed = String(rawTitle ?? "").trim();
  if (!trimmed) return "";
  const cleanDesc = humanizeTechnicalText(String(description ?? ""), isBudget);
  const hasUnclosedTail = hasUnbalancedDelimiter(trimmed);
  const hasArtifactNoise =
    trimmed.includes("\n")
    || hasUnclosedTail
    || /^[一二三四五六七八九十百零]+[、.．]\s*(?=.{4,})/.test(trimmed)
    || /以下原件空白格按0参与计算|依据[：:]\s*确认单|差异位置[：:]|@?@P\d+/.test(trimmed)
    || /\b(?:FIN|BUD)_\d+|BUD-T|BUD_T|BUD-SEC|total\/|_[a-z]+\b|\bT[1-9]\b/.test(trimmed)
    || (/^[^：:]{2,24}[：:]/.test(trimmed) && trimmed.length > 42);

  let clean = trimmed.replace(/^[一二三四五六七八九十百零]+[、.．]\s*(?=.{4,})/, "");
  if (hasArtifactNoise) {
    clean = clean
      .replace(/\n[\s\S]*$/, "")
      .replace(/[；;]?\s*差异位置[：:][\s\S]*$/, "")
      .replace(/[；;]?\s*以下原件空白格按0参与计算[\s\S]*$/, "")
      .replace(/[；;]?\s*依据[：:]\s*确认单[\s\S]*$/, "")
      .trim();
    clean = balanceTruncatedTitle(clean, cleanDesc);
    const colonMatch = /^([^：:]{2,24})[：:](.+)$/.exec(clean);
    if (colonMatch && (clean.length > 42 || /表内合计|分项之和|未披露|缺|不一致/.test(colonMatch[2]))) {
      const lhs = colonMatch[1].trim();
      if (!hasUnbalancedDelimiter(lhs)) clean = lhs;
    }
    clean = clean.replace(/[：:；;，,\s]+$/, "").trim();
  }
  clean = humanizeTechnicalText(clean, isBudget);
  clean = balanceTruncatedTitle(clean, cleanDesc);

  const upperRule = ruleId.trim().toUpperCase();
  if (upperRule === "V33-117" && (clean === "公用经费合计" || clean === "人员经费合计")) {
    return `${clean}与分项之和不一致`;
  }
  if (["V33-103", "V33-104", "V33-107"].includes(upperRule) && clean.length <= 10 && !/不一致|错|漏|异常|不符/.test(clean)) {
    if (/%/.test(cleanDesc)) clean = `${clean}表文占比不一致`;
    else if (cleanDesc) clean = `${clean}表文金额不一致`;
  }
  if (
    (upperRule === "V33-234" || upperRule === "CMM-007")
    && (clean === "同比比例与同条金额不一致" || clean === "同比零基数/增减额与增长百分比复算不一致")
  ) {
    const topic = extractYoyTopicSuffix(cleanDesc, firstQuote);
    if (topic && !clean.includes(topic)) {
      clean = `${clean} · ${topic}`;
    }
  }
  if (upperRule === "V33-227" && /^说明5功能分类类款项名称与.*不一致$/.test(clean)) {
    const codeMatch = /[（(](\d+(?:-\d+)*)[)）]/.exec(cleanDesc);
    if (codeMatch) {
      clean = `${clean} · 科目 ${codeMatch[1]}`;
    }
  }
  return clean || trimmed;
}

export interface BlankZeroSplitResult {
  mainText: string;
  blankNotes: string[];
  conventionId: string | null;
}

/** 逐行拆出摘要末尾刷屏的“以下/另有N处原件空白格按0参与计算”长尾，多行勾稽不平保留全部行的核心结论。 */
export function splitBlankZeroSummary(text: string): BlankZeroSplitResult {
  const normalized = humanizeTechnicalText(String(text ?? "").trim());
  const marker = /[；;]?\s*以下原件空白格按0参与计算[：:]\s*/;
  const summaryTailRe = /[；;]?\s*另有\s*\d+\s*处原件空白格按0参与计算(?:（详见计算明细）)?(?:[（(]依据约定\s*([A-Za-z0-9_-]+)[）)])?/g;
  if (!marker.test(normalized) && !/另有\s*\d+\s*处原件空白格按0参与计算|依据约定\s*[A-Za-z0-9_-]+/.test(normalized)) {
    return { mainText: normalized, blankNotes: [], conventionId: null };
  }
  const mainLines: string[] = [];
  const blankNotes: string[] = [];
  let conventionId: string | null = null;
  for (const rawLine of normalized.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const match = marker.exec(line);
    if (!match || match.index === undefined) {
      let stripped = line;
      summaryTailRe.lastIndex = 0;
      let sumMatch: RegExpExecArray | null;
      while ((sumMatch = summaryTailRe.exec(line)) !== null) {
        if (!conventionId && sumMatch[1]) conventionId = sumMatch[1];
      }
      stripped = stripped
        .replace(summaryTailRe, "")
        .replace(/[，,；;]?\s*[（(]?依据约定\s*([A-Za-z0-9_-]+)[）)]?/g, (_, cid: string) => {
          if (!conventionId && cid) conventionId = cid;
          return "";
        })
        .replace(/[；;\s]+$/, "")
        .trim();
      if (stripped) mainLines.push(stripped);
      continue;
    }
    const head = line.slice(0, match.index).replace(/[；;\s]+$/, "").trim();
    if (head) mainLines.push(head);
    const tail = line.slice(match.index + match[0].length).trim();
    const convMatch = /依据约定\s*([A-Za-z0-9_-]+)/.exec(tail);
    if (!conventionId && convMatch?.[1]) conventionId = convMatch[1];
    for (const part of tail.split(/[；;\n]+/)) {
      const cleaned = part.replace(/[，,]?\s*依据约定\s*[A-Za-z0-9_-]+/g, "").trim();
      if (cleaned && !/^以下原件空白/.test(cleaned)) {
        blankNotes.push(cleaned);
      }
    }
  }
  return { mainText: mainLines.join("\n"), blankNotes, conventionId };
}

/** 格式化每条证据自带的原文摘录，避免过长或换行断裂。 */
export function formatEvidenceRefQuote(quoteText: string | undefined, verified: boolean): string {
  const text = (quoteText ?? "").replace(/\s+/g, " ").trim();
  if (!text) return "";
  const clipped = text.length > 110 ? `${text.slice(0, 109)}…` : text;
  if (!verified || /^["“]/.test(clipped)) return clipped;
  return `“${clipped}”`;
}

export interface EvidenceRefDisplay {
  roleLabel: string;
  heading?: string;
  body: string;
}

/** 组装单条证据按钮的主文案与角色标签，多条证据时每条都带出自己的原文片段。 */
export function buildEvidenceRefDisplay(
  ref: Pick<ProblemEvidenceRef, "role" | "valueText" | "quoteText">,
  totalRefs: number,
  problemQuote: string,
  verified: boolean,
): EvidenceRefDisplay {
  const roleLabel = evidenceRoleLabel(ref.role);
  const valueBadge = ref.valueText ? `${ref.valueText} 万元` : "";
  const formattedRefQuote = formatEvidenceRefQuote(ref.quoteText, verified);
  const excerpt = formattedRefQuote || (totalRefs === 1 ? problemQuote : "");
  const isGenericRole = roleLabel === "原文" || /^定位 \d+$/.test(roleLabel);

  if (excerpt) {
    const showHeading = totalRefs > 1 || !isGenericRole;
    return {
      roleLabel,
      ...(showHeading ? { heading: [roleLabel, valueBadge].filter(Boolean).join(" · ") } : {}),
      body: excerpt,
    };
  }
  return {
    roleLabel,
    body: [roleLabel, valueBadge].filter(Boolean).join(" · ") || roleLabel,
  };
}

/** 位置文字去掉页码，再去掉同组各项都相同的部分（表名、口径），只留区分各项的名称。 */
function distinctLabels(refs: ProblemEvidenceRef[]): string[] {
  const parts = refs.map((ref) =>
    ref.locationText.split(" · ").filter((part) => !/^第 \d+ 页$/.test(part) && part !== "total"),
  );
  const shared = parts.length > 1
    ? parts[0].filter((part) => parts.every((list) => list.includes(part)))
    : [];
  return parts.map((list, index) => {
    const own = list.filter((part) => !shared.includes(part));
    return (own.length > 0 ? own : list).join(" · ") || `第 ${refs[index].page} 页`;
  });
}

export function buildCalculationGroups(problem: Problem): CalculationGroup[] {
  const byRelation = new Map<string, ProblemEvidenceRef[]>();
  for (const ref of problem.evidenceRefs ?? []) {
    if (!ref.relationId || (ref.role !== "parent" && ref.role !== "child") || !ref.valueText) continue;
    const refs = byRelation.get(ref.relationId) ?? [];
    // 同一操作数被多条引用指向时只算一次。
    if (!refs.some((item) => (item.operandId && item.operandId === ref.operandId) || item.key === ref.key)) refs.push(ref);
    byRelation.set(ref.relationId, refs);
  }
  const groups: CalculationGroup[] = [];
  const seenCalculations = new Set<string>();
  byRelation.forEach((refs, relationId) => {
    const parents = refs.filter((ref) => ref.role === "parent");
    const children = refs.filter((ref) => ref.role === "child");
    if (parents.length !== 1 || children.length === 0) return;
    const ordered = [parents[0], ...children];
    // 同一组原格被不同规则引用时只展示一遍；相同金额不能作为同一算式依据。
    if (ordered.every((ref) => ref.verificationStatus === "verified" && ref.bbox)) {
      const identity = ordered.map((ref) => JSON.stringify([
        ref.role, ref.page, ref.sourceCellId || ref.bbox, ref.locationText, ref.valueText, Boolean(ref.blankAsZero),
      ]));
      const signature = JSON.stringify([identity[0], identity.slice(1).sort()]);
      if (seenCalculations.has(signature)) return;
      seenCalculations.add(signature);
    }
    const labels = distinctLabels(ordered);
    const parentSubject = parents[0].subjectCode;
    const isHorizontal =
      relationId.includes(":horizontal:")
      || (
        children.length >= 2
        && Boolean(parentSubject)
        && ordered.every((r) => r.subjectCode === parentSubject)
        && new Set(ordered.map((r) => r.measureCode).filter(Boolean)).size > 1
      );
    const direction: "vertical" | "horizontal" = isHorizontal ? "horizontal" : "vertical";
    const toCalcRow = (ref: ProblemEvidenceRef, index: number): CalculationRow => ({
      key: ref.key,
      label: labels[index],
      page: ref.page,
      valueText: ref.valueText ?? "",
      located: Boolean(ref.bbox),
      blankAsZero: ref.blankAsZero,
      subjectCode: ref.subjectCode,
      subjectName: ref.subjectName,
      measureCode: ref.measureCode,
      measureName: ref.measureName,
      displaySubject:
        ref.subjectCode && ref.subjectCode !== "total"
          ? [ref.subjectCode, ref.subjectName].filter(Boolean).join(" ")
          : ref.subjectName && ref.subjectName !== "合计"
            ? ref.subjectName
            : ref.subjectCode === "total" || ref.subjectName === "合计"
              ? "合计行"
              : labels[index],
    });
    const totalRow = toCalcRow(ordered[0], 0);
    let itemRows = ordered.slice(1).map((ref, idx) => toCalcRow(ref, idx + 1));
    // 纵向子科目带纯数字编码且各不相同时，按科目编码自然升序（如 20805 -> 20808），避免空白格后置打乱顺序。
    if (
      direction === "vertical"
      && itemRows.length > 1
      && itemRows.every((r) => r.subjectCode && /^\d+$/.test(r.subjectCode))
      && new Set(itemRows.map((r) => r.subjectCode)).size === itemRows.length
    ) {
      itemRows = [...itemRows].sort((a, b) => a.subjectCode!.localeCompare(b.subjectCode!));
    }
    const total = parseAmount(totalRow.valueText);
    const items = itemRows.map((row) => parseAmount(row.valueText));
    let itemsSum: string | null = null;
    let difference: string | null = null;
    if (total && items.every((item) => item !== null)) {
      const parsed = items as Array<{ scaled: number; decimals: number }>;
      const decimals = Math.max(total.decimals, ...parsed.map((item) => item.decimals));
      const sum = parsed.reduce((acc, item) => acc + item.scaled, 0);
      itemsSum = formatScaled(sum, decimals);
      difference = formatScaled(total.scaled - sum, decimals);
    }
    let verdictStatus: CalculationGroup["verdictStatus"] = "unknown";
    let verdictText = "";
    if (difference !== null) {
      const diffNum = Number(difference);
      const absFmt = formatExpenditureAmount(String(Math.abs(diffNum)));
      if (Math.abs(diffNum) <= 0.0001) {
        verdictStatus = "ok";
        verdictText = "相符";
      } else if (Math.abs(diffNum) <= 0.011 || problem.severity === "info") {
        verdictStatus = "rounding_hint";
        verdictText = `舍入差 ${absFmt}`;
      } else {
        verdictStatus = "mismatch";
        verdictText =
          direction === "vertical"
            ? diffNum < 0
              ? `相差 ${absFmt}（原表少计）`
              : `相差 ${absFmt}（原表多计）`
            : `相差 ${absFmt}`;
      }
    }
    const distinctPages = Array.from(
      new Set([totalRow, ...itemRows].map((r) => r.page).filter((p) => p > 0)),
    ).sort((a, b) => a - b);
    const rounding = problem.roundingCases?.find((item) => item.relationId === relationId);
    const tableName = parents[0].tableName;
    const rawColFallback = parents[0].measureName || expenditureColumnLabel(parents[0].measureCode ?? problem.columnIndicator ?? "");
    const resolvedVerticalCol = resolveTableColumnHeader(
      tableName || problem.tableCode,
      parents[0].measureCode ?? problem.columnIndicator,
      rawColFallback,
    );
    groups.push({
      relationId,
      direction,
      tableName,
      columnLabel:
        direction === "vertical"
          ? resolvedVerticalCol || "金额"
          : undefined,
      distinctPages,
      firstPage: distinctPages[0],
      total: totalRow,
      items: itemRows,
      itemsSum,
      difference,
      verdictStatus,
      verdictText,
      roundingSummary: rounding?.summary ?? null,
    });
  });
  return groups;
}

/** 金额三栏：优先用问题自带的当前值/应为/差额；否则只有一组勾稽时用表内合计/明细合计/差额。 */
export function buildAmountComparison(problem: Problem, groups: CalculationGroup[]): AmountComparison | null {
  // 跨表共同发现的两个原文金额已显示。核对底稿后才能判断该更改哪一格。
  if (problem.commonSourceDetails?.length && problem.ruleId === "V33-CROSS-SAN-GONG-ECON") return null;
  if (problem.actual || problem.expected || problem.difference) {
    return {
      labels: ["当前值", "应为", "差额"],
      values: [problem.actual || "未提供", problem.expected || "未提供", problem.difference || "未提供"],
    };
  }
  const [group] = groups;
  if (groups.length !== 1 || group.itemsSum === null || group.difference === null) return null;
  return {
    labels: ["表内合计", "明细合计", "差额"],
    values: [group.total.valueText, group.itemsSum, group.difference],
  };
}

/** 说明与标题逐字重复时不再整段重复，剥离冲突的旧中文序号并只留关键差额摘要。 */
export function detailSummary(title: string, description: string, isBudget = false): string {
  const head = title.trim().replace(/[。.]$/, "");
  const strippedTopicHead = head.replace(/\s*·\s*[^·]+$/, "").replace(/与分项之和不一致$/, "").trim();
  const rawBody = humanizeTechnicalText(description.trim(), isBudget);
  const body = rawBody.replace(/^[一二三四五六七八九十百零]+[、.．]\s*(?=.{4,})/, "").trim();
  if (!body || body.replace(/[。.]$/, "") === head) return "";
  const matchedPrefix =
    head && body.startsWith(head)
      ? head
      : strippedTopicHead && body.startsWith(strippedTopicHead)
        ? strippedTopicHead
        : "";
  if (!matchedPrefix) return body;
  return body.slice(matchedPrefix.length)
    .replace(/^[，,；;：:\s]+/, "")
    .replace(/[。.]$/, "")
    .replace(/^[（(](.*)[)）]$/, "$1")
    .trim();
}

function refBboxKey(ref: Pick<ProblemEvidenceRef, "page" | "bbox">): string | null {
  if (!ref.bbox || ref.bbox.length < 4) return null;
  return `${ref.page}|${ref.bbox.slice(0, 4).map((v) => v.toFixed(1)).join(",")}`;
}

/**
 * 左右两栏共享的“原文证据”列表筛选：
 * 1) 过滤已由“计算明细 / 支出三列逐类复算”承载的格子（calcKeys）；
 * 2) 按展示字段去重；
 * 3) 对同页同 bbox 重叠的引用（如 table_refs 与 fact_source_refs 指向同一单元格）合并为 1 条。
 */
export function selectCardEvidenceRefs(problem: Problem | null | undefined): ProblemEvidenceRef[] {
  if (!problem?.evidenceRefs?.length) return [];
  const groups = buildCalculationGroups(problem);
  const calcKeys = new Set<string>([
    ...groups.flatMap((group) => [group.total.key, ...group.items.map((item) => item.key)]),
    ...(problem.expenditureContext?.rows.flatMap((row) => row.cells.map((cell) => cell.key)) ?? []),
  ]);
  const deduped = dedupeEvidenceRefsForDisplay(problem.evidenceRefs).filter((ref) => !calcKeys.has(ref.key));
  const seenBoxes = new Set<string>();
  const result: ProblemEvidenceRef[] = [];
  for (const ref of deduped) {
    const boxKey = refBboxKey(ref);
    if (boxKey) {
      if (seenBoxes.has(boxKey)) continue;
      seenBoxes.add(boxKey);
    }
    result.push(ref);
  }
  const hasNonCoverRef = result.some((ref) => ref.role !== "材料年度");
  return hasNonCoverRef ? result.filter((ref) => ref.role !== "材料年度") : result;
}

/** 26 条以内用 A–Z，超过 26 条改用 1..N，避免 % 26 绕回重名。 */
export function formatEvidenceBadgeLabel(index: number, total: number): string {
  if (total > 26) return String(index + 1);
  return String.fromCharCode(65 + index);
}

export interface PdfCalculationHighlight {
  key: string;
  page: number;
  bbox?: number[];
  tone: "total" | "item" | "blank_item" | "focus";
  badge?: string;
  label?: string;
  blankAsZero?: boolean;
  isSuspect?: boolean;
}

function shortCalcTag(label: string): string {
  const codeMatch = /\b(\d{3,7})\b/.exec(label);
  if (codeMatch) return codeMatch[1];
  const tail = label.split(" · ").pop()?.trim() ?? label.trim();
  return tail.length > 6 ? `${tail.slice(0, 5)}…` : tail;
}

function extractSuspectCodes(rootCauseLinks?: RelatedRootCauseLink[]): Set<string> {
  const codes = new Set<string>();
  for (const link of rootCauseLinks ?? []) {
    if (link.relation !== "cause") continue;
    const match = /科目\s*(\d{3,7})/.exec(link.title);
    if (match) codes.add(match[1]);
  }
  return codes;
}

/**
 * 为左侧 PDF 视图生成表内勾稽语义高亮：
 * - 带 expenditureContext 时：只高亮当前正在校验的那一列（绝不平铺 6 列与空白列）；
 * - 否则若有 CalculationGroup：高亮合计行（total）与分项（item/blank_item），标出 = 总计 / + 分项 算式语义。
 */
export function buildPdfCalculationHighlights(
  problem: Problem,
  rootCauseLinks?: RelatedRootCauseLink[],
): PdfCalculationHighlight[] {
  const seenBoxes = new Set<string>();
  const result: PdfCalculationHighlight[] = [];
  const suspectCodes = extractSuspectCodes(rootCauseLinks);
  const pushUnique = (entry: PdfCalculationHighlight) => {
    if (!entry.bbox || entry.bbox.length < 4) return;
    const boxKey = `${entry.page}|${entry.bbox.slice(0, 4).map((v) => v.toFixed(1)).join(",")}`;
    if (seenBoxes.has(boxKey)) return;
    seenBoxes.add(boxKey);
    result.push(entry);
  };

  if (problem.expenditureContext) {
    const targetIndicator = problem.expenditureContext.checkedIndicator;
    for (const row of problem.expenditureContext.rows) {
      const cell = row.cells.find((item) => item.indicator === targetIndicator) ?? row.cells[0];
      if (!cell) continue;
      const isSuspect = suspectCodes.has(row.code);
      if (row.code === "total") {
        pushUnique({
          key: cell.key,
          page: cell.page,
          bbox: cell.bbox,
          tone: "total",
          badge: cell.blankAsZero ? "空=0" : "=",
          label: `表内总计 · ${formatInlineAmountsWithCommas(cell.value)} 万元`,
          blankAsZero: cell.blankAsZero,
        });
      } else if (cell.blankAsZero) {
        pushUnique({
          key: cell.key,
          page: cell.page,
          bbox: cell.bbox,
          tone: "blank_item",
          badge: isSuspect ? "空=0!" : "空=0",
          label: `${row.code} ${row.name}（原件空白按 0 计${isSuspect ? " · 差额根因" : ""}）`,
          blankAsZero: true,
          isSuspect,
        });
      } else {
        pushUnique({
          key: cell.key,
          page: cell.page,
          bbox: cell.bbox,
          tone: "item",
          badge: isSuspect ? "+!" : "+",
          label: `${row.code} ${row.name} · ${formatInlineAmountsWithCommas(cell.value)} 万元${isSuspect ? "（差额根因）" : ""}`,
          isSuspect,
        });
      }
    }
    return result;
  }

  const refsByKey = new Map((problem.evidenceRefs ?? []).map((ref) => [ref.key, ref]));
  const groups = buildCalculationGroups(problem);
  for (const group of groups) {
    const blankCount = group.items.filter((item) => item.blankAsZero).length;
    const totalRef = refsByKey.get(group.total.key);
    pushUnique({
      key: group.total.key,
      page: group.total.page,
      bbox: totalRef?.bbox,
      tone: "total",
      badge: group.total.blankAsZero ? "空=0" : "=",
      label: `${group.total.displaySubject ?? group.total.label}（${group.total.measureName || "合计"}）· ${group.total.valueText} 万元`,
      blankAsZero: group.total.blankAsZero,
    });
    for (const item of group.items) {
      const itemRef = refsByKey.get(item.key);
      const itemLabel = item.displaySubject && group.direction === "vertical" ? item.displaySubject : item.label;
      if (item.blankAsZero) {
        pushUnique({
          key: item.key,
          page: item.page,
          bbox: itemRef?.bbox,
          tone: "blank_item",
          badge: blankCount <= 3 || group.direction === "horizontal" ? "空=0" : undefined,
          label: `${itemLabel}（原件空白按 0 计）`,
          blankAsZero: true,
        });
      } else {
        pushUnique({
          key: item.key,
          page: item.page,
          bbox: itemRef?.bbox,
          tone: "item",
          badge: "+",
          label: `${itemLabel} · ${item.valueText} 万元`,
        });
      }
    }
  }
  return result;
}

/** 生成左栏顶部定位条的一句话核对指引，直接说明左图红框与蓝框该如何核对。 */
export function buildPdfCheckGuidance(problem: Problem, currentPage?: number): string | null {
  if (problem.expenditureContext) {
    const col = problem.expenditureContext.columns.find(
      (c) => c.indicator === problem.expenditureContext?.checkedIndicator,
    );
    const colLabel = TECHNICAL_MEASURE_LABELS[problem.expenditureContext.checkedIndicator] ?? "当前列";
    const pages = Array.from(
      new Set(
        problem.expenditureContext.rows
          .filter((r) => r.code !== "total")
          .flatMap((r) => r.cells.map((c) => c.page)),
      ),
    ).sort((a, b) => a - b);
    const otherPages = currentPage ? pages.filter((p) => p !== currentPage) : [];
    const crossHint = otherPages.length > 0 ? `（另含第 ${otherPages.join("、")} 页分项）` : "";
    if (col) {
      return `核对指引：${colLabel}红框【= 总计 ${formatInlineAmountsWithCommas(col.actual)}】应等于同列蓝框【+ 类科目】之和（算得 ${formatInlineAmountsWithCommas(col.computed)}，差 ${formatInlineAmountsWithCommas(col.difference)} 万元）${crossHint}`;
    }
  }
  const groups = buildCalculationGroups(problem);
  if (groups.length === 1 && groups[0].itemsSum !== null && groups[0].difference !== null) {
    const [group] = groups;
    const otherPages = currentPage
      ? Array.from(new Set(group.items.map((i) => i.page).filter((p) => p !== currentPage))).sort((a, b) => a - b)
      : [];
    const crossHint = otherPages.length > 0 ? `（另含第 ${otherPages.join("、")} 页分项）` : "";
    const itemsSumFmt = formatInlineAmountsWithCommas(group.itemsSum ?? "");
    const diffFmt = formatInlineAmountsWithCommas(group.difference ?? "");
    if (group.direction === "horizontal") {
      const subj = group.total.displaySubject ?? group.total.label;
      const colName = resolveTableColumnHeader(group.tableName, group.total.measureCode, group.total.measureName || "合计");
      return `核对指引：【横向逐行核对】「${subj}」左侧红框【= ${colName} ${formatInlineAmountsWithCommas(group.total.valueText)}】应等于同行右侧蓝框分项之和（算得 ${itemsSumFmt}，差 ${diffFmt} 万元）${crossHint}`;
    }
    return `核对指引：红框【= 合计 ${formatInlineAmountsWithCommas(group.total.valueText)}】应等于各蓝框【+ 分项】之和（算得 ${itemsSumFmt}，差 ${diffFmt} 万元）${crossHint}`;
  }
  if (groups.length > 1) {
    const horizontalGroups = groups.filter((g) => g.direction === "horizontal");
    if (horizontalGroups.length === groups.length) {
      const hView = buildHorizontalReconciliationView(horizontalGroups);
      const subjList = horizontalGroups
        .slice(0, 3)
        .map((g) => g.total.subjectCode && g.total.subjectCode !== "total" ? g.total.subjectCode : g.total.label)
        .join("、");
      const rightParts = hView.measureColumns.map((c) => `【+ ${c.label}】`).join("");
      return `核对指引：【横向逐行核对】共 ${groups.length} 行不平（科目 ${subjList}），同行左侧红框【= ${hView.totalColumnLabel}】应等于同排右侧蓝框${rightParts}横向相加之和`;
    }
  }
  const breakdown = buildStructuredIssueBreakdown(problem);
  if (breakdown && (breakdown.kind === "table_vs_text" || breakdown.kind === "subject_name")) {
    const pages = Array.from(new Set(breakdown.rows.map((r) => r.page).filter((p): p is number => Boolean(p))));
    if (pages.length >= 2) {
      return `核对指引：跨第 ${pages.join("、")} 页表文对照，点击右侧对账表中的页码按钮可一键在左侧跳转定位`;
    }
  }
  const cardRefs = selectCardEvidenceRefs(problem);
  if (cardRefs.length >= 2) {
    return `核对指引：共 ${cardRefs.length} 处对照原文证据，点击右侧 A / B 卡片可切换高亮定位`;
  }
  return null;
}

export interface RelatedRootCauseLink {
  problemId: string;
  num: number;
  title: string;
  page?: number;
  summary: string;
  relation: "cause" | "effect";
}

function extractNumericDifference(problem: Problem): number | null {
  if (problem.expenditureContext) {
    const col = problem.expenditureContext.columns.find((c) => c.indicator === problem.expenditureContext?.checkedIndicator);
    const parsed = col ? Number(col.difference) : NaN;
    if (Number.isFinite(parsed) && Math.abs(parsed) > 0.01) return Math.abs(parsed);
  }
  const groups = buildCalculationGroups(problem);
  if (groups.length === 1 && groups[0].difference !== null) {
    const parsed = Math.abs(Number(groups[0].difference));
    if (Number.isFinite(parsed) && parsed > 0.01) return parsed;
  }
  if (problem.difference) {
    const m = /([\d,.]+)/.exec(problem.difference);
    if (m) {
      const parsed = Math.abs(Number(m[1].replace(/,/g, "")));
      if (Number.isFinite(parsed) && parsed > 0.01) return parsed;
    }
  }
  const msgMatch = /差额\s*([\d,.]+)\s*万元/.exec(problem.description || problem.title);
  if (msgMatch) {
    const parsed = Math.abs(Number(msgMatch[1].replace(/,/g, "")));
    if (Number.isFinite(parsed) && parsed > 0.01) return parsed;
  }
  return null;
}

function inferProblemTableLabel(problem: Problem): string {
  if (problem.tableOrSection) return problem.tableOrSection;
  if (problem.tableCode && TECHNICAL_TABLE_LABELS[problem.tableCode]) return TECHNICAL_TABLE_LABELS[problem.tableCode];
  const src = `${problem.title} ${problem.description}`;
  const matched = Object.values(TECHNICAL_TABLE_LABELS).find((label) => src.includes(label));
  return matched ?? "";
}

function inferProblemTableKey(problem: Problem): string {
  if (problem.tableCode) return problem.tableCode;
  if (problem.tableOrSection) {
    const matched = Object.entries(TECHNICAL_TABLE_LABELS).find(([, label]) => problem.tableOrSection?.includes(label));
    if (matched) return matched[0];
  }
  const src = `${problem.title} ${problem.description}`;
  const matched = Object.entries(TECHNICAL_TABLE_LABELS).find(([, label]) => src.includes(label));
  return matched ? matched[0] : "";
}

function isColumnShiftIssue(problem: Problem): boolean {
  return Boolean(problem.columnShift?.pairs.length) || /整体[左右]错一列/.test(`${problem.title} ${problem.description}`);
}

function isColumnTotalMismatch(problem: Problem): boolean {
  return Boolean(problem.expenditureContext)
    || problem.ruleId === "V33-117"
    || /列合计不一致|合计行列校验失败|公用经费合计|人员经费合计/.test(`${problem.title} ${problem.description}`);
}

function isHierarchyOrRowMismatch(problem: Problem): boolean {
  return problem.ruleId === "V33-243"
    || /层级校验失败|横向合计|多行勾稽不平|明细归集/.test(`${problem.title} ${problem.description}`);
}

/**
 * 找出同表关联问题（如整行错列 ↔ 同表多列/多行勾稽不平；列合计少 169.97 万 ↔ 208 类科目层级校验少 169.97 万）。
 */
export function findRelatedRootCauseLinks(
  problem: Problem,
  entries: Array<{ problem: Problem; num: number }>,
): RelatedRootCauseLink[] {
  const tableKey = inferProblemTableKey(problem);
  const currentIsShift = isColumnShiftIssue(problem);
  const currentIsColTotal = isColumnTotalMismatch(problem);
  const currentIsHierarchy = isHierarchyOrRowMismatch(problem);

  const sameTableMatches = (other: Problem) => {
    const otherTable = inferProblemTableKey(other);
    if (tableKey && otherTable) return tableKey === otherTable;
    return Boolean(problem.page && other.page && Math.abs(problem.page - other.page) <= 1);
  };

  if (currentIsShift) {
    const dirZh = problem.columnShift?.direction === "right" || /右错一列/.test(`${problem.title} ${problem.description}`) ? "右" : "左";
    const shiftEffects: RelatedRootCauseLink[] = [];
    for (const entry of entries) {
      const other = entry.problem;
      if (other.id === problem.id || !sameTableMatches(other)) continue;
      if (isColumnTotalMismatch(other) || isHierarchyOrRowMismatch(other)) {
        shiftEffects.push({
          problemId: other.id,
          num: entry.num,
          title: other.title,
          page: other.page,
          relation: "effect",
          summary: `明细行整行向${dirZh}错移 1 列直接引起同表「第 ${entry.num} 条 · ${other.title}」勾稽不平`,
        });
      }
    }
    return shiftEffects.slice(0, 3);
  }

  if (!currentIsColTotal && !currentIsHierarchy) return [];
  const shiftCauses: RelatedRootCauseLink[] = [];
  for (const entry of entries) {
    const other = entry.problem;
    if (other.id === problem.id || !sameTableMatches(other)) continue;
    if (isColumnShiftIssue(other)) {
      const dirZh = other.columnShift?.direction === "right" || /右错一列/.test(`${other.title} ${other.description}`) ? "右" : "左";
      shiftCauses.push({
        problemId: other.id,
        num: entry.num,
        title: other.title,
        page: other.page,
        relation: "cause",
        summary: `同表「第 ${entry.num} 条 · ${other.title}」指出明细行整行向${dirZh}错移 1 列，是本表多列及行内勾稽不平的直接根因`,
      });
    }
  }

  const diff = extractNumericDifference(problem);
  if (diff === null) return shiftCauses.slice(0, 3);

  const links: Array<RelatedRootCauseLink & { sameColumn: boolean }> = [];
  for (const entry of entries) {
    const other = entry.problem;
    if (other.id === problem.id) continue;
    const otherDiff = extractNumericDifference(other);
    if (otherDiff === null || Math.abs(otherDiff - diff) > 0.021) continue;
    if (!sameTableMatches(other)) continue;

    const sameColumn = Boolean(
      problem.columnIndicator && other.columnIndicator && problem.columnIndicator === other.columnIndicator,
    );
    if (currentIsColTotal && isHierarchyOrRowMismatch(other)) {
      links.push({
        problemId: other.id,
        num: entry.num,
        title: other.title,
        page: other.page,
        relation: "cause",
        sameColumn,
        summary: `同表「第 ${entry.num} 条 · ${other.title}」差额同为 ${formatInlineAmountsWithCommas(otherDiff.toFixed(2))} 万元，本列不平由该科目层级漏加/错算级联引起`,
      });
    } else if (currentIsHierarchy && isColumnTotalMismatch(other)) {
      links.push({
        problemId: other.id,
        num: entry.num,
        title: other.title,
        page: other.page,
        relation: "effect",
        sameColumn,
        summary: `本层级差额同时导致同表「第 ${entry.num} 条 · ${other.title}」同步相差 ${formatInlineAmountsWithCommas(otherDiff.toFixed(2))} 万元`,
      });
    }
  }
  links.sort((a, b) => Number(b.sameColumn) - Number(a.sameColumn) || a.num - b.num);
  return [...shiftCauses, ...links.map(({ sameColumn: _, ...rest }) => rest)].slice(0, 3);
}

const EXPENDITURE_COLUMN_LABELS: Record<string, string> = {
  total_actual: "本年支出合计",
  basic_actual: "基本支出",
  project_actual: "项目支出",
  to_superior_actual: "上缴上级支出",
  operational_actual: "经营支出",
  subsidiary_actual: "对附属单位补助",
};

export interface ExpenditureColumnSummary {
  indicator: string;
  label: string;
  isChecked: boolean;
  computedFormatted: string;
  actualFormatted: string;
  totalCell?: ExpenditureContext["rows"][number]["cells"][number];
  status: string;
  differenceFormatted: string;
  verdictText: string;
}

export interface ExpenditureTableView {
  checkedIndicator: string;
  checkedLabel: string;
  visibleColumns: ExpenditureContext["columns"];
  hiddenZeroColumns: number;
  totalRow?: ExpenditureContext["rows"][number];
  classRows: ExpenditureContext["rows"];
  distinctPages: number[];
  firstPage?: number;
  showRowCheckColumn: boolean;
  columnSummaries: ExpenditureColumnSummary[];
}

export function formatExpenditureAmount(value: string): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return value;
  return num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export function expenditureColumnLabel(indicator: string): string {
  return EXPENDITURE_COLUMN_LABELS[indicator] ?? TECHNICAL_MEASURE_LABELS[indicator] ?? indicator;
}

/** 按九张表的真实印刷表头还原列名，避免一律笼统显示“决算金额 / 基本支出决算”。 */
export function resolveTableColumnHeader(
  tableNameOrCode?: string,
  measureCode?: string,
  fallbackLabel?: string,
): string {
  const tbl = String(tableNameOrCode ?? "").trim();
  const code = String(measureCode ?? "").trim();
  if (code === "total_actual" || code === "total_budget" || code === "budget_amount") {
    if (tbl.includes("收入决算") || tbl === "FIN_02_income") return "本年收入合计";
    if (tbl.includes("收入预算") || tbl === "BUD_T2" || tbl === "BUD_02_income") return "本年收入合计";
    if (tbl === "支出决算表" || tbl === "FIN_03_expenditure") return "本年支出合计";
    if (tbl.includes("支出预算总表") || tbl === "BUD_T3" || tbl === "BUD_03_expenditure") return "本年支出合计";
    if (tbl.includes("一般公共预算财政拨款支出") || tbl === "FIN_05_general_public_expenditure") return "合计";
    if (tbl.includes("功能分类预算表") || tbl === "BUD_T5" || tbl === "BUD_05_general_public_expenditure") return "合计";
    if (tbl.includes("基本支出决算") || tbl === "FIN_06_basic_expenditure") return "决算数";
    if (tbl.includes("经济分类预算") || tbl === "BUD_T8" || tbl === "BUD_08_basic_expenditure") return "合计";
    if (tbl.includes("三公") || tbl === "FIN_07_three_public" || tbl === "BUD_T9" || tbl === "BUD_09_three_public") return "合计";
    return "合计";
  }
  if (code === "basic_actual" || code === "basic_budget") return "基本支出";
  if (code === "project_actual" || code === "project_budget") return "项目支出";
  if (code === "to_superior_actual") return "上缴上级支出";
  if (code === "operational_actual") return "经营支出";
  if (code === "subsidiary_actual") return "对附属单位补助支出";
  if (code === "fiscal_allocation") return "财政拨款收入";
  if (code === "general_public_budget") return "一般公共预算";
  if (code === "government_fund_budget") return "政府性基金预算";
  if (code === "state_capital_budget") return "国有资本经营预算";
  return fallbackLabel || TECHNICAL_MEASURE_LABELS[code] || code || "金额";
}

/**
 * 整理支出逐类复算表视图模型：
 * - 将原“各类合计 / 表内总计 / 列内核对”直接挂到表尾汇总行对齐各列；
 * - 仅在存在横向不平（rowStatus === "mismatch"）时显示右侧“横向核对”列，避免全“相符”分散注意力。
 */
export function buildExpenditureTableView(context: ExpenditureContext): ExpenditureTableView {
  const visibleColumns = context.columns.filter(
    (column, index) =>
      index < 3
      || context.rows.some(
        (row) => Number(row.cells.find((cell) => cell.indicator === column.indicator)?.value ?? 0) !== 0,
      ),
  );
  const hiddenZeroColumns = context.columns.length - visibleColumns.length;
  const totalRow = context.rows.find((row) => row.code === "total");
  const classRows = context.rows.filter((row) => row.code !== "total");
  const distinctPages = Array.from(
    new Set(context.rows.flatMap((row) => row.cells.map((cell) => cell.page)).filter((pg) => pg > 0)),
  ).sort((a, b) => a - b);
  const firstPage = distinctPages[0];
  const showRowCheckColumn = context.rows.some((row) => row.rowStatus === "mismatch");

  const columnSummaries: ExpenditureColumnSummary[] = visibleColumns.map((column) => {
    const diffNum = Number(column.difference);
    const differenceFormatted = formatExpenditureAmount(
      Number.isFinite(diffNum) ? String(Math.abs(diffNum)) : column.difference,
    );
    const verdictText =
      column.status === "mismatch"
        ? `相差 ${differenceFormatted}`
        : column.status === "rounding_hint"
          ? `舍入差 ${differenceFormatted}`
          : "相符";
    return {
      indicator: column.indicator,
      label: expenditureColumnLabel(column.indicator),
      isChecked: column.indicator === context.checkedIndicator,
      computedFormatted: formatExpenditureAmount(column.computed),
      actualFormatted: formatExpenditureAmount(column.actual),
      totalCell: totalRow?.cells.find((cell) => cell.indicator === column.indicator),
      status: column.status,
      differenceFormatted,
      verdictText,
    };
  });

  return {
    checkedIndicator: context.checkedIndicator,
    checkedLabel: expenditureColumnLabel(context.checkedIndicator) || "支出金额",
    visibleColumns,
    hiddenZeroColumns,
    totalRow,
    classRows,
    distinctPages,
    firstPage,
    showRowCheckColumn,
    columnSummaries,
  };
}

export interface HorizontalMeasureColumn {
  key: string;
  label: string;
}

export interface HorizontalReconciliationCell {
  key: string;
  formattedValue: string;
  blankAsZero?: boolean;
}

export interface HorizontalReconciliationRow {
  groupKey: string;
  subjectLabel: string;
  page: number;
  cells: Array<HorizontalReconciliationCell | null>;
  itemsSumFormatted: string;
  totalCell: {
    key: string;
    formattedValue: string;
    valueText: string;
    blankAsZero?: boolean;
  };
  verdictStatus: CalculationGroup["verdictStatus"];
  verdictText: string;
  missingHint?: string;
}

export interface HorizontalReconciliationView {
  tableName?: string;
  totalColumnLabel: string;
  distinctPages: number[];
  firstPage?: number;
  measureColumns: HorizontalMeasureColumn[];
  rows: HorizontalReconciliationRow[];
}

const HORIZONTAL_MEASURE_ORDER = [
  "basic_actual",
  "basic_budget",
  "project_actual",
  "project_budget",
  "to_superior_actual",
  "operational_actual",
  "subsidiary_actual",
  "general_public_budget",
  "government_fund_budget",
  "state_capital_budget",
];

/**
 * 将同属横向核对（如 V33-233 多行勾稽不平：合计 = 基本支出 + 项目支出）的算式组合并为直观的并排表格。
 */
export function buildHorizontalReconciliationView(groups: CalculationGroup[]): HorizontalReconciliationView {
  const tableName = groups.find((g) => g.tableName)?.tableName;
  const measureMap = new Map<string, { label: string; hasNonZero: boolean }>();
  for (const g of groups) {
    for (const item of g.items) {
      const colKey = item.measureCode || item.label;
      const colLabel = resolveTableColumnHeader(g.tableName ?? tableName, item.measureCode, item.measureName || item.label);
      const val = Number(item.valueText);
      const prev = measureMap.get(colKey);
      const nonZero = Number.isFinite(val) && Math.abs(val) > 0;
      if (!prev) {
        measureMap.set(colKey, { label: colLabel, hasNonZero: nonZero });
      } else if (nonZero) {
        prev.hasNonZero = true;
      }
    }
  }
  const orderedKeys = Array.from(measureMap.keys()).sort((a, b) => {
    const ia = HORIZONTAL_MEASURE_ORDER.indexOf(a);
    const ib = HORIZONTAL_MEASURE_ORDER.indexOf(b);
    if (ia !== -1 && ib !== -1) return ia - ib;
    if (ia !== -1) return -1;
    if (ib !== -1) return 1;
    return 0;
  });
  const measureColumns: HorizontalMeasureColumn[] = orderedKeys
    .filter((k, idx) => idx < 2 || k === "basic_actual" || k === "project_actual" || measureMap.get(k)?.hasNonZero)
    .map((k) => ({ key: k, label: measureMap.get(k)!.label }));

  const distinctPages = Array.from(
    new Set(groups.flatMap((g) => g.distinctPages).filter((p) => p > 0)),
  ).sort((a, b) => a - b);

  const rows: HorizontalReconciliationRow[] = groups.map((g) => {
    const subjectLabel =
      g.total.subjectCode && g.total.subjectCode !== "total"
        ? [g.total.subjectCode, g.total.subjectName].filter(Boolean).join(" ")
        : g.total.subjectCode === "total"
          ? "合计行"
          : g.total.label;
    const cells: Array<HorizontalReconciliationCell | null> = measureColumns.map((col) => {
      const item = g.items.find((it) => (it.measureCode || it.label) === col.key);
      if (!item) return null;
      return {
        key: item.key,
        formattedValue: formatExpenditureAmount(item.valueText),
        blankAsZero: item.blankAsZero,
      };
    });
    const presentCells = cells.filter((c): c is HorizontalReconciliationCell => c !== null);
    const blankColNames = measureColumns
      .filter((col, idx) => cells[idx]?.blankAsZero)
      .map((col) => col.label);
    let missingHint: string | undefined;
    if (g.verdictStatus === "mismatch" && blankColNames.length > 0 && presentCells.length > 0) {
      missingHint =
        blankColNames.length === presentCells.length
          ? "右侧分项全空漏填"
          : `${blankColNames.join("、")}漏填`;
    }
    return {
      groupKey: g.relationId,
      subjectLabel,
      page: g.total.page,
      cells,
      itemsSumFormatted: g.itemsSum !== null ? formatExpenditureAmount(g.itemsSum) : "—",
      totalCell: {
        key: g.total.key,
        formattedValue: formatExpenditureAmount(g.total.valueText),
        valueText: g.total.valueText,
        blankAsZero: g.total.blankAsZero,
      },
      verdictStatus: g.verdictStatus,
      verdictText: g.verdictText,
      missingHint,
    };
  });

  const firstTotal = groups[0]?.total;
  const totalColumnLabel = resolveTableColumnHeader(
    tableName,
    firstTotal?.measureCode,
    firstTotal?.measureName || "合计",
  );
  return {
    tableName,
    totalColumnLabel,
    distinctPages,
    firstPage: distinctPages[0],
    measureColumns,
    rows,
  };
}

/** 将 4 位以上带小数位或紧跟万元/元的金额统一补齐半角千分位，跳过年份（如 2025）与纯科目编码。 */
export function formatInlineAmountsWithCommas(text: string): string {
  if (!text) return "";
  return text
    .replace(/(?<![\d.,-])(-?\d{4,})\.(\d+)(?![\d.])/g, (_, intPart: string, decPart: string) => {
      const sign = intPart.startsWith("-") ? "-" : "";
      const absDigits = intPart.replace(/^-/, "");
      const grouped = absDigits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
      return `${sign}${grouped}.${decPart}`;
    })
    .replace(/(?<![\d.,-])(-?\d{4,})(?=\s*(?:万元|元)\b)/g, (_, intPart: string) => {
      const sign = intPart.startsWith("-") ? "-" : "";
      const absDigits = intPart.replace(/^-/, "");
      const grouped = absDigits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
      return `${sign}${grouped}`;
    });
}

export interface StructuredBreakdownRow {
  label: string;
  subLabel?: string;
  value: string;
  rightValue?: string;
  badgeText?: string;
  page?: number;
  pageLabel?: string;
  refKey?: string;
  tone?: "normal" | "expected" | "actual" | "danger";
}

export interface StructuredNarrativeSumItem {
  index: number;
  label: string;
  span?: string;
  amountText: string;
  unitNote?: string;
  page?: number;
}

export interface StructuredNarrativeSumGroup {
  kind?: "budget" | "final";
  label: string;
  pageRangeLabel?: string;
  items: StructuredNarrativeSumItem[];
}

export interface StructuredIssueBreakdown {
  kind: "yoy" | "table_vs_text" | "narrative_sum" | "subject_name" | "text_norm" | "column_shift";
  summaryTitle: string;
  leadSummary?: string;
  headers: string[];
  rows: StructuredBreakdownRow[];
  narrativeSumGroups?: StructuredNarrativeSumGroup[];
  footer?: {
    label: string;
    subLabel?: string;
    verdictText: string;
    rightVerdictText?: string;
    tone: "danger" | "warning";
  };
  footnote?: string;
}

function formatNarrativePageRange(pages: number[]): string | undefined {
  const uniq = Array.from(new Set(pages.filter((p) => Number.isFinite(p) && p > 0))).sort((a, b) => a - b);
  if (uniq.length === 0) return undefined;
  if (uniq.length === 1) return `P${uniq[0]}`;
  const isContiguous = uniq.every((p, idx) => idx === 0 || p === uniq[idx - 1] + 1);
  if (isContiguous || uniq.length > 4) {
    return `P${uniq[0]}–P${uniq[uniq.length - 1]}`;
  }
  return `P${uniq.join("、")}`;
}

function cleanNarrativeItemSpan(rawSpan: string | undefined): string {
  const collapsed = String(rawSpan ?? "")
    .replace(/([\u4e00-\u9fff])\s+([\u4e00-\u9fff])/g, "$1$2")
    .replace(/([\u4e00-\u9fff])\s+([\u4e00-\u9fff])/g, "$1$2")
    .replace(/\s+/g, " ")
    .trim();
  if (!collapsed) return "";
  return collapsed.split(/[。；]/)[0].replace(/[，,、\s]+$/, "").trim();
}

function buildNarrativeSumGroups(problem: Problem): StructuredNarrativeSumGroup[] | undefined {
  const evidences = problem.narrativeSumEvidences ?? [];
  if (evidences.length === 0) return undefined;
  const groups = evidences
    .map((group): StructuredNarrativeSumGroup | null => {
      if (!group.items.length) return null;
      const groupPages = group.items.map((item) => item.page ?? 0).filter((p) => p > 0);
      const items: StructuredNarrativeSumItem[] = group.items.map((item) => {
        const cleanedSpan = cleanNarrativeItemSpan(item.span);
        const amountRaw = item.valueWan || item.raw || "";
        const amountText = amountRaw ? formatExpenditureAmount(amountRaw) : "—";
        const unitNote =
          item.unitOriginal && item.unitOriginal !== "万元" && item.raw
            ? `原文 ${item.raw} ${item.unitOriginal}`
            : undefined;
        return {
          index: item.index,
          label: item.itemHead || cleanedSpan || `第 ${item.index} 项`,
          span: item.itemHead && cleanedSpan ? cleanedSpan : undefined,
          amountText,
          unitNote,
          page: item.page,
        };
      });
      return {
        kind: group.kind,
        label: group.label ?? (group.kind === "budget" ? "年初预算" : group.kind === "final" ? "支出决算" : "逐项明细"),
        pageRangeLabel: formatNarrativePageRange(groupPages),
        items,
      };
    })
    .filter((g): g is StructuredNarrativeSumGroup => g !== null);
  return groups.length > 0 ? groups : undefined;
}

function findRefByRole(problem: Problem, pattern: RegExp): ProblemEvidenceRef | undefined {
  return (problem.evidenceRefs ?? []).find((ref) => pattern.test(ref.role) || pattern.test(evidenceRoleLabel(ref.role)));
}

function findTextNormSamples(problem: Problem, mode: "decimal" | "thousands"): StructuredBreakdownRow[] {
  const refs = problem.evidenceRefs ?? [];
  const rows: StructuredBreakdownRow[] = [];
  const seen = new Set<string>();
  for (const ref of refs) {
    const quote = ref.quoteText ?? "";
    if (!quote) continue;
    if (mode === "thousands") {
      const re = /(?<![\d.,])\d{4,}(?:\.\d+)?\s*万元?/g;
      let m: RegExpExecArray | null;
      while ((m = re.exec(quote)) !== null) {
        const raw = m[0].replace(/\s+/g, " ").trim();
        const numMatch = /^(\d{4,})(\.\d+)?/.exec(raw);
        if (!numMatch) continue;
        // 跳过年份如 2023
        if (!numMatch[2] && /^20\d{2}$/.test(numMatch[1])) continue;
        const formatted = Number(`${numMatch[1]}${numMatch[2] ?? ""}`).toLocaleString("en-US", {
          minimumFractionDigits: numMatch[2] ? numMatch[2].length - 1 : 0,
          maximumFractionDigits: numMatch[2] ? numMatch[2].length - 1 : 0,
        });
        const unit = raw.slice(numMatch[0].length).trim() || "万元";
        const key = `${ref.page}|${raw}`;
        if (seen.has(key)) continue;
        seen.add(key);
        rows.push({
          label: raw,
          value: `${formatted} ${unit}`.trim(),
          page: ref.page,
          refKey: ref.key,
          tone: "danger",
        });
        if (rows.length >= 8) return rows;
      }
    } else {
      const re = /(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:万元|元|%)/g;
      let m: RegExpExecArray | null;
      while ((m = re.exec(quote)) !== null) {
        const raw = m[0].replace(/\s+/g, " ").trim();
        const numMatch = /^([\d,]+)(?:\.(\d+))?\s*(万元|元|%)$/.exec(raw);
        if (!numMatch) continue;
        const dec = numMatch[2] ?? "";
        if (dec.length === 2) continue;
        const numVal = Number(`${numMatch[1].replace(/,/g, "")}${dec ? `.${dec}` : ""}`);
        if (!Number.isFinite(numVal)) continue;
        const suggested = `${numVal.toLocaleString("en-US", {
          minimumFractionDigits: 2,
          maximumFractionDigits: 2,
        })}${numMatch[3] === "%" ? "%" : ` ${numMatch[3]}`}`;
        const key = `${ref.page}|${raw}`;
        if (seen.has(key)) continue;
        seen.add(key);
        rows.push({
          label: raw,
          value: suggested,
          page: ref.page,
          refKey: ref.key,
          tone: "danger",
        });
        if (rows.length >= 8) return rows;
      }
    }
  }
  return rows;
}

/**
 * 为非单元格加总类问题（同比复算、表文金额/占比对照、说明总分对照、科目名称对照、编码/结构/文字规范、整行错列）
 * 生成结构化对账表，仅基于已核实字段和规则标准输出，绝不编造数字。
 */
export function buildStructuredIssueBreakdown(problem: Problem): StructuredIssueBreakdown | null {
  const raw = buildRawStructuredIssueBreakdown(problem);
  if (!raw) return null;
  if (raw.kind === "text_norm") return raw;
  return {
    ...raw,
    leadSummary: raw.leadSummary ? formatInlineAmountsWithCommas(raw.leadSummary) : raw.leadSummary,
    rows: raw.rows.map((r) => ({
      ...r,
      label: formatInlineAmountsWithCommas(r.label),
      subLabel: r.subLabel ? formatInlineAmountsWithCommas(r.subLabel) : r.subLabel,
      value: formatInlineAmountsWithCommas(r.value),
      rightValue: r.rightValue ? formatInlineAmountsWithCommas(r.rightValue) : r.rightValue,
    })),
    footer: raw.footer
      ? {
          ...raw.footer,
          subLabel: raw.footer.subLabel ? formatInlineAmountsWithCommas(raw.footer.subLabel) : raw.footer.subLabel,
          verdictText: formatInlineAmountsWithCommas(raw.footer.verdictText),
          rightVerdictText: raw.footer.rightVerdictText
            ? formatInlineAmountsWithCommas(raw.footer.rightVerdictText)
            : raw.footer.rightVerdictText,
        }
      : undefined,
    footnote: raw.footnote ? formatInlineAmountsWithCommas(raw.footnote) : raw.footnote,
  };
}

function buildRawStructuredIssueBreakdown(problem: Problem): StructuredIssueBreakdown | null {
  if (problem.expenditureContext || buildCalculationGroups(problem).length > 0) return null;
  const budgetMode = isBudgetProblem(problem);
  const tableWord = budgetMode ? "预算表" : "决算表";
  const desc = humanizeTechnicalText(problem.description || "", budgetMode).replace(
    /([\u4e00-\u9fff])\s*\n+\s*([\u4e00-\u9fff0-9])/g,
    "$1$2",
  );
  const title = problem.title || "";
  const combined = `${title}\n${desc}`;
  const cardRefs = selectCardEvidenceRefs(problem);

  // 1. 同比增减与百分比复算、政府采购总分/漏写、完成率对照（V33-234 / CMM-007）
  if (problem.ruleId === "V33-234" || problem.ruleId === "CMM-007") {
    const curRef = findRefByRole(problem, /本期|本年金额/) ?? cardRefs[0];
    const yoyRef = findRefByRole(problem, /增减句|同比|原文/) ?? cardRefs[0];

    const zeroMatch =
      /(?:本期|本年)\s*([\d,.]+\s*(?:万元|元)?)[，、,]\s*(增加|减少)\s*([\d,.]+\s*(?:万元|元)?)[，,]\s*(?:复算基期|推导上年基数)为\s*0(?:\.00)?\s*(?:万元|元)?[，,].*?(?:却声明|原文写)[「“]([^”」]+)[”」]/.exec(desc);
    if (zeroMatch) {
      const [, rawCur, dir, rawDelta, declared] = zeroMatch;
      const curDisp = /[万元]$/.test(rawCur) ? rawCur : `${rawCur} 万元`;
      const deltaDisp = /[万元]$/.test(rawDelta) ? rawDelta : `${rawDelta} 万元`;
      return {
        kind: "yoy",
        summaryTitle: "同比零基数复算明细",
        headers: ["复算要素", "数值/表述", "页"],
        rows: [
          { label: "本年披露金额", value: curDisp, page: curRef?.page, refKey: curRef?.key },
          { label: `较上年${dir}额`, value: deltaDisp, page: yoyRef?.page, refKey: yoyRef?.key },
          {
            label: "推算上年基数",
            subLabel: dir === "增加" ? `${rawCur} − ${rawDelta}` : `${rawCur} + ${rawDelta}`,
            value: "0.00 万元",
          },
          { label: "原文所写同比", value: declared, page: yoyRef?.page, refKey: yoyRef?.key, tone: "danger" },
        ],
        footer: {
          label: "同比核对结论",
          subLabel: "增减额 ÷ 上年基数",
          verdictText: `上年基数为 0，写“${declared}”分母无定义`,
          tone: "danger",
        },
      };
    }

    const normalMatch = /(?:本年|本期)\s*([\d,.]+)\s*(万元|元)?[，、,]\s*(增加|减少)\s*([\d,.]+)\s*(万元|元)?[，,]\s*(?:推导上年|复算基期)\s*(-?[\d,.]+)\s*(万元|元)?[，,]\s*(?:按上年基数)?应为(?:增长|增加|下降|降低|减少)?\s*([\d,.]+)%\s*[，,]\s*(?:原文为(?:增长|增加|下降|降低|减少)?|声明)\s*([\d,.]+)%(?:[，,]\s*相差\s*([\d,.]+)\s*个百分点)?/.exec(desc);
    if (normalMatch) {
      const [, currentVal, curUnit = "万元", dir, deltaVal, deltaUnit = "万元", baseVal, baseUnit = "万元", expectedPct, actualPct, gapPct] = normalMatch;
      const op = dir === "增加" ? "−" : "+";
      const diffPct = gapPct || Math.abs(Number(expectedPct) - Number(actualPct)).toFixed(2);
      return {
        kind: "yoy",
        summaryTitle: "同比百分比复算对照表",
        headers: ["复算要素", "金额/比例", "页"],
        rows: [
          { label: "本年披露金额", value: `${currentVal} ${curUnit}`, page: curRef?.page, refKey: curRef?.key },
          { label: `较上年${dir}额`, value: `${deltaVal} ${deltaUnit}`, page: yoyRef?.page, refKey: yoyRef?.key },
          { label: "推算上年基数", subLabel: `${currentVal} ${op} ${deltaVal}`, value: `${baseVal} ${baseUnit}` },
          { label: "按公式应有同比", subLabel: `${deltaVal} ÷ ${baseVal}`, value: `${expectedPct}%`, tone: "expected" },
          { label: "原文所写同比", value: `${actualPct}%`, page: yoyRef?.page, refKey: yoyRef?.key, tone: "actual" },
        ],
        footer: {
          label: "同比核对结论",
          subLabel: "应有比例 vs 原文所写",
          verdictText: `相差 ${diffPct} 个百分点`,
          tone: "danger",
        },
      };
    }

    const procSumMatch = /原文总额\s*([\d,.]+\s*万元)[，,]\s*三项之和\s*([\d,.]+\s*万元)[，,]\s*相差\s*([\d,.]+\s*万元)/.exec(desc);
    if (procSumMatch) {
      return {
        kind: "narrative_sum",
        summaryTitle: "政府采购总额与货物/工程/服务三项对照",
        headers: ["核对项目", "金额", "页"],
        rows: [
          { label: "货物 + 工程 + 服务三项之和", value: procSumMatch[2], page: yoyRef?.page ?? problem.page, refKey: yoyRef?.key, tone: "expected" },
          { label: "原文披露采购总额", value: procSumMatch[1], page: yoyRef?.page ?? problem.page, refKey: yoyRef?.key, tone: "actual" },
        ],
        footer: {
          label: "政府采购总分核对",
          verdictText: `相差 ${procSumMatch[3]}`,
          tone: "danger",
        },
      };
    }

    const procMissMatch = /政府采购(?:预算|支出)说明中[“"]([^”"]+)[”"]分项漏写([^，,。]+)/.exec(desc);
    if (procMissMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "政府采购分项披露要素核对",
        headers: ["缺失分项与问题", "规范补充方式", "页"],
        rows: [
          {
            label: `${procMissMatch[1]}（漏写${procMissMatch[2]}）`,
            value: `补全具体金额与单位（无发生额写“0.00 万元”或“无${procMissMatch[1]}”）`,
            page: yoyRef?.page ?? problem.page,
            refKey: yoyRef?.key,
            tone: "danger",
          },
        ],
      };
    }

    const comp234Match = /完成率表述与金额不一致[（(](.+?)[)）][：:]\s*按金额应为\s*([\d,.]+%)[，,]\s*当前写为\s*([\d,.]+%)/.exec(desc);
    if (comp234Match) {
      const nDiff = Math.abs(Number(comp234Match[2].replace(/%/g, "")) - Number(comp234Match[3].replace(/%/g, ""))).toFixed(2);
      return {
        kind: "yoy",
        summaryTitle: `完成率复算对照 · ${comp234Match[1]}`,
        headers: ["核对要素", "百分比", "页"],
        rows: [
          { label: "按金额计算完成率", value: comp234Match[2], page: yoyRef?.page ?? problem.page, refKey: yoyRef?.key, tone: "expected" },
          { label: "正文当前所写", value: comp234Match[3], page: yoyRef?.page ?? problem.page, refKey: yoyRef?.key, tone: "actual" },
        ],
        footer: {
          label: "完成率核对",
          verdictText: `相差 ${nDiff} 个百分点`,
          tone: "danger",
        },
      };
    }

    const dirConflictMatch = /同比方向矛盾[（(](.+?)[)）][：:]\s*(?:本期|本年)\s*([\d,.]+\s*(?:万元|元))[、,，]\s*(增加|减少)\s*([\d,.]+\s*(?:万元|元))[，,]\s*却写[「“]([^”」]+)[”」]/.exec(desc);
    if (dirConflictMatch) {
      return {
        kind: "yoy",
        summaryTitle: `同比增减方向矛盾 · ${dirConflictMatch[1]}`,
        headers: ["复算要素", "当前表述", "页"],
        rows: [
          { label: "本期金额及增减额", value: `${dirConflictMatch[2]}（${dirConflictMatch[3]} ${dirConflictMatch[4]}）`, page: curRef?.page ?? problem.page, refKey: curRef?.key, tone: "expected" },
          { label: "同比百分比方向", value: `却写“${dirConflictMatch[5]}”`, page: yoyRef?.page ?? problem.page, refKey: yoyRef?.key, tone: "danger" },
        ],
        footer: {
          label: "方向核对",
          verdictText: `绝对额「${dirConflictMatch[3]}」与百分比方向相反`,
          tone: "danger",
        },
      };
    }
  }

  // 1b. 预算完成率复算不一致（V33-TREND-COMPLETION-RATE）
  if (problem.ruleId === "V33-TREND-COMPLETION-RATE") {
    const ref0 = cardRefs[0];
    const zeroDenomMatch = /(?:([^\s：:]+?)年初预算完成率不成立|完成率分母为\s*0[（(](.+?)[)）])[：:]\s*(?:说明\s*([\d,.]+%)[，,]\s*表内分母为\s*0|年初预算为\s*0[^「]*[「“]([^」”]+)[”」])/.exec(desc);
    if (zeroDenomMatch) {
      const subj = (zeroDenomMatch[1] || zeroDenomMatch[2] || "").trim();
      const written = zeroDenomMatch[3] || zeroDenomMatch[4] || "完成率";
      return {
        kind: "yoy",
        summaryTitle: `预算完成率零基数核对${subj ? ` · ${subj}` : ""}`,
        headers: ["复算要素", "数值/状态", "页"],
        rows: [
          { label: `${subj}年初预算数（分母）`, value: "0.00 万元", page: ref0?.page ?? problem.page, refKey: ref0?.key },
          { label: "正文所写完成率", value: written, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
        ],
        footer: {
          label: "完成率核对",
          verdictText: `年初预算为 0，写“${written}”分母无定义`,
          tone: "danger",
        },
      };
    }
    const compMatch = /(?:年初)?预算(?:数)?\s*([\d,.]+)\s*万元[、,，]\s*支出决算\s*([\d,.]+)\s*万元[，,]\s*按声明分母复算应为\s*([\d,.]+%)[，,]\s*当前写为\s*([\d,.]+%)(?:[，,]\s*相差\s*([\d,.]+)\s*个百分点)?/.exec(desc);
    if (compMatch) {
      const [, budgetVal, actualVal, expectedPct, writtenPct, gapPct] = compMatch;
      return {
        kind: "yoy",
        summaryTitle: "预算完成率复算对照表",
        headers: ["复算要素", "金额/比例", "页"],
        rows: [
          { label: "分母（预算数）", value: `${budgetVal} 万元`, page: ref0?.page ?? problem.page, refKey: ref0?.key },
          { label: "分子（支出决算）", value: `${actualVal} 万元`, page: ref0?.page ?? problem.page, refKey: ref0?.key },
          { label: "按公式应有完成率", subLabel: `${actualVal} ÷ ${budgetVal}`, value: expectedPct, tone: "expected" },
          { label: "正文所写完成率", value: writtenPct, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
        ],
        footer: {
          label: "完成率核对",
          verdictText: gapPct ? `相差 ${gapPct} 个百分点` : "正文完成率与计算不符",
          tone: "danger",
        },
      };
    }
    const denomScopeMatch = /声明[「“]([^」”]+)[”」][，,]\s*同句仅披露([^（(]+)[（(]([\d,.]+\s*万元)[)）][，,]\s*按[^复]*复算完成率为\s*([\d,.]+%)/.exec(desc);
    if (denomScopeMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "完成率分母口径表述核对",
        headers: ["正文表述要素", "复核确认要求", "页"],
        rows: [
          { label: `分母实为 ${denomScopeMatch[2].trim()}（${denomScopeMatch[3]}）`, value: `按此算得 ${denomScopeMatch[4]}`, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "expected" },
          { label: `当前却写“${denomScopeMatch[1]}”`, value: `改写为“完成${denomScopeMatch[2].trim()}的……”或补充调整预算分母`, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
  }

  // 2. 说明章节总分不一致 / 漏填 / 合并列示 / 未细化 / 缺模板（V33-251）
  if (problem.ruleId === "V33-251" && /逐项列示的/.test(desc)) {
    const items: Array<{ label: string; sum: string; count: string; total: string; diff: string }> = [];
    const sumRe = /逐项列示的([^合计\n]+?)合计\s*([\d,.]+)\s*万元（纳入\s*(\d+)\s*项），与该部分所列[^总额\n]*?总额\s*([\d,.]+)\s*万元不一致，相差\s*(-?[\d,.]+)\s*万元/g;
    let match: RegExpExecArray | null;
    while ((match = sumRe.exec(desc)) !== null) {
      items.push({ label: match[1].trim(), sum: match[2], count: match[3], total: match[4], diff: match[5] });
    }
    if (items.length > 0) {
      const unitNote = /其中\s*\d+\s*项原文以元列示/.exec(desc)?.[0];
      const ref0 = cardRefs[0];
      const narrativeSumGroups = buildNarrativeSumGroups(problem);
      const sumPages = Array.from(
        new Set(
          (narrativeSumGroups ?? [])
            .flatMap((group) => group.items.map((item) => item.page ?? 0))
            .filter((p) => p > 0),
        ),
      ).sort((a, b) => a - b);
      const pageRangeLabel = formatNarrativePageRange(sumPages);
      const firstSumPage = sumPages[0];
      const hasIndependentSumPages =
        sumPages.length > 1 || (firstSumPage !== undefined && firstSumPage !== ref0?.page);
      if (items.length >= 2) {
        return {
          kind: "narrative_sum",
          summaryTitle: "说明正文逐项合计与本节总额对照",
          headers: ["口径", `${items[0].label}（万元）`, `${items[1].label}（万元）`],
          rows: [
            {
              label: `正文逐项相加（${items[0].count}项）`,
              value: items[0].sum,
              rightValue: items[1].sum,
              page: firstSumPage ?? ref0?.page,
              pageLabel: pageRangeLabel,
              refKey: hasIndependentSumPages ? undefined : ref0?.key,
            },
            {
              label: "本节声明总额",
              value: items[0].total,
              rightValue: items[1].total,
              page: ref0?.page,
              refKey: ref0?.key,
            },
          ],
          narrativeSumGroups,
          footer: {
            label: "总分核对",
            subLabel: "逐项相加 vs 声明总额",
            verdictText: `相差 ${items[0].diff}`,
            rightVerdictText: `相差 ${items[1].diff}`,
            tone: "danger",
          },
          footnote: unitNote ? `${unitNote}，已折算为万元后参与复算。` : undefined,
        };
      }
      const [only] = items;
      return {
        kind: "narrative_sum",
        summaryTitle: `说明正文${only.label}总分对照`,
        headers: ["项目", "金额（万元）", "页"],
        rows: [
          {
            label: `正文逐项相加（${only.count}项）`,
            value: only.sum,
            page: firstSumPage ?? ref0?.page,
            pageLabel: pageRangeLabel,
            refKey: hasIndependentSumPages ? undefined : ref0?.key,
          },
          { label: "本节声明总额", value: only.total, page: ref0?.page, refKey: ref0?.key },
        ],
        narrativeSumGroups,
        footer: {
          label: "总分核对",
          verdictText: `相差 ${only.diff} 万元`,
          tone: "danger",
        },
        footnote: unitNote ? `${unitNote}，已折算为万元后参与复算。` : undefined,
      };
    }
  }

  if (problem.ruleId === "V33-251" && /合并列示|未细化到项|未按标准模板/.test(combined)) {
    const ref0 = cardRefs[0];
    if (/未按标准模板/.test(combined)) {
      const missDetail = /[（(]([^)）]+)[)）]/.exec(desc)?.[1] ?? "缺少总预算/总决算、完成率及变动原因说明";
      return {
        kind: "text_norm",
        summaryTitle: "支出情况总体说明要素核对",
        headers: ["缺失说明要素", "整改要求", "页"],
        rows: [
          {
            label: missDetail,
            value: "补齐年初预算、支出决算总额、预算完成率及变动原因说明",
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
    const qMatch = /[：:]\s*[「“"]([^」”"]+)[」”"]/.exec(desc);
    if (qMatch) {
      const isMerged = /合并列示/.test(combined);
      return {
        kind: "text_norm",
        summaryTitle: isMerged ? "合并列示科目拆分核对" : "科目披露层级核对（未细化到“项”）",
        headers: ["说明当前写法", "规范披露要求", "页"],
        rows: [
          {
            label: `“${qMatch[1]}”`,
            value: isMerged ? "须拆分为独立“项”级条目并分别列示年初预算与支出决算" : "须列全「类 → 款 → 项」三级科目并单列对应金额",
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
  }

  if (problem.ruleId === "V33-251" && /未披露年初预算/.test(combined)) {
    const locMatch = /[「“]([^」”]+)[」”]/.exec(desc);
    const sumMatch = /已公开分项年初预算合计\s*([\d,.]+\s*万元)（纳入\s*(\d+)\s*项），与该部分所列年初预算总额\s*([\d,.]+\s*万元)相差\s*([\d,.]+\s*万元)/.exec(desc);
    const ref0 = cardRefs[0];
    if (sumMatch) {
      return {
        kind: "narrative_sum",
        summaryTitle: "项级科目漏披年初预算影响对照",
        headers: ["核对项目", "金额/位置", "页"],
        rows: [
          ...(locMatch ? [{ label: "漏披预算科目", value: locMatch[1], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" as const }] : []),
          { label: `已披露分项合计（${sumMatch[2]}项）`, value: sumMatch[1], page: ref0?.page, refKey: ref0?.key },
          { label: "本节年初预算总额", value: sumMatch[3], page: ref0?.page, refKey: ref0?.key },
        ],
        footer: {
          label: "漏披差额",
          verdictText: `相差 ${sumMatch[4]}（即未披露项预算金额）`,
          tone: "danger",
        },
      };
    }
  }

  if (problem.ruleId === "V33-251" && /漏列科目/.test(combined)) {
    const missMatch = /(?:决算|预算)表项级科目\s*(\d+)\s*个[，,]\s*说明只列\s*(\d+)\s*项[，,]\s*未见[“"]([^”"]+)[”"]/.exec(desc);
    const ref0 = cardRefs[0];
    if (missMatch) {
      return {
        kind: "text_norm",
        summaryTitle: `${budgetMode ? "预算编制说明" : "支出决算具体情况"}漏列科目核对`,
        headers: ["核对维度", "披露数量 / 缺失科目", "页"],
        rows: [
          { label: "原表项级 vs 说明项数", value: `原表 ${missMatch[1]} 个项级，说明仅列 ${missMatch[2]} 项`, page: ref0?.page ?? problem.page, refKey: ref0?.key },
          { label: "疑似漏列科目", value: missMatch[3], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
  }

  // 3. 表文金额 / 占比 / 大小比较 / 跨表 / 同文冲突对照
  const textRef = findRefByRole(problem, /原文决算金额|原文预算金额|正文|占比声明|情况说明|说明/) ?? cardRefs.find((r) => r.page >= 16);
  const tableRef = findRefByRole(problem, /原表|原始表格|final_disclosure_amount|budget_disclosure_amount|表格数据/) ?? cardRefs.find((r) => r.page < 16);

  const tableVsTextMatch = /原文\s*([\d,.]+\s*(?:万元|元))(?:折合\s*([\d,.]+\s*万元))?[，,]\s*表内\s*([\d,.]+\s*万元)(?:[，,]\s*相差\s*([\d,.]+\s*万元))?/.exec(desc);
  if (tableVsTextMatch) {
    const [, rawTextVal, convertedTextVal, tableVal, diffVal] = tableVsTextMatch;
    const computedDiff = diffVal || `${Math.abs(Number(tableVal.replace(/[,万元\s]/g, "")) - Number((convertedTextVal || rawTextVal).replace(/[,万元\s]/g, ""))).toFixed(2)} 万元`;
    return {
      kind: "table_vs_text",
      summaryTitle: `说明正文与${tableWord}数字对照`,
      headers: ["来源位置", "披露金额", "页"],
      rows: [
        {
          label: "说明正文所写",
          subLabel: convertedTextVal && convertedTextVal !== rawTextVal ? `折合 ${convertedTextVal}` : undefined,
          value: rawTextVal,
          page: textRef?.page,
          refKey: textRef?.key,
          tone: "actual",
        },
        {
          label: `${tableWord}原格金额`,
          subLabel: tableRef?.tableName,
          value: tableVal,
          page: tableRef?.page,
          refKey: tableRef?.key,
          tone: "expected",
        },
      ],
      footer: {
        label: "表文核对",
        verdictText: `相差 ${computedDiff}`,
        tone: "danger",
      },
    };
  }

  // V33-223 / 通用“说明=..., 表内/《表名》=...”
  const eqGenericMatch = /说明\s*=\s*([\d,.]+)[，,]\s*(?:《([^》]+)》|表内([^=]+?)|T([1-9]))\s*=\s*([\d,.]+)(?:\s*[（(]差额\s*=\s*(-?[\d,.]+)[)）])?/.exec(desc);
  if (eqGenericMatch) {
    const [, textVal, angleTbl, innerTbl, shortNum, tblVal, rawDiff] = eqGenericMatch;
    const shortMap = budgetMode ? BUDGET_SHORT_TABLE_NAMES : FINAL_SHORT_TABLE_NAMES;
    const tblLabel = angleTbl?.trim() || innerTbl?.trim() || (shortNum ? shortMap[shortNum] : tableWord);
    const diffStr = rawDiff || Math.abs(Number(textVal.replace(/,/g, "")) - Number(tblVal.replace(/,/g, ""))).toFixed(2);
    return {
      kind: "table_vs_text",
      summaryTitle: `说明正文与${tableWord}金额对照`,
      headers: ["来源位置", "披露金额", "页"],
      rows: [
        { label: "说明正文所写", value: `${textVal} 万元`, page: textRef?.page ?? problem.page, refKey: textRef?.key, tone: "actual" },
        { label: `原表（${tblLabel}）`, value: `${tblVal} 万元`, page: tableRef?.page, refKey: tableRef?.key, tone: "expected" },
      ],
      footer: {
        label: "表文核对",
        verdictText: `相差 ${diffStr} 万元`,
        tone: "danger",
      },
    };
  }

  // V33-106：一般公共预算财拨支出合计(A)与总体情况说明数字(B)不一致，或 208占比：表格计算X，文本Y
  const v106Match = /一般公共预算财拨支出合计\(([\d,.]+)\)与总体情况说明数字\(([\d,.]+)\)不一致/.exec(desc);
  if (v106Match) {
    const diffStr = Math.abs(Number(v106Match[1].replace(/,/g, "")) - Number(v106Match[2].replace(/,/g, ""))).toFixed(2);
    return {
      kind: "table_vs_text",
      summaryTitle: `表内合计与总体情况说明金额对照`,
      headers: ["来源位置", "金额（万元）", "页"],
      rows: [
        { label: `${tableWord}财拨支出合计`, value: `${v106Match[1]} 万元`, page: cardRefs[0]?.page ?? problem.page, refKey: cardRefs[0]?.key, tone: "expected" },
        { label: "总体情况说明所写数字", value: `${v106Match[2]} 万元`, page: cardRefs[1]?.page ?? textRef?.page, refKey: cardRefs[1]?.key ?? textRef?.key, tone: "actual" },
      ],
      footer: {
        label: "表文核对",
        verdictText: `相差 ${diffStr} 万元`,
        tone: "danger",
      },
    };
  }
  const tblCalcVsTextMatch = /表格计算\s*([\d,.]+%?)[，,]\s*文本\s*([\d,.]+%?)/.exec(desc);
  if (tblCalcVsTextMatch) {
    const isPct = tblCalcVsTextMatch[1].includes("%") || tblCalcVsTextMatch[2].includes("%");
    const d = Math.abs(Number(tblCalcVsTextMatch[1].replace(/[%万元,\s]/g, "")) - Number(tblCalcVsTextMatch[2].replace(/[%万元,\s]/g, ""))).toFixed(2);
    return {
      kind: "table_vs_text",
      summaryTitle: isPct ? "占比表算与正文对照" : "表格计算与正文对照",
      headers: ["来源", isPct ? "占比" : "金额（万元）", "页"],
      rows: [
        { label: "说明正文所写", value: tblCalcVsTextMatch[2], page: textRef?.page ?? cardRefs[1]?.page ?? problem.page, refKey: textRef?.key ?? cardRefs[1]?.key, tone: "actual" },
        { label: `按${tableWord}实际计算`, value: tblCalcVsTextMatch[1], page: tableRef?.page ?? cardRefs[0]?.page, refKey: tableRef?.key ?? cardRefs[0]?.key, tone: "expected" },
      ],
      footer: {
        label: "表文核对",
        verdictText: `相差 ${d} ${isPct ? "个百分点" : "万元"}`,
        tone: "danger",
      },
    };
  }

  // 无 cell refs 时从文本兜底抽取：表内合计X，分项之和Y，差额Z（如 V33-117 / V33-243）
  const plainSumTextMatch = /表内合计\s*([\d,.]+\s*万元)[，,]\s*分项之和\s*([\d,.]+\s*万元)[，,]\s*差额\s*(-?[\d,.]+\s*万元)/.exec(desc);
  if (plainSumTextMatch) {
    const ref0 = cardRefs[0];
    return {
      kind: "narrative_sum",
      summaryTitle: "合计与分项之和对照",
      headers: ["核对项目", "金额", "页"],
      rows: [
        { label: "分项明细相加", value: plainSumTextMatch[2], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "expected" },
        { label: "表内合计所填", value: plainSumTextMatch[1], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
      ],
      footer: {
        label: "合计数核对",
        verdictText: `相差 ${plainSumTextMatch[3]}`,
        tone: "danger",
      },
    };
  }

  // V33-108：三公经费年初预算表文差异
  const v108Match = /说明第?\s*(\d+)\s*页写年初预算为\s*([\d,.]+\s*万元)[，,]\s*三公表第?\s*(\d+)\s*页[“"]?预算数[”"]?列示\s*([\d,.]+\s*万元)[，,]\s*相差\s*([\d,.]+\s*万元)/.exec(desc);
  if (v108Match) {
    return {
      kind: "table_vs_text",
      summaryTitle: "三公经费年初预算表文金额对照",
      headers: ["来源位置", "预算数", "页"],
      rows: [
        { label: "三公说明所写年初预算", value: v108Match[2], page: Number(v108Match[1]) || textRef?.page, refKey: cardRefs[0]?.key, tone: "actual" },
        { label: "三公表“预算数”列", value: v108Match[4], page: Number(v108Match[3]) || tableRef?.page, refKey: cardRefs[1]?.key, tone: "expected" },
      ],
      footer: {
        label: "预算口径核对",
        verdictText: `相差 ${v108Match[5]}`,
        tone: "danger",
      },
    };
  }

  // V33-252：财政拨款总表“政府性基金/国有资本”列 vs 对应基金/国资表本年支出合计
  const v252Match = /([^，,“"]+?)[“"]([^”"]+)[”"]列本年支出合计\s*([\d,.]+\s*万元)[，,]\s*与《([^》]+)》本年支出合计\s*([\d,.]+\s*万元)不一致[，,]\s*相差\s*([\d,.]+\s*万元)/.exec(desc);
  if (v252Match) {
    return {
      kind: "table_vs_text",
      summaryTitle: "跨表基金/国资支出合计对照",
      headers: ["来源表格及列", "本年支出合计", "页"],
      rows: [
        { label: `${v252Match[1].trim()}「${v252Match[2]}」列`, value: v252Match[3], page: cardRefs[0]?.page ?? problem.page, refKey: cardRefs[0]?.key, tone: "actual" },
        { label: `《${v252Match[4]}》合计`, value: v252Match[5], page: cardRefs[1]?.page, refKey: cardRefs[1]?.key, tone: "expected" },
      ],
      footer: {
        label: "跨表核对",
        verdictText: `相差 ${v252Match[6]}`,
        tone: "danger",
      },
    };
  }

  // V33-TXT-FUND-DETAIL：基金/国资决算表与对应说明表文金额或名称不一致
  if (problem.ruleId === "V33-TXT-FUND-DETAIL") {
    const fundAmtMatch = /在《([^》]+)》（第\s*(\d+)\s*页[^）]*）列示\s*([\d,.]+\s*万元)[，,]\s*但[「“]([^」”]+)[」”][^列\n]*?(?:列示|写为)?\s*([\d,.]+\s*万元)/.exec(desc);
    if (fundAmtMatch) {
      const d = Math.abs(Number(fundAmtMatch[3].replace(/[,万元\s]/g, "")) - Number(fundAmtMatch[5].replace(/[,万元\s]/g, ""))).toFixed(2);
      return {
        kind: "table_vs_text",
        summaryTitle: "基金/国资表与对应情况说明金额对照",
        headers: ["来源位置", "金额", "页"],
        rows: [
          { label: `《${fundAmtMatch[1]}》`, value: fundAmtMatch[3], page: Number(fundAmtMatch[2]) || cardRefs[0]?.page, refKey: cardRefs[0]?.key, tone: "expected" },
          { label: `「${fundAmtMatch[4]}」说明`, value: fundAmtMatch[5], page: cardRefs[1]?.page ?? problem.page, refKey: cardRefs[1]?.key, tone: "actual" },
        ],
        footer: {
          label: "表文核对",
          verdictText: `相差 ${d} 万元`,
          tone: "danger",
        },
      };
    }
    const fundNameMatch = /说明([类款项]+)级科目名称与表内不一致（([\d-]+)）[：:]\s*表格[“"]([^”"]+)[”"][，,]\s*说明[“"]([^”"]+)[”"]/.exec(desc);
    if (fundNameMatch) {
      return {
        kind: "subject_name",
        summaryTitle: `基金/国资科目名称对照（${fundNameMatch[1]}级 ${fundNameMatch[2]}）`,
        headers: ["来源位置", "科目名称", "页"],
        rows: [
          { label: "说明正文所写", value: fundNameMatch[4], page: cardRefs[1]?.page ?? problem.page, refKey: cardRefs[1]?.key, tone: "actual" },
          { label: `${tableWord}规范名称`, value: fundNameMatch[3], page: cardRefs[0]?.page, refKey: cardRefs[0]?.key, tone: "expected" },
        ],
        footer: {
          label: "名称核对",
          verdictText: `与${tableWord}法定科目名称不一致`,
          tone: "warning",
        },
      };
    }
  }

  // CMM-004：同一科目在收入决算表与支出决算表金额差异较大
  const cmm004Match = /同一科目在收入(?:决算|预算)表与支出(?:决算|预算)表金额差异较大[（(]([^)）]+)[)）][：:]\s*收入\s*([\d,.]+\s*万元)[、,，]\s*支出\s*([\d,.]+\s*万元)[，,]\s*相差\s*([\d,.]+\s*万元)/.exec(desc);
  if (cmm004Match) {
    return {
      kind: "table_vs_text",
      summaryTitle: `同科目收支差额对照 · ${cmm004Match[1]}`,
      headers: ["来源表格", "列示金额", "页"],
      rows: [
        { label: `《${budgetMode ? "收入预算总表" : "收入决算表"}》`, value: cmm004Match[2], page: cardRefs[0]?.page, refKey: cardRefs[0]?.key },
        { label: `《${budgetMode ? "支出预算总表" : "支出决算表"}》`, value: cmm004Match[3], page: cardRefs[1]?.page, refKey: cardRefs[1]?.key },
      ],
      footer: {
        label: "收支差额核对",
        subLabel: "大额差异需确认结转结余",
        verdictText: `相差 ${cmm004Match[4]}`,
        tone: "warning",
      },
    };
  }

  // V33-235：同条说明前后金额不一致
  const v235Match = /同条(?:决算|预算)?说明前后金额不一致[（(](.+?)[)）][：:]\s*条目开头\s*=\s*([\d,.]+\s*(?:万元|元))[，,]\s*[“"]([^”"]+)[”"]\s*=\s*([\d,.]+\s*(?:万元|元))/.exec(desc);
  if (v235Match) {
    const d = Math.abs(Number(v235Match[2].replace(/[,万元\s]/g, "")) - Number(v235Match[4].replace(/[,万元\s]/g, ""))).toFixed(2);
    const ref0 = cardRefs[0];
    return {
      kind: "table_vs_text",
      summaryTitle: `同条说明前后金额对照 · ${v235Match[1]}`,
      headers: ["说明位置", "披露金额", "页"],
      rows: [
        { label: "条目开头金额", value: v235Match[2], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
        { label: `后续“${v235Match[3]}”`, value: v235Match[4], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
      ],
      footer: {
        label: "同条自洽核对",
        verdictText: `前后相差 ${d} 万元`,
        tone: "danger",
      },
    };
  }

  // V33-NARRATIVE-INDICATOR-REPEAT：文内同一指标重复披露金额不一致
  const repeatIndMatch = /文内同一指标重复披露不一致[（(](.+?)[)）][：:]\s*第\s*(\d+)\s*页披露\s*([\d,.]+\s*(?:万元|元))[，,]\s*第\s*(\d+)\s*页披露\s*([\d,.]+\s*(?:万元|元))[，,]\s*相差\s*([\d,.]+\s*(?:万元|元))/.exec(desc);
  if (repeatIndMatch) {
    return {
      kind: "table_vs_text",
      summaryTitle: `同口径指标两处披露对照 · ${repeatIndMatch[1]}`,
      headers: ["披露位置", "披露金额", "页"],
      rows: [
        { label: "第一处披露", value: repeatIndMatch[3], page: Number(repeatIndMatch[2]) || cardRefs[0]?.page, refKey: cardRefs[0]?.key, tone: "actual" },
        { label: "第二处披露", value: repeatIndMatch[5], page: Number(repeatIndMatch[4]) || cardRefs[1]?.page, refKey: cardRefs[1]?.key, tone: "actual" },
      ],
      footer: {
        label: "同文重复披露核对",
        verdictText: `相差 ${repeatIndMatch[6]}`,
        tone: "danger",
      },
    };
  }

  const sanGongEconMatch = /在基本支出经济分类表列示\s*([\d,.]+\s*万元).*?[，,]\s*大于三公经费(?:支出)?(?:决算|预算)表.*?(?:决算|预算)数\s*([\d,.]+\s*万元)[，,]\s*差额\s*([\d,.]+\s*万元)/.exec(desc);
  if (sanGongEconMatch) {
    return {
      kind: "table_vs_text",
      summaryTitle: "基本支出经济分类表 vs 三公经费表跨表核对",
      headers: ["来源表格", `列示${budgetMode ? "预算" : "决算"}数`, "页"],
      rows: [
        { label: "基本支出经济分类表", value: sanGongEconMatch[1], page: cardRefs[0]?.page ?? problem.page, refKey: cardRefs[0]?.key, tone: "actual" },
        { label: `三公经费${budgetMode ? "预算表" : "支出决算表"}`, value: sanGongEconMatch[2], page: cardRefs[1]?.page, refKey: cardRefs[1]?.key, tone: "expected" },
      ],
      footer: {
        label: "跨表核对",
        verdictText: `明细超三公口径 ${sanGongEconMatch[3]}`,
        tone: "danger",
      },
    };
  }

  const formulaTableCheckMatch = /不成立[：:]\s*表内\s*([\d,.]+\s*万元)[，,]\s*复算\s*(-?[\d,.]+\s*万元)[，,]\s*差额\s*(-?[\d,.]+\s*万元)/.exec(desc);
  if (formulaTableCheckMatch) {
    const ref0 = cardRefs[0];
    return {
      kind: "table_vs_text",
      summaryTitle: "表内总计公式复算对照",
      headers: ["项目", "金额", "页"],
      rows: [
        { label: "表内总计所填", value: formulaTableCheckMatch[1], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
        { label: "按公式复算应为", value: formulaTableCheckMatch[2], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "expected" },
      ],
      footer: {
        label: "公式核对",
        verdictText: `相差 ${formulaTableCheckMatch[3]}`,
        tone: "danger",
      },
    };
  }

  // V33-200/201/203：跨表“《表A》=X, 《表B》=Y” 或 “T3=X, T4=Y”
  const crossAngleTblMatch = /《([^》]+)》=([\d,.]+)[，,]\s*《([^》]+)》=([\d,.]+)/.exec(desc);
  if (crossAngleTblMatch) {
    const d = Math.abs(Number(crossAngleTblMatch[2].replace(/,/g, "")) - Number(crossAngleTblMatch[4].replace(/,/g, ""))).toFixed(2);
    return {
      kind: "table_vs_text",
      summaryTitle: "跨表同口径金额对照",
      headers: ["来源表格", "金额（万元）", "页"],
      rows: [
        { label: `《${crossAngleTblMatch[1]}》`, value: `${crossAngleTblMatch[2]} 万元`, page: cardRefs[0]?.page, refKey: cardRefs[0]?.key },
        { label: `《${crossAngleTblMatch[3]}》`, value: `${crossAngleTblMatch[4]} 万元`, page: cardRefs[1]?.page, refKey: cardRefs[1]?.key },
      ],
      footer: {
        label: "跨表核对",
        verdictText: `相差 ${d} 万元`,
        tone: "danger",
      },
    };
  }

  const crossTblMatch = /T([1-9])=([\d,.]+)[，,]\s*T([1-9])=([\d,.]+)/.exec(desc);
  if (crossTblMatch) {
    const tblNames = budgetMode ? BUDGET_SHORT_TABLE_NAMES : FINAL_SHORT_TABLE_NAMES;
    const d = Math.abs(Number(crossTblMatch[2].replace(/,/g, "")) - Number(crossTblMatch[4].replace(/,/g, ""))).toFixed(2);
    return {
      kind: "table_vs_text",
      summaryTitle: "跨表同口径金额对照",
      headers: ["来源表格", "金额（万元）", "页"],
      rows: [
        { label: tblNames[crossTblMatch[1]] ? `《${tblNames[crossTblMatch[1]]}》` : `表${crossTblMatch[1]}`, value: `${crossTblMatch[2]} 万元`, page: cardRefs[0]?.page, refKey: cardRefs[0]?.key },
        { label: tblNames[crossTblMatch[3]] ? `《${tblNames[crossTblMatch[3]]}》` : `表${crossTblMatch[3]}`, value: `${crossTblMatch[4]} 万元`, page: cardRefs[1]?.page, refKey: cardRefs[1]?.key },
      ],
      footer: {
        label: "跨表核对",
        verdictText: `相差 ${d} 万元`,
        tone: "danger",
      },
    };
  }

  // V33-115 / V33-214 / V33-240 平衡错误：X(123.45) ≠ Y(67.89)
  const neqPairMatch = /([^：:\n]+?)\((-?[\d,.]+)\)\s*[≠!=]+\s*([^(\n]+?)\((-?[\d,.]+)\)/.exec(desc);
  if (neqPairMatch && !/表(?:算)?\s*[\d,.]/.test(desc)) {
    const v1 = Number(neqPairMatch[2].replace(/,/g, ""));
    const v2 = Number(neqPairMatch[4].replace(/,/g, ""));
    const d = Number.isFinite(v1) && Number.isFinite(v2) ? Math.abs(v1 - v2).toFixed(2) : "";
    return {
      kind: "table_vs_text",
      summaryTitle: "表内平衡 / 汇总核对对照",
      headers: ["核对侧", "金额（万元）", "页"],
      rows: [
        { label: neqPairMatch[1].trim(), value: `${neqPairMatch[2]} 万元`, page: cardRefs[0]?.page ?? problem.page, refKey: cardRefs[0]?.key, tone: "actual" },
        { label: neqPairMatch[3].trim(), value: `${neqPairMatch[4]} 万元`, page: cardRefs[1]?.page ?? cardRefs[0]?.page ?? problem.page, refKey: cardRefs[1]?.key ?? cardRefs[0]?.key, tone: "expected" },
      ],
      footer: {
        label: "平衡核对",
        verdictText: d ? `相差 ${d} 万元` : "两侧金额不平衡",
        tone: "danger",
      },
    };
  }

  // V33-240 / V33-241 明细行整体左/右错一列（优先读取结构化 location.column_shift，兼顾纯文本回退）
  if (isColumnShiftIssue(problem)) {
    const cs = problem.columnShift;
    const dir = cs?.direction ?? (/右错一列/.test(combined) ? "right" : "left");
    const dirZh = dir === "right" ? "右" : "左";
    const fixDir = dir === "right" ? "左" : "右";
    const ref0 = cardRefs[0];
    const pairs =
      cs?.pairs && cs.pairs.length > 0
        ? cs.pairs.map((p) => ({
            detailLabel: p.detailLabel,
            detailSum: p.detailSum || p.total,
            totalLabel: p.totalLabel,
          }))
        : Array.from(
            desc.matchAll(/明细「([^」]+)」列之和\s*([\d,.]+)\s*万元\s*=\s*合计行「([^」]+)」列\s*([\d,.]+)\s*万元/g),
          ).map((m) => ({
            detailLabel: m[1],
            detailSum: m[2],
            totalLabel: m[3],
          }));
    if (pairs.length > 0) {
      const missingMatch = /漏印[「“]([^」”]+)[」”]列/.exec(desc);
      const blankMatch = /明细行「([^」]+)」列全部空白/.exec(desc);
      const rowsMatch = /(\d+)\s*行明细中\s*(\d+)\s*行/.exec(desc);
      const missingLabel = cs?.missingLabel || missingMatch?.[1] || pairs[0].detailLabel;
      const blankLabel = cs?.blankLabel || blankMatch?.[1];
      const rowsChecked = cs?.rowsChecked ?? (rowsMatch ? Number(rowsMatch[1]) : undefined);
      const rowsMismatched = cs?.rowsMismatched ?? (rowsMatch ? Number(rowsMatch[2]) : undefined);
      const leadParts = [
        `本表第 1 行「合计」列位正常，但下方${rowsChecked ? ` ${rowsChecked} 行` : ""}科目明细行在制表时疑似漏印「${missingLabel}」列，导致右侧各列整行向${dirZh}错移 1 列`,
        blankLabel ? `，最右侧「${blankLabel}」列整列为空` : "",
        rowsChecked && rowsMismatched ? `（${rowsChecked} 行中 ${rowsMismatched} 行横向求和均不平）` : "",
        "。",
      ];
      return {
        kind: "column_shift",
        summaryTitle: "明细行错列移位对照（原表错填列 → 实际应属列）",
        leadSummary: leadParts.join(""),
        headers: ["原表错填列", "明细加总（万元）", "实际应属列（同合计行）", "错位"],
        rows: pairs.map((p) => {
          const isNonZero = Math.abs(Number(String(p.detailSum).replace(/,/g, ""))) > 0.005;
          return {
            label: p.detailLabel,
            value: formatExpenditureAmount(p.detailSum),
            rightValue: p.totalLabel,
            badgeText: `${dir === "left" ? "←" : "→"} ${dirZh}错 1 列`,
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: isNonZero ? ("danger" as const) : ("normal" as const),
          };
        }),
        footer: {
          label: "列对齐核对",
          verdictText: `整行向${dirZh}错移 1 列，请整体向${fixDir}移回对应列位`,
          tone: "danger",
        },
        footnote: blankLabel
          ? `注：明细行「${blankLabel}」列全部空白，进一步印证原表明细数据向${dirZh}串列 1 格。`
          : undefined,
      };
    }
  }

  // V33-224 占比分母为0 或 无三公声明与实际支出冲突
  if (problem.ruleId === "V33-224") {
    const zeroRatioMatch = /说明\s*([\d,.]+%)[，,]\s*表内分母为\s*0/.exec(desc);
    const ref0 = cardRefs[0];
    if (zeroRatioMatch) {
      return {
        kind: "table_vs_text",
        summaryTitle: "三公经费占比零分母核对",
        headers: ["核对要素", "当前数值", "页"],
        rows: [
          { label: "三公表合计金额（分母）", value: "0.00 万元", page: cardRefs[1]?.page ?? ref0?.page, refKey: cardRefs[1]?.key, tone: "expected" },
          { label: "正文所写占比", value: zeroRatioMatch[1], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
        ],
        footer: {
          label: "占比核对",
          verdictText: `分母为 0，写“${zeroRatioMatch[1]}”无数学定义`,
          tone: "danger",
        },
      };
    }
    const zeroDeclMatch = /说明声明[“"]([^”"]+)[”"][，,]\s*但同文披露三公支出\s*([\d,.]+\s*万元)/.exec(desc);
    if (zeroDeclMatch) {
      return {
        kind: "table_vs_text",
        summaryTitle: "三公经费“无支出”声明与实际发生额对照",
        headers: ["来源表述", "金额/内容", "页"],
        rows: [
          { label: "说明残留声明", value: `“${zeroDeclMatch[1]}”`, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
          { label: "实际列示三公支出", value: zeroDeclMatch[2], page: cardRefs[1]?.page, refKey: cardRefs[1]?.key, tone: "expected" },
        ],
        footer: {
          label: "一致性核对",
          verdictText: "存在三公支出却残留“无三公经费”模板句",
          tone: "danger",
        },
      };
    }
  }

  // CMM-020 并列占比合计 ≠ 100%
  const cmm020Match = /并列列示的各项占比合计为\s*([\d,.]+)%\s*[，,]\s*应为\s*100%(?:[（(]([^)）]+)[)）])?/.exec(desc);
  if (cmm020Match) {
    const pctNum = Number(cmm020Match[1].replace(/,/g, ""));
    const diffPct = Number.isFinite(pctNum) ? Math.abs(100 - pctNum).toFixed(2) : "";
    const ref0 = cardRefs[0];
    return {
      kind: "narrative_sum",
      summaryTitle: "并列各项占比加总核对",
      headers: ["核对项目", "占比合计", "页"],
      rows: [
        { label: "正文并列各项占比之和", subLabel: cmm020Match[2], value: `${cmm020Match[1]}%`, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
        { label: "完整构成总占比应为", value: "100.00%", tone: "expected" },
      ],
      footer: {
        label: "占比加总核对",
        verdictText: diffPct ? `相差 ${diffPct} 个百分点` : "并列占比合计不等于 100%",
        tone: "danger",
      },
    };
  }

  const ratioFormulaMatch = /([\d,.]+万元\s*÷\s*[\d,.]+万元\s*=\s*[\d,.]+%)[，,]\s*正文写\s*([\d,.]+%)/.exec(desc)
    || /原文\s*([\d,.]+%)[，,]\s*表内\s*([\d,.]+÷[\d,.]+×100=[\d,.]+%)/.exec(desc)
    || /说明\s*([\d,.]+%)[，,]\s*表内\s*([\d,.]+÷[\d,.]+×100=[\d,.]+%)/.exec(desc);
  if (ratioFormulaMatch) {
    const isOrigFirst = /^(?:原文|说明)/.test(ratioFormulaMatch[0]);
    const textPct = isOrigFirst ? ratioFormulaMatch[1] : ratioFormulaMatch[2];
    const tableExpr = isOrigFirst ? ratioFormulaMatch[2] : ratioFormulaMatch[1];
    return {
      kind: "table_vs_text",
      summaryTitle: "占比正文与表格复算对照",
      headers: ["来源", "占比数值/算式", "页"],
      rows: [
        { label: "说明正文所写占比", value: textPct, page: textRef?.page ?? problem.page, refKey: textRef?.key, tone: "actual" },
        { label: "按表格分子分母重算", value: tableExpr, page: tableRef?.page, refKey: tableRef?.key, tone: "expected" },
      ],
      footer: {
        label: "占比核对",
        verdictText: "正文占比与表算不一致",
        tone: "danger",
      },
    };
  }

  const pctDiffMatch = /表(?:算)?\s*([\d,.]+%?)\s*[≠!=]+\s*文本\s*([\d,.]+%?)/.exec(desc);
  if (pctDiffMatch) {
    const isPct = pctDiffMatch[1].includes("%") || pctDiffMatch[2].includes("%");
    const n1 = Number(pctDiffMatch[1].replace(/[%万元,\s]/g, ""));
    const n2 = Number(pctDiffMatch[2].replace(/[%万元,\s]/g, ""));
    const diffStr = Number.isFinite(n1) && Number.isFinite(n2)
      ? `相差 ${Math.abs(n1 - n2).toFixed(2)} ${isPct ? "个百分点" : "万元"}`
      : "表算与文本不一致";
    return {
      kind: "table_vs_text",
      summaryTitle: isPct ? "占比表算与文本对照" : "表内金额与正文对照",
      headers: ["来源", isPct ? "占比" : "金额（万元）", "页"],
      rows: [
        { label: "说明文本所写", value: pctDiffMatch[2], page: textRef?.page ?? problem.page, refKey: textRef?.key, tone: "actual" },
        { label: "原表计算结果", value: pctDiffMatch[1], page: tableRef?.page, refKey: tableRef?.key, tone: "expected" },
      ],
      footer: {
        label: "表文核对",
        verdictText: diffStr,
        tone: "danger",
      },
    };
  }

  const compareMatch = /预算数\s*([\d,.]+)[，,]\s*决算数\s*([\d,.]+)[，,]\s*实际(大于|小于|等于)[，,]\s*但文本表述为(大于|小于|等于)/.exec(desc);
  if (compareMatch) {
    return {
      kind: "table_vs_text",
      summaryTitle: "预算与决算大小关系对照",
      headers: ["核对维度", "数值/结论", "页"],
      rows: [
        { label: "原表预算数 / 决算数", value: `${compareMatch[1]} vs ${compareMatch[2]}（实际${compareMatch[3]}）`, page: tableRef?.page, refKey: tableRef?.key, tone: "expected" },
        { label: "正文文字表述", value: `写为“${compareMatch[4]}”`, page: textRef?.page ?? problem.page, refKey: textRef?.key, tone: "actual" },
      ],
      footer: {
        label: "逻辑核对",
        verdictText: "文字描述大小方向与表格相反",
        tone: "danger",
      },
    };
  }

  const cmm024Match = /总额\s*([\d,.]+\s*万元)[，,]\s*所列分项（([^）]+)）合计\s*([\d,.]+\s*万元)[，,]\s*相差\s*([\d,.]+\s*万元)/.exec(desc);
  if (cmm024Match) {
    const ref0 = cardRefs[0];
    return {
      kind: "narrative_sum",
      summaryTitle: "正文总分构成加总对照",
      headers: ["项目", "金额", "页"],
      rows: [
        { label: "正文所列分项合计", subLabel: cmm024Match[2], value: cmm024Match[3], page: ref0?.page ?? problem.page, refKey: ref0?.key },
        { label: "正文声明总额", value: cmm024Match[1], page: ref0?.page ?? problem.page, refKey: ref0?.key },
      ],
      footer: {
        label: "总分核对",
        verdictText: `相差 ${cmm024Match[4]}`,
        tone: "danger",
      },
    };
  }

  const textHorizMatch = /([^\s(（:：]+)\(([\d,.]+)\)\s*[≠!=]+\s*各来源之和\(([\d,.]+)\)[，,]\s*差额\s*=\s*([\d,.]+)/.exec(desc);
  if (textHorizMatch) {
    const ref0 = cardRefs[0];
    const detailText = /明细[：:]\s*([^\n。]+)/.exec(desc)?.[1];
    return {
      kind: "narrative_sum",
      summaryTitle: "表内横向求和复算对照",
      headers: ["项目", "金额（万元）", "页"],
      rows: [
        { label: "各来源分项之和", subLabel: detailText, value: textHorizMatch[3], page: ref0?.page ?? problem.page, refKey: ref0?.key },
        { label: `原表${textHorizMatch[1]}`, value: textHorizMatch[2], page: ref0?.page ?? problem.page, refKey: ref0?.key },
      ],
      footer: {
        label: "横向核对",
        verdictText: `相差 ${textHorizMatch[4]} 万元`,
        tone: "danger",
      },
    };
  }

  // 4. CMM-022 同表科目编码重复 / 经济分类编码错类
  if (problem.ruleId === "CMM-022") {
    const ref0 = cardRefs[0];
    const dupCodeMatch = /同一张表内科目编码重复[：:]\s*[“"](\d+)[”"]同时对应[“"]([^”"]+)[”"]与[“"]([^”"]+)[”"]/.exec(desc);
    if (dupCodeMatch) {
      return {
        kind: "subject_name",
        summaryTitle: `同表科目编码重复对照 · 编码 ${dupCodeMatch[1]}`,
        headers: ["冲突位置", "科目编码及名称", "页"],
        rows: [
          { label: "重复条目 1", value: `${dupCodeMatch[1]} ${dupCodeMatch[2]}`, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
          { label: "重复条目 2", value: `${dupCodeMatch[1]} ${dupCodeMatch[3]}`, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
        footer: {
          label: "编码唯一性核对",
          verdictText: `同一编码 ${dupCodeMatch[1]} 对应不同业务科目`,
          tone: "danger",
        },
      };
    }
    const wrongClassMatch = /经济分类科目编码类别与名称不匹配[：:]\s*[“"]([^”"]+)[”"]属于[“"](\d+)[”"]类(?:（如\s*([^）]+)）)?/.exec(desc);
    if (wrongClassMatch) {
      return {
        kind: "subject_name",
        summaryTitle: "经济分类科目编码类别对照",
        headers: ["原表当前填写", "法定编码类别", "页"],
        rows: [
          {
            label: `“${wrongClassMatch[1]}”`,
            value: `应属 ${wrongClassMatch[2]} 类${wrongClassMatch[3] ? `（如 ${wrongClassMatch[3]}）` : ""}`,
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
  }

  // 4b. 科目名称 / 表名 / 目录 / 单位名称规范对照
  if (problem.ruleId === "V33-227" || problem.ruleId === "BUD-109" || problem.ruleId === "CMM-017" || (problem.expectedName && problem.actualName)) {
    const expectedName =
      problem.expectedName
      || /全文规范全称为[“"]([^”"]+)[”"]/.exec(desc)?.[1]
      || /表格[“"]([^”"]+)[”"]/.exec(desc)?.[1]
      || "";
    const actualName =
      problem.actualName
      || /此处写作[“"]([^”"]+)[”"]/.exec(desc)?.[1]
      || /说明[“"]([^”"]+)[”"]/.exec(desc)?.[1]
      || "";
    if (expectedName && actualName) {
      const isOrg = problem.ruleId === "CMM-017";
      const nameTextRef = isOrg ? cardRefs[0] : (findRefByRole(problem, /功能分类说明|正文具体情况/) ?? cardRefs[0]);
      const nameTableRef = isOrg ? cardRefs[1] : (findRefByRole(problem, /原表科目/) ?? cardRefs[1]);
      return {
        kind: "subject_name",
        summaryTitle: isOrg ? "单位名称规范全称对照" : `表文科目名称对照${problem.codeLevel ? `（${problem.codeLevel}）` : ""}`,
        headers: ["来源位置", isOrg ? "单位名称" : "科目名称", "页"],
        rows: [
          { label: isOrg ? "当前正文写法" : "说明正文所写", value: actualName, page: nameTextRef?.page ?? problem.page, refKey: nameTextRef?.key, tone: "actual" },
          { label: isOrg ? "封面规范全称" : `${tableWord}规范名称`, value: expectedName, page: nameTableRef?.page, refKey: nameTableRef?.key, tone: "expected" },
        ],
        footer: {
          label: "名称核对",
          verdictText: isOrg ? "与封面规范全称不一致" : `与${tableWord}法定科目名称不一致`,
          tone: "warning",
        },
      };
    }
  }

  if (problem.ruleId === "CMM-013") {
    const tocMatch = /目录为[“"](.+?)[”"][，,]\s*正文(?:第\s*(\d+)\s*页)?为[“"](.+?)[”"][）)。]?$/.exec(desc);
    if (tocMatch) {
      return {
        kind: "subject_name",
        summaryTitle: "目录标题与正文标题逐字对照",
        headers: ["位置", "标题文字", "页"],
        rows: [
          { label: "目录标题", value: tocMatch[1], page: cardRefs[0]?.page, refKey: cardRefs[0]?.key, tone: "expected" },
          { label: "正文标题", value: tocMatch[3], page: Number(tocMatch[2]) || problem.page, refKey: cardRefs[1]?.key, tone: "actual" },
        ],
        footer: {
          label: "目录正文核对",
          verdictText: "目录与正文标题不一致",
          tone: "warning",
        },
      };
    }
    const missPartMatch = /正文标题缺少[“"]([^”"]+)[”"]字样[：:]\s*目录为[“"](.+?)[”"][，,]\s*正文第\s*(\d+)\s*页标题未写/.exec(desc);
    if (missPartMatch) {
      return {
        kind: "subject_name",
        summaryTitle: "目录与正文标题“第X部分”对照",
        headers: ["位置", "当前写法 / 缺失字样", "页"],
        rows: [
          { label: "目录规范标题", value: missPartMatch[2], page: cardRefs[0]?.page, refKey: cardRefs[0]?.key, tone: "expected" },
          { label: "正文标题现状", value: `未写“${missPartMatch[1]}”字样`, page: Number(missPartMatch[3]) || problem.page, refKey: cardRefs[1]?.key, tone: "actual" },
        ],
        footer: {
          label: "标题前缀核对",
          verdictText: `正文须补写“${missPartMatch[1]}”`,
          tone: "warning",
        },
      };
    }
    const orderMatch = /目录条目[“"](.+?)[”"]在正文中出现在前序条目之前/.exec(desc);
    if (orderMatch) {
      const ref0 = cardRefs[0];
      return {
        kind: "text_norm",
        summaryTitle: "目录与正文顺序核对",
        headers: ["错序条目", "核对处理建议", "页"],
        rows: [
          { label: orderMatch[1], value: "调整正文顺序与目录顺次逐项保持一致", page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
  }

  if (problem.ruleId === "CMM-021") {
    const ref0 = cardRefs[0];
    const tblMatch = /[“"]([^”"]+)[”"]应为[“"]([^”"]+)[”"]/.exec(desc);
    if (tblMatch) {
      return {
        kind: "subject_name",
        summaryTitle: "表格名称规范对照",
        headers: ["原表当前表名", "规范标准表名", "页"],
        rows: [
          { label: tblMatch[1], value: tblMatch[2], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
    const missTplMatch = /缺少经审核的模板要求标题[：:]\s*[“"]([^”"]+)[”"]/.exec(desc);
    if (missTplMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "必备模板标题缺失核对",
        headers: ["应有模板标题", "核对补充方式", "页"],
        rows: [
          { label: missTplMatch[1], value: "对照标准公开模板补全该部分或表格标题", page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
  }

  // 5. 三公经费数量要素 / 披露完整性（V33-SG-COMPLETION / V33-246 / V33-245）
  if (problem.ruleId === "V33-SG-COMPLETION" || problem.ruleId === "V33-246") {
    const sgQtyMatch = /([\u4e00-\u9fff（）]+?)(?:决算|预算)数\s*([\d,.]+\s*万元)[，,]\s*但三公经费说明(未披露[^。]+)/.exec(desc);
    const ref0 = cardRefs[0];
    if (sgQtyMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "三公经费数量要素披露核对",
        headers: ["核对要素", "当前披露状态", "页"],
        rows: [
          { label: "已披露金额条件", value: `${sgQtyMatch[1]} ${sgQtyMatch[2]}（> 0）`, page: ref0?.page ?? problem.page, refKey: ref0?.key },
          { label: "说明中缺失内容", value: sgQtyMatch[3], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
    if (/车辆|保有量/.test(desc)) {
      return {
        kind: "text_norm",
        summaryTitle: "三公经费车辆保有量披露核对",
        headers: ["必查要素", "规范披露要求", "页"],
        rows: [
          {
            label: "全文未披露公务用车保有量",
            value: "须在三公说明或国有资产占有使用情况中写明车辆保有量（无车辆写 0 辆）",
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
    const expActMatch = /期望[：:]\s*([^。]+)。\s*实际[：:]\s*([^。]+)/.exec(desc);
    if (expActMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "三公经费说明细化披露核对",
        headers: ["核对标准", "要求/当前现状", "页"],
        rows: [
          { label: "规范披露要求", value: expActMatch[1], tone: "expected" },
          { label: "当前正文现状", value: expActMatch[2], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "actual" },
        ],
      };
    }
    if (problem.ruleId === "V33-246") {
      return {
        kind: "text_norm",
        summaryTitle: "三公经费说明数量要素核对",
        headers: ["当前状态", "应补充内容", "页"],
        rows: [
          {
            label: "说明未披露接待批次、人次",
            value: "补充「国内公务接待 X 批次、X 人次」",
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
  }

  // 6. 文字、单位、千分位、小数位、模板与结构规范
  if (problem.ruleId === "CMM-010") {
    const isThousands = /千分位|逗号|双小数点|格式非法/.test(combined);
    const sampleRows = findTextNormSamples(problem, isThousands ? "thousands" : "decimal");
    if (sampleRows.length > 0) {
      return {
        kind: "text_norm",
        summaryTitle: isThousands ? "未按规范千分位/小数点格式的数字示例" : "未保留两位小数的具体数字示例",
        headers: ["原文数字", "建议规范写法", "页"],
        rows: sampleRows,
      };
    }
    const illegalMatch = /[：:]\s*(?:「[^」]+」\s*)?[“"]([^”"]+)[”"]/.exec(desc) || /[（(]如[“"]([^”"]+)[”"][)）]/.exec(desc);
    const ref0 = cardRefs[0];
    if (illegalMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "数字格式规范核对",
        headers: ["原文违规写法", "规范写法要求", "页"],
        rows: [
          {
            label: `“${illegalMatch[1]}”`,
            value: "半角逗号作千分位、保留一个小数点及两位小数（如 7,985.49 万元）",
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
  }

  if (problem.ruleId === "CMM-011") {
    const colonQuoteMatch = /[：:]\s*[“"「]([^”"」]+)[”"」]/.exec(desc);
    const phraseMatch = colonQuoteMatch || /[“"「]([^”"」]*\d[^”"」]*)[”"」]/.exec(desc);
    const ref0 = cardRefs[0];
    if (phraseMatch) {
      const raw = phraseMatch[1];
      const isMissingUnit = /缺少单位/.test(combined);
      return {
        kind: "text_norm",
        summaryTitle: "金额单位规范对照",
        headers: ["原文当前写法", "建议规范写法", "页"],
        rows: [
          {
            label: `“${raw}”`,
            value: isMissingUnit
              ? `“${raw} 万元”（补写单位）`
              : `“${raw.replace(/元$/, "")} 万元”（若原值确为元则换算为万元）`,
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
  }

  if (problem.ruleId === "V33-251" && /语序有误/.test(combined)) {
    const phraseMatch = /[：:]\s*[“"]([^”"]+)[”"]/.exec(desc) || /[“"]([^”"]*\d[^”"]*)[”"]/.exec(desc);
    const ref0 = cardRefs[0];
    if (phraseMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "正文语序规范对照",
        headers: ["原文写法", "建议修改", "页"],
        rows: [
          {
            label: `“${phraseMatch[1]}”`,
            value: phraseMatch[1].replace(/([\d,.]+)\s*为\s*万元/, "为 $1 万元"),
            page: ref0?.page ?? problem.page,
            refKey: ref0?.key,
            tone: "danger",
          },
        ],
      };
    }
  }

  if (problem.ruleId === "CMM-018") {
    const ref0 = cardRefs[0];
    const oppMatch = /正文出现[“"]([^”"]+)[”"].*?应统一为[“"]([^”"]+)[”"]/.exec(desc);
    if (oppMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "部门/单位主体口径对照",
        headers: ["原文当前用语", "应统一为", "页"],
        rows: [
          { label: oppMatch[1], value: oppMatch[2], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
    const oppositeMatch = /当前封面为([^，,]+)[，,]\s*应统一为[“"]([^”"]+)[”"]/.exec(desc);
    if (oppositeMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "封面与正文部门/单位口径对照",
        headers: ["核对发现", "应统一为", "页"],
        rows: [
          { label: `封面为${oppositeMatch[1]}，正文混用相反口径`, value: oppositeMatch[2], page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
    const levelMatch = /材料标题与表注均为([^写法]+)写法[，,]\s*与所选层级[（(]([^)）]+)[)）]相反/.exec(desc);
    if (levelMatch) {
      return {
        kind: "text_norm",
        summaryTitle: "主体归档层级口径核对",
        headers: ["当前材料写法", "应对应归档层级", "页"],
        rows: [
          { label: `${levelMatch[1]}口径写法`, value: `请核对归档类型或改为「${levelMatch[2]}」写法`, page: ref0?.page ?? problem.page, refKey: ref0?.key, tone: "danger" },
        ],
      };
    }
  }

  // AI 候选带“命中文本：...”时结构化提炼原文定位对照
  const aiHitMatch = /命中文本[：:]\s*([^\n]+)/.exec(desc);
  if (aiHitMatch) {
    const ref0 = cardRefs[0];
    return {
      kind: "text_norm",
      summaryTitle: "原文命中片段与复核要点",
      headers: ["原文命中片段", "复核处理要点", "页"],
      rows: [
        {
          label: aiHitMatch[1].trim(),
          value: humanizeSuggestion(problem),
          page: ref0?.page ?? problem.page,
          refKey: ref0?.key,
          tone: "danger",
        },
      ],
    };
  }

  // 其余通用规则（模板/占位符/错别字/年度/缺失表/空表/空白页/负数/三公逻辑矛盾/预算结构等）
  const structuredNormRules = new Set([
    "CMM-001", "CMM-002", "CMM-004", "CMM-005", "CMM-008", "CMM-009", "CMM-012", "CMM-013",
    "CMM-014", "CMM-015", "CMM-018", "CMM-019", "CMM-020", "CMM-022", "CMM-023", "CMM-026",
    "V33-001", "V33-002", "V33-003", "V33-004", "V33-103", "V33-105", "V33-109", "V33-112",
    "V33-113", "V33-114", "V33-119", "V33-122", "V33-200", "V33-201", "V33-222", "V33-233",
    "V33-243", "V33-244", "V33-245", "V33-250", "V33-251",
    "V33-CROSS-SAN-GONG-ECON",
    "BUD-001", "BUD-002",
  ]);
  if (
    structuredNormRules.has(problem.ruleId)
    || (problem.ruleId === "V33-234" && /编制操作提示/.test(combined))
    || (problem.ruleId === "V33-005" && /整行重复|编码层级不一致/.test(combined))
  ) {
    const ref0 = cardRefs[0];
    const cleanIssueFocus = desc.split(/[。\n]/)[0]?.replace(/^[一二三四五六七八九十百零]+[、.．]\s*/, "").trim() || title;
    return {
      kind: "text_norm",
      summaryTitle: "核对要点与整改对照",
      headers: ["检出现象 / 原文内容", "规范要求与修改方式", "页"],
      rows: [
        {
          label: cleanIssueFocus.length > 72 ? title : cleanIssueFocus,
          value: humanizeSuggestion(problem),
          page: ref0?.page ?? problem.page,
          refKey: ref0?.key,
          tone: "danger",
        },
      ],
    };
  }

  return null;
}
