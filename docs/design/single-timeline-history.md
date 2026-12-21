# 历史记录统一与单时间线：现状梳理与可执行改造方案

> 基线：`main = e2c19b30ec44a48b735e5b179b7acc84528c6e09`（已 `git fetch --all --prune`，
> `main`、`origin/main`、`origin/HEAD` 三者一致）。
> 调研方式：只读代码与文档，未修改 `src/`、`frontend/`、`mobile/`，未提交、未推送。
> 本文所有结论都给出仓库内文件与行号；行号以本基线为准。
>
> 产品边界（本文的前提，不重新讨论）：一个服务端只有**一条全局时间线**，
> 没有会话列表、没有新建对话、没有会话切换；历史在同一窗口向上无限翻；
> 消息查找覆盖全部历史，由服务端检索。PC 与安卓是这条时间线的两个壳，
> 连同一个服务端就共享同一段对话，换服务端才换时间线。
>
> 术语说明：本文不把「会话」当作产品对象——没有会话列表、没有新建、没有切换。
> 文中的 `session_id` 只指**事件表的一列**与**内部路由参数**，不是用户可见对象；
> 客户端不生成、不保存、不提交它。

---

## 0. 结论摘要

1. **时间线的身份现在挂在客户端上，这是当前所有不一致的根**：桌面端启动时
   `sessionId=''`，首次发送才 `POST /session` 取一个新 id
   （`frontend/src/views/ChatView.vue:236,805-814`）；安卓端把上次的 id 按
   「服务器 + 令牌」分区持久化再恢复（`mobile/src/stores/settings.ts:55-90,145-155`、
   `mobile/src/stores/chat.ts:268-276`）。内核按 `session_id` 折叠上下文
   （`src/kernel/kernel.py:330-331,993-1000`、`src/kernel/replay.py:108-146`），
   所以桌面端每次重启都换一段上下文，而界面显示的却是同一条全局时间线；
   两台设备各说各话，却共用一张列表。
2. **历史读面已经是全局的，写面和折叠不是**：`GET /history` 读的是全部 message
   事件（`src/adapters/web/__init__.py:3790-3802`），但 `session_id` 仍可作为过滤
   条件（`src/adapters/web/routers/history.py:122-131`），WS 仍按 `session_id`
   分桶广播（同文件 `src/adapters/web/__init__.py:817-860`），折叠仍按
   `session_id` 分桶（`src/kernel/kernel.py:997-1000`）。**只改一半就是当前状态**。
3. **目标模型：session_id 降级为来源标记，不再切分任何东西**。一条时间线 =
   一套折叠上下文、一路 WS 广播、一套历史游标、一套临时资料清理规则。
   事件表 `session_id` 列照旧写入（`event_registry` 只追加不改列，
   `src/events.py:19-22,35-36`），但它不再是上下文边界。
4. **兼容可以做到旧客户端零改动**：`POST /session` 与 `POST /chat` 返回的
   `session_id` 改成同一个服务端常量，`GET /history?session_id=` 与
   `WS /stream/{sid}` 一律忽略该参数。旧客户端拿到的 id 恰好等于全局时间线，
   于是它**自动**和别的客户端共享同一段对话——不需要先升级就能看到正确的历史。
   这是本方案能分阶段落地的前提。
5. **旧接口退场顺序不能反**：`GET /history/{sid}`、`GET /sessions` 无第一方调用，
   可先 410；`DELETE /sessions/{sid}` 是临时资料清理入口，必须先把清理搬到
   独立运维面再退场；`POST /session` 必须等两端都停用之后再 410。
6. **临时资料在今天已经没有新的创建入口**：唯一写入方法
   `KnowledgeBase.ingest/add`（`src/knowledge/base.py:169-236`）在生产路径没有调用；
   旧 `/files*` 已 410（`src/adapters/web/routers/knowledge.py:59-80`）。
   但 `POST /knowledge/files/{doc_id}/promote` 仍只接受 `session:` 作用域
   （同文件 `134-183`），单时间线下这个入口会失去对象，必须一并处置。
7. **死代码集中在四处**：旧会话读接口与投影、两端旧游标回落、桌面「单会话窗」
   路径（`?session=`，无界面入口）、`/history/{sid}` 相关的测试与文档引用。
8. **建议三个发布批次**：P1 服务端单流 + 兼容（旧客户端零改动）；P2 两端停用旧
   调用 + 提高最低客户端版本 + 旧读接口 410；P3 删路由/删投影/删死代码/清遗留
   临时件。每批可独立回滚。

---

## 1. 现状盘点：`session_id` 到底在切分什么

全仓 `src/` 内 `session_id` 出现 719 次、分布 49 个文件。按**用途**归类如下
（同类只列代表位置，逐条改造清单见第 6 节）。

### 1.1 事件与投影

| 用途 | 位置 | 现在的作用 | 单时间线后的处置 |
| --- | --- | --- | --- |
| 事件列 | `migrations/001_event_store.sql:14` | `events.session_id TEXT`，可空 | 保留（列不改），值改为来源标记 |
| 生命周期事件 | `src/events.py:19-22,35-36,297-298` | `session_started` / `session_ended` | 保留写面，语义降级为「来源开始/结束」；不再驱动清理 |
| 会话投影 | `src/storage/pg_event_store.py:149-190` | `conversation_messages` 按 `session_id` 聚合，且**排除 `session_id IS NULL`**（`149-151`） | 该投影只服务旧接口，随旧接口退场 |
| 会话清单 | `src/storage/pg_event_store.py:205-210` | `session_summaries()` → `GET /sessions` | 随 `GET /sessions` 删除 |
| 消息视图 | `src/projections/conversations.py:8-37` | `message_view` 含 `session_id` 键（`14`） | P3 随版本闸门停止返回 |

### 1.2 上下文折叠（关键）

| 位置 | 现状 | 影响 |
| --- | --- | --- |
| `src/kernel/kernel.py:330-331` | `_session_locks: dict[str, Lock]`、`_folded: dict[str, FoldedSession]` | 每 id 一把锁、一段折叠 |
| `src/kernel/kernel.py:745-750` | `_run_turn` 按 `event.session_id` 取锁 | 同 id 串行，不同 id 并发 |
| `src/kernel/kernel.py:997-1000` | 取/建该 id 的 `FoldedSession` | 上下文按 id 隔离 |
| `src/kernel/kernel.py:1009-1024` | 压缩按 `sid` 落账（`compressor.compress(sid, ...)`） | 摘要也按 id 分桶 |
| `src/kernel/kernel.py:1563-1564` | `recover` 用 `scan.folded_states` 覆盖 `_folded` | 重启后按 id 重建，id 变则上下文断 |
| `src/kernel/replay.py:108-128` | 扫描时 `if sid is not None` 才折叠；工具事件折叠进**全部在册**折叠态（`116-117`） | `session_id=None` 的主动消息**不进任何上下文** |
| `src/projections/folded.py` | `FoldedSession(session_id=...)` 是聚合根 | 单时间线 = 一个实例 |

结论：**「一条时间线」在代码里等价于「一个 `FoldedSession`」**。今天桌面端每次
启动都新建 id，等价于每次重启都清空 AI 的记忆；安卓端恢复旧 id 才「记得」。
这不是 bug 而是一个未被产品定义的隐式语义——本方案把它定为：**服务端永远用同
一段上下文**。

### 1.3 路由与广播

| 位置 | 现状 | 单时间线后的处置 |
| --- | --- | --- |
| `src/adapters/web/__init__.py:817-860` | `StreamHub`：`session_id → 连接集合`；`None` = 广播全部 | 只有一个桶；新端点 `/stream` 注册进单桶 |
| `src/adapters/web/routers/chat.py:253-290` | `WS /stream/{session_id}` | P1 新增 `WS /stream`（无参数）；旧路径映射到同一桶 |
| `src/adapters/web/routers/chat.py:292-315` | `WS /stream/{sid}/audio`，`web._uplinks` 按 id 互斥（`303-307`） | 单路采集变成全局互斥（产品决策点 3） |
| `src/adapters/web/__init__.py:3067-...` | 首连前有界缓冲按 id | 单桶，缓冲语义不变 |
| `src/kernel/kernel.py:900-901,1188-1208` | `_active_runs[(sid, turn_ref)]`、`cancel(sid, turn_ref)` | 只按 `turn_ref`；停止权归所有连接 |
| `src/kernel/kernel.py:957-963` | `run_state` 帧带 `session_id`，桌面按它过滤（`ChatView.vue:750`） | 常量值，过滤条件自然成立 |

### 1.4 临时资料与知识作用域

| 位置 | 现状 |
| --- | --- |
| `src/knowledge/base.py:117-129` | `scope` 归一为 `permanent` 或 `session:<sid>` |
| `src/knowledge/base.py:169-236` | `add/ingest` 是**唯一**写入方法；生产路径零调用 |
| `src/knowledge/base.py:338-379` | `promote(sid)`：会话 collection 整段迁入长期库 |
| `src/knowledge/base.py:381-404` | `drop_session(sid)`：**硬删**会话 collection 与该会话大文件专属 collection，无墓碑、不清原件 |
| `src/adapters/web/routers/knowledge.py:134-183` | `POST /knowledge/files/{doc_id}/promote`：只接受 `session:` 件，经确认流迁移 |
| `src/kernel/guardrails.py:171-179` | 确认流 `promote_to_permanent` 执行器 = `kb.promote(session_id)` |
| `src/kernel/kernel.py:687-721` + `src/main.py:2939` | `session_ended` → `kb_drop` → `drop_session` |
| `src/adapters/web/routers/media.py:77-141,157-219` | 语音/图片上传以表单 `session_id` 落 message；附件本身是资产（`assets`），不建知识文档 |

结论：今天的「临时资料」是**历史遗留 PG 行 + 内存待注入态**，没有新的生产者；
清理入口 `DELETE /sessions/{sid}` 与 `drop_session` 是硬删且不可恢复。
单时间线后 `session:` 作用域没有「结束」时刻，这套机制必须整体替换（第 3.6 节）。

### 1.5 任务、回执与主动消息

| 位置 | 现状 | 处置 |
| --- | --- | --- |
| `src/adapters/web/routers/chat.py:159-211` | `POST/GET /tasks` 支持 `session_id` 过滤 | 参数忽略；桌面 `BackgroundTaskPanel.vue:16,64-65` 去掉过滤 |
| `src/kernel/delivery.py`、`src/kernel/channel_sink.py` | 交付回执锚点按轮（`round_assistant_event_id`） | 零改动 |
| `src/kernel/proactive_ring.py:63,146-148,227` | 主动消息固定 `session_id=None`（系统级），**不进任何折叠态** | 单折叠态下自然并入上下文（这正是「主动消息回流会话」） |
| `src/main.py:2893` | `pending_source` 按 `event.session_id` 取待注入 | 改为全局待注入池 |
| `src/adapters/feishu/__init__.py:447-455,524-553` | 飞书有「随身默认会话」与 `/new` 轮换 | `/new` 在单时间线下会变成误导性空操作（产品决策点 1、7） |
| `src/adapters/terminal/__init__.py:45-52,69-86` | 终端每进程一个 id | 同上 |

---

## 2. 现有接口盘点

### 2.1 历史读面

| 接口 | 实现位置 | 现在做什么 | 第一方调用方 | 结论 |
| --- | --- | --- | --- | --- |
| `GET /history` | `src/adapters/web/routers/history.py:62-184` | 读全部 message，按 `(ts,event_id)` 降序分页；参数 `limit`/`before`/`before_ts`+`before_id`/`session_id`/`anchor`；返回 `messages/has_more/next_before/oldest_ts/oldest_id/total/has_newer` | 桌面 `ChatView.vue:1064-1086,1114-1167,1193-1232,1239-1261,1387-1429`；安卓 `mobile/src/api/client.ts:251-286`、`stores/chat.ts:288-416` | **唯一主路径**；P3 删旧参数与旧字段 |
| `GET /history/voice` | `history.py:186-195` | `delivery` 事件的语音资产映射 | 桌面 `ChatView.vue:1039-1062` | 保留 |
| `GET /history/search` | `history.py:197-265` | 全历史子串匹配 + 前后各 2 条 + 锚点 | 桌面 `stores/messageSearch.ts`；安卓 `api/client.ts:300-310` | 保留 |
| `GET /history/{session_id}` | `history.py:267-274` | 读 `conversation_messages` 投影 | **零第一方调用** | P2 410，P3 删 |
| `GET /sessions` | `history.py:276-284` | 会话清单 `[{session_id,last_ts}]` | **零第一方调用** | P2 410，P3 删 |
| `DELETE /sessions/{session_id}` | `history.py:286-325` | 落 `session_ended` 并入队 → `kb_drop` | 零第一方调用（仅运维） | P2 迁到运维面后 410，P3 删 |

### 2.2 写面与流

| 接口 | 实现位置 | 现在做什么 | 第一方调用方 |
| --- | --- | --- | --- |
| `POST /chat` | `src/adapters/web/routers/chat.py:29-136` | `{session_id?, text, client_message_id?, library_id?, interactive_action?}`；缺 id 新建并声明（`72-83`）；返回 `{session_id, status, turn_ref, duplicate?, degraded?}` | 桌面 `ChatView.vue:1490-1498,1548-1568`；安卓 `api/client.ts:341-358` |
| `POST /chat/stop` | `chat.py:138-156` | `{session_id, turn_ref?}` → `kernel.cancel` | 桌面 `ChatView.vue:774-777`；安卓 `chat.ts:806-816` |
| `POST /session` | `chat.py:243-251` | 只分配 id，零事件零入队 | 桌面 `api/client.ts:250-258`；安卓 `api/client.ts:312-318` |
| `WS /stream/{session_id}` | `chat.py:253-290` | 按 id 广播流式/语音/确认/运行态帧 | 桌面 `ws/stream.ts:577-607`；安卓 `api/client.ts:64-66` |
| `WS /stream/{sid}/audio` | `chat.py:292-315` | 语音上行（ASR） | 桌面 `useVoiceSession.ts:264-283`；安卓 `call/session.ts:47` |
| `POST /audio`、`POST /images` | `routers/media.py:77-141,157-219` | 表单 `session_id`，缺省新建并声明 | 桌面 `useVoiceInput.ts:99-111`、`useImageUpload.ts`；安卓 `api/client.ts` 上传 |

### 2.3 与历史相关但不在本项范围

| 接口 | 位置 | 说明 |
| --- | --- | --- |
| `GET /recall/status`、`GET /memory/status` | `routers/system.py:46-57` | 对话原文索引状态；A7 收口，不使用 id |
| `GET /memory/embedding/*` | `src/adapters/web/_quality_admin.py:184-212` | 旧向量空间管理别名；A7 收口 |
| `conversation_search` / `conversation_read` | `src/tools/recall_tools.py`、`src/recall/service.py` | 模型侧回忆，已跨全部历史（`src/recall/scope.py:8`） |
| `GET /version` | `routers/system.py:115-138` | 客户端最低版本闸门，本方案的分批依据 |

### 2.4 两端实际使用与死代码

- **桌面端**：主路径为 `GET /history`（全局首页 / 向上翻页 / 锚点 / 搜索）；
  `GET /history?session_id=&limit=200` 只用于断线对账（`ChatView.vue:1114-1167`）。
  `?session=` 单会话窗整条链路（`resetForSession` `1748-1757`、`loadHistory`
  `1064-1086`、`loadOlder` `1193-1232`、`sessionCursor` `281`）**没有任何界面入口**，
  仅为 `/chat` 路由别名保留（`router/index.ts:5-6,37-39`）。
  `GET /history/{sid}`、`GET /sessions`、`DELETE /sessions/{sid}`：**零调用**。
- **安卓端**：主路径同为 `GET /history`；`getHistoryRaw(sid)`
  （`api/client.ts:320-331`）用于 outbox 对账与运行态收口，不直接展示。
  `GET /history/{sid}`、`GET /sessions`、`DELETE /sessions/{sid}`：**零调用**。
- **死代码清单**：见第 8 节。

---

## 3. 目标模型：一个服务端 = 一条时间线

### 3.1 定义

1. **时间线**是服务端数据目录里全部 `message` 事件的全局序列，排序键
   `(ts, event_id)`，与今天的 `_global_timeline_messages()`
   （`src/adapters/web/__init__.py:3790-3802`）完全一致。
2. **上下文**是这条序列的折叠态：`recover` 重建出来的、与进程同寿命的
   唯一 `FoldedSession`。它不再按 `session_id` 分组。
3. **入口**（PC / 安卓 / 飞书 / 终端）只是写入者与渲染者：写同一条序列、
   读同一段上下文、收同一路广播。
4. **客户端拿不到时间线身份**：不生成、不保存、不提交 `session_id`；
   客服端不再有「当前会话」这个状态。

### 3.2 身份与稳定性

- 事件表的 `session_id` 列保留（列不可改），新事件写**服务端常量来源标记**
  （建议 `web` → `"timeline"`；飞书/终端沿用各自内部值，仅作来源追溯）。
- 为了让旧客户端在兼容期拿到一个「能对上」的 id，`POST /session` 与
  `POST /chat` 响应里的 `session_id` 统一返回同一个常量
  （建议新增 `src/adapters/web/_timeline.py` 里 `TIMELINE_SESSION_ID = "timeline"`，
  由 `chat.py:243-251` 与 `chat.py:72-83` 使用）。
- **上下文不依赖这个值**：折叠是全局的，所以历史 `ses_*` 行、飞书的
  `ses_*` 行、主动消息的 `NULL` 行都在同一段上下文里——这正是产品要的
  「AI 记得这个服务端发生过的一切」。
- 反过来说：**不需要**改写历史事件行。事件表是不可变事实流，改写会破坏
  `content_hash/prev_hash` 链（`migrations/001_event_store.sql:16-17`）。
  这是本方案与「迁移时批量改 session_id」方案的关键区别。

### 3.3 折叠改造（服务端）

| 文件 | 改法 |
| --- | --- |
| `src/kernel/kernel.py:330-331` | `_folded` / `_session_locks` 换成单实例：`self._folded: FoldedSession`、`self._turn_lock: asyncio.Lock` |
| `src/kernel/kernel.py:745-750` | `_run_turn` 不再查字典，直接用唯一锁（队列语义不变：先到先跑） |
| `src/kernel/kernel.py:993-1000` | 直接用 `self._folded`，不再 `get(sid)` |
| `src/kernel/kernel.py:1009-1024` | `compressor.compress` 的 sid 参数传常量（压缩落账仍写事件，需要来源值） |
| `src/kernel/kernel.py:1522-1564` | `recover` 取 `scan.folded`（单实例）覆盖 |
| `src/kernel/replay.py:66,86,108-146` | `folded_states: dict` → 单 `FoldedSession`；`_fold` 忽略 `sid`；**`session_id=None` 的 message 也折叠**（今天被 `127` 的 `if sid is not None` 跳过，主动消息因此进不了上下文） |
| `src/kernel/replay.py:164-206` | 快照 `folded_states` 键改为固定键（快照格式变更，需兼容读旧快照或直接废弃重建） |
| `src/projections/folded.py` | `session_id` 仅作展示/日志字段，不参与聚合 |
| `src/kernel/proactive_ring.py:146-148` | 主动行为折叠态与主折叠态合并（`session_id=None` 的 `FoldedSession` 删除） |

风险：历史里多台设备（或飞书）的旧对话会一起进入上下文。好处是「AI 记得」，
代价是上下文更长、可能看到两段风格不同的自述。压缩器（`src/kernel/compressor.py`）
和 `history_budget` 已存在，但**必须补一条容量验证**（第 4.7 节）。

### 3.4 广播改造

- 新增 `WS /stream`（无路径参数）：注册进唯一桶，收到全部帧。
- 旧 `WS /stream/{session_id}` 在 P1/P2 **忽略路径值**、注册进同一桶；
  P3 移除。WebSocket 没有 410，退场方式是「路由删除 + 版本闸门 + 握手拒绝」，
  不能与 HTTP 接口一样处理（见 5.2）。
- `StreamHub`（`src/adapters/web/__init__.py:817-860`）从 `dict[sid] -> set`
  退化为单个连接集合；`None` 广播语义保留（现在它是唯一语义）。
- 首连前缓冲（`3067`）按键退化为单队列。
- 桌面 `StreamConnection(sid, handlers)`（`ws/stream.ts:597-607`）去掉 `sid`
  参数；安卓 `wsUrlFor(base, token, sessionId)`（`api/client.ts:64-66`）去掉第三参。
- 语音上行 `web._uplinks`（`chat.py:303-307`）从「每 id 单路」变成「全局单路」：
  两台设备同时说话，后者 1008。这是单时间线的必然结果，需产品确认（决策点 3）。

### 3.5 历史游标契约（不变）

游标保持今天的形状，**不新增第二套**：

- 排序键 `(ts, event_id)` 降序；`ts` 是 `+08:00` ISO 串，字典序即时序。
- 唯一 wire 参数 `before`（= 上页 `next_before`，不透明 `<ts>|<event_id>`）；
  唯一 wire 字段 `next_before`；`next_cursor` 只是文档同义词。
- 位置游标，不是 offset：新消息 `(ts,event_id)` 比游标新，永远不落进
  「严格更旧」的下一页 → 不重复、不跳项。
- `limit` 缺省 50、上限 200；非 ASCII 数字 400；`before` 非法 400；
  `anchor` 不在时间线 404。错误信封沿用 `src/adapters/web/errors.py`。

```http
GET /history?limit=50
GET /history?limit=50&before=2026-12-18T10%3A00%3A00%2B08%3A00%7Cevt_xxx
GET /history?limit=50&anchor=evt_xxx
```

```json
{
  "messages": [
    {
      "event_id": "evt_xxx",
      "ts": "2026-12-18T10:00:00+08:00",
      "role": "user",
      "content": "……",
      "channel": "web",
      "proactive": false,
      "client_message_id": "cmid_xxx"
    }
  ],
  "has_more": true,
  "next_before": "2026-12-18T10:00:00+08:00|evt_xxx",
  "total": 1234,
  "has_newer": false
}
```

（示例里刻意不出现 `session_id`：P3 起消息视图不再返回该键。）

- **首屏**：不带 `before`，取最新 50；客户端反转成「旧→新」渲染并滚底。
- **向上加载**：用 `next_before` 取更旧一页并 prepend；`has_more=false` 停。
- **刷新最新页**：只按 `event_id` 合并新条目，**不得覆盖向上翻页的游标**
  （桌面 `ChatView.vue:1239-1255` 只在 `timelineInitialized` 后合并；安卓
  `chat.ts:298-307` 同款——改造后要写成测试）。
- **断线重连**：WS 不重放（`docs/design/ws-protocol.md`），重连后拉最新页
  按 `event_id` 合并，再按 `client_message_id` 核销待发队列（安卓 outbox）。
- **发送前**：若窗口停在锚点旧页（`has_newer=true`），先回最新
  （桌面 `ChatView.vue:1360-1374`、安卓 `chat.ts:414-416`）。
- **空页但 `has_more=true`**：只可能来自 `limit=0`（桌面侧栏计数
  `ChatView.vue:1263-1271`）或服务端异常；客户端把「空页 + 无 `next_before`」
  当停止信号，禁止死循环。

### 3.6 临时资料的新定义

单时间线下没有「会话结束」，因此临时资料不能再用 `session:` 作用域表达。
目标定义（按从宽到严）：

1. **聊天附件**：语音、图片上传产生的资产，由 message 事件的 `assets` 引用
   （`src/adapters/web/routers/media.py:77-141,157-219`）。清理归资产保留策略，
   与上下文无关。
2. **用户上传但未归档的资料**：今天的 `session:` 知识行。**停止新建**
   （已无入口，只需确认不再恢复旧上传接口）。
3. **遗留 `session:` 行**：迁移一次性处置（第 5.3 节），不进入新链路。

清理规则（目标态）：

- **什么时候清理**：不再由「会话结束」触发。改为两条显式路径：
  ①用户在资料/图库界面显式删除（走既有墓碑 + 引用计数，`src/knowledge/documents.py:785-856`）；
  ②保留期到期（TTL）——需要产品定阈值（决策点 5）。
- **用户是否可见**：属于同一套资料列表（按库过滤），不隐藏；「临时」不再是
  用户可见分类，只保留「是否已归档到知识库」这一个状态。
- **是否可恢复**：删除走墓碑，进入「最近删除」，保留期后可恢复
  （`docs/design/gallery-knowledge-design.md` 既有语义）；`drop_session` 的
  硬删路径**必须下线**，它是唯一不可恢复的删除。
- **不能误删已晋升内容**：`promote` 把 `scope` 改写为 `permanent`
  （`src/knowledge/base.py:366-378`），而 `drop_session` 只删 `session:` 前缀
  （`385-396`）——今天这一点是安全的。改造后要保证：**任何清理路径都只按
  `scope == "session:<sid>"` 匹配，且 `permanent` 永不命中**；同时补一条
  「晋升后调用清理 → 文档仍在」的回归测试（现在没有）。

---

## 4. 移除 `session_id` 的影响评估

### 4.1 `/history` 游标

- 删 `session_id` 参数（P3 起 → 400 `deprecated_parameter`；P1/P2 忽略）。
- `total` 语义从「作用域内总数」变成「时间线总数」，与今天不传 `session_id`
  的行为一致（`history.py:128-131` 的 `len(messages)`）。
- `has_newer` 计算不变（锚点页/翻页页为 true）。
- 旧字段 `oldest_ts/oldest_id`、旧参数 `before_ts/before_id` 随 P3 删除；
  两端旧游标回落分支同步删除（桌面 `ChatView.vue:297-320`、安卓
  `chat.ts:369-378`、`api/client.ts:271-277`）。
- **性能**：现在每次请求都 `iter_events` 全量读 + 内存排序
  （`src/adapters/web/__init__.py:3790-3802`），`events` 表没有
  `(type, ts_text, event_id)` 索引（`migrations/001_event_store.sql:6-18`）。
  单时间线后「发送 → 刷新计数」的频次上升，**同一批必须补索引并改成 SQL
  keyset 分页**，否则历史变长后首屏会明显变慢。这是 P1 的硬性前置。

### 4.2 WS

- 新 `WS /stream` 是唯一入口；旧路径在 P1/P2 忽略参数。
- 两台设备同时在线：同一段流**广播给全部连接**，两端屏幕同步。今天按 id
  隔离，改后是行为变化（产品决策点 2）。
- 确认请求/回执帧（`confirm_request` / `confirm_result`）同样广播：任何一端
  都能点确认，服务端按 `proposal_id` 幂等（`src/kernel/guardrails.py`）。
- `run_state` 帧保留 `session_id`（常量），桌面过滤条件（`ChatView.vue:750`）
  天然成立；P3 可去掉该过滤。

### 4.3 kernel 折叠

- 见 3.3。额外影响：
  - **串行度**：所有轮共用一把锁。今天「桌面与安卓各发一条」可以并行，改后
    第二条排队。这对「同一条对话」是正确的，但要写进预期（决策点 2）。
  - **停止**：`cancel` 从 `(sid, turn_ref)` 改为按 `turn_ref`
    （`src/kernel/kernel.py:1188-1208`）；不带 `turn_ref` 时停当前轮。
  - **压缩**：`compressor.due(session)` 的频率随上下文变长而上升；压缩落账
    （`context_compressed` 事件）仍带来源 sid。
  - **重启**：唯一折叠态由 `recover` 从全量事件重建，**不再依赖客户端记住 id**
    ——桌面端「重启即失忆」被根治。

### 4.4 附件与临时资料

- 上传接口的 `session_id` 表单字段（`media.py:77,157`）改为可选并忽略；
  响应仍返回常量（旧客户端不校验）。
- 附件清理不再挂 `session_ended`；`kb_drop` 注入（`src/main.py:2939,3168`）
  与 `_handle_session_ended`（`src/kernel/kernel.py:687-721`）一并下线。
- `POST /knowledge/files/{doc_id}/promote`（`routers/knowledge.py:134-183`）
  在单时间线下没有 `session:` 对象：P2 改为只处理遗留件（一次性迁移脚本调用），
  P3 410 并删除；确认流 `promote_to_permanent` 执行器
  （`src/kernel/guardrails.py:171-179`）随之删除或改为「归档」新语义（决策点 6）。
- `src/main.py:2893` 的 `pending_source=lambda event: kb.pending_injections(session_id=event.session_id)`
  改为全局待注入池。

### 4.5 旧接口退场

| 接口 | P1 | P2 | P3 |
| --- | --- | --- | --- |
| `POST /session` | 返回常量 id | 保留（旧客户端还在调） | 410 → 删 |
| `POST /chat` 的 `session_id` | 忽略 | 忽略 + `deprecated` 日志 | 400 `deprecated_parameter` |
| `GET /history?session_id=` | 忽略 | 忽略 + 日志 | 400 `deprecated_parameter` |
| `GET /history?before_ts/before_id` | 保留 | 保留 | 400 |
| `GET /history` 响应 `oldest_ts/oldest_id` | 保留 | 保留 | 删除 |
| `GET /history/{sid}` | 保留 | 410 | 删路由 |
| `GET /sessions` | 保留 | 410 | 删路由 + 删 `session_summaries` |
| `DELETE /sessions/{sid}` | 保留（触发遗留件清理） | 410，改走运维面 | 删路由 + 删 `drop_session` |
| `WS /stream/{sid}` | 保留，忽略参数 | 保留 | 删；仅留 `WS /stream` |
| `WS /stream/{sid}/audio` | 保留，忽略参数 | 保留 | 删；仅留 `WS /stream/audio` |
| `WS /stream/{sid}/audio` 全局单路 | 生效 | 生效 | 生效 |

**兼容窗口与顺序**：P1 上线后旧客户端零改动即可共享同一时间线（因为返回的 id
正好是常量、过滤被忽略）；P2 把 `min_pc_version` / `min_android_version` 抬到
已停用旧接口的版本（`src/version.py:13-16`、`frontend/src/stores/versionGate.ts`、
`mobile/src/stores/chat.ts:1066-1093`），等升级覆盖后再 410；P3 才真正删代码。
**禁止先删服务端再抬闸门**——那会让未升级客户端直接不可用。

### 4.6 客户端

- **桌面端**：删 `createSession`（`api/client.ts:250-258`）、`ensureSession`
  （`ChatView.vue:805-814`）、`?session=` 整条单会话窗链路
  （`236,261-320,359-363,1064-1086,1193-1232,1748-1757` + `router/index.ts:37-39`）、
  `sessionCursor`、`refreshSessionHistory` 的 `session_id` 过滤（`1114-1167` 改为
  全局快照按 `event_id`/`client_message_id` 合并）、`normalize.ts:28-31,91-92`、
  `BackgroundTaskPanel.vue:16,64-65`、overlay 会话桥的 id 传递
  （`useOverlayConversation.ts:264-283,321`、`overlay/conversation-bridge.ts:46`）、
  语音上行与 `/audio` 表单里的 id（`useVoiceInput.ts:99-111,389-392`、
  `useVoiceSession.ts:264-283`）。
- **安卓端**：删 `createSession`（`api/client.ts:312-318`）、两处 `ensureSession`
  （`chat.ts:587-599,782-794`）、`chat.currentSid`（`69,114,259,421-460,806-816`）、
  `settings.lastSessionId`（`settings.ts:55-90,145-155`）、outbox 的 `sessionId`
  字段（`chat.ts:144,152,613-708,739-755`；分区仍按服务器 + 令牌，不退化）、
  `getHistoryRaw`（`api/client.ts:320-331` → 全局快照）、`newestPendingSessionId`
  （`chat.ts:1164-1167`）、`wsUrlFor` 第三参（`api/client.ts:64-66`）、
  `call/session.ts:47`。
- **行为差异**：安卓不再「恢复上次会话」，而是打开即看到全局时间线；
  桌面不再「重启失忆」。两端的「当前会话」状态全部消失。

### 4.7 测试

| 现有测试 | 位置 | 影响 |
| --- | --- | --- |
| 历史契约 | `tests/unit/test_history_timeline_contract.py:53-255` | 删 `session_id` 过滤用例，加「传了也被忽略」用例 |
| 路由快照 | `tests/unit/test_web_route_snapshot.py:43-47` | 删路由时同步改快照 |
| PG 事件存储 | `tests/integration/test_pg_event_store.py:200-224` | `history()/session_summaries()` 随投影退场 |
| 幂等 | `tests/integration/test_chat_idempotency.py:27-30`（经旧 `/history/{sid}` 取历史） | 幂等键作用域从 `(sid, cmid)` 改为全局 `cmid`；同时改掉旧端点调用 |
| 知识库流程 | `tests/integration/test_pg_knowledge_collections_flow.py:112-155` | `drop_session/promote` 退场，改「清理不碰 permanent」回归 |
| WS 帧协议 | `tests/integration/test_ws_frame_protocol.py` | 加 `/stream` 无参数用例、双连接同帧用例 |
| kernel 折叠 | `tests/characterization/*` | `folded_states` 单实例；折叠口径变化要重做基线 |

新增（必须）：

1. 两台客户端同时发消息 → 两条消息同一时间线，第二轮等第一轮（串行锁）。
2. 两个 WS 连接收到同一段 delta（广播）。
3. 重启后桌面端看不到上下文断裂（`recover` 重建单折叠态）。
4. 主动消息（`session_id=None`）进入折叠上下文。
5. `client_message_id` 全局幂等（跨设备重复发送只落一条）。
6. 遗留 `session:` 件清理后，已 `promote` 的文档仍在。
7. `GET /history` 在新索引下与旧实现结果逐条一致（键集分页等价性）。

---

## 5. 数据迁移与兼容

### 5.1 不改历史事件行

事件表有 `content_hash UNIQUE` 与 `prev_hash` 链（`migrations/001_event_store.sql:16-17`）。
批量改 `session_id` 会破坏链校验，且违反「事件不可变」。因此：

- 历史 `ses_*` 行原样保留，折叠按全局重建，自然包含它们。
- 新行写常量来源标记（`web` 渠道）。
- 若某天要做「上下文截断」（只从某个时间点开始折叠），用**新的事件类型**
  （如 `timeline_epoch`）表达，不回头改行。

### 5.2 兼容矩阵（P1 上线后）

| 客户端 | 旧服务端 | 新服务端 P1 | 新服务端 P2 | 新服务端 P3 |
| --- | --- | --- | --- | --- |
| 旧桌面/旧安卓 | 现状 | 零改动可用；拿到常量 id；`?session_id=` 被忽略 → 看到全局时间线 | 仍可用，但 `/history/{sid}`、`/sessions` 已 410（旧客户端不调用） | 被版本闸门拦住，提示升级 |
| 新桌面/新安卓 | 需兼容旧字段（保留一个版本的读取回退） | 可用 | 可用 | 可用 |

要点：

- 旧客户端**不会**因为 `GET /history?session_id=` 被忽略而报错——它拿到的就是
  自己要的那条时间线（只有一条）。
- 旧客户端本地还存着旧 `session_id`（安卓 `lastSessionId`），P1/P2 期间它继续
  把这个值发给服务端，被忽略；升级后字段自然废弃，读取时兜底清空即可。
- WebSocket 不能返回 410：P3 删除旧路径后，未升级客户端会握手 404/被拒。
  因此 **P3 必须与最低版本闸门同批**，且闸门在 `/version` 上先于 WS 生效。

### 5.3 遗留 `session:` 临时件

一次性脚本（运维面，非自动）：

1. 列出 `scope LIKE 'session:%'` 的文档与 collection，输出清单。
2. 逐条判断：属于用户已确认要保留的内容 → `promote`（scope 改 `permanent`）；
   否则 → 走用户删除路径（墓碑 + 回收站），**不用** `drop_session` 硬删。
3. 校验：`permanent` 文档数守恒（迁移前 = 迁移后 + 用户删除数），
   临时 collection 全部为空后删除。
4. 下线 `drop_session` 与 `session_ended → kb_drop` 接线
   （`src/kernel/kernel.py:687-721`、`src/main.py:2939,3168`）。

不自动执行的原因：`drop_session` 不可恢复（无墓碑、不清原件），而遗留件里可能
有用户想保留的内容（决策点 6）。

### 5.4 回滚

- P1：服务端代码回滚即可（无表结构变更；索引可保留，向后兼容）。
- P2：回滚闸门（把 `min_*_version` 置空）+ 恢复被 410 的路由；客户端已停用旧
  调用，功能不受影响。
- P3：代码回滚；已删除的旧路由重新注册即可恢复（无数据变更）。

---

## 6. 分端改造清单

### 6.1 服务端

| 文件 | 改动 | 批次 |
| --- | --- | --- |
| `src/adapters/web/_timeline.py`（新增） | `TIMELINE_SESSION_ID` 常量 | P1 |
| `src/adapters/web/routers/chat.py:29-136` | 忽略入参 `session_id`，统一用常量；响应仍带常量 | P1 |
| `src/adapters/web/routers/chat.py:138-156` | `session_id` 改可选；`turn_ref` 必填化 | P1 |
| `src/adapters/web/routers/chat.py:243-251` | 返回常量 id（不再分配、不再记 pending） | P1 |
| `src/adapters/web/routers/chat.py:253-290` | 新增 `WS /stream`；旧路径忽略参数 | P1 |
| `src/adapters/web/routers/chat.py:292-315` | 新增 `WS /stream/audio`；全局单路 | P1 |
| `src/adapters/web/__init__.py:817-860,3067` | `StreamHub` 单桶 | P1 |
| `src/adapters/web/__init__.py:1986-2026` | `_pending_sessions` / `_declare_session_started` 降级为来源标记 | P2 |
| `src/adapters/web/__init__.py:2235-2299` | 幂等键作用域去 sid | P1 |
| `src/adapters/web/routers/history.py:62-184` | 忽略 `session_id`；P3 删旧参数/字段 | P1/P3 |
| `src/adapters/web/routers/history.py:267-325` | 旧读接口 410 → 删 | P2/P3 |
| `src/adapters/web/routers/media.py:77-141,157-219` | 表单 id 可选、忽略 | P1 |
| `src/adapters/web/routers/knowledge.py:134-183` | 仅遗留件；P3 410 | P2/P3 |
| `src/kernel/kernel.py:330-331,745-750,993-1000,1522-1564` | 单折叠态 + 单轮锁 | P1 |
| `src/kernel/kernel.py:687-721` | 删除 `session_ended` 消费 | P3 |
| `src/kernel/kernel.py:1188-1208` | `cancel` 按 `turn_ref` | P1 |
| `src/kernel/replay.py:66,86,108-206` | 单折叠态；折叠 `session_id=None` | P1 |
| `src/kernel/proactive_ring.py:146-148` | 去掉独立折叠态 | P1 |
| `src/knowledge/base.py:338-404` | `promote/drop_session` 退场（或只留一次性迁移用） | P3 |
| `src/main.py:2893,2939,3168` | 待注入池全局化；去掉 `kb_drop` 接线 | P1/P3 |
| `migrations/00x_event_timeline_index.sql`（新增） | `CREATE INDEX ... ON events (type, ts_text, event_id)` | P1 |
| `src/adapters/web/__init__.py:3790-3802` | 改 SQL keyset 分页 | P1 |

### 6.2 电脑端

| 文件 | 改动 |
| --- | --- |
| `src/api/client.ts:250-258,276-281,289-300` | 删 `createSession`；任务接口去 `sessionId` |
| `src/ws/stream.ts:577-607` | `StreamConnection` 去 `sid` |
| `src/views/ChatView.vue:236,261-320,359-363,1064-1086,1193-1232,1748-1757` | 删单会话窗链路与旧游标 |
| `ChatView.vue:805-814,816-851` | `connectStream()` 无参；删 `ensureSession` |
| `ChatView.vue:1114-1167` | 快照改全局并按 `event_id`/`client_message_id` 合并 |
| `ChatView.vue:1239-1261,1376-1429` | 游标只用 `next_before` |
| `ChatView.vue:1490-1498,774-777,1548-1568` | 请求体去 `session_id`；停止带 `turn_ref` |
| `ChatView.vue:750` | 去 `sessionId` 过滤（P3） |
| `src/router/index.ts:5-6,37-39` | 删 `/chat` 别名与 `?session` 说明 |
| `src/api/normalize.ts:28-31,91-92` | 不再读 `session_id` |
| `src/components/BackgroundTaskPanel.vue:16,64-65` | 去会话过滤 |
| `src/composables/useOverlayConversation.ts:264-283,321` | overlay 直接连 `/stream` |
| `src/overlay/conversation-bridge.ts:46` | 去 id 传递（只保留「有新消息」通知） |
| `src/composables/useVoiceInput.ts:99-111,389-392`、`useVoiceSession.ts:264-283` | 上传与上行去 id |

### 6.3 安卓端

| 文件 | 改动 |
| --- | --- |
| `src/api/client.ts:64-66` | `wsUrlFor` 去第三参，路径 `/stream` |
| `src/api/client.ts:312-318,320-331` | 删 `createSession`；`getHistoryRaw` → 全局快照 |
| `src/api/client.ts:251-286` | 去旧游标分支与 `session_id` 字段 |
| `src/stores/chat.ts:69,114,255-277` | 删 `currentSid` 与恢复逻辑 |
| `src/stores/chat.ts:587-599,782-794` | 删两处 `ensureSession` |
| `src/stores/chat.ts:601-623,626-646` | 发送/发图直接提交 |
| `src/stores/chat.ts:665-737,739-755` | outbox 去 `sessionId`；对账改全局快照 |
| `src/stores/chat.ts:806-816` | 停止按 `turn_ref` |
| `src/stores/chat.ts:820-843` | `connectStream()` 无参 |
| `src/stores/chat.ts:1011-1024` | 确认不再要求 `currentSid` |
| `src/stores/chat.ts:1164-1167` | 删 `newestPendingSessionId` |
| `src/stores/settings.ts:55-90,145-155` | 删 `lastSessionId` 读写（读取时兜底清空） |
| `src/call/session.ts:47` | 上行路径 `/stream/audio` |

---

## 7. 排期与依赖

**必须同批（P1，一个发布）**

1. 服务端单折叠态 + 单桶广播 + 常量 id + 忽略入参。
2. `events` 索引 + SQL keyset 分页（否则历史变长后首屏退化）。
3. 新增 `WS /stream`、`WS /stream/audio`；旧路径兼容。
4. 幂等键去 sid（否则跨设备重复发送会落两条）。

**可并行**

- 桌面端与安卓端的客户端改造（互不依赖），但都必须能在旧服务端上跑
  （保留一个版本的字段回退读取）。
- 遗留 `session:` 件的清点脚本（只读）可与 P1 并行。

**必须等**

- P2（旧读接口 410 + 抬闸门）必须等两端新版本发布并达到覆盖率。
- P3（删路由/删投影/删死代码）必须等 P2 的闸门生效一个版本。
- `drop_session` 删除必须等遗留件处置完成并校验守恒。

---

## 8. 死代码清单与删除风险

| 死代码 | 位置 | 风险 |
| --- | --- | --- |
| 桌面单会话窗链路 | `ChatView.vue:359-363,1064-1086,1193-1232,1748-1757`、`router/index.ts:37-39` | 低（无界面入口）；删前确认没有外部深链 `#/chat?session=`（目前仅文档提及） |
| 两端旧游标回落 | `ChatView.vue:297-320`、`chat.ts:369-378`、`api/client.ts:271-277` | 低；需先确认服务端只返回 `next_before` |
| `GET /history/{sid}` + `conversation_messages` 投影 | `history.py:267-274`、`pg_event_store.py:149-190` | 低（零调用）；但该投影被集成测试引用，删时同步改测试 |
| `GET /sessions` + `session_summaries` | `history.py:276-284`、`pg_event_store.py:205-210` | 低；运维脚本若在用需先通知 |
| `DELETE /sessions/{sid}` + `kb_drop` | `history.py:286-325`、`kernel.py:687-721`、`main.py:2939,3168` | **中**：它是今天唯一的临时件清理入口，必须先有替代路径 |
| `createSession` / `ensureSession` | 两端（见 6.2/6.3） | 低；但语音/图片上传路径共用它，需一起改 |
| overlay 会话桥 id | `useOverlayConversation.ts:264-283`、`conversation-bridge.ts:46` | 中：跨窗一致性依赖它，删前要验证 overlay 与主窗收到同一段流 |
| `promote_to_permanent` 执行器 | `guardrails.py:171-179` | 中：与确认流绑定，需产品定义「归档」新语义后再删 |

---

## 9. 仍需产品拍板的点

1. **跨渠道是否真的共用一条时间线与一段上下文**：飞书有「随身默认会话」和
   `/new` 轮换（`src/adapters/feishu/__init__.py:447-455,524-553`），终端每进程一个
   id（`terminal/__init__.py:45-52`）。单时间线意味着飞书消息与 PC 对话进入同一段
   上下文，且 `/new` 失效（它只轮换 id，不再切分上下文）。
   选项：①全部并入（最符合「一个 AI 助手」）；②只并入 web 渠道，飞书/终端
   保持独立上下文（但那又是两套语义）。
2. **多设备同时在线的呈现**：同一段流广播给所有设备、所有轮全局串行。
   是否接受「PC 上看到手机上正在生成的回答」「手机上发的消息要等 PC 那轮答完」？
3. **语音单路**：`web._uplinks` 全局互斥后，两台设备同时说话，后者 1008。
   是否接受？还是要允许「最后说话者抢占」？
4. **停止权**：单时间线下任一连接都能停止当前轮。是否需要「只有发起该轮的
   设备能停」？（那需要引入设备标识，与「客户端无身份」冲突。）
5. **遗留临时件与保留期**：`session:` 遗留件是自动 `promote`、列清单让用户逐条
   决定、还是直接按用户删除路径清理？聊天附件的 TTL 定多长？
6. **`promote` 的产品语义**：`POST /knowledge/files/{doc_id}/promote` 是「临时件
   转长期」，单时间线下没有临时作用域。是改成「归档到指定知识库」，还是下线？
7. **是否需要「重新开始上下文」的入口**：今天没有会话管理，删掉 `session_id`
   之后也没有任何「让 AI 忘掉之前」的手段。是否需要一次性重置（保留历史，
   只重置上下文），或用事件 `timeline_epoch` 表达？注意这**不是**会话列表。
8. **兼容窗口长度**：P1 到 P2 之间允许旧客户端继续运行多久？这决定
   `min_pc_version` / `min_android_version` 的抬升时点（`src/version.py:13-16`）。

---

## 10. 与上一版（`docs/design/session-lifecycle.md`）的差异

上一版建立在「每台设备 + 连接档案一个稳定会话」的假设上，与产品原则冲突，
本版已整体推翻。逐条差异：

| 上一版 | 本版 |
| --- | --- |
| 客户端生成/持久化 `session_id`，按设备区分会话 | 客户端不生成、不保存、不提交；服务端一条时间线 |
| 建议「连接档案 → 稳定会话」映射 | 删除该建议；换服务端才换时间线 |
| 折叠按 `session_id` 分桶，跨端共享靠约定 | 折叠改为全局单实例，`session_id` 降级为来源标记 |
| WS 按 `session_id` 路由，新增端点仍带参数 | 新增 `WS /stream`（无参数），旧路径忽略参数 |
| 桌面端「重启失忆」用客户端记住 id 解决 | 由服务端唯一折叠态根治（`recover` 重建） |
| 文档标题以「会话」为主轴 | 改为「历史记录统一与单时间线」，正文不再使用那套说法 |
| 临时资料靠 `session_ended` 清理 | 明确临时作用域退场；清理改为显式删除 + 保留期；`drop_session` 下线 |
| 未评估旧客户端零改动可能 | 增加「常量 id 兼容」：旧客户端 P1 起零改动共享同一时间线 |

仍保留的结论：统一游标 `(ts, event_id)` + `before`/`next_before`；旧接口分阶段
410；死代码清理；临时资料清理（但机制重写）。

---

## 附录 A：错误码

| 场景 | 状态码 | code |
| --- | --- | --- |
| `before` 非法 | 400 | `invalid_parameter` |
| `limit` 非 ASCII 数字 | 400 | `invalid_parameter` |
| `session_id` 空串（兼容期） | 400 | `invalid_parameter` |
| `session_id` 传入（P3） | 400 | `deprecated_parameter`（新增） |
| `anchor` 不在时间线 | 404 | `not_found` |
| 旧接口退场 | 410 | `gone` |
| 无活动运行（停止） | 409 | `no_active_run` |
| 语音上行已有连接 | WS 1008 | `policy`（`src/adapters/web/_asr_uplink.py:41`、`ws_contract.py:154`） |

## 附录 B：一句话版本

**一条时间线、一段上下文、一路广播、一套游标；`session_id` 退回事件列，
客户端不再持有身份。**
