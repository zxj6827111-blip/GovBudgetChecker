import assert from "node:assert/strict";

import {
  DEFAULT_REANALYZE_METHOD,
  buildReanalyzeRequestBody,
  canSubmitReanalyze,
  describeCheckMethod,
  formatInheritanceWarnings,
  inheritanceWarningsFromResponse,
  inheritBlockedReason,
  lastExecutionHint,
  lastRunSummary,
  resolveActiveReanalyzeCapabilities,
  resolveActiveReanalyzePreview,
  type ReanalyzeCapabilities,
  type ReanalyzeOptionsPreview,
} from "../app/components/reanalyzeOptions";

const capabilities: ReanalyzeCapabilities = {
  enabled: true,
  active_profile_id: "model-b",
  profiles: [
    { id: "model-a", name: "模型A", model: "m-a" },
    { id: "model-b", name: "模型B", model: "m-b" },
  ],
};

function preview(overrides?: {
  inherit?: Partial<ReanalyzeOptionsPreview["inherit"]>;
  model?: Partial<ReanalyzeOptionsPreview["model"]>;
  last_execution?: Partial<ReanalyzeOptionsPreview["last_execution"]>;
}): ReanalyzeOptionsPreview {
  return {
    job_id: "job-1",
    inherit: {
      available: true,
      unknown_fields: [],
      message: null,
      mode: "dual",
      use_local_rules: true,
      use_ai_assist: true,
      ai_profile_id: "model-a",
      ai_configuration: { id: "model-a", name: "模型A", model: "m-a", revision: 1 },
      ...overrides?.inherit,
    },
    last_execution: {
      status: "done",
      analysis_conclusion: null,
      ai_requested: true,
      local_state: "completed",
      ai_state: "completed",
      ...overrides?.last_execution,
    },
    model: { state: "ok", message: null, profile: { id: "model-a", name: "模型A", model: "m-a" }, ...overrides?.model },
    capabilities,
  };
}

// --- 默认选项与请求体契约 -------------------------------------------------

assert.equal(DEFAULT_REANALYZE_METHOD.checkMethod, "inherit", "默认选中按上次检查方式");
assert.deepEqual(buildReanalyzeRequestBody(DEFAULT_REANALYZE_METHOD), { check_method: "inherit" });
assert.deepEqual(
  buildReanalyzeRequestBody({ checkMethod: "ai", aiProfileId: "model-b" }),
  { check_method: "ai", ai_profile_id: "model-b" },
);
assert.deepEqual(
  buildReanalyzeRequestBody({ checkMethod: "ai", aiProfileId: "" }),
  { check_method: "ai" },
  "空模型 = 系统当前模型，由后端解析，前端不静默填别的 id",
);
assert.deepEqual(
  buildReanalyzeRequestBody({ checkMethod: "rules_only_keep_ai", aiProfileId: "" }),
  { check_method: "rules_only_keep_ai" },
);

// --- 继承可用性判断 -------------------------------------------------------

assert.equal(inheritBlockedReason(preview()), null);
assert.equal(inheritBlockedReason(null), null, "批量无预览时继承恒可用（后端逐条继承）");
assert.match(
  inheritBlockedReason(preview({ inherit: { available: false, message: "该材料没有已记录的上次检查方式" } })) || "",
  /没有已记录/,
);
assert.match(
  inheritBlockedReason(preview({ model: { state: "deleted", message: "上次使用的模型「模型A」已删除" } })) || "",
  /已删除/,
);
assert.match(inheritBlockedReason(preview({ model: { state: "disabled", message: "大模型检查已停用" } })) || "", /停用/);
assert.equal(
  inheritBlockedReason(preview({ model: { state: "changed", message: "原模型配置已变化" } })),
  null,
  "配置变化不阻断继承，只提示",
);

// --- 上轮摘要与执行状态 ---------------------------------------------------

assert.equal(lastRunSummary(preview()), "上次：本地规则 + 大模型（模型A）");
assert.equal(lastRunSummary(preview({ inherit: { use_ai_assist: false, ai_profile_id: null, ai_configuration: null } })), "上次：仅本地规则");
assert.equal(lastRunSummary(preview({ inherit: { mode: "structured" } })), "上次：仅结构化入库");
assert.equal(
  lastRunSummary(preview({ inherit: { available: false, use_ai_assist: null, ai_profile_id: null, ai_configuration: null } })),
  "上次检查方式未知",
);
assert.equal(lastExecutionHint(preview()), null);
assert.match(
  lastExecutionHint(preview({ last_execution: { ai_state: "failed" } })) || "",
  /上次大模型检查失败.*仍按原选择启用/,
);
assert.match(
  lastExecutionHint(preview({ last_execution: { ai_state: "degraded" } })) || "",
  /部分完成/,
);
assert.match(lastExecutionHint(preview({ last_execution: { status: "error", ai_requested: false } })) || "", /上次分析失败/);

// --- 提交门禁 -------------------------------------------------------------

assert.equal(canSubmitReanalyze(DEFAULT_REANALYZE_METHOD, preview(), capabilities, false), true);
assert.equal(canSubmitReanalyze(DEFAULT_REANALYZE_METHOD, null, capabilities, false), false, "预览未加载不得提交继承");
assert.equal(canSubmitReanalyze(DEFAULT_REANALYZE_METHOD, null, capabilities, true), true, "批量继承无需预览");
assert.equal(
  canSubmitReanalyze(DEFAULT_REANALYZE_METHOD, preview({ model: { state: "deleted", message: "已删除" } }), capabilities, false),
  false,
);
assert.equal(canSubmitReanalyze({ checkMethod: "ai", aiProfileId: "model-b" }, preview(), capabilities, false), true);
assert.equal(canSubmitReanalyze({ checkMethod: "ai", aiProfileId: "model-b" }, null, capabilities, false), false, "单条预览未就绪不得提交显式 AI");
assert.equal(canSubmitReanalyze({ checkMethod: "ai", aiProfileId: "model-b" }, null, capabilities, true), true, "批量模式无需单条预览");
assert.equal(
  canSubmitReanalyze({ checkMethod: "ai", aiProfileId: "" }, null, { ...capabilities, enabled: false }, false),
  false,
  "系统未启用大模型时显式 AI 不可提交",
);

// --- 提交文案 -------------------------------------------------------------

assert.match(describeCheckMethod(DEFAULT_REANALYZE_METHOD, capabilities), /按上次检查方式/);
assert.match(describeCheckMethod({ checkMethod: "ai", aiProfileId: "model-b" }, capabilities), /模型B · m-b/);
assert.match(describeCheckMethod({ checkMethod: "ai", aiProfileId: "" }, capabilities), /系统当前模型/);

// --- 继承告警解析（成功响应不得丢弃） --------------------------------------

assert.deepEqual(
  inheritanceWarningsFromResponse({ inheritance_warnings: ["原模型配置已变化（model）"] }),
  ["原模型配置已变化（model）"],
);
assert.deepEqual(
  inheritanceWarningsFromResponse({ inheritance_warnings: ["  告警  ", "", 42, null] }),
  ["告警"],
  "只保留非空字符串告警",
);
assert.deepEqual(inheritanceWarningsFromResponse({}), []);
assert.deepEqual(inheritanceWarningsFromResponse(null), []);
assert.deepEqual(inheritanceWarningsFromResponse("not-json-object"), []);
assert.equal(
  formatInheritanceWarnings(["告警一", "告警二"]),
  "告警一；告警二",
);

// 阻断态默认必须保留继承选中且不可提交；只有用户显式选择第二项才放行。
assert.equal(inheritBlockedReason(preview({ inherit: { available: false, message: "历史未知" } })), "历史未知");
assert.equal(
  canSubmitReanalyze(DEFAULT_REANALYZE_METHOD, preview({ inherit: { available: false, message: "历史未知" } }), capabilities, false),
  false,
);
assert.equal(
  canSubmitReanalyze({ checkMethod: "ai", aiProfileId: "model-b" }, preview({ inherit: { available: false, message: "历史未知" } }), capabilities, false),
  true,
  "用户主动选择第二项后才允许提交",
);

// --- 仅重跑规则并保留 AI（keep_ai） -----------------------------------------

assert.equal(
  canSubmitReanalyze(
    { checkMethod: "rules_only_keep_ai", aiProfileId: "" },
    { ...preview(), keep_ai: { available: true, message: null, ai_findings_count: 5, source_revision: "rev-1", ai_state: "succeeded" } },
    { ...capabilities, enabled: false },
    false,
  ),
  true,
  "即使在线大模型停用，有可复用 AI 结果时仍允许仅重跑规则并保留 AI",
);
assert.equal(
  canSubmitReanalyze(
    { checkMethod: "rules_only_keep_ai", aiProfileId: "" },
    { ...preview(), keep_ai: { available: false, message: "无可用大模型结果", ai_findings_count: 0, source_revision: null, ai_state: null } },
    capabilities,
    false,
  ),
  false,
);
assert.match(
  describeCheckMethod({ checkMethod: "rules_only_keep_ai", aiProfileId: "" }, capabilities),
  /仅重跑本地规则.*保留上次大模型/,
);

// 对话框从可复用材料切换到不可复用材料时，新预览返回前不得沿用旧材料的可用态
const firstPreview = {
  ...preview(),
  job_id: "job-first",
  keep_ai: { available: true, message: null, ai_findings_count: 2, source_revision: "rev-1", ai_state: "succeeded" },
};
const pendingSwitchPreview = resolveActiveReanalyzePreview(firstPreview, "job-second", false);
const pendingSwitchCaps = resolveActiveReanalyzeCapabilities(firstPreview, capabilities, "job-second", false);
assert.equal(pendingSwitchPreview, null, "切换材料后旧预览立即失效，提交前必须等新材料预览返回");
assert.equal(pendingSwitchCaps, null, "切换材料后旧模型能力立即失效，禁止沿用上一份材料的模型配置");
assert.equal(
  canSubmitReanalyze({ checkMethod: "rules_only_keep_ai", aiProfileId: "" }, pendingSwitchPreview, capabilities, false),
  false,
  "新材料预览未返回前，保留 AI 确认提交必须禁用",
);
assert.equal(
  canSubmitReanalyze({ checkMethod: "ai", aiProfileId: "model-a" }, pendingSwitchPreview, pendingSwitchCaps, false),
  false,
  "新材料预览未返回前，显式使用大模型也不得提交",
);
assert.equal(
  canSubmitReanalyze({ checkMethod: "ai", aiProfileId: "model-a" }, pendingSwitchPreview, capabilities, false),
  false,
  "单条模式下旧 capabilities 存在但预览不匹配时，显式 AI 确认提交必须禁用",
);

console.log("reanalyzeOptions: all assertions passed");