# 待办 / 日程可视化（只读）设计

状态：设计稿（未实现）。基线 `164537d`。
范围：只读展示。不改 AI 工具、不改事件契约、不改写路径、不新增 WS 帧。
目标：用户在桌面端与安卓端都能看见「AI 给自己排了什么」，但只能看，改仍由 AI 在对话里做。

## 0. 结论

| 能力 | 现状 | 本设计 |
| --- | --- | --- |
| 意图创建/修改/完成/取消/列出（AI 工具） | 已有，5 个直调工具 | 不改，零改动 |
| 意图事件族 `intention_*` + `reminder` | 已有，契约冻结 | 不改，不追加事件类型 |
| 意图投影 `IntentionView`（待办面/日程面/目标树/今日视图） | 已有 | 复用字段与折叠逻辑；新增一个纯读的「总览」方法 |
| 对外只读接口 | **没有**（`/monitor/projections` 只有计数） | **新写** `GET /intentions/overview` |
| 桌面端「安排」页 | 没有 | **新写** 只读页 + 侧栏「日常」组入口 |
| 安卓「我的 → 安排」 | 没有 | **新写** 只读覆盖层，底部四页签不变 |
| 写方法 / 编辑按钮 | — | 明确不做 |

一句话方案：服务端把已经存在的意图视图整理成一个只读 GET，两个客户端各加一个只读页面，进入时拉一次、可手动刷新，不做轮询、不做推送。

## 1. 现有能力盘点

### 1.1 意图五工具（主对话直调）

定义在 `src/tools/builtin.py`，白名单见 `src/kernel/dialogue_tools.py:23-40`
（`DIRECT_TOOL_NAMES` 含 `INTENTION_TOOL_NAMES`；`intention_list` 另在
`READ_ONLY_DIRECT_TOOL_NAMES` 中，即只读、执行后不刷新视图）。

| 工具 | 参数 | 落账事件 | 风险/确认 |
| --- | --- | --- | --- |
| `intention_create` | `title`（必填）、`horizon`（必填，`today\|week\|month\|year`）、`due_at`、`parent_id`、`recur`、`exec_mode`、`instruction`、`max_rounds` | `intention_created` | `today/week` 直接落账；`month/year` 走确认流（提案先落、确认后才 append） |
| `intention_update` | `intention_id`、`changes`（`title/horizon/due_at/parent_id/due_text`） | `intention_updated` | 低风险直接执行；目标不存在则不落账并回说明 |
| `intention_complete` | `intention_id` | `intention_completed` | 低风险直接执行 |
| `intention_cancel` | `intention_id`、`reason` | `intention_cancelled` | 高危：任何取消都走确认流；只接受 `int_` 前缀 |
| `intention_list` | `query`（可选，标题包含匹配） | 无（只重放事件） | 只读；返回纯文本行，不是结构化数据 |

补充事实：

- `intention_create` 的 `intention_id` 由 `prepare` 钩子在 `tool_call` 落盘前注入，
  工具本体不生成 ID（`src/tools/builtin.py:194-205`）。
- `intention_list` 自带一套轻量重放（`_intention_t0_entries`，
  `src/tools/builtin.py:255-285`），只保留 `title/horizon/status`，**不能**当接口数据源。
- `intention_update` 的工具描述只列 5 个可改键，但投影侧 `_KNOWN_CHANGE_FIELDS`
  还接受 kernel 重复任务用的 `recur/exec_mode/instruction/max_rounds`
  （`src/projections/intention_view.py:41-42`），客户端不需要感知。

### 1.2 数据模型（事件与状态）

事件必填字段见 `configs/event_registry.yaml:167-204` 与 `src/events.py:302-305`：
`intention_created`（`intention_id, title, horizon`）建条目；`intention_updated`
（`intention_id, changes`）只改已知字段；`intention_completed` 转 `done`；
`intention_cancelled`（`intention_id, reason`）转 `cancelled`；`reminder`
（`fire_at, text, context, intention_ref`）只把对应条目 `fired` 置真，不造条目。

- 状态机单向：`open → done | cancelled`，终态先到先得，**条目永不物理删除**。
- 投影条目字段：`id/title/status/horizon/fired/created_ts`，可选
  `due_at/parent_id/due_text/cancel_reason/recur/exec_mode/instruction/max_rounds`
  （`src/projections/intention_view.py:139-148`）。
- 时区口径：`due_at` 以 ISO 8601 写入，`normalize_due_ts` 统一按
  `Asia/Shanghai` 归一（`src/common/timeutil.py:83-96`）；naive 串按北京时间解释。
- **没有** `source`（创建渠道）字段，也**没有** `closed_ts`（完成时刻）字段：
  终态事件的时间戳没有被投影保存。这两点是本设计的关键约束（见 §2.4、§3.3）。

### 1.3 `IntentionView` 现在能产出什么

`src/projections/intention_view.py`：

| 方法 | 产出 | 适不适合直接给客户端 |
| --- | --- | --- |
| `todo_view()` (281) | `{open/done/cancelled/fired: [entry…]}`，组内序 = T0 流序（插入序） | 可复用字段；**顺序不是时间序**，需服务端排序 |
| `schedule_view(day)` (301) | 指定日 `due_at` 落点 ∧ `horizon ∈ {today,week}` 的条目，按时间升序 | 可复用分类口径，但只覆盖一天、且**含终态** |
| `goal_tree()` (390) | `{id: {title,horizon,status,parent_id,children,progress}}` | 本期不用（进度树不是首屏需求） |
| `today_view(day, budget_tokens=500)` (316) | 给模型注入的**文本**（含 `【今日视图】` 标题、裁剪、空日空串） | **不能**当接口：是提示词片段，非结构化、会被预算裁剪 |

`today_view` 的裁剪序（去已完成 → 去远期附注 → 截标题 → 只留今日）说明它是为
token 预算服务的提示词片段，客户端要如实展示，不能复用它。

### 1.4 现有对外接口

逐个核对 `src/adapters/web/routers/*.py`、`docs/design/api-inventory.md` 与路由快照
`tests/unit/test_web_route_snapshot.py:28-210`：

- **没有** `/intentions`、`/todos`、`/schedule` 任何读写端点。
- `GET /monitor/projections` 只回意图**计数**与水位（`monitor.py:116-195`），
  条目内容为零，且属监测面，不该被产品页面依赖；`GET /history` 只回 `message`
  时间线；确认流是 WS 帧，只服务「月/年目标创建、取消」的确认，不是查询面。
- 鉴权是全局中间件（`src/adapters/web/routers/middleware.py:42-63`），
  新端点自动继承，不需要单独写鉴权。

结论：**没有可复用的只读 GET，需要新写一个**。

## 2. 服务端：新增只读总览接口（需要新写）

### 2.1 路径与方法

`GET /intentions/overview`（唯一新增端点，只有 GET）。

不选 `GET /intentions?from=&to=`：首屏只要「今天 / 接下来 / 已完成」三区，时区边界
放服务端算，桌面与安卓不各写一套日期逻辑；将来做日历视图再追加该形态，属纯追加。

### 2.2 参数

| 参数 | 类型 | 缺省 | 规则 |
| --- | --- | --- | --- |
| `limit` | 查询串数字 | `50` | 每个分区最多返回条数；`1..200` 合法，超过按 200 钳制；非数字或 `<1` → `400 invalid_limit` |

不分页、不提供游标（意图是「一个人一生要做的事」的量级），超出上限用 `truncated` 提示。

### 2.3 响应

```json
{
  "generated_at": "2026-12-21T10:24:00+08:00",
  "timezone": "Asia/Shanghai",
  "today": "2026-12-21",
  "limit": 50,
  "sections": {
    "today": [
      {"id": "int_7f3c1a2b", "title": "买牛奶", "status": "open", "horizon": "today",
       "due_at": "2026-12-21T18:00:00+08:00", "due_text": "今天下班",
       "recur": null, "exec_mode": null, "fired": false,
       "parent_id": null, "created_ts": "2026-12-21T08:00:00+08:00"}
    ],
    "upcoming": [],
    "done": []
  },
  "totals": { "today": 1, "upcoming": 0, "done": 0 },
  "truncated": { "today": false, "upcoming": false, "done": false }
}
```

字段说明：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string | `int_` 前缀意图 ID（不在界面上展示，供跳转/排查用） |
| `title` | string | 标题，原样返回，不截断（超长由界面省略号处理） |
| `status` | `open\|done\|cancelled` | 三态，终态只出现在 `done` 分区 |
| `horizon` | `today\|week\|month\|year` | 计划层级；界面的「来源」列用它（见 §3.3） |
| `due_at` | string/null | 归一后的 `+08:00` ISO 串；无截止为 `null` |
| `due_text` | string/null | 自然语言时间（如「今天下班」），没有则 `null` |
| `recur` | string/null | 重复规则原文（`daily/workday/weekly:…/monthly:…/yearly:…`） |
| `exec_mode` | string/null | `llm` = 到点由任务执行环产出内容；`null/direct` = 普通提醒 |
| `fired` | bool | 本次 occurrence 是否已触发过提醒（覆盖组语义，不是终态） |
| `parent_id` | string/null | 父目标 ID；本期界面不展示层级，仅透传 |
| `created_ts` | string | 条目创建时间（事件 `ts`，`+08:00`） |

**不返回**：`instruction`（任务原文，可能是用户原话）、`max_rounds`、`cancel_reason`。
只读页面不需要它们，返回等于把内部提示词面暴露给客户端。

### 2.4 分区规则（服务端唯一口径）

以 `today = now.astimezone(SHANGHAI).date()` 为界。

**今天**（`sections.today`）：

- 条件 A：`status=open` ∧ `horizon ∈ {today, week}` ∧ `due_at` 落在 `today`；
- 条件 B：`status=open` ∧ `horizon=today` ∧ `due_at` 缺失或不可解析
  （防止 AI 只写了「今天」没写时间，条目在界面上凭空消失）；
- 排序：有 `due_at` 的在前按时间升序，无时间的在后按 `created_ts` 升序。

**接下来**（`sections.upcoming`）：`status=open` 且不属于「今天」的全部条目。

- 排序：先有 `due_at` 的按时间升序（**已过期仍 open 的排最前**，界面标「已过期」）；
  再按 `horizon` 层级 `week → month → year`，同层按 `created_ts` 升序。
- 月/年目标默认出现在这里（没有 `due_at` 就是常驻目标），满足「远期目标可见」。

**已完成**（`sections.done`）：`status ∈ {done, cancelled}`。

- 排序：`created_ts` 降序。
- `cancelled` 也放这里并标「已取消」，因为条目永不物理删除，藏起来会让用户以为数据丢了。
- **已知限制**：事件里没有关闭时间，投影也没存，所以 v1 只能按创建时间倒序。
  P2 可在投影条目里追加 `closed_ts`（读终态事件的 `ts`，不改事件契约），届时换成关闭时间倒序。

### 2.5 时区、排序与截断细则

- 一律使用 `src/common/timeutil.py` 的 `SHANGHAI` 与 `as_aware`，不依赖进程 TZ；
  `due_at` 缺失/不可解析不视为「今天」，只有 `horizon=today` 的条目才走条件 B。
- 排序稳定：同日同时间按 `created_ts`、再按 `id` 升序，保证两次请求结果一致。
- 每个分区各自应用 `limit`；`totals` 是截断前总数，`truncated` 表示该分区是否被截断；
  `done` 不按时间窗口过滤（不做「只留 30 天」）。

### 2.6 错误码

| 场景 | 状态 | 错误码 |
| --- | --- | --- |
| `limit` 非数字 / `<1` | 400 | `invalid_limit`（已存在，`src/adapters/web/errors.py:157`） |
| 意图投影未注入或读取异常 | 503 | `state_unreadable`（已存在，`errors.py:145`） |
| 缺/错令牌 | 401 | `unauthorized`（中间件统一） |
| 未配置令牌且非回环 | 503 | `token_not_configured`（中间件统一） |
| `POST/PUT/PATCH/DELETE /intentions/overview` | 405 | `method_not_allowed`（FastAPI 默认 + 统一信封） |

不新增错误码：`state_unreadable` 与 `invalid_limit` 语义已覆盖，避免无谓的契约扩张。

### 2.7 实现落点（需要新写的文件与改动点）

| 文件 | 改动 | 说明 |
| --- | --- | --- |
| `src/projections/intention_view.py` | 新增 `overview_view(now)` 纯读方法 | 与 `schedule_view`/`today_view` 同源时区口径；零落盘、不调用 `_flush` |
| `src/adapters/web/routers/intentions.py` | 新文件，`register(app, web)` | 只做参数解析 + 响应映射，单条 `@app.get` |
| `src/adapters/web/__init__.py` | `__init__` 追加 `intention_view=None`；`_register_routes()` 追加一行 `intentions.register(app, self)` | 构造参数追加在末尾，不破坏既有位置参数 |
| `src/adapters/web/openapi_contract.py` | `_TAG_PREFIXES` 追加 `("/intentions", "安排")`；`TAG_DEFINITIONS` 末尾追加 `("安排", "待办、日程与目标的只读视图")` | 只追加，不重排既有标签 |
| `src/main.py` | `_wire_multichannel_sensory(..., intention_view=…)`；调用点 `main.py:3087` 传入 | 复用 kernel/clock 共用的唯一投影实例，避免每请求全量重放 |
| `docs/api/openapi.json`、`docs/api/server-api.md` | 重新生成 | `scripts/generate_openapi.py`，CI 的 `--check` 会卡 |
| `tests/unit/test_web_route_snapshot.py` | 追加一行快照 | 快照冻结方法/路径/handler 名/顺序 |

读路径选择说明：

- 不复用 `monitor.py` 的「每请求只读重建」：那会全量扫事件流，且
  `IntentionView.rebuild()` 默认会写 `data/intention.json`，必须子类屏蔽，容易出错。
- 改为注入唯一的活投影实例，`overview_view` 只做内存遍历；handler 在事件循环内
  同步调用（O(条目数)，无磁盘 I/O），与 kernel/clock 的写同循环，不会读到半更新状态。
- 投影缺席（测试替身、装配失败）= 503 `state_unreadable`；真实空数据 = 200 + 三个空分区。

## 3. 客户端（需要新写）

两端都只读：**没有任何创建、编辑、完成、删除、取消按钮**，只有「刷新」。

### 3.1 桌面端：侧栏「日常」组 → 安排

- 入口：`frontend/src/components/AppSidebar.vue:13-20` 的 `navItems` 追加
  `{ id: 'intentions', label: '安排', icon: '🗓', section: '日常' }`；
  `AppSection` 联合类型同步追加。
- 路由：`frontend/src/router/index.ts` 追加
  `{ path: '/intentions', name: 'intentions', component: IntentionsView }`。
- 侧栏高亮映射：`frontend/src/App.vue:40-49` 的 `SECTION_BY_ROUTE` 与
  `SECTION_TO_PATH` 各追加一条，否则进入页面后左侧无高亮。
- 视图：新文件 `frontend/src/views/IntentionsView.vue`，沿用
  `DiaryView.vue` 的 `.page-header / .page-title / .page-desc / .page-card` 版式。
- API：新文件 `frontend/src/api/intentions.ts`，用既有 `apiRequest('GET', 'intentions/overview?limit=50')`。

线框（文字版）：

```
┌───────────────────────────────────────────────────────────┐
│ 安排                                    [刷新]  10:24 更新 │
│ AI 排好的待办与日程，你只查看；要改就在对话里说。          │
├───────────────────────────────────────────────────────────┤
│ 今天                                                       │
│  18:00  买牛奶            [待办]   今日                     │
│  20:30  读一章书          [已提醒] 本周 · 重复             │
│   —     写周报            [待办]   今日                     │
│ 接下来                                                     │
│  明天 09:00  交水电费     [待办]   本周                     │
│  12-25       圣诞采购      [待办]   本周                     │
│   —          年度体检      [待办]   今年目标                │
│ 已完成                                                     │
│  12-19  修台灯            [已完成] 本周                     │
│  12-18  退订会员          [已取消] 今日                     │
└───────────────────────────────────────────────────────────┘
```

- 一行四列：时间（`HH:MM` 或 `MM-DD` 或 `—`）、标题、状态徽标、来源标签。
- 逾期未完成的行在时间列显示「已过期」并降饱和处理（前端用 `due_at < now` 判定，
  不额外请求字段）。
- 已完成分区默认折叠为「已完成（N）」一行，点击展开（只读，纯本地状态）。

### 3.2 安卓：「我的 → 安排」覆盖层

- 入口：`mobile/src/views/MineView.vue` 的「内容」卡片追加一行
  `data-testid="mine-intentions"`，点击 `emit('open-intentions')`。
- 容器：`mobile/src/App.vue` 追加 `intentionsOpen` ref 与
  `<IntentionsView v-if="intentionsOpen" @close="intentionsOpen = false" />`，
  与 `memoryOpen/knowledgeOpen` 同款覆盖层。
- **必须同步** `tabbarVisible`（`App.vue:78-80`）加入 `&& !intentionsOpen`，
  否则覆盖层下页签还在，会破坏「底部四页签不变、覆盖层全屏」的约定。
- 视图：新文件 `mobile/src/views/IntentionsView.vue`，结构照
  `KnowledgeView.vue`（`role="dialog"`、返回箭头、右上「刷新」）。
- API：新文件 `mobile/src/api/intentions.ts`，沿用 `apiRequest('GET', …)` 与
  `ApiError` 分级。

线框：

```
┌──────────────────────────────┐
│ ←   安排              刷新   │
│ AI 排好的安排，你只查看      │
├──────────────────────────────┤
│ 今天                         │
│ 18:00 买牛奶     待办  今日  │
│   —   写周报     待办  今日  │
│ 接下来                       │
│ 明天 09:00 交水电费 待办 本周│
│   —      年度体检  待办 今年 │
│ 已完成（3）              ▾  │
└──────────────────────────────┘
```

- 底部四页签（对话/记账/形象/我的）保持原样，覆盖层打开时页签隐藏、返回后恢复。
- 单行信息与桌面同构，窄屏时来源标签换到第二行。

### 3.3 「来源」怎么显示（不新增字段）

事件与投影里都没有「来源」字段，写者只有 AI 的意图工具（以及 kernel 的重复任务
时间重算），所以「谁创建的」永远是 AI，写在页头说明即可。行内的「来源」列展示
**计划层级**（`horizon`）加两个派生标记：

| 条件 | 来源列文案 |
| --- | --- |
| `horizon=today/week/month/year` | 今日 / 本周 / 本月目标 / 今年目标 |
| 另有 `recur` / `exec_mode=llm` | 追加「· 重复」/「· 定时任务」 |

全部由已有字段拼出，接口不引入 `source`/`kind` 这类新事实。

### 3.4 状态与文案

| 状态 | 桌面 | 安卓 |
| --- | --- | --- |
| 加载 | 三条骨架行 + 「正在读取安排…」 | 同款文案，居中 |
| 空 | 「AI 还没有给你安排待办或日程。在对话里说一句就会出现在这里。」+「去对话」按钮（仅跳转） | 同款，按钮切到对话页签 |
| 失败 | 「安排读取失败，请确认后端可达后重试。」+「重试」 | 同款 |
| 刷新中 | 刷新按钮禁用并显示「刷新中…」 | 同款 |
| 截断 | 分区末尾一行「仅显示最近 50 条」 | 同款 |

空态不隐藏页头说明；失败态不显示 0 条，避免把故障伪装成空数据。

### 3.5 只读约束（硬性）

- 两端视图不出现任何 `POST/PUT/PATCH/DELETE` 调用；`frontend/src/api/intentions.ts`
  与 `mobile/src/api/intentions.ts` 只导出 GET 封装。
- 不出现「完成」「删除」「编辑」「取消」「新建」按钮或滑动操作；唯一可点的
  「去对话」只做路由跳转，不携带任何写动作。

## 4. 刷新策略

| 时机 | 行为 |
| --- | --- |
| 进入页面（`onMounted`） | 拉一次 |
| 点「刷新」 | 拉一次 |
| 桌面窗口重新获得焦点 / 安卓从后台回前台（`visibilitychange`） | 若页面处于打开状态则拉一次（复用两端已有的 focus/前后台监听，不新增机制） |
| 定时轮询 | **不做 30s 轮询** |
| WebSocket | **不新增帧**，不订阅任何推送 |

不轮询的理由：写入口只有「AI 在对话里调用工具」，用户刚下过指令回来看就会命中进入
刷新；页面纯只读，晚几十秒无行为代价；安卓定时请求耗电且受后台限制。若以后真的出现
「用户长时间停留、AI 在后台改了安排」的反馈，再加「页面可见时 60s 轻轮询」只调这个
GET，仍然不碰 WS。

## 5. 测试与验收清单

### 5.1 服务端

新增 `tests/unit/test_intentions_overview.py`：

| 用例 | 断言 |
| --- | --- |
| 只读性 | `/intentions/overview` 路由 `methods == {"GET"}`；全表内没有第二条 `/intentions*` 路由；`POST/PUT/DELETE` → 405 |
| 鉴权 | 配置 `api_token="s3cret"`：无令牌/错令牌 → 401 `unauthorized`；正确令牌 → 200 |
| 空数据 | tmp 数据根无意图事件 → 200，三个分区为空、`totals` 全 0，不是 503 |
| 分区 | 今日 due、今日无 due、未来 due、月/年无 due、done、cancelled 各一条 → 分别落到 today/upcoming/done，终态不进前两区 |
| 时区 | `2026-12-20T16:30:00Z` 与 `2026-12-21T00:30:00+08:00` 视为同一天；naive `2026-12-21T09:00:00` 按 `+08:00` 解释；返回的 `due_at` 全部带 `+08:00` |
| 排序 | 今日按 `HH:MM` 升序、无时间在后；upcoming 先 due 升序再 horizon 层级；done 按 `created_ts` 降序 |
| 完成过滤 | `done`/`cancelled` 不出现在 today/upcoming；`fired=true` 的 open 条目仍在 today |
| 上限/参数 | `limit=abc` / `limit=0` → 400 `invalid_limit`；`limit=999` → 钳到 200；60 条 today + `limit=50` → 返回 50、`totals.today=60`、`truncated.today=true` |
| 投影缺席 | 未注入 `intention_view` 的适配器 → 503 `state_unreadable` |
| 契约 | `test_web_route_snapshot` 更新；`test_openapi_contract` 与 `generate_openapi.py --check` 通过 |

投影单测（可并入 `tests/unit/test_kernel_layers.py` 或新文件）：
`overview_view` 是纯函数——同一事件前缀两次调用结果全等；调用前后
`data/intention.json` 不存在或内容不变（零落盘）。

### 5.2 客户端

| 端 | 文件 | 断言 |
| --- | --- | --- |
| 桌面 | 新增 `frontend/tests/intentions-view.test.ts` | 三个分区与行内容（时间/标题/状态/来源）；空态文案；失败态重试；刷新再次请求；侧栏「安排」路由到 `/intentions` 且高亮 |
| 桌面 | 同上 | **只读断言**：页面内没有任何按钮/表单文案含「完成/删除/编辑/新建/取消」 |
| 安卓 | 新增 `mobile/tests/intentions-view.test.ts`、补充 `mine-view.test.ts` | 「我的」出现 `mine-intentions` 行并发出 `open-intentions`；覆盖层打开时 `app-tabbar` 不存在、关闭后四页签恢复；空/加载/错误三态；只读断言同桌面 |

### 5.3 手工验收

让 AI 建「今天 18:00 买牛奶」「下周一交水电费」「今年读完 12 本书」→ 两端三区落在
今天/接下来/接下来；让 AI 完成或取消一条并刷新 → 条目移到「已完成」且未消失；
断开后端再刷新 → 失败态 + 重试，不显示空列表。

## 6. 默认决定（无需再讨论）

| 项 | 默认 |
| --- | --- |
| 接口形态 | 单个 `GET /intentions/overview`，不做 `from/to`、不做分页 |
| 分区口径 | 服务端算好 today/upcoming/done；每区 `limit` 默认 50、上限 200，超出用 `truncated` 提示 |
| 时区 | 固定 `Asia/Shanghai`，`due_at` 一律 `+08:00` |
| 已完成 | 按 `created_ts` 倒序（`closed_ts` 列 P2）；含 `cancelled` 并标「已取消」 |
| 月/年目标 | 放「接下来」，无日期时排在有时刻条目之后 |
| 来源列 | 由 `horizon` + `recur`/`exec_mode` 派生，不新增字段 |
| 敏感字段 | 不返回 `instruction`/`max_rounds`/`cancel_reason` |
| 刷新 | 进入 + 手动 + 回前台；不轮询、不加 WS 帧 |
| 入口 | 桌面侧栏「日常」→「安排」（`/intentions`）；安卓「我的 → 安排」覆盖层，四页签不变 |
| 写能力 | 零；仅「刷新」「重试」「去对话」三个无副作用动作 |
| 事件契约 | 零新增、零修改（`event_registry` 不动） |

## 7. 仍需产品确认（只列影响产品的）

1. **已完成分区的保留范围**：默认按 `limit=50` 倒序，不按天数过滤。若希望「只看最近 7 天完成」，需新增时间窗口参数（会扩大接口契约）。
2. **安卓是否需要「去对话」按钮**：默认在空态提供纯跳转（无写动作）；若要严格「纯展示」可去掉。
3. **是否展示目标父子层级**：`parent_id` 已透传但界面不缩进；要显示「月度目标 → 本周行动」需补树形排序（复用 `goal_tree`），属本期之后。
