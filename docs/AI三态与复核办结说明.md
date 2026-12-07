# AI 三态与复核办结说明（运维 / 复核人员）

本文对应 WP-08：把「AI 是否请求、是否成功」「复核是否办结」「整份报告是否确认」
三组结果分开说明。三者不是同一个状态，不能用其中一个代替另一个。

## 一、AI 执行状态

默认 Compose 栈关闭 AI（`AI_ASSIST_ENABLED=false`），分析只跑本地规则。
显式开启后，每次分析在 `status.json` 的 `result.meta.ai_execution` 留痕，
质量门再按 `src/services/ai_execution.py:quality_gate_ai_reasons` 生成原因。

| 场景 | 回执表现 | 质量门结果 | 处理建议 |
|---|---|---|---|
| 未请求 AI | `ai_execution.requested=false` | 不产生 `ai_*` 原因 | 正常本地规则结论；报告披露本次未使用 AI |
| 请求且全部成功 | 各专业 `status=succeeded` | 不因 AI 转待核 | 正常复核 |
| 请求且部分完成 | 成功专业保留，失败专业记 `ai_partial` | 转 `review_required` | 复核失败专业；符合条件时按原配置续跑 |
| 请求但未执行 | 无调用留痕，记 `ai_not_run` | 转 `review_required` | 检查模型配置/开关后重新分析 |
| 请求但失败 | 超时、空响应、截断或全部 provider 失败，记 `ai_failed` | 转 `review_required` | 查看失败原因，修复后重跑 |

`AI_ASSIST_REQUIRED=true` 只影响旧兼容路径与相关义务：AI 被配置为必需能力时，
失败不能算“降级完成”。新链路以 `ai_execution` 状态机为准，两者不要混用。

## 二、复核办结

复核办结读取当前材料版本、分析基准、问题决定和未处理阻塞义务
（`src/services/review_lifecycle_service.py`）。以下情况阻塞办结：

- 分析基准不是当前版本（材料或分析已更新）；
- 存在未处理的阻塞义务（`blocks_gate=true` 且状态未完成）；
- 问题决定缺失或与当前问题集合不一致。

已确认的 `partial_findings` 会保留为正式问题；技术未完成项以阻塞义务形式出现，
不会因“已提交部分决定”而消失。

## 三、整份报告确认

整份确认是独立于复核办结的服务端判定（`src/services/report_confirmation_gate.py`）：

- 部分技术未完成项可以保留为非阻塞说明；
- 报告会披露本次实际检查范围与 AI 覆盖缺口；
- 未办结或存在阻塞义务时不能确认整份报告。

## 四、运维排查顺序

1. 看 `status.json` 的 `status`：`done` / `review_required` / `error`；
2. 看 `review_reasons[].code`：`ai_not_run`、`ai_failed`、`ai_partial`、
   `check_obligations_incomplete`、`rule_evidence_incomplete` 等；
3. 看 `result.meta.ai_execution` 的专业级状态与失败原因；
4. 看义务台账（`obligation_coverage`）确认哪些检查未完成；
5. 需要续跑时，核对原件、模型配置与分析版本未变化后再发起，成功结果不重复生成。

## 五、边界

- 默认关闭 AI 时，不应出现 `ai_*` 原因；出现即说明配置或调用链异常；
- 真实模型评测（10 份首轮）与中断续跑需在模型可用环境单独验收；
- 本文只说明状态口径，不替代复核人员的业务判断。
