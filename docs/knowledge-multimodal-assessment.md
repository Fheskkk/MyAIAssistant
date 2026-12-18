# 知识库多模态（图像 / 混合库）技术评估

> 范围：只读评估，作为架构设计输入；不含完整产品文档，不改代码。
> 基线：当前仓库 `src/`、`migrations/`、`configs/knowledge.yaml` 的实际实现。

---

## 0. 结论摘要

1. **图像进知识库只走了一条半的路**：`POST /files` 已有 caption-then-embed 支路（vision 转写 → 当作文本入既有管道），但只能落在 `default` 库，且 `/knowledge/files`（按库管理）明确拒绝图片。所以"图片属于某个知识库"目前无法表达。
2. **没有任何图像向量**：全链路只有文本 embedding（OpenAI 兼容 `/embeddings`，`input` 为字符串数组），图片实际是"一段文本"。以图搜图、视觉相似召回都不存在，也不该假装存在。
3. **图像向量空间是必须的，不是可选项**：`knowledge_chunk_vectors` 的向量维度由 `space_id` 在 Python 侧逐次校验，文本与图像模型维度/语义不同，混写必然触发 `DimensionMismatchError`。但**表结构已能容纳**——`(space_id, chunk_key)` 主键 + `vector_spaces.domain` 字段已经预留。
4. **授权机制本身够用，落点不够**：库级开关的判定点已经覆盖 `knowledge_search` / `knowledge_read` / `file_search` / 待注入态；缺的是"图片条目要能带上 `library_id`"。
5. **"默认关闭"只对了一半**：代码事实是"首次初始化把当时所有库播种为已授权；之后新增的库默认关闭"（`NEW_LIBRARY_AI_ACCESS = False`）。若把图片放进 `default` 库，图片会**默认对模型可读**。
6. **最该先修的不是多模态，是类型边界**：`POST /files` 对非图片文件**没有扩展名白名单**，`mp3/mp4/zip/docx` 会被当纯文本解码后静默入库。这是当前就能造成检索污染的真实缺陷。

---

## 1. 现状基线（决定方案边界的事实）

### 1.1 存储与向量

| 对象 | 现状 | 位置 |
|---|---|---|
| 文档 | `knowledge_documents`：`doc_id / filename / content_type / ext / size / sha256 / asset_id / status / error / library_id / scope / session_id / mode` | [004_knowledge.sql](file:///workspace/MyAIAssistant-mbj5cvkd/migrations/004_knowledge.sql#L1-L16) |
| Chunk | `knowledge_chunks(doc_id, version, seq, text, metadata JSONB, chunk_id)`；**正文 `text` 非空** | [004_knowledge.sql](file:///workspace/MyAIAssistant-mbj5cvkd/migrations/004_knowledge.sql#L39-L49) |
| 空间 | `vector_spaces(space_id, provider, model, dimensions, metric, normalization, preprocess_version, status, domain)`，`domain` 默认 `knowledge` | [005_pgvector.sql](file:///workspace/MyAIAssistant-mbj5cvkd/migrations/005_pgvector.sql#L3-L15) |
| 向量 | `knowledge_chunk_vectors`，主键 `(space_id, chunk_key)`，`embedding vector` 无维度约束 | [005_pgvector.sql](file:///workspace/MyAIAssistant-mbj5cvkd/migrations/005_pgvector.sql#L20-L30) |

写入侧强制"文本非空"：`PgVectorStore.upsert` 对空正文直接抛错 —— [pg_vector_store.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/pg_vector_store.py#L311-L313)。维度校验在 Python 侧逐次比对空间声明 —— [pg_vector_store.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/pg_vector_store.py#L286-L291)。

### 1.2 检索链

`PgKnowledgeRetriever` = BM25 腿（全量 chunk → 内存 CJK BM25）+ 向量腿（**单个 active 知识空间**）→ RRF → 可选精排；逐库方案来自 `knowledge.libraries.<id>.retrieval` —— [retrieve_pg.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/retrieve_pg.py#L291-L343)。对外唯一形态是 `retrieve(query: str, k, library_ids)`：**query 只能是文本**。

`EmbeddingSpaceService` 只管 `domain='knowledge'`：`list_spaces` 写死该过滤，`active_space()` 走默认域 —— [pg_embedding_spaces.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/pg_embedding_spaces.py#L145-L186)。空间构建的残留清理是 `existing - expected`（`expected` 来自 `iter_chunks`）—— [pg_embedding_spaces.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/pg_embedding_spaces.py#L448-L500)。**这条规则决定了：新增模态若复用同一空间而不进构建源，重建即被删。**

### 1.3 两条上传路径（规则不一致）

- `POST /files`：图片（魔数嗅探或扩展名自称）→ `_ingest_kb_image`；其余 → `file_parser.parse` → 三档路由 —— [web/\_\_init\_\_.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/adapters/web/__init__.py#L2059-L2116)。
- `POST /knowledge/files`：`_SUPPORTED_EXTS = {txt, md, markdown, pdf}`，其余 `unsupported` —— [pg_knowledge.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/pg_knowledge.py#L37)、[pg_knowledge.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/pg_knowledge.py#L157-L162)。

图片支路细节：caption 用固定模板 + vision 角色，成功后原件经 `asset_store` 落盘，`extra_metadata = {ast_id, ingest_source: "kb_image", bytes, width, height}` 并入每条 chunk metadata —— [web/\_\_init\_\_.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/adapters/web/__init__.py#L4215-L4305)、[base.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/base.py#L133-L151)。

**关键缺口**：`KnowledgeBase.ingest` 不接收库归属，`_persist_document` 缺 `library_id` 时回落 `default` —— [pg_collections.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/pg_collections.py#L196-L204)。所以图片只能进 `default`。

### 1.4 库级 AI 访问授权

- 权威面：`<root>/state/library_access.json`，`ai_access` 严格为 `True` 才算授权；记录损坏 = 未授权（失败关闭）—— [access.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/access.py#L221-L236)。
- 判定点：`knowledge_search`（显式未授权即拒、未指定库时只在已授权集合内检索，空集合不退化为全库）—— [main.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/main.py#L669-L705)；`knowledge_read`（按文档 `library_id` 判定）—— [main.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/main.py#L708-L751)；`file_search`（按 doc 的 `library_id` + 会话附件豁免）—— [base.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/base.py#L469-L514)；待注入态按 `default` 库门禁 —— [context.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/kernel/context.py#L438-L461)。

---

## 2. 图像知识库的 embedding（问题 1）

### 2.1 三类内容、三条路线

| 路线 | 文本库 | 图像库 | 图文混合 |
|---|---|---|---|
| **A. caption-only（现状）** | 文本 embedding，不变 | vision 转写 → 纯文本 embedding | 文本照常；图片以 caption 混在文本里 |
| **B. 双空间（caption 文本空间 + 图像空间）** | 不变 | 图像编码器出向量，存独立空间；**查询必须用同一联合模型的文本编码器** | 文本进文本空间、图片进图像空间，两腿 RRF 融合 |
| **C. 联合空间（CLIP 类，单空间容纳两模态）** | 可并入同一空间（但会替换现有文本模型） | 图像 + 文本同空间 | 最自然，但等于换掉现有文本 embedding 与其全部历史向量 |

判断：

- **"单独的图像向量空间"在 B 方案下是必须的**：维度不同（CLIP 类 512/768/1024 维，多数文本模型 1024/1536/3072 维），`PgVectorStore` 会在写入时直接拒绝；语义也不同，混在一个空间里最近邻会互相污染。
- **但"图像空间"必须是联合模型的图像半边**。纯图像编码器（如只做视觉检索的模型）产出的向量无法用文本 query 命中，对"用户用一句话找图"没有意义。因此 B 与 C 的实际差别只是"文本库是否共用同一模型"，而不是"要不要图像编码器"。
- **图文混合的三种含义要分开**（当前都做不了）：
  1. 混合**文档**（PDF/MD 内嵌图片）：`file_parser` 只取文本，无图片抽取；纯图 PDF 直接空正文 —— [file_parser.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/file_parser.py#L126-L154)。
  2. 混合**库**（同一逻辑库里文本与图片并存）：结构上可做，见第 3 节。
  3. 混合**查询**（用户发图让模型查知识库）：`knowledge_search` 只有 `query: string` —— [builtin.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/tools/builtin.py#L814-L840)，图片 query 进不来。

### 2.2 模型选项与成本

**文本侧（已有，不变）**：任意 OpenAI 兼容 `/embeddings`，如 `text-embedding-3-small/large`、`bge-m3`、`Qwen text-embedding`。现状只要绑定 `roles.embedding` 即可 —— [models.yaml](file:///workspace/MyAIAssistant-mbj5cvkd/configs/models.yaml#L54-L58)。

**图像/多模态侧（新增，需确认开通情况）**：

| 类别 | 代表 | 部署形态 | 成本与影响 |
|---|---|---|---|
| API 联合空间 | jina-clip-v2、voyage-multimodal-3、Cohere Embed v4、Gemini 多模态 embedding（以实际开通为准） | 远程 HTTPS | 按图计费；**输入不是 OpenAI 兼容的 `{"input": [str]}` 形态**，需为每家写适配；隐私上等于把图片外发 |
| API 视觉模型转写 | 现用 vision 角色（`qwen-vl` / `gpt-4o` 等） | 远程 | 现状即此；按 token 计费，一张图一次调用，是当前主要成本 |
| 开源自托管 | Chinese-CLIP、SigLIP2、jina-clip-v2 权重、BGE-VL、Qwen3-VL-Embedding | 本机 GPU 或独立服务 | 权重 0.5–2GB；base 级 fp16 约需 4–8GB 显存，CPU 可跑但单图百毫秒级；**与现有红线冲突，见下** |

**红线冲突必须显式决策**：`src/llm/embedding.py` 明确写着"embedding 本地自托管禁止"，理由是主服务要保持轻量、不引入本地模型运行时 —— [embedding.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/llm/embedding.py#L5-L7)。若选开源自托管，需要**改这条口径**，并且仍然建议"独立进程 + 本地 HTTP"，不要在主进程里 import torch，否则 `requirements.txt` 与镜像体积会显著膨胀。

### 2.3 对现有配置的影响

- **不建议新增 role**。角色表是固定集合（chat / soul_refine / soul_review / compress / injection_guard / task_runner / vision / embedding / rerank），加角色要同步 `ROLE_FALLBACKS`、budgets、服务商注册表与一批测试 —— [providers.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/llm/providers.py#L164-L181)、[provider_admin.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/llm/provider_admin.py#L87-L94)。
- **优先复用"按空间解析 provider/model"**：`_build_embedder_factory` 已支持按 `provider/model` 现建 embedding 客户端 —— [main.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/main.py#L906-L923)。图像空间可以直接登记自己的 provider/model，不动角色绑定。
- **但客户端协议要扩**：`EmbeddingClient.embed` 只发 `{"model", "input": [str]}` —— [embedding.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/llm/embedding.py#L84-L112)。多模态接口要传 base64/URL 图片，属于"新增客户端 + 新增 fetch 分支"，不是配置能解决的。
- 新增配置建议（`knowledge.multimodal`）：`enabled`、`image_embedding: {provider, model}`、`caption_role`（缺省沿用 vision）、`max_image_bytes`、`image_vector` 检索开关。全部带出厂默认，缺席 = 关闭，符合现有装载口径 —— [config.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/config.py#L88-L120)。

---

## 3. 现有向量空间 / collection / chunk / 检索接口能否承载（问题 2）

### 3.1 逐项判断

| 能力 | 能否承载 | 说明 |
|---|---|---|
| 向量空间 | **结构能，语义不能** | 表与 `PgVectorStore` 支持多空间、`domain` 已预留；但服务层只认一个 `knowledge` active 空间，检索只有一个向量腿 |
| 逻辑 collection | **能** | collection 只是 `scope/session_id/doc_id` 谓词，与模态无关 —— [pg_collections.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/pg_collections.py#L143-L160) |
| chunk | **能，但要求正文非空** | 图片 chunk 用 caption 当 `text`；`metadata` 已承载 `ast_id/ingest_source/bytes/width/height`，是现成扩展点 |
| 检索接口 | **不能直接承载** | `retrieve()` 只有文本 query、无模态参数；结果只有文本块，无法把图片交给模型 |

### 3.2 需要新增的表/字段

**最小集（P0）**

1. `knowledge_documents` 增列 `modality TEXT NOT NULL DEFAULT 'text'`（取值 `text|image`），加 `(library_id, modality)` 索引。
   - 不塞进 `metadata` 的原因：列表页、筛选、上传校验都按文档维度走 SQL，JSONB 过滤会让 UI 与对账都变慢且难索引。
   - 等价兼容做法：用 `ext in (png,jpg,jpeg,webp,gif)` 判图，**但不可靠**（同名伪造、以及未来 PDF 页图），建议显式列。
2. 迁移文件 `migrations/015_knowledge_modality.sql`：仅 `ADD COLUMN ... DEFAULT 'text'` + `CREATE INDEX IF NOT EXISTS`。PG16 带默认值的加列是元数据操作，存量行无需回填，幂等迁移框架逐文件只执行一次 —— [pg_event_store.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/pg_event_store.py#L49-L75)。

**P1（做图像向量时）**

3. `vector_spaces.domain = 'knowledge_image'`：无需改表，但 `EmbeddingSpaceService` 需要把 `domain` 参数化（`list_spaces` / `active_space` / `start_build` 三处），并让构建源包含图片文档（否则 `existing - expected` 会把图片向量当残留删掉）。
4. 可选 `knowledge_document_media(doc_id, order, ast_id, width, height, page_no, caption_model)`：只在需要"一份文档多张图 / PDF 分页图"时才建。**P0 不建**——单图场景 `knowledge_documents.asset_id` 已够。

### 3.3 需要新增/改动的接口

| 接口 | 改动 |
|---|---|
| `POST /files` | 支持表单 `library_id`（图片才需要），返回值加 `modality` |
| `POST /knowledge/files` | 接受图片：同样走 caption + `KnowledgeBase.ingest(extra_metadata=...)`，或在内部复用同一支路 |
| `GET /knowledge/files` | 返回 `modality`、`asset_id`（前端按模态渲染缩略图） |
| `GET /knowledge/files/{doc_id}` | 同上；图片额外给 `asset_url` |
| `knowledge_search` 结果 | 头行加 `模态=图片` 与 `ast_id`；**是否把图片真正送给模型**是独立决策（见 3.4） |
| `retrieve()` | 加可选 `modalities` 形参；逐库方案加 `retrieval.image_vector: bool`（默认 false） |
| 新工具（P1） | `knowledge_image(doc_id/ast_id)`：返回图片或经 vision 回答，**必须带库授权 + scope 判定** |

### 3.4 图片能不能"给模型看"

现状不能：
- `knowledge_search` 后端只拼文本块 —— [main.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/main.py#L692-L703)。
- `look_image` 的越权守卫要求该资产"在本会话事件流里被引用过" —— [imagelook.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/tools/imagelook.py#L63-L79)。知识库图片的 `ast_id` 来自上传（`source="knowledge_image"`），永远不会出现在会话事件里，因此**必然被拒**。

这是一条独立的产品决策：让模型"看原图"意味着知识检索结果要能触发一次 vision 调用（成本 + 延迟 + 注入风险），而不是只有 caption。建议 P0 **只给用户看**（前端用 `ast_id` 渲染），模型仍读 caption；P1 再开"按需看图"工具，并限定 `library_id` 已授权。

---

## 4. 库级 AI 访问权限（问题 3）

### 4.1 落到现有机制的映射

| 面 | 判定依据 | 是否需改 |
|---|---|---|
| `knowledge_search` 显式 `library_id` | `access.is_authorised(library_id)` | 不需要 |
| `knowledge_search` 未指定库 | `sorted(access.authorised_ids())`，空集直接返回"无结果" | 不需要 |
| `knowledge_read` | 先 `store.get(doc_id)` 取 `library_id` 再判定 | 不需要 |
| 聊天里"选中库"注入 | `_library_authorised` + `_gate_pending` | 不需要 |
| 大文件 `file_search` | 每 doc 查 `library_id`，会话附件豁免 | 不需要 |
| **图片条目** | 同上，但**前提是文档行有正确的 `library_id`** | **需要**：上传路径要能指定库 |

结论：**授权模型本身已经够用，是"数据没带上库归属"**。图片只要落进正确的 `library_id`，现有全部判定点自动生效；`/assets/{ast_id}` 是用户侧读面（单用户 + 单一 API token），不属于"AI 访问"范围，无须按库鉴权。

### 4.2 "默认关闭"是否符合现状

**部分符合，需要澄清口径**：

- 新出现的库：`NEW_LIBRARY_AI_ACCESS = False`，不在记录里 = 未授权 —— [access.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/access.py#L45-L46)。
- **但首次初始化**会把"当时目录里的全部库"整体写为已授权（`updated_by='init'`）—— [access.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/knowledge/access.py#L278-L304)。

所以：

- 老用户升级后新建的图片库 → 默认关闭，符合预期。
- 图片若进 `default` 库 → 继承 `default` 的开关（首次初始化时通常是**开**），也就是**图片默认可被模型读到**。
- 这不算 bug，但和"新建/新上传默认不授权"的文档表述存在张力（[features.md](file:///workspace/MyAIAssistant-mbj5cvkd/docs/features.md#L21-L26)）。**建议在方案里显式写清：图片沿用所属库的开关，不另设模态级开关**；若产品要求"图片默认更严格"，那是新语义，需要单独的库（例如 `images`）而不是改 `default`。

---

## 5. 文件类型边界与错误码（问题 4）

### 5.1 现状矩阵

| 入口 | 允许 | 拒绝与码 |
|---|---|---|
| `POST /files` 图片 | png/jpg/jpeg/webp/gif（魔数优先） | 415 非图片字节；413 >10MB；503 vision 缺席；400 caption 失败/空白 |
| `POST /files` 其余 | **无白名单** | 仅 413（>20MB） |
| `POST /knowledge/files` | txt/md/markdown/pdf | 415 `unsupported`；422 `empty_text`/`parse_failed`；503 `asset_store_missing`/`storage_failed`/`pg_failed`；400 `invalid_library`；413 |
| `POST /audio` | wav/mp3/m4a | 仅对话语音入站，**不是知识库入口** |

### 5.2 必须修的缺陷

`POST /files` 对非图片字节一律 `file_parser.parse` → `_parse_text`（UTF-8 解码 + `errors="replace"`）—— [file_parser.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/file_parser.py#L79-L84)、[file_parser.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/file_parser.py#L168-L182)。后果：

- `mp3/mp4/zip/docx` 会变成一大段替换字符与乱码，**非空**，于是被切块、嵌入、进入检索。用户看到"检索命中一段乱码"，且已消耗 embedding 费用与向量空间。
- 这是当前就能发生的污染，与是否做多模态无关。

### 5.3 建议的类型策略与错误码

**统一原则**：先按魔数判"是不是音视频/压缩包"，再按扩展名判"是否受支持的文本类"，最后才解码。

| 场景 | 判定 | HTTP | `error_kind` / 提示 |
|---|---|---|---|
| 音频 | `ID3`/`RIFF....WAVE`/`OggS`/`ftypM4A` | 415 | `unsupported_media`："知识库暂不支持音频文件（.mp3）。请先用语音转写得到文字，再上传文字稿。" |
| 视频 | `ftyp(isom/mp4/… )`、`1A45DFA3`(mkv)、`RIFF....AVI` | 415 | `unsupported_media`："知识库暂不支持视频文件（.mp4）。如需入库，请先转写为文字或截取关键帧文字。" |
| 压缩包/Office | `PK\x03\x04`、`%PDF` 以外二进制 | 415 | `unsupported_type`："暂不支持 .docx/.zip；支持 txt / md / pdf / 图片。" |
| 受支持但无正文 | 纯图 PDF、空文件 | 422 | `empty_text`（保持不变） |
| 图片 caption 失败 | vision 超时/空白 | 400 | 保持现状（`/files`），或对齐 `/knowledge/files` 的 422 |
| 过大 | — | 413 | 保持 |

落地成本很低：魔数嗅探已有现成写法（`sniff_image_ext`）—— [assets.py](file:///workspace/MyAIAssistant-mbj5cvkd/src/storage/assets.py#L364-L371)，照同样形态加 `sniff_av_ext`，零新依赖，`/files` 与 `/knowledge/files` 共用一个校验函数。前端可在选择文件时预过滤，但服务端必须兜底。

---

## 6. 最小可行方案与分期（问题 5）

### P0：把"图片属于某个库"这件事做对（不引入任何新向量）

1. `knowledge_documents.modality`（迁移 015）+ 上传/列表/详情返回该字段。
2. 图片入口支持 `library_id`（`/files` 加表单字段，或让 `/knowledge/files` 接收图片并复用 `_ingest_kb_image` 的 caption 支路）。
3. 统一类型校验：`/files` 增加音视频/二进制拦截，`/files` 与 `/knowledge/files` 共用白名单与错误码。
4. 把 `ast_id` 暴露到文档详情与检索结果头行，前端可渲染缩略图；`GET /assets/{ast_id}` 已可直接用。
5. 补测试：授权 × 模态矩阵（图片在已授权/未授权库 → `knowledge_search` 命中/不命中）、类型拦截矩阵、`library_id` 缺省回落。

**这一期不改生成与检索语义**：模型仍然只读 caption，行为可预测，回滚成本为零。

### P1：图像向量空间（视觉召回）

6. `vector_spaces.domain='knowledge_image'` + `EmbeddingSpaceService` domain 参数化 + 构建源包含图片文档（**必须**，否则重建会删图向量）。
7. 多模态 embedding 客户端（新协议分支：文本 → 文本向量；图片 → 图片向量；同一模型同一空间）。
8. 新增 `PgImageVectorRecaller`：查询用同一模型的文本编码器，只在 `image_vector=true` 的库参与融合；RRF 已有，不新造排序器。
9. 精排策略要分开：文本精排模型看到的是 caption，会把图片系统性压低——建议图片腿直接跳过 LLM 精排，或把 `title + caption` 作为精排输入。

### P2：混合文档与按需看图

10. PDF 内嵌图片抽取（`pypdf` 只能取嵌入的位图，扫描件需渲染器——**这是引入重依赖的决策点，建议单独评估**）。
11. `knowledge_image` 工具：模型按需查看原图，必须带"库已授权 + 文档 modality=image"双判定。
12. 图片重转写（换更好的 vision 模型后重算 caption 与向量）、感知哈希去重。

---

## 7. 风险清单

| # | 风险 | 影响 | 应对 |
|---|---|---|---|
| 1 | `POST /files` 无类型白名单 | 音视频/二进制被当文本入库，污染检索、浪费向量 | P0 必做，魔数拦截 |
| 2 | 图片只有 `default` 库归属 | "按库授权"对图片失效；图片默认对模型可读 | P0 打通 `library_id` |
| 3 | 多模态 embedding 无统一协议 | 每家一段适配代码；`EmbeddingClient` 不能直接复用 | 先只接一家；客户端独立成类，不改现有文本客户端 |
| 4 | 自托管红线冲突 | 主服务体积/依赖膨胀，与既有声明矛盾 | 要么走 API，要么显式改口径 + 独立进程 |
| 5 | 空间重建清残留 | 图片向量若不在构建源里，重建即被删 | 构建源改 `iter_chunks + image docs`，并加测试 |
| 6 | 维度/空间混写 | `DimensionMismatchError`、检索结果语义混乱 | 独立 `space_id` + `domain`，禁止跨空间共用一个腿 |
| 7 | 精排压图 | 图片召回被文本精排系统性降权 | 按模态跳过精排或 caption 拼接 |
| 8 | `look_image` 守卫与知识图资产不匹配 | 模型无法查看知识库图片（现状必拒） | P2 单独开工具并补授权判定，不要放宽现有守卫 |
| 9 | 图片外发隐私 | 图片与 caption 发往第三方（与 `REMOTE_EGRESS_NOTICE` 同性质） | 复用既有"构建即外发"提示文案口径 |
| 10 | 图文注入 | 图中文字含指令 | 现有 caption 模板已声明"只转录不执行"且有 guard 标记，保留 |
| 11 | caption 质量即检索上限 | 图表/公式/小字常被漏写，失败即不可检索 | 允许重转写；对关键库给出 caption 预览 |
| 12 | 迁移与客户端兼容 | 列表新增 `modality` 字段 | 纯加字段，客户端按缺省 `text` 处理 |

---

## 8. 需要产品/架构先拍板的两件事

1. **图片归哪个库**：进 `default`（省事，但默认对模型可读）还是独立 `images` 库（默认关闭，符合"新库默认不授权"）。
2. **是否允许本地自托管图像模型**：这决定 P1 的成本结构与依赖面，且与当前"embedding 本地自托管禁止"的红线直接冲突。

这两点不定，P1 的模型选型与配置形态就无法冻结；P0 不受影响，可以先做。
