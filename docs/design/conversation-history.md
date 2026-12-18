# 会话历史与临时资料生命周期契约（A3）

> 本文件是 A3「会话生命周期收口」的契约面。产品边界：**一个对话窗口、一条全局时间线**，
> 不提供多会话列表、新建对话、会话切换。接口以本文与代码/OpenAPI 为准。
> 先改本文，再改实现；旧形状保留一个发布周期。

## 1. 目标与边界

- 历史只有一个主路径：`GET /history`，跨会话全局时间线，按 `(ts, event_id)` 降序（新→旧）。
- 桌面与安卓都只走这一条主路径；会话级快照是同一路径的 `session_id` 过滤，不再有第二套历史接口。
- `GET /sessions`、`DELETE /sessions/{sid}` 仍是内部/运维面，客户端不得依赖。
- 临时资料（会话级知识）只按既有触发点清理，不新增用户可见的“删除会话”行为。

## 2. `GET /history` 契约

### 2.1 请求参数

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `limit` | 非负整数 | 缺省 50，上限 200（超限钳制）。非数字 → 400。 |
| `before` | 字符串 | 不透明游标，取上一页响应的 `next_before`。语义 = 严格更旧。非法 → 400。 |
| `session_id` | 字符串 | 可选作用域过滤：只返回该会话的 message；空串 → 400。缺席 = 全局。 |
| `before_ts` | ISO 8601 | **deprecated（兼容窗口）**：`before` 缺席时生效，配合 `before_id`。非法 → 400。 |
| `before_id` | 字符串 | **deprecated（兼容窗口）**：`before_ts` 同页尾组 tiebreak；单独出现被忽略。 |

`before` 与 `before_ts` 同时出现时以 `before` 为准（新客户端只发 `before`）。

### 2.2 响应

```json
{
  "messages": ["<message_view 冻结形态>"],
  "has_more": true,
  "next_before": "2026-12-18T10:00:00+08:00|evt_xxx",
  "oldest_ts": "2026-12-18T10:00:00+08:00",
  "oldest_id": "evt_xxx"
}
```

- `messages`：`_message_view` 冻结形态，字段集不变（`event_id`、`ts`、`role`、`content`、
  `channel`、`model`、`proactive`、`client_message_id`、`session_id`、`assets`、
  `asset_kind`、`incomplete`、`execution_failed` 按条件透传）。
- `has_more`：本页之后是否还有更旧条目。
- `next_before`：**唯一游标**。仅当 `has_more=true` 时给出，值 = 本页最后一条的
  `"<ts>|<event_id>"`；否则 `null`。客户端必须把它当不透明字符串原样回传，不得解析。
- `oldest_ts` / `oldest_id`：**deprecated（兼容窗口）**，与 `next_before` 同源；为旧客户端保留，
  两端新版本不再读取，下一个发布周期后移除。

### 2.3 排序、分页与错误

- 排序：`(ts, event_id)` 降序；`ts` 为统一 `+08:00` ISO 串，字典序即时序。
- 游标：`ts < before_ts` 或（`ts == before_ts` 且 `event_id < before_id`），严格更旧，不重复。
- 空日志 / 无命中：`{"messages": [], "has_more": false, "next_before": null}`（`oldest_*` 为 `null`）。
- 400：`limit` 非非负整数、`before` 非法、`before_ts` 非 ISO 8601、`session_id` 为空串。
- 读路径只读：零写入、零新事件类型。

### 2.4 与“未完成回复”的合并规则

- 被停止/中断且已展示文字的 assistant 消息以 `incomplete: true` 落账；历史读取原样返回该键。
- 客户端按 `event_id` 去重、按 `client_message_id` 把本地乐观条升级为服务端消息；
  合并只增不删，禁止用“后一页没有”推断删除。
- 会话级快照只用于对账/收口，不得把窗口之外更早的消息追加到全局时间线末尾。

## 3. 旧接口退场表

| 端点 | 结论 | 调用方 | 兼容窗口 / 退场 |
| --- | --- | --- | --- |
| `GET /history` | **主路径**（本文契约） | 桌面、安卓 | 长期保留。 |
| `GET /history/{session_id}` | **保留为 compat，OpenAPI deprecated** | 仅已安装的旧版桌面/安卓；两端新版本不再调用 | 至少保留一个发布周期；两端新版本全量升级后的下一个发布周期评估移除。 |
| `GET /sessions` | **保留为内部/运维，OpenAPI deprecated** | 无第一方客户端；运维脚本、诊断、集成测试 | 不承诺长期稳定；客户端不得依赖，无用户可见入口。 |
| `DELETE /sessions/{session_id}` | **保留为内部/运维，OpenAPI deprecated** | 无第一方客户端；运维脚本、收尾脚本、集成测试 | 同上；显式结束会话 = 落 `session_ended`，不是用户按钮。 |
| `GET /history/voice` | **保留** | 桌面历史语音回放 | 历史读面的一部分，不属于旧会话接口。 |

原生外壳（`frontend/src-tauri`）不直接调用任何 `/history*`、`/sessions*`：网络请求全部经
桌面 `src/api/client.ts`。安卓同理经 `mobile/src/api/client.ts`。

> 兼容矩阵：新客户端 + 新服务端 = 本文契约；旧客户端 + 新服务端 = 旧端点继续可用；
> 新客户端 + 旧服务端 = 退回旧参数/旧端点会在下一发布周期移除，跨大版本升级应先升级服务端。

## 4. 客户端死代码清理

- 桌面删除无入口路由 `/history/:sessionId` 与 `HistoryView.vue`（产品单窗口，无入口）。
- 桌面 `ChatView` 的会话级读取改走 `GET /history?session_id=` + `next_before` 游标；
  全局时间线同样使用 `next_before`（服务端仍返回 `oldest_ts/oldest_id` 作兼容）。
- 安卓 `getHistoryRaw` 改为 `GET /history?limit=200&session_id=`，返回升序消息；
  全局时间线翻页改用 `next_before`，缺席时回落 `oldest_ts|oldest_id`。
- 会话块分组/切窗是现有功能，本项不删除；它复用统一历史契约，不再依赖 `GET /history/{sid}`。

## 5. 临时资料生命周期（A3 结论）

### 5.1 定义

会话临时资料 = 两处：

1. 会话级知识集合 `knowledge_session_<sid>`（PG，文档 `scope=session:<sid>`）。
2. 待注入态 `KnowledgeBase._pending`（进程内存；小档全文 / 中大档摘要）。

### 5.2 触发点与语义

| 事件 | 行为 | 幂等 / 失败补偿 |
| --- | --- | --- |
| 显式结束会话（内部 `DELETE /sessions/{sid}`） | 先落 `session_ended`（T0）→ 入队 → kernel 消费 `kb_drop` → 删除会话集合 + 清该会话待注入态。 | 事件先落盘后入队；`drop_session` 幂等；钩子异常吞掉并记日志，不重试（后续同 sid 的结束事件可再次触发）。 |
| 服务重启 | PG 里的会话集合**保留**；`_pending` 是进程内存，随重启**丢失且不重建**。 | 不删除任何已落库资料；不补写事件。 |
| 客户端切换服务器 | 只改客户端连接档案；旧服务器数据**原样保留**，新服务器有各自数据与临时资料。 | 不触发任何跨服务器清理或迁移。 |
| 未显式结束（用户直接关客户端/换会话） | 不清理，临时资料保留到下一次显式结束或运维处理。 | 现有行为不变。 |

### 5.3 本项不做 / 待产品确认

- 不做“会话结束即自动删除”的定时/闲置过期：会让用户感知资料消失，需产品确认后写入
  `features.md`。
- 不做服务重启自动清理会话临时资料：当前选择“保留”，避免误删用户刚上传的附件。
- 不做用户可见的“删除会话/清空临时资料”按钮：产品边界是单窗口，没有会话管理入口。
- 以上均不影响数据安全；如产品后续要求清理，应新增显式触发点并沿用 `session_ended` 的幂等语义。

## 6. 消息查找（预留，不在 A3 实现）

A8 的消息查找以本时间线模型为前提，预留契约：

```text
GET /history/search?q=<关键词>&limit=<n>&session_id=<可选>
→ { "items": [
      { "event_id": "...", "ts": "...", "session_id": "...", "role": "user|assistant",
        "excerpt": "...", "before": ["<message_view>"], "after": ["<message_view>"] }
    ] }
```

- 结果带前后文与跳转锚点（`event_id` + 所在页 `next_before` 游标）。
- 覆盖全部历史（服务端检索），客户端点击后跳到锚点并高亮。
- 本文只冻结形状，A3 不新增端点；A8 实现时补错误码与分页细则。
