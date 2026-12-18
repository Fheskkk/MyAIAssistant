# 知识库实体化与图库：服务端契约（A9a）

> 范围：只覆盖 A9 卡的**服务端阶段（A9a）**——库实体表、库 CRUD、按库的文件与图库条目、
> 相册/标签、最近删除、索引状态与逐库重建。客户端（桌面/安卓）不在本阶段。
> 性质：接口与数据契约（先于实现）。上游依据：`docs/design/knowledge-libraries-architecture.md`
> §3.4–§3.11 / §4.1–§4.10（DDL、对象形状、错误码、旧端点处置矩阵），
> `docs/design/knowledge-api.md`（A2 的资料身份与两个入口），以及 A9 卡
> （`docs/design/architecture-backlog.md`）。本阶段不改任何既有列语义，只新增表、列与新端点。
>
> **文档缺口提示**：A9 卡的动工请求里点名了 `gallery-knowledge-design.md` 与
> `knowledge-multimodal-assessment.md`，这两个文件在仓库中**不存在**（A0–A8 的任何补丁里也没有）。
> 本文因此按 `knowledge-libraries-architecture.md` 的 §3.4/§3.5/§4.4/§4.9 与用户已确认的产品默认落地，
> 不自行扩大；若那两份文档后续补入且与本契约冲突，以它们为准并回改本文。

## 0. 一句话结论

知识库从「四处拼出来的投影」变成**一张库表 + 一套库服务**：`knowledge_libraries` 是库元信息的唯一权威，
既有配置方案/摄取登记表/PG 里的 `library_id` 继续以**并集**方式出现在列表里（不迁移、不丢失）；
图库是内置库 `gallery`（类型 `image`），条目复用 `knowledge_documents`（`modality='image'`）+ 一张
`knowledge_gallery_items` 侧表，原件只存 `asset_id` 引用，不复制字节；AI 访问默认关闭。

## 1. 已确认的产品默认（本阶段的硬约束）

| 项 | 默认 | 落点 |
|---|---|---|
| 图库 AI 访问 | **关闭**，用户可显式开启 | `state/library_access.json`（`PUT /knowledge/access/gallery`）；`ensure()` 播种时 `gallery` 恒为 `false` |
| 删除照片 | 进「最近删除」，保留 **30 天**，可恢复 | `knowledge_gallery_items.deleted_at` + `status='deleted'` + 向量即时摘除 |
| 相册归属 | 一张图**只属于一个相册**；无相册 = 「未整理」 | `knowledge_gallery_items.album_id`（可空，唯一） |
| 标签 | 多对多 | `knowledge_gallery_item_tags` |
| 删除相册 | 只把图放回「未整理」，不删图 | `album_id = NULL` |
| 逐库 embedding | 先「跟随全局」，不做逐库模型选择 | `embedding_space_id` 恒为 `NULL`，响应里 `inherited: true` / `跟随全局` |
| 图库检索 | 只做文本检索（备注 + 标签 + 画面文字/AI 描述），不做以图搜图 | `GET /knowledge/libraries/{id}/search` |
| 音视频上传 | **拦下**：415 `unsupported_media`，文案「暂不支持音视频，请先转成文字或图片」 | `src/common/media.py`（魔数 + 扩展名双闸） |
| 删库 | **软删除**（`status='archived'`，保留文档与原件，可恢复）；**不物理删原件**——设计文档 §7.4 未定论，标为**待确认** | `DELETE /knowledge/libraries/{id}` + `POST .../restore` |

## 2. 数据表（迁移 `015_knowledge_libraries.sql`）

只增不改：新表、新列、内置库种子、旧数据回填。既有表语义不动。

### 2.1 库实体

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
    settings JSONB NOT NULL DEFAULT '{}'::jsonb,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    archived_at TIMESTAMPTZ,          -- A9a 增量：软删除时刻（设计文档未列，软删除需要）
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

### 2.2 逐库索引作业

```sql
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
```

### 2.3 图库条目（`knowledge_documents` 的 1:1 侧表）

```sql
ALTER TABLE knowledge_documents ADD COLUMN IF NOT EXISTS modality TEXT NOT NULL DEFAULT 'text';

CREATE TABLE IF NOT EXISTS knowledge_gallery_albums (
    album_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL DEFAULT 'gallery' REFERENCES knowledge_libraries(library_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (library_id, name)
);

CREATE TABLE IF NOT EXISTS knowledge_gallery_tags (
    tag_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL DEFAULT 'gallery' REFERENCES knowledge_libraries(library_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (library_id, name)
);

CREATE TABLE IF NOT EXISTS knowledge_gallery_items (
    doc_id TEXT PRIMARY KEY REFERENCES knowledge_documents(doc_id) ON DELETE CASCADE,
    library_id TEXT NOT NULL DEFAULT 'gallery',
    asset_id TEXT NOT NULL,
    album_id TEXT REFERENCES knowledge_gallery_albums(album_id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    source TEXT NOT NULL DEFAULT 'upload',      -- upload | album_import | chat_favorite | share
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (library_id, asset_id)               -- 同库同资产只收一次（不从字节复制）
);

CREATE TABLE IF NOT EXISTS knowledge_gallery_item_tags (
    doc_id TEXT NOT NULL REFERENCES knowledge_gallery_items(doc_id) ON DELETE CASCADE,
    tag_id TEXT NOT NULL REFERENCES knowledge_gallery_tags(tag_id) ON DELETE CASCADE,
    PRIMARY KEY (doc_id, tag_id)
);
```

`modality ∈ {text, image}`；日记的历史行保持 `text`，不迁移。

### 2.4 种子与回填（同一迁移内，幂等）

1. 内置库三行：`default`（text/upload/内置）、`diary`（text/diary/内置）、`gallery`（image/gallery/内置）。
2. 孤儿库：`SELECT DISTINCT library_id FROM knowledge_documents` 中不在上表的 → 建行，`name = library_id`，
   `source_kind = 'upload'`（`diary` 除外，已在种子行）。
3. 目录库（`knowledge.ingest` 白名单）**不在 SQL 里播种**：它的事实源是配置，服务启动时由
   `LibraryService` 按配置方案/登记表**只读并集**展示；库表里没有行也照样出现（不丢库）。
4. 授权对齐：**不给新库补授权**。`gallery` 一律 `ai_access=false`（产品默认）。

## 3. 统一对象

### 3.1 Library（`GET /knowledge/libraries/{id}`、写面响应）

```json
{
  "library_id": "gallery",
  "name": "图库",
  "description": "",
  "type": "image",
  "builtin": "gallery",
  "source_kind": "gallery",
  "status": "active",
  "ai_access": false,
  "embedding": {
    "space_id": "vsp_...", "provider": "openai", "model": "text-embedding-3-small",
    "dimensions": 1536, "status": "active", "inherited": true, "display": "跟随全局"
  },
  "index": {
    "state": "ready", "documents": 12, "chunks": 12, "vectors": 12,
    "missing_vectors": 0, "last_indexed_at": "2026-12-18T02:11:03Z", "job": null
  },
  "retrieval": { "bm25": true, "vector": true, "rrf_k": 60, "bm25_k1": 1.5, "bm25_b": 0.75,
                 "rerank": true, "rerank_candidates": 10, "rerank_oversample": 3, "top_k": 5 },
  "generation": { "role": "chat", "system_prompt": "", "max_context_chars": 4000 },
  "created_at": "2026-12-01T08:00:00Z",
  "updated_at": "2026-12-18T02:11:03Z",
  "revision": 7
}
```

- `retrieval` / `generation` 与现状同源（`knowledge.libraries.<id>` 配置方案；无方案 = 全局默认），
  **库表不覆盖检索参数**（`settings` 预留，A9a 不写入）。
- `embedding` 恒为「跟随全局」：`space_id` 取当前 active 空间，`inherited` 恒 `true`，
  `display` 恒 `"跟随全局"`；无 active 空间时 `space_id/model/dimensions` 为 `null`，`status="unavailable"`。

### 3.2 图库条目（`Item`）

在 Document 字段上追加图库字段：

```json
{
  "doc_id": "kdoc_ab12", "library_id": "gallery", "modality": "image",
  "filename": "IMG_0001.png", "title": "海边日落", "note": "2026 夏，青岛",
  "asset_id": "ast_...", "url": "/assets/ast_...",
  "width": 1280, "height": 960, "source": "album_import",
  "album_id": "alb_...", "album_name": "旅行", "tags": [{"tag_id": "tag_...", "name": "海"}],
  "caption_preview": "夕阳下的海面，橙色天空……",
  "status": "ready", "size": 812345, "sha256": "…",
  "deleted_at": null, "created_at": "…", "updated_at": "…"
}
```

`url` 只是相对路径（客户端拼服务器地址）；`GET /assets/{ast_id}` 仍是字节唯一出口（A7 的 `?token=` 兼容不变）。

## 4. 路由表（A9a 新增，全部在 `/knowledge/libraries` 命名空间下）

约定：错误体 `{"error": "<code>", "detail": "<人类可读>"}`（code 稳定、detail 可改）；
成功体为裸对象；时间 ISO-8601 UTC；分页游标不透明。

### 4.1 库

| 方法 路径 | 请求 | 成功 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries` | `?include=index&include_archived=1` | `{default_library_id, libraries:[Library], count}`（旧键 `retrieval`/`generation`/`ai_access` 保留；默认不含 `index`，避免每次列表做聚合查询） | 503 `catalog_unavailable` |
| `POST /knowledge/libraries` | `{name, description?, type}` | 201 `Library` | 400 `invalid_name` / `invalid_type` / `invalid_description`；409 `library_exists`；503 |
| `GET /knowledge/libraries/{library_id}` | — | `Library`（含 `index`） | 404 `library_not_found`；503 |
| `PATCH /knowledge/libraries/{library_id}` | `{name?, description?, type?, ai_access?, expected_revision?}` | `Library` | 400 `invalid_*`；403 `library_builtin_protected`（内置库改 `type`）；404；409 `library_revision_conflict`（带 `current_revision`）/ `library_type_change_requires_rebuild`（库内已有文档）；503 `library_access_unavailable` |
| `DELETE /knowledge/libraries/{library_id}` | `?confirm=<library_id>` | `{deleted, mode:"archive", library_id, documents_kept}` | 400 `confirm_required`；403 `library_builtin_protected`；404；409 `library_already_archived` |
| `POST /knowledge/libraries/{library_id}/restore` | — | `Library` | 404；409 `library_not_archived` |

内置库规则：**不可删除**（403）；`diary` 除名称/说明外不可改（类型改动 403，上传/删除文档 403 `library_readonly`）；
`default`、`gallery` 可改名/改说明/改 AI 访问，类型改动 403。

### 4.2 按库的文件（文本资料）

| 方法 路径 | 请求 | 成功 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/files` | `?limit=50&cursor=&status=&q=` | `{items:[Document], next_cursor}` | 404 `library_not_found`；400 `invalid_library` |
| `POST /knowledge/libraries/{id}/files` | multipart `file` | 201 新资料 / 200 重复（`duplicate:true`） | 400 `library_type_mismatch`（image 库）；403 `library_readonly`（diary）；404；413 `file_too_large`；415 `unsupported_media` / `unsupported_media_type`；422 `empty_text`/`parse_failed`；503 `asset_store_missing`/`storage_failed`/`pg_failed` |
| `GET /knowledge/libraries/{id}/files/{doc_id}` | — | Document + `summary`/`preview`/`chunks[]` | 404 `document_not_found`；400 `library_mismatch`（文档不属于该库） |
| `DELETE /knowledge/libraries/{id}/files/{doc_id}` | — | `{deleted, asset_disposition}` | 403 `library_readonly`（diary）；404；409 `document_indexing`（该库重建作业运行中） |

`status` 过滤值：`ready` / `failed` / `deleted`（软删除只出现在图库条目上，文本资料删除仍是硬删除）。

### 4.3 图库条目 / 图片

| 方法 路径 | 请求 | 成功 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/items` | `?album_id=&tag=&q=&limit=50&cursor=` | `{items:[Item], next_cursor, count}` | 400 `library_type_mismatch`（text 库）；404 |
| `POST /knowledge/libraries/{id}/items` | `{asset_id, title?, note?, album_id?, tags?:[name]}`（引用已有资产） | 201 `Item` | 400 `library_type_mismatch` / `invalid_album` / `invalid_tags`；404 `asset_not_found` / `library_not_found`；409 `item_exists`；422 `caption_empty`；503 `vision_unavailable` |
| `POST /knowledge/libraries/{id}/images` | multipart `file`、`title?`、`note?`、`album_id?`、`tags?`（逗号分隔） | 201 `Item` | 400 `library_type_mismatch`；413；415 `unsupported_media` / `unsupported_media_type`；422 `caption_empty`；503 `vision_unavailable` / `asset_store_missing` |
| `GET /knowledge/libraries/{id}/items/{doc_id}` | — | `Item` | 404 `item_not_found` |
| `PATCH /knowledge/libraries/{id}/items/{doc_id}` | `{title?, note?, album_id?(null=未整理), tags?}` | `Item` | 400 `invalid_album`/`invalid_tags`；404 |
| `DELETE /knowledge/libraries/{id}/items/{doc_id}` | — | `{deleted, trash:true, expires_at}` | 404 |
| `POST /knowledge/libraries/{id}/items/batch` | `{action:"delete"\|"restore"\|"add_tags"\|"remove_tags"\|"set_album", doc_ids:[], tags?:[], album_id?}` | `{action, requested, succeeded, failed:[{doc_id,error}], purged_at?}` | 400 `invalid_action` / `invalid_doc_ids` / `invalid_album` / `invalid_tags`；404 |
| `GET /knowledge/libraries/{id}/items/{doc_id}/thumbnail` | — | 302 → `/assets/{asset_id}` | 404 |

> **缩略图**：A9a 不做缩放（不引入图像库依赖，Pillow 不在依赖清单）。端点存在且稳定，
> 语义 = 「该条目的预览图地址」，302 到 `/assets/{ast_id}`；客户端按 `width/height` 自行布局。
> 真正的缩略图生成（服务端切图/缓存）留到客户端阶段按需评估。

### 4.4 相册与标签

| 方法 路径 | 请求 | 成功 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/albums` | — | `{albums:[{album_id,name,sort_order,item_count,created_at,updated_at}], count}` | 404 |
| `POST /knowledge/libraries/{id}/albums` | `{name, sort_order?}` | 201 `{album}` | 400 `invalid_name`；404；409 `album_exists` |
| `PATCH /knowledge/libraries/{id}/albums/{album_id}` | `{name?, sort_order?}` | `{album}` | 400 `invalid_name`；404 `album_not_found`；409 `album_exists` |
| `DELETE /knowledge/libraries/{id}/albums/{album_id}` | — | `{deleted, items_unfiled: n}` | 404 |
| `GET /knowledge/libraries/{id}/tags` | — | `{tags:[{tag_id,name,item_count,created_at}], count}` | 404 |
| `POST /knowledge/libraries/{id}/tags` | `{name}` | 201 `{tag}` | 400 `invalid_name`；404；409 `tag_exists` |
| `PATCH /knowledge/libraries/{id}/tags/{tag_id}` | `{name}` | `{tag}` | 400 `invalid_name`；404 `tag_not_found`；409 `tag_exists` |
| `DELETE /knowledge/libraries/{id}/tags/{tag_id}` | — | `{deleted, items_untagged: n}` | 404 |

删除相册 = `album_id` 置空（回到「未整理」），条目与图片不删；删除标签只解绑，不删条目。

### 4.5 最近删除（图库）

| 方法 路径 | 请求 | 成功 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/trash` | `?limit=50&cursor=` | `{items:[Item], next_cursor, retention_days:30, purged_expired: n}` | 404 |
| `POST /knowledge/libraries/{id}/trash/{doc_id}/restore` | — | `{restored, item}` | 404 `item_not_found`（不在最近删除里） |
| `DELETE /knowledge/libraries/{id}/trash` | `?confirm=1` | `{purged, documents_removed, assets_trashed}` | 400 `confirm_required`；404 |

保留期 30 天：`GET .../trash` 进入时**惰性清理**到期条目（`deleted_at < now() - 30 days`），
清理 = 删文档行（级联版本/切片）+ 删该文档全部向量 + 原件按引用计数移入资产 trash。
恢复 = `deleted_at=NULL` + `status='ready'`；向量在下次重建/上传补嵌时补齐（`index.state` 会显示 `partial`）。

### 4.6 搜索与存储占用

| 方法 路径 | 请求 | 成功 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/search` | `?q=&limit=20&album_id=&tag=` | `{query, items:[Item + match:"note"\|"title"\|"tag"\|"caption"], count}` | 400 `invalid_query`（空 q）；404 |
| `GET /knowledge/libraries/{id}/storage` | — | `{items, bytes, trash_items, trash_bytes, albums:[{album_id,name,items,bytes}], unfiled:{items,bytes}}` | 404 |

搜索是**文本检索**（大小写不敏感的子串匹配），命中面固定为：备注、标题/文件名、标签、画面文字/AI 描述（caption）。
不做以图搜图、不做向量检索（AI 语义检索走既有 `knowledge_search`，受 `ai_access` 约束）。

### 4.7 索引状态与重建

| 方法 路径 | 请求 | 成功 | 错误码 |
|---|---|---|---|
| `GET /knowledge/libraries/{id}/index` | — | `{library_id, state, documents, chunks, vectors, missing_vectors, last_indexed_at, job}` | 404 |
| `POST /knowledge/libraries/{id}/index/rebuild` | `{mode:"missing"\|"full"}` | 202 `{job_id, state:"queued", library_id, mode}` | 400 `invalid_mode`；404；409 `index_job_running`；503 `embedding_unavailable` |
| `GET /knowledge/libraries/{id}/index/jobs/{job_id}` | — | `{job_id, library_id, space_id, mode, state, processed, total, error, created_at, updated_at}` | 404 `job_not_found` |

`state ∈ empty | ready | partial | indexing | error`，由一次聚合查询得出（`documents` = ready 文档数，
`chunks` = 当前版本切片数，`vectors` = 该库文档在 active 空间的向量数，`missing_vectors = chunks - vectors`）。
`POST .../index/rebuild` 只作用于该库：`missing` 补嵌缺失向量，`full` 先删该库文档在 active 空间的向量再重嵌；
返回 202 后由后台线程执行，轮询作业端点取进度。**不触发其他库的重建**。

## 5. 兼容矩阵（旧端点一个都不删）

| 旧端点 | A9a 处置 | 证据/说明 |
|---|---|---|
| `GET /knowledge/libraries` | **保留并扩展**（响应只增键：`name/description/type/builtin/source_kind/status/created_at/updated_at/revision`，`retrieval`/`generation`/`ai_access`/`default_library_id`/`count` 逐字不变） | 现有桌面「选库下拉」与授权卡消费旧键 |
| `POST /knowledge/files` | 保留（主路径不变）；新增：`library_id=gallery` → 400 `library_type_mismatch`；音视频 → 415 `unsupported_media`（文案明确） | 此前音视频会被 `file_parser` 降级成乱码文本入库 |
| `GET /knowledge/files` | 保留（全量 + `?library_id=` 过滤）；响应键不变；`status='deleted'` 的图库条目不再出现 | 图库条目走条目端点，不进资料列表 |
| `GET/DELETE /knowledge/files/{doc_id}` | 保留；日记 403 语义不变 | — |
| `POST /files`、`GET/DELETE /files/{kb_id}`、`POST /files/{kb_id}/promote` | 保留（deprecated 标记不变）；新增音视频 415 `unsupported_media` | 聊天资料三档路由不变 |
| `GET/PUT /knowledge/access*` | 保留；目录并集新增内置 `gallery`（`ai_access` 默认 `false`） | 授权仍是 `state/library_access.json` 唯一权威 |
| `GET /knowledge/embeddings/*` | 不变 | 逐库 embedding 未开启 |

**破坏性变化**：无。新增的 415（音视频）、400（图库拒收文本 / 资料库拒收图片）都只作用于此前会产生
错误数据或乱码的请求，属于修正。旧客户端不调用任何新端点，行为不变。

## 6. 权限与授权

```
① 管理面（写）：单一 API token 已鉴权 → 建库/改库/传文件/删条目/清空最近删除
② AI 访问面（读）：library_access.ai_access 逐库开关；gallery 默认 false；未授权库不检索、不注入
③ 路径面（工具读）：LibraryReadGate 不变（只对有目录实体的库生效；upload/gallery 库没有目录）
```

上新与授权解耦：**上传不受 `ai_access` 限制**（用户总能管理自己的库），只有模型可读性受它控制。
软删除库时尽力把 `ai_access` 置 `false`（授权记录不可写时只告警，因为记录缺席/损坏时检索本就为空集）。

## 7. 事件（本阶段不做，标记为待办）

`knowledge-libraries-architecture.md` §4.8 要求新增 6 行库事件（`knowledge_library_created` 等）。
A9a **不写事件**：库 CRUD 目前同步跑在线程池里，事件追加需要装配根的异步 writer 与哈希链，
属于装配改造而非本阶段范围。A9a 不改 `configs/event_registry.yaml`（避免留下没有生产者的死契约），
在 `A9a.status.txt` 记为「未做，A9b 待补」。

## 8. 待确认（不自行假设）

1. **删库是否物理删除原件**：本阶段取可恢复软删除（`status='archived'`，文档、切片、向量、原件全保留），
   不提供 `purge`。设计文档 §7.4 只给了「默认 trash + 显式 `purge_asset=true`」的建议，未定论。
2. **库标识生成规则**：`POST /knowledge/libraries` 不接受自定义 `library_id`，服务端生成 `lib_<8 位十六进制>`。
   若产品希望「用中文名做标识」或「用户可自定义标识」，需要先定 URL 编码与重名规则。
3. **图库条目收藏来源**：`POST .../items` 接受任意 `asset_id` 引用（对话里点「收藏」直接传 `ast_`）。
   是否需要「只允许收藏图片类资产」的强校验（当前按资产扩展名判定，非图片 400 `unsupported_media_type`）。
4. **缩略图生成**（见 §4.3 注）：A9a 只给预览地址，不做服务端切图。

## 9. 验收口径（A9a）

1. `python -m compileall -q src scripts` 与 `python -m pytest tests -q` 全绿（PG 未配置时集成用例 skip 并记录）。
2. 迁移 015 在空库与既有库上都幂等；`default/diary/gallery` 三行必在；旧 `library_id` 全部有库行（回填）。
3. 库 CRUD：内置库删不掉（403）、`diary` 只读、类型改动需要空库（409）、revision 乐观锁（409 带 `current_revision`）。
4. 图库：上传/收藏 → 条目可见 → 备注/标签/相册编辑 → 文本搜索命中 → 删除进最近删除 → 恢复 → 到期或清空后
   文档、切片、向量同时消失；`gallery` 的 `ai_access` 默认 `false`。
5. 类型拦截：文本库拒收图片上传（400）、图库拒收文本（400）、音视频一律 415 `unsupported_media`。
6. 逐库重建只影响该库：重建 A 库前后 B 库的 `vectors` 计数不变（集成用例，无 DSN 时跳过）。
