# AI 自主性（A8）：边界、开关与降级

> 本文是 A8 的契约说明：主对话直调工具、主动消息回流、知识零点击召回、工具预算
> 自适应、中档资料摘要用模型。**接口契约与数据库结构不变**；所有新增行为都有明确
> 开关或降级路径。实现见 `src/kernel/`、`src/tools/`、`src/knowledge/`。

## 0. 一句话结论

程序负责边界与事实（哪些工具、最多几次、授权闸、确认流、成本上限），模型负责
语义（是否调用、说什么、要不要检索、如何取舍）。A8 只把「本来就要模型判断的事」
从固定规则里放出来，没有放宽任何写权限与授权闸。

## 1. 工具权限矩阵

| 工具族 | 读/写 | 主对话（A8 后） | 任务执行体 | 说明 |
| --- | --- | --- | --- | --- |
| `conversation_search/read` | 只读 | 直调 | 白名单 | 对话原文回忆 |
| `knowledge_search/read` | 只读 | 直调 | 白名单 | 只在已授权库内检索 |
| `knowledge_libraries` | 只读 | 直调 | 白名单 | 只列 `ai_access=true` 的库；目录不常驻 system 段 |
| `read_file` / `list_files` | 只读 | **直调（A8 新增）** | 白名单 | 物理白名单根 + 库授权 allow-list，失败关闭 |
| `intention_list` | 只读 | **直调（A8 新增）** | 白名单 | 只重放 `intention_*` 事件 |
| `intention_create`（today/week） | 写 | **直调（A8 新增）** | 白名单 | 低风险意图，直接落账 |
| `intention_create`（month/year） | 写 | **直调，但走确认流** | 白名单 | 提案 → 用户确认 → 才落账 |
| `intention_update` / `complete` | 写 | **直调（A8 新增）** | 白名单 | 可补偿、可再变更 |
| `intention_cancel` | 写 | **直调，但走确认流** | 白名单 | 任何取消都必须用户确认 |
| `accounting_*` | 读写 | 直调 | 白名单 | 既有行为不变 |
| `request_tool_extension` | 无副作用 | **直调（A8 新增）** | 不提供 | 仅主对话；每轮最多批准一次 |
| `web_search` | 只读（外部） | 仍 `dispatch_task` | 白名单 | 不扩大主对话外部调用面 |
| `claude_code` / MCP / 批量任务 | 外部副作用 | 仍 `dispatch_task` | 部分/不提供 | 高风险与长任务隔离不变 |
| 文件写入 | 写 | 无该工具；仍 `dispatch_task` | 经任务环 | A8 不新增写文件能力 |

**红线**：授权闸（`LibraryReadGate` / `LibraryAccess`）与高风险确认流
（`ConfirmFlow` 的 `dangerous_op`）零改动。越权调用仍由执行器白名单硬拒并留
`tool_result(ok=false)` 审计事件。

## 2. 主对话直调（第一批）

- 白名单唯一来源：`src/main.py::_dialogue_tool_whitelist()`；直调集合唯一来源：
  `src/kernel/dialogue_tools.py::DIRECT_TOOL_NAMES`（有测试守护两者一致）。
- 新增进白名单：`intention_create/update/complete/cancel/list`、
  `read_file`/`list_files`、`request_tool_extension`。
- 直调工具的结果回传同一个模型继续生成；写意图类工具执行后刷新 `IntentionView`
  （`intention_list` 与文件/知识只读工具不刷新）。
- 工具语义边界（description 与实现同文件）：
  - `intention_create(horizon=month|year)` 与 `intention_cancel` 返回确认提案文案，
    模型必须转告用户去确认；未确认零落账。
  - `read_file/list_files` 只能读「已授权且未退役」的知识库子树与已授权的日记目录；
    拒绝文案统一，不带服务器路径。
- system 指令同步改写（`src/kernel/context.py::SYSTEM_DIRECTIVES`）：明确哪些工具
  可以直调、哪些仍必须 `dispatch_task`，避免模型「空口声称已执行」。

## 3. 主动消息回流（第一批）

- 主动消息仍然只落 `session_id=None` 的系统级会话（`ProactivePublisher.publish`
  唯一出口），**不新增会话结构、不复制消息事件**。
- `ProactiveInbox`（`src/kernel/proactive_ring.py`）记录最近一条主动消息：
  - 同一进程内：`publish` 后立即在内存记下；
  - 重启后：首次用户轮懒扫描一次事件流取最近一条 `message(proactive=True)`。
- 每个会话对同一条主动消息只注入一次：在 `Kernel._run_turn` 开始时
  `begin_turn(sid)`，本轮 `ContextBuilder` 把一句只读提示追加到 system 段：
  「你最近主动发给用户的话（只读参考，不是用户发言）……」。轮结束
  `end_turn(sid)` 清理。模型在工具回传轮仍能看到同一句提示（同一轮内稳定）。
- 注入是进程内只读参考，不落事件、不改历史、不影响渠道回执；`ContextBuilder`
  缺席该源时行为与今天完全一致。

## 4. 知识零点击召回（第二批）

- 只在该轮**没有显式选库**、且 `retrieval.auto_recall=true` 时触发；默认
  **关闭**，关闭时行为与今天完全一致。
- 召回范围 = `LibraryAccess.authorised_ids()`（已授权库）；未授权库永不检索。
  授权记录缺席/损坏 → 空集合 → 不召回（失败关闭）。已选库的轮仍走既有定向检索，
  不叠加零点击召回。
- 小 k：`retrieval.auto_recall_k`（默认 3，正数）；检索失败降级为只注入 pending，
  不影响回答。
- 出处：命中沿用知识 chunk 的 `filename/title/location` 前缀（translate 已有
  「参考资料·上传资料」档），模型能看到来源；命中原因即检索 query 本身
  （当前用户消息原文）。

## 5. 工具预算自适应（第二批）

- 基础预算仍是 `MAX_TOOL_CALLS_PER_TURN = 8`（主对话）。
- 新增 `request_tool_extension`：模型在本轮工具次数用尽、但理由充分时调用一次，
  本轮预算 **+4**（`extension_calls=4`），每轮最多一次；第二次调用返回「已用过」
  文案且不再增加预算。
- 只有主对话与接力交付轮启用；定时任务环（`budget_unit=tool_rounds`）不提供该工具。
- 收尾兜底顺序：延期后仍超限 → 注入收尾指令 → 仍无文本才落固定兜底句
  （`TOOL_CAP_FALLBACK_TEXT`，标记 `system_notice=tool_cap_fallback`，对话原文库不收录）。
- 预算变化可观测：申请/批准写 warning/info 日志；`tool_call`/`tool_result` 事件
  照常落账，观测页按工具次数统计即可看到。

## 6. 中档资料摘要用模型（第二批）

- 开关：`knowledge.summary_model`（默认 **false**）。关闭时完全走现有规则摘要
  （标题层级 + 首句），行为不变。
- 开启后：中档资料（`small_tier_max_chars ≤ 长度 ≤ large_tier_min_chars`）入库后，
  由 `compress` 角色（缺席回退 `task_runner`/chat 既有回退链）异步生成摘要；
  成功后替换待注入态的规则摘要，失败/超时/空结果自动保留规则摘要。
- 不阻塞上传：上传接口先按规则摘要返回，模型摘要作为后台任务执行（单任务超时
  20s，失败只落日志）。大档仍保留规则摘要 + 全文入库 + `file_search`，不改既有取舍。
- 摘要文本受 `summary_max_chars` 上限约束；不新增事件类型、不改数据库。

## 7. 默认值与回滚

| 行为 | 默认 | 回滚方式 |
| --- | --- | --- |
| 主对话直调意图/只读文件 | 开启 | 从 `_dialogue_tool_whitelist` 移除即可，无数据迁移 |
| 主动消息回流 | 开启（每会话每条一次） | 不注入 `proactive_source`（`ContextBuilder` 缺省无该源） |
| 知识零点击召回 | **关闭** | `retrieval.auto_recall: false`（默认值） |
| 工具预算延期 | 开启（每轮最多一次 +4） | 不传 `extension_tool_name`（`AgentRunner` 缺省关闭） |
| 中档摘要用模型 | **关闭** | `knowledge.summary_model: false`（默认值） |

## 8. 审计与观测

- 越权：执行器白名单硬拒 → `tool_result(ok=false)` + warning 日志（工具本体零触达）。
- 确认流：`intention_create(month/year)`、`intention_cancel` 的提案与确认仍走
  既有 `interactive_action` 事件，审计口径不变。
- 零点击召回：debug 日志记录库集合与命中数；不新增事件字段。
- 预算延期：info 日志记录「第 N 轮批准延期 +4」，`tool_call` 事件照常留痕。
- 摘要模型：info 日志记录替换成功/失败原因；失败不回写规则摘要以外的状态。
