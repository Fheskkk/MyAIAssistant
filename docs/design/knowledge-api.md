# 知识资料入口契约（唯一入口 `/knowledge/files`）

> 范围：资料文件的上传/列表/详情/删除/转长期、内置库归属、删除不复活语义与
> 检索工具合并。图库条目、逐库索引作业、逐库 embedding 的完整端点表以
> [knowledge-gallery.md](knowledge-gallery.md) 与
> [knowledge-libraries-architecture.md](knowledge-libraries-architecture.md) 为准。
> 性质：接口契约（先于实现）。本期只改服务端；桌面/安卓改造清单见
> `docs/design/api-contract-audit.md` P1-3 与 `docs/changelogs/server.md` 本轮条目。

## 0. 一句话结论

资料只有**一套入口、一套身份**：

- 入口：`/knowledge/files*`（上传、列表、详情、删除、`{doc_id}/promote`）。
- 身份：`doc_id`（全局唯一）+ `library_id`（归属库）。
- 旧 `/files*` 不再提供业务实现，只返回 **410 `endpoint_gone`**；OpenAPI 中不再出现。
- 旧 `file_search` 工具名下线，大文件检索统一为 `knowledge_search(scope="files")`。
- `default`、`diary`、`gallery` 都是知识库；普通资料列表默认排除日记与图库，
  显式 `?library_id=` 才按库查看；日记始终只读。
- 删除是**不可恢复的硬删除**：文档/切片/向量/库行与原件一起清理，删除事实写
  墓碑；重建索引、目录同步、备份恢复对账都不得复活已删内容。

## 1. 资料身份

| 事实 | 契约 |
|---|---|
| 唯一身份 | `doc_id`（`knowledge_documents.doc_id`，主键） |
| 归属 | `library_id`；缺省 `default` |
| 旧入口的 `kb_id` | 与 `doc_id` **同值**（集合路径以 `doc_id=kb_id` 落库）；新契约只暴露 `doc_id`，旧字段不再返回 |
| 列表条目范围 | 仅 `mode='document'` 的资料（上传/设置页入库）；会话临时件（`scope='session'`）、目录摄取（`mode='ingested'`）、大文件专属域（`mode='file_search'`）不进资料列表 |
| 内置库 | `default`（聊天/上传缺省）、`diary`（日记，资料面**只读**）、`gallery`（图库，条目走图库端点） |

所有资料响应统一带 `doc_id` 与 `library_id`；不再有 `kb_id` 作为第二身份。

## 2. 路由表（唯一入口）

### 2.1 `/knowledge/files`（唯一主路径）

| 方法 路径 | 请求 | 成功响应 | 错误码 |
|---|---|---|---|
| `GET /knowledge/files` | `?library_id=`、`?q=`、`?status=`、`?limit=`、`?cursor=`（均可选） | `{documents:[Document], count, total, total_bytes, limit, next_cursor}` | 400 `invalid_library`；422 `validation_error`（`limit` 非整数）；503 `pg_failed` |
| `POST /knowledge/files` | multipart `file`、`library_id?` | 201 新资料 / 200 重复（`duplicate:true`） | 400 `invalid_library`；403 `library_readonly`（日记）；404 `library_not_found`（库已硬删除）；413；415 `unsupported` / `unsupported_media`；422 `empty_text` / `parse_failed`；503 `asset_store_missing` / `storage_failed` / `pg_failed` |
| `GET /knowledge/files/{doc_id}` | — | `Document` + `summary` / `preview` / `chunks[]` | 404；503 |
| `DELETE /knowledge/files/{doc_id}` | — | `{deleted, status:"ok"}` | 403 `library_readonly`（日记）；404；503 |
| `POST /knowledge/files/{doc_id}/promote` | — | `{proposal_id, scene:"promote_to_permanent", doc_id, session_id, status:"pending_confirmation"}` | 400 `invalid_content`（非会话临时件）；410 `gone`（资料不存在）；503 确认流未装配 |

`Document` 键：`doc_id, filename, library_id, content_type, ext, size, sha256,
asset_id, status, error, created_at, version, chunk_count, updated_at`。

#### 2.1.1 列表分页

- `limit` 缺省 50，收口到 1..200；`cursor` 原样回传上一页 `next_cursor`，不透明。
- 排序 `created_at DESC, doc_id`；键集分页，新增/删除不会造成重复或跳项。
- `total` / `total_bytes` 是**过滤后全量口径**，与 `cursor`/`limit` 无关。
- 非法/手改游标按第一页降级，不报 5xx。

### 2.2 旧 `/files*`（已下线，只留 410）

| 方法 路径 | 处置 |
|---|---|
| `POST /files` | 410 `endpoint_gone`；改用 `POST /knowledge/files` |
| `GET /files/{kb_id}` | 410 `endpoint_gone`；改用 `GET /knowledge/files/{doc_id}` |
| `DELETE /files/{kb_id}` | 410 `endpoint_gone`；改用 `DELETE /knowledge/files/{doc_id}` |
| `POST /files/{kb_id}/promote` | 410 `endpoint_gone`；改用 `POST /knowledge/files/{doc_id}/promote` |
| `GET/POST /knowledge/libraries/{id}/files` | 410 `endpoint_gone`；改用 `/knowledge/files?library_id=<id>` |
| `GET/DELETE /knowledge/libraries/{id}/files/{doc_id}` | 410 `endpoint_gone`；改用 `/knowledge/files/{doc_id}` |

这些 410 路由：

- `include_in_schema=False`，不进 OpenAPI；
- 不读知识面、不写任何数据，不是第二套实现；
- 旧客户端得到明确下线答复，不会静默失败。

**下线时间**：本版本立即切断（无业务双轨）。下一个发布周期可直接删除四个 410
声明，届时旧路径变为 404。迁移路径就是上表的新路径，参数名从 `kb_id` 改为
`doc_id`，值不变。

## 3. 内置库与列表过滤（服务端查询层）

1. **普通列表默认排除日记与图库**：不传 `library_id` 时，
   `library_id IN ('diary','gallery')` 不出现在 `/knowledge/files`。
2. **显式按库查**：`?library_id=<id>` 只返回该库；`library_id=diary` 可只读查看
   日记索引，`library_id=gallery` 可查看图库条目文档。日记上传/删除仍 403。
3. **只列资料**：`mode='document'`（会话临时件、目录摄取、大文件域不在列表里）。
4. **搜索与状态过滤在查询层**：`?q=`（文件名/失败原因模糊）与 `?status=` 与分页
   同一条 SQL 形状生效；客户端不得对已加载页本地筛选。
5. **墓碑排除**：已删除 `doc_id`（存在删除墓碑）在读面也排除，作为旧备份/坏数据
   恢复后的兜底。

「记忆页资料列表按库过滤、隐藏日记」不需要客户端本地过滤：桌面/安卓都直接使用
服务端 `library_id`/`q`/`status` 与 `total`/`total_bytes`。

## 4. 删除语义（不可恢复 + 不复活）

### 4.1 删资料

| 步骤 | 行为 |
|---|---|
| 1 | 同一事务写 `knowledge_document_tombstones`（doc_id/library_id/sha256/scope/reason） |
| 2 | 同一事务删 `knowledge_chunk_vectors`（全部空间、全部版本） |
| 3 | 同一事务删 `knowledge_documents`（级联版本/chunk/图库侧表） |
| 4 | 提交后按引用计数清理原件：仍被其他文档或会话事件引用 → 保留；否则 `AssetStore.purge` **物理删除**（活动文件与 trash 副本都删） |
| 读面 | 列表/详情/检索切片/续读都排除墓碑身份 |
| 自动路径 | 集合 upsert（目录同步/重建）先查墓碑，命中即跳过 |
| 显式重传 | 用户重新上传同一内容 = 新动作：上传成功后清除该 `doc_id` 墓碑，允许重建 |

内置日记库例外：`DELETE /knowledge/files/{diary_doc}` → 403 `library_readonly`。
日记索引的权威是日记原文，删索引会被夜间对账重建，因此资料面不提供删除。

### 4.2 删知识库

`DELETE /knowledge/libraries/{library_id}?confirm=<library_id>`：

1. 内置库（`default`/`diary`/`gallery`）→ 403 `library_builtin_protected`；
2. 缺 `confirm` → 400 `confirm_required`；
3. 该库有排队/运行中的重建作业 → 409 `index_job_running`；
4. 同一事务写 `knowledge_library_tombstones` + 该库全部文档墓碑，删文档/切片/
   向量，最后删 `knowledge_libraries` 行（图库侧表、索引作业随外键级联）；
5. 提交后对不再被引用的原件执行物理删除；
6. 尽力关闭该库 `ai_access`（即使物理清理失败，也不再造出可检索面）。

响应：`{deleted:true, mode:"hard", library_id, documents_removed, assets_removed,
restorable:false}`。

`POST /knowledge/libraries/{id}/restore` 固定 **410 `endpoint_gone`**（`include_in_schema=False`，
不进 OpenAPI）：删库不可恢复。
历史版本遗留的 `status='archived'` 库行不再提供恢复入口；它们不出现在默认清单，
按后续清理项处理（见 §7）。

### 4.3 重建/同步/备份恢复为什么不会复活

| 路径 | 关闭方式 |
|---|---|
| 逐库重建索引 | 只读 `status='ready' && scope='permanent'` 且无墓碑的 chunk；已删文档无行、墓碑再兜底 |
| 目录同步 / 集合 upsert | `PgKnowledgeCollections._persist_document` 先查文档墓碑，命中跳过 |
| 日记夜间对账 | 日记库禁删；日记原文删除后 `_remove` 直接删索引，对账只按原文存在项重建 |
| 备份恢复 | 墓碑表进入 `_TABLES` 一起备份/恢复；`verify_knowledge` 校验墓碑数量，并检查 `documents JOIN tombstones` 的复活嫌疑数（必须为 0），否则恢复判失败 |
| 旧备份恢复 | 备份包是时间点快照：恢复到更早快照会回到那个时刻的数据状态；本契约保证的是恢复后不会被重建/同步再次索引“快照中已删除”的内容 |

## 5. 检索工具合并

| 现状 | 现在 |
|---|---|
| `knowledge_search(query, k, library_id)` | 唯一检索工具；增加 `scope`：`libraries`（默认）/ `files`；`files` 可用 `doc_id` 限定单个大文件 |
| `knowledge_libraries()` | 知识库目录（只读、无参数）：只列 `ai_access=true` 的库，字段 `library_id`、名称、说明、类型、文档数、更新时间；≤800 字符，超出按「文档数多 → 更新时间新」截断并注明「还有 N 个未显示」；说明为空显示「（未填写）」，无库只回一句空结果 |
| `file_search(query, kb_id)` | **已下线**：不再注册工具名、不再有按需激活槽；旧提示词/旧白名单调用会走未知工具拒绝面 |
| 两个工具可能命中同一份大文件 | 同一能力只有 `knowledge_search(scope="files")` 一个入口 |

职责边界：

- `read_file` / `list_files`：本地白名单目录内的文件（授权子树），不做语义检索。
- `knowledge_libraries`：已授权库的目录（只读投影，目录不进 system 段，只在调用时返回）；
  与 `knowledge_search` 同一授权口径，未授权库既不列出也不提示存在。
- `knowledge_search(scope=libraries)`：已授权知识库资料的语义检索；不确定库时先用
  `knowledge_libraries` 看目录，再用返回的库标识作为 `library_id`；不指定库时在全部
  已授权库内查找。
- `knowledge_search(scope=files)`：已入库大文件的定位检索（可限定单文件）。
- `knowledge_read`：按 `doc_id#seq` 续读文档当前版本的相邻片段。

内部 `mode='file_search'` / collection 名 `knowledge_file_{kb_id}` 是**存储域标记**，
不是对外工具名；保留它是为了兼容既有数据，不构成第二套检索入口。

## 6. 兼容窗口与回退

- **破坏性变化**：旧 `/files*` 立即 410；`file_search` 工具名移除；删库由软删改为
  硬删且 restore 410。第一方客户端当前只调用 `/knowledge/files*` 与库级资料端点，
  不调用旧 `/files*`；桌面端「恢复知识库」按钮需下一轮删除。
- **纯增量**：`endpoint_gone` 错误码、`knowledge_files/{doc_id}/promote` 新路径、
  删除响应里的 `mode:"hard"` / `documents_removed` / `assets_removed` /
  `restorable:false`。
- **回退**：代码回退后 017 迁移的两张墓碑表可原样保留（旧代码不读）；已硬删除的
  数据无法通过回退代码恢复。回退不会自动重建已删内容。

## 7. 后续清单（本期不做/需产品确认）

1. 历史 `status='archived'` 库行的清理（含原件物理删除）。
2. 图库「最近删除」与删库物理删除的交互：删库时整库清理，不保留 30 天最近删除。
3. 客户端：桌面删除「恢复知识库」入口与 `restoreLibrary` helper；安卓确认无旧
   `/files` 调用；两端补齐删库二次确认文案「不可恢复、会释放空间」。

## 8. 验收口径

1. `/knowledge/files*` 是唯一资料入口；旧 `/files*` 请求 410 且不在 OpenAPI。
2. 列表默认不出现 `diary` / `gallery`；显式 `library_id` 才按库返回。
3. 删除日记文档 403；删除普通资料后列表/详情/检索同时消失。
4. 删除写墓碑；自动集合写入与备份恢复对账都拒绝复活。
5. `knowledge_search(scope="files")` 可用；`file_search` 工具名不存在。
6. 删库硬删除并返回 `restorable:false`；restore 接口 410 且不在 OpenAPI。
