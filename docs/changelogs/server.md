# 服务器后端发布说明

## 未发布（0.10.0 之后）

* 变更内容：
  * 内部重构（无接口变化）：知识域单一写入管线——`knowledge_documents` / `knowledge_document_versions` / `knowledge_chunks` / `knowledge_chunk_vectors` 四张表的 DML 收口到 `src/knowledge/writes.py`（`KnowledgeWrites`），上传（`/knowledge/files`）、会话/摄取集合投影与日记索引共用同一条写入路径，日记不再直接持有知识表 SQL。
  * 内部重构（无接口变化）：知识文档权威面从 `src/storage/pg_knowledge.py` 迁到 `src/knowledge/documents.py`（类名 `PGKnowledgeStore` 与行为不变），知识资料存储归知识域负责人。
  * 内部重构（无接口变化）：切断 `src/storage` 对上层领域的反向依赖——会话读模型映射改为 `PgEventStore(..., message_view=...)` 端口注入（装配根注入 `projections.conversations.message_view`）；备份恢复的知识域对账改为 `verify_restored(..., knowledge_check=...)` 端口注入（`scripts/restore.py` 注入 `knowledge.backup_check.verify_knowledge`）。storage 不再 import `knowledge` / `projections` / `diary`（含函数内局部导入），并由单测分层守卫防回归。
  * 知识资料入口合并（契约见 `docs/design/knowledge-api.md`）：`/knowledge/files` 为主路径；`GET /knowledge/files` 新增 `?library_id=` 过滤，且**不再返回内置日记库**（`library_id='diary'`）的资料——日记只在日记页查看与操作；非法库标识返回 400。
  * 日记库在资料面只读：`POST /knowledge/files` 指定 `library_id=diary`、`DELETE /knowledge/files/{doc_id}` 命中日记文档时返回 403 `library_readonly`。此前可从「知识资料」列表删掉日记索引，随后被夜间对账重建（“删了又回来”）。
  * `/files` 旧入口保留为 deprecated 薄适配层：`POST /files`、`GET /files/{kb_id}` 响应**增量**返回 `doc_id` 与 `library_id`（`kb_id` 与 `doc_id` 同值），旧键 `kb_id`/`mode` 不变；`POST /files/{kb_id}/promote` 语义不变。
  * 检索工具合并：`knowledge_search` 新增 `scope`（`libraries` 默认，行为不变；`files` 检索已入库大文件）与 `doc_id`（限定单个大文件）参数；`file_search` 保留同名工具与按需注册时机，收敛为其兼容别名，输出文案不变。
  * 桌面端「记忆 → 知识资料」新增按库过滤下拉（`knowledge/files?library_id=`），列表不再出现日记条目；展示字段（名称、库、状态、chunk 数）不变。
  * `GET /version` 增加 `min_pc_version` / `min_android_version`（空串 = 不限制）；缺省值在 `src/version.py` 声明，可用 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 覆盖。门槛只声明不强制，服务端不拒绝低版本客户端。
  * 服务端接收并记录请求头 `X-Client-Version` / `X-Client-Platform`（只进日志上下文，不参与认证或版本裁决）。
  * 高危操作确认闭环：确认流登记提案后向发起会话推送 WebSocket `confirm_request` 帧（`id` / `question` / `options`，与桌面端确认卡既有解析面一致），客户端经 `POST /chat` 的 `interactive_action` 回传确认或拒绝；确认后执行、拒绝/超时零执行，重复确认幂等无效。确认终态另推增量帧 `confirm_result`。`POST /chat` 的交互响应体新增 `consumed` 键。
  * `GET /assets/{ast_id}` 在保留 `Authorization: Bearer` 的同时，允许该读路径用 `?token=` 查询参数认证（桌面端 `<img>` / `<a>` 无法附加请求头）；其余端点仍只认请求头。
  * 接口盘点：`GET /sessions`、`DELETE /sessions/{sid}` 在单窗口产品下保留为内部/运维接口（客户端不使用，不承诺稳定）；`POST /files`、`GET /files/{kb_id}`、`DELETE /files/{kb_id}` 在 OpenAPI 标记 `deprecated`（客户端改走 `/knowledge/*`），`POST /files/{kb_id}/promote` 仍是会话临时件转长期的唯一入口，未废弃；`/config/capabilities`、`/memory/sensitive/*` 为内部管理/诊断面（客户端不调用），`/accounting/meta` 为安卓端账本在用的客户端接口。
  * 会话历史收口（契约见 `docs/design/conversation-history.md`）：`GET /history` 成为唯一历史主路径，新增可选 `session_id`（会话作用域过滤，取代客户端对 `GET /history/{sid}` 的调用）与 `before`（不透明游标，取上页 `next_before`）；响应新增 `next_before`（仅 `has_more=true` 时给出）。`before_ts`/`before_id`/`oldest_ts`/`oldest_id` 保留为兼容窗口字段，行为不变。
  * 旧会话接口退场标记：`GET /history/{session_id}`、`GET /sessions`、`DELETE /sessions/{session_id}` 在 OpenAPI 标记 `deprecated`，保留至少一个发布周期；`GET /sessions`、`DELETE /sessions/{sid}` 仍是内部/运维面（第一方客户端无调用）。桌面端删除无入口的 `/history/:sessionId` 路由与 `HistoryView.vue`；两端会话快照改走 `GET /history?session_id=`。
  * 临时资料生命周期明确（无接口变化）：显式结束会话（内部 `DELETE /sessions/{sid}`）→ `session_ended` → `kb_drop` 删除会话知识集合与待注入态；服务重启保留 PG 会话集合，进程内存待注入态丢失且不重建；客户端切换服务器不清理旧服务器数据。未新增用户可见的删除行为。
  * 内部重构（无接口变化）：web 适配器按域拆分——`src/adapters/web/__init__.py` 的路由注册面搬到 `src/adapters/web/routers/*`（chat / history / config / knowledge / diary / accounting / media / mcp / model_config / system / monitor / companion / middleware），`WebAdapter._register_routes()` 按固定顺序委托；路径、方法、handler 名、鉴权、CORS 白名单与 OpenAPI 契约逐条不变。模块图与装配说明见 `docs/design/web-adapters.md`，逐条路由清单见 `docs/design/api-inventory.md`。
  * 内部重构（无接口变化）：装配根收口——删除 web 适配器里经 `kernel/assembly` 的运行时自装路径（缺省知识面 `_build_default_kb`、MCP 活动桥 `_resolve_mcp`、`__getattr__` 懒构造 `soul_operations`），改由 `main` 显式注入；依赖缺席时对应端点族仍按原样声明式 503（`/files`、`/mcp/*`、`/soul*`）。新增路由快照测试 `tests/unit/test_web_route_snapshot.py` 守护拆分前后的方法/路径/handler/顺序一致。
  * 内部重构（无接口变化）：kernel 分层——`src/kernel/kernel.py` 只保留对话轮与工具环；任务执行环拆到 `src/kernel/task_ring.py`、后台任务结果交付拆到 `src/kernel/delivery.py`、提醒/周报消费拆到 `src/kernel/proactive_ring.py`、渠道渲染/锚点/回执拆到 `src/kernel/channel_sink.py`。主动消息只剩一个出口 `ProactivePublisher.publish()`（直通提醒、任务执行环、主动性编排共用），不再由 kernel 直接落账。事件顺序、工具配对、幂等键（`(intention_ref, fire_at)`）、回执锚点与“未完成”标记行为不变，由 `tests/characterization/test_kernel_event_sequence.py` 冻结、`tests/unit/test_kernel_layers.py` 分层单测守护；分层与装配图见 `docs/design/kernel-layers.md`。
  * 内部重构（无接口变化）：时钟拆分——原先同一个心跳承担的「到期提醒声明 / 周日 20:00 复盘声明 / 03:33 夜间摄取 / 灵魂演化 / 对话原文索引同步」拆成五个独立驱动（`src/adapters/clock/reminders.py`、`review.py`、`nightly.py`、`soul.py`、`recall.py`），`Clock` 只做组合与生命周期（每个驱动一个命名任务、独立日志字段 `clock.reminders` / `clock.review` / `clock.nightly` / `clock.soul` / `clock.recall`）。触发时刻（30–60s 心跳判定窗、周日 20:00、03:33、每小时、每轮一次）、幂等键、补偿与失败重试行为与拆分前一致；一个驱动失败或变慢不再影响其他（夜间摄取不再拖住提醒扫描）。日记索引 worker 与主动性编排继续用各自既有循环，没有新增第二套。循环职责/幂等/补偿对照表见 `docs/design/schedulers.md`。
  * 工具家族统一（接口无变化，模型可见工具范围变化）：知识工具名收口到单一来源 `src/tools/families.py`（`knowledge_search` / `knowledge_read`），主对话白名单与定时任务执行体白名单都从它取，删除按执行体各写一份的知识工具名。定时任务执行体（`exec_mode=llm`）的白名单改为「基础只读 + 知识家族」，因此定时任务里的模型现在也能调用 `knowledge_search` / `knowledge_read`——**仍为只读**，后端按库授权过滤（未授权库检索不到），没有新增写权限或确认流。`file_search` 保留为 `knowledge_search(scope="files")` 的兼容别名，工具名与按需注册时机（大文件入库触发）不变，继续只在任务执行体保留；主对话仍只用 `knowledge_search(scope=files)`，不提供该别名。工具 × 执行体对照表见 `docs/design/schedulers.md`。
  * 观测入口合并（接口只增不减）：桌面端「观测看板」与「设置 → 后台监测」合并为单一入口「设置 → 监测」，页面只保留后端真实提供的数据区块，「定时任务最近运行」并入；原 `/observability` 路由重定向到 `/settings/monitor`，侧栏「观测看板」退场。服务端 `monitor/*` 只读端点与响应形状不变。信息架构与覆盖表见 `docs/design/observability.md`。
  * `/memory/*` 命名收口（旧路径保留一个发布周期）：对话原文索引改用规范路径 `GET /recall/status`（响应形状不变，仍只报 `conversation_index`，数据源缺席 = 键缺席）；知识向量空间改用 `GET/POST /knowledge/embeddings/spaces`、`GET /knowledge/embeddings/jobs/{job_id}`、`POST /knowledge/embeddings/spaces/{space_id}/switch`、`POST /knowledge/embeddings/jobs/{job_id}/retry`。旧路径 `GET /memory/status`、`/memory/embedding/*` 保留为同一实现的薄适配，并在 OpenAPI 标记 `deprecated`；鉴权、错误码与 503 声明式缺席行为不变。
  * 半成品端点处置（无接口变化）：`/memory/sensitive/*` 保留为**内部诊断/运维面**（产品未决定是否给用户入口，本轮不新增入口、不发明删除行为，`POST /memory/sensitive/erase` 继续始终 409 `hard_delete_unavailable`）；`/config/capabilities`、`/config/capabilities/probe` 同样标记为内部诊断。清单与原因见 `docs/design/observability.md` §4。
  * 自部署反代前缀同步：`scripts/web_proxy.py` 的 `API_PREFIXES` 与 `src/adapters/web/__init__.py` 的 `_API_FIRST_SEGMENTS` 加入 `/recall`，避免 `/recall/status` 被当成静态页面回 `index.html`。
  * AI 自主性改进（A8，接口契约与数据库结构不变，模型可见工具范围变化）：主对话白名单新增意图五件（`intention_create/update/complete/cancel/list`）、只读文件两件（`read_file`/`list_files`）与预算延期（`request_tool_extension`）。today/week 意图创建、更新与完成直接落账；month/year 创建与任何取消仍在工具内部走既有确认流（未确认零落账）。只读文件继续受物理白名单根 + 库授权 allow-list 约束（失败关闭），未新增写文件能力；写入、联网搜索、MCP、`claude_code` 与批量任务仍必须 `dispatch_task`。契约见 `docs/design/autonomy.md`。
  * 主动消息回流（A8，无接口变化）：主动消息仍只落 `session_id=None` 的系统级会话；新增 `ProactiveInbox` 让下一轮用户会话在 system 段只读看到最近一条主动消息（每个会话对同一条只注入一次，进程内记忆；重启后首次用户轮懒扫描一次事件流）。不新增会话结构、不复制消息事件、不改历史与回执。
  * 知识零点击召回（A8，可配置、默认关闭）：`configs/memory.yaml` 新增 `retrieval.auto_recall`（默认 `false`）与 `retrieval.auto_recall_k`（默认 `3`）。开启后，用户未显式选库的轮会用当前消息对**已授权库**做小 k 检索；未授权库永不检索，授权记录缺席/损坏按空集合处理；检索失败降级为不注入。关闭时行为与今天完全一致。
  * 工具预算自适应（A8，模型可见行为变化）：主对话基础预算仍为 8 次；新增 `request_tool_extension`，模型在理由充分时每轮最多申请一次，本轮预算 +4。固定工具上限兜底文案只作为延期后仍超限的最后兜底。定时任务执行环不提供该工具，预算单位与上限不变。
  * 中档资料摘要用模型（A8，可配置、默认关闭）：`configs/knowledge.yaml` 新增 `knowledge.summary_model`（默认 `false`）。开启后，中档资料上传仍按规则摘要立即返回，随后由 `compress` 角色（缺席按既有回退链）后台生成摘要替换待注入态；失败/超时/空结果自动保留规则摘要，不阻塞上传、不改入库数据。
* 是否不兼容：否。全部为增量键/增量帧/增补认证通道；旧客户端不传 `X-Client-*` 头、不解析新帧时行为不变；旧客户端继续使用 `GET /history/{sid}` / `before_ts` / `oldest_ts`、`GET /memory/status`、`/memory/embedding/*` 也照常工作。知识资料列表不再包含日记条目、日记库在资料面改为 403 属修正（此前会产生“删了又回来”的错误数据），日记原文与索引不受影响。注意：新客户端 + 旧服务端时 `session_id` / `before` 会被旧服务端忽略、`/recall/status` 与 `/knowledge/embeddings/*` 会 404（记忆页降级为“状态不可用”、向量空间卡报不可用），跨大版本升级请先升级服务端再升级客户端。定时任务执行体的模型可见工具新增两个只读知识工具（见上），接口形状不变；A8 主对话新增直调工具与预算延期只改变模型可调用的工具范围，不改变任何 HTTP 接口或事件形状。
* 用户操作：无需操作。如需声明客户端最低版本，在 `.env` 中设置 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 后重启后端。

## 0.10.0

* 变更内容：首次发布。后端采用 PostgreSQL/pgvector 存储与本地分类资产目录，提供 HTTP/WebSocket 接口、对话原文回忆、知识库、日记与灵魂演化等能力；提供只读版本查询接口 `GET /version`。
* 是否不兼容：否（首个版本）。
* 用户操作：按[快速开始](../getting-started.md)初始化 `.env` 与模型配置后启动即可。
