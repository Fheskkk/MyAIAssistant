# 调度与循环（A6）

> 本文是 A6「时钟拆分与工具家族统一」的落地说明：原来同一个心跳承担的
> 提醒、周日复盘、03:33 夜间摄取、灵魂演化、对话原文索引同步，拆成各自独立的
> 驱动循环；主对话与任务执行体共用同一套知识工具。
> **触发时刻、幂等键、补偿与失败重试行为与拆分前一致**，不新增接口、不改数据库。

## 1. 循环清单（逐个列，不留「杂项」）

| 循环 | 模块 / 入口 | 周期 | 职责 | 幂等键 | 补偿与重试 | 日志字段 |
| --- | --- | --- | --- | --- | --- | --- |
| 提醒声明 | `src/adapters/clock/reminders.py`<br>`ReminderDriver.run()/tick()` | 30–60s（默认 45s；红线不得 <30s） | 扫 IntentionView，到期且未触发的意图 append `reminder`（只含 `fire_at/text/context/intention_ref`）→ `mark_fired` → 投 kernel 信箱。只声明事实，不执行提醒 | `intention_ref`：视图 `fired` 并集 + 进程内 `_declared` | 视图读取失败 = 下一滴答重扫；append 失败不置标记，下一滴答重试；墙钟高水位防回拨重复声明 | `event_id`、`intention_ref` |
| 周日复盘声明 | `src/adapters/clock/review.py`<br>`ReviewDriver.run()/tick()` | 同上（判定窗 `HH:MM == 20:00` 且周日） | append `review_due(period="week")` → 投信箱。只声明不生成周报 | ISO 周：进程内周标记 + T0 `review_due` 扫描（跨重启持久兜底） | 声明失败不置标记（下一滴答重试）；错过判定窗（停机）不补发，下周判定窗重臂 | `event_id` |
| 夜间摄取 | `src/adapters/clock/nightly.py`<br>`NightlyDriver.run()/tick()` | 同上（判定窗 `HH:MM == 03:33`） | 判定窗内按「摄取 →（注入时）日记索引对账 → 灵魂演化 → 会话快照」次序执行一次 | 进程内当日标记（同夜不重跑）；摄取侧指纹表 / T0 账本；日记对账按内容 sha | 当日标记先置后跑：中途崩溃由摄取位点与账本下一轮补齐；摄取失败不连坐灵魂演化；演化失败不连坐快照；快照写失败只记日志 | `event_id`（摄取事件自带）、`trigger` |
| 灵魂演化 | `src/adapters/clock/soul.py`<br>`SoulDriver.run()/tick()` | 每小时（启动即首轮；按 `now` 的 3600s 窗口判定） | 按 `diary_versions` 账本消费日记等原文，产出 `soul_rewritten` | 账本位点（重复触发零重复改写）；`state/soul_refine.paused` 哨兵在场即跳过 | 失败只记日志，下一个整点窗口重试，不连坐其他循环 | `soul` / 暂停提示 |
| 原文索引同步 | `src/adapters/clock/recall.py`<br>`RecallSyncDriver.run()/tick()` | 每周期一次（工作线程执行，不占事件循环） | 调装配根注入的 `indexer.sync(blocking=False)`：追平对话原文索引 | PG advisory lock 只尝试一次（被占 = 本周期跳过） | 上一轮未完成则跳过（不重入、不堆积）；失败下一周期重试 | debug 完成报告 / warning 失败原因 |
| 日记索引 worker | `src/diary/index_worker.py`<br>`DiaryIndexWorker.run()`（既有，A6 不重建） | 有积压 2s 轮询，空闲 30s | 保存后的整篇重切与向量写入；串行处理避免打爆 embedding | 按 `(day, version/sha)` 去重，版本被更新则以新版本重跑 | 失败 30s 退避重试；启动扫描 + 夜间对账（由夜间摄取的 ingest_runner 调起）补齐缺口 | 入队/失败/重试 |
| 主动性编排 | `src/proactive/orchestrator.py`（既有，A6 不重建） | `policy.interval_minutes`（出厂关闭） | 意图快照 → 判定 → 落账 `proactive_decision` → 放行则经唯一出口发消息 | `decision_ref`；ThrottleView 从 T0 重建 | 单次巡检异常只记日志；失败追记拒绝行，不立即重试 | `decision_ref` |
| 日记感官 | `src/adapters/diary/`（既有，A6 不动） | 300s 轮询 + 30s 稳定窗 | 只登记日记目录 mtime 变化，回调只入索引队列 | mtime 快照 | 轮询失败下一轮重扫 | 轮询/稳定窗 |
| 生图配置热更 | `src/main.py` `_image_watch_loop`（既有） | 文件指纹轮询 | 生图配置变化即重建客户端 | 文件指纹 | 下一轮重读 | 指纹 |

约束：

- 夜间摄取里**不新建**日记索引循环：日记索引对账仍复用同一 `DiaryIndexWorker`
  队列（`find_missing` + `enqueue_if_absent`），与实时保存共用一条队列，避免同一
  文档版本并发写。
- 主动性编排保持自己已有的巡检循环，A6 不把它并进时钟，也不新增第二个「主动开口」
  判定点（唯一出口仍是 `ProactivePublisher.publish()`）。

## 2. 拆分前后对照

| 职责 | 拆分前 | 拆分后 |
| --- | --- | --- |
| 提醒声明 | `Clock._beat` → `_scan_intentions` | `ReminderDriver`（独立循环） |
| 周日复盘 | `Clock._beat` → `_maybe_weekly_review` | `ReviewDriver`（独立循环） |
| 夜间摄取 + 灵魂 + 快照 | `Clock._beat` → `_maybe_nightly`（夜间摄取还顺带调日记对账） | `NightlyDriver`（独立循环） |
| 灵魂演化（每小时） | `Clock.tick` 里的 `_soul_task` | `SoulDriver`（独立循环） |
| 原文索引同步 | `Clock.tick` → `_schedule_recall_sync` | `RecallSyncDriver`（独立循环） |

`Clock` 只剩组合与生命周期：`Clock.run()` 为每个驱动起一个命名任务并等待它们，
`Clock.tick()` 是手动/测试面（逐个驱动各跑一次）。单个驱动循环内的异常在自己的
循环里消化（独立日志、独立降级），不会让其他驱动停摆；一个驱动变慢也不再拖延其他
（拆分前夜间摄取与提醒扫描共用同一个维护任务）。

触发时刻不变：判定窗仍是 `HH:MM` 精确匹配 + 周期 ≤60s 保证不漏窗；灵魂演化仍是
「启动即首轮 + 每小时一次」；原文索引同步仍是「每周期最多一次、上一轮未完则跳过」。
顺序约束不变：夜间摄取先于灵魂演化（保证当日摄取事件先于演化可见），演化完成后才
写会话快照（唯一合法物化点）。

## 3. 工具家族（单一来源 `src/tools/families.py`）

| 能力 | 工具名 | 定时任务执行体 | 主对话 | 接力任务执行体 | 直调 | 需确认 | 注册时机 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 知识目录 | `knowledge_libraries`（无参数） | ✅ 只读工具轮 | ✅ 直调只读 | ✅ 只读工具轮 | 仅主对话 | 否 | import 即注册 |
| 知识检索 | `knowledge_search`（`scope=libraries/files`） | ✅ 只读工具轮 | ✅ 直调只读 | ✅ 只读工具轮 | 仅主对话（不经 `dispatch_task`） | 否 | import 即注册 |
| 知识续读 | `knowledge_read` | ✅ 只读工具轮 | ✅ 直调只读 | ✅ 只读工具轮 | 仅主对话 | 否 | import 即注册 |
| 大文件检索（遗留兼容名） | `file_search` | ✅ 保留（旧提示词/旧白名单） | ❌ 不提供（同一能力用 `knowledge_search(scope=files)`） | ✅ | 否 | 否 | 按需（大文件入库触发，时机不变） |
| 对话原文检索 | `conversation_search` | ❌（记忆家族，A6 不并入） | ✅ 直调只读 | ✅ | 仅主对话 | 否 | import 即注册 |
| 对话原文续读 | `conversation_read` | ❌ | ✅ 直调只读 | ✅ | 仅主对话 | 否 | import 即注册 |
| 本地文件读取 | `read_file` / `list_files` | ✅ | ❌（经 `dispatch_task`） | ✅ | 否 | 否 | import 即注册 |
| 联网检索 | `web_search` | ✅ | ❌（经 `dispatch_task`） | ✅ | 否 | 否 | import 即注册 |
| 待办/意图 | `intention_*` | 仅 `intention_list`（只读） | ❌（经 `dispatch_task`） | 写类被接力封锁 | 否 | 年/月创建与取消需确认 | import 即注册 |
| 派发/交付 | `dispatch_task` / `resolve_delivery` | ❌ | ✅ | ❌ | 是 | 否 | import 即注册 |

统一口径：

- 知识工具名只有一个来源：`KNOWLEDGE_TOOL_NAMES`（`knowledge_libraries` /
  `knowledge_search` / `knowledge_read`）。主对话白名单与定时任务执行体白名单都从它取，
  **不再各写一份**。`knowledge_libraries` 只列 `ai_access=true` 的库（目录 ≤800 字符，
  超出按文档数/更新时间截断），目录不常驻 system 段。
- 两个执行体的差异只剩「是否直调」：主对话把知识工具当作本轮直调（结果回传同一个
  模型继续生成），定时任务执行体把同一批工具当作受限工具轮（只读、预算计一轮）。
- `file_search` 是已合并的兼容别名，注册时机与工具名不变；只在定时任务执行体保留
  （旧提示词/旧白名单会引用它），主对话不提供，避免同一能力出现两个名字。
- 知识工具可见范围变化：定时任务执行体新增 `knowledge_search` / `knowledge_read`
  两个**只读**工具（后端仍按库授权过滤，未授权库检索不到）。这是模型可见工具范围的
  扩大，已在 `docs/changelogs/server.md` 写明；没有新增写权限，也没有新增确认流。
