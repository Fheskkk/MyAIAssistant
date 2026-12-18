# Kernel 分层（A5）

> 本文是 A5「拆 kernel」的落地说明：`src/kernel/kernel.py` 只保留对话轮与工具环，
> 任务执行、结果交付、提醒/周报消费拆成独立模块；主动开口只有一个出口。
> 行为契约（事件顺序、幂等键、回执锚点、折叠时点）与拆分前逐字一致，由
> `tests/characterization/test_kernel_event_sequence.py` 冻结。

## 1. 目标分层

| 层 | 模块 | 入口 | 职责 |
| --- | --- | --- | --- |
| 对话轮 + 工具环 | `src/kernel/kernel.py` | `run()` / `handle_message()` / `_run_turn()` | 信箱消费与去重、每会话串行、上下文组装、AgentRunner 工具环、轮内护栏、折叠态、运行读模型、停止面、崩溃恢复扫描 |
| 任务执行环 | `src/kernel/task_ring.py` | `TaskRing.run()` | `exec_mode=llm` 的受限 agent 循环（只读白名单、独立工具轮预算、`persist_reply=False`）、终态裁决、`task_decision`、`recur` 重算、迟到提醒判定 |
| 结果交付 | `src/kernel/delivery.py` | `DeliveryRing.deliver()` | 后台任务结果领取/注入/结算（present / suppress / 回待交付）、沉默超时后的接力交付轮 |
| 提醒/周报消费 | `src/kernel/proactive_ring.py` | `ProactiveConsumer.handle()` | reminder / review_due 的「该不该发、发什么」唯一判定处 |
| 主动消息出口 | `src/kernel/proactive_ring.py` | `ProactivePublisher.publish()` | **唯一**主动消息落账面：append → 置锚 → 折叠 → 全渠广播 + 逐渠道回执 |
| 渠道交付面 | `src/kernel/channel_sink.py` | `ChannelSink` | 渲染注册表、flush 检查点、本轮锚点账、集中回执 |

`kernel.py` 保留的同名入口只是分派/兼容缝：`handle_proactive`、`deliver_proactive`、
`deliver_background_task`、`background_task_delivered`、`_task_tools`。

## 2. 装配图

```text
main._amain（唯一装配根）
  ├─ storage / context_builder / tools / dialogue_tools / renderer / llm / task_llm
  │    / intention_view / guard / confirm_flow / compressor  ──显式注入──┐
  ▼                                                                     │
Kernel(...)                                                             │
  ├─ ChannelSink(storage, renderer)            # 注册表 + 锚点账 + 回执   │
  ├─ ProactivePublisher(storage, sink)         # 主动消息唯一出口         │
  ├─ TaskRing(storage, builder, tools, publisher, intention_view,        │
  │           chat_llm, task_llm, refresh_view)                          │
  ├─ ProactiveConsumer(storage, builder, publisher, task_ring,           │
  │                    intention_view, llm)                              │
  └─ DeliveryRing(storage, builder, dialogue_tools, sink, folded, locks, │
                  history_view, guard_scan_chunks, guard_scan_tool_result,│
                  llm, task_service)                                     │
                                                                         │
main: brain.renderer_registry[渠道] = 消费者（注册权在装配根） ◄──────────┘
main: brain.task_service = BackgroundTaskService(...)
main: TaskResultDispatcher(brain) → brain.deliver_background_task
main: proactive 编排 → brain.deliver_proactive
```

- 所有外部依赖由 `main` 注入 `Kernel(...)`，三层从这些已注入依赖构造；没有全局
  单例、没有 `getattr`/懒构造的第二条装配路径。
- `kernel_factory` 重建内核时三层随实例重建（进程内台账、proactive 折叠态随实例
  消亡），共享的 storage / 工具执行器 / renderer 消费者同素材重挂。

## 3. 主动开口唯一出口

```text
clock ──声明──► reminder / review_due 事件（不触达渲染/广播）
                        │
                        ▼
              ProactiveConsumer.handle()        # 唯一判定：该不该发、发什么
                 ├─ 终态意图 → 静默
                 ├─ workday 非工作日 → 静默重算
                 ├─ exec_mode=llm → TaskRing.run()
                 │        └─ 终态 MESSAGE/降级 → Publisher.publish(intention_ref)
                 ├─ direct → llm.review 通过 → Publisher.publish
                 └─ 拒绝 → 安静
proactive 编排 ──判定在编排位──► ProactiveConsumer.deliver(decision_ref)
                                          └─ Publisher.publish(decision_ref)
```

结构约束：`src/kernel/kernel.py` 不再出现 `"proactive": True` 的写入，主动消息
只由 `ProactivePublisher.publish()` 落账（单测
`tests/unit/test_kernel_layers.py::test_kernel_source_no_longer_writes_proactive_messages`
守护）。

## 4. 事件顺序与幂等键（拆分前后不变）

| 场景 | 事件顺序 | 幂等键 / 锚点 |
| --- | --- | --- |
| 对话轮（带工具） | `turn_execution(started)` → `tool_call` → `tool_result` → `message(assistant)` → `turn_execution(completed)` | `turn_ref = user.event_id`；回执锚点 = 本轮 assistant event_id |
| 任务执行环 | `tool_call` → `tool_result` → `message(proactive, intention_ref)` → `task_decision`（`recur` 在场时再 `intention_updated`） | `(intention_ref, fire_at)`；重复触发零新模型调用、零重复推送 |
| 直通提醒 | `message(proactive=True)`，`session_id=None` | 同 `intention_ref` 只发一次（`IntentionView.mark_fired` 并集） |
| 周报 | `message(proactive=True, review="weekly")` | 无 `intention_ref` |
| 编排主动消息 | `message(proactive=True, decision_ref=...)` | `decision_ref` 排除悬空提醒补发 |
| 崩溃恢复 | 悬空 user 事件原样重新入队；过期未消费 reminder 重新入队 + `late=True` | 同 `event_id` 保 `_handled`/`_requeued` 去重；`task_decision` 台账预填 |

## 5. 行为等价验证

- `tests/characterization/test_kernel_event_sequence.py`：对话轮、任务环、重复触发、
  直通提醒（放行/拒绝）、恢复补发的事件序列与关键载荷在拆分前先冻结，拆分后逐字
  通过。
- `tests/unit/test_kernel_layers.py`：三层各自独立构造（ChannelSink 回执四道门、
  Publisher 唯一出口、TaskRing 幂等/迟到判定、DeliveryRing 三态），不依赖 Kernel。
- `tests/agent/*`：任务环预算/超时/SKIP/MESSAGE/degraded、接力交付、工具白名单继承
  原样通过。

## 6. 不在 A5 范围

- 时钟拆分（提醒、夜间摄取、灵魂演化、原文索引同步各自独立）与工具家族统一 →
  A6（已完成，见 `docs/design/schedulers.md`）；
- 主动消息回流用户会话、直调预算自适应 → A8；
- 不改接口契约、不改数据库、不改用户可见行为。
