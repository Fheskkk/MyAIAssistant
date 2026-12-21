# web 接口清单（A4 拆分后）

本文件是 `src/adapters/web` 的路由 × handler × 归属 router 映射表，与
`WebAdapter._register_routes()` 的注册顺序一致。快照测试
`tests/unit/test_web_route_snapshot.py` 冻结了「HTTP 方法 + 路径 + handler 名 + 顺序」，
任何改名/改路径都会让它失败——handler 名同时是 OpenAPI `operationId` 的来源。

约定：

- 路由只在 `src/adapters/web/routers/*.py` 注册；`WebAdapter._register_routes()`
  按表内顺序委托，鉴权中间件与 CORS 只有一处实现。
- handler 只做协议转换：解析请求 → 调用注入的域服务/适配器方法 → 映射成响应。
- 依赖一律由装配根 `src/main.py` 注入；web 侧不再自装知识面、MCP 桥或灵魂管理服务
  （缺席 = 按表内说明声明式 503）。
- 新增顶层路由前缀时不再需要同步反代：`scripts/web_proxy.py` 只做全量透传（不区分
  静态/API）；未命中路径一律 404 JSON（本服务端不含浏览器网页版，不注册 SPA 壳，
  也没有静态资源前缀清单）。
- A7 命名收口：`/recall/status` 与 `/knowledge/embeddings/*` 是规范路径；
  `/memory/status`、`/memory/embedding/*` 在 OpenAPI 标 `deprecated`，保留一个发布周期，
  映射见 `docs/design/observability.md`。`/memory/sensitive/*` 为内部诊断/运维面。
- `GET /openapi.json`、`/docs`、`/redoc` 是 FastAPI 自带面，**出厂不注册**：只有
  `ASSISTANT_WEB_DOCS=1` 的开发态才追加这四条路由，且仍受 Bearer token 约束
  （公开文件豁免只覆盖品牌头像/名称与形象模型文件，不含接口文档面）。


## `routers/chat.py` —— 对话、任务与会话

依赖注入面：`storage`（T0 写入口）、`queue`（信箱）、`kernel_ref`（取消/运行态钩子）、`ingest_scheduler`、`confirm_flow`、`task_service` / `task_supervisor`、`hub`（WS 注册表）、`asr_client` + `asset_store`（上行）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| POST | `/chat` | `chat` |
| POST | `/chat/stop` | `chat_stop` |
| POST | `/tasks` | `create_task` |
| GET | `/tasks` | `list_tasks` |
| GET | `/tasks/{task_id}` | `get_task` |
| POST | `/tasks/{task_id}/cancel` | `cancel_task` |
| POST | `/session` | `session_alloc` |
| WS | `/stream/{session_id}` | `stream` |
| WS | `/stream/{session_id}/audio` | `stream_audio` |

两条 WS 的帧类型、必填字段、顺序、重连、错误与关闭码见
`docs/design/ws-protocol.md`（代码常量唯一源 `src/adapters/web/ws_contract.py`）。
下行不含 `tool_call`；确认终态经 `confirm_result` 帧 + `POST /chat` 响应体的
`confirm` 键双通道回执。

## `routers/history.py` —— 历史时间线

依赖注入面：`storage`（事件流读面）、`spool_append`（降级保全）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/history` | `global_history` |
| GET | `/history/voice` | `history_voice` |
| GET | `/history/{session_id}` | `history` |
| GET | `/sessions` | `sessions` |
| DELETE | `/sessions/{session_id}` | `end_session` |

## `routers/config.py` —— 配置与品牌

依赖注入面：`provider_admin`（providers 名清单）、`model_override`（内存覆盖）、`brand_store`（品牌名/头像）、`setup_status_source`（首次安装配置状态零参数据源）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/config` | `get_config` |
| PUT | `/config` | `put_config` |
| GET | `/config/setup-status` | `setup_status` |
| GET | `/config/brand` | `get_brand_config` |
| POST | `/config/brand/avatar/{role}` | `upload_brand_avatar` |
| DELETE | `/config/brand/avatar/{role}` | `delete_brand_avatar` |

`GET /config/setup-status` 是首次安装的只读配置就绪状态（`ready` / `missing` /
`items` / `required_missing` / `config`），完全空配置也照常 200；字段与错误码见
`docs/design/setup-status.md`。`POST /chat` 在对话模型缺失时返回 503
`model_not_configured`（同一契约文档）。

## `routers/knowledge.py` —— 资料与知识库

依赖注入面：`kb`（KnowledgeBase 鸭子面，`{doc_id}/promote` 与旧集合写路径）、`knowledge_store`（PG 文档面）、`library_access`（库级授权）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| POST | `/files` | `legacy_upload_file_gone`（410，不进 OpenAPI） |
| GET | `/files/{kb_id}` | `legacy_file_meta_gone`（410，不进 OpenAPI） |
| DELETE | `/files/{kb_id}` | `legacy_delete_file_gone`（410，不进 OpenAPI） |
| POST | `/files/{kb_id}/promote` | `legacy_promote_file_gone`（410，不进 OpenAPI） |
| GET | `/knowledge/libraries` | `knowledge_libraries` |
| GET/POST | `/knowledge/libraries/{library_id}/files` | `library_files_list` / `library_files_upload`（410，不进 OpenAPI） |
| GET/DELETE | `/knowledge/libraries/{library_id}/files/{doc_id}` | `library_file_detail` / `library_file_delete`（410，不进 OpenAPI） |
| POST | `/knowledge/files/{doc_id}/promote` | `knowledge_file_promote` |
| GET | `/knowledge/files` | `knowledge_files_list` |
| POST | `/knowledge/files` | `knowledge_files_upload` |
| GET | `/knowledge/files/{doc_id}` | `knowledge_file_detail` |
| DELETE | `/knowledge/files/{doc_id}` | `knowledge_file_delete` |

旧 `/files*` 与旧按库资料 `/knowledge/libraries/{id}/files*` 只保留 410 声明：不读
知识面、不写数据、不在 OpenAPI；唯一资料入口是 `/knowledge/files*`。删除资料是
硬删除 + 墓碑 + 原件物理清理。

## `routers/knowledge_libraries.py` —— 库实体与图库（A9a）

依赖注入面：`library_service`（库 CRUD/保护位/**硬删除 + 原件清理**/索引状态与重建）、
`gallery_service`（图库条目/相册/标签/最近删除）、`knowledge_store`（按库文件）、
`asset_store` + `vision_client`（图片入库的 caption）。未注入 = 端点族声明式 503。

| 方法 | 路径 | handler |
| --- | --- | --- |
| POST | `/knowledge/libraries` | `library_create` |
| GET | `/knowledge/libraries/{library_id}` | `library_detail` |
| PATCH | `/knowledge/libraries/{library_id}` | `library_update` |
| DELETE | `/knowledge/libraries/{library_id}` | `library_delete` |
| POST | `/knowledge/libraries/{library_id}/restore` | `library_restore` |
| GET | `/knowledge/libraries/{library_id}/index` | `library_index_status` |
| POST | `/knowledge/libraries/{library_id}/index/rebuild` | `library_index_rebuild` |
| GET | `/knowledge/libraries/{library_id}/index/jobs/{job_id}` | `library_index_job` |
| GET | `/knowledge/libraries/{library_id}/files` | `library_files_list` |
| POST | `/knowledge/libraries/{library_id}/files` | `library_files_upload` |
| GET | `/knowledge/libraries/{library_id}/files/{doc_id}` | `library_file_detail` |
| DELETE | `/knowledge/libraries/{library_id}/files/{doc_id}` | `library_file_delete` |
| GET | `/knowledge/libraries/{library_id}/items` | `library_items_list` |
| POST | `/knowledge/libraries/{library_id}/items/batch` | `library_items_batch` |
| POST | `/knowledge/libraries/{library_id}/items` | `library_item_reference` |
| POST | `/knowledge/libraries/{library_id}/images` | `library_image_upload` |
| GET | `/knowledge/libraries/{library_id}/items/{doc_id}` | `library_item_detail` |
| PATCH | `/knowledge/libraries/{library_id}/items/{doc_id}` | `library_item_update` |
| DELETE | `/knowledge/libraries/{library_id}/items/{doc_id}` | `library_item_delete` |
| GET | `/knowledge/libraries/{library_id}/items/{doc_id}/thumbnail` | `library_item_thumbnail` |
| GET | `/knowledge/libraries/{library_id}/search` | `library_search` |
| GET | `/knowledge/libraries/{library_id}/storage` | `library_storage` |
| GET | `/knowledge/libraries/{library_id}/albums` | `library_albums_list` |
| POST | `/knowledge/libraries/{library_id}/albums` | `library_album_create` |
| PATCH | `/knowledge/libraries/{library_id}/albums/{album_id}` | `library_album_update` |
| DELETE | `/knowledge/libraries/{library_id}/albums/{album_id}` | `library_album_delete` |
| GET | `/knowledge/libraries/{library_id}/tags` | `library_tags_list` |
| POST | `/knowledge/libraries/{library_id}/tags` | `library_tag_create` |
| PATCH | `/knowledge/libraries/{library_id}/tags/{tag_id}` | `library_tag_update` |
| DELETE | `/knowledge/libraries/{library_id}/tags/{tag_id}` | `library_tag_delete` |
| GET | `/knowledge/libraries/{library_id}/trash` | `library_trash_list` |
| POST | `/knowledge/libraries/{library_id}/trash/{doc_id}/restore` | `library_trash_restore` |
| DELETE | `/knowledge/libraries/{library_id}/trash` | `library_trash_purge` |

## `routers/diary.py` —— 日记

依赖注入面：`diary_service`（内置日记知识库）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/diary` | `diary_list` |
| GET | `/diary/calendar` | `diary_calendar` |
| GET | `/diary/{day}` | `diary_read` |
| PUT | `/diary/{day}` | `diary_save` |
| POST | `/diary/import` | `diary_import` |

## `routers/accounting.py` —— 账本

依赖注入面：`accounting_service`（本地 SQLite 账本）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/accounting/categories` | `accounting_categories` |
| POST | `/accounting/categories` | `accounting_category_create` |
| PUT | `/accounting/categories/{category_id}` | `accounting_category_update` |
| DELETE | `/accounting/categories/{category_id}` | `accounting_category_delete` |
| POST | `/accounting/categories/{category_id}/move` | `accounting_category_move` |
| GET | `/accounting/meta` | `accounting_meta` |
| GET | `/accounting/template` | `accounting_template` |
| GET | `/accounting/transactions` | `accounting_transactions` |
| POST | `/accounting/transactions` | `accounting_transaction_create` |
| GET | `/accounting/transactions/{txn_id}` | `accounting_transaction_read` |
| PUT | `/accounting/transactions/{txn_id}` | `accounting_transaction_update` |
| DELETE | `/accounting/transactions/{txn_id}` | `accounting_transaction_delete` |
| GET | `/accounting/stats` | `accounting_stats` |
| POST | `/accounting/import` | `accounting_import` |
| GET | `/accounting/export` | `accounting_export` |

## `routers/media.py` —— 资产与语音/图片入站

依赖注入面：`asset_store`（资产字节唯一读写面）、`asr_client`、`vision_client`、`chat_vision_probe`、`tts_client`、`_ingest_kb_image`（图片资料支路）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/assets/{ast_id}` | `get_asset` |
| POST | `/audio` | `audio_ingest` |
| POST | `/images` | `image_ingest` |

## `routers/mcp.py` —— MCP 管理

依赖注入面：`mcp`（McpBridge 鸭子面；缺席 = 503，不再探测进程活动桥）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/mcp/servers` | `mcp_servers` |
| POST | `/mcp/servers` | `mcp_add_server` |
| PUT | `/mcp/servers/{name}` | `mcp_update_server` |
| DELETE | `/mcp/servers/{name}` | `mcp_delete_server` |
| POST | `/mcp/reload` | `mcp_reload` |

## `routers/model_config.py` —— 模型渠道与语音渠道管理

依赖注入面：`provider_admin`（模型渠道/用途/余额）、`speech_admin`（语音渠道/参数/试听）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/config/providers` | `providers_list` |
| POST | `/config/providers` | `providers_add` |
| PUT | `/config/providers/{name}` | `providers_update` |
| DELETE | `/config/providers/{name}` | `providers_delete` |
| GET | `/config/providers/{name}/models` | `providers_models` |
| GET | `/config/providers/{name}/balance` | `providers_balance` |
| GET | `/config/channel-presets` | `channel_presets` |
| GET | `/config/models` | `models_list` |
| PUT | `/config/models` | `models_upsert` |
| DELETE | `/config/models` | `models_delete` |
| GET | `/config/roles` | `roles_view` |
| PUT | `/config/roles/{role}` | `role_set` |
| GET | `/config/speech/providers` | `speech_providers_list` |
| POST | `/config/speech/providers` | `speech_providers_add` |
| PUT | `/config/speech/providers/{name}` | `speech_providers_update` |
| DELETE | `/config/speech/providers/{name}` | `speech_providers_delete` |
| GET | `/config/speech/roles` | `speech_roles_view` |
| PUT | `/config/speech/roles/{role}` | `speech_role_set` |
| GET | `/config/speech/params` | `speech_params_view` |
| PUT | `/config/speech/params` | `speech_params_set` |
| POST | `/config/speech/tts/test` | `speech_tts_test` |

## `routers/system.py` —— 系统、记忆状态与治理

依赖注入面：`soul_operations`（灵魂账本）、`conversation_index_source`、`capability_status_source` / `capability_probe_source`、`sensitive_governance` / `sensitive_assets_source`、`brand_store`、`library_access`、`storage`（身份/版本读取）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/recall/status` | `recall_status` |
| GET | `/memory/status`（deprecated） | `memory_status` |
| GET | `/soul/operations/{request_id}` | `status` |
| GET | `/soul/history` | `history` |
| GET | `/soul/history/{version}` | `version` |
| GET | `/config/capabilities` | `capability_status` |
| POST | `/config/capabilities/probe` | `capability_probe` |
| GET | `/knowledge/embeddings/spaces` | `knowledge_embedding_spaces` |
| POST | `/knowledge/embeddings/spaces` | `knowledge_embedding_build` |
| GET | `/knowledge/embeddings/jobs/{job_id}` | `knowledge_embedding_job` |
| POST | `/knowledge/embeddings/spaces/{space_id}/switch` | `knowledge_embedding_switch` |
| POST | `/knowledge/embeddings/jobs/{job_id}/retry` | `knowledge_embedding_retry` |
| POST | `/knowledge/embeddings/spaces/{space_id}/probe` | `knowledge_embedding_probe` |
| GET | `/memory/embedding/spaces`（deprecated） | `embedding_spaces` |
| POST | `/memory/embedding/spaces`（deprecated） | `embedding_build` |
| GET | `/memory/embedding/jobs/{job_id}`（deprecated） | `embedding_job` |
| POST | `/memory/embedding/spaces/{space_id}/switch`（deprecated） | `embedding_switch` |
| POST | `/memory/embedding/jobs/{job_id}/retry`（deprecated） | `embedding_retry` |
| POST | `/memory/embedding/spaces/{space_id}/probe`（deprecated） | `embedding_probe` |
| GET | `/config/rerank` | `rerank_status` |
| PUT | `/config/rerank` | `rerank_update` |
| POST | `/memory/sensitive/preview`（内部诊断） | `preview` |
| POST | `/memory/sensitive/requests`（内部诊断） | `submit` |
| GET | `/memory/sensitive/requests/{request_id}`（内部诊断） | `status` |
| POST | `/memory/sensitive/requests/{request_id}/retry`（内部诊断） | `retry` |
| POST | `/memory/sensitive/requests/{request_id}/undo`（内部诊断） | `undo` |
| GET | `/memory/sensitive/assets`（内部诊断） | `assets` |
| POST | `/memory/sensitive/erase`（内部诊断，始终 409） | `erase` |
| PUT | `/config/brand/names` | `put_brand_names` |
| GET | `/knowledge/access` | `get_knowledge_access` |
| PUT | `/knowledge/access/{library_id}` | `put_knowledge_access` |
| GET | `/soul` | `soul_view` |
| GET | `/identity` | `identity` |
| GET | `/version` | `version` |
| GET | `/healthz` | `healthz` |

## `routers/monitor.py` —— 监测

依赖注入面：`monitor_clock` / `monitor_log_dir` / `proactive_status_source`；聚合逻辑在 `adapters/web/monitor.py`（只读）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/monitor/storage` | `monitor_storage` |
| GET | `/monitor/eventstream` | `monitor_eventstream` |
| GET | `/monitor/projections` | `monitor_projections` |
| GET | `/monitor/refine` | `monitor_refine` |
| GET | `/monitor/refine/status` | `monitor_refine_status` |
| GET | `/monitor/tasks` | `monitor_tasks` |
| GET | `/monitor/llm` | `monitor_llm` |
| GET | `/monitor/proactive` | `monitor_proactive` |
| GET | `/monitor/speech` | `monitor_speech` |

## `routers/companion.py` —— 形象与头像

依赖注入面：`companion_config`（装配根装载注入）、`avatar_store`（目录型形象注册表）、`default_avatar_service`（初始形象后台下载/状态面）、`asset_store`（形象文件投递）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/companion/config` | `companion_config` |
| GET | `/companion/resources/manifest` | `companion_resource_manifest` |
| GET | `/companion/default-avatar/status` | `companion_default_avatar_status` |
| POST | `/companion/default-avatar/ensure` | `companion_default_avatar_ensure` |
| POST | `/companion/default-avatar/skip` | `companion_default_avatar_skip` |
| POST | `/companion/default-avatar/retry` | `companion_default_avatar_retry` |
| GET | `/companion/avatars` | `companion_avatars` |
| GET | `/companion/avatars/{avatar_id}` | `companion_avatar_descriptor` |
| POST | `/companion/avatars/{avatar_id}/activate` | `companion_avatar_activate` |
| POST | `/companion/avatars/import` | `companion_avatar_import` |
| GET | `/companion/avatars/{avatar_id}/export` | `companion_avatar_export` |
| DELETE | `/companion/avatars/{avatar_id}` | `companion_avatar_delete` |
| POST | `/companion/avatars/deactivate` | `companion_avatar_deactivate` |
| GET | `/companion/avatars/{avatar_id}/files/{file_path:path}` | `companion_avatar_file` |

## `routers/notes.py` —— AI 文档区（AI 的笔记，只读）

依赖注入面：`notes_service`（`NotesStore`，装配根 main 注入；缺席 = 两个端点不注册）。

| 方法 | 路径 | handler |
| --- | --- | --- |
| GET | `/notes/tree` | `notes_tree` |
| GET | `/notes/file` | `notes_file` |

- `/notes/file` 用 **query 参数** `path=`（相对 `data/notes/` 的 POSIX 路径，客户端
  `encodeURIComponent` 一次，服务端只解码一次），不用 `{path:path}` 路径段。
- **没有任何客户端写接口**：`/notes` 前缀下只有这两个 `GET`；`POST/PUT/PATCH/DELETE`
  一律 405 `method_not_allowed`。写只发生在 AI 的 `notes_*` 工具调用里。
- 错误码：`notes_invalid_path`(400) / `notes_not_found`(404) / `notes_too_large`(413) /
  `notes_unsupported_type`(415) / `notes_unavailable`(503)。
- 契约细节见 `docs/design/ai-workspace.md` §5。
