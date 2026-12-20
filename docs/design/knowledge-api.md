# 知识资料入口契约（A2：合并 `/files` 与 `/knowledge/files`）

> 范围：只覆盖 A2 卡（`docs/design/architecture-backlog.md`）落地范围内的「知识资料入口」——
> 两套路由族的合并方式、资料身份、列表过滤、删除一致性、检索工具合并与兼容窗口。
> 图库、用户自建库、逐库索引进度/重建、逐库 embedding 属于 A9 与 P1+，本文只在
> 「未覆盖」一节标注，不给实现承诺。
> 性质：接口契约（先于实现）。上游依据：`docs/design/knowledge-libraries-architecture.md`
> §2.1/§2.2/§3.11/§4.1/§4.3/§4.7，以及现有实现（`src/adapters/web/__init__.py`、
> `src/knowledge/documents.py`、`src/tools/builtin.py`）。本文不改任何表结构。

## 0. 一句话结论

资料身份从「两套 ID + 两套入口」收敛为**一套身份**：`doc_id`（全局唯一）+ `library_id`（归属库）。
`/knowledge/files` 是主路径；`/files` 保留为 deprecated 的薄适配层，响应键只增不改；
列表与删除在**查询层**按库过滤并排除内置日记库，`file_search` 收敛为
`knowledge_search` 的 `scope=files`。

## 1. 资料身份

| 事实 | 契约 |
|---|---|
| 唯一身份 | `doc_id`（`knowledge_documents.doc_id`，主键） |
| 归属 | `library_id`；缺省 `default` |
| 旧入口的 `kb_id` | 与集合路径的 `doc_id` **同值**（`PgKnowledgeCollections` 以 `doc_id=kb_id` 写入）；继续有效，不重编 |
| 列表条目范围 | 仅 `mode='document'` 的资料（上传/设置页入库）；会话临时件（`scope='session'`）、目录摄取（`mode='ingested'`）、大文件专属域（`mode='file_search'`）不进资料列表 |
| 内置库 | `default`（聊天/上传缺省）、`diary`（日记，资料面**只读**）、`gallery`（A9 预留，当前未实现） |

约定的两个身份字段同时在两个入口出现：

- `POST /knowledge/files` 响应：`doc_id` + `library_id`（现状已有）。
- `POST /files` 响应：`{kb_id, mode}` 不变，**增量**加 `doc_id`（= `kb_id`，小档为 `null`）
  与 `library_id`（聊天上传恒为 `default`）。
- `GET /files/{kb_id}` 响应：`{kb_id, ...}` 不变，**增量**加 `doc_id` 与 `library_id`。

## 2. 路由表（A2 之后）

### 2.1 主路径（`/knowledge/files`）

| 方法 路径 | 请求 | 成功响应 | 错误码 |
|---|---|---|---|
| `GET /knowledge/files` | `?library_id=`、`?q=`、`?status=`、`?limit=`、`?cursor=`（均可选） | `{documents:[Document], count, total, total_bytes, limit, next_cursor}`（游标分页，见 §2.1.1） | 400 `invalid_library`；422 `validation_error`（`limit` 非整数）；503 `pg_failed` |
| `POST /knowledge/files` | multipart `file`、`library_id?` | 201 新资料 / 200 重复（`duplicate:true`），键不变 | 400 `invalid_library`；403 `library_readonly`（`library_id=diary`）；413；415 `unsupported`；422 `empty_text` / `parse_failed`；503 `asset_store_missing` / `storage_failed` / `pg_failed` |
| `GET /knowledge/files/{doc_id}` | — | `Document` + `summary` / `preview` / `chunks[]` | 404；503 |
| `DELETE /knowledge/files/{doc_id}` | — | `{deleted, status:"ok"}` | 403 `library_readonly`（日记文档）；404；503 |

`Document` 对象沿用现状键：`doc_id, filename, library_id, content_type, ext, size,
sha256, asset_id, status, error, created_at, version, chunk_count`。A2 不新增必填键。

UI3 只增键：列表与按库分页（`GET /knowledge/libraries/{id}/files`）都额外返回
`updated_at`（最近一次入库版本的时间；没有版本行时回退 `created_at`，都没有 →
`null`）。它是「内容最后一次入库/更新的时间」，与 `created_at`（首次入库）不同；
旧客户端忽略该键即可，不改变既有键的字面值。

#### 2.1.1 列表分页契约（游标，全量返回已下线）

`GET /knowledge/files` **不再有「一次拉全库」的形态**：每次最多返回 `limit` 条，
其余靠 `next_cursor` 继续取，直到 `next_cursor` 为 `null`。

| 请求参数 | 契约 |
|---|---|
| `library_id` | 可选，精确过滤某个逻辑库；缺省 = 全部可展示库（不含日记与图库）。非法标识 → 400 `invalid_library` |
| `q` | 可选，服务端按文件名（`filename`）与失败原因（`error`）模糊搜索；与分页同时生效，命中范围是整个库，不是已加载页 |
| `status` | 可选，精确过滤 `ready`/`failed` 等状态 |
| `limit` | 可选，缺省 50，收口到 1..200（`0`/负数按 1，超上限按 200）；非整数 → 422 `validation_error` |
| `cursor` | 可选，上一页响应的 `next_cursor` **原样回传**；不透明、客户端不得解析。空/被手改/无法解码 → 按「从第一页开始」降级（不报 5xx） |

| 响应键 | 含义 |
|---|---|
| `documents` | 当前页的 `Document` 列表（排序 `created_at DESC, doc_id`，全库唯一顺序） |
| `count` | 当前页条数（= `documents.length`，保留旧键名） |
| `total` | **过滤后全库条数**，与 `limit`/`cursor` 无关；搜索态下即命中总数 |
| `total_bytes` | **过滤后全库原件字节合计**（同一批文档的 `size` 之和），与 `limit`/`cursor` 无关；空库为 `0` |
| `limit` | 服务端实际生效的页大小（收口后的值） |
| `next_cursor` | 下一页游标；`null` = 已到最后一页 |

`total_bytes` 的口径与两端原先「对全量列表累加 `size`」完全一致：`size` 在
`knowledge_documents` 为 `NOT NULL`，所以合计恒为真实总和（无「部分条目缺大小」
的半可信状态）；它和 `total` 由**同一条聚合查询、同一组过滤条件**算出，因此按库、
`q`、`status` 筛选时就是筛选后的合计。客户端「知识资料占用」应直接读该字段
（只需要数字时可用 `?limit=1`），不得再对已加载页累加；`cursor`/`limit` 不影响
该值，刷新即反映新增与删除。

翻页语义：游标编码的是上一页最后一条的 `(created_at, doc_id)`，下一页取
`(created_at, doc_id) < 该值`，因此**新增或删除条目不会造成重复或跳项**（不使用
offset，行位移不影响后续页）；代价是「翻页期间新入库的条目」不会出现在本次
向下翻页的后续页里，刷新列表即可看到。`total` 每次都会重算，删除/新增后立即
反映真实条数。桌面端与安卓端的全量拉取改造见
`docs/design/api-contract-audit.md` P1-3（本轮服务端先落地，两端下一轮跟进）。

### 2.2 旧入口（`/files`，deprecated 薄适配层）

| 方法 路径 | 处置 | 与主路径的关系 |
|---|---|---|
| `POST /files` | 保留，OpenAPI `deprecated` | 聊天资料的三档路由（小档待注入 / 中档 scope 集合 / 大档 + `file_search` 域）不变；响应增量带 `doc_id` / `library_id` |
| `GET /files/{kb_id}` | 保留，`deprecated` | 410 语义不变；增量带 `doc_id` / `library_id` |
| `DELETE /files/{kb_id}` | 保留，`deprecated` | 403（会话临时件）语义不变 |
| `POST /files/{kb_id}/promote` | **保留且不废弃** | 会话临时件转长期的唯一入口（确认流） |

> 旧入口与主路径**不双写**：聊天资料走集合路径（`mode` 为 `indexed`/`file_search`），
> 设置页资料走上传路径（`mode='document'`），两条写入管线在 A1 后已同源到
> `knowledge.writes.KnowledgeWrites`，A2 只统一入口与身份，不复制数据。

## 3. 列表过滤规则（服务端查询层）

1. **永久排除日记**：`library_id='diary'` 的资料不出现在 `/knowledge/files` 列表里，
   不依赖前端隐藏。日记只在日记页操作。
2. **按库过滤**：`?library_id=<id>` 精确过滤；`library_id` 非法（空/含路径分隔符/`..`）
   → 400 `invalid_library`；缺省 = 全部可展示库（不含日记与图库）。
3. **只列资料**：`mode='document'`（会话临时件、目录摄取、大文件域不在列表里）。
4. 排序保持现状：`created_at DESC, doc_id`（键集游标的唯一顺序，见 §2.1.1）。
5. **搜索与状态过滤在查询层**：`?q=` 与 `?status=` 与分页条件同一条 SQL 形状生效；
   `total` 与 `documents` 用同一组过滤条件（计数不受游标影响），因此搜索/计数覆盖
   整个库。客户端不得改为「对已加载页本地筛选」。
6. **字节合计同一口径**：`total_bytes` 与 `total` 由同一条聚合查询算出，按库/搜索/
   状态筛选时即筛选后的全库 `size` 之和；客户端「知识资料占用」直接读它，不得对
   已加载页累加。

## 4. 删除一致性

| 场景 | 契约 |
|---|---|
| 删除普通资料 | 删文档行（级联版本/chunk）→ 清全部向量空间的该 `doc_id` 向量 → 原件按引用计数处理（现状不变） |
| 删除日记文档（`library_id='diary'`） | **403 `library_readonly`**。资料面不提供日记删除；日记条目只能经日记页删除原文 |
| 上传到日记库 | 403 `library_readonly`（`C2`：避免非日记文档占用日记命名空间） |

「删了又回来」的根因与关闭方式：日记索引的权威是 `data/diary/*.md` 原文，夜间对账
（`DiaryIndexer.reconcile`）对「正文版本 ≠ 已索引 sha」的日记重建索引——这是正确行为。
过去的可见缺陷是资料面能删掉日记索引行，随后被对账重建。A2 在**写入面（上传）与
删除面（DELETE）都拒绝日记库**，资料列表也不再展示日记，因此不存在「用户删掉 →
又被补偿扫描复活」的路径；对账逻辑本身不改。

## 5. 检索工具合并

| 现状 | A2 之后 |
|---|---|
| `knowledge_search(query, k, library_id)` 检索长期知识库 | 增加 `scope`：`libraries`（默认，行为不变）/ `files`（原 `file_search` 的大文件资料域）；`files` 时可用 `doc_id` 限定单个大文件 |
| `file_search(query, kb_id)` 按需注册的大文件检索 | 保留同名工具与注册时机（大文件入库触发），实现收敛为 `knowledge_search(scope="files", doc_id=kb_id)` 的兼容别名，输出文案不变 |
| 两个工具可能命中同一份大文件 | 由模型在同一次调用里选作用域（`libraries` 或 `files`），不再并行触发两套检索；引用定位格式统一为 `doc_id#seq` |

工具职责边界（写入工具说明）：

- `read_file` / `list_files`：本地白名单目录内的文件（授权子树），不做语义检索。
- `knowledge_search`（`scope=libraries`）：已授权知识库资料的语义检索。
- `knowledge_search`（`scope=files`）/ `file_search`：已入库大文件的定位检索（只在该文件/全部大文件域）。
- `knowledge_read`：按 `doc_id#seq` 续读知识库文档当前版本的相邻片段。

`knowledge_search` 输出格式不变（`[n] 库=… · 文件=… · 位置=doc_id#seq` + 片段）；
`files` 作用域沿用 `file_search` 的既有输出，不新造第二套引用格式。

## 6. 兼容窗口与回退

- **旧客户端**：两端客户端当前只调用 `/knowledge/files*`（桌面 `KnowledgeFilesTable`、
  移动端无资料面），`/files` 零调用。旧入口仍保留至少一个发布周期，不做 410/404 切断；
  响应键只增不改。
- **不兼容（列表分页，第二批）**：`GET /knowledge/files` 取消「一次返回全库」——
  不传 `limit` 也只回前 50 条，必须按 `next_cursor` 翻页。只读 `documents`/`count`
  的旧客户端不会报错，但**只会看到第一页**，且本地对已加载数据做的搜索/计数/字节
  累加不再覆盖全库；新增 `total`/`total_bytes`/`limit`/`next_cursor` 是纯增量键，
  两端的占用数字改读 `total_bytes` 即可与服务端全库口径一致。两端改造见
  `docs/design/api-contract-audit.md` P1-3。上传/详情/删除与数据库结构零变化。
- **破坏性变化（A2 时期）**：无。A2 新增的两处拒绝（上传/删除日记库）只作用于此前会产生错误数据的
  操作，属于修正；日记文档本就该由日记页管理。
- **回退**：删除本项改动即可回到 A1 行为；无表结构变化、无数据迁移、无需回滚脚本。
  已被拒绝的旧数据（曾上传到 `diary` 库的非日记文档）不在本项清理范围，按 A9 库实体化时
  统一处理。

## 7. 未覆盖（留给 A9 与 P1+）

- `GET/POST /knowledge/libraries/{id}/files` 与库 CRUD（P1/P2）。
- 图库条目（`/knowledge/libraries/{id}/items|images`）与 `gallery` 内置库（A9）。
- 逐库索引状态/重建（`.../index`、`.../index/rebuild`）。
- 逐库 embedding 模型覆盖与空间切换。
- 资料的 `offset` 分页、任意排序参数与「全库原件字节合计」聚合：当前只有键集游标
  分页；按库资料端点（`/knowledge/libraries/{id}/files`）与 `/knowledge/files` 共用
  同一套 `limit/cursor`（见 §2.1.1）。

## 8. 验收口径（对应 A2 卡）

1. 同一能力只有一条主路径；`/files` 在 OpenAPI 中 `deprecated` 且 `kb_id === doc_id`。
2. `/knowledge/files` 列表不出现 `library_id='diary'` 的文档（服务端过滤，有单测）。
3. 删除日记文档 → 403；删除普通资料 → 列表/检索/索引同时消失（有单测）。
4. `knowledge_search(scope="files")` 与 `file_search` 行为等价，`knowledge_search` 默认
   作用域与 A1 行为逐字一致。
5. 桌面资料列表可按库过滤，展示字段（名称、库、状态、chunk 数）不变。

---

## 9. A9a 附录：库实体与图库端点（服务端已落地）

> 本节是 A9 服务端阶段（A9a）的增量契约摘录，**完整契约以
> [knowledge-gallery.md](knowledge-gallery.md) 为准**（含 DDL、端点全表、错误码、
> 兼容矩阵、待确认点）。本节只回答「A2 的未覆盖清单现在落地了什么」。
> 文档缺口：A9 卡引用的 `gallery-knowledge-design.md` 与 `knowledge-multimodal-assessment.md`
> 在仓库中不存在，A9a 按 `knowledge-libraries-architecture.md` §3.4/§3.5/§4.4/§4.9
> 与已确认的产品默认落地。

### 9.1 §7「未覆盖」清单的落地状态

| A2 §7 项 | A9a 状态 |
|---|---|
| `GET/POST /knowledge/libraries/{id}/files` 与库 CRUD | **已落地**：`POST/GET/PATCH/DELETE /knowledge/libraries[/{id}]`、`.../restore`、`.../files`（分页 `limit/cursor`、`status`/`q` 过滤） |
| 图库条目与 `gallery` 内置库 | **已落地**：`.../items`、`.../images`、`.../items/batch`、`.../items/{doc_id}`、`.../thumbnail`、相册/标签 CRUD、`.../trash*`、`.../search`、`.../storage` |
| 逐库索引状态/重建 | **已落地**：`GET .../index`、`POST .../index/rebuild`、`GET .../index/jobs/{job_id}`（只重建该库） |
| 逐库 embedding 模型覆盖 | **未开启**（产品决定先「跟随全局」）：响应里 `embedding.inherited=true`、`display="跟随全局"`，`embedding_space_id` 恒 `NULL` |
| 资料分页游标 | **已落地**（库级）：`limit` 默认 50 / 上限 200，游标不透明；`GET /knowledge/files` 旧端点仍保持全量 |

### 9.2 身份与归属（不变）

- 身份仍是 `doc_id` + `library_id`；图库条目同样走 `doc_id`（`document_id(sha256, library_id)` 派生），
  文档行 `modality='image'`，正文 = 画面描述（caption），额外元信息在
  `knowledge_gallery_items` 侧表（`asset_id`/宽高/备注/相册/来源/`deleted_at`）。
- 旧入口继续有效：`/knowledge/files`、`/files` 族一个不删；`kb_id === doc_id` 不变。

### 9.3 A2 §3「列表过滤规则」的扩展

1. 永久排除日记（不变）。
2. **新增**：排除图库条目（`library_id='gallery'`）——只在 `?library_id=gallery` 显式过滤时返回。
3. 新端点 `GET /knowledge/libraries/{id}/files` 是**库作用域**列表：只看该库，`library_id=diary` 返回 403。

### 9.4 A2 §4「删除一致性」的扩展

| 场景 | A9a 契约 |
|---|---|
| 删除文本资料（`/knowledge/libraries/{id}/files/{doc_id}`） | 硬删除（与 `/knowledge/files` 一致）：文档行 + 切片 + 全空间向量 + 原件引用计数 |
| 删除图库条目（`DELETE .../items/{doc_id}`） | **软删除**：进「最近删除」30 天，文档标 `status='deleted'` 且**向量即时摘除**（检索立刻不可见），`deleted_at` 记录时刻 |
| 恢复图库条目 | `status='ready'`、`deleted_at=NULL`，随后对该库补嵌（`index.state` 可能短暂为 `partial`） |
| 到期/清空最近删除 | 真删文档行（级联切片/侧表）+ 向量；原件按引用计数移交资产 trash（不物理删除） |
| 删库 | 软删除（`status='archived'`），文档/切片/向量/原件全保留；尽力关闭 `ai_access`；可 `POST .../restore` |

### 9.5 错误码增量（与既有风格一致，`error` 为稳定码）

| HTTP | `error` | 场景 |
|---|---|---|
| 400 | `library_type_mismatch` | 图库拒收文本资料 / 文本库拒收图片条目 |
| 400 | `confirm_required` | 删库、清空最近删除缺显式确认 |
| 400 | `invalid_name` / `invalid_type` / `invalid_description` / `invalid_action` / `invalid_doc_ids` / `invalid_album` / `invalid_tags` / `invalid_query` / `invalid_note` | 入参校验 |
| 403 | `library_builtin_protected` | 删除内置库、改内置库类型 |
| 403 | `library_readonly` | `diary` 库的写面与库级列表（沿用 A2 的码） |
| 404 | `library_not_found` / `document_not_found` / `item_not_found` / `album_not_found` / `tag_not_found` / `job_not_found` / `asset_not_found` | 不存在 |
| 409 | `library_revision_conflict`（带 `current_revision`） / `library_type_change_requires_rebuild` / `library_already_archived` / `library_not_archived` / `library_archived` / `library_exists` / `item_exists` / `album_exists` / `tag_exists` / `index_job_running` / `document_indexing` | 状态冲突 |
| 415 | `unsupported_media`（「暂不支持音视频，请先转成文字或图片」） / `unsupported_media_type` | 音视频 / 非图片 |
| 422 | `caption_empty` | 画面描述为空或转写失败（图库入库的唯一前置） |
| 503 | `catalog_unavailable` / `embedding_unavailable` / `vision_unavailable` / `asset_store_missing` / `storage_failed` / `pg_failed` / `library_access_unavailable` | 依赖缺席（声明式） |

### 9.6 兼容矩阵（一句话版）

`/knowledge/libraries` 只增键；`/knowledge/files*` 与 `/files*` 一个不删，只新增
「音视频 415」与「图库拒收文本 400」两条修正型拒绝；`/knowledge/access*` 目录多出内置
`gallery`（`ai_access=false`）。破坏性变化：无。

### 9.7 客户端可开工的端点（A9b 起）

1. 库管理页：`GET /knowledge/libraries`（含 `type`/`builtin`/`status`/`embedding`）、
   `POST/PATCH/DELETE`、`.../restore`、`GET .../index`、`POST .../index/rebuild`。
2. 图库页（安卓从对话右上角进）：`GET .../items`（相册/标签/关键词过滤 + 游标）、
   `POST .../images`、`POST .../items`（收藏）、`PATCH/DELETE .../items/{doc_id}`、
   `POST .../items/batch`、相册/标签 CRUD、`GET .../trash*`、`GET .../search`、
   `GET .../storage`、`GET .../items/{doc_id}/thumbnail`（302，客户端可直接
   `<img src>`，需带 `?token=` 或走已登录的 fetch）。
3. 文本库资料页：`GET .../files`（游标分页）、`POST .../files`、`DELETE .../files/{doc_id}`。
