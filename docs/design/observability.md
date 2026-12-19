# 观测入口与记忆端点命名（A7）

> 本文定义“观测只有一个入口”的信息架构、`/memory/*` 三类能力的命名收口，
> 以及内部诊断端点的处置口径。契约以本文与 `docs/design/api-inventory.md` /
> OpenAPI 为准；实现见 `src/adapters/web/routers/*` 与 `frontend/src/views/settings/SettingsMonitorPage.vue`。

## 1. 单一入口

- 唯一入口：**设置 → 监测**（桌面端 `/settings/monitor`）。
- 原侧栏「观测看板」（`/observability`）是重复入口：只有一块「定时任务最近运行」，
  其余区块与设置 → 监测重复。A7 起：
  - 该页删除，内容并入设置 → 监测；
  - `/observability` 保留为重定向路由 → `/settings/monitor`（旧深链接/书签不白屏）；
  - 侧栏「系统」分组随该入口退场，不再渲染空分组。
- 设置页的「监测」页签保留（产品要求设置页保留监测能力），页面内不再有第二个观测页。

## 2. 页面区块与数据来源

所有区块只读、只发 `GET`；每块独立三态（加载骨架 / 空态 / 错误条），单块失败不连坐其余块。
「只保留有真实数据的区块」——下表即全部区块，没有“待后端点亮”的占位图表。

| 区块 | 数据来源 | 真实数据 | 空状态文案（用户能懂的话） |
| --- | --- | --- | --- |
| 存储服务 | `GET /monitor/storage` | 是 | 由卡片自身给出（连接信息/资产目录） |
| 事件记录 | `GET /monitor/eventstream` | 是 | 事件流还是空的——第一句话落下后，这里会开始计数。 |
| 后台同步进度 | `GET /monitor/projections` | 是 | 还没有可同步的事件——位点与水位会在第一次提炼后出现。 |
| 提炼进度 | `GET /monitor/refine/status` | 是 | 还没有提炼运行记录。 |
| 提炼产出 | `GET /monitor/refine` | 是 | 提炼链尚无落账——夜间提炼跑过之后这里会有记录。 |
| 模型调用 | `GET /monitor/llm?window=24h\|7d` | 是 | 近 24h 没有 LLM 调用记录 / 还没有 LLM 遥测日志。 |
| 语音质量 | `GET /monitor/speech` | 是 | 还没有语音调用记录——说一句话或开启语音合成后这里会出现首响统计。 |
| 主动关怀 | `GET /monitor/proactive` | 是 | 还没有主动性判定记录。 |
| 定时任务最近运行 | `GET /monitor/tasks` | 是 | 还没有定时任务运行记录——任务到点执行后，这里会显示触发时间、状态、预算与结果。 |

区块标题使用产品语言（事件记录 / 后台同步进度 / 提炼进度 / 提炼产出 / 模型调用 / 语音质量 / 主动关怀），
不再出现“只读投影 / 状态位点 / 遥测日志”这类开发术语式说明。

## 3. `/memory/*` 命名收口

历史原因 `/memory/*` 前缀下混装了三件事。A7 按领域拆开，**旧路径保留一个发布周期**，
响应形状逐字节不变；桌面端改调新路径。

| 领域 | 规范路径（新） | 旧路径（兼容，OpenAPI `deprecated`） | 响应形状 |
| --- | --- | --- | --- |
| 对话原文索引（用来回查原话） | `GET /recall/status` | `GET /memory/status` | `{conversation_index?: {...}}`，键缺席 = 数据源缺席 |
| 知识向量空间（embedding 空间/作业） | `GET /knowledge/embeddings/spaces`<br>`POST /knowledge/embeddings/spaces`<br>`GET /knowledge/embeddings/jobs/{job_id}`<br>`POST /knowledge/embeddings/spaces/{space_id}/switch`<br>`POST /knowledge/embeddings/jobs/{job_id}/retry`<br>`POST /knowledge/embeddings/spaces/{space_id}/probe` | `GET/POST /memory/embedding/spaces`<br>`GET /memory/embedding/jobs/{job_id}`<br>`POST /memory/embedding/spaces/{space_id}/switch`<br>`POST /memory/embedding/jobs/{job_id}/retry`<br>`POST /memory/embedding/spaces/{space_id}/probe` | 不变（错误码与 503 声明式缺席同旧路径；构建暂停后 `probe` 是唯一恢复入口） |
| 数据来源擦除（治理台账） | 无（产品未定是否给用户入口） | `POST /memory/sensitive/*`、`GET /memory/sensitive/assets`、`POST /memory/sensitive/erase` | 不变 |

补充约定：

- 新旧路径是同一实现的两条注册，handler 各自命名：旧 handler 名保持不变（OpenAPI
  `operationId` 不变），新路径使用 `recall_status` / `knowledge_embedding_*`。
- 弃用窗口：至少一个发布周期（与 `/files`、`/history/{sid}` 同口径）。旧路径在 OpenAPI
  标 `deprecated`，行为、鉴权、错误码不变；删旧路径前需两端确认无调用。
- 反代与前端回壳清单同步：`scripts/web_proxy.py` 的 `API_PREFIXES` 与
  `src/adapters/web/__init__.py` 的 `_API_FIRST_SEGMENTS` 都加入 `/recall`，否则自部署
  反代会把 `/recall/status` 当成静态页面回 `index.html`。

## 4. 半成品端点处置

| 端点 | 处置 | 原因 |
| --- | --- | --- |
| `GET /recall/status`（原 `/memory/status`） | 接界面：记忆页「对话原文库」状态卡 | 有真实数据、有用户价值 |
| `/knowledge/embeddings/*`（原 `/memory/embedding/*`） | 接界面：设置 → 模型 → 用途配置 → 向量空间卡 | 有真实数据，可建/切换/重试 |
| `GET /memory/sensitive/assets` | 保留为**内部诊断** | 治理台账盘点；产品未决定是否给用户入口 |
| `POST /memory/sensitive/preview` / `requests` / `requests/{id}` / `retry` / `undo` | 保留为**内部治理/运维控制面** | 屏障先行，只登记与定位，不执行破坏性动作；无客户端调用 |
| `POST /memory/sensitive/erase` | 保留并始终 409 `hard_delete_unavailable` | 物理擦除未启用，不伪造“已彻底删除” |
| `GET /config/capabilities`、`POST /config/capabilities/probe` | 保留为**内部诊断** | 装配自检用，无客户端入口 |
| `GET/PUT /config/rerank` | 保留为客户端接口 | 向量空间卡在用（精排开关） |

内部诊断端点不承诺稳定性、不出现在客户端功能清单里；本轮不新增用户入口、不发明新的
删除/擦除行为。

## 5. 版本握手

- 服务端 `GET /version` 返回 `version` / `min_pc_version` / `min_android_version`
  （空串 = 不限制）。
- 桌面端连接成功后读取并比较 `min_pc_version`；低于门槛时在应用顶部给出可操作提示
  （“服务器要求至少 X 版本，请更新桌面客户端”），不锁死、不白屏；端点缺席或解析失败
  不阻断（老服务端正常形态）。
