import assert from "node:assert/strict";

import type { JobSummaryRecord } from "../lib/uiAdapters";
import {
  aggregatePageCoverage,
  collectAvailableYears,
  computeWorkbenchKpiCounts,
  deriveQualityAlerts,
  filterWorkbenchQueue,
  formatCoveragePercentText,
  formatElapsedText,
  formatPagesText,
  resolveIssueCountText,
  resolveQueueCounts,
  resolveFindingCountDetails,
  resolveFindingCountSummary,
  resolveReviewEntryDecision,
  summarizeCheckTracks,
} from "../app/components/workspace/workbenchAdapters";

// 本文件测试 Task 4 工作台总览的纯逻辑层（KPI 聚合/覆盖率聚合/质量告警派生/
// 队列筛选）。这批函数承载的语义正是任务书里最容易被复核抓到的红线：
// "无数据显示空态而非 0"、"覆盖率缺字段显示 —"、"Golden Corpus 一律不出现"。

// --- computeWorkbenchKpiCounts：核心反例——未拉到数据(null/undefined) 不得显示 0 ----

assert.equal(
  computeWorkbenchKpiCounts(null),
  null,
  "REGRESSION: 未拉到数据时必须返回 null（渲染层据此显示 —），不得返回全 0 计数",
);
assert.equal(computeWorkbenchKpiCounts(undefined), null);

// 空数组是真实拉到数据、且确认当前没有任何任务，必须返回真实的全 0，不是 null
assert.deepEqual(
  computeWorkbenchKpiCounts([]),
  { reviewRequired: 0, processing: 0, failed: 0, completedThisWeek: 0 },
  "REGRESSION: 空数组是真实的零计数，必须显示 0，不能和 null/undefined 混为一谈",
);

const now = new Date("2026-03-15T00:00:00.000Z").getTime();
const withinWeek = now - 3 * 24 * 60 * 60 * 1000; // 3 天前
const beyondWeek = now - 10 * 24 * 60 * 60 * 1000; // 10 天前

const mixedJobs: JobSummaryRecord[] = [
  { job_id: "a", status: "review_required" },
  { job_id: "b", status: "needs_review" },
  { job_id: "c", status: "processing" },
  { job_id: "d", status: "queued" },
  { job_id: "e", status: "failed" },
  { job_id: "f", status: "error" },
  { job_id: "g", status: "done", updated_ts: withinWeek },
  { job_id: "h", status: "completed", updated_ts: withinWeek },
  { job_id: "i", status: "done", updated_ts: beyondWeek }, // 完成但超过本周窗口，不计入
  { job_id: "j", status: "done" }, // 无时间戳，不计入本周完成
];

assert.deepEqual(
  computeWorkbenchKpiCounts(mixedJobs, now),
  { reviewRequired: 2, processing: 2, failed: 2, completedThisWeek: 2 },
  "review_required/needs_review 归入待复核；processing/queued 归入正在处理；" +
    "failed/error 归入处理失败；只有本周窗口内的 completed 才计入本周已完成",
);

// --- aggregatePageCoverage：严禁把"没有数据"算成 0% 或 100% ------------------

assert.equal(aggregatePageCoverage(null), null, "REGRESSION: 未拉到数据不得聚合出任何覆盖率");
assert.equal(aggregatePageCoverage(undefined), null);
assert.equal(
  aggregatePageCoverage([]),
  null,
  "REGRESSION: 空任务列表没有可聚合的覆盖率样本，必须是 null 而非 0",
);

const jobsWithoutCoverageField: JobSummaryRecord[] = [
  { job_id: "legacy-1", status: "done" },
  { job_id: "legacy-2", status: "done", page_coverage: null },
];
assert.equal(
  aggregatePageCoverage(jobsWithoutCoverageField),
  null,
  "REGRESSION: 历史任务全部没有 page_coverage 字段时必须返回 null，不得显示 0% 或 100%（这是任务书明确写出的红线用例，对照766个历史任务0个带page_coverage的回放结论）",
);

const jobsWithMixedCoverage: JobSummaryRecord[] = [
  { job_id: "legacy-1", status: "done" }, // 排除
  { job_id: "new-1", status: "done", page_coverage: 1.0 },
  { job_id: "new-2", status: "done", page_coverage: 0.5 },
];
const aggregate = aggregatePageCoverage(jobsWithMixedCoverage);
assert.ok(aggregate, "有真实 page_coverage 字段时必须返回聚合结果");
assert.equal(aggregate?.sampleSize, 2, "样本量必须只统计带 page_coverage 字段的任务");
assert.equal(aggregate?.excludedCount, 1, "必须如实报告被排除的样本数，供页面显示样本量说明");
assert.equal(aggregate?.averageRatio, 0.75);

assert.equal(formatCoveragePercentText(null), "—", "REGRESSION: 覆盖率缺字段时必须显示 em dash");
assert.notEqual(formatCoveragePercentText(null), "0%", "REGRESSION: 覆盖率缺字段绝不能显示成 0%");
assert.equal(formatCoveragePercentText(aggregate), "75%");

// 真实覆盖率恰好为 0（已确认扫描页占满全篇）时必须显示 0%，不能与"未知"混淆
const zeroCoverageAggregate = aggregatePageCoverage([{ job_id: "z", status: "done", page_coverage: 0 }]);
assert.equal(zeroCoverageAggregate?.sampleSize, 1);
assert.equal(formatCoveragePercentText(zeroCoverageAggregate), "0%", "真实的 0 覆盖率必须显示 0%，不是 —");

// --- deriveQualityAlerts：Golden Corpus 一律不出现；阈值来自调用方传入 --------

const baseAlertInputs = {
  jobs: [] as JobSummaryRecord[],
  unknownReportKindRatio: null as number | null,
  metricsJobsTotal: 0,
  pageCoverageMinRatio: 0.8,
  unknownReportKindMaxRatio: 0.05,
  minSampleSizeForRatioAlerts: 20,
};

assert.deepEqual(
  deriveQualityAlerts(baseAlertInputs),
  [],
  "无数据时必须是空数组（正常空态），不得为了不空而伪造告警",
);

const alertTitles = (alerts: ReturnType<typeof deriveQualityAlerts>) => alerts.map((item) => item.title);

// 反例：不管输入如何组合，都绝不能出现 Golden Corpus / 召回率 / 精确率 相关告警
for (const scenario of [
  baseAlertInputs,
  {
    ...baseAlertInputs,
    jobs: Array.from({ length: 30 }, (_, i) => ({ job_id: `job-${i}`, status: "done", page_coverage: 0.1 })),
    unknownReportKindRatio: 0.9,
    metricsJobsTotal: 30,
  },
]) {
  const alerts = deriveQualityAlerts(scenario);
  for (const alert of alerts) {
    assert.doesNotMatch(alert.title, /Golden Corpus|召回率|精确率/, "REGRESSION: 告警文案绝不能出现未度量的指标（决策1=b）");
    assert.doesNotMatch(alert.description, /Golden Corpus|召回率|精确率/);
  }
}

// 覆盖率不足告警：只统计"确实有 page_coverage 且低于阈值"的任务
const coverageAlertInputs = {
  ...baseAlertInputs,
  jobs: [
    { job_id: "a", status: "done", page_coverage: 0.5 }, // 低于 0.8，计入
    { job_id: "b", status: "done", page_coverage: 0.9 }, // 高于 0.8，不计入
    { job_id: "c", status: "done" }, // 无字段，不计入"覆盖率不足"（那是另一种缺陷）
  ] as JobSummaryRecord[],
};
const coverageAlerts = deriveQualityAlerts(coverageAlertInputs);
assert.equal(coverageAlerts.length, 1);
assert.equal(coverageAlerts[0].id, "page_coverage_low");
assert.match(coverageAlerts[0].title, /^1 个任务页面覆盖率不足$/);

// unknown 比例告警：样本不足（jobs_total < 20）时必须抑制，即便比例已超阈值
const smallSampleInputs = {
  ...baseAlertInputs,
  unknownReportKindRatio: 0.5,
  metricsJobsTotal: 5, // < minSampleSizeForRatioAlerts=20
};
assert.deepEqual(
  deriveQualityAlerts(smallSampleInputs).filter((item) => item.id === "unknown_report_kind_high"),
  [],
  "REGRESSION: jobs_total < 20 时必须抑制比例类告警（阈值同源 docs/OBSERVABILITY_AND_ALERTS.md），不得为凑告警而降低样本量门槛",
);

const sufficientSampleInputs = {
  ...baseAlertInputs,
  unknownReportKindRatio: 0.5,
  metricsJobsTotal: 25,
};
const unknownAlerts = deriveQualityAlerts(sufficientSampleInputs).filter(
  (item) => item.id === "unknown_report_kind_high",
);
assert.equal(unknownAlerts.length, 1, "样本量达标且比例超阈值时必须渲染该告警");
assert.match(unknownAlerts[0].title, /50\.0%/);

// 比例未超阈值时不渲染
const belowThresholdInputs = { ...baseAlertInputs, unknownReportKindRatio: 0.01, metricsJobsTotal: 25 };
assert.deepEqual(
  deriveQualityAlerts(belowThresholdInputs).filter((item) => item.id === "unknown_report_kind_high"),
  [],
);

// --- filterWorkbenchQueue：关键字/状态/年份/组织联动筛选 ---------------------

const queueJobs: JobSummaryRecord[] = [
  {
    job_id: "job-001",
    filename: "2025年市教育局部门预算.pdf",
    organization_name: "市教育局",
    organization_id: "org-edu",
    status: "review_required",
    report_year: 2025,
  },
  {
    job_id: "job-002",
    filename: "2024年市卫健委决算.pdf",
    organization_name: "市卫健委",
    organization_id: "org-health",
    status: "done",
    report_year: 2024,
  },
  {
    job_id: "job-003",
    filename: "扫描件_未知单位.pdf",
    organization_name: undefined,
    organization_id: undefined,
    status: "processing",
    report_year: null, // 年份未识别到
  },
];

assert.deepEqual(
  filterWorkbenchQueue(null, { keyword: "", status: "all", year: "", organizationId: "" }),
  [],
  "未拉到数据时返回空数组（由调用方决定展示加载中还是暂无数据）",
);

assert.equal(
  filterWorkbenchQueue(queueJobs, { keyword: "教育局", status: "all", year: "", organizationId: "" }).length,
  1,
  "关键字应匹配组织名",
);
assert.equal(
  filterWorkbenchQueue(queueJobs, { keyword: "job-002", status: "all", year: "", organizationId: "" }).length,
  1,
  "关键字应匹配任务 ID",
);
assert.equal(
  filterWorkbenchQueue(queueJobs, { keyword: "", status: "review_required", year: "", organizationId: "" }).length,
  1,
);
assert.equal(
  filterWorkbenchQueue(queueJobs, { keyword: "", status: "all", year: "2024", organizationId: "" }).length,
  1,
);
assert.equal(
  filterWorkbenchQueue(queueJobs, { keyword: "", status: "all", year: "unresolved", organizationId: "" }).length,
  1,
  "REGRESSION: 年份筛选的 unresolved 态必须精确匹配 report_year 为 null/undefined 的任务，不得误匹配 2000 或其它猜测值",
);
assert.equal(
  filterWorkbenchQueue(queueJobs, { keyword: "", status: "all", year: "", organizationId: "org-health" }).length,
  1,
);
assert.equal(
  filterWorkbenchQueue(queueJobs, { keyword: "", status: "all", year: "", organizationId: "" }).length,
  3,
  "无筛选条件时返回全部",
);

// --- collectAvailableYears：不得把"未识别到"当作一个具体年份值放进下拉 --------

assert.deepEqual(collectAvailableYears(queueJobs), [2025, 2024], "应降序排列，且不包含 null 年份");
assert.deepEqual(collectAvailableYears(null), []);
assert.ok(
  !collectAvailableYears(queueJobs).includes(2000),
  "REGRESSION: 可选年份集合中绝不能出现 2000 兜底值",
);

// --- formatElapsedText：前置修复 2，null/0/负数/正常值的正反对照 --------------

assert.equal(formatElapsedText(null), "—", "REGRESSION: 耗时缺失(null)必须显示 em dash，不得显示 0 或猜测值");
assert.equal(formatElapsedText(undefined), "—");
assert.notEqual(formatElapsedText(null), "0 秒", "REGRESSION: 耗时缺失绝不能显示成 0 秒");

// 真实的 0 毫秒（如果确实发生）必须显示为 0 秒，不能与"未知"混淆——null 与 0 严格区分
assert.equal(formatElapsedText(0), "0 秒", "真实的 0 毫秒耗时必须显示为 0 秒，不是 —");

assert.equal(formatElapsedText(12500), "13 秒", "12500ms 四舍五入到 13 秒");
assert.equal(formatElapsedText(45000), "45 秒");
assert.equal(formatElapsedText(60000), "1 分钟", "恰好 60 秒应显示为 1 分钟（不带零秒尾巴）");
assert.equal(formatElapsedText(90000), "1 分 30 秒");
assert.equal(formatElapsedText(3600000), "1 小时", "恰好 1 小时应显示为 1 小时（不带零分尾巴）");
assert.equal(formatElapsedText(3660000), "1 时 1 分");

// 反例：负数（脏数据/时钟回退）必须视为不可信，显示 em dash 而不是负数文案
assert.equal(formatElapsedText(-5000), "—", "REGRESSION: 负数耗时（脏数据）必须显示 —，不得显示负数");

// --- formatPagesText：原件总页数，不能使用扫描页数量 --------------------

assert.equal(formatPagesText({ job_id: "a", page_count: 48, scanned_page_count: 0 } as JobSummaryRecord), "48 页");
assert.equal(
  formatPagesText({ job_id: "b", page_coverage: 0.75 } as JobSummaryRecord),
  "—",
  "覆盖率不能当作原件页数",
);
assert.equal(
  formatPagesText({ job_id: "c" } as JobSummaryRecord),
  "—",
  "REGRESSION: 页数与覆盖率字段都缺失时必须显示 —，不得显示 0 页",
);
// 扫描页数量只描述 PDF 中的一部分，不能替代总页数。
assert.equal(
  formatPagesText({ job_id: "d", page_count: 30, scanned_page_count: 2, page_coverage: 0.9 } as JobSummaryRecord),
  "30 页",
);
for (const invalid of [undefined, null, 0, -1, 1.5, NaN]) {
  assert.equal(formatPagesText({ job_id: "unknown", page_count: invalid, scanned_page_count: 0 }), "—");
}
assert.equal(formatPagesText({ job_id: "scanned-only", scanned_page_count: 30 }), "—");

const tipsOnly: JobSummaryRecord = { job_id: "tips", review_issue_total: 0, review_candidate_total: 0,
  tip_total: 5, review_notice_total: 2 };
assert.equal(resolveIssueCountText(tipsOnly), "0");
assert.deepEqual(resolveFindingCountDetails(tipsOnly), ["5 条提示", "2 项复核事项"]);
assert.equal(resolveIssueCountText({ ...tipsOnly, review_issue_total: 2, review_candidate_total: 1 }), "3");
assert.deepEqual(resolveFindingCountDetails({ ...tipsOnly, review_candidate_total: 1 }),
  ["5 条提示", "其中 1 条问题待核实", "2 项复核事项"]);
assert.equal(resolveIssueCountText({ job_id: "unknown" }), "—");
assert.deepEqual(resolveFindingCountDetails({ job_id: "unknown" }), []);

// --- resolveReviewEntryDecision（修复 B）：审核台入口的可达性判定 -------------
// 只有"已分析出结果"的任务（completed / review_required）才有可复核内容；
// queued/processing/failed 进入口必须禁用且给出原因，不能给一个点了白屏的链接。

const reviewJob = (status: string): JobSummaryRecord =>
  ({ job_id: "job-1", status }) as JobSummaryRecord;

assert.deepEqual(
  resolveReviewEntryDecision(reviewJob("review_required")),
  { canEnter: true, reason: null },
  "review_required 是审核台的核心目标状态，必须可进入",
);
assert.deepEqual(
  resolveReviewEntryDecision(reviewJob("done")),
  { canEnter: true, reason: null },
  "completed（含 degraded 归一）有分析结果，必须可进入",
);

const analyzingDecision = resolveReviewEntryDecision(reviewJob("processing"));
assert.equal(analyzingDecision.canEnter, false, "REGRESSION: 还在跑的任务不得给出可点入口");
assert.match(analyzingDecision.reason ?? "", /尚未分析完成/, "禁用必须说明原因，不能只是灰掉");

const queuedDecision = resolveReviewEntryDecision(reviewJob("queued"));
assert.equal(queuedDecision.canEnter, false, "REGRESSION: 排队中的任务同样不得给出可点入口");

const failedDecision = resolveReviewEntryDecision(reviewJob("error"));
assert.equal(failedDecision.canEnter, false, "REGRESSION: 失败任务没有可复核的分析结果，不得给出可点入口");
assert.match(failedDecision.reason ?? "", /失败/);

// 反例：可进入与不可进入的判定必须不同（防止恒真实现：一律 true 或一律 false）
assert.notEqual(analyzingDecision.canEnter, resolveReviewEntryDecision(reviewJob("done")).canEnter);

// --- summarizeCheckTracks：列表里每条检查线只占一个短语 -----------------------
// 与真实落库同形：本地 89 条规则全部完成、大模型 2 段文本完成。
const finishedTracks = summarizeCheckTracks({
  local: { state: "completed", completed: 89, total: 89, percent: 100, unit: "条规则", current_step: "本地规则检查完成", failed: 0 },
  ai: { state: "completed", completed: 2, total: 2, percent: 100, unit: "段文本", model: "gpt-6.1-sol", current_step: "大模型检查完成", failed: 0 },
});
assert.deepEqual(finishedTracks?.items, [
  { key: "local", text: "本地 89/89", tone: "done" },
  { key: "ai", text: "大模型 2/2", tone: "done" },
]);
// 单位、模型和步骤只进悬停说明，不在行里重复。
assert.equal(finishedTracks?.detail, "本地检查：已完成 · 89/89 条规则 · 本地规则检查完成\n大模型检查：已完成 · 2/2 段文本 · 模型 gpt-6.1-sol · 大模型检查完成");
// 未启用大模型必须明说，不能省略成只剩本地。
assert.deepEqual(summarizeCheckTracks({ local: { state: "completed", completed: 89, total: 89 }, ai: { state: "skipped" } })?.items, [
  { key: "local", text: "本地 89/89", tone: "done" },
  { key: "ai", text: "大模型 未启用", tone: "muted" },
]);
assert.deepEqual(summarizeCheckTracks({ local: { state: "running", completed: 40, total: 89 }, ai: { state: "queued" } })?.items, [
  { key: "local", text: "本地 40/89", tone: "active" },
  { key: "ai", text: "大模型 排队中", tone: "muted" },
]);
assert.deepEqual(summarizeCheckTracks({ ai: { state: "degraded", completed: 1, total: 2, failed: 1 } })?.items, [
  { key: "ai", text: "大模型 部分完成 1/2", tone: "warning" },
]);
assert.equal(summarizeCheckTracks({ ai: { state: "failed", failed: 2 } })?.detail, "大模型检查：失败（2 项失败）");
assert.equal(summarizeCheckTracks(null), null);
assert.equal(summarizeCheckTracks({}), null);
// review_required 行的红线：检查摘要不得出现“分析完成”。
assert.ok(!JSON.stringify(finishedTracks).includes("分析完成"));

// --- resolveFindingCountSummary：问题副行压成一行 ------------------------------
assert.deepEqual(resolveFindingCountSummary({ job_id: "a", tip_total: 2, review_candidate_total: 1, review_notice_total: 14 } as JobSummaryRecord),
  { candidate: 1, others: ["提示 2", "复核事项 14"] });
assert.deepEqual(resolveFindingCountSummary({ job_id: "b", tip_total: 0 } as JobSummaryRecord), { candidate: null, others: ["提示 0"] });
assert.deepEqual(resolveFindingCountSummary({ job_id: "c" } as JobSummaryRecord), { candidate: null, others: [] });

// --- resolveQueueCounts：列表与审核台两个页签同口径 ----------------------------
// 真实材料（价格监测与成本调查队 2025 决算）：审核台必须处理 4、参考 15。
const queued = resolveQueueCounts({ job_id: "q", queue_required_total: 4, queue_reference_total: 15,
  queue_candidate_total: 5, queue_degraded_total: 2, queue_tip_total: 6, queue_notice_total: 2 } as JobSummaryRecord);
assert.equal(queued?.required, 4);
assert.equal(queued?.reference, 15);
// 参考拆分是结构化单元：待核实为 info 色强调，其余灰；渲染层据此做括号从属。
assert.deepEqual(queued?.referenceParts, [
  { label: "待核实", count: 5, tone: "info" },
  { label: "证据不足", count: 2, tone: "muted" },
  { label: "提示", count: 6, tone: "muted" },
  { label: "复核事项", count: 2, tone: "muted" },
]);
assert.match(queued?.detail ?? "", /不计入完成条件/);
// 悬停文案与列表行括号从属同词。
assert.match(queued?.detail ?? "", /参考 15（待核实 5、证据不足 2、提示 6、复核事项 2）：供查阅，不计入完成条件/);
// 必须处理含“未能自动核对”时，悬停说明拆开两类。
assert.match(resolveQueueCounts({ job_id: "o", queue_required_total: 6, queue_obligation_total: 4, queue_reference_total: 22 } as JobSummaryRecord)?.detail ?? "",
  /必须处理 6：逐条处理后才能完成复核/);
// 为 0 的组成不列。
assert.deepEqual(resolveQueueCounts({ job_id: "z", queue_required_total: 0, queue_reference_total: 3,
  queue_candidate_total: 0, queue_degraded_total: 0, queue_tip_total: 3, queue_notice_total: 0 } as JobSummaryRecord)?.referenceParts,
  [{ label: "提示", count: 3, tone: "muted" }]);
// 旧摘要没有 queue_* 字段：返回 null，调用方退回旧写法。
assert.equal(resolveQueueCounts({ job_id: "old", review_issue_total: 3 } as JobSummaryRecord), null);

// --- collectAvailableYears / filterWorkbenchQueue: 自然年度口径 -------------
const yearJobs: JobSummaryRecord[] = [
  { job_id: "b26", status: "done", report_year: 2026, report_kind: "budget" },
  { job_id: "f25", status: "done", report_year: 2025, report_kind: "final" },
  { job_id: "f24", status: "done", report_year: 2024, report_kind: "final" },
  { job_id: "u23", status: "processing", report_year: 2023, report_kind: "unknown" },
  { job_id: "none", status: "uploaded", report_year: null, report_kind: "unknown" },
];
assert.deepEqual(collectAvailableYears(yearJobs), [2026, 2025, 2023]);
assert.deepEqual(
  filterWorkbenchQueue(yearJobs, { keyword: "", status: "all", year: "2026", organizationId: "" }).map((j) => j.job_id),
  ["b26", "f25"],
);
assert.deepEqual(
  filterWorkbenchQueue(yearJobs, { keyword: "", status: "all", year: "unresolved", organizationId: "" }).map((j) => j.job_id),
  ["none"],
);

console.log("workbenchAdapters.test.ts passed");
