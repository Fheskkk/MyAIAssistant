# WS 实时消息契约（v1，2026-12-20）

服务端 WebSocket 的唯一帧契约。**代码常量唯一事实源**：`src/adapters/web/ws_contract.py`
（帧类型、必填字段、确认终态、关闭码、出站帧校验 `frame_spec_errors`）。
本文与常量不一致时以本文为准，但必须同时改常量与「黄金帧」测试
（`tests/unit/test_ws_contract_frames.py`），否则 CI 失败。

适用范围：

- 下行（服务端 → 客户端）`WS /stream/{session_id}`：对话流、语音、确认、运行态；
- 上行（客户端 → 服务端）`WS /stream/{session_id}/audio`：实时语音采集；
- 下行同连接上的壳控制帧 `capture_request`（工具触发的截屏），壳在任一上行/下行
  通道回 `capture_result` / `capture_error`。

不在本契约内：HTTP `/chat`、`/history`、`/audio`、`/assets` 等（见
`docs/design/api-inventory.md` 与 `docs/api/openapi.json`）。

---

## 1. 通用规则

| 规则 | 内容 |
| --- | --- |
| 传输 | 每帧一条 WS 消息。业务帧一律 JSON 文本帧（UTF-8，`ensure_ascii=False`）；`audio_chunk` 例外，后面紧跟一条二进制帧（PCM16 LE）。 |
| 鉴权 | `?token=<ASSISTANT_API_TOKEN>` 查询参数，accept 前校验；失败 `close(4401)`，不 accept、零注册。未配置令牌时只放行回环地址。 |
| 信封 | 必有 `type`（字符串）；带 `session_id`（可为 `null`，表示广播帧；`done` 除外，它不带该键）。 |
| 扩展性 | 客户端必须忽略未知 `type`、未知字段、畸形帧（非 JSON / 非对象 / 字段类型不符），且**不得**因此结束本轮、断开连接或弹出错误。服务端同样忽略不认识的上行文本帧（`/audio` 除外，见 §6）。 |
| 禁止的旧帧 | `tool_call` **不是**契约帧，服务端从不发送。桌面端 `frontend/src/ws/stream.ts:307-315` 的解析分支是死代码，必须删除（不得改为由服务端发送）。 |
| 不重放 | 服务端不保存帧，断连即丢；仅「从未连过的会话」有首连前有界缓冲（§5）。 |
| 无帧 ID | 协议不带全局帧序号；去重靠各帧自带业务键（§7）。 |

---

## 2. 下行数据帧（`/stream/{sid}`）

字段列中 **✓** = 必填（键必须存在，值可为 `null`，除非另注）。

### 2.1 文本与收尾

```json
{"type":"chunk","session_id":"ses_ab12","delta":"你好"}
{"type":"done"}
```

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `chunk` | `session_id` ✓、`delta` ✓（非空字符串） | 助手回复的增量文本；同一轮可 0..N 帧。 |
| `done` | 无 | 本轮投递收尾标记，**每条助手回复恰一帧**；不带 `session_id`。客户端据此收起流式光标。`done` 缺席（异常轮）时以 `run_state` 终态为准。 |

### 2.2 语音合成

```json
{"type":"audio_chunk","session_id":"ses_ab12","speech_id":"sp_7f3a","generation":2,"seq":0,"sample_rate":24000,"channels":1,"encoding":"pcm16"}
<binary: PCM16 LE mono>
{"type":"audio_done","session_id":"ses_ab12","speech_id":"sp_7f3a","generation":2,"seq":0}
{"type":"audio","session_id":"ses_ab12","asset_id":"ast_0123…","format":"wav","seq":0,"speech_id":"sp_7f3a","generation":2}
```

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `audio_chunk` | `session_id`、`speech_id`、`generation`、`seq`、`sample_rate`、`channels`、`encoding` | 流式音频头；**紧跟一条二进制帧**为该头对应的 PCM（`pcm16`、单声道）。单块 >256KB 时按 `part=0..n-1` 拆成多对「头+二进制」，`seq` 不变、`part` 仅在拆分时出现；`generation` 用于丢弃被打断旧轮的迟到音频。 |
| `audio_done` | `session_id`、`speech_id`、`generation`、`seq` | 该句音频的权威结束（**不是**本轮结束）；`seq` 是句内序号。 |
| `audio` | `session_id`、`asset_id`、`format`、`speech_id`、`seq`、`generation` | 该句已落盘的完整音频资产引用（非流式整句，或流式句的留档 WAV）。`asset_id` 形如 `ast_<32 hex>`。 |

### 2.3 轮末增强帧

```json
{"type":"tool_result","session_id":"ses_ab12","call_id":"call_9a","tool_name":"generate_image","assets":["ast_0123…"]}
{"type":"citations","session_id":"ses_ab12","citations":[{"source":"knowledge","source_type":"知识库-个人资料","sources":["knowledge"],"filename":"论文.pdf","location":"第 3 页","event_id":"","version_hash":"","path":""}]}
{"type":"emotion","session_id":"ses_ab12","label":"happy"}
```

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `tool_result` | `session_id`、`call_id`、`tool_name`、`assets`（非空 `ast_` 串数组） | 本轮工具产出的资产引用（前端工具卡渲染图片/文件）。仅当工具确实产出资产才发。 |
| `citations` | `session_id`、`citations`（对象数组） | 本轮知识引用；条目含 `filename`、`location`，可选 `source`、`source_type`、`sources`、`event_id`、`version_hash`、`path`、`start`、`end`、`excerpt`。零引用不发帧。 |
| `emotion` | `session_id`、`label`（非空字符串） | 本轮末位内容帧（形象表情）；可能缺席（形象关闭/生成失败），缺席不影响收尾。 |

### 2.4 运行态与指令

```json
{"type":"run_state","session_id":"ses_ab12","turn_ref":"evt_77","state":"completed"}
{"type":"command","session_id":"ses_ab12","name":"ingest-status","result_summary":"摄取状态：…","args":{}}
```

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `run_state` | `session_id`、`turn_ref`、`state` | 内核回合终态（`turn_execution` 已落账后才发）。`state ∈ completed / failed / cancelled`。`/chat/stop` 返回的 accepted **不等于**已停止，以此帧为准。`turn_ref` 与 `POST /chat` 响应的 `turn_ref` 配对。 |
| `command` | `session_id`、`name`、`result_summary`、`args` | 斜杠指令结果（当前仅 `/ingest-status`）；指令不产 `chunk`、不落消息。 |

### 2.5 高危动作确认

```json
{"type":"confirm_request","session_id":"ses_ab12","id":"prop_5c…","proposal_id":"prop_5c…","scene":"promote_to_permanent","question":"把临时资料「笔记.md」转入长期知识库吗？确认前不会迁移。","options":["确认","取消"]}
{"type":"confirm_result","session_id":"ses_ab12","id":"prop_5c…","proposal_id":"prop_5c…","status":"executed","message":"已确认并执行。"}
```

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `confirm_request` | `session_id`、`id`、`proposal_id`、`scene`、`question`、`options` | 服务端登记高危提案后下发。`id == proposal_id`；`options` 固定 `["确认","取消"]`。客户端**必须把 `proposal_id` 原样带回**（见 §3.1）。 |
| `confirm_result` | `session_id`、`id`、`proposal_id`、`status`、`message` | 确认终态回执。`status ∈ executed / rejected / expired / failed / unknown`；`message` 为给用户看的中文（与 HTTP 响应同源）。 |

`confirm_result` 的产生时机：

1. 真实状态跃迁（确认执行、拒绝、超时、执行失败）→ 观察缝推一帧；
2. 客户端提交了**无跃迁**的确认（重复确认、配对不上的失效提案）→ 服务端补发一帧
   （`unknown` 或原终态），保证点确认一定有回执；
3. 同一请求的 `POST /chat` 响应体也带 `confirm: {proposal_id,status,message}`，
   作为 WS 恰好断线时的兜底。

### 2.6 语音上行投影

```json
{"type":"asr_partial","session_id":"ses_ab12","text":"今天天气"}
{"type":"user_message","session_id":"ses_ab12","event_id":"evt_88","ts":"2026-12-20T19:20:00+08:00","content":"今天天气怎么样","channel":"web","assets":["ast_0123…"]}
{"type":"asr_discarded","session_id":"ses_ab12"}
{"type":"user_activity","session_id":"ses_ab12","interrupted_speech_id":"sp_7f3a","generation":2}
```

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `asr_partial` | `session_id`、`text` | 实时识别的中间结果（仅流式识别时）；不落事件。final 不发本帧（落账后走 `user_message` + 正常 `chunk` 流）。 |
| `user_message` | `session_id`、`event_id`、`ts`、`content`、`channel`；可选 `assets` | 语音最终转写落账后的用户消息投影（权威事实已先落盘）。客户端据此上屏用户气泡，并按 `event_id` 去重。 |
| `asr_discarded` | `session_id` | 自动收尾（VAD/60s）且转写为空 → 本轮丢弃；UI 立即重新收音。 |
| `user_activity` | `session_id`、`interrupted_speech_id`（可为 `null`）、`generation` | 打断已被接受（上行 `interrupt` 命中）。`null` = 未命中具体句（仅停 LLM 运行）。 |

### 2.7 壳控制帧

```json
{"type":"capture_request","request_id":"cap_9e…"}
```

| type | 必填字段 | 方向 | 语义 |
| --- | --- | --- | --- |
| `capture_request` | `request_id` | 服务端 → 壳（同一下行连接） | 请壳截屏；壳回 `capture_result` / `capture_error`（§3.2）。仅当工具触发且该会话恰有一条下行连接时下发；壳离线/多壳 → 请求侧结构化失败，不阻塞对话。 |

### 2.8 形象动作帧

```json
{"type":"avatar_action","session_id":"ses_ab12","request_id":"ava_9f2c1a3b4c5d","avatar_id":"hiyori","action":"motion","capability_id":"motion:Idle:1","fade_ms":300}
{"type":"avatar_action","session_id":"ses_ab12","request_id":"ava_1a2b3c4d5e6f","avatar_id":"hiyori","action":"clear_expressions","fade_ms":300}
```

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `avatar_action` | `session_id`、`request_id`、`avatar_id`、`action`、`fade_ms`；非 `clear_expressions` 时另需 `capability_id` | 模型显式调用形象工具（`avatar_set_expression` / `avatar_play_motion` / `avatar_clear_expression`）后，服务端向该会话**全部连接**下发。`action ∈ expression_on / expression_off / clear_expressions / motion`；`capability_id` 是 `avatar.json` 里的稳定 id（`exp:<Name>` / `motion:<组名>:<索引>` / `vts:<HotkeyID>`），**帧里不含任何文件路径**——客户端在自己已加载的 descriptor 里查，查不到就忽略整帧；`request_id` 只用于日志对账；`fade_ms` 是淡入淡出建议值。 |

- 产生时机：工具执行体内校验通过后立即下发（在 `tool_result` 落账之前），属于插叙帧，不改变本轮 `chunk*` 的连续性。
- 旧客户端/未实现该帧的端（安卓 v1 无 Live2D）按 §8 忽略未知帧，连接与对话不受影响。
- 本轮模型显式调用过形象工具时，服务端**跳过**轮末关键词 `emotion` 帧（避免分类器覆盖模型自己的选择）；`done` 照发。
- 无活动连接：服务端不发送，工具返回「当前没有能显示形象的桌面端」；不落事件、不影响对话收尾。

---

## 3. 上行帧

### 3.1 `/stream/{sid}`（文本控制帧）

客户端只允许发以下三类（服务端忽略其余文本，连接保持）：

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `interrupt` | 无（可选 `speech_id`） | 打断：取消当前轮语音与 LLM 运行；缺 `speech_id` 时命中该会话当前轮。成功后服务端推 `user_activity`。 |
| `capture_result` | `request_id`、`image_b64`、`metadata`（对象） | 截屏成功回帧；图像解码后 ≤10MB。 |
| `capture_error` | `request_id`、`kind` | 截屏失败回帧；`kind ∈ black_screen / permission_denied / capture_failed`。 |

确认**不走** WS：客户端用 `POST /chat` 的 `interactive_action`
（`{"action_id": …, "payload": {"value": {"proposal_id": "prop_…", "accepted": true|false}}}`），
响应体 `confirm` 即终态。WS 上行的确认帧不存在，服务端也不接受。

### 3.2 `/stream/{sid}/audio`（实时语音采集）

- **二进制帧**：`b"MAAS"` + `u32le sample_rate` + PCM16 LE 单声道裸数据。
  `sample_rate ∈ {16000, 48000}`，且同一连接中途不得变更；单帧时长 ≤ `max_frame_ms`
  （`speech.yaml` 的 `params.asr.max_frame_ms`）；整次累积 ≤60s（超限自动收尾）。
- **文本控制帧**：

| type | 必填字段 | 语义 |
| --- | --- | --- |
| `end` | `reason ∈ manual / auto` | 正常收尾并转写；`reason` 缺失/非法 → 1003 关闭，零事件零资产。 |
| `cancel` | 无 | 丢弃本次录音（零事件零回复），随后 1000 关闭。 |
| `interrupt` | 无（可选 `speech_id`） | 打断在播语音，采集继续（不是回合结束）。 |
| `capture_result` / `capture_error` | 同 §3.1 | 录音期间壳也可经此连接回截屏帧。 |

未知 `type`、非 JSON 文本帧 → `close(1003)`（音频数据路径严格，避免把垃圾帧当音频）。

---

## 4. 顺序、并发与轮边界

### 4.1 一轮正常回答的帧序

```
chunk*  →  (audio_chunk + binary)* / audio_done*  →  audio*  →
[tool_result*]  →  [citations]  →  [emotion]  →  done  →  run_state
```

- `emotion` 是末位内容帧；`done` 一定在 `emotion` 之后（`emotion` 缺席时 `done`
  仍发）；`run_state` 在 `done` 之后（同一轮内）。
- `tool_result` / `citations` 仅在有钱包/引用时出现，位于 `done` 之前。
- 取消/失败轮可能**没有** `done`（投递检查点失败或流中断），此时只靠
  `run_state` 收尾；客户端不得假设 `done` 必然到达。
- `confirm_request` / `confirm_result` / `command` / `user_activity` /
  `asr_partial` / `user_message` / `asr_discarded` / `avatar_action` 是**插叙帧**：可出现在任意轮
  之间，不改变本轮 `chunk*` 的连续性，也不替代 `done`。
- `audio_chunk` 头与紧随的二进制帧必须在帧锁内成对到达；同一条连接上不会把别的
  帧插进这一对之间。

### 4.2 多连接

同一会话语义上只有一个 UI 连接；服务端按 `session_id` 广播到该会话全部连接
（重连竞态时可能短暂两条）。`session_id=null` 的广播帧（proactive 通知）发给全部连接。
`done` 不带 `session_id`，多会话复用一个连接的客户端必须自行按「当前活动会话」归属。

---

## 5. 断线重连

| 场景 | 服务端行为 | 客户端要求 |
| --- | --- | --- |
| 从未连过、一轮已在跑 | 文本类帧（`chunk` 等）进首连前有界缓冲（默认 2s / 64 帧，`speech.yaml params.web.render_buffer_s/frames`）；注册时按序回放，超龄/超量丢弃并记日志。`confirm_request` 同样可缓冲；`confirm_result` 不缓冲。 | 首连后先消费回放帧，再消费实时帧（同一连接天然有序）。 |
| 曾经连过、随后断开 | 断连即注销，后续帧**直接丢弃**，不缓冲不重放。 | 重连后不假设能补齐丢失的增量；用 `GET /history`（全局时间线/锚点）对账最终消息，按 `event_id` 去重。 |
| 重连期间用户点了确认 | 终态帧可能丢；`POST /chat` 响应体 `confirm` 必带终态。 | 以 HTTP 响应更新确认卡；重连后如仍显示待确认卡片，可再次提交（幂等，重复确认返回原终态）。 |
| 重连后确认卡状态未知 | 不回放历史确认请求。 | 重新拉取页面/会话快照，或让用户再次操作；不得据「没收到帧」推断失败。 |

服务端从不要求客户端发心跳；浏览器/系统 TCP 层负责保活。客户端可自行设置连接
看门狗（桌面端 5s 连接超时）并指数退避重连（500ms 起、5s 封顶，两端现状）。

---

## 6. 错误与关闭语义

**没有通用 `error` 帧。** 错误按面表达：

| 面 | 表达 |
| --- | --- |
| 鉴权失败 | accept 前 `close(4401)`，零注册零帧。 |
| 帧协议违规（`/audio`） | `close(1003/1009)`，日志记原因，零事件零资产。 |
| 同会话第二条上行 | `close(1008)`，先到者不受影响。 |
| ASR/资产存储未装配 | `close(1013)`。 |
| 上行正常收尾 | `close(1000)`（`end` 完成后或 `cancel` 后）。 |
| 本轮模型/工具失败 | `run_state{state:"failed"}`；若有部分文本，仍以 `chunk*` 展示，`done` 可能缺席。 |
| 音频合成/落盘失败 | 静默跳过该句 `audio`/`audio_chunk`，不影响文本与 `done`（增强面不连坐）。 |
| 确认执行失败 | `confirm_result{status:"failed"}` + `POST /chat` 响应 `confirm.status=failed`；HTTP 仍 202（确认已被消费），不是 5xx。 |
| 下行收到二进制帧 | `close(1003)`（下行只接受 JSON 文本帧）。 |
| 未知/畸形下行文本帧 | 忽略、保持连接（前向兼容）。 |

关闭码汇总（唯一定义在 `ws_contract.py`）：`1000` 正常、`1003` 不支持、
`1008` 策略拒绝、`1009` 过大、`1013` 暂不可用、`4401` 未授权。

---

## 7. 顺序与去重键

| 帧 | 去重键 | 说明 |
| --- | --- | --- |
| `user_message` | `event_id` | 与 `GET /history` 的同一事件同 id；重复帧不得产生第二个气泡。 |
| `chunk` | 无 | 纯增量，不重发；重连丢失由历史对账兜底。 |
| `audio` | `(speech_id, seq)` | 同一句同一序号只播一次；重复帧忽略。 |
| `audio_chunk` | `(speech_id, seq, part)` | `part` 缺省为 0；重复帧丢弃，避免叠音。 |
| `audio_done` | `(speech_id, seq)` | 幂等。 |
| `tool_result` | `(call_id, assets)` | 同一 `call_id` 以一次为准。 |
| `citations` | 每轮最后一次 | 后到覆盖先到。 |
| `emotion` | 每轮最后一次 | 后到覆盖先到。模型本轮调用过形象工具时该帧缺席。 |
| `avatar_action` | `request_id` | 日志对账用；`capability_id` 不在本地 descriptor 里 → 忽略整帧（形象刚切换的竞态自然消解）。 |
| `confirm_result` | `proposal_id` | 终态幂等：同一提案的后到终态覆盖先到，不重复弹提示。 |
| `run_state` | `(turn_ref, state)` | 幂等。 |
| `command` / `asr_*` / `user_activity` | 无稳定 id | 展示型，重复可接受。 |

服务端保证：同一轮内 `chunk` 不重复；`done` 每轮最多一帧；`confirm_result`
只在真实跃迁或无跃迁提交时各发一次（不会对同一状态连续发两次）。

---

## 8. 未知帧处理

- **客户端**：未知 `type`、未知字段、字段类型不符、非 JSON、非对象 → 丢弃该帧，
  不改流式状态、不结束本轮、不断连、不弹错误。`type` 缺失/非字符串同样丢弃。
  严禁把未知帧当 `done`。
- **服务端**：`/stream/{sid}` 上未知上行文本帧忽略（保留连接）；
  `/audio` 上未知文本帧按 1003 关闭（采集通道严格）；下行收到二进制帧按 1003 关闭。
- 新增帧类型时：先加常量与契约表 → 服务端灰度发送（客户端旧版按未知帧忽略）→
  两端解析器上线 → 才允许把该帧作为行为前提。

---

## 9. 两端改造清单（本轮不改客户端代码，按此执行）

> 本轮只改服务端、文档与测试。以下为 `frontend/`、`mobile/` 的后续改造项，
> 必须在同一批合并前完成（不留长期双轨）。

### 9.1 桌面端（`frontend/`）

| 文件 | 行为 | 测试点 |
| --- | --- | --- |
| `src/ws/stream.ts:307-315` | 删除 `tool_call` 解析分支与 `ToolCallEvent`（若无人使用则一并删）。服务端从不发该帧。 | `parseStreamFrame('{"type":"tool_call",…}')` 返回 `{}`；未知帧不改 `done` 状态。 |
| `src/ws/stream.ts`（`ParsedStreamFrame` / 事件分发） | 新增 `confirm_result` 解析：`{confirmResult:{proposalId,id,status,message}}`；`status` 非法/缺失 → 忽略整帧。 | 合法/畸形/未知 status 三例；不触发 `onDone`。 |
| `src/ws/stream.ts:592` 附近分发 | 新增 `onConfirmResult` handler。 | 回调只被调用一次；`proposalId` 透传。 |
| `src/views/ChatView.vue:1512-1540`（`respondCard`） | 不再无条件 `interactive.status='done'`：以 `POST /chat` 响应的 `confirm.status/message` 决定卡片终态；`onConfirmResult` 到达时按 `proposalId` 找到卡片并更新（含 `failed/expired/unknown` 文案）。 | 成功/拒绝/超时/失败/未知/重复点击六例；重复点击不重复发请求（`busy`）。 |
| `src/views/ChatView.vue:664-685` | `confirm_request` 已用 `proposal_id`；补「重连后卡片仍待确认可再次提交，响应幂等」的兜底逻辑。 | 断开 WS 后点确认仍拿到终态。 |
| 其余帧 | 只读核对：`chunk/done/audio*/emotion/tool_result/citations/run_state/command/user_message/asr_*/user_activity` 与本文一致，无需改。 | 黄金帧夹具快照测试（可选）。 |
| `src/ws/stream.ts`（解析与分发） | 新增 `avatar_action` 解析：`{avatarAction:{avatarId,action,capabilityId,fadeMs}}`；`action` 非法或 `capability_id` 不在本地 descriptor 的能力清单里 → 忽略整帧。分发到 `runtime.ts` 既有 `toggleExpression(id,on)` / `playAction(id)` / `clearExpressions()`。 | 四种 `action` 各一例；未知 id 忽略；畸形帧不触发 `onDone`。 |
| `src/companion/runtime.ts` + `stores/companion.ts` | AI 设置的表情 TTL 40s（客户端定时器，与 30s 情绪衰减同型）；打断/新一轮时清 AI 表情、保留用户手点表情。 | 40s 后回中性；打断清 AI 表情；手点表情不被清。 |

### 9.2 安卓端（`mobile/`）

| 文件 | 行为 | 测试点 |
| --- | --- | --- |
| `src/ws/stream.ts:182-195` | `confirm_request` 补 `proposal_id`、`scene`（当前只取 `id/question/options`）；缺 `proposal_id` 时回退 `id`。 | 解析结果含 `proposalId`；畸形帧忽略。 |
| `src/ws/stream.ts`（switch） | 新增 `confirm_result` 分支 → `{confirmResult:{proposalId,status,message}}`；未知 status 忽略。 | 合法/畸形两例。 |
| `src/ws/stream.ts:328` 附近 | 新增 `onConfirmResult` handler。 | 回调一次。 |
| `src/stores/chat.ts:923-943`（`respondConfirm`） | 不再「POST 成功即关卡片」：读响应 `confirm`，按终态显示结果（失败保留卡片与提示）；`onConfirmResult` 同步更新 `confirmCard`（按 `proposalId` 匹配）。 | 成功/拒绝/超时/失败/未知/重复点击。 |
| `src/stores/chat.ts:837-841` | `onConfirmRequest` 存 `proposalId`。 | 提案 id 透传到提交请求。 |
| 未识别的帧 | `emotion/tool_result/citations` 目前忽略——如产品需要展示引用/表情/工具图，再按本文补解析；不展示则继续忽略（合规）。 | 未知帧不改流式状态。 |

两端共同验收：`tool_call` 全仓零引用；`confirm_result` 有解析与 UI 终态；
点确认在 WS 断线时仍能从 HTTP 响应看到结果；畸形/未知帧不中断对话。

---

## 10. 变更记录

| 版本 | 日期 | 变更 |
| --- | --- | --- |
| v2 | 2026-12-20 | 新增下行 `avatar_action`（形象表情/动作，追加式）：`action ∈ expression_on / expression_off / clear_expressions / motion`，`expression*/motion` 必带 `capability_id`、`clear_expressions` 不得带；帧内不含文件路径。模型显式调用形象工具的回合跳过关键词 `emotion` 帧。旧客户端按未知帧忽略。 |
| v1 | 2026-12-20 | 首版：统一 16 个下行数据帧 + 壳控制帧 + 两条上行通道；删除 `tool_call`；`confirm_result` 补齐 `unknown` 与无跃迁回执；`POST /chat` 响应体新增 `confirm`；下行二进制帧 1003。 |
