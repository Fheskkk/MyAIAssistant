# 服务器后端发布说明

## 未发布（0.10.0 之后）

* 变更内容（部署暴露面收口，只保留 API）：
  * 默认不托管网页：`ASSISTANT_WEB_STATIC_DIR` 未设置时静态目录为空（此前缺省自动挂载 `<仓库>/frontend/dist`）；需要后端同源分发已构建前端目录时必须显式配置。未挂载时不再有任何 SPA 回退，未知路径统一回 404 JSON。
  * 接口文档面默认关闭：`/docs`、`/redoc`、`/openapi.json` 三条路由出厂不注册（新增开发开关 `ASSISTANT_WEB_DOCS=1` 才追加；打开后仍要求 Bearer token，不再享受静态面免鉴权）。`docs_url`/`redoc_url`/`openapi_url` 均为 `None` 时 FastAPI 不会生成对应路由。
  * 新增 `GET /healthz`：只回 `{"status":"ok"}`，不查 PostgreSQL、不调模型、不读配置、不要求 token，但仅回环客户端可达（非回环一律 404，不宣告存在）。`compose.yaml` 的 healthcheck 从 `GET /monitor/storage` 换成 `/healthz`，容器健康不再依赖令牌与存储可用性。
  * 自部署反代 `scripts/web_proxy.py` 改为全量透传：删除 `API_PREFIXES` 仅转发清单与「静态优先」分支，任何路径原样转发后端；请求/响应头（含 `Authorization`、`X-Client-Version`、`Content-Disposition`、`Cache-Control`、`Range` 等）除逐跳头外一律保留；客户端自带的 `Forwarded` / `X-Forwarded-*` / `X-Real-IP` 不透传（后端信任本机来源的转发头，透传等于允许伪造「我来自本机」），代理也不臆造；响应体流式转发（无 `Content-Length` 时按 chunked 重新编码）；WebSocket 任意路径按原始字节隧道。代理不再实现 CORS、也不再终止 OPTIONS 预检（交给后端 CORSMiddleware），避免两套白名单漂移；此前漏登记的 `/diary`、`/accounting`、`/version` 由此自动恢复。新增 `ASSISTANT_PROXY_TIMEOUT`（缺省 120s，语义为流式响应下相邻数据块的最大间隔）；上游不可达回 `502 {"error":"bad_gateway"}`（此前是直接断连）。
  * `scripts/delivery.py doctor --frontend` 不再把「`frontend/dist` 未构建」当告警：服务端不托管静态面，产物只与客户端打包有关。
* 契约文档：`docs/design/api-inventory.md`（文档面与 `/healthz` 说明）、`docs/design/observability.md`（前缀清单同步条款作废）。
* 是否不兼容：对**直接依赖「后端会发网页」的部署**是不兼容变更——升级后访问 `http://<后端>/` 会得到 404 JSON；如果此前用浏览器打开后端地址当作临时网页版，需要改用桌面端/安卓端，或显式设置 `ASSISTANT_WEB_STATIC_DIR`。自动化脚本若抓取 `/openapi.json` 需临时设 `ASSISTANT_WEB_DOCS=1`。API 路径、请求/响应字段、鉴权语义与事件流零变化；第一方客户端不受影响。
* 用户操作：常规升级无需操作。若确实需要后端托管前端产物，在 `.env` 写 `ASSISTANT_WEB_STATIC_DIR=/path/to/dist`；若需要接口文档排查，临时写 `ASSISTANT_WEB_DOCS=1` 并在排查后移除。容器部署执行 `docker compose up -d --build` 后健康检查会自动改用 `/healthz`。
* 变更内容（重排改为标准 Rerank 协议，**不兼容**）：检索重排不再用聊天模型打分，改为专用重排模型 + 标准 Rerank 协议。
  * 新增 `src/llm/rerank.py`（`RerankClient`）：`POST {base_url}{path}`，请求体 `{model, query, documents[], top_n}`；路径按协议缺省（`cohere` → `/v1/rerank`，`tei` → `/rerank`）可经 `retrieval.rerank_path` 覆盖；鉴权 `bearer`（缺省）/ 自定义头（`rerank_auth: header` + `rerank_auth_header`）/ `none`。回包解析 `{"results":[{"index","relevance_score"}]}` 并兼容 TEI 裸数组 `[{"index","score"}]`；`index` 为上游 **0-based**，归一后映射到内部候选（避免整体错位一位），按分数降序、上游未返回的候选按融合序垫后。
  * `role=rerank` 只接受模型库里分类为「重排」的模型；未绑定 / 协议未配置 / 分类不符 = **不做重排**（`GET /config/rerank` 的 `state=unconfigured` 并给出 `reason`），**不再回退 task_runner/chat**，也不再发 `/chat/completions`（`make_client(config, "rerank")` 直接拒绝）。`ROLE_FALLBACKS["rerank"]` 由 `task_runner` 改为 `None`。
  * `configs/memory.yaml retrieval:` 新增 `rerank_protocol`（`""` 未配置 / `cohere` / `tei`）、`rerank_path`、`rerank_auth`、`rerank_auth_header`；保留 `rerank` 开关（用户可关闭 → `state=off`）、`rerank_candidates`（同时是请求体 `top_n` 的来源）、`rerank_oversample`、`rerank_timeout`。全部新键缺省 = 未配置（向后兼容，不会偷偷启用聊天模型）。
  * `configs/provider_registry.yaml` 追加两条重排协议条目（`rerank_cohere_family`：`rerank-*` / `jina-reranker-*` / `bge-reranker-*` / `gte-rerank*`；`rerank_tei_family`），协议值域追加 `rerank_cohere` / `rerank_tei`，并把 `rerank` 从 `tiers.chat` 拆到新的 `tiers.rerank`；重排条目的 `base_url_shape` 必须为 `null`（不参与端点对表，避免把聊天请求误判为协议未覆盖）。`channel_capabilities` 未改键集。
  * 错误与状态外显：非 2xx、鉴权失败、回包不合协议（`invalid_upstream_response` / `rerank_empty_result` / `rerank_index_invalid` / `rerank_score_invalid`）、超时（`rerank_timeout`）都进 `GET /config/rerank`（`state` / `reason` / `error` / `retry_at` / `cooldown_seconds` / `available`）与 `GET /config/capabilities` 的 `retrieval` 段；失败后进入 60 秒短冷却（到点自动重试，`PUT /config/roles/rerank` 或 provider 热载后立即清冷却），**不再**按 `model_not_found` 等到次日零点，用户不会「无感」锁死。
  * 设置接口：`PUT /config/roles/rerank` 拒绝分类不是「重排」的模型（400，报文点名当前分类并说明怎么改）；`GET /config/roles` 增加加法字段 `availability`（`{rerank: {state, model, protocol, reason, error, retry_at}}`）。
  * `configs/models.yaml`：`roles.rerank` 缺省缺席（不回退），注释改为「必须是重排类模型」；`budgets.roles.rerank` 移除（重排不走 chat/completions，没有 `max_tokens`；超时归 `retrieval.rerank_timeout`，旧文件里残留该键不读不报错）。
  * 契约文档：`docs/design/knowledge-libraries-architecture.md` 新增「重排契约（标准 Rerank 协议）」小节；`docs/configuration.md` 补重排配置说明。
* 是否不兼容：**是（配置语义）**。此前把 `roles.rerank` 绑成聊天模型、依赖回退 `task_runner`/`chat` 的环境，升级后**不会**再有任何 LLM 打分精排：检索直接走融合序，`GET /config/rerank` 显示 `state=unconfigured`、`reason=wrong_category`（或 `unbound` / `protocol_unconfigured`）。HTTP 路径、方法、既有响应键（`enabled` / `model` / `state`）不变，只增键；`/config/roles` 也只增 `availability`。`knowledge.yaml` / 逐库 `retrieval.rerank` 开关语义不变。
* 用户操作：① 在「设置 → 模型设置 → 模型库」把要用的重排模型分类改为「重排」（拉取清单里含 `rerank/reranker` 的名字会自动预填该分类）；② 在「用途配置 → 重排」绑定该模型；③ 若渠道是自建 TEI 或非标准路径，在 `configs/memory.yaml` 写 `retrieval.rerank_protocol: tei`（或 `rerank_path` / `rerank_auth`），然后 `python -m src.common.config_lifecycle check`；④ 打开 `GET /config/rerank` 确认 `state=enabled`、`protocol` 符合预期。不想用重排的用户把 `retrieval.rerank` 设为 `false`（或设置页关掉开关）即可，状态显示 `off`。
* 变更内容（向量空间构建，迁移 `016_embedding_space_pause.sql`）：embedding 单批请求改为**有限重试**——每批最多 3 次尝试（1 次首发 + 2 次重试），超时/网络/限流/5xx 短退避（0.25s 起、封顶 2s），用尽即失败，不再有任何无界重试；回包校验失败（条数/维度/空向量）一次都不重试。参考 OpenAI SDK 默认 2 次重试、LangChain `max_retries=2`。
* 变更内容（向量空间构建）：渠道级失败（超时/鉴权/限流/5xx/额度/模型不存在）用尽重试后，构建作业落 `failed` 且 `error` 写成分类原因（如 `upstream_timeout（上游超时）`），新增 `error_code` 列存分类码；同时把该空间+模型写入新表 `vector_space_pauses`（**持久化，重启不丢**）标记为「已暂停」，之后 `POST /knowledge/embeddings/spaces`、`.../jobs/{job_id}/retry`、`.../spaces/{space_id}/switch` 一律 400 `embedding_paused`，构建线程每批前复查、立即停手；启动补嵌、上传钩子、逐库重建经检索器暂停闸跳过——暂停期间**不会在后台继续请求上游**。
* 变更内容（新增端点）：`POST /knowledge/embeddings/spaces/{space_id}/probe`（旧路径 `POST /memory/embedding/spaces/{space_id}/probe` 为 deprecated 别名）——手动「检测」：对模型发一条最小 embedding 请求，成功解除暂停（响应 `resumed=true`）、失败保持暂停并更新原因与 `last_probe_at`/`last_probe_ok`。检测失败是结果（200 + `ok=false` + `reason`），不是服务端故障。
* 变更内容（构建并发语义）：同一空间同一时刻只有一个构建作业。同参数重复点击「开始构建」= 幂等返回既有作业（不再 400 `job_running`）；批大小等参数变了 = 旧作业落新状态 `canceled`（`error_code=canceled_by_new_build`），新作业用新批大小从已完成进度继续（按 chunk 差集，已入库片段不重复嵌入）。被取代的旧线程只跑完当前这一批（HTTP 请求不可中断），不再发下一批、也不再改写空间状态。
* 变更内容（默认值）：embedding 批大小出厂默认 **64 → 1**（`src/llm/embedding.py`、`src/retrieval/config.py`、`configs/memory.yaml`、`src/recall/indexer.py`、`src/knowledge/retrieve_pg.py` 兜底、迁移 016 的列默认值）。空间身份不含批大小，已有空间与向量不受影响。
* 契约文档：`docs/design/knowledge-libraries-architecture.md` §1.5 记录三个构建字段含义、暂停/检测/并发语义与新错误码；`docs/design/api-inventory.md` 增加 probe 路由。界面文案与「检测」按钮由前端另排，本次服务端能力已可用。
* 是否不兼容：**是（对客户端可感知，但不需要数据迁移）**。① 默认批大小 64 → 1：构建请求数变多、单次等待变短，结果不变；② 构建并发从「一律 400 `job_running`」改为「同参数幂等 / 改参数取代」，依赖旧错误码做分支的客户端需要改读返回的作业状态；③ `vector_space_jobs.status` 新增 `canceled`，作业响应新增 `error_code`、`pause` 键，空间清单每项新增 `pause` 键（均为增量键，旧客户端可忽略）；④ 新增 400 `embedding_paused`。升级时自动执行 016 迁移（只加一列、放宽一条 CHECK、把列默认值改 1、建一张暂停表），既有作业/空间/向量数据不变，暂停表初始为空。
* 用户操作：无需操作。若确实想沿用旧吞吐，可在 `configs/memory.local.yaml` 写 `retrieval.embedding_batch_size: 64`（需自行承担大包卡死时单次等待更久）；被暂停的向量空间在设置页点「检测」通过后即可继续构建。

* 变更内容（UI3）：`GET /knowledge/files` 与 `GET /knowledge/libraries/{id}/files` 的 `Document` 增量返回 `updated_at`（最近一次入库版本的时间；没有版本行时回退 `created_at`，都没有 = `null`）。只增键，既有键字面值不变；不新增端点、不改表结构、零迁移。桌面记忆页的「更新时间」列据此显示，连旧服务端时降级为「—」。
* 契约文档：`docs/design/knowledge-api.md` §2.1 记录该增量键与语义。
* 是否不兼容：否。
* 用户操作：无需操作。

* 变更内容（修复）：`src/knowledge/__init__.py` 补导出 `load_library_plans`（实现仍在 `src/knowledge/config.py`，包面只转出、保持单一来源）。此前 `src/main.py` 用包面引用 `knowledge_unit.load_library_plans`，启动时知识库实体面装配抛 AttributeError，A9a 端点整体按 503 缺席——表现是电脑端图库/知识库页面打不开、安卓图库页 unavailable。补导出后 `GET /knowledge/libraries/gallery/items` 等实体面端点恢复正常；没有用 try/except 吞掉装配错误。
* 是否不兼容：否。只加一个包级导出。
* 用户操作：无需操作；升级后图库/知识库页面直接恢复。

* 变更内容（UI2）：新增 `GET /history/search?q=&limit=&session_id=` —— 全局历史关键词查找。数据源与 `GET /history` 同一条内存时间线（`_global_timeline_messages()`），**不新增数据库表、不新增索引、零写入**；大小写不敏感的内容子串匹配，覆盖全部历史。响应 `{items, total}`，每条命中带 `event_id`（跳转锚点）、`ts`、`session_id`、`role`、`excerpt`（命中处前 40 / 后 120 字符窗口）与前后各至多 2 条 `message_view`（`before` 更旧、`after` 更新，均按时间升序）。`q` 缺席/仅空白/超 200 字符 → 400；`limit` 非数字 → 400、缺省 20、上限 50 钳制；`session_id` 空串 → 400；无命中 → 200 + 空 `items`。
* 变更内容（UI2）：`GET /history` 增加三个纯增量字段——请求参数 `anchor`（以该 `event_id` 为页最新端返回 `limit` 条，供「搜索 → 跳到对应消息」定位；锚点不在作用域内 → 404）、响应 `total`（作用域内 message 总数，供侧栏「总消息数」）、响应 `has_newer`（本页之上是否还有更新消息）。`messages` 条目字段集与既有语义不变，旧客户端忽略即可。
* 契约文档：`docs/design/conversation-history.md` 第 6 节由「预留」改为已实现契约（请求/响应/错误码/客户端约定），第 2.5 节记录 `anchor`/`total`/`has_newer`。
* 是否不兼容：否。新增端点与增量字段；不新增事件类型、不写库、不改既有字段含义。旧客户端不受影响；新客户端连旧服务端时搜索入口会收到 404 并提示「服务端不支持」，历史与聊天照常。
* 用户操作：无需操作。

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
  * 知识库实体化（A9a，迁移 `015_knowledge_libraries.sql`，契约见 `docs/design/knowledge-gallery.md`）：新增 `knowledge_libraries`（库元信息唯一权威）、`knowledge_index_jobs`（逐库索引作业）、`knowledge_gallery_items` / `_albums` / `_tags` / `_item_tags`（图库条目侧表、相册、标签），并给 `knowledge_documents` 加 `modality`（默认 `text`）。内置库 `default` / `diary` / `gallery` 种子化；既有文档里出现过的 `library_id` 自动回填库行（名称暂取库标识，可改名）。只增不改：既有列语义、既有索引与既有端点行为不动；`storage/joint_backup.py` 的备份表清单同步覆盖五张新表。
  * 库 CRUD 与逐库索引（接口新增）：`POST/GET/PATCH/DELETE /knowledge/libraries[/{id}]`、`POST /knowledge/libraries/{id}/restore`、`GET .../index`、`POST .../index/rebuild`、`GET .../index/jobs/{job_id}`。内置库不可删除（403 `library_builtin_protected`），类型不可改；`diary` 只读；改类型要求库内为空（409 `library_type_change_requires_rebuild`）；`expected_revision` 乐观锁冲突返回 409 带 `current_revision`。删库先**软删除**（`status='archived'`，文档、切片、向量与原件全部保留，可恢复；不物理删原件），恢复不自动打开 AI 访问。契约与待确认点见 `docs/design/knowledge-gallery.md` §4.1/§8。
  * 按库文件与图库条目（接口新增）：`GET/POST /knowledge/libraries/{id}/files`、`GET/DELETE .../files/{doc_id}`（分页游标 `limit/cursor`、`status`/`q` 过滤，仅作用于该库）；`GET/POST .../items`、`POST .../images`、`GET/PATCH/DELETE .../items/{doc_id}`、`POST .../items/batch`、`GET .../items/{doc_id}/thumbnail`、`GET .../search`、`GET .../storage`、相册与标签 CRUD、`GET .../trash`、`POST .../trash/{doc_id}/restore`、`DELETE .../trash`。图片入库复用既有资产目录与「画面描述 + 文本索引」链路：原件只存 `asset_id` 引用（不复制字节），条目额外保留宽高、备注、相册、标签与来源；一张图只属于一个相册（删相册只把图放回「未整理」），标签多对多。删除照片进「最近删除」保留 30 天，可恢复；到期（`GET .../trash` 惰性清理）或清空才真删文档/切片/向量，原件按引用计数移交资产 trash。图库文本检索覆盖备注、标签、画面描述与标题/文件名，不做以图搜图。
  * 图库 AI 访问默认关闭：内置 `gallery` 进入授权目录（`GET /knowledge/access` 多一行，`PUT /knowledge/access/gallery` 可开），但首次初始化也不授权，用户显式打开前模型检索不到图库。上传/管理不受 `ai_access` 限制。
  * 逐库索引状态与重建：`GET .../index` 一次聚合给出 `state ∈ empty|ready|partial|indexing|error`、documents/chunks/vectors/missing_vectors 与最近作业；`POST .../index/rebuild` 支持 `missing`（补嵌）与 `full`（先清该库向量再重嵌），**只作用于该库**，其他库向量计数不变（有集成用例守护）。
  * 音视频上传硬拦截（新增错误码，行为变化）：新库端点与旧 `/files`、`/knowledge/files` 在解析前判定音视频，统一返回 415 `unsupported_media` 与文案「暂不支持音视频，请先转成文字或图片」。此前 `.mp4`/`.mp3` 之类会被解析器降级成乱码文本静默入库（错误数据），现在零入库。
  * 图库拒收文本、文本库拒收图片：`POST /knowledge/libraries/gallery/files` → 400 `library_type_mismatch`；`POST /knowledge/files?library_id=gallery` → 400 `library_type_mismatch`。图库条目也不出现在 `GET /knowledge/files` 普通资料列表（服务端查询层过滤，与日记同一规则）。
  * `GET /knowledge/libraries` 响应只增键：新增 `name`/`description`/`type`/`type_label`/`builtin`/`source_kind`/`status`/`created_at`/`updated_at`/`revision`/`embedding`（恒「跟随全局」，`inherited: true`），原有 `retrieval`/`generation`/`ai_access`/`default_library_id`/`count` 逐字不变；新增 `?include=index`（默认不附带索引聚合，避免每次列表做逐库统计）与 `?include_archived=1`。
  * 本阶段未做（明确留到 A9b）：库 CRUD 的事件落账（`knowledge_library_created` 等 6 行）需要装配根的异步 writer 与哈希链，本轮不改 `event_registry.yaml`，避免留下没有生产者的死契约；缩略图只给预览地址（302 → `/assets/{ast_id}`），不做服务端切图（依赖清单里没有图像库）。
* 是否不兼容：否。A9a 的库/图库端点全部是新增；`GET /knowledge/libraries` 只增键；`GET /knowledge/access` 目录多出内置 `gallery`（`ai_access=false`）属增量，旧客户端不识别也不会误开。新增的 415 `unsupported_media`（音视频）与 400 `library_type_mismatch`（图库拒收文本 / 资料库拒收图片）只作用于此前会产生错误数据或乱码的请求，属修正。旧客户端不传 `X-Client-*` 头、不解析新帧时行为不变；旧客户端继续使用 `GET /history/{sid}` / `before_ts` / `oldest_ts`、`GET /memory/status`、`/memory/embedding/*` 也照常工作。知识资料列表不再包含日记条目、日记库在资料面改为 403 属修正（此前会产生“删了又回来”的错误数据），日记原文与索引不受影响。注意：新客户端 + 旧服务端时 `session_id` / `before` 会被旧服务端忽略、`/recall/status` 与 `/knowledge/embeddings/*` 会 404（记忆页降级为“状态不可用”、向量空间卡报不可用），跨大版本升级请先升级服务端再升级客户端。定时任务执行体的模型可见工具新增两个只读知识工具（见上），接口形状不变；A8 主对话新增直调工具与预算延期只改变模型可调用的工具范围，不改变任何 HTTP 接口或事件形状。
* 用户操作：升级后重启后端即可，迁移 015 自动执行（只增表/列，旧数据无损）。图库 AI 访问默认关闭：需要 AI 检索图库时在「记忆 → 知识库」显式开启，或调用 `PUT /knowledge/access/gallery`。库删除为软删除（可恢复），恢复后 AI 访问仍保持关闭，需要时再次开启。如需声明客户端最低版本，在 `.env` 中设置 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 后重启后端。

* 变更内容：CORS 预检补齐 `PATCH`（`allow_methods` 增加 `PATCH`，其余动词、来源白名单与自定义头不变）。A9a 的库/图库条目编辑与相册/标签改名走 `PATCH`，此前桌面端与安卓端的保存会在浏览器/WebView 预检阶段被拦下；新增 `tests/unit/test_web_cors_preflight.py` 锁定客户端实际使用的动词（含 `PATCH`）与 `X-Client-*` 头，来源白名单之外的预检仍被拒。
* 是否不兼容：否。只放宽预检允许动词，未新增/修改端点，未放宽来源白名单与鉴权。
* 用户操作：无需操作。更新服务端后，桌面「图库条目编辑」与安卓「保存备注/相册/标签」直接恢复。

## 0.10.0

* 变更内容：首次发布。后端采用 PostgreSQL/pgvector 存储与本地分类资产目录，提供 HTTP/WebSocket 接口、对话原文回忆、知识库、日记与灵魂演化等能力；提供只读版本查询接口 `GET /version`。
* 是否不兼容：否（首个版本）。
* 用户操作：按[快速开始](../getting-started.md)初始化 `.env` 与模型配置后启动即可。
