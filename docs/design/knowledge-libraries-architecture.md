# 用户知识库：现状盘点与目标架构设计

> 范围：MyAIAssistant 的「用户知识库」域（知识资料、日记、图库、检索与授权）。
> 性质：只读盘点 + 设计文档，不含代码改动、不提交、不推送。
> 结论依据：全部来自仓库现有实现（文末附证据索引），未读过的实现不臆测。

---

## 0. 结论摘要

1. **知识库现在不是一个「实体」，而是四处拼出来的投影**：配置里的 `knowledge.libraries`、摄取目录白名单、PG 里 `knowledge_documents.library_id` 的取值、以及两个魔法常量 `default` / `diary`，在 `LibraryCatalog` 里做并集。没有库表、没有库 CRUD、没有库级索引状态。
2. **同一批表有两条互不相同的写入管线**：`POST /files`（聊天资料，`KnowledgeBase` → `PgKnowledgeCollections`）与 `POST /knowledge/files`（设置页资料，`PGKnowledgeStore`）。两者的 doc_id 体系、去重语义、embedding 触发时机都不同，但落到同一组表。
3. **日记已经是「内置知识库」的雏形，但边界不干净**：原文在 `data/diary/*.md`，PG 里以 `library_id='diary'` 写入 `knowledge_documents`，且 `mode` 走默认值 `document`，导致它会出现在「知识资料」列表里并可被该端点删除。
4. **图片只有两条「对话/资料」路径，没有「图库」**：`POST /images` 是对话入站（进 events），`POST /files` 的图片支路是 caption 后当文本资料入库；`POST /knowledge/files` 明确拒绝图片（`unsupported`）。
5. **库级 AI 访问授权已经是独立、可用的契约面**（`state/library_access.json` + revision + 409/404/503），但它与「库目录」强耦合，库目录来源一多，语义就开始互相牵扯（见 C6）。
6. 目标设计的最小改动路径是：**新增库表与库服务，把现有四种来源「登记」进去，旧端点全部保留**；embedding 先沿用「全局 active 空间 + 库级可选覆盖」，图库作为独立内置库，音视频在**新接口**上硬拦截。

---

## 1. 现状盘点

### 1.1 模块地图

| 模块 | 职责（读代码得到的边界） | 关键文件 | 写到哪里 |
|---|---|---|---|
| `src/knowledge` | 知识域语义：collection 命名、三档路由、切块/摘要、库登记表、AI 访问授权、PG 混合检索 | [base.py](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L1-L35)、[config.py](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/config.py#L1-L14)、[libraries.py](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/libraries.py#L1-L31)、[access.py](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L1-L24)、[retrieve_pg.py](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/retrieve_pg.py#L1-L10) | `knowledge_documents` / `_versions` / `_chunks` / `_chunk_vectors`；`state/library_access.json`；派生 JSON |
| `src/diary` | 日记原文读写、日历、导入、阅读状态、PG 索引 | [service.py](file:///workspace/MyAIAssistant-f3giek6p/src/diary/service.py#L1-L10)、[index.py](file:///workspace/MyAIAssistant-f3giek6p/src/diary/index.py#L1-L12)、[index_worker.py](file:///workspace/MyAIAssistant-f3giek6p/src/diary/index_worker.py) | `data/diary/*.md`、`state/diary_versions`、**直写** `knowledge_documents/_chunks/_chunk_vectors` |
| `src/storage` | 资产原件、PG 事件库、PG 知识文档面、向量空间、治理原子写 | [assets.py](file:///workspace/MyAIAssistant-f3giek6p/src/storage/assets.py#L1-L9)、[pg_knowledge.py](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L1-L13)、[pg_vector_store.py](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_vector_store.py#L1-L11)、[pg_embedding_spaces.py](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_embedding_spaces.py) | `data/assets/**`、`vector_spaces`、`vector_space_jobs`、`retrieval_settings` |
| `src/recall` | **对话原文**记忆检索（与知识库完全分表） | [__init__.py](file:///workspace/MyAIAssistant-f3giek6p/src/recall/__init__.py#L1-L17) | `conversation_chunks/_chunk_vectors/_index_state` |
| `src/kernel` | 当轮选库、授权门禁、知识注入与引用、逐库生成角色 | [context.py](file:///workspace/MyAIAssistant-f3giek6p/src/kernel/context.py#L195-L240)、[kernel.py](file:///workspace/MyAIAssistant-f3giek6p/src/kernel/kernel.py#L538-L544) | 只读检索结果；`message` 事件带 `library_id` |
| `src/tools` | `knowledge_libraries` / `knowledge_search` / `knowledge_read` / `read_file` / `list_files` | [builtin.py](file:///workspace/MyAIAssistant-f3giek6p/src/tools/builtin.py#L794-L840)、[registry.py](file:///workspace/MyAIAssistant-f3giek6p/src/tools/registry.py#L261-L316) | 不写库；目录与检索都只列/只搜 `ai_access=true` 的库；`LibraryReadGate` 控路径 |
| `src/adapters/web` | 上传协议面、HTTP 端点、CORS/鉴权 | [__init__.py](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2059-L2116)、[_knowledge_access_admin.py](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_knowledge_access_admin.py#L19-L82)、[_quality_admin.py](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_quality_admin.py#L54-L114) | 不直接落库（经注入的 kb / store） |
| `src/main` | 装配根：唯一检索器、唯一库登记表、授权对象、摄取调度 | [main.py](file:///workspace/MyAIAssistant-f3giek6p/src/main.py#L431-L505)、[main.py](file:///workspace/MyAIAssistant-f3giek6p/src/main.py#L513-L596)、[main.py](file:///workspace/MyAIAssistant-f3giek6p/src/main.py#L2529-L2595) | 无自有存储 |

**AI 记忆与用户知识库的现状分离度**：`recall` 有独立表、独立向量空间域（`vector_spaces.domain='conversation'`），与知识域无共享表、无共享来源元数据（[014_conversation_recall.sql](file:///workspace/MyAIAssistant-f3giek6p/migrations/014_conversation_recall.sql#L1-L20)）。这条边界是干净的，目标设计不需要动它。

### 1.2 四条入口、五条路径

| 入口 | HTTP | 服务端落点 | 是否进知识库 | 检索可见性 |
|---|---|---|---|---|
| 日记 | `PUT /diary/{day}`、`POST /diary/import` | `data/diary/YYYY-MM-DD.md` → `DiaryIndexer` | 是（`library_id='diary'`） | 向量 + **BM25**（因为 `scope='permanent'`） |
| 聊天图片 | `POST /images` | `AssetStore` + `message` 事件（`assets=[ast_…]`） | **否** | 不进知识检索；靠对话上下文/`look_image` |
| 聊天语音 | `POST /audio` | `AssetStore` + ASR → `message` 事件 | **否** | 同上 |
| 聊天中的资料 | `POST /files` | `KnowledgeBase.ingest`（三档）→ `PgKnowledgeCollections` | 是（`library_id` 缺省 `default`） | 小档仅内存 pending；中/大档进 PG |
| 设置页资料 | `POST /knowledge/files` | `PGKnowledgeStore.ingest`（txt/md/pdf） | 是（可指定 `library_id`） | PG + 需等 reindex 才有向量 |
| 目录摄取 | 夜间 03:33 / 手动 | `Ingestor` → `ingested` 事件 → `IngestIndexer` | 是（目录库） | 进 PG，索引投影 |
| 图片资料（聊天资料里的图片） | `POST /files` + 图片魔数 | caption → 当文本入库（`ingest_source=kb_image`） | 是 | 同资料 |

关键事实（逐条有据）：

- 聊天资料的三档路由按 `doc.text` 字符数：`<4000` 只进内存 pending（**不落库、`kb_id=None`**）；`4000–20000` 进 scope collection；`>20000` 再加一个 `knowledge_file_{kb_id}` 专属域并注册 `file_search`（[base.py:191-241](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L191-L241)、[configs/knowledge.yaml:14-39](file:///workspace/MyAIAssistant-f3giek6p/configs/knowledge.yaml#L14-L39)）。
- 设置页资料只接受 `txt/md/markdown/pdf`，同库同 `sha256` 去重（[pg_knowledge.py:37](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L37)、[pg_knowledge.py:115-L259](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L115-L259)）。
- 目录摄取支持 `md/txt` + `mp3/m4a/wav`（ASR 提取器），并把时间轴写进 chunk 的 `location`（[ingest.py:91-96](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/ingest.py#L91-L96)、[index.py:1-50](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/index.py#L1-L50)）。
- 聊天图片走 vision 转写后作为 `message` 落账，与知识库无关（[web/__init__.py:2734-2812](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2734-L2812)）。

### 1.3 数据表

| 表 | 关键列 | 语义 | 迁移 |
|---|---|---|---|
| `knowledge_documents` | `doc_id` PK、`library_id`（默认 `default`）、`scope`（`permanent`/`session`）、`session_id`、`mode`（`document`/`indexed`/`file_search`/`ingested`）、`sha256`、`asset_id`、`status`（`ready`/`failed`） | 文档身份唯一权威 | [004](file:///workspace/MyAIAssistant-f3giek6p/migrations/004_knowledge.sql#L1-L28) |
| `knowledge_document_versions` | `(doc_id, version)`、`text`、`chunk_count` | 提取文本版本 | 004:30-37 |
| `knowledge_chunks` | `(doc_id, version, seq)`、`text`、`metadata` JSONB、`chunk_id` | 确定性切片 | 004:39-55 |
| `vector_spaces` | `space_id` PK、`provider/model/dimensions/metric/normalization/preprocess_version`、`status`、`domain` | embedding 身份空间 | [005](file:///workspace/MyAIAssistant-f3giek6p/migrations/005_pgvector.sql#L1-L18) |
| `knowledge_chunk_vectors` | `(space_id, chunk_key)` PK、`doc_id/version/seq`、`embedding` | 向量（**无外键**，删除需显式清） | 005:20-34 |
| `vector_space_jobs` | `job_id`、`space_id`、`status`、`processed/total` | 全局向量构建作业 | [006](file:///workspace/MyAIAssistant-f3giek6p/migrations/006_embedding_jobs.sql#L1-L15) |
| `retrieval_settings` | `key`、`value` | 精排开关等 | 006:17-20 |
| `conversation_*` | — | 对话原文，**不属于知识库** | 014 |

**没有**的表：库（library）本身、库设置、库索引状态、库成员/权限、库事件。

### 1.4 事件

| 事件 | 生产者 | 作用 | 证据 |
|---|---|---|---|
| `ingested` / `updated` / `deleted` / `ingest_failed` | `knowledge.ingest` | 目录摄取账本（带整篇文本） | [event_registry.yaml:264-310](file:///workspace/MyAIAssistant-f3giek6p/configs/event_registry.yaml#L264-L310) |
| `library_renamed` / `library_retired` / `file_reassigned` / `library_policy_applied` | `knowledge`（`LibraryReconciler`） | 目录库的改名/退役/换库/策略变更 | event_registry.yaml:312-336、[libraries.py:507-692](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/libraries.py#L507-L692) |

**缺口**：`POST /files`、`POST /knowledge/files`、日记保存、图片资料入库**都不产事件**。所以「谁在什么时候往哪个库放了什么」在 T0 里查不到，只有目录摄取可回放。

### 1.5 接口清单（现状）

统一约定：错误体 `{"error": "<字符串>"}`；成功体为裸对象（无 envelope）。

#### 知识库与资料

| 方法 路径 | 请求 | 响应 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries` | — | `{default_library_id, libraries:[{library_id,name,retrieval{9键},generation{3键},ai_access}], count}` | 503 配置读取失败 |
| `GET /knowledge/files` | — | `{documents:[{doc_id,filename,library_id,ext,size,sha256,asset_id,status,error,created_at,version,chunk_count}], count}` | 503 |
| `POST /knowledge/files` | multipart `file`、`library_id?` | `{status:"ready",duplicate,doc_id,filename,chunk_count,sha256,asset_id,library_id}` | 400 缺 file / `invalid_library`；413 >20MB；415 `unsupported`；422 `empty_text`/`parse_failed`；503 `asset_store_missing`/`storage_failed`/`pg_failed` |
| `GET /knowledge/files/{doc_id}` | — | 文档详情 + `summary`/`preview`/`chunks[]` | 404；503 |
| `DELETE /knowledge/files/{doc_id}` | — | `{deleted,status:"ok"}` | 404；503 |
| `GET /knowledge/access` | — | `{state,revision,libraries:[{library_id,name,ai_access}]}` | —（不可读时 `state:"unavailable"`） |
| `PUT /knowledge/access/{library_id}` | `{ai_access, expected_revision?}` | 同 GET | 400 `invalid_content`；404 `unknown_library`；409 `library_access_revision_conflict`；503 `library_access_unavailable` |

证据：[web/__init__.py:2214-2358](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2214-L2358)、[_knowledge_access_admin.py:29-82](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_knowledge_access_admin.py#L29-L82)。

#### 聊天资料（`/files`）

| 方法 路径 | 请求 | 响应 | 错误码 |
|---|---|---|---|
| `POST /files` | multipart `file`、`scope`（`permanent`/`session:<sid>`/`session`）、`session_id` | `{kb_id, mode}`（图片支路加 `asset_id`） | 400 缺 file / 入库失败；413 >20MB；415 非图片；503 知识面/资产/vision 缺席 |
| `GET /files/{kb_id}` | — | 资料元信息 | **410** 缺席（刻意与 404 区分） |
| `DELETE /files/{kb_id}` | — | `{deleted,status}` | 403 会话临时件；404；503 |
| `POST /files/{kb_id}/promote` | — | `{proposal_id,scene,kb_id,session_id,status:"pending_confirmation"}` | 400 永久件；410 缺席；503 确认流缺席；500 提案失败 |

证据：[web/__init__.py:2059-2211](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2059-L2211)。

#### 日记

| 方法 路径 | 请求 | 响应 | 错误码 |
|---|---|---|---|
| `GET /diary` | — | `{entries:[{date,source_path,version,ai_status}], count}` | 503 |
| `GET /diary/calendar?start&end` | — | `{start,end,entries:[{date,version,ai_status,chars}],count}` | 400（日期非法/顺序） |
| `GET /diary/{day}` | — | `{date,exists,markdown,version,updated_at,ai_status}` | 400 |
| `PUT /diary/{day}` | `{markdown}` | `{date,exists,version,updated_at,ai_status,changed,index:{status,error}}` | 400 缺 markdown |
| `POST /diary/import` | multipart `file`、`date?` | 同上 + `imported_from`（201） | 400 文件名规则/非 UTF-8；413 |

`ai_status ∈ {absent,unread,read,pending_reread,failed}`，来自 `diary_versions` 账本的 soul 消费者（[diary/service.py:110-126](file:///workspace/MyAIAssistant-f3giek6p/src/diary/service.py#L110-L126)）。

#### 图片 / 音频 / 资产

| 方法 路径 | 请求 | 响应 | 错误码 |
|---|---|---|---|
| `POST /images` | multipart `file`、`session_id` | `{session_id,event_id,content,asset_id,transcribed,degraded?}` | 400 白名单外；413 >10MB；415 魔数非图片；503 vision+视觉双缺/资产缺席 |
| `POST /audio` | multipart `file`、`session_id` | `{session_id,event_id,content,asset_id?,transcribed,degraded?}` | 400 白名单外；413 >10MB 或 wav >60s；503 ASR 缺席 |
| `GET /assets/{ast_id}` | — | 字节流 + content-type | 404 |

#### embedding / 向量空间 / 重排

> A7 命名收口：规范路径为 `/knowledge/embeddings/*`；下表旧 `/memory/embedding/*`
> 为 deprecated 兼容面（同一实现、同一错误码，保留一个发布周期），映射见
> `docs/design/observability.md`。

| 方法 路径 | 请求 | 响应 | 错误码 |
|---|---|---|---|
| `GET /knowledge/embeddings/spaces`（旧 `/memory/embedding/spaces`） | — | `{spaces:[…], active, …}`（`EmbeddingSpaceService.list_spaces`）；每个空间带 `pause`（无暂停 = `null`） | 503 |
| `POST /knowledge/embeddings/spaces`（旧 `/memory/embedding/spaces`） | `{model, provider?, dimensions?, batch_size?, metric?, normalization?, preprocess_version?}` | 作业 + 空间（含 `batch_size`/`error_code`/`pause`） | 400 `invalid_model`/`embedder_unavailable`/`dimensions_unavailable`/`invalid_dimensions`/`invalid_batch_size`/`space_archived`/`space_identity_mismatch`/`embedding_paused`；503 |
| `GET /knowledge/embeddings/jobs/{job_id}`（旧 `/memory/embedding/jobs/{job_id}`） | — | 作业状态（含 `error_code`、`pause`） | 404；503 |
| `POST /knowledge/embeddings/spaces/{space_id}/switch`（旧 `/memory/embedding/spaces/{space_id}/switch`） | — | 切换结果 | 404；400（含 `embedding_paused`）；503 |
| `POST /knowledge/embeddings/jobs/{job_id}/retry`（旧 `/memory/embedding/jobs/{job_id}/retry`） | — | 作业 | 404；400（含 `embedding_paused`）；503 |
| `POST /knowledge/embeddings/spaces/{space_id}/probe`（旧 `/memory/embedding/spaces/{space_id}/probe`） | — | `{space_id, ok, dimensions, resumed, pause, reason, space}`；检测失败仍是 200 + `ok=false` | 404；400；503 |
| `GET/PUT /config/rerank` | `{enabled}` | `{enabled, state, model, protocol, reason, error, retry_at, cooldown_seconds, available, source}` | 400；503 |

证据：[_quality_admin.py:54-190](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_quality_admin.py#L54-L190)、[pg_embedding_spaces.py:310-365](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_embedding_spaces.py#L310-L365)。

**重排契约（标准 Rerank 协议，不做 LLM 打分）**

- 客户端：`src/llm/rerank.py` 的 `RerankClient`，`POST {base_url}{path}`，请求体
  `{model, query, documents[], top_n}`，鉴权 `bearer` / 自定义头 / `none` 可配。
  路径缺省按协议：`cohere` → `/v1/rerank`，`tei` → `/rerank`，可经
  `retrieval.rerank_path` 覆盖（兼容 base_url 自带 `/v1` 的渠道）。
- 回包：`{"results":[{"index","relevance_score"}]}`（cohere 族）或裸数组
  `[{"index","score"}]`（TEI）；`index` 是 **0-based**，映射回内部候选后按分数降序，
  上游未返回的候选按融合序垫后。
- 装配条件（缺一即不做重排，状态 `unconfigured` + `reason`）：`retrieval.rerank`
  开启、`roles.rerank` 绑定、绑定模型在模型库分类为「重排」、协议可解析。**不回退
  task_runner/chat**，也**不存在** `/chat/completions` 打分路径。
- 错误面：非 2xx / 传输失败 / 回包不合协议（`invalid_upstream_response`、
  `rerank_empty_result`、`rerank_index_invalid`、`rerank_score_invalid`）/ 超时
  （`rerank_timeout`）都进 `state`+`error`+`retry_at`，同时经
  `GET /config/capabilities` 的 `retrieval` 段与 `GET /config/roles` 的
  `availability.rerank` 透出；失败后进入 60s 短冷却（`state=cooldown`，到点自动
  重试，改对配置后立即可恢复），不使用「永久错误等到次日零点」的长冷却。
- 用户关闭（`retrieval.rerank: false` 或设置页开关）= `state=off`，零调用。

证据：[rerank.py](file:///workspace/MyAIAssistant-ddlttlhl/src/llm/rerank.py)、
[retrieval/rerank.py](file:///workspace/MyAIAssistant-ddlttlhl/src/retrieval/rerank.py)、
[pg_embedding_spaces.py](file:///workspace/MyAIAssistant-ddlttlhl/src/storage/pg_embedding_spaces.py#L675-L711)、
[_quality_admin.py:54-137](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_quality_admin.py#L54-L137)。

**三个构建输入的含义（前端标签用）**

| 字段 | 界面含义 | 后端作用 | 是否参与空间身份 |
|---|---|---|---|
| `provider` | 渠道（截图里显示为 `zero_embedding` 的下拉） | 在模型配置里解析该模型的 `base_url` 与密钥；不是空间名字，也没有用户可编辑的「空间名称」 | 是 |
| `model` | embedding 模型（如 `bge-large-zh-v1.5`） | 决定向量语义与维度 | 是 |
| `batch_size` | 批大小（截图里没有标签的数字框） | **仅本次作业**每批送几条文本；写入 `vector_space_jobs.batch_size`，不改变空间身份 | 否 |
| `dimensions` | （界面已不提供） | 不传 = 自动探测：客户端已观测过维度就直接用，否则对模型发**一次**真实 embedding 请求取返回长度 | 是 |

`batch_size` 出厂默认 **1**（`EMBEDDING_BATCH_SIZE` / `RetrievalConfig.embedding_batch_size` /
`memory.yaml` / `vector_space_jobs.batch_size` 列默认值同值）。批大小只影响「单次请求条数」，
不影响正确性；调大减少请求数、提高吞吐，但单批失败会一次损失更多片段、卡死时单次等待更长。

**暂停 / 检测 / 并发（构建语义）**

1. 单批请求在客户端内**有限重试**：总尝试次数封顶 3（1 次首发 + 2 次重试），退避 0.25s 起、
   封顶 2s（`llm/embedding.py`）。参考 OpenAI SDK 默认 2 次重试、LangChain `max_retries=2`。
2. 用尽仍失败且失败属于渠道级（超时 `upstream_timeout`、鉴权 `authentication_failed`、
   限流 `rate_limited`、5xx `upstream_unavailable`、额度/模型不存在等，`pause=true`）→
   作业落 `failed`，`error` 形如 `upstream_timeout（上游超时）`，`error_code` 给分类码；
   同时把该空间+模型写入 `vector_space_pauses`（**持久化，重启不丢**）。
3. 暂停期间 `start_build` / `retry` / `switch` 一律 400 `embedding_paused`，构建线程在每批
   开始前复查、立即停手；启动补嵌、上传钩子与逐库重建经检索器的暂停闸（`embedding_pause_gate`）跳过，
   **不会在后台偷偷继续打上游**。
4. 恢复只能手动：`POST .../spaces/{space_id}/probe` 对模型发一条最小 embedding 请求。
   成功 → 删除暂停行（`resumed=true`）并允许继续构建；失败 → 保持暂停并更新原因与
   `last_probe_at`/`last_probe_ok`。
5. 批大小可在暂停/失败后改：新作业使用新 `batch_size`；同一空间同一时刻只有一个作业在跑
   （进程内启动闸 + 每批复查状态）。同参数重复点击 = 幂等返回既有作业；参数变了 = 旧作业
   落 `canceled`（`error_code=canceled_by_new_build`），新作业按差集继续，**已入库片段不重嵌**。
   被取代的旧线程在飞批次会跑完（HTTP 请求不可中断），但不会再发下一批、也不会改写空间状态。

### 1.6 权限模型

现状是**两套互不替代的闸**，都建立在「库」这个隐式集合上：

```
                 ┌─────────────────────────────┐
用户（单一 token）│ HTTP 前门：ASSISTANT_API_TOKEN │
                 └──────────────┬──────────────┘
                                │
        ┌───────────────────────┴────────────────────────┐
        ▼                                                ▼
① AI 访问授权（决定「模型能不能读」）          ② 读取闸（决定「工具能不能碰路径」）
state/library_access.json                      LibraryReadGate.snapshot()
  libraries.{id}.ai_access (严格 true)             allowed / blocked 子树
  revision + expected_revision → 409              is_authorised + registry.libraries
  updated_by / updated_at                         diary_dir / ingest_root
        │                                                │
        ├─ kernel/context：选库 → 注入 + 逐库生成方案     ├─ read_file / list_files
        ├─ tools/knowledge_search：只在已授权集合内        └─ 失败即拒绝（失败关闭）
        ├─ tools/knowledge_read：按库校验
        └─ KnowledgeBase.file_search：长期大文件按库过滤
```

- **默认姿态**：新出现的库默认**不授权**（`NEW_LIBRARY_AI_ACCESS=False`，[access.py:46](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L46)）。
- **首次初始化**：`ensure()` 把「当时目录里的所有库」写成已授权（[access.py:248-304](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L248-L304)）——这解释了为什么开箱即用时 `default`/`diary` 是已授权。
- **库目录并集**：配置方案 ∪ 登记表未退役库 ∪ `diary` ∪ PG 里出现过的 `library_id`（[access.py:123-176](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L123-L176)）。任一来源读失败 → 整体 `CatalogUnavailable`，不返回局部目录。
- **没有**：库的属主/成员、按用户隔离、按操作（读/写/删）分权。这与「单用户自部署」一致，不需要引入多用户权限体系。

### 1.7 文件类型与上限（现状）

| 入口 | 允许 | 上限 | 备注 |
|---|---|---|---|
| `/knowledge/files` | `txt/md/markdown/pdf` | 20MB | 其它扩展 → 415 `unsupported` |
| `/files` | 任意扩展；图片走 caption 支路 | 20MB（图片 10MB） | **无扩展名白名单**，mp4 之类会被 `file_parser` 当文本降级解析 |
| `/images` | `png/jpg/jpeg/webp/gif` + 魔数 | 10MB | 扩展名 400、魔数 415 |
| `/audio` | `wav/mp3/m4a` | 10MB，wav ≤60s | |
| `/diary/import` | `YYYY-MM-DD.md`（`.markdown`/`.txt`） | 20MB | UTF-8 |
| 目录摄取 | `md/txt` + `mp3/m4a/wav` | 无 HTTP 上限 | ASR 走 roles.asr |

### 1.8 索引与检索

```
                    ┌──────────────── 两条腿 ────────────────┐
文本权威：knowledge_documents/_versions/_chunks               向量：knowledge_chunk_vectors
        │                                                       │
        ├── BM25 腿（每次查询重建 BM25Index，过滤 library_id）  ├── 向量腿（query 现嵌，space_id 绑定）
        │   PgBM25Recaller                                      │   PgVectorRecaller
        └──────────────┬────────────────────────────────────────┘
                       ▼
              RetrievalPipeline（RRF，rrf_k 可配）
                       ▼
              RerankGate（可选重排：标准 Rerank 协议；关闭/未配置/失败均回退融合序）
                       ▼
              RetrievalResult（chunk + metadata + chain）
```

- 单库查询用该库 `LibraryPlan`；多库方案一致时复用，否则回退全局默认（[retrieve_pg.py:210-223](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/retrieve_pg.py#L210-L223)）。
- 向量空间按 `domain` 隔离：知识 `knowledge`，对话 `conversation`（[pg_vector_store.py:130-152](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_vector_store.py#L130-L152)）。
- **重建粒度只有「全局空间」**：`POST /knowledge/embeddings/spaces`（旧 `/memory/embedding/spaces`）建/重建整个空间；库级只有 `library_policy_applied` 事件触发该库整库重建（[index.py:513-570](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/index.py#L513-L570)）。
- 启动期会跑一次增量 `reindex()`（[main.py:494-498](file:///workspace/MyAIAssistant-f3giek6p/src/main.py#L494-L498)）。

### 1.9 embedding 配置

- `roles.embedding` 是启动必绑角色，缺席 = 启动失败，不回退 chat（[models.yaml:54-58](file:///workspace/MyAIAssistant-f3giek6p/configs/models.yaml#L54-L58)、[llm/embedding.py:1-27](file:///workspace/MyAIAssistant-f3giek6p/src/llm/embedding.py#L1-L27)）。
- 空间身份 = `provider/model/dimensions/metric/normalization/preprocess_version` 的哈希；同 ID 身份不一致 → `VectorSpaceMismatchError`（[pg_vector_store.py:64-95](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_vector_store.py#L64-L95)）。
- **「知识库的 embedding 模型」目前不是一个库级属性**：整域只有一个 active 空间。

### 1.10 现状架构图

```mermaid
flowchart TB
  subgraph Client["客户端"]
    FE["桌面端 Vue 3<br/>MemoryView / ChatView / Settings"]
    MB["安卓端 Vue 3<br/>Settings（无知识库入口）"]
  end

  subgraph Web["adapters/web（FastAPI）"]
    R1["/files · /images · /audio<br/>/assets"]
    R2["/knowledge/files<br/>/knowledge/libraries"]
    R3["/knowledge/access"]
    R4["/diary/*"]
    R5["/knowledge/embeddings/*<br/>/config/rerank"]
  end

  subgraph Domain["知识域"]
    KB["KnowledgeBase<br/>三档路由 / pending / promote / file_search"]
    KREG["LibraryRegistry<br/>目录库 T0 投影"]
    KREC["LibraryReconciler<br/>目录+配置 → 库事件"]
    KACC["LibraryAccess<br/>AI 访问授权"]
    KPLAN["load_library_plans<br/>knowledge.yaml"]
    RT["PgKnowledgeRetriever<br/>BM25 + 向量 + RRF + 精排"]
    ING["Ingestor + IngestIndexer<br/>目录摄取 → 事件 → 索引"]
    DS["DiaryService + DiaryIndexer"]
  end

  subgraph Storage["storage / PG"]
    PGK["PGKnowledgeStore<br/>/knowledge/files 文档面"]
    PGC["PgKnowledgeCollections<br/>KB 的集合面"]
    VS["PgVectorStore + EmbeddingSpaceService"]
    AS["AssetStore<br/>data/assets"]
    EV["PgEventStore（T0）"]
    DB[("PostgreSQL<br/>knowledge_* / vector_* / events")]
  end

  FE --> R1 & R2 & R3 & R4 & R5
  MB -.->|"仅对话/记账"| Web
  R1 --> KB
  R2 --> PGK
  R3 --> KACC
  R4 --> DS
  R5 --> VS
  KB --> PGC
  PGC --> DB
  PGK --> DB
  DS --> DB
  DS --> VS
  ING --> EV
  EV --> DB
  KREC --> EV
  KREG --> KACC
  KPLAN --> KACC
  KACC --> RT
  RT --> DB
  RT --> VS
  ING --> DB
  AS --> DB
```

### 1.11 数据流图（现状，按入口）

```mermaid
flowchart LR
  subgraph Diary["① 日记"]
    D1["data/diary/YYYY-MM-DD.md"] --> D2["DiaryService.save<br/>原文原子写 + 入队"]
    D2 --> D3["DiaryIndexer<br/>整篇重切"]
    D3 --> D4[("knowledge_documents<br/>doc_id=diary_DATE<br/>library_id=diary<br/>mode=document")]
    D3 --> D5[("knowledge_chunk_vectors<br/>active 知识空间")]
    D2 --> D6["diary_versions 账本<br/>soul 消费者状态"]
  end

  subgraph ChatAsset["② 聊天图片/语音"]
    C1["POST /images · /audio"] --> C2["AssetStore.save<br/>ast_ 内容寻址"]
    C1 --> C3["vision/ASR 转写"]
    C3 --> C4["message 事件<br/>assets=[ast_…]"]
    C4 --> C5[("events（T0）")]
  end

  subgraph ChatDoc["③ 聊天资料"]
    E1["POST /files"] --> E2{"text 长度"}
    E2 -->|"<4K"| E3["内存 pending<br/>kb_id=None"]
    E2 -->|"4K–20K"| E4["scope collection"]
    E2 -->|">20K"| E5["scope + file_{kb_id} 两域"]
    E4 --> E6[("knowledge_documents<br/>doc_id=kb_xxx<br/>library_id=default")]
    E5 --> E6
    E6 --> E7["reindex hook → 向量"]
  end

  subgraph SettingDoc["④ 设置页资料"]
    F1["POST /knowledge/files"] --> F2["PGKnowledgeStore.ingest<br/>sha 同库去重"]
    F2 --> F3[("knowledge_documents<br/>doc_id=kdoc_xxx<br/>mode=document")]
    F2 --> F4["AssetStore（原件）"]
    F3 -.启动/空间构建才补嵌.-> F5[("knowledge_chunk_vectors")]
  end

  subgraph DirIngest["⑤ 目录摄取"]
    G1["摄取根扫描"] --> G2["Ingestor<br/>指纹/稳定窗"]
    G2 --> G3["ingested/updated/deleted 事件"]
    G3 --> G4["IngestIndexer 投影"]
    G4 --> G5[("knowledge_documents<br/>doc_id=ing:xxx<br/>mode=ingested")]
    G4 --> F5
  end
```

### 1.12 模块依赖与反向依赖

**合法的依赖方向**（与包 docstring 一致）：`knowledge → common/storage`、`diary → storage`、`kernel/tools → knowledge（只读语义）`、`adapters/web → 各域`。

**反向依赖（现状即有，需要登记）**：

| 编号 | 反向边 | 位置 | 影响 |
|---|---|---|---|
| R1 | `storage → knowledge` | [pg_knowledge.py:32](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L32) `from src.knowledge.chunking import chunk_doc, structured_summary` | storage 是底座层，却依赖上层切块策略；换切块口径要改 storage |
| R2 | `storage → knowledge` | [joint_backup.py:627](file:///workspace/MyAIAssistant-f3giek6p/src/storage/joint_backup.py#L627) `from src.knowledge.retrieve_pg import PgBM25Recaller` | 备份路径硬绑检索实现 |
| R3 | `diary` 直写知识表 | [diary/index.py:135-202](file:///workspace/MyAIAssistant-f3giek6p/src/diary/index.py#L135-L202) | 绕过 knowledge 域的校验与事件，日记与知识库的库语义各自演化 |
| R4 | `knowledge → storage.extension` 全局槽 | [base.py:101](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L101)、[base.py:469-514](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L469-L514) | knowledge 与 tools 形成隐式双向耦合（无 import 边，靠进程级槽位） |
| R5 | `knowledge → retrieval` | [pg_collections.py:40](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/pg_collections.py#L40)、[retrieve_pg.py:20-26](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/retrieve_pg.py#L20-L26) | 同层复用可接受，但要避免 retrieval 反向依赖知识域 |
| R6 | `adapters/web → knowledge.config/access` | [web/__init__.py:2219](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2219)、[_knowledge_access_admin.py:12-16](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_knowledge_access_admin.py#L12-L16) | 路由层承担「库目录/方案」语义，库管理下沉后应收敛 |

---

## 2. 问题清单（重复 / 冲突 / 空缺）

严重度：**S1** 会造成数据错误或用户可见错误；**S2** 阻碍目标能力；**S3** 维护成本。

### 2.1 重复

| 编号 | 重复内容 | 证据 | 影响 | 级别 |
|---|---|---|---|---|
| D1 | 两条上传入库管线（`/files` vs `/knowledge/files`），doc_id 体系不同（`kb_` vs `kdoc_`）、去重不同（无 vs 同库 sha）、补嵌时机不同 | [base.py:169-241](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L169-L241)、[pg_knowledge.py:115-259](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L115-L259) | 同一文件两入口 = 两份内容，检索重复命中，删除只删一份 | S1 |
| D2 | 两套「库」概念：目录库（registry）与 PG 里的 `library_id` 值集合 | [libraries.py:127-145](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/libraries.py#L127-L145)、[access.py:141-175](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L141-L175) | 「库」没有唯一权威，改名/删除/统计都靠并集推断 | S1 |
| D3 | 三套切块：`knowledge/chunking`（800/1200 字符）、`diary/chunking`（300/50 token）、`recall/chunking` | [chunking.py](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/chunking.py#L103-L112)、[diary/chunking.py:18-27](file:///workspace/MyAIAssistant-f3giek6p/src/diary/chunking.py#L18-L27) | 同表两套口径，`chunk_profile` 只覆盖日记 | S2 |
| D4 | 三条向量写入路径：KB 的 `reindex_hook`、`DiaryIndexer` 自写、retriever 启动/夜间 `reindex` | [main.py:2543](file:///workspace/MyAIAssistant-f3giek6p/src/main.py#L2543)、[diary/index.py:185-201](file:///workspace/MyAIAssistant-f3giek6p/src/diary/index.py#L185-L201)、[retrieve_pg.py:244-287](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/retrieve_pg.py#L244-L287) | 索引状态无法单点回答；删除/重嵌竞态 | S2 |
| D5 | 两套「状态」：日记 `ai_status`（阅读状态）与文档 `status`（处理状态），前端混在一个列表展示 | [diary/service.py:110-126](file:///workspace/MyAIAssistant-f3giek6p/src/diary/service.py#L110-L126)、[pg_knowledge.py:403-425](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L403-L425) | 用户看到「已就绪」但不知道 AI 读过没有 | S3 |
| D6 | 两套图片路径都写 assets，但用途不同（对话 vs 资料） | [web/__init__.py:4215-4305](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L4215-L4305)、[web/__init__.py:2734-2812](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2734-L2812) | 图库设计必须复用资产而不能再造一套 | S2 |

### 2.2 冲突

| 编号 | 冲突 | 证据 | 影响 | 级别 |
|---|---|---|---|---|
| C1 | 目标要求「音视频暂不支持、上传拦截」，但**目录摄取已支持 mp3/m4a/wav（ASR）** | [ingest.py:91-96](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/ingest.py#L91-L96) | 语义不一致：一个入口能进，另一个要拦 | S1 |
| C2 | `/knowledge/files` 的 `library_id` 允许传 `diary`，会与该库的 `DiaryIndexer` 抢同一 `library_id` 命名空间 | [pg_knowledge.py:126-130](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L126-L130)、[web/__init__.py:2300-2306](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2300-L2306) | 日记库里出现非日记文档，阅读状态与索引口径混乱 | S1 |
| C3 | 日记文档 `mode` 走默认 `document`，因此**出现在 `/knowledge/files` 列表并可被删除**；删除只删索引行，`.md` 原文仍在 | [004_knowledge.sql:15](file:///workspace/MyAIAssistant-f3giek6p/migrations/004_knowledge.sql#L15)、[diary/index.py:142-154](file:///workspace/MyAIAssistant-f3giek6p/src/diary/index.py#L142-L154)、[pg_knowledge.py:415](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L415) | 用户能「删掉日记」，实际只是索引消失，直到夜间对账重建 | S1 |
| C4 | 聊天小档资料（<4K）不落 PG，只在进程内存 `_pending`；重启即丢，但 API 返回成功 | [base.py:205-211](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L205-L211)、[base.py:243-259](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L243-L259) | 「上传成功」与「数据持久」不一致 | S1 |
| C5 | 去重语义冲突：`/knowledge/files` 同库 sha 唯一；`/files` 每次新 `kb_id` | 同上 D1 | 空间与检索结果膨胀 | S2 |
| C6 | 授权首次 `ensure()` 把当时**全部**库写成已授权，与「新库默认不授权」并列 | [access.py:284-287](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L284-L287) | 首次部署即全开，用户对「默认隐私」的预期落空 | S1 |
| C7 | `diary` / `default` 没有保护位，与普通库同权：可被改名、可被上传、可被退役语义波及 | [libraries.py:320-343](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/libraries.py#L320-L343)、[pg_knowledge.py:126](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L126) | 内置库需要显式保护 | S1 |
| C8 | 文档称「上传资料可指定 library_id」，但 `/files` 不收 `library_id`（只有 `scope/session_id`） | [docs/configuration.md:51-58](file:///workspace/MyAIAssistant-f3giek6p/docs/configuration.md#L51-L58)、[web/__init__.py:2060-2064](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2060-L2064) | 文档与实现偏差，用户以为聊天上传能选库 | S3 |
| C9 | 聊天选库下拉只列**已授权**库；全部未授权时选择器整行隐藏，用户无从发现 | [ChatView.vue:184-198](file:///workspace/MyAIAssistant-f3giek6p/frontend/src/views/ChatView.vue#L184-L198)、[ChatView.vue:2137-2157](file:///workspace/MyAIAssistant-f3giek6p/frontend/src/views/ChatView.vue#L2137-L2157) | 授权后的库不出现在聊天里时无提示 | S3 |

### 2.3 空缺

| 编号 | 缺什么 | 现状证据 | 目标需要 |
|---|---|---|---|
| G1 | 库实体与 CRUD（名称、说明、类型、embedding 模型、文件管理、删除） | 只有 `GET /knowledge/libraries` 只读投影（[web/__init__.py:2214-2250](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2214-L2250)） | P1–P2 |
| G2 | 图库（收藏/相册导入/上传图片） | `/knowledge/files` 只认 txt/md/pdf（[pg_knowledge.py:37](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L37)） | P3 |
| G3 | 逐库索引状态与重建 | 只有全局空间构建/切换（[_quality_admin.py:54-114](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_quality_admin.py#L54-L114)） | P4 |
| G4 | `/knowledge/files` 无库过滤、无分页、无排序参数 | [pg_knowledge.py:403-425](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L403-L425) | P0/P2 |
| G5 | 音视频拦截（`/files` 对 mp4 会当文本降级入库） | [file_parser.py:157-165](file:///workspace/MyAIAssistant-f3giek6p/src/storage/file_parser.py#L157-L165) | P2 |
| G6 | `/knowledge/files` 上传后不触发补嵌 | 只有 `knowledge_collections.set_reindex_hook`（[main.py:2543](file:///workspace/MyAIAssistant-f3giek6p/src/main.py#L2543)）；web 侧还会**自建第二个 `PGKnowledgeStore` 实例**（[web/__init__.py:1030-1035](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L1030-L1035)），与检索器持有的实例不共享任何钩子 | P0 |
| G7 | 库元信息无 revision / 乐观锁（只有 ai_access 有） | [access.py:386-430](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L386-L430) | P2 |
| G8 | 前端无库管理页；移动端零入口 | [MemoryView.vue:74-76](file:///workspace/MyAIAssistant-f3giek6p/frontend/src/views/MemoryView.vue#L74-L76)、[SettingsView.vue:2-5](file:///workspace/MyAIAssistant-f3giek6p/mobile/src/views/SettingsView.vue#L2-L5) | P2/P3 |
| G9 | 库/文档生命周期事件（无法审计与回放） | event_registry 仅有目录摄取与目录库事件 | P2 |
| G10 | 库级配额/容量与级联删除口径 | 仅 `_asset_referenced` 做资产引用检查（[pg_knowledge.py:629-643](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L629-L643)） | P2 |

---

## 3. 目标设计

### 3.1 设计原则（与团队既有共识对齐）

1. **单用户、单实例**：不做多用户权限、不做库共享。
2. **契约只追加**：旧端点、旧事件、旧列一律保留；新能力走新端点/新表/新事件行。
3. **知识库与 AI 记忆分域**：`recall`（对话原文）不动；知识库只吃「用户主动交给 AI 的资料」。
4. **PG 是唯一权威**：库元信息进 PG；JSON 只保留派生缓存（沿用 `library_access.json` 的现有定位）。
5. **失败关闭**：授权/目录读不到时宁可零结果，不做全库猜测（沿用现状）。

### 3.2 目标模块边界

```mermaid
flowchart TB
  subgraph API["adapters/web"]
    A1["_knowledge_library_admin.py（新）<br/>库 CRUD / 索引 / 重建"]
    A2["_knowledge_files_admin.py（新）<br/>文档与图库项"]
    A3["_knowledge_access_admin.py（保留）<br/>AI 访问授权"]
    A4["_diary.py（保留）<br/>日记原文"]
  end

  subgraph KC["src/knowledge（知识域）"]
    S1["catalog/<br/>LibraryStore（PG 库表）<br/>BuiltinLibraries / 保护位<br/>LibraryPolicy（DB ⊕ knowledge.yaml）"]
    S2["documents/<br/>DocumentService（列表/详情/删除）<br/>IngestPipeline（text/image/mixed）<br/>Idempotency（sha 去重）"]
    S3["indexing/<br/>IndexStatus（逐库统计）<br/>RebuildService（作业）<br/>IngestIndexer / Ingestor（目录）"]
    S4["retrieval/<br/>Retriever（BM25+向量+RRF+精排）"]
    S5["access.py<br/>LibraryAccessPort（文件后端 → 可换 DB）"]
    S6["gallery/<br/>ImageLibraryService（资产引用 + caption）"]
    S7["citations.py / chunking.py / names.py"]
  end

  subgraph SD["src/storage"]
    T1["PgKnowledgeStore（文档面）"]
    T2["PgVectorStore / EmbeddingSpaceService"]
    T3["AssetStore"]
    T4["PgEventStore / governance"]
  end

  subgraph DY["src/diary"]
    U1["DiaryService（原文/日历）"]
    U2["DiaryIndexPort（注入 knowledge 索引服务）"]
  end

  A1 --> S1 & S3
  A2 --> S2 & S6
  A3 --> S5
  A4 --> U1
  S1 --> T1
  S2 --> T1
  S2 --> T3
  S6 --> T3
  S6 --> T1
  S3 --> T2
  S4 --> T1 & T2
  U2 --> S2
  S5 --> T4
```

**边界规则（新增）**

- `catalog` 只认库元信息，不碰文档正文；`documents` 只认文档生命周期，不碰库名；`indexing` 只读写索引，不决定库策略。
- `diary` 不再直接写 `knowledge_documents`：改为注入 `DocumentIndexPort`（由 `knowledge.documents` 提供实现），保证「日记库」与「用户库」走同一写面与同一事件。
- `storage` 去掉对 `knowledge` 的 import：`PGKnowledgeStore.ingest` 改为构造注入 `chunker`（`ChunkingPort`，默认实现由装配根传 `knowledge.chunking`），解除 R1。
- `storage/joint_backup` 的 BM25 依赖改为注入可调用（解除 R2）。

### 3.3 领域模型

```
Library 1 ─── n Document 1 ─── n Chunk 1 ─── n ChunkVector(space)
   │                │                                   │
   │                └── asset_id ──> Asset              └── space_id ──> VectorSpace
   ├── type: text | image | mixed
   ├── builtin: default | diary | gallery | (null)
   ├── source_kind: upload | diary | gallery | directory
   └── embedding_space_id (null = 继承全局 active)
```

| 概念 | 唯一权威 | 说明 |
|---|---|---|
| 库 | 新表 `knowledge_libraries` | 名称/说明/类型/内置位/空间绑定/策略覆盖/状态 |
| 库的 AI 访问 | `state/library_access.json`（P1–P2）→ 可选迁 DB（P4） | 保留 revision/409 语义；新库默认不授权 |
| 文档 | `knowledge_documents` | 新增 `library_id` 语义收敛（见 5.1 迁移） |
| 切片 | `knowledge_chunks` | 不变 |
| 向量 | `knowledge_chunk_vectors` | 不变；按 `space_id` 隔离 |
| 资产 | `data/assets/**` | 不变；图片库只引用 `ast_`，不复制字节 |

### 3.4 内置库

| 库 | `library_id` | 类型 | 来源 | 可删除 | 可改名 | 说明 |
|---|---|---|---|---|---|---|
| 默认知识库 | `default` | `text` | `upload` | 否 | 是 | 聊天上传与未指定库的资料落点 |
| 日记 | `diary` | `text` | `diary` | 否 | 是 | 原文在 `data/diary`；索引由日记写面驱动 |
| 图库 | `gallery` | `image` | `gallery` | 否（可「清空」） | 是 | 用户收藏/相册导入/上传图片 |
| 目录库 | 目录名/`a__b` | `text` | `directory` | 否（只能停用/移除配置） | 是 | 由 `knowledge.ingest` 白名单同步，删除文件由目录事实驱动 |

> 保护位的判定不放在路由层，放在 `catalog` 服务：`DELETE /knowledge/libraries/{id}` 命中 `builtin=true` → 403 `library_builtin_protected`。

### 3.5 库类型与处理管线

| 类型 | 允许的条目 | 处理 | 检索 |
|---|---|---|---|
| `text` | `txt/md/markdown/pdf` | 解析 → 切块 → embedding | BM25 + 向量 |
| `image` | `png/jpg/jpeg/webp/gif`（上传或引用已有 `ast_`） | 资产落盘 → vision caption → caption 当正文切块 → embedding | 文本检索 caption；命中回 `asset_url` |
| `mixed` | 上述全部 | 按条目分派 | 同上，统一排序 |

**图片库不复制字节**：条目只存 `asset_id`，`GET /assets/{ast_id}` 出图。从对话「收藏」到图库时，事件里的 `ast_` 直接建立引用（同一资产可被多处引用，删除走引用计数，沿用 `_asset_referenced` 思路）。

### 3.6 embedding 模型适配

- 库表新增 `embedding_space_id`（可空）。空 = 跟随全局 active 空间（现状行为，零迁移）。
- **单库查询**：用该库绑定空间；**多库查询**：按 `space_id` 分组，每组各跑一次向量腿，query 在每个空间各嵌一次；融合仍用 RRF（**基于排名**，跨空间可比）。精排只对融合后的候选做一次。
- 维度/模型不一致由 `PgVectorStore` 现有校验拦截（`DimensionMismatchError` / `VectorSpaceMismatchError`），库级只做前置校验与提示。
- 重建：库级重建作业写入现有 `vector_space_jobs` 的同构新表 `knowledge_index_jobs`（见 4.9），不新造生命周期。

### 3.7 权限模型（目标）

```
① 管理面（写）：单一 API token 已鉴权 → 允许建库/改库/传文件/删库
② AI 访问面（读）：library_access.ai_access，逐库开关；新库默认 false
③ 路径面（工具读）：LibraryReadGate 保留，只对「有目录实体的库」生效
   （upload/gallery 库没有目录，不产生子树）
```

新增两条硬规则：

- **内置库禁止删除**；`diary` 禁止通过知识接口上传文档（400 `library_readonly`），只能走 `/diary/*`。
- **上传与 AI 访问解耦**：上传不受 `ai_access` 限制（用户总能管理自己的库），只有模型可读性受它控制。

### 3.8 音视频拦截

新接口统一在「解析前」判定：

1. 扩展名白名单按库类型（`text`：`txt/md/markdown/pdf`；`image`：`png/jpg/jpeg/webp/gif`）。
2. 魔数嗅探：命中音频/视频头（`RIFF`+`WAVE`、`ID3`、`ftyp`、`OggS`、`1A45DFA3` 等）→ 415 `media_type_unsupported`，文案明确「暂不支持音视频」。
3. `.mp4/.mov/.mkv/.webm/.avi/.flac/.ogg/.opus/.aac` 等扩展名即使内容不是合法容器，也按 415 拦截（不给 `file_parser` 降级成乱码的机会）。

> 既有目录摄取（mp3/m4a/wav → ASR）**不动**，作为遗留能力在配置层保留；是否下线见 §7 未决问题。

### 3.9 目标数据流

```mermaid
flowchart TB
  U["用户"] --> UI["桌面：知识库页<br/>移动：设置内图库入口"]
  UI -->|"建库/改设置"| L["POST/PATCH /knowledge/libraries"]
  UI -->|"上传文本"| F["POST /knowledge/libraries/{id}/files"]
  UI -->|"上传/收藏图片"| I["POST /knowledge/libraries/{id}/items"]
  UI -->|"重建索引"| RB["POST /knowledge/libraries/{id}/index/rebuild"]

  L --> LS["LibraryStore（PG）"]
  F --> G{"类型与格式闸"}
  G -->|"音视频"| X["415 media_type_unsupported"]
  G -->|"文本"| P["解析 → 切块"]
  I --> SN{"魔数"}
  SN -->|"非图片"| X
  SN -->|"图片"| AS["AssetStore.save"]
  AS --> CAP["vision caption"]
  CAP --> P
  P --> D[("knowledge_documents / _versions / _chunks")]
  D --> J["索引作业（逐库）"]
  J --> E["embedder.embed（库绑定空间）"]
  E --> V[("knowledge_chunk_vectors")]
  D --> EV["knowledge_document_added 事件"]
  RB --> J

  Q["对话/工具检索"] --> R["Retriever"]
  R -->|"已授权库"| D
  R --> V
  R --> C["引用条"]
```

### 3.10 索引状态与重建

逐库状态由一次 SQL 聚合得出（不新增状态机）：

```
documents   = count(knowledge_documents where library_id=? and status='ready')
chunks      = count(knowledge_chunks  join docs … current version)
vectors     = count(knowledge_chunk_vectors where space_id=? and doc_id in …)
missing     = chunks - vectors
state       = empty | ready | partial | indexing | error
```

重建作业（`knowledge_index_jobs`）只做一件事：按库把「当前版本 chunk」补嵌/重嵌到该库绑定空间。支持 `mode=missing|full`，`full` 先按 `doc_id` 删该空间向量再写。

### 3.11 删除语义

| 操作 | 行为 |
|---|---|
| 删单个文档 | 删 `knowledge_documents`（级联版本/chunk）→ 删所有空间的该 doc 向量 → 原件按引用计数移入 `assets/trash` → `knowledge_document_removed` 事件 |
| 删除自建库 | 需 `?confirm=<library_id>`；先删文档（同上）→ 删库行 → `knowledge_library_deleted` 事件；不删内置库 |
| 清空图库 | 只删条目与引用，原件按引用计数处理（仍被对话引用则保留） |
| 删除库 | 硬删除：文档/切片/向量/库行与不再被引用的原件一起清理；写库/文档墓碑，不可恢复（历史 `archived` 行仅为旧数据兼容） |

---

## 4. 接口与契约清单（目标）

### 4.1 通用约定

- 认证：沿用现有单一 API token 前门；无 per-library 鉴权。
- 成功体：裸对象（与现有端点一致），库对象统一形态见下。
- 错误体：`{"error": "<code>", "detail"?: "<人类可读>"}`；**code 稳定、detail 可改**。
- 时间：ISO-8601 UTC 字符串；计数为整数。

**统一 Library 对象**

```json
{
  "library_id": "notes",
  "name": "笔记",
  "description": "工作笔记与周报",
  "type": "text",
  "builtin": null,
  "source_kind": "upload",
  "ai_access": false,
  "embedding": {
    "space_id": "vsp_ab12…",
    "provider": "openai",
    "model": "text-embedding-3-small",
    "dimensions": 1536,
    "status": "active",
    "inherited": true
  },
  "status": "ready",
  "index": {
    "state": "ready",
    "documents": 12,
    "chunks": 340,
    "vectors": 340,
    "missing_vectors": 0,
    "last_indexed_at": "2026-12-18T02:11:03Z"
  },
  "retrieval": { "bm25": true, "vector": true, "rrf_k": 60, "bm25_k1": 1.5,
                 "bm25_b": 0.75, "rerank": true, "rerank_candidates": 10,
                 "rerank_oversample": 3, "top_k": 5 },
  "generation": { "role": "chat", "system_prompt": "", "max_context_chars": 4000 },
  "created_at": "2026-12-01T08:00:00Z",
  "updated_at": "2026-12-18T02:11:03Z",
  "revision": 7
}
```

### 4.2 库管理

| 方法 路径 | 请求 | 成功响应 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries` | `?include=index,embedding&type=` | `{default_library_id, libraries:[Library], count}` | 503 `catalog_unavailable` |
| `POST /knowledge/libraries` | `{name, description?, type, embedding_space_id?}` | 201 `Library` | 400 `invalid_name` / `invalid_type` / `invalid_description`；409 `library_exists`；409 `embedding_space_incompatible`；503 `catalog_unavailable` |
| `GET /knowledge/libraries/{id}` | — | `Library` | 404 `library_not_found`；503 |
| `PATCH /knowledge/libraries/{id}` | `{name?,description?,type?,embedding_space_id?,retrieval?,generation?,expected_revision?}` | `Library` | 400 `invalid_*`；403 `library_builtin_protected`（改 `type`/`source_kind`）；404；409 `library_revision_conflict`（带 `current_revision`）；409 `library_type_change_requires_rebuild`；409 `embedding_space_incompatible`；503 |
| `DELETE /knowledge/libraries/{id}` | `?confirm=<id>` | 200 `{deleted, mode:"hard", library_id, documents_removed, assets_removed, restorable:false}` | 400 `confirm_required`；403 `library_builtin_protected`；404；409 `index_job_running`；503 |
| `POST /knowledge/libraries/{id}/restore` | — | 410 `endpoint_gone`（不可恢复） | 410 |

> 兼容：`GET /knowledge/libraries` 的响应保留现有键（`retrieval`/`generation`/`ai_access`/`default_library_id`），新增字段为**加法**，旧前端不破。

### 4.3 文件（资料）管理

| 方法 路径 | 请求 | 成功响应 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/files` | `?limit=50&cursor=&status=&q=` | `{items:[Document], next_cursor}` | 404；503 |
| `POST /knowledge/libraries/{id}/files` | multipart `file` | 201 `Document`；重复 = 200 + `duplicate:true` | 400 `invalid_library`；403 `library_readonly`（diary）；404；413 `file_too_large`；415 `unsupported_media_type` / `media_type_unsupported`；422 `empty_text` / `parse_failed`；503 `asset_store_missing` / `storage_failed` / `pg_failed` |
| `GET /knowledge/libraries/{id}/files/{doc_id}` | — | `Document` + `summary`/`preview`/`chunks[]` | 404 `document_not_found`；503 |
| `DELETE /knowledge/libraries/{id}/files/{doc_id}` | — | `{deleted, asset_disposition:"kept"|"trashed"}` | 404；409 `document_indexing`（作业进行中）；503 |

**Document 对象**（在现有字段上加法）：

```json
{
  "doc_id": "kdoc_ab12…", "library_id": "notes", "filename": "周报.md",
  "content_type": "text/markdown", "ext": "md", "size": 8123,
  "sha256": "…", "asset_id": "ast_…", "status": "ready", "error": null,
  "modality": "text", "version": 1, "chunk_count": 34,
  "indexed_chunks": 34, "indexed_at": "2026-12-18T02:11:03Z",
  "created_at": "2026-12-18T02:10:59Z"
}
```

### 4.4 图库条目

| 方法 路径 | 请求 | 成功响应 | 错误码 |
|---|---|---|---|
| `POST /knowledge/libraries/{id}/items` | `{asset_id, title?, tags?[]}`（引用已有资产） | 201 `Document(modality=image)` | 400 `library_type_mismatch`；404 `asset_not_found`；409 `item_exists`；503 |
| `POST /knowledge/libraries/{id}/images` | multipart `file`、`title?` | 201 `Document` + `asset_id` | 400 `library_type_mismatch`；413；415 `unsupported_media_type`；422 `caption_empty`；503 `vision_unavailable` |
| `DELETE /knowledge/libraries/{id}/items/{doc_id}` | `?purge_asset=false` | `{deleted, asset_disposition}` | 404；503 |

> `vision_unavailable` 是图片库的硬前提：没有 `roles.vision` 时图片无法被检索（caption 是正文）。这一点与现有 `_ingest_kb_image` 的 503 语义一致（[web/__init__.py:4236-4241](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L4236-L4241)）。

### 4.5 索引状态与重建

| 方法 路径 | 请求 | 成功响应 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/index` | — | `{state, documents, chunks, vectors, missing_vectors, last_indexed_at, job?}` | 404；503 |
| `POST /knowledge/libraries/{id}/index/rebuild` | `{mode:"missing"|"full", space_id?}` | 202 `{job_id, state:"queued"}` | 400 `invalid_mode`；404；409 `index_job_running`；409 `embedding_space_incompatible`；503 `embedding_unavailable` |
| `GET /knowledge/libraries/{id}/index/jobs/{job_id}` | — | `{job_id,state,processed,total,error,updated_at}` | 404 `job_not_found`；503 |
| `POST /knowledge/libraries/{id}/index/jobs/{job_id}/retry` | — | 作业 | 404；409 `job_not_retryable`；503 |

### 4.6 AI 访问授权（保留 + 扩展）

| 方法 路径 | 说明 |
|---|---|
| `GET /knowledge/access` | 保留原形态（`state/revision/libraries`） |
| `PUT /knowledge/access/{library_id}` | 保留原语义（`ai_access`、`expected_revision`、409/404/503） |
| `PATCH /knowledge/libraries/{id}` 带 `ai_access` | 委托给 `LibraryAccess.set_access`，返回 `Library`；错误码同上（`library_access_unavailable` 等） |

> 不新造第二套授权端点，避免两个写入面互相覆盖。

### 4.7 旧端点处置矩阵

| 旧端点 | 处置 | 迁移说明 |
|---|---|---|
| `POST /files` | **保留**（聊天资料），标记 legacy | P4 起内部改为写「default 库 + source_kind=chat_upload」的同一文档面；响应键不变 |
| `GET/DELETE /files/{kb_id}`、`POST /files/{kb_id}/promote` | 保留 | 410/403 语义不变 |
| `POST /knowledge/files` | **保留**，内部委托到 `POST /knowledge/libraries/{library_id}/files` | 缺省 `library_id=default`；响应键不变 |
| `GET /knowledge/files` | 保留，新增 `?library_id=&limit=&cursor=` | 无参数时维持全量（兼容），但**排除 `library_id='diary'`**（修 C3） |
| `DELETE /knowledge/files/{doc_id}` | 保留 | 命中日记文档 → 403 `library_readonly` |
| `GET /knowledge/libraries` | 保留并扩展字段 | 加法 |
| `PUT /knowledge/access/{id}` | 保留 | 不变 |

### 4.8 事件契约（只追加行）

新增到 `configs/event_registry.yaml`（不改任何现有行/列）：

| 事件 | required | optional | producer | idempotency |
|---|---|---|---|---|
| `knowledge_library_created` | `library_id, name, type` | `builtin, description, embedding_space_id` | knowledge | content_hash |
| `knowledge_library_updated` | `library_id, changed_keys` | `before, after` | knowledge | content_hash |
| `knowledge_library_deleted` | `library_id, mode` | `documents_removed` | knowledge | content_hash |
| `knowledge_document_added` | `library_id, doc_id, sha256, modality, source` | `filename, chunk_count, asset_id` | knowledge | content_hash |
| `knowledge_document_removed` | `library_id, doc_id, reason` | `asset_disposition` | knowledge | content_hash |
| `knowledge_index_rebuilt` | `library_id, space_id, mode` | `chunks, vectors` | knowledge | content_hash |

> **不新增字段到既有事件**（`library_renamed` 等保持原样）。目录库仍由 `LibraryReconciler` 发既有四类事件；新库的 CRUD 发新事件，两族并存不冲突。

### 4.9 数据表（迁移草案）

新迁移 `migrations/015_knowledge_libraries.sql`（只增不改）：

```sql
CREATE TABLE IF NOT EXISTS knowledge_libraries (
    library_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'text' CHECK (type IN ('text','image','mixed')),
    builtin TEXT CHECK (builtin IN ('default','diary','gallery')),
    source_kind TEXT NOT NULL DEFAULT 'upload'
        CHECK (source_kind IN ('upload','diary','gallery','directory','chat_upload')),
    embedding_space_id TEXT REFERENCES vector_spaces(space_id),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active','indexing','error','archived')),
    settings JSONB NOT NULL DEFAULT '{}'::jsonb,   -- retrieval/generation 覆盖
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS knowledge_index_jobs (
    job_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL REFERENCES knowledge_libraries(library_id) ON DELETE CASCADE,
    space_id TEXT NOT NULL REFERENCES vector_spaces(space_id),
    mode TEXT NOT NULL CHECK (mode IN ('missing','full')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','ready','failed')),
    processed INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE knowledge_documents
    ADD COLUMN IF NOT EXISTS modality TEXT NOT NULL DEFAULT 'text';
```

> `modality ∈ {text,image}`；日记的 `mode` 保持 `document`（不擅自改历史行），改用**查询过滤**（`library_id <> 'diary'`）修 C3，避免数据迁移风险。

### 4.10 数据迁移（现状 → 目标）

一次性脚本（`scripts/migrate_knowledge_libraries.py`，幂等）：

1. **内置行**：插入 `default`（text/upload/内置）、`diary`（text/diary/内置）、`gallery`（image/gallery/内置）。
2. **目录库**：从 `LibraryRegistry.libraries()` 取未退役库 → `source_kind='directory'`，`name` 取登记表展示名，`settings` 取 `knowledge.libraries` 覆盖。
3. **孤儿库**：`SELECT DISTINCT library_id FROM knowledge_documents` 中不在上表的 → 建行，`name=library_id`，`source_kind='upload'`。
4. **聊天上传**：`library_id='default'` 且 `mode IN ('indexed','file_search')` → `source_kind='chat_upload'` 仅作统计标记，不改行。
5. **日记**：`library_id='diary'` 的文档全部归 `diary` 库；不新建库。
6. **授权对齐**：对新增库行调用一次 `LibraryAccess.ensure()` 的**幂等补充**语义：
   - 已存在的 `library_access.json` **不新增授权**（保持「新库默认不授权」）；
   - 仅当记录处于「尚未初始化」时按现有 `ensure()` 播种。
7. **校验**：`SELECT count(*) FROM knowledge_documents WHERE library_id NOT IN (SELECT library_id FROM knowledge_libraries)` 必须为 0。

---

## 5. 分阶段落地建议

> 每阶段都可独立发布、可独立回滚；阶段之间没有「必须同时上线」的强耦合。

### P0：修正确性缺口（不动模型）

| 项 | 内容 | 目录 | 回归 |
|---|---|---|---|
| P0-1 | `/knowledge/files` 列表排除 `library_id='diary'`，删除日记文档返回 403 | `src/storage/pg_knowledge.py`、`src/adapters/web/__init__.py` | `tests/integration/test_pg_knowledge.py`、`tests/integration/test_diary_index.py` |
| P0-2 | `PGKnowledgeStore.ingest` 成功后触发一次增量补嵌（注入钩子） | `src/storage/pg_knowledge.py`、`src/main.py` | `tests/integration/test_pg_retrieval.py` |
| P0-3 | `/knowledge/files` 增加 `library_id` 过滤 + `limit/cursor` | `src/storage/pg_knowledge.py`、web | `tests/integration/test_pg_knowledge.py` |
| P0-4 | `/files` 对音视频扩展名显式 415（先做最小白名单拦截） | `src/adapters/web/__init__.py` | `tests/unit`（新增用例） |

**风险**：P0-1 改变列表行为（日记不再出现在「知识资料」），属于**修复**，需在 `docs/changelogs/server.md` 注明；P0-2 增加上传延迟（同步补嵌），建议放到线程池 + 失败只告警（沿用 `_trigger_reindex` 口径）。

### P1：库实体化（只读）

| 项 | 内容 | 目录 |
|---|---|---|
| P1-1 | 迁移 015 + 回填脚本 | `migrations/`、`scripts/` |
| P1-2 | `LibraryStore`（PG 读面）+ `BuiltinLibraries` | `src/knowledge/catalog/`（新） |
| P1-3 | `GET /knowledge/libraries` 改读 `LibraryStore`，`LibraryCatalog` 的 plans/registry 来源保留为回退 | `src/knowledge/access.py`、`src/main.py` |
| P1-4 | 前端库列表展示「类型/内置/索引摘要」（只读） | `frontend/src/views/settings/` |

**验收**：迁移后 `libraries` 数量与并集一致；`default/diary` 的 `ai_access` 与迁移前完全相同；`pytest tests -q` 全绿。
**回滚**：删表/删脚本，代码回退 `GET` 旧实现（旧实现保留在同一函数内，开关切换）。

### P2：库管理写面

| 项 | 内容 | 目录 |
|---|---|---|
| P2-1 | `POST/PATCH/DELETE /knowledge/libraries` + 保护位 + revision 乐观锁 | `src/knowledge/catalog/`、`src/adapters/web/_knowledge_library_admin.py`（新） |
| P2-2 | 新事件 6 行（4.8） | `configs/event_registry.yaml`（只追加） |
| P2-3 | 上传收敛：`/knowledge/files` 委托到库级端点；`library_readonly` 保护日记 | `src/adapters/web/__init__.py` |
| P2-4 | 前端「知识库管理」卡片：建库/改名/说明/类型/授权开关/删除确认 | `frontend/src/views/settings/KnowledgeLibraryCard.vue`（新） |

**验收**：建库后立刻出现在聊天选库下拉但 `ai_access=false`；改名后引用展示名即时更新（`LibraryRegistry.display_name` 同源）；删除自建库后检索零命中且原件进 trash。
**回归**：`tests/unit/test_library_access.py`、`tests/integration/test_knowledge_access_http.py`、`tests/unit/test_knowledge_library_plans.py`。
**风险**：库改名与目录库的 `library_renamed` 事件可能双写 → 约定：**目录库改名只走既有事件**，新库改名只走新事件。

### P3：图库

| 项 | 内容 | 目录 |
|---|---|---|
| P3-1 | `ImageLibraryService`：资产引用、caption、去重（`asset_id` 唯一） | `src/knowledge/gallery/`（新） |
| P3-2 | `POST /knowledge/libraries/{id}/items|images` | web 新路由模块 |
| P3-3 | 桌面「图库」页（网格 + 详情 + 删除 + 重建） | `frontend/src/views/GalleryView.vue`（新） |
| P3-4 | 移动端图库入口（位置待定，见 §7） | `mobile/src/views/` |
| P3-5 | 对话图片「收藏到图库」入口 | `frontend/src/views/ChatView.vue` |

**验收**：从对话收藏一张图 → 图库出现同一 `ast_`（不复制字节）→ 用图库标题检索可命中 → 删除图库条目后对话消息仍可显示该图（引用计数）。
**风险**：vision 缺席时图片库不可用（与现状 503 一致）；需在 UI 明确提示并禁用上传按钮。

### P4：索引状态 / 重建 / 多空间

| 项 | 内容 | 目录 |
|---|---|---|
| P4-1 | `IndexStatus` 聚合查询 + `GET /…/index` | `src/knowledge/indexing/`（新） |
| P4-2 | `RebuildService` + `knowledge_index_jobs` + 3 个端点 | 同上 + web |
| P4-3 | 库级 `embedding_space_id` 生效：检索按空间分组、RRF 融合 | `src/knowledge/retrieval/` |
| P4-4 | 前端索引状态卡（进度、失败原因、重建、重试） | `frontend/src/views/settings/` |
| P4-5 | 解除 R1/R2：`chunker` 注入进 `storage`；备份的 BM25 依赖改注入 | `src/storage/pg_knowledge.py`、`src/storage/joint_backup.py` |

**验收**：单库重建只影响该库；多空间查询结果仍是 RRF 排序且不串库；`space_id` 不一致时 409 前置拦截。
**风险**：多空间会让「一次查询多次 embedding」，成本与时延上升 → 默认只允许：**全部库共享全局空间**；库级换空间需显式开启并在 UI 提示「该库单独计费」。

---

## 6. 回归测试清单（按阶段）

| 阶段 | 必跑 |
|---|---|
| P0 | `pytest tests/unit/test_pg_knowledge_collections.py tests/integration/test_pg_knowledge.py tests/integration/test_diary_index.py -q` |
| P1 | 上述 + `tests/unit/test_library_access.py tests/unit/test_knowledge_library_plans.py tests/unit/test_knowledge_access_startup.py` |
| P2 | 上述 + `tests/integration/test_knowledge_access_http.py tests/integration/test_pg_knowledge_collections_flow.py` + 前端 `npm run typecheck && npm test -- --run` |
| P3 | 上述 + `tests/unit/test_asset_runtime.py tests/characterization/test_assets.py` |
| P4 | 上述 + `tests/integration/test_embedding_spaces.py tests/unit/test_retrieval_wiring.py tests/unit/test_retrieval_config.py` |
| 全阶段 | `python -m compileall -q src scripts`、`python -m src.common.config_lifecycle check` |

---

## 7. 未决问题（需要产品/用户拍板）

1. **移动端图库入口**：团队共识是安卓只有「对话 / 记账」两个底部页签。图库放哪？
   - A：设置页内二级页（不改导航，推荐）；
   - B：对话页图片消息的「收藏」抽屉（更轻，但发现性差）；
   - C：新增第三页签（与现有共识冲突，需要重新确认）。
2. **逐库不同 embedding 模型是否必须**：多空间会让每次查询按空间多次嵌入（成本 ×N）。建议 v1 只允许「全局一个空间 + 库级只读展示」，P4 再开。
3. **目录摄取的音频（ASR）是否下线**：目标写「音视频暂不支持」，但该能力已存在且影响灵魂演化/检索。建议保留为「目录摄取遗留能力」，只在新库上传接口拦截。
4. **删除库是否物理删除原件**：现有资产是「移入 trash」，与「删除」的用户预期有差距。建议默认 trash，提供显式 `purge_asset=true`。
5. **授权记录是否迁 DB**：迁移会牵动 `revision/409/手工修文件` 的既有契约与文档。建议 P1–P3 保持文件后端（`LibraryAccessPort` 预留），P4 再评估。

---

## 8. 证据索引

| 主题 | 位置 |
|---|---|
| 知识域边界声明 | [knowledge/__init__.py:1-16](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/__init__.py#L1-L16) |
| 三档路由与 pending | [base.py:191-291](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L191-L291) |
| session/promote/drop | [base.py:319-386](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/base.py#L319-L386) |
| 库表与逐库方案 | [config.py:78-120](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/config.py#L78-L120)、[config.py:448-500](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/config.py#L448-L500) |
| 目录库登记与对账 | [libraries.py:127-145](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/libraries.py#L127-L145)、[libraries.py:579-692](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/libraries.py#L579-L692) |
| 授权记录与目录并集 | [access.py:123-176](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L123-L176)、[access.py:248-304](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/access.py#L248-L304) |
| 集合面 doc_id 与写面 | [pg_collections.py:87-102](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/pg_collections.py#L87-L102)、[pg_collections.py:184-282](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/pg_collections.py#L184-L282) |
| 检索器与补嵌 | [retrieve_pg.py:210-287](file:///workspace/MyAIAssistant-f3giek6p/src/knowledge/retrieve_pg.py#L210-L287) |
| 文档面 ingest/list/delete | [pg_knowledge.py:115-259](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L115-L259)、[pg_knowledge.py:403-425](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L403-L425)、[pg_knowledge.py:598-627](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_knowledge.py#L598-L627) |
| 向量空间与过滤 | [pg_vector_store.py:64-95](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_vector_store.py#L64-L95)、[pg_vector_store.py:382-448](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_vector_store.py#L382-L448) |
| 空间构建/切换 | [pg_embedding_spaces.py:310-365](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_embedding_spaces.py#L310-L365)、[pg_embedding_spaces.py:591](file:///workspace/MyAIAssistant-f3giek6p/src/storage/pg_embedding_spaces.py#L591) |
| 日记写面与索引 | [diary/service.py:188-236](file:///workspace/MyAIAssistant-f3giek6p/src/diary/service.py#L188-L236)、[diary/index.py:111-202](file:///workspace/MyAIAssistant-f3giek6p/src/diary/index.py#L111-L202) |
| 对话原文分域 | [recall/__init__.py:1-17](file:///workspace/MyAIAssistant-f3giek6p/src/recall/__init__.py#L1-L17) |
| 当轮选库与授权门禁 | [context.py:425-505](file:///workspace/MyAIAssistant-f3giek6p/src/kernel/context.py#L425-L505) |
| 工具读闸 | [tools/registry.py:261-316](file:///workspace/MyAIAssistant-f3giek6p/src/tools/registry.py#L261-L316) |
| 装配根接线 | [main.py:2529-2595](file:///workspace/MyAIAssistant-f3giek6p/src/main.py#L2529-L2595) |
| 上传与图片支路 | [web/__init__.py:2059-2211](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2059-L2211)、[web/__init__.py:4215-4305](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L4215-L4305) |
| 知识/日记路由 | [web/__init__.py:2214-2425](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/__init__.py#L2214-L2425) |
| 授权/空间端点 | [_knowledge_access_admin.py:29-82](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_knowledge_access_admin.py#L29-L82)、[_quality_admin.py:54-137](file:///workspace/MyAIAssistant-f3giek6p/src/adapters/web/_quality_admin.py#L54-L137) |
| 表结构 | [004_knowledge.sql](file:///workspace/MyAIAssistant-f3giek6p/migrations/004_knowledge.sql#L1-L55)、[005_pgvector.sql](file:///workspace/MyAIAssistant-f3giek6p/migrations/005_pgvector.sql#L1-L34)、[006_embedding_jobs.sql](file:///workspace/MyAIAssistant-f3giek6p/migrations/006_embedding_jobs.sql#L1-L20) |
| 事件契约 | [event_registry.yaml:264-343](file:///workspace/MyAIAssistant-f3giek6p/configs/event_registry.yaml#L264-L343) |
| 知识配置 | [knowledge.yaml:14-76](file:///workspace/MyAIAssistant-f3giek6p/configs/knowledge.yaml#L14-L76) |
| embedding 角色 | [models.yaml:50-61](file:///workspace/MyAIAssistant-f3giek6p/configs/models.yaml#L50-L61) |
| 前端资料/授权/选库 | [KnowledgeFilesCard.vue:48-164](file:///workspace/MyAIAssistant-f3giek6p/frontend/src/views/settings/KnowledgeFilesCard.vue#L48-L164)、[KnowledgeLibraryAccessCard.vue:41-84](file:///workspace/MyAIAssistant-f3giek6p/frontend/src/views/settings/KnowledgeLibraryAccessCard.vue#L41-L84)、[ChatView.vue:184-198](file:///workspace/MyAIAssistant-f3giek6p/frontend/src/views/ChatView.vue#L184-L198) |
| 移动端设置 | [SettingsView.vue:2-5](file:///workspace/MyAIAssistant-f3giek6p/mobile/src/views/SettingsView.vue#L2-L5) |
