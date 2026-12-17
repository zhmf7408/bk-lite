# OpsPilot 用户选择器改为终止式提问与跨轮续接

Status: proposed

## Problem Statement

OpsPilot 智能体向用户提问依赖内置工具 `request_user_choice`（`metis/llm/chain/approval_tools.py::_build_choice_tool`）。该工具在同一个 run 内阻塞等待（`utils/user_choice.py::wait_for_choice` 轮询，120s 超时后按默认选项继续），由此带来一组相互纠缠的问题：

- 超时是主要痛点：用户离开片刻，模型就拿着「默认选项」往下跑，结果与用户意图不符且不可逆。
- 阻塞等待需要一整套 HITL 基础设施维持：`views/hitl.py::submit_choice` 提交接口、`utils/pending_hitl.py` 会话级租约与「把下一条消息投递给等待中节点」的入口拦截（`views/chat_flow.py`）、QA 自动应答开关 `OPSPILOT_QA_AUTO_CHOICE`。
- 用户只能点卡片，不能在输入框直接回答；两条路径语义不一致。
- 同一套阻塞卡片还被两处后端驱动逻辑复用：步骤超预算的「继续/结束」确认（`middleware/planned_execution_limits.py::ask_limit_continue`）和 K8s 配置检查后的「修复展示方式」选择（`chain/node.py::_run_pending_k8s_repair_workflow`），它们继承了同样的超时与阻塞问题。

## Solution

保留选择卡片的界面形态，但把「提问」从「阻塞等答」改为「发出即结束本轮」：

1. `request_user_choice` 成为终止型工具。模型一调用，后端推送 `user_choice_request` 卡片、合成一段包含问题与编号选项的可见 assistant 文本，然后结束本次 run。没有等待、没有超时、没有默认选项。
2. 用户点卡片选项 = 前端把选项文案当作普通用户消息发出；用户在输入框直接打字 = 同样是普通用户消息。两者都开启新一轮，对后端完全等价。
3. 新一轮通过「会话级待答标记 + 证据缓存」续接上一轮：缓存上一轮已取得的工具结果（AI tool_calls + ToolMessage 对）、问题文本、提问节点、K8s 分析明细；下一轮命中标记时把证据注入消息序列，智能体像没有被打断一样继续，不重跑前序步骤，也不会因为丢失上下文而重复提问。
4. 后端驱动的两张卡（超预算确认、K8s 修复展示方式）同样改为终止式，并通过同一套标记/缓存续接。
5. 卡片在用户给出任何回复后（点选或手输）切换为已回复态并不可再操作，实时与历史回放遵循同一规则。

## User Stories

1. As a 运维人员, I want 智能体问我问题时本轮就结束、等我什么时候回答都行, so that 不会因为我离开两分钟就被「默认选项」带偏。
2. As a 运维人员, I want 既能点卡片上的选项也能直接在输入框回答, so that 回答方式由我选择，两种方式结果一致。
3. As a 运维人员, I want 我回答之后智能体接着上一轮已经查到的数据继续, so that 不用再等它把前几步查询重跑一遍，也不会被反复问同一个问题。
4. As a 运维人员, I want 回答之后那张选择卡变成已回复、不能再点, so that 对话里不会残留一张仍可操作的旧卡片。
5. As a 使用多智能体工作流的运维人员, I want 我的回答回到提问的那个智能体, so that 不会被意图分类路由到别的智能体从头开始。
6. As a 使用 Kubernetes Specialist 技能包的运维人员, I want 修复展示方式选完后对比报告照常出现, so that 改造不影响已有的配置检查 → 修复对比闭环。
7. As a 技能开发者, I want 在技能调试页和 Studio 节点测试里也能验证跨轮续接, so that 不必发布到渠道才能测这条链路。

## Implementation Decisions

### 终止型工具

- `request_user_choice` 保留工具名、参数结构（`question` / `question_type` / `options`）、描述中的「何时问 / 何时不问」规则，以及 `tools/common/user_choice_guard.py` 与 `tools/kubernetes/user_choice_guard.py` 的「选项必须来自真实查询」校验。校验未通过时仍以 ToolMessage 返回拒绝理由让模型重试，不终止。
- 终止通过 LangChain agent middleware 的 `after_model` 实现，复用 `planned_execution_limits.py` 已在用的 `jump_to="end"` 模式：检测到 `request_user_choice` 的 tool_call → 推送 `user_choice_request` 事件 → 写入续接缓存 → 追加合成 ToolMessage 与可见 AIMessage → 结束。
- 合成的可见 AIMessage 内容为「问题 + 编号选项」纯文本（`confirm` 为「是 / 否」，`text` 只有问题）。这段文本是跨轮上下文的唯一可靠载体：`skill_channel_chat_service.py::visible_assistant_text` 与 `node.py::add_chat_history_node` 都只回放可见文本，`user_choice_request` 事件与工具消息不进历史。企微/钉钉/飞书等不能渲染卡片的渠道也靠这段文本展示选项。
- 分步执行（`ToolExecutionPlanner`）中途提问同样立即结束本轮，不持久化剩余计划；下一轮带着证据重新规划，planner 看到已完成步骤的工具结果后只规划剩余步骤。
- 删除：`utils/user_choice.py` 中的 `wait_for_choice` / `submit_user_choice` / `get_user_choice` / `clear_user_choice`、`views/hitl.py::submit_choice` 及其路由、`utils/pending_hitl.py`、`views/chat_flow.py` 中的 pending 投递拦截、`OPSPILOT_QA_AUTO_CHOICE`、`approval_tools.py` 内的事件发射兜底与 `user_choice_result` 事件。
- 不动：`request_human_approval` 审批工具及 `services/approval.py` 整条通道（高危操作「批准后立即在同一 run 内执行」的语义需要单独评估，不随本次改造）。

### 会话 key

| 入口 | 会话 key 来源 | 改动 |
|---|---|---|
| 工作流 webchat / IM 渠道（`execute_chat_flow`） | `bot_id` + `session_id` | 无 |
| 技能渠道对话（平台对话页、Web/嵌入/企微/钉钉/飞书） | `SkillConversation.session_id` | 无 |
| 技能调试页（`execute_agui`） | 前端生成 UUID 作为 `thread_id` | 前端新增；`chat_service` 已接受 `thread_id` |
| Studio 节点测试（`execute_chat_flow` + `is_test`） | 前端生成 UUID 作为 `session_id` | 前端新增；后端 `is_test` 不再跳过续接 |

- 前端 UUID 在进入页面与「清空对话」时重置，生命周期与页面上的会话一致。
- 后端提供单一解析函数把上述来源归一为 `conversation_key`，所有续接读写只认这一个 key。

### 续接缓存与待答标记

- 存储使用 Django cache（Redis），不新增表。单个条目结构：

  ```
  key: opspilot:pending_question:{conversation_key}
  value: {
    kind: "user_choice" | "limit_continue" | "k8s_repair_mode",
    execution_id, node_id,                # node_id 用于工作流定向
    question, options,                    # 与合成文本一致
    evidence_messages: [...],             # 本 run 的 AI(tool_calls) + ToolMessage 对，序列化
    k8s_analysis: {...} | null,           # kind=k8s_repair_mode 时的分析明细
    created_at
  }
  ```

- TTL 30 分钟。写入时机：终止型提问发出的同时。
- 证据裁剪沿用现有上下文预算工具（`_prepare_messages_for_llm` / 单消息 token 保护），不新建裁剪逻辑；超出预算时优先保留最近的工具结果。
- 一次性消费：下一轮入口读取后立即删除，无论用户是回答、换话题还是追问。是否「这是在回答上一轮的问题」交给模型根据历史判断，后端不做文本匹配。
- 过期或未命中时退化为普通新一轮（智能体可能重跑前序步骤，这是可接受的退化，不是错误）。
- 多 worker 部署下缓存天然跨进程，不再依赖进程内字典。

### 下一轮消息组装

命中标记后交给智能体的消息序列：

```
历史 …
user:      原始提问（历史里已有）
<注入>     evidence_messages（AI tool_calls + ToolMessage 对）
assistant: 合成的提问文本（历史里已有）
user:      本轮用户消息（回答）
```

- 注入位置在「原始提问之后、提问文本之前」，与模型未被打断时看到的顺序一致。
- 分步执行路径：planner 的输入同样包含 evidence_messages，使其规划剩余步骤而非从头规划。
- 防循环双保险：① 提问文本必定进入可见历史（见终止型工具一节）；② planner 的「用户已声明类型则去掉询问步」（`tool_execution_planner.py::drop_type_choice_when_declared`，现只接收当前 `user_message`）与 `tool_failure.py` 中「缺参须问用户」判定，改为基于「上一条助手是提问文本 + 本条用户是回答」的历史对判断，不再只看当前用户消息。

### 工作流路由

- 标记中的 `node_id` 为提问的 agents 节点。下一轮 `execute_chat_flow` 命中标记且该节点仍在当前 flow 内时，`engine.py::_resolve_sse_target_agent` 跳过意图分类直接以该节点为目标；入口节点变量映射（`set_start_node_variable`）照常执行。
- 节点不存在（流程已改）时忽略标记走正常路由。
- 这替代了 `pending_hitl` 现有的「把回复路由回等待中节点」职责，只是从阻塞投递改为非阻塞定向。

### K8s 修复链路

- `_run_pending_k8s_repair_workflow` 在分析完成后：推送「请选择修复展示方式」卡与合成文本，写入 `kind=k8s_repair_mode` 的标记并把分析明细放进缓存，结束本轮。
- `tools/kubernetes/analysis.py` 的进程内 `_K8S_ANALYSIS_DETAIL_CACHE` 删除，明细改存上述缓存条目。
- 下一轮命中 `kind=k8s_repair_mode`：后端直接 `_normalize_repair_group_by(用户消息)` → `generate_repair_report` → 推送 `repair_diff_report`，不经模型；归一失败（用户说了不相干的话）时忽略标记，交给模型正常处理。
- `report_renderers/k8s.py` 中 `find_pending_k8s_analysis_choice` / `find_completed_k8s_analysis_choice` 基于同 run ToolMessage 的判定逻辑改为基于标记。
- 能力门禁不变：仍只在技能包声明 `config_analysis_report` + `repair_diff_report` 时启用。

### 超预算确认

- `ask_limit_continue` 改为终止式：推「继续 / 结束本步骤」卡 + 一段包含已有结论摘要的可见文本，写入 `kind=limit_continue` 标记（含证据），结束本轮。
- 用户点「继续」或任意回复 = 新一轮带证据续跑，额度随新 run 自然重置；删除 `grant_continue` / `reset_step_continues` 等同 run 内放宽额度的逻辑与 `_MAX_CONTINUE_PER_STEP`。

### 前端与 webchat

- `custom-chat-sse/UserChoiceCard.tsx`、webchat `HitlPanels.tsx`：点选项 → 调用发送消息回调把选项文案作为用户消息发出；移除对 `submit_choice` 接口的调用（`submitUserChoice.ts` 删除或改为纯状态工具）。
- 已回复态判定：卡片所在 assistant 消息之后出现任意用户消息即为已回复。点选的卡高亮所选项；手输时上方所有未回复卡切为已回复、不高亮。已回复态隐藏提交按钮、禁用选项。实时渲染与 `historyMessageProcessor.ts` 历史回放使用同一判定。
- 技能调试页与 Studio 节点测试新增会话 UUID 字段（见会话 key 一节）。
- 旧会话历史中残留的 `request_user_choice` ToolMessage 与 `user_choice_result` 事件按原有方式渲染，不做迁移。

### 提示词

- 约 15 处「必须 / 不要调用 request_user_choice」「禁止纯文本列选项」提示词保留不改，工具名与调用时机规则不变。
- 工具描述补一句「调用后本轮对话结束，用户回答后你会在新一轮带着已有结果继续」，让模型理解不要在同一轮等待结果。

## Testing Decisions

- 终止语义：模型调 `request_user_choice` 后 run 结束，输出含 `user_choice_request` 事件与包含问题及选项的可见文本；不存在 `wait_for_choice` 调用；guard 拒绝时不终止。
- 续接：构造「上一轮终止 + 标记写入」后发起新一轮，断言注入的证据消息顺序、planner 输入包含证据、标记被消费；过期 / 未命中时退化为普通新一轮不报错。
- 防循环：历史为「assistant 提问文本 + user 回答」时，planner 不再规划询问步，缺参判定不再要求再次提问。
- 工作流路由：标记含 `node_id` 时跳过意图分类直达该节点；节点不存在时走正常路由；`is_test` 场景同样续接。
- K8s：分析后终止并写入 `k8s_repair_mode` 标记与明细；下一轮按归一结果直接产出 `repair_diff_report`；归一失败时标记忽略；能力门禁未声明时不进入该流程。
- 超预算：超限时终止并推卡，无同 run 放宽额度路径。
- 多入口会话 key：四个入口分别解析出稳定 `conversation_key`；技能调试页 `thread_id`、Studio 节点测试 `session_id` 缺失时不续接且不报错。
- 前端：`UserChoiceCard` 点选触发发送回调并进入已回复态；手输后卡片进入已回复态；历史回放按「其后是否有用户消息」判定；Storybook 补已回复态。
- 改写或删除的既有测试：`test_user_choice_wait.py`、`test_pending_hitl.py`、`test_user_choice_guard.py`（保留 guard 部分）、`test_deepagent_runtime_policy.py`、`test_deepagent_engine_service.py`、`test_chat_service_k8s_instance_selection.py`、`test_k8s_config_analysis_rendering.py`、`test_agui_stream.py`、`test_nested_stream_bridge.py` 中与阻塞等待相关的断言；`web/scripts/user-choice-card-select-test.ts`、`custom-chat-sse-structured-choice-test.ts`。
- 日志：按 `backend-engineering.md` §8 补稳定模板与惰性参数断言；标记写入 / 命中 / 过期为 INFO 单行，证据体积只记 token 数不记内容。

## Out of Scope

- `request_human_approval` 审批通道的终止化与跨轮语义。
- LangGraph checkpointer / `interrupt()` 级别的真正执行恢复；本变更用会话缓存做轻量续接。
- 把剩余计划步骤持久化并跨轮续跑（下一轮重新规划）。
- 各业务工具返回体积的压缩策略。
- 旧会话历史数据迁移。
- 卡片视觉改版（仅新增已回复态）。

## Further Notes

- Grill 共识记录（2026-10-10）：
  - 方案取舍：否决「只删工具保留阻塞通道」与「删工具改纯文本提问」，选定「卡片保留 + 发出即结束」（方案 C）。
  - K8s 修复链路保留两步选择，改跨轮续接（B1），不改为默认维度直出。
  - 前序工具证据跨轮带入（Y），不接受重跑（X），不引入 checkpointer（Z）。
  - 调试入口由前端生成会话 UUID（A），四个入口行为一致。
  - 工作流下一轮定向到提问节点（A），替代 `pending_hitl`。
  - 超预算确认改终止式保留卡片（A）。
  - 审批工具本次不动（A）。
  - 硬要求：用户回复后卡片必须关闭，不可残留可操作状态。
- 关键事实依据：跨轮历史只含可见文本（`skill_channel_chat_service.py::visible_assistant_text`、`node.py::add_chat_history_node`）；工具调用时 AIMessage 的 `content` 为空，问题在 `tool_calls.args`，不合成文本则问题本身不进历史，这是重复提问的根因；全仓无 LangGraph checkpointer；`jump_to="end"` 终止模式已在 `planned_execution_limits.py` 使用。
- 验收标准：提问后 run 在秒级结束且无 120s 等待；用户 30 分钟内回答时前序工具不重跑、不重复提问；点卡片与手输结果一致；回答后卡片不可再操作；K8s 配置检查 → 修复对比闭环在技能调试页可完整走通；企微/钉钉等文本渠道能看到带编号选项的提问文本。
