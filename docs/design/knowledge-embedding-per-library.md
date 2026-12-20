# 每库独立 embedding 模型：向量集合组织调研与设计

> 基线：`main` = `23a06f5`（merge: 知识资料列表三端分页）。
> 性质：**只读设计调研**，不改 `src/` / `frontend/` / `mobile/`，不提交、不推送。
> 前提（用户已拍板）：允许每个知识库使用不同 embedding 模型，文字库与图片库可分开配置。
> 本文回答：向量集合怎么组织（每库单独 collection/表/分区，还是共享一张表按
> `library_id + 模型` 过滤），以及不同维度、不同索引、跨库检索、单库重建与删除、
> 迁移和成本分别怎么处理。结论均来自仓库现有实现（§1、§8）与公开文档（§2）。

---

## 0. 结论摘要

1. **不采用「每库一张表 / 一个 collection」**。推荐沿用现有结构：**一张
   `knowledge_chunk_vectors` 表 + `space_id` 分区**；库不直接绑定模型，而是绑定
   **向量空间**（空间 = provider/model/dimensions/metric/normalization/
   preprocess_version 的确定性身份）。同模型的多库共享同一空间，省存储、省重建。
2. **表结构已具备承载能力**：`knowledge_libraries.embedding_space_id`、
   `knowledge_chunk_vectors` 与 `vector_spaces` 表族在迁移 005/015 已存在，当前只是**恒为 NULL、
   显示「跟随全局」**（[service.py](../../src/knowledge/catalog/service.py#L277-L295)）。
   因此本设计是「把已有钩子接上」，不是推倒重来。
3. **真正要改的是「空间生命周期」而不是「表的形状」**：现在正常路径只允许一个
   knowledge 域 `active` 空间（`switch()` 会把其他 active 归档，[pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L942-L960)），
   而逐库绑定要求**多个空间同时可写、可查**。需要引入「默认空间」显式标记，
   并让 `active` 从「唯一」变成「可用/可写」。
4. **不同维度可以共存于同一张表**：pgvector 的 `vector` 列（不写 `vector(n)`）允许
   逐行不同维度；本项目正是这一形态，维度由 Python 侧按空间校验
   （[pg_vector_store.py](../../src/storage/pg_vector_store.py#L287-L292)）。
   代价是 **ANN 索引必须按空间（维度）建表达式 + 部分索引**，不能一条索引覆盖全部。
5. **跨库检索只能「按空间分组、各组比排名、RRF 融合」**：不同模型的余弦相似度
   不可比；现有 `RetrievalPipeline` 以 RRF（基于排名）融合，天然适配
   （[retrieve_pg.py](../../src/knowledge/retrieve_pg.py#L338-L366)）。
6. **零数据迁移**：`embedding_space_id IS NULL` 继续表示「跟随默认空间」，现有向量
   原样留在当前默认空间；只有用户显式给某库换模型时，才对**该库**做一次重建。
7. **两个待产品确认项不自行决定**：图库入口位置、删库是否物理删原件（§6）。

---

## 1. 现状与约束

### 1.1 库实体与内置库

`knowledge_libraries` 是库元信息的唯一权威（迁移 015），关键列：

```sql
library_id TEXT PRIMARY KEY,
type TEXT CHECK (type IN ('text','image','mixed')),
builtin TEXT CHECK (builtin IN ('default','diary','gallery')),
source_kind TEXT CHECK (source_kind IN ('upload','diary','gallery','directory','chat_upload')),
embedding_space_id TEXT REFERENCES vector_spaces(space_id),  -- 已存在，当前恒 NULL
status TEXT CHECK (status IN ('active','indexing','error','archived')),
revision INTEGER, settings JSONB, archived_at TIMESTAMPTZ
```

证据：[015_knowledge_libraries.sql](../../migrations/015_knowledge_libraries.sql#L11-L34)。

内置库三个，均不可删除、类型不可改（[common/library.py](../../src/common/library.py#L14-L31)）：

| 库 | `library_id` | 类型 | 正文来源 | 当前 embedding |
|---|---|---|---|---|
| 默认知识库 | `default` | text | 聊天上传与未指定库的资料 | 跟随全局 active 空间 |
| 日记 | `diary` | text | `data/diary/*.md` 原文，资料面只读 | 跟随全局 active 空间（索引器构造时解析） |
| 图库 | `gallery` | image | **画面描述（caption）文本**，原件只存 `asset_id` | 跟随全局 active 空间 |

图库不是图像向量：条目正文是 vision 生成的 caption，走同一套切块与 embedding
（[gallery/service.py](../../src/knowledge/gallery/service.py#L137-L207)）。
因此「图片库单独配置模型」在本设计里指**给 caption 文本换模型**，不等于支持以图搜图。

除内置库外，目录库（`knowledge.ingest` 白名单子目录）与历史自建库/聊天上传库由
「库表 ∪ 配置方案 ∪ 摄取登记表 ∪ PG 事实」并集出现在列表里
（[service.py](../../src/knowledge/catalog/service.py#L102-L157)）。

### 1.2 文档、切片与向量表

| 表 | 关键列 | 语义 |
|---|---|---|
| `knowledge_documents` | `doc_id` PK、`library_id`、`scope`、`mode`、`modality`、`sha256` | 文档身份唯一权威；同库同 sha 唯一（日记除外） |
| `knowledge_document_versions` | `(doc_id, version)`、`text`、`chunk_count` | 提取文本版本 |
| `knowledge_chunks` | `(doc_id, version, seq)`、`text`、`metadata` | 确定性切片 |
| `vector_spaces` | `space_id` PK、`provider/model/dimensions/metric/normalization/preprocess_version`、`status`、`domain` | embedding 身份空间；`space_id` 由身份元组 sha256 派生 |
| `knowledge_chunk_vectors` | `(space_id, chunk_key)` PK、`doc_id/version/seq`、`text`、`metadata`、`embedding vector` | 向量；**无外键**，删除需显式清 |
| `vector_space_jobs` | 全局构建/重试作业 | 按空间 |
| `knowledge_index_jobs` | `library_id`、`space_id`、`mode`、`processed/total` | 逐库重建作业（已带 `space_id`） |

证据：[004_knowledge.sql](../../migrations/004_knowledge.sql#L1-L55)、
[005_pgvector.sql](../../migrations/005_pgvector.sql#L1-L34)、
[015](../../migrations/015_knowledge_libraries.sql#L36-L51)。

两条与「每库不同模型」直接相关的既有事实：

- **向量表没有 `library_id` 列**，库归属靠 `JOIN knowledge_documents` 得到
  （[pg_vector_store.py](../../src/storage/pg_vector_store.py#L418-L434)）。
- **`embedding` 无维度约束**（类型是 `vector` 而不是 `vector(n)`），维度在写入/查询时
  由 Python 逐次校验（[pg_vector_store.py](../../src/storage/pg_vector_store.py#L287-L292)、
  [pg_vector_store.py](../../src/storage/pg_vector_store.py#L203-L240)）。

### 1.3 写入与补嵌链路

上传本身**不直接调用 embedding**，向量由四条补嵌入口写进当前 active 空间：

| 入口 | 写文档/切片 | 何时补嵌 | 写入空间 |
|---|---|---|---|
| `POST /knowledge/files`（设置页资料） | `PGKnowledgeStore.ingest`（[documents.py](../../src/knowledge/documents.py#L143-L310)） | 启动增量 `reindex()`、空间构建、逐库重建 | 解析出的 active/默认空间 |
| `POST /files`（聊天资料，集合路径） | `PgKnowledgeCollections` | `set_reindex_hook(knowledge_retriever.reindex)`（[main.py](../../src/main.py#L2724)） | 同上 |
| 图库条目 | `GalleryService` + 同一四表写入管线 | 入库后 `reindex(library_id)`（[gallery/service.py](../../src/knowledge/gallery/service.py#L206-L217)） | 同上 |
| 日记 | `DiaryIndexer` 直写四表 | 保存后同步嵌入；夜间对账 | 构造时解析出的 active 空间（[diary/index.py](../../src/diary/index.py#L38-L67)） |

四表 DML 已收敛到唯一管线 `KnowledgeWrites`（[writes.py](../../src/knowledge/writes.py#L1-L16)），
其中 `write_vectors` 按 `space_id` 写入、`delete_documents` **跨所有空间**删除
（[writes.py](../../src/knowledge/writes.py#L300-L336)）。

### 1.4 检索链路

```
BM25 腿（PgBM25Recaller）：遍历 ready 文档当前版本 chunk，按 library_ids 过滤
向量腿（PgVectorRecaller）：query 现嵌 → PgVectorStore.search（space_id 固定）
        ↓                      ↓
        └──── RetrievalPipeline（RRF，按排名融合）────┘
                       ↓
              RerankGate（可选；失败/关闭回退融合序）
```

- 单库查询用该库 `LibraryPlan`；多库方案一致时复用，否则回退全局默认
  （[retrieve_pg.py](../../src/knowledge/retrieve_pg.py#L213-L226)）。
- 向量腿只持有一个 vector store（active 空间），`library_id` 只是 SQL 过滤条件
  （[retrieve_pg.py](../../src/knowledge/retrieve_pg.py#L105-L153)）。
- `file_search`/`scope=files` 走 `PgKnowledgeCollections.query_collection`，**只有
  BM25，没有向量腿**（[pg_collections.py](../../src/knowledge/pg_collections.py#L486-L514)）。

### 1.5 现状约束清单（改造必须正面处理的点）

| 编号 | 约束（代码事实） | 证据 | 对逐库模型的影响 |
|---|---|---|---|
| C1 | 知识域正常路径只有一个 `active` 空间：`switch()` 把其他 knowledge active 全部归档 | [pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L942-L960) | 逐库绑定需要**多个空间同时可写可查**，`active` 的唯一性语义要改 |
| C2 | `ready` 状态只读，只有 `building/active` 可写 | [pg_vector_store.py](../../src/storage/pg_vector_store.py#L28-L34)、[pg_vector_store.py](../../src/storage/pg_vector_store.py#L280-L285) | 被绑定的空间必须是 `active`，否则上传补嵌写不进去 |
| C3 | `metric` / `normalization` / `preprocess_version` 只参与身份派生，**查询恒用余弦** `<=>`，写入也不做归一化 | [pg_vector_store.py](../../src/storage/pg_vector_store.py#L82-L95)、[pg_vector_store.py](../../src/storage/pg_vector_store.py#L418-L434) | 分模型后仍应统一 cosine；非 cosine 空间必须拒绝或补算子 |
| C4 | 库里**没有任何 ANN 索引**（迁移与代码均无 `hnsw/ivfflat`） | [005_pgvector.sql](../../migrations/005_pgvector.sql) 全文 | 多维度共存目前靠全表精确扫描；上量后需按空间建索引 |
| C5 | 维度由 Python 校验，DB 列不约束 | 同 C2 证据 | 同表混维度可行，但索引必须按空间表达式建 |
| C6 | 库视图、索引状态、重建作业、暂停闸都只认「一个 active 空间」 | [service.py](../../src/knowledge/catalog/service.py#L277-L333)、[service.py](../../src/knowledge/catalog/service.py#L335-L359)、[main.py](../../src/main.py#L2939-L2967) | 全部要改成「先解析库的有效空间」 |
| C7 | 暂停闸 `active_pause()` 只看 active 空间 | [pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L255-L267) | 逐库后要按空间判断暂停（暂停表本身已按 `space_id` 存） |
| C8 | 启动补嵌、上传钩子、逐库重建共用一个检索器/一个 store | [main.py](../../src/main.py#L487-L503) | 重建要能指定「哪个库 → 哪个空间」 |
| C9 | 备份按 `information_schema` 全列导出，恢复先 migrations 再 COPY | [joint_backup.py](../../src/storage/joint_backup.py#L339-L430) | 新增列进备份没问题；**旧包**恢复后新列取默认值，需要启动自愈 |
| C10 | 迁移 015 的 `embedding_space_id` 外键无 `ON DELETE` 动作 | [015](../../migrations/015_knowledge_libraries.sql#L19) | 被绑定的空间不能直接删（删除会报外键冲突），天然保护 |

---

## 2. 业界做法对照

### 2.1 对照表

| 系统 | 隔离单位 | 做法要点 | 适用条件 | 来源 |
|---|---|---|---|---|
| **Qdrant** | collection 内 payload / 独立 shard / 独立 collection 三档 | 大量小租户、向量配置相同 → **一个 collection + `tenant` payload 字段 + `is_tenant` 索引**；只有「需要不同向量配置（维度/度量）或 collection 级权限」的小部分租户才拆独立 collection | 租户多、配置同构 | [Choose a Multitenancy Design](https://qdrant.tech/documentation/deploy-and-scale/multitenant-search/) |
| **Weaviate** | collection 内 tenant（每 tenant 一个 shard，独立向量索引） | 多租户是**同一个 collection 内的隔离**，schema 与向量配置共享；每租户独立倒排/向量索引，删除快且不影响他人 | 需要强隔离但配置一致 | [Multi-tenancy operations](https://docs.weaviate.io/weaviate/manage-collections/multi-tenancy) |
| **Pinecone** | index（固定维度/度量）+ namespace 分区 | **维度与度量在 index 创建时固定**；同一 index 内用 namespace 做租户/数据分区，读写都指向单个 namespace | 维度一致、需按租户加速 | [Index data overview](https://docs.pinecone.io/guides/index-data/indexing-overview) |
| **Chroma** | collection | collection 是配置单元：HNSW 参数与 **embedding function 属于 collection 配置**；**首批向量写入后 collection 锁定维度**，换维度只能换 collection | 每个知识库/数据集一个 collection | [Configure Collections](https://docs.trychroma.com/docs/collections/configure)、[Cookbook FAQ](https://cookbook.chromadb.dev/faq/) |
| **Milvus** | collection + partition / partition key | 单 collection 用 partition key 做哈希分区（手动分区上限 1024）；分区是**检索范围优化**，不改变向量维度约束 | 租户量可控、单集合 | [Use Partition Key](https://milvus.io/docs/use-partition-key.md) |
| **pgvector（Postgres）** | 表 + 表达式/部分索引 | `vector` 不写维度即可**同列存不同维度**；但**只能对相同维度的行建索引**：`CREATE INDEX ... USING hnsw ((embedding::vector(3)) vector_l2_ops) WHERE (model_id = 123)` | 想用一张表承载多模型 | [pgvector README FAQ](https://github.com/pgvector/pgvector#can-i-store-vectors-with-different-dimensions-in-the-same-column) |
| **Open WebUI（同类自部署助手）** | collection（混合粒度） | 向量适配器按 `collection_name` 操作，collection 固定 `hnsw:space=cosine`；代码里同时存在**文件级** `file-{file.id}` collection 与共享的 `KNOWLEDGE_BASES_COLLECTION`，说明同类产品也不是一律「每库一个 collection」 | 删除粒度与嵌入配置共同决定 | [chroma.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/retrieval/vector/dbs/chroma.py)、[knowledge.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/routers/knowledge.py) |

### 2.2 三条共性结论

1. **「隔离」有两层**：物理隔离（独立 collection/表/分片）解决的是**配置不同、
   权限不同、生命周期独立、规模极大**；逻辑隔离（payload/namespace/space_id）
   解决的是**同构数据、多租户、按范围过滤**。选择依据是「向量配置是否一致」与
   「是否需要独立运维边界」，不是「数据属于谁」本身。
2. **向量配置（维度/度量/embedding 函数）是硬边界**：Chroma 锁维度、Pinecone 在
   index 层固定维度、Qdrant 明确说「配置不同才拆 collection」、pgvector 要求索引
   按维度分组。换模型 = 换一个「配置单元」，但**配置单元不等于业务库**。
3. **ANN 索引必须与维度绑定**：pgvector 的 FAQ 给出唯一可行形态——表达式索引
   （`embedding::vector(N)`）+ 部分索引（`WHERE model_id = ...`）。这正是「共享表
   + 每空间一条索引」的做法。

### 2.3 映射到本项目

- 本项目是**单用户自部署**、库数量在「个位数到几十」量级、没有 per-library 权限
  体系，且 PG 是唯一权威、备份/恢复按表 COPY。物理隔离（每库一张表）带来的运维
  与备份成本，换不到相应收益。
- 真正会因库而异的只有**模型身份**。因此最小且正确的隔离单位是**向量空间**
  （`space_id`），不是 `library_id`：同模型多库共享空间，换模型才换空间。
- 这与 Qdrant「配置相同 → 共享集合」、pgvector「同表 + 按维度/空间建部分索引」
  一致；与 Chroma/Pinecone「配置单元固定维度」的要求也不冲突，因为每个空间就是
  一个固定维度单元。

---

## 3. 方案对比与推荐

### 3.1 三个候选

| 方案 | 形态 | 说明 |
|---|---|---|
| **A（推荐）共享表 + space 分区** | 保持 `knowledge_chunk_vectors(space_id, chunk_key)`；库绑定 `space_id`，`NULL` = 跟随默认空间 | 现状结构；每个空间一个固定维度，向量按空间隔离 |
| B 每库一张表 / collection | `knowledge_vectors_<library_id>` 动态建表（或 collection） | 库级物理隔离，库维度各自固定 |
| C 每空间一张表 | `knowledge_vectors_<space_id>`（按模型身份分表） | 配置单元物理隔离，库仍绑定空间 |

### 3.2 对比

| 维度 | A 共享表 + space_id | B 每库一表 | C 每空间一表 |
|---|---|---|---|
| 不同维度共存 | 支持（`vector` 无维度约束 + 每空间校验） | 支持（每表 `vector(n)`） | 支持（每表 `vector(n)`） |
| ANN 索引 | 每空间一条 `partial + expression` 索引 | 每库一条普通索引 | 每空间一条普通索引 |
| 跨库检索 | 同一 SQL 多 `space_id` 分组查询；RRF 融合 | 每库一条 SQL（表名拼接），跨库要 N 次查询 | 每空间一条 SQL，同 A 但按表路由 |
| 单库重建 | `DELETE/INSERT ... WHERE space_id=? AND doc_id IN (...)` | 只碰该库表，天然隔离 | 只碰该空间表 |
| 单库删除 | 删文档行 + 跨空间清该 doc 向量（现有 `delete_documents`） | 删行 + 删该库表数据 | 同 A |
| 迁移成本 | **零**（现状即 A） | 需按库建表、回填历史向量、改全部读写 SQL | 需按空间建表、回填、改 SQL |
| 备份/恢复 | 一张表，现有 `joint_backup` 直接覆盖 | N 张动态表，备份清单/校验要动态枚举 | 表数随模型数增长，清单同 B |
| 库数量增长 | 表规模随「文档×空间」增长 | 表数随库增长（DDL 膨胀） | 表数随模型数增长（可控） |
| 事务原子性 | 文档/切片/向量可同事务（同一张表） | 跨表事务仍可，但 DDL 与业务耦合 | 同 B |
| 契约稳定性 | 不改表名、不改既有 SQL 形状 | 表名成为契约（API/备份/脚本都要知道） | 表名成为运维事实 |
| 运维复杂度 | 低 | 高（建/删库要 DDL，权限、迁移、清理都要动态化） | 中 |
| 适用规模 | 单用户、几十库、百万级向量以内 | 多租户 SaaS、库级独立扩容 | 多模型、单模型数据量极大 |

### 3.3 推荐：方案 A

理由（按优先级）：

1. **与现状一致，改造成本最低**：表、空间身份、维度校验、跨空间删除、备份恢复都
   已经按 A 写好（§1.2、§1.3）；改 B/C 等于重做存储层与备份，违背「存量改造、
   不推倒重来」的团队方向。
2. **正确性边界清楚**：空间是「向量配置单元」，与业界「配置不同才隔离」一致；
   库与空间多对一，同模型多库共享，避免同一份 chunk 被重复嵌 N 次。
3. **删除语义已经安全**：文档删除跨所有空间清向量（[writes.py](../../src/knowledge/writes.py#L328-L336)），
   不会因多空间残留「幽灵向量」；删库为硬删除并清理所有空间的向量与原件（不可恢复）。
4. **备份/恢复不动**：`joint_backup` 已包含 `vector_spaces`、`knowledge_libraries`、
   `knowledge_chunk_vectors`、`knowledge_index_jobs`（[joint_backup.py](../../src/storage/joint_backup.py#L49-L80)）。
5. **索引可渐进**：当前无 ANN 索引也能用（精确扫描）；上量后按空间加部分索引即可，
   不需要改应用读写路径。

**不推荐 B 的核心理由**：库是业务实体，会频繁增删改名；让它成为物理表名，会把
DDL、备份清单、恢复顺序、权限都绑到业务动作上。本项目单用户、库数量有限，收益
不足。**不推荐 C 的理由**：比 A 只多了「每空间独立索引/独立清理」的便利，但引入
动态表名与备份枚举；等单空间向量到千万级、需要独立 VACUUM/扩容时再评估（可作为
A 的未来演进，不影响本设计契约）。

### 3.4 推荐方案的落地形态

#### 3.4.1 绑定语义

- `knowledge_libraries.embedding_space_id`：`NULL` = 跟随**默认空间**；非空 = 使用
  该空间。外键已存在，被绑定的空间不可被误删（C10）。
- 空间状态：`active` = 可用/可写（默认空间与被绑定空间都应为 `active`）；
  `ready` = 构建完成但未启用（保留现有语义）；`archived` = 只读保留。
- **默认空间**需要显式标记（现在靠「最新 active」隐式推断，多 active 后会歧义）：
  迁移 017 给 `vector_spaces` 加 `is_default BOOLEAN NOT NULL DEFAULT false`，
  并对 `domain='knowledge' AND is_default` 建部分唯一索引。`load_active_space()`
  改为先读默认标记，读不到再回退「最新 active」（兼容旧库/旧备份，见 §5.4）。

> 备选（零 schema 变更）：把内置 `default` 库的 `embedding_space_id` 当作默认指针，
> 其余 `NULL` 继承它。缺点是「默认空间」寄生在业务库行上、语义不直观，且 `switch`
> 要写库行。本文推荐显式列，理由是可审计、可唯一约束。

#### 3.4.2 多空间同时可用

- `switch(space_id)` 语义收窄为「切换**默认空间**」：只改 `is_default` 标记；旧默认
  空间仅在没有库绑定时归档，否则保留为 `active`（否则绑定库会写不进去）。
- 新增「绑定库保护」：任何会归档空间的操作（switch、空间清理）必须先检查
  `knowledge_libraries.embedding_space_id`，命中则 409 `space_in_use`。
- `PgKnowledgeRetriever` 从「一个 store」改为「空间 → store 的解析器」：
  按库解析有效空间，懒加载并缓存 `PgVectorStore`（`EmbeddingSpaceService.vector_store`
  已支持按 space_id 取 store 并缓存，[pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L409-L434)）。
- 暂停闸从「active 空间」改为「本次涉及的每个空间」：`vector_space_pauses` 已按
  `space_id` 存（迁移 016），查询面只需按空间取。

#### 3.4.3 有效空间解析（唯一入口）

新增一个只读解析函数（设计，不落地代码）：

```
effective_space(library_id) =
    knowledge_libraries[library_id].embedding_space_id
    ?? default_space(domain='knowledge')
```

所有读写面（库视图、索引状态、重建、上传补嵌、检索）都只经这一个函数取空间，
避免出现「有的地方看库绑定、有的地方看 active」的双口径。

### 3.5 不同维度怎么处理

1. **存储**：继续用无维度约束的 `vector` 列。空间记录里的 `dimensions` 是权威；
   写入/查询前用 `PgVectorStore._assert_dim` 校验（已有）。
2. **查询**：SQL 恒定带 `v.space_id = ?`，绝不做跨空间 `ORDER BY embedding <=> ?`
   ——不同维度在 PG 里无法比较，不同模型的余弦值也不可比较。
3. **索引**（当前不做，给出将来形态）：

```sql
-- 每个空间一条；N = vector_spaces.dimensions
CREATE INDEX CONCURRENTLY IF NOT EXISTS kcv_hnsw_<space_id>
ON knowledge_chunk_vectors
USING hnsw ((embedding::vector(1024)) vector_cosine_ops)
WHERE space_id = 'vsp_xxx';
```

- 维度上限：pgvector 的 `vector` 索引支持到 2000 维，`halfvec` 到 4000 维
  （[pgvector 文档](https://access.crunchydata.com/documentation/pgvector/0.8.0/pdf/pgvector.pdf)）；
  镜像 `pgvector/pgvector:pg16` 的具体版本决定 `halfvec` 是否可用。选择 3072 维
  模型（如 `text-embedding-3-large`）时，要么不建索引（精确扫描），要么用
  `halfvec(3072)` 表达式索引。
- 索引由**迁移或运维脚本按空间创建**，不在应用启动时自动建（避免大表启动期
  `CREATE INDEX` 阻塞、以及权限问题）。

### 3.6 不同度量 / 不同索引

- **短期统一 cosine**：现有查询写死 `<=>`，`metric` 只是身份字段（C3）。逐库模型
  上线时，在空间创建入口显式拒绝非 `cosine`（400 `unsupported_metric`），把
  「字段存在但不生效」变成「字段与行为一致」。
- 若将来要支持内积/L2：`PgVectorStore.search` 需按 `space.metric` 选择算子
  （`<=>`/`<#>`/`<->`）并换算相似度；索引 operator class 也要随空间变化
  （`vector_cosine_ops` / `vector_ip_ops` / `vector_l2_ops`）。这是独立改造项，
  不随「逐库模型」一起做，避免一次改两层。
- `normalization` / `preprocess_version` 同理：当前只参与身份、不参与计算。若将来
  要真正归一化，必须在**写入与查询两侧同时**执行，并升 `preprocess_version`
  （新空间），不能只改一侧。

### 3.7 跨库检索

分三种查询形态：

| 形态 | 触发 | 向量腿 | 融合 |
|---|---|---|---|
| 单库 | 聊天选库、`knowledge_search(library_id=...)`、库级检索 | 该库有效空间，一次查询 | 该库方案（BM25+向量 → RRF） |
| 多库同空间 | 用户显式多选、且这些库绑定同一空间 | 一次查询，`library_id = ANY(...)` 过滤 | 现有 RRF |
| 多库跨空间 | 多选库绑定了不同空间 / 全库检索 | **按空间分组，每组一次查询**（query 在每个空间各嵌一次，结果按库过滤） | 每组的召回列表一起进 `RetrievalPipeline`，**按排名 RRF 融合**；rerank 只对融合后的候选做一次 |

实现要点（设计约束）：

- 查询在每组空间各嵌一次，**同一次请求内缓存 query 向量**（按 space_id），避免重复
  请求上游；分组数 = 本次涉及的不同模型数，通常 1–3。
- 每组的 `k` 取 `top_k × rerank_oversample`（现有方案键），并设全局上限，防止
  「库多 + 模型多」时候选爆炸。
- 融合只用排名，不用原始距离；结果 metadata 必须带 `space_id`（向量腿已有）与
  `library_id`，引用条可显示「来自哪个模型/库」。
- BM25 腿与空间无关，仍是一次全库（授权范围内）查询；跨空间时它是天然的「共同
  可比腿」。
- `rerank` 是跨模型唯一安全的二次排序（对文本候选打分），保持现状：关闭/失败回退
  融合序。

### 3.8 单库重建与删除

**重建（已有作业表，改目标空间）**：

- `POST /knowledge/libraries/{id}/index/rebuild` 的作业记录 `space_id = effective_space(id)`。
- `reindex(library_ids=[id], space_id=...)`：
  - `mode=missing`：只补该库当前版本 chunk 在该空间缺失/文本变化/维度不符的向量；
  - `mode=full`：先 `DELETE ... WHERE space_id = ? AND doc_id IN (该库文档)`，再重嵌。
- **不要沿用 `PgVectorStore.delete_doc`**：它跨所有空间删（[pg_vector_store.py](../../src/storage/pg_vector_store.py#L348-L363)），
  用于「文档物理删除」是对的，用于「本空间重嵌」会误删其他空间的向量。需要新增
  空间限定的删除面（`delete_doc_in_space`）。
- 同库并发：`knowledge_index_jobs` 已有 `running_job(library_id)` 闸（409
  `index_job_running`），保留。
- 日记库仍拒绝库级重建（403 `library_readonly`），其索引由日记页驱动；但
  `DiaryIndexer` 需要从「构造时解析 active」改为「每次按 `effective_space('diary')`
  解析」，否则给日记库换模型不生效。

**换模型（绑定变更）的推荐序列**：

1. 目标空间已存在且 `status=active/ready`、embedder 可解析（维度已知）；否则 409
   `embedding_space_incompatible`；
2. `PATCH /knowledge/libraries/{id}` 写 `embedding_space_id`（带 `expected_revision`），
   返回 `index.state=partial`；
3. 客户端（或服务端可选地自动）调用 `.../index/rebuild`，作业只重建该库；
4. 作业 `ready` 后，旧空间里该库的向量成为「无人引用」的残留：**只有确认没有其他
   库绑定旧空间**时才清理（`DELETE ... WHERE space_id=old AND doc_id IN (...)`）；
   否则保留（其他库还在用）。空间本身只有在无库绑定、无作业引用时才可归档/清理。

**删除**：

| 操作 | 行为（在 A 方案下） |
|---|---|
| 删除文档 | `delete_documents` 跨空间清该 doc 向量（现状已正确） |
| 删除库 | 硬删除：文档/切片/向量/库行与不再被引用的原件一起清理；写库/文档墓碑，不可恢复（[service.py](../../src/knowledge/catalog/service.py)） |
| 物理删库（将来若做） | 先删该库文档（跨空间清向量），再删库行；内置库仍禁止 |
| 归档/清理空间 | 条件：无库绑定、无 running 作业；先归档（只读）再清向量；有绑定 → 409 `space_in_use` |

### 3.9 成本模型

设：库数 L、文档切片总数 C、空间数 S（不同模型数）、维度 d。

- **存储**：向量字节 ≈ `C × S × d × 4`（float4）+ 索引开销。共享空间下，同模型
  多库不重复；每多一个模型，等于把「使用该模型的库的切片」再存一份。
- **写入/重建**：一次 embedding 调用覆盖 `(库 × 该库切片)`；换模型必须整库重嵌，
  成本 = 该库切片数 × 单价。共享空间让「同模型第二个库」几乎零额外成本（只补差集）。
- **查询**：请求成本 = 涉及的不同空间数（每个空间嵌一次 query）+ 每组向量扫描。
  单库查询恒为 1；全库跨模型查询为 S。RRF/重排不额外调用 embedding。
- **时延**：多空间查询的向量腿可并发（按空间分组天然独立）；最坏时延 ≈ 最慢一组，
  不是各组之和（实现时应并发）。
- **索引维护**：每个空间一条 HNSW，内存/构建时间按该空间向量量单独计算；`vector`
  索引维度上限 2000（见 §3.5），高维模型要 `halfvec` 或不建索引。

### 3.10 一句话边界

「每库不同模型」= **每库可绑定不同空间**；不等于「每库一份物理存储」。库是业务
边界，空间是向量配置边界；两者用 `embedding_space_id` 关联，是本设计最小的正确
模型。

---

## 4. 对现有 API 的影响

原则：**只追加、不破坏**；旧客户端忽略新键即可。现有契约见
[knowledge-api.md](../../docs/design/knowledge-api.md)、
[knowledge-gallery.md](../../docs/design/knowledge-gallery.md)。

| 端点 | 变更 | 兼容性 |
|---|---|---|
| `GET /knowledge/libraries`、`GET /knowledge/libraries/{id}` | `embedding` 块从「恒跟随全局」变为真实绑定：`space_id/provider/model/dimensions/status/inherited/display/override`；新增 `embedding.requires_rebuild`（绑定后尚未重建） | 只增键；`inherited=true` 仍表示 `embedding_space_id IS NULL` |
| `PATCH /knowledge/libraries/{id}` | 新增可选 `embedding_space_id`（`null` = 回到跟随默认）；仍走 `expected_revision` 乐观锁 | 旧请求不受影响；新增 409 `embedding_space_incompatible` |
| `POST /knowledge/libraries/{id}/index/rebuild` | 目标空间 = 库的有效空间；可选 `space_id` 仅用于校验（不一致 → 409） | 旧请求（不传）行为不变 |
| `GET /knowledge/libraries/{id}/index` | `space_id` 返回有效空间；`vectors/missing_vectors` 按该空间统计 | 键不变，值更准确 |
| `GET /knowledge/embeddings/spaces` | 新增每空间 `libraries`（绑定库数/列表）；`active_space_id` 语义变为默认空间，保留旧键，新增 `default_space_id` | 只增键 |
| `POST /knowledge/embeddings/spaces/{id}/switch` | 只切默认空间；被库绑定的空间不归档（409 `space_in_use`） | 现状无绑定库时行为等价 |
| `POST /knowledge/embeddings/spaces`（构建） | 不变；可被逐库绑定复用 | 无变化 |
| 空间检测 `.../probe`、暂停 | 不变（已按 space_id） | 无变化 |
| `knowledge_search` / `file_search` 工具 | 签名不变；多库跨空间时内部按空间分组查询 | 输出格式不变 |
| 聊天选库 | 选的是库，模型随库自动生效，无需新参数 | 无变化 |

新增错误码（沿用 `{"error": "<稳定码>"}` 风格）：

| HTTP | code | 场景 |
|---|---|---|
| 409 | `embedding_space_incompatible` | 目标空间不可用/维度未知/embedder 缺失/模型与当前渠道不匹配 |
| 409 | `space_in_use` | 试图归档/清理被库绑定的空间 |
| 400 | `unsupported_metric` | 创建空间时传了非 cosine（若采纳 §3.6 的收口） |
| 409 | `library_embedding_binding_locked`（可选） | 作业进行中改绑定（也可选择允许并让作业按旧空间跑完，需明确） |

不需要动的事件契约；若需要审计，可在 `event_registry.yaml` **只追加**一行
`library_embedding_changed`（`library_id, from_space, to_space`），不是本设计的前置条件。

---

## 5. 数据迁移、重建与回滚

### 5.1 Schema 迁移（草案，017，只增不改）

```sql
-- 017_embedding_space_default.sql
ALTER TABLE vector_spaces
    ADD COLUMN IF NOT EXISTS is_default BOOLEAN NOT NULL DEFAULT false;

CREATE UNIQUE INDEX IF NOT EXISTS vector_spaces_default_knowledge
    ON vector_spaces ((domain)) WHERE is_default AND domain = 'knowledge';

-- 回填：当前唯一 active 的 knowledge 空间即默认空间
UPDATE vector_spaces SET is_default = true
WHERE space_id = (
    SELECT space_id FROM vector_spaces
    WHERE domain = 'knowledge' AND status = 'active'
    ORDER BY created_at DESC, space_id DESC LIMIT 1
)
AND NOT EXISTS (
    SELECT 1 FROM vector_spaces WHERE domain = 'knowledge' AND is_default
);
```

> 若产品/团队选择「默认空间 = 内置 `default` 库的绑定」，则不需要本迁移，改为
> 在 `switch` 与库绑定服务里维护 `default` 库行；两种实现都满足本设计的检索语义，
> 但推荐显式列（可唯一约束、可备份、可审计）。

### 5.2 数据迁移

- **零迁移**：`embedding_space_id IS NULL` 的库继续继承默认空间；现有
  `knowledge_chunk_vectors` 行不动。
- 逐库换模型时才有数据动作：建/选目标空间 → 该库重建（`missing` 或 `full`）。
- 回填脚本（可选，幂等）：把内置三库显式写成 `NULL`（表示继承），不做任何向量迁移；
  只为「让 API 返回明确语义」服务。
- 校验 SQL：

```sql
-- 绑定空间必须存在且属于 knowledge 域
SELECT l.library_id, l.embedding_space_id
FROM knowledge_libraries l
LEFT JOIN vector_spaces s ON s.space_id = l.embedding_space_id
WHERE l.embedding_space_id IS NOT NULL
  AND (s.space_id IS NULL OR s.domain <> 'knowledge');
-- 期望 0 行
```

### 5.3 重建流程（逐库，幂等）

1. `effective_space(library_id)` 解析目标空间；不可用 → 409。
2. 登记 `knowledge_index_jobs(job_id, library_id, space_id, mode, total=该库 chunk 数)`。
3. 后台线程：按库取当前版本 chunk → 与空间已有向量做差集（键/文本/维度）→ 分批
   `embed` → `KnowledgeWrites.write_vectors` 写该空间。
4. `full` 模式：先删该库文档在该空间的向量（**空间限定**），再重嵌。
5. 完成后 `status=ready`，`processed/total` 落库；暂停/上游失败按现有分类落
   `failed` + `vector_space_pauses`（按空间）。
6. 全程幂等：同参数重复提交返回既有 running 作业（`running_job` 闸，现状如此）。

### 5.4 备份 / 恢复 / 回滚

- 备份：`joint_backup` 按 `information_schema` 全列导出，`is_default` 自动进包；
  `vector_spaces`、`knowledge_chunk_vectors`、`knowledge_index_jobs` 已在表清单
  （[joint_backup.py](../../src/storage/joint_backup.py#L49-L80)）。
- 恢复：先 migrations 再 COPY；**旧备份包**没有 `is_default` 列 → COPY 后为
  `false`，因此启动时需要自愈：若 knowledge 域没有默认空间，则把「最新 active」
  置为默认（一次性、幂等），否则所有 `NULL` 绑定的库会变成「无空间」。
- 回滚代码：保留 `is_default` 列与已绑定的空间行即可；旧代码只读 `active`，若存在
  多个 active，`load_active_space` 取最新——可能取到「被绑定但不是默认」的空间。
  因此回滚前应先把默认空间的 `is_default` 对应的那行状态保持 `active`，并确认没有
  第二个 active（或在回滚脚本里把非默认 active 改回 `ready`）。这是回滚的主要风险，
  需写入发布检查单。
- 备份恢复后的索引对账：现有 `verify_knowledge` 校验文档/切片/向量一致性
  （[backup_check.py](../../src/knowledge/backup_check.py)）；
  多空间后建议扩展为「逐空间计数」，但非阻塞。

---

## 6. 仍需产品确认（本设计不自行决定）

1. **图库入口位置**：桌面端与安卓端图库从何处进入（对话右上角、设置二级页、还是
   独立页签），团队既有共识与结论尚未最终拍板。本设计只保证图库作为内置库
   `gallery` 拥有独立嵌入配置能力，不决定入口。
2. **删库是否物理删原件**：**已由产品确认**——删库不可恢复，文档/切片/向量/库行与
   不再被引用的原件一起物理清理，并写删除墓碑防止重建/同步/备份恢复复活（见
   `docs/design/knowledge-api.md` §4）。

以下为本设计采用、但**若产品另有决定需要回改**的假设（列出以便评审，不当作已定）：

- 图库的「图片 embedding」仍指 **caption 文本**的 embedding；以图搜图（CLIP/多模态
  向量）不在本设计范围（与现有产品默认一致：只做文本检索）。
- 跨库/全库查询默认**允许按空间分组 fan-out**（用户已在对话里授权这些库）；是否
  需要在 UI 上提示「跨模型查询会产生多次 embedding 调用」由产品决定。
- 换模型后旧空间向量默认**保留**，仅在确认无其他库绑定时才清理；是否提供「立即
  清理旧模型数据」按钮由产品决定。
- 是否允许「文字库与图片库共享同一空间」：技术上允许（同模型即同空间），产品上
  不强制拆分；默认按库配置，不做额外限制。

---

## 7. 回归测试与风险

### 7.1 必跑测试（按改动面）

| 改动面 | 测试 |
|---|---|
| 空间身份/状态/多空间 | `tests/integration/test_embedding_spaces.py`、`tests/unit/test_embedding_space_pause.py` |
| 检索器与空间解析 | `tests/unit/test_retrieval_wiring.py`、`tests/integration/test_pg_retrieval.py`、`tests/unit/test_retrieval_config.py` |
| 库实体/索引状态/重建 | `tests/unit/test_knowledge_libraries_a9.py`、`tests/integration/test_knowledge_libraries_pg.py` |
| 写入管线/删除 | `tests/unit/test_knowledge_writes.py`、`tests/unit/test_knowledge_deletion.py`、`tests/integration/test_pg_knowledge.py` |
| 日记 | `tests/unit/test_diary_index.py`、`tests/unit/test_diary_pipeline_writes.py`、`tests/integration/test_diary_index.py` |
| 图库 | `tests/unit/test_knowledge_gallery_a9.py` |
| 备份恢复 | `tests/characterization` 相关资产/备份用例 + `scripts/backup.py` 手测 |
| 全量 | `python -m compileall -q src scripts`、`python -m src.common.config_lifecycle check`、`pytest tests -q` |

### 7.2 风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| 多 active 语义扩散 | 任何仍按「最新 active」取空间的旧代码会在多空间下取错 | 收敛到 `effective_space()` 单一入口；旧函数保留但改为读默认标记 |
| 跨空间误比较 | 直接对多空间做一次 `ORDER BY <=>` 会维度报错或语义错误 | SQL 恒带 `space_id`；融合只比排名（RRF） |
| 误删他库向量 | `delete_doc` 跨空间删除被误用于「本空间重嵌」 | 新增空间限定删除面；`delete_doc` 只服务文档物理删除 |
| 备份恢复丢默认标记 | 旧包无 `is_default` 列 | 启动自愈 + 恢复后校验 |
| 高维模型无索引 | 3072 维超出 `vector` 索引上限 | 不建索引或用 `halfvec`；在空间创建时提示 |
| 查询成本放大 | 跨模型查询多次 embedding | 分组并发 + query 向量按空间缓存 + 候选上限 |
| 日记/图库写入路径分散 | 各自解析空间会形成第二口径 | 两者都注入 `effective_space` 解析器 |

---

## 8. 证据索引（仓库现状）

| 主题 | 位置 |
|---|---|
| 空间身份与 ID 派生 | [pg_vector_store.py](../../src/storage/pg_vector_store.py#L64-L96) |
| 维度校验、可写状态 | [pg_vector_store.py](../../src/storage/pg_vector_store.py#L280-L292) |
| 向量 upsert | [pg_vector_store.py](../../src/storage/pg_vector_store.py#L296-L346) |
| 跨空间删文档向量 | [pg_vector_store.py](../../src/storage/pg_vector_store.py#L348-L363) |
| 向量检索 SQL（cosine + library 过滤） | [pg_vector_store.py](../../src/storage/pg_vector_store.py#L383-L449) |
| 空间清单 / 默认 active | [pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L312-L359) |
| 空间切换（归档其他 active） | [pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L868-L962) |
| 全量构建作业 | [pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L676-L754) |
| 暂停状态（按 space） | [pg_embedding_spaces.py](../../src/storage/pg_embedding_spaces.py#L230-L267) |
| 库视图的 embedding 块 | [service.py](../../src/knowledge/catalog/service.py#L277-L295) |
| 逐库索引状态/重建 | [service.py](../../src/knowledge/catalog/service.py#L299-L359) |
| 库表列与索引聚合 SQL | [store.py](../../src/knowledge/catalog/store.py#L25-L33)、[store.py](../../src/knowledge/catalog/store.py#L285-L331) |
| 检索器 reindex（按库） | [retrieve_pg.py](../../src/knowledge/retrieve_pg.py#L266-L334) |
| 检索流水线（RRF） | [retrieve_pg.py](../../src/knowledge/retrieve_pg.py#L338-L366) |
| 四表唯一写入管线 | [writes.py](../../src/knowledge/writes.py#L300-L336) |
| 上传入口（不直接嵌） | [documents.py](../../src/knowledge/documents.py#L143-L310) |
| 日记索引器解析 active | [diary/index.py](../../src/diary/index.py#L38-L67) |
| 图库入库与补嵌 | [gallery/service.py](../../src/knowledge/gallery/service.py#L137-L217) |
| 装配根（检索器/库服务） | [main.py](../../src/main.py#L434-L510)、[main.py](../../src/main.py#L2936-L2976) |
| 内置库常量 | [common/library.py](../../src/common/library.py#L14-L31) |
| 迁移 004/005/015/016 | [004](../../migrations/004_knowledge.sql)、[005](../../migrations/005_pgvector.sql)、[015](../../migrations/015_knowledge_libraries.sql)、[016](../../migrations/016_embedding_space_pause.sql) |
| 备份表清单与恢复顺序 | [joint_backup.py](../../src/storage/joint_backup.py#L49-L80) |
| 现状契约（逐库 embedding 未开启） | [knowledge-api.md](../../docs/design/knowledge-api.md#L198-L205)、[knowledge-gallery.md](../../docs/design/knowledge-gallery.md#L22-L35) |

### 业界来源

- [Qdrant — Choose a Multitenancy Design](https://qdrant.tech/documentation/deploy-and-scale/multitenant-search/)
- [Qdrant — Multitenancy（payload 分区）](https://qdrant.tech/documentation/manage-data/multitenancy/)
- [Weaviate — Multi-tenancy operations](https://docs.weaviate.io/weaviate/manage-collections/multi-tenancy)
- [Pinecone — Index data overview（index/schema/namespaces）](https://docs.pinecone.io/guides/index-data/indexing-overview)
- [Chroma — Configure Collections](https://docs.trychroma.com/docs/collections/configure)
- [Chroma Cookbook — FAQ（collection 锁维度）](https://cookbook.chromadb.dev/faq/)
- [Milvus — Use Partition Key](https://milvus.io/docs/use-partition-key.md)
- [pgvector — README（同列多维度与表达式/部分索引）](https://github.com/pgvector/pgvector#can-i-store-vectors-with-different-dimensions-in-the-same-column)
- [pgvector — 0.8 文档（vector 索引 2000 维、halfvec 4000 维）](https://access.crunchydata.com/documentation/pgvector/0.8.0/pdf/pgvector.pdf)
- [Open WebUI — Chroma 适配器（按 collection 操作、hnsw:space=cosine）](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/retrieval/vector/dbs/chroma.py)
