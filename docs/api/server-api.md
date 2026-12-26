# 服务端接口说明书（自动生成）

> 本文件由 `python scripts/generate_openapi.py` 生成，请勿手改；
> CI 用同一脚本的 `--check` 校验它与代码一致。

- 标题：MyAIAssistant 服务端 API
- 版本：0.11.0
- 鉴权：除 `GET /healthz`（仅回环可达）外，全部接口要求 `Authorization: Bearer <ASSISTANT_API_TOKEN>`。
- 错误信封：`{"error": "<稳定错误码>", "detail": "<中文提示>"}`；`error` 可枚举（见文末错误码表），`detail` 恒为一句中文。
- 请求编号：每个接口响应带 `X-Request-ID`（CORS 预检除外），错误体带同值 `request_id`，服务端日志用同一编号；客户端可传入合法编号（8–64 字符，字母/数字/`.`/`_`/`-`）关联追踪，非法值由服务端替换。401 带 `WWW-Authenticate: Bearer`。
- 说明：成功状态码列取自 OpenAPI 自动声明；异步端点实际返回 202、创建端点可能返回 201/200（schema 尚未逐条声明真实成功码，见审计 P2-8）。

## 接口分组

### 对话

发消息、停止与后台任务。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| POST | `/chat` | POST /chat {text} → 先落盘 → 后入队 → 202（"收到"即返回，处理是 | 200, 401, 422, 500 |
| POST | `/chat/stop` | POST /chat/stop {turn_ref} → 接受停止（信号已置位）。 | 200, 401, 422, 500 |
| GET | `/tasks` | List Tasks | 200, 401, 500 |
| POST | `/tasks` | POST /tasks → 接受后台任务（202，任务 id 立即可查询）。 | 200, 401, 422, 500 |
| GET | `/tasks/{task_id}` | Get Task | 200, 401, 404, 422, 500 |
| POST | `/tasks/{task_id}/cancel` | 取消被接受才返回 202；终态任务 409，未知任务 404。 | 200, 401, 404, 422, 500 |

### 历史

全局时间线与消息查找。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/history` | GET /history：唯一历史主路径（只读分页）。 | 200, 401, 422, 500 |
| GET | `/history/voice` | GET /history/voice：交付事实附带的资产引用映射（只读）。 | 200, 401, 500 |
| GET | `/history/search` | GET /history/search：全局历史关键词查找（只读，覆盖全部历史）。 | 200, 401, 422, 500 |

### 知识库

知识库实体、资料、图库与索引。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/knowledge/libraries` | 逻辑知识库清单与逐库生效方案。 | 200, 401, 422, 500 |
| POST | `/knowledge/libraries` | POST /knowledge/libraries：建自建库（文本/图片/混合；可选 embedding_space_id 绑定向量空间）。 | 200, 401, 422, 500 |
| GET | `/knowledge/files` | GET /knowledge/files：资料列表（唯一主路径，游标分页）。 | 200, 401, 422, 500 |
| POST | `/knowledge/files` | Knowledge Files Upload | 200, 401, 422, 500 |
| GET | `/knowledge/files/{doc_id}` | Knowledge File Detail | 200, 401, 404, 422, 500 |
| DELETE | `/knowledge/files/{doc_id}` | DELETE /knowledge/files/{doc_id}：移入「最近删除」（可恢复，保留 N 天）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}` | GET /knowledge/libraries/{id}：库详情（含有效向量空间 embedding 块与逐库索引状态）。 | 200, 401, 404, 422, 500 |
| PATCH | `/knowledge/libraries/{library_id}` | PATCH：改名/说明/类型（需空库）/AI 访问（委托授权面）/向量模型绑定（embedding_space_id，null=回继承默认空间）。 | 200, 401, 404, 422, 500 |
| DELETE | `/knowledge/libraries/{library_id}` | DELETE：把自建库整体移入最近删除（可恢复，保留 N 天；需 confirm=<id>）。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/trash/restore` | POST .../trash/restore：把已删除的自建库从最近删除整库恢复。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/index` | Library Index Status | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/index/rebuild` | POST rebuild：只重建该库到它的有效向量空间（202 + 作业）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/index/jobs/{job_id}` | Library Index Job | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/items` | GET items：条目列表（unfiled=true 只看无相册；与 album_id 互斥）。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/items` | POST items：引用已有资产入图库（对话「收藏」，不复制字节）。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/items/batch` | POST batch：批量删除/恢复/加标签/去标签/改相册（逐条报告失败）。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/images` | POST images：上传图片入图库（caption 当正文 → 切块 → 可检索）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/items/{doc_id}` | Library Item Detail | 200, 401, 404, 422, 500 |
| PATCH | `/knowledge/libraries/{library_id}/items/{doc_id}` | Library Item Update | 200, 401, 404, 422, 500 |
| DELETE | `/knowledge/libraries/{library_id}/items/{doc_id}` | DELETE 条目：进「最近删除」（保留 N 天，`knowledge.trash.retention_days` 默认 30，可恢复）。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/items/{doc_id}/caption` | POST caption：用户手动为图库条目补生成画面描述（重读原件转写 → 更新正文并补嵌）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/items/{doc_id}/thumbnail` | 缩略图：服务端切图并缓存（最长边 480px，不放大）；超大像素/损坏/不支持格式回退原图。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/search` | GET search：图库文本检索（相关度排序、游标分页；不做以图搜图）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/storage` | GET storage：存储占用（在架/最近删除/按相册/未整理）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/albums` | Library Albums List | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/albums` | Library Album Create | 200, 401, 404, 422, 500 |
| PATCH | `/knowledge/libraries/{library_id}/albums/{album_id}` | Library Album Update | 200, 401, 404, 422, 500 |
| DELETE | `/knowledge/libraries/{library_id}/albums/{album_id}` | DELETE 相册：图回到「未整理」，不删图。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/tags` | Library Tags List | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/tags` | Library Tag Create | 200, 401, 404, 422, 500 |
| PATCH | `/knowledge/libraries/{library_id}/tags/{tag_id}` | Library Tag Update | 200, 401, 404, 422, 500 |
| DELETE | `/knowledge/libraries/{library_id}/tags/{tag_id}` | Library Tag Delete | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/trash` | GET trash：图库最近删除（统一回收站；保留 N 天；进入时惰性清理到期条目）。 | 200, 401, 404, 422, 500 |
| DELETE | `/knowledge/libraries/{library_id}/trash` | DELETE trash：清空图库最近删除（永久删除文档/切片/向量与原件，释放空间）。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/libraries/{library_id}/trash/{doc_id}/restore` | POST trash/{doc_id}/restore：恢复图库最近删除里的条目（补索引）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/libraries/{library_id}/trash/{doc_id}/thumbnail` | GET trash/{doc_id}/thumbnail：最近删除条目预览（鉴权后从回收目录取原件字节）。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/trash` | GET /knowledge/trash：统一最近删除（资料 / 图库 / 自建库）。 | 200, 401, 422, 500 |
| DELETE | `/knowledge/trash` | DELETE /knowledge/trash：清空最近删除（永久删除原件并释放空间）。 | 200, 401, 422, 500 |
| POST | `/knowledge/trash/{doc_id}/restore` | POST /knowledge/trash/{doc_id}/restore：恢复最近删除里的资料或图库条目。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/embeddings/spaces` | GET /knowledge/embeddings/spaces：向量空间清单（含默认空间与每个空间的绑定知识库）。 | 200, 401, 500 |
| POST | `/knowledge/embeddings/spaces` | POST /knowledge/embeddings/spaces：登记/启动向量空间构建作业。 | 200, 401, 500 |
| GET | `/knowledge/embeddings/jobs/{job_id}` | GET /knowledge/embeddings/jobs/{job_id}：构建/切换作业状态。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/embeddings/spaces/{space_id}/switch` | POST /knowledge/embeddings/spaces/{space_id}/switch：登记并启动切换默认空间的后台作业，立即返回作业（进度轮询作业/空间清单）；被库绑定的旧默认保持 active。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/embeddings/jobs/{job_id}/retry` | POST /knowledge/embeddings/jobs/{job_id}/retry：重试失败的构建/切换作业。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/embeddings/spaces/{space_id}/probe` | POST /knowledge/embeddings/spaces/{space_id}/probe：手动检测模型可用性。 | 200, 401, 404, 422, 500 |
| POST | `/knowledge/embeddings/spaces/{space_id}/archive` | POST /knowledge/embeddings/spaces/{space_id}/archive：归档空闲向量空间（只读保留）；默认空间或被库绑定的空间返回 409 space_in_use，构建中或有排队/运行中作业返回 409 space_busy。 | 200, 401, 404, 422, 500 |
| GET | `/knowledge/access` | GET /knowledge/access：库级 AI 访问授权视图（见 LibraryAccess.view）。 | 200, 401, 500 |
| PUT | `/knowledge/access/{library_id}` | PUT /knowledge/access/{library_id}：改单个库的 ai_access。 | 200, 401, 404, 422, 500 |

### 记忆与检索

原文索引、召回状态、向量空间与敏感内容治理。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/recall/status` | GET /recall/status（接口契约）：只读状态卡，只有 | 200, 401, 500 |
| GET | `/soul/operations/{request_id}` | Status | 200, 401, 404, 422, 500 |
| GET | `/soul/history` | History | 200, 401, 422, 500 |
| GET | `/soul/history/{version}` | Version | 200, 401, 404, 422, 500 |
| POST | `/memory/sensitive/preview` | Preview | 200, 401, 500 |
| POST | `/memory/sensitive/requests` | Submit | 200, 401, 500 |
| GET | `/memory/sensitive/requests/{request_id}` | Status | 200, 401, 404, 422, 500 |
| POST | `/memory/sensitive/requests/{request_id}/retry` | Retry | 200, 401, 404, 422, 500 |
| POST | `/memory/sensitive/requests/{request_id}/undo` | Undo | 200, 401, 404, 422, 500 |
| GET | `/memory/sensitive/assets` | Assets | 200, 401, 500 |
| POST | `/memory/sensitive/erase` | Erase | 200, 401, 500 |
| GET | `/soul` | GET /soul（接口契约）：灵魂层只读快照——三文件 MD 原文 | 200, 401, 500 |

### 日记

内置日记知识库。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/diary` | Diary List | 200, 401, 500 |
| GET | `/diary/calendar` | Diary Calendar | 200, 401, 422, 500 |
| GET | `/diary/{day}` | Diary Read | 200, 401, 404, 422, 500 |
| PUT | `/diary/{day}` | Diary Save | 200, 401, 404, 422, 500 |
| POST | `/diary/import` | Diary Import | 200, 401, 422, 500 |

### 账本

记账分类、流水、统计与导入导出。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/accounting/categories` | Accounting Categories | 200, 401, 422, 500 |
| POST | `/accounting/categories` | Accounting Category Create | 200, 401, 422, 500 |
| PUT | `/accounting/categories/{category_id}` | Accounting Category Update | 200, 401, 404, 422, 500 |
| DELETE | `/accounting/categories/{category_id}` | Accounting Category Delete | 200, 401, 404, 422, 500 |
| POST | `/accounting/categories/{category_id}/move` | Accounting Category Move | 200, 401, 404, 422, 500 |
| GET | `/accounting/meta` | 账本元信息（分类、账户等）——安卓端账本页在用（保留为客户端接口）。 | 200, 401, 500 |
| GET | `/accounting/template` | Accounting Template | 200, 401, 422, 500 |
| GET | `/accounting/transactions` | Accounting Transactions | 200, 401, 422, 500 |
| POST | `/accounting/transactions` | Accounting Transaction Create | 200, 401, 422, 500 |
| GET | `/accounting/transactions/{txn_id}` | Accounting Transaction Read | 200, 401, 404, 422, 500 |
| PUT | `/accounting/transactions/{txn_id}` | Accounting Transaction Update | 200, 401, 404, 422, 500 |
| DELETE | `/accounting/transactions/{txn_id}` | Accounting Transaction Delete | 200, 401, 404, 422, 500 |
| GET | `/accounting/stats` | Accounting Stats | 200, 401, 422, 500 |
| POST | `/accounting/import` | Accounting Import | 200, 401, 422, 500 |
| GET | `/accounting/export` | Accounting Export | 200, 401, 422, 500 |

### 配置与模型

模型绑定、渠道管理、语音渠道、品牌与精排。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/config` | GET /config：当前 chat 模型绑定（人格全局统一的查询面）。 | 200, 401, 500 |
| PUT | `/config` | PUT /config：切换 chat 模型（用户本人在 web 侧操作 = 确认语义， | 200, 401, 422, 500 |
| GET | `/config/setup-status` | GET /config/setup-status：首次安装的配置就绪状态（只读、需鉴权）。 | 200, 401, 500 |
| GET | `/config/brand` | GET /config/brand：当前 AI/用户显示名（独立名称记录）与聊天头像 | 200, 401, 500 |
| POST | `/config/brand/avatar/{role}` | POST /config/brand/avatar/{ai\|user}：PNG 头像原子写盘（≤8MB）。 | 200, 401, 404, 422, 500 |
| DELETE | `/config/brand/avatar/{role}` | DELETE /config/brand/avatar/{ai\|user}：移除自定义头像（幂等）。 | 200, 401, 404, 422, 500 |
| GET | `/config/providers` | GET /config/providers（端点族）：合并视图台账（local > tracked，影删吞同名）——每行含 enabled 启停（缺省 true）与健康，零密钥值。 | 200, 401, 500 |
| POST | `/config/providers` | POST /config/providers（端点族）：添加 OpenAI 协议渠道 | 200, 401, 422, 500 |
| PUT | `/config/providers/{name}` | PUT /config/providers/{name}（端点族）：改配 | 200, 401, 404, 422, 500 |
| DELETE | `/config/providers/{name}` | DELETE /config/providers/{name}（端点族）：删除——被守卫 | 200, 401, 404, 422, 500 |
| GET | `/config/providers/{name}/models` | GET /config/providers/{name}/models（端点族）：模型清单 | 200, 401, 404, 422, 500 |
| GET | `/config/providers/{name}/balance` | GET /config/providers/{name}/balance（端点族）：通用余额探测 | 200, 401, 404, 422, 500 |
| GET | `/config/channel-presets` | GET /config/channel-presets（端点族）：渠道预设清单（数据源 | 200, 401, 500 |
| GET | `/config/models` | GET /config/models（端点族）：模型库视图 [{ref, provider, model, | 200, 401, 500 |
| PUT | `/config/models` | PUT /config/models（端点族）：模型库新增/更新 | 200, 401, 422, 500 |
| DELETE | `/config/models` | DELETE /config/models?ref=provider/model（端点族）：仅摘模型库 | 200, 401, 422, 500 |
| POST | `/config/models/lookup-prices` | POST /config/models/lookup-prices（端点族）：按渠道地址查询 models.dev | 200, 401, 422, 500 |
| GET | `/config/roles` | GET /config/roles（端点族）：全角色绑定合并视图 | 200, 401, 500 |
| PUT | `/config/roles/{role}` | PUT /config/roles/{role}（端点族）：角色持久化改绑 | 200, 401, 404, 422, 500 |
| GET | `/config/speech/providers` | GET /config/speech/providers（端点族）：语音 provider | 200, 401, 500 |
| POST | `/config/speech/providers` | POST /config/speech/providers（端点族）：添加语音渠道 | 200, 401, 422, 500 |
| PUT | `/config/speech/providers/{name}` | PUT /config/speech/providers/{name}（端点族）：改配 | 200, 401, 404, 422, 500 |
| DELETE | `/config/speech/providers/{name}` | DELETE /config/speech/providers/{name}（端点族）：删除 | 200, 401, 404, 422, 500 |
| GET | `/config/speech/roles` | GET /config/speech/roles（端点族）：tts/asr 绑定合并 | 200, 401, 500 |
| PUT | `/config/speech/roles/{role}` | PUT /config/speech/roles/{role}（端点族）：角色持久化 | 200, 401, 404, 422, 500 |
| GET | `/config/speech/params` | GET /config/speech/params（端点族）：params.tts 合并 | 200, 401, 500 |
| PUT | `/config/speech/params` | PUT /config/speech/params（端点族）：改参（扁平键值， | 200, 401, 422, 500 |
| POST | `/config/speech/tts/test` | POST /config/speech/tts/test（端点族）：TTS 试听 | 200, 401, 422, 500 |
| POST | `/config/speech/asr/test` | POST /config/speech/asr/test（端点族）：ASR 识别测试（multipart `file`）。 | 200, 401, 422, 500 |
| GET | `/config/image/providers` | GET /config/image/providers（端点族）：生图渠道合并视图 | 200, 401, 500 |
| POST | `/config/image/providers` | POST /config/image/providers（端点族）：添加生图渠道 | 200, 401, 422, 500 |
| PUT | `/config/image/providers/{name}` | PUT /config/image/providers/{name}（端点族）：改配 | 200, 401, 404, 422, 500 |
| DELETE | `/config/image/providers/{name}` | DELETE /config/image/providers/{name}（端点族）：删除生图渠道； | 200, 401, 404, 422, 500 |
| PUT | `/config/image/binding` | PUT /config/image/binding（端点族）：生图模型绑定 | 200, 401, 422, 500 |
| GET | `/config/capabilities` | Capability Status | 200, 401, 500 |
| POST | `/config/capabilities/probe` | Capability Probe | 200, 401, 500 |
| GET | `/config/rerank` | Rerank Status | 200, 401, 500 |
| PUT | `/config/rerank` | Rerank Update | 200, 401, 500 |
| PUT | `/config/brand/names` | PUT /config/brand/names：改 AI 名/用户名（独立名称记录）。 | 200, 401, 500 |

### 虚拟形象

形象配置、目录管理、资源清单与初始形象下载。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/companion/config` | GET /companion/config：形象配置 descriptor 下发。 | 200, 401, 500 |
| GET | `/companion/resources/manifest` | 当前后端全部形象/公共静态资源的内容寻址清单（Token 保护）。 | 200, 401, 500 |
| GET | `/companion/default-avatar/status` | GET /companion/default-avatar/status：初始形象下载状态。 | 200, 401, 500 |
| POST | `/companion/default-avatar/ensure` | POST /companion/default-avatar/ensure：确保开始（幂等）。 | 200, 401, 500 |
| POST | `/companion/default-avatar/skip` | POST /companion/default-avatar/skip：跳过并持久生效（幂等）。 | 200, 401, 500 |
| POST | `/companion/default-avatar/retry` | POST /companion/default-avatar/retry：手动重试/清除跳过。 | 200, 401, 500 |
| GET | `/companion/avatars` | GET /companion/avatars：当前后端目录注册表列表（只读）。 | 200, 401, 500 |
| GET | `/companion/avatars/{avatar_id}` | GET /companion/avatars/{id}：预览 descriptor（与 /companion/config | 200, 401, 404, 422, 500 |
| DELETE | `/companion/avatars/{avatar_id}` | DELETE /companion/avatars/{id}：删除非活动形象目录。 | 200, 401, 404, 422, 500 |
| POST | `/companion/avatars/{avatar_id}/activate` | POST /companion/avatars/{id}/activate：校验完整目录后原子写 | 200, 401, 404, 422, 500 |
| POST | `/companion/avatars/import` | POST /companion/avatars/import：multipart ZIP → 安全发布新形象。 | 200, 401, 422, 500 |
| GET | `/companion/avatars/{avatar_id}/export` | GET /companion/avatars/{id}/export：完整形象目录 → ZIP 附件。 | 200, 401, 404, 422, 500 |
| POST | `/companion/avatars/deactivate` | POST /companion/avatars/deactivate：关闭虚拟形象（清空 active_skin）。 | 200, 401, 500 |
| GET | `/companion/avatars/{avatar_id}/files/{file_path}` | GET /companion/avatars/{id}/files/{path}：受控静态文件面。 | 200, 401, 404, 422, 500 |

### MCP

MCP 服务管理。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/mcp/servers` | GET /mcp/servers（端点族）：合并视图台账——配置声明 | 200, 401, 500 |
| POST | `/mcp/servers` | POST /mcp/servers（端点族）：添加 server——schema 校验 | 200, 401, 422, 500 |
| PUT | `/mcp/servers/{name}` | PUT /mcp/servers/{name}（端点族）：改配/启停——写覆盖层 | 200, 401, 404, 422, 500 |
| DELETE | `/mcp/servers/{name}` | DELETE /mcp/servers/{name}（端点族）：删除——覆盖层条目 | 200, 401, 404, 422, 500 |
| POST | `/mcp/reload` | POST /mcp/reload（端点族）：热重扫——重读 tracked+覆盖层 | 200, 401, 500 |

### 监测

存储、事件流、任务与遥测只读观测。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/monitor/storage` | GET /monitor/storage：PostgreSQL/pgvector、投影与本地资产目录状态。 | 200, 401, 500 |
| GET | `/monitor/eventstream` | GET /monitor/eventstream：PG 事件流统计——事件总量/体积/类型分布， | 200, 401, 422, 500 |
| GET | `/monitor/projections` | GET /monitor/projections：soul 事件位点与落后水位、 | 200, 401, 500 |
| GET | `/monitor/refine` | GET /monitor/refine：灵魂演化/压缩/定时任务健康度（事件流落账导出）。 | 200, 401, 500 |
| GET | `/monitor/refine/status` | GET /monitor/refine/status：灵魂演化管道运行状态（轻量状态镜像， | 200, 401, 500 |
| GET | `/monitor/tasks` | GET /monitor/tasks?limit=N：最近定时任务运行（task_decision 派生， | 200, 401, 422, 500 |
| GET | `/monitor/llm` | GET /monitor/llm：llm_calls.jsonl 遥测窗口聚合 | 200, 401, 422, 500 |
| GET | `/monitor/proactive` | GET /monitor/proactive：主动性判定复盘（落账）。 | 200, 401, 500 |
| GET | `/monitor/speech` | GET /monitor/speech?limit=N：speech_calls.jsonl | 200, 401, 422, 500 |

### 笔记

AI 自有文档区（只读）。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/notes/tree` | AI 笔记的整棵目录树（只读，由 AI 维护）。 | 200, 401, 500 |
| GET | `/notes/file` | AI 笔记的单文件正文（只读；path 为相对笔记区的 .md 路径）。 | 200, 401, 422, 500 |

### 媒体

资产读取、语音与图片入站。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/assets/{ast_id}` | GET /assets/{ast_id}（接口契约）：资产字节流 + content-type | 200, 401, 404, 422, 500 |
| POST | `/audio` | POST /audio（接口契约）：multipart 上传音频原件 → 服务端 | 200, 401, 422, 500 |
| POST | `/images` | POST /images（audio 骨架逐行对表）：multipart 上传 | 200, 401, 422, 500 |

### 系统

版本、身份与存活探针。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/identity` | GET /identity：返回服务端持久随机 ``server_id``（无凭证/无地址）。 | 200, 401, 500 |
| GET | `/version` | GET /version：服务端版本 + 客户端最低版本门槛（增量键，向后兼容）。 | 200, 401, 500 |
| GET | `/healthz` | GET /healthz：进程存活探针（容器/落地探针专用）。 | 200, 401, 500 |

### 安排

待办、日程与目标的只读视图。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/intentions/overview` | GET /intentions/overview?limit=N：待办与日程的只读总览（今天/接下来/已完成三区）。 | 200, 401, 422, 500 |

### 备份

服务端数据备份设置、立即备份、历史、校验与确认恢复。

| 方法 | 路径 | 说明 | 声明状态码 |
| --- | --- | --- | --- |
| GET | `/backup` | GET /backup：备份设置、类别、能力、仓库/调度/运行/恢复状态。 | 200, 401, 500 |
| GET | `/backup/status` | GET /backup/status：轻量状态（运行阶段、上次结果、下次运行、恢复状态）。 | 200, 401, 500 |
| POST | `/backup/check` | POST /backup/check：检查备份目录路径与读写权限（短暂试写临时文件并立即删除）。 | 200, 401, 422, 500 |
| PUT | `/backup/settings` | PUT /backup/settings：保存设置并按需初始化备份仓库。 | 200, 401, 422, 500 |
| POST | `/backup/run` | POST /backup/run：手动立即备份（202；结果轮询 /backup/status）。 | 200, 401, 500 |
| POST | `/backup/verify` | POST /backup/verify：校验仓库完整性与最新备份包。 | 200, 401, 500 |
| GET | `/backup/history` | GET /backup/history?limit=N：运行记录与快照列表（缺省 30，上限 100）。 | 200, 401, 422, 500 |
| POST | `/backup/restore` | POST /backup/restore：请求恢复到指定快照（需 confirm=true；202）。 | 200, 401, 422, 500 |
| GET | `/backup/restore/status` | GET /backup/restore/status：当前或最近一次恢复状态（重启后仍可查）。 | 200, 401, 500 |

## 错误码表

| 错误码 | HTTP 状态 | 中文提示 |
| --- | --- | --- |
| `album_exists` | 409 | 相册已存在 |
| `album_not_found` | 404 | 相册不存在 |
| `asr_auth_failed` | 502 | 语音识别密钥无效或无权限，请检查语音识别渠道的 API Key |
| `asr_config_invalid` | 503 | 语音识别配置无效（渠道地址、模型或参数有误） |
| `asr_empty` | 422 | 没有识别到有效说话声，请靠近麦克风后再试 |
| `asr_failed` | 502 | 语音识别失败，请稍后重试或查看服务端日志 |
| `asr_key_missing` | 503 | 语音识别密钥未设置，请在语音服务设置中填写 API Key |
| `asr_not_configured` | 503 | 尚未配置语音识别模型，请在语音服务设置中绑定 |
| `asr_quota_or_rate` | 502 | 语音识别额度不足、欠费或请求过于频繁，请检查账户额度 |
| `asr_rejected` | 502 | 语音识别服务拒绝了这段音频（格式不支持或内容未通过审核） |
| `asr_timeout` | 502 | 语音识别超时，请检查网络后重试 |
| `asr_unreachable` | 502 | 连不上语音识别服务，请检查网络或渠道地址 |
| `asset_not_found` | 404 | 资产不存在 |
| `asset_store_missing` | 503 | 资产存储未装配 |
| `avatar_exists` | 409 | 同名形象已存在 |
| `avatar_file_not_found` | 404 | 形象文件不存在 |
| `avatar_in_use` | 409 | 该形象正在使用中 |
| `avatar_not_found` | 404 | 形象不存在 |
| `avatar_switch_failed` | 409 | 形象切换失败 |
| `avatar_unavailable` | 503 | 形象服务暂不可用 |
| `backup_config_invalid` | 409 | 备份配置不可读或格式非法 |
| `backup_confirm_required` | 400 | 该操作需要显式确认 |
| `backup_failed` | 409 | 备份失败 |
| `backup_git_failed` | 503 | Git 仓库操作失败 |
| `backup_git_unavailable` | 503 | 服务器未安装可用的 git |
| `backup_in_progress` | 409 | 已有备份任务正在运行 |
| `backup_incomplete` | 409 | 数据不完整或读取失败，未生成备份 |
| `backup_not_configured` | 409 | 尚未设置备份目录 |
| `backup_package_invalid` | 409 | 备份包校验失败 |
| `backup_path_conflict` | 409 | 备份目录不可用或与受保护目录冲突 |
| `backup_path_invalid` | 400 | 备份目录不合法 |
| `backup_repository_invalid` | 409 | 备份仓库状态异常 |
| `backup_repository_missing` | 409 | 备份目录不存在或未挂载 |
| `backup_restore_failed` | 409 | 恢复失败 |
| `backup_restore_in_progress` | 409 | 恢复任务正在进行 |
| `backup_settings_readonly` | 409 | 备份配置由服务端环境变量指定，无法在客户端修改 |
| `backup_snapshot_not_found` | 404 | 找不到指定的备份版本 |
| `backup_unavailable` | 503 | 备份功能未启用 |
| `bad_gateway` | 502 | 上游服务不可达 |
| `barrier_busy` | 503 | 治理屏障正忙，请稍后重试 |
| `build_failed` | 503 | 向量空间构建失败 |
| `capabilities_unavailable` | 503 | 能力状态暂不可用 |
| `capability_probe_unavailable` | 503 | 能力自检未启用 |
| `caption_empty` | 422 | 画面描述为空，无法检索 |
| `catalog_unavailable` | 503 | 知识库目录暂时不可用 |
| `companion_avatars_disabled` | 503 | 形象目录未启用 |
| `companion_disabled` | 503 | 虚拟形象未启用 |
| `config_write_failed` | 503 | 配置写入失败 |
| `confirm_required` | 400 | 该操作需要显式确认 |
| `conflict` | 409 | 当前状态不允许该操作 |
| `default_avatar_unavailable` | 503 | 初始形象服务暂不可用 |
| `default_avatar_unconfigured` | 409 | 初始形象下载源未配置 |
| `deprecated_parameter` | 400 | 请求参数已废弃，请升级客户端 |
| `document_indexing` | 409 | 资料正在建立索引 |
| `document_not_found` | 404 | 资料不存在 |
| `embedding_paused` | 400 | 向量空间已暂停，请先检测可用性 |
| `embedding_space_incompatible` | 409 | 目标向量空间不可用或不兼容 |
| `embedding_spaces_unavailable` | 503 | 向量空间管理未启用 |
| `embedding_unavailable` | 503 | 向量空间未就绪 |
| `empty_file` | 400 | 文件内容为空 |
| `empty_text` | 422 | 内容为空，无法入库 |
| `endpoint_gone` | 410 | 该接口已下线，请改用新入口 |
| `file_too_large` | 413 | 文件超过上传上限 |
| `forbidden` | 403 | 该操作不被允许 |
| `gone` | 410 | 资源已删除 |
| `hard_delete_unavailable` | 409 | 物理擦除未启用 |
| `http_error` | 400 | 请求无法完成 |
| `identity_unavailable` | 503 | 服务器身份服务暂不可用 |
| `image_admin_disabled` | 503 | 生图渠道管理未启用 |
| `index_job_running` | 409 | 已有索引作业在进行 |
| `internal_error` | 500 | 服务器内部错误 |
| `invalid_action` | 400 | 批量操作不合法 |
| `invalid_album` | 400 | 相册不存在或不合法 |
| `invalid_asset` | 400 | 资产标识不合法 |
| `invalid_avatar_archive` | 400 | 形象包不合法 |
| `invalid_avatar_manifest` | 400 | 形象描述文件不合法 |
| `invalid_content` | 400 | 请求体不合法 |
| `invalid_cursor` | 400 | 游标不合法 |
| `invalid_description` | 400 | 说明不合法 |
| `invalid_doc_ids` | 400 | 资料标识列表不合法 |
| `invalid_filter` | 400 | 筛选条件不合法或互相冲突 |
| `invalid_key_reference` | 400 | 密钥引用不合法 |
| `invalid_library` | 400 | 知识库标识不合法 |
| `invalid_limit` | 400 | limit 不合法 |
| `invalid_mode` | 400 | 模式不合法 |
| `invalid_name` | 400 | 名称不合法 |
| `invalid_note` | 400 | 备注不合法 |
| `invalid_parameter` | 400 | 请求参数不合法 |
| `invalid_query` | 400 | 搜索关键词不合法 |
| `invalid_request` | 400 | 请求不合法 |
| `invalid_request_id` | 400 | 请求标识不合法 |
| `invalid_rerank` | 400 | 精排配置不合法 |
| `invalid_role` | 400 | 角色不合法 |
| `invalid_scope` | 400 | 范围不合法 |
| `invalid_source_version` | 400 | 来源版本不合法 |
| `invalid_space` | 400 | 向量空间不合法 |
| `invalid_tags` | 400 | 标签不合法 |
| `invalid_target` | 400 | 目标文件不合法 |
| `invalid_type` | 400 | 知识库类型不合法 |
| `item_exists` | 409 | 条目已存在 |
| `item_not_found` | 404 | 条目不存在 |
| `job_not_found` | 404 | 索引作业不存在 |
| `job_running` | 409 | 该向量空间已有作业在运行，请等待完成 |
| `library_access_revision_conflict` | 409 | 知识库授权已被修改 |
| `library_access_unavailable` | 503 | 知识库 AI 访问授权不可用 |
| `library_already_archived` | 409 | 该知识库已是删除状态 |
| `library_archived` | 409 | 该知识库已删除 |
| `library_builtin_protected` | 403 | 内置库受保护 |
| `library_directory_managed` | 409 | 目录同步的知识库不支持删除 |
| `library_embedding_binding_locked` | 409 | 该知识库正在重建索引，暂时不能更换向量模型 |
| `library_exists` | 409 | 同名知识库已存在 |
| `library_mismatch` | 409 | 资料不属于该知识库 |
| `library_name_conflict` | 409 | 已有同名知识库，无法恢复 |
| `library_not_archived` | 409 | 该知识库不在删除状态 |
| `library_not_found` | 404 | 知识库不存在 |
| `library_readonly` | 403 | 该知识库为只读 |
| `library_revision_conflict` | 409 | 知识库信息已被修改 |
| `library_type_change_requires_rebuild` | 409 | 改类型需要先重建索引 |
| `library_type_mismatch` | 400 | 知识库类型不匹配 |
| `mcp_disabled` | 503 | MCP 服务未启用 |
| `method_not_allowed` | 405 | 不支持该请求方法 |
| `missing_file` | 400 | 缺少上传文件 |
| `model_not_configured` | 503 | 对话模型尚未配置 |
| `monitor_unavailable` | 503 | 监测数据暂不可用 |
| `names_revision_conflict` | 409 | 名称已被修改 |
| `names_unavailable` | 503 | 名称服务暂不可用 |
| `no_active_run` | 409 | 当前没有进行中的回复 |
| `not_found` | 404 | 请求的资源不存在 |
| `not_retryable` | 400 | 该作业不可重试 |
| `notes_invalid_path` | 400 | 笔记路径不合法 |
| `notes_not_found` | 404 | 笔记不存在 |
| `notes_too_large` | 413 | 笔记超过大小上限 |
| `notes_unavailable` | 503 | 笔记区暂时不可用 |
| `notes_unsupported_type` | 415 | 只支持 Markdown 文件 |
| `parse_failed` | 422 | 文档解析失败 |
| `pg_failed` | 503 | 数据库暂时不可用 |
| `probe_failed` | 503 | 自检失败 |
| `provider_admin_disabled` | 503 | 模型渠道管理未启用 |
| `request_id_reused` | 409 | 请求标识已被占用 |
| `request_revoked` | 409 | 请求已撤销 |
| `rerank_unavailable` | 503 | 精排管理未启用 |
| `resource_manifest_unavailable` | 503 | 资源清单暂不可用 |
| `retry_failed` | 503 | 作业重试失败 |
| `sensitive_unavailable` | 503 | 敏感内容治理未启用 |
| `soul_operations_unavailable` | 503 | 灵魂运维面未启用 |
| `space_busy` | 409 | 该向量空间正在构建或有排队/运行中的作业 |
| `space_in_use` | 409 | 该向量空间是默认空间或仍被知识库使用 |
| `space_not_ready` | 400 | 向量空间尚未就绪 |
| `speech_admin_disabled` | 503 | 语音渠道管理未启用 |
| `state_unreadable` | 503 | 状态读取失败 |
| `storage_failed` | 503 | 写入存储失败 |
| `switch_failed` | 503 | 向量空间切换失败 |
| `tag_exists` | 409 | 标签已存在 |
| `tag_not_found` | 404 | 标签不存在 |
| `task_finished` | 409 | 任务已结束 |
| `task_not_found` | 404 | 后台任务不存在 |
| `token_not_configured` | 503 | 服务端未配置访问令牌 |
| `unauthorized` | 401 | 访问令牌无效或未提供 |
| `unavailable` | 503 | 该功能暂不可用 |
| `unknown_library` | 404 | 授权目录里没有该知识库 |
| `unsupported_media` | 415 | 不支持该文件类型 |
| `unsupported_media_type` | 415 | 不支持该文件类型 |
| `upstream_failed` | 502 | 上游服务调用失败 |
| `validation_error` | 422 | 请求参数校验失败 |
| `vision_unavailable` | 503 | 图片理解能力未装配 |
