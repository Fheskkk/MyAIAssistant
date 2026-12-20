# API 接口、契约与错误码审计（只读）

> 审计日期：2026-12-20；基线：`ce43eb5`；本次未修改代码、未提交。
> 方法：读路由/客户端源码 → 枚举 `WebAdapter.app.routes` → `app.openapi()` → 跑现有路由快照测试 → 扫描两端调用点。
> 复现命令见文末附录 A。

## 0. 结论摘要

**现在完善吗？** 路由层和装配层是健康的；契约层“能用但不统一”，处于两代接口并存的中间状态。

- 路由：实际 **167 条**（165 条 HTTP + 2 条 WS），与 `tests/unit/test_web_route_snapshot.py` 逐条一致；现存测试 12 条全部通过。
- 文档：`docs/design/api-inventory.md` 有 **166 条**，唯一缺口是 `GET /history/search` 未登记（见 P2-1）。
- OpenAPI：165 条 HTTP 全部有 operation，但 **没有 response schema、没有 securitySchemes、没有 tags**；118 条只声明 `200/422`，47 条只声明 `200`，没有一条声明实际的 `201/202/409/413/415/503`。
- 错误码：服务端 **没有统一注册表**。扫描到 **64 个 ASCII 常量码 + 117 处中文自由文本字面量**（另有 `str(exc)` 动态值未计入）；客户端只硬编码了 7 个（桌面）和 1 个（安卓）码。
- 客户端：没有发现“前端在调、后端没有”的 HTTP 接口；但 WS 有 **2 处帧错位**，知识库有 **6 个已实现但无客户端调用**的端点，旧 `/files` 族 **4 个端点无任何调用方**。
- 行业规范：鉴权边界、CORS、`/healthz`、WS 4401、410、声明式 503 做得比多数自部署项目好；缺的是 **统一错误信封、可机器读取的契约、分页一致性、标准 401 头**。
- **P0 = 0 项**（没有发现会让现有三端立刻不可用、数据错误或越权的问题）。**P1 = 6 项，P2 = 14 项**；另有 11 项属于对本项目不应做的过度设计（见 §5）。

一句话判断：**这是一套“内部可用、契约欠账”的私有 API，不是面向第三方的开放平台。** 应该补齐最低限度的机器契约与错误一致性，但不应该引入多租户、RBAC、OAuth2、全量 RFC 9457 或 URL 版本化。

### 0.1 第一批落地状态（2026-12-20，基线 `8bb77f8`）

| 条目 | 状态 | 证据 | 未做/边界 |
| --- | --- | --- | --- |
| P1-1 统一错误契约 | **已完成** | `src/adapters/web/errors.py`（`ERROR_SPECS` 121 个稳定码 + `error_response` + 全局 handler）；全部 router/中间件/管理面已迁移；`tests/unit/test_web_error_contract.py` | 旧码 `code`、结构化失败 `error_kind` 保留一个周期作兼容别名 |
| P1-2 OpenAPI + 静态说明书 | **已完成（本轮范围）** | `src/adapters/web/openapi_contract.py`（标题/版本/说明/中文域标签/`bearerAuth`/统一 `ErrorResponse`）；`scripts/generate_openapi.py` 生成 `docs/api/openapi.json`、`docs/api/server-api.md`；CI backend job 跑 `--check` | 请求体 Pydantic 模型（§1.2 #7）与真实成功码声明（P2-8）不在本轮 |
| P1-5 全局异常/校验 handler | **已完成** | 422/404/405/500 统一 JSON 信封；每个响应带 `X-Request-ID`，错误体带同值 `request_id`，日志同一编号；`tests/unit/test_web_error_contract.py`、`tests/unit/test_web_request_id.py` | 无（请求编号见 §0.2） |
| P1-6 401 `WWW-Authenticate` | **已完成** | 401 统一带 `WWW-Authenticate: Bearer`，体仍为 `{"error":"unauthorized","detail":…,"request_id":…}`；`tests/unit/test_web_request_id.py` | 无 |

### 0.2 第二批落地状态（2026-12-20，基线 `b7ae773`）

| 条目 | 状态 | 证据 | 未做/边界 |
| --- | --- | --- | --- |
| P1-5 请求编号 | **已完成** | 新增 `src/adapters/web/request_id.py`；`routers/middleware.py` 的 `_request_id_guard` 挂在认证外层；成功/错误/静态/未捕获异常响应均带 `X-Request-ID`，错误体带同值 `request_id` | 只覆盖 HTTP；WS 帧不新增字段 |
| P1-6 401 头 | **已完成** | `errors.error_response` 对 401 统一补 `WWW-Authenticate: Bearer` | WS 4401 已正确，未改动 |
| CORS 可见性 | **已完成** | `allow_headers` 增加 `X-Request-ID`，`expose_headers` 暴露该头，浏览器/WebView 可读写 | 预检响应本身不带编号（CORS 中间件短路，无业务日志） |
| 契约与文档 | **已完成** | `openapi_contract.py` 的 `ErrorResponse` 增加 `request_id`；`docs/api/openapi.json`、`docs/api/server-api.md` 重新生成 | 未给每个 response 单独声明 header 组件（避免 165 个 operation 重复） |

请求编号规则：客户端可传 `X-Request-ID`（8–64 字符，仅 `[A-Za-z0-9._-]`），合法则沿用，否则服务端生成 `req_<32 位十六进制>`；非法值不写日志（防换行/控制字符/超长注入）。编号只存 scope state 与 ContextVar，并发请求各持一份。排障命令：

```bash
grep '"request_id": "<编号>"' logs/app.jsonl
```

**残留扫描（本轮验收，应全部为空或仅命中说明文字）：**

```bash
# 1) 旧错误体构造（全仓应为空；errors.py 除外）
grep -rn 'JSONResponse({"error"' src --include=*.py
grep -rn "JSONResponse({'error'" src --include=*.py
# 2) FastAPI 默认 404 体（应只在 errors.py 的说明文字里）
grep -rn '"detail": "Not Found"' src --include=*.py
# 3) 错误码登记与旧形状扫描（测试守护，0 failed）
python -m pytest tests/unit/test_web_error_contract.py tests/unit/test_web_request_id.py -q
```

> 说明：`scripts/web_proxy.py` 的上游不可达 502 也补了 `detail`，与统一信封同形；
> 它是独立反代脚本，不 import 服务端注册表。

---

## 1. 路由清单：实际 vs 文档 vs OpenAPI vs 快照

### 1.1 数量对账

| 口径 | 数量 | 来源 | 说明 |
| --- | ---: | --- | --- |
| 实际注册路由 | 167 | `WebAdapter.app.routes` | 含 2 条 WS；快照测试同源 |
| 路由快照 | 167 | `tests/unit/test_web_route_snapshot.py:28-204` | 方法/路径/handler/顺序全部冻结 |
| `api-inventory.md` | 166 | `docs/design/api-inventory.md` | 少 1 条：`GET /history/search` |
| OpenAPI operations | 165 | `app.openapi()` | 正好等于 167 - 2 条 WS |

结论：**代码与快照一致；文档少 1 条；OpenAPI 覆盖全部 HTTP 路由，但只覆盖“路径存在”，不覆盖字段与状态码。**

### 1.2 发现的差异

| # | 差异 | 证据 | 影响 | 建议 |
| --- | --- | --- | --- | --- |
| 1 | `GET /history/search` 未进 `api-inventory.md` | 快照 `tests/unit/test_web_route_snapshot.py:44`；文档历史表 `docs/design/api-inventory.md:46-52` 无此行 | 新成员按文档盘点会漏掉消息查找 | **补齐**；并加“文档 ↔ 快照”自动比对（P2-1） |
| 2 | OpenAPI 把 `/session` 记成 200，实际 201 | `src/adapters/web/routers/chat.py:233` 返回 `status_code=201` | 自动生成客户端/脚本会按 200 处理 | **补齐**：声明真实状态码 |
| 3 | OpenAPI 把 `/chat`、`/tasks`、`/index/rebuild` 记成 200，实际 202 | `chat.py:118,176,222`；`knowledge_libraries.py:183-189` | 同上；202 的“已接受”语义丢失 | **补齐**：`responses={202: ...}` |
| 4 | OpenAPI 没有声明任何域错误（400/403/404/409/413/415/503） | 165 条中 118 条只有 `200/422`，47 条只有 `200` | OpenAPI 无法用于生成错误处理 | **补齐**：至少给新知识/图库族补 4xx/5xx |
| 5 | OpenAPI 没有 `securitySchemes`，无法表达 Bearer | `app.openapi()` 的 `components.securitySchemes` 为 `None` | 打开 `/docs` 时没有 Authorize 按钮 | **补齐**：加 `HTTPBearer` |
| 6 | OpenAPI 没有 `tags`，165 条全是 `None` | `app.openapi()` 统计 | 文档不可按域浏览 | **补齐**：`APIRouter(tags=[...])` 一行/域 |
| 7 | 43 个 requestBody 里，JSON 体全是 `additionalProperties:true` 的自由对象；multipart 只声明文件字段 | 例如 `chat.py:44` `payload: dict`；`knowledge_libraries.py:67` `payload: dict \| None`；`app.openapi()` 的 `Body_*` schema | 字段名/类型/必填无法校验，客户端只能手写类型 | **补齐**：先给 `/chat`、`/tasks`、库 CRUD 加 Pydantic 模型 |
| 8 | 多个写端点用 `Request` 读 body，OpenAPI 里完全没有 requestBody | `_quality_admin.py:52-58`、`_sensitive_admin.py:56-139`、`_brand_admin.py`、`_knowledge_access_admin.py` | 这些端点无契约可言 | 内部端点可**保留**；不要为它们造模型 |

### 1.3 已弃用但未下线 / 存在但无人调用

**已立即下线（2026-12-20，旧路径只留 410 `endpoint_gone`，不进 OpenAPI）：**

| 端点 | 处置 | 客户端调用 | 结论 |
| --- | --- | --- | --- |
| `POST /files` | 410 | 无 | **已下线**，改用 `POST /knowledge/files` |
| `GET/DELETE /files/{kb_id}` | 410 | 无 | **已下线**，改用 `/knowledge/files/{doc_id}` |
| `POST /files/{kb_id}/promote` | 410 | 无 | **已迁移**到 `POST /knowledge/files/{doc_id}/promote`（确认流不变） |
| `GET /history/{session_id}` | `deprecated` | 无 | 窗口到期**下线** |
| `GET /sessions` | `history.py:284` | 无 | 保留为内部运维，或**下线**（见下） |
| `DELETE /sessions/{session_id}` | `history.py:294` | 无 | 同上 |
| `GET /memory/status` | `routers/system.py:52` | 无 | 窗口到期**下线** |
| `/memory/embedding/*` 6 条 | `_quality_admin.py:178-207` | 无 | 窗口到期**下线** |

**未标记废弃、但实际无人调用：**

| 端点 | 位置 | 证据 | 建议 |
| --- | --- | --- | --- |
| `GET /knowledge/libraries/{id}/files` | `knowledge_libraries.py:208` | 桌面 `listLibraryFiles` 导出但未使用（`frontend/src/api/knowledge.ts:262`） | **合并**：让桌面改用它（P1-3） |
| `POST /knowledge/libraries/{id}/files` | `knowledge_libraries.py:234` | 桌面 `uploadLibraryFile` 未使用（`knowledge.ts:277`） | 同上 |
| `DELETE /knowledge/libraries/{id}/files/{doc_id}` | `knowledge_libraries.py:301` | 桌面 `deleteLibraryFile` 未使用（`knowledge.ts:286`） | 同上 |
| `GET /knowledge/libraries/{id}/index/jobs/{job_id}` | `knowledge_libraries.py:191` | 桌面 `getLibraryIndexJob` 未使用（`knowledge.ts:253`） | 保留（异步作业轮询需要），或删 helper |
| `GET /knowledge/libraries/{id}/items/{doc_id}` | `knowledge_libraries.py:467` | 两端 `getGalleryItem` 均未使用（`frontend/src/api/knowledge.ts:342`；`mobile/src/api/gallery.ts:145`） | 保留（详情深链/恢复需要），删死 helper |
| `GET /knowledge/libraries/{id}/search` | `knowledge_libraries.py:531` | 桌面 `searchGallery` 未使用（`knowledge.ts:383`）；安卓明确用 `items?q=`（`mobile/src/api/gallery.ts:10-11`） | **合并**：统一用 `items?q=`，或让搜索走 `/search` 并分页 |
| `GET /config/capabilities`、`POST .../probe` | `_quality_admin.py:42,52` | 两端无调用；文档已标内部诊断 | **保留**（诊断价值），但加回环限制（P2-11） |
| `/memory/sensitive/*` 7 条 | `_sensitive_admin.py:56-139` | 两端无调用；文档已标内部治理 | **保留**，加回环限制；不要给用户入口 |
| `GET /soul/operations/{request_id}` | `_soul_admin.py:28` | 两端无调用；灵魂页只读 `/soul`、`/soul/history` | **保留**（运维查单）或**下线**；不要新造消费者 |

> 说明：`GET /files/{kb_id}` 的 410 语义（`knowledge.py:134`）是项目中少见的正确设计——它把“路由不存在（404）”和“资源已删除（410）”分开了。**保留这个做法**，不要为了“统一”改成 404。

---

## 2. 契约层审计

### 2.1 错误响应：两代并存，且文档承诺与实现不一致

> **2026-12-20 第一批已统一**：下表「新/旧/结构化/FastAPI 默认/未捕获」五种形状收口为
> `{"error": "<稳定码>", "detail": "<中文提示>", …附加字段}`，见 §0.1。以下保留审计时的历史记录。

| 代际 | 形状 | 典型位置 | 客户端如何消费 |
| --- | --- | --- | --- |
| 新（知识库/图库/形象） | `{"error": "<code>", "detail": "<人话>", ...extra}` | `knowledge_libraries.py:34-38` 的 `_error()`；`LibraryError` 带 `code/status/detail/extra`（`src/knowledge/catalog/service.py:35-43`）；`GalleryError` 同型（`src/knowledge/gallery/service.py:34`） | 桌面 `frontend/src/api/client.ts:80-97` 把 `error` 当 code 再映射文案；安卓 `mobile/src/api/client.ts:71-82` 同时当 `code` 和 `text` |
| 旧（对话/历史/资料/账本/配置/媒体/日记） | `{"error": "<中文自由文本>"}` | `chat.py:101`、`history.py:103`、`knowledge.py:324,396`、`accounting.py:38`、`config.py:58`、`media.py:62`、`mcp.py:33`、`diary.py:43` | `error` 被当成“人话”，不是稳定码；无法分支 |
| 结构化结果体（入库失败） | `{"status":"failed","error_kind":"library_readonly","error":"<中文>"}` | `src/knowledge/documents.py:340-358`；`knowledge.py:375-379` 原样返回 | 两端都只读 `error`，**没人读 `error_kind`** |
| FastAPI 默认 | 422 `{"detail":[{"type","loc","msg","input"}]}`；404 `{"detail":"Not Found"}` | 无自定义 handler（全仓 grep 无 `add_exception_handler`）；404 见 `routers/middleware.py:48` | 前端能兜底显示，但结构与其他错误完全不同 |
| 未捕获异常 | `text/plain` 500 `Internal Server Error` | 无全局异常处理器；实测见附录 A | 客户端只能显示“HTTP 500”，无法关联日志 |

**明确的文档矛盾：**

- `docs/design/knowledge-api.md:180` 写“`error` 为稳定码”，但 `GET /knowledge/files?library_id=` 非法时返回 `{"error": "知识库标识非法：<id>"}`（`knowledge.py:322-325`），`DELETE /knowledge/files/{doc_id}` 对日记库返回 `{"error": "<中文>", "library_readonly": true}`（`knowledge.py:406-411`）。稳定码实际藏在 `error_kind` 或根本不是 `error`。
- `docs/design/knowledge-api.md:41-44` 承诺 `400 invalid_library`、`403 library_readonly`；实现没有给 `error` 赋这两个码。
- `docs/design/knowledge-gallery.md:216` 承诺 `413 file_too_large`、`415 unsupported_media` 等；按库上传确实返回这些码（`knowledge_libraries.py:249-251,748-749`），但 `/knowledge/files` 上传返回的是中文文本（`knowledge.py:346-354,364-374`）。**同一个语义，两套形状。**

**影响：**

1. 任何“按错误码分支”的新客户端都会踩坑；安卓的 `ApiError.code` 在旧端点上会是中文句子。
2. 文档不可作为契约；新人只能读实现。
3. 无法做统一的错误监控/告警（没有稳定的 code 维度）。

**建议（P1-1）：**

- 冻结一个最小信封：`{"error": "<stable_code>", "detail": "<optional human text>"}`；`error` 永远是码，中文只进 `detail`。
- 旧端点迁移时，保留 `error_kind` 作为兼容别名一个周期；`library_readonly`、`invalid_library` 等码按文档补齐。
- 新建 `src/adapters/web/errors.py` 作为**唯一注册表**：`code -> HTTP status + 默认 detail`；`LibraryError`/`GalleryError` 已经是这个形状，让旧域复用即可，不要再造第三套。
- 不要求全量 RFC 9457；见 §4.2。

### 2.2 状态码使用

| 状态码 | 现状 | 评价 | 建议 |
| --- | --- | --- | --- |
| 200 | 大多数读面 | 正常 | 保留 |
| 201 | `POST /session`、库/账本/上传创建 | 合理，但**没有 `Location` 头** | P2：给库、任务、资料创建补 `Location`；账本可不必 |
| 202 | `/chat`、`/tasks`、索引重建 | 语义正确（异步接受） | 保留；OpenAPI 补声明 |
| 400 | `limit` 非法、参数格式错、部分校验 | 与 422 混用 | 统一规则：**语法/类型错 = 422，语义/业务规则错 = 400** |
| 401 | 令牌缺失/错误 | 正确；**已补 `WWW-Authenticate: Bearer`**（§0.2） | 完成 |
| 403 | 只读库、内置库保护 | 语义可接受；本项目无用户角色，不存在“权限不足”场景 | 保留；不要为它造 RBAC |
| 404 | 资源不存在、未知路由 | 正常；`/assets` 存储未装配时也回 404（`media.py:53`） | 后者应改 **503**（P2-6） |
| 409 | 冲突、任务已结束、无活动运行、版本冲突 | 基本正确 | 保留 |
| 410 | 旧 `/files/{kb_id}` 资源已删 | **好设计**，区分路由与资源 | 保留 |
| 413 | 上传超限 | 正确 | 保留 |
| 415 | 音视频/非图片 | 正确；但 JSON 端点收到 `text/plain` 时回 422 而非 415 | P2：JSON 端点显式 415 或 400 `invalid_content_type` |
| 422 | FastAPI 校验 + 域语义（`empty_text`/`parse_failed`） | **两种体形状**：`{detail:[...]}` vs 域结果体 | P1：统一 |
| 429 | 全仓无 | 单用户自部署**不需要** | 不加 |
| 500 | 未捕获异常由全局 handler 统一 JSON 500（带请求编号） | 已统一（§0.2）；部分端点仍显式 500（`mcp.py`、`knowledge.py`） | 后续把显式 500 改 502/503 |
| 503 | 组件未装配、存储不可用 | **声明式降级，做得好** | 保留；OpenAPI 补声明 |

### 2.3 分页与游标

存在 **3 套分页**：

| 端点族 | 参数/响应 | 游标实现 | 评价 |
| --- | --- | --- | --- |
| `GET /history` | `limit/before/anchor` → `messages/has_more/next_before/total/has_newer` | **裸串** `<ts>|<event_id>`（`src/adapters/web/__init__.py:811-817`） | 文档称“不透明”，但实际可解析；与其他端点不一致 |
| 图库/按库资料 | `limit/cursor` → `items/next_cursor/count?` | `base64url("<ts>|<id>")`（`src/common/cursor.py:17-40`） | 规范；`count` 在图库是**本页条数**（`gallery/service.py:235`），不是总数，语义易误读 |
| 账本 | `page/page_size` → `page/page_size/total/has_more/items` | offset | 对账本页的“页码 + 总数”是合适的；不要强行改游标 |

**不一致点：**

1. 两套游标编码（裸串 vs base64）；客户端只能各自处理（`frontend/src/api/knowledge.ts:273` 直接回传；`mobile/src/api/client.ts:239` 对 `before` 做 `encodeURIComponent`）。
2. 非法游标行为不同：`/history` 返回 400（`history.py:107-113`）；`decode_cursor` 失败返回 `None`，服务层按“第一页”静默降级（`src/common/cursor.py:27-40`、`documents.py:447`）。一个显式拒绝，一个静默重来。
3. `GET /knowledge/files` **完全不分页**，返回全部文档；桌面 `KnowledgeFilesTable.vue:174-175` 明确“一次取全量，本地筛选”，安卓 `MemoryView.vue:136` 也全量拉取。库大了会拖慢两端。
4. `GET /sessions`、`/companion/avatars`、`/mcp/servers` 不分页；数据量小，**可接受**。
5. `GET /knowledge/libraries/{id}/files` 只返回 `items/next_cursor`，没有 `count`；图库有 `count`。差异小，但契约应写清。

**建议（P1-3 / P2-4）：**

- 保留账本的 `page/page_size`；不要为“统一”把它改成游标。
- 统一知识域到 `base64url` 游标；`/history` 要么改成同一实现，要么在文档里明确“这是另一种游标，客户端不得解析”。
- 非法游标统一为 **400**（与 `/history` 一致），不要静默回第一页——否则客户端会无限重复第一页。
- 桌面/安卓改用 `GET /knowledge/libraries/{id}/files?limit&cursor`；`/knowledge/files` 降级为兼容面。

### 2.4 幂等

| 场景 | 现状 | 评价 |
| --- | --- | --- |
| 发消息 | body `client_message_id`（`chat.py:51-60,102-114`）；同会话同键不重复落事件/入队 | **够用**；客户端已用（`frontend/src/views/ChatView.vue:1448`、`mobile/src/stores/chat.ts:660`） |
| 后台任务 | body `idempotency_key`（`chat.py:162-165`） | 够用 |
| 库/资料/账本创建 | 无幂等键 | 双击/重试会产生重复；账本重复可能是合法（两杯咖啡），**不要盲目去重** |
| 通用 HTTP 头 | 无 `Idempotency-Key` | 对私有单用户 API **不是必须**；只建议给账本导入/创建加，且由客户端生成键 |
| 乐观并发 | 库 `expected_revision`、品牌 `names_revision_conflict` | 好；比 ETag/If-Match 更适合当前 JSON 客户端 |

结论：**幂等不是缺失，而是“只覆盖了真正需要的两处”**。不要给所有 POST 加幂等键（过度设计）。

### 2.5 版本握手

- `GET /version` 返回 `version/min_pc_version/min_android_version`（`routers/system.py:114-137`），两端都会读（`mobile/src/api/client.ts:200-213`；桌面连接探测）。
- `X-Client-Version` / `X-Client-Platform` 只记录，不裁决（`routers/middleware.py:56-72`）；门槛“只声明不强制”（`src/version.py:14-18`）。
- **没有 URL 版本化、没有 `Accept-Version`、没有 426**。

评价：**符合本项目**。三端同仓库发布、契约只追加，URL 版本化是过度设计。真要补，只需在 `/version` 增加一个 `api_compat` 或 `contract_version` 字段，供未来不兼容变更时判断；当前不必。

### 2.6 Content-Type 与请求体

- JSON 端点用 `payload: dict` 或 `request.json()`；**不强制 `application/json`**。实测 `POST /chat` 发 `text/plain` 得到 422，且 422 体回显原始 `input`（附录 A）。
- 文件端点显式检查 multipart `file` 字段，缺失 → 400；格式/大小 → 413/415。这部分做得好。
- 没有请求体大小上限（除文件上传）；反向代理可兜底。单用户场景 **P2**，不必在应用层再造。

### 2.7 流式 / WebSocket

- 后端帧常量 17 个（`src/adapters/web/__init__.py:534-574`）：`chunk/audio/emotion/done/command/citations/audio_chunk/audio_done/user_activity/asr_partial/asr_discarded/user_message/confirm_request/confirm_result/run_state/tool_result` 等。
- **没有帧契约文档**：`docs/design/api-inventory.md:39-40` 只登记两条 WS 路径，没有字段表、没有帧序列、没有版本。
- **两处实际错位：**
  1. 桌面解析 `type:"tool_call"`（`frontend/src/ws/stream.ts:307-315`），但后端没有 `_FRAME_KIND_TOOL_CALL`；`ChatView.vue:528` 自己注释“真实后端不推 tool_call 帧”。这是**死解析分支**。
  2. 后端会推 `confirm_result`（`__init__.py:572-574,2911`），桌面/安卓解析器都没有这个分支（`frontend/src/ws/stream.ts:302-453`、`mobile/src/ws/stream.ts:166-240`）；只有后端测试断言它（`tests/integration/test_web_version_confirm_assets.py:131-132`）。
- `/stream/{sid}/audio` 的上行帧（PCM/中断/ASR）只有代码和测试，没有契约。

**建议（P1-4）：** 在 `docs/design/api-inventory.md` 增加“WS 帧契约”小节（或独立 `ws-protocol.md`），至少写：帧类型、方向、必填字段、收尾语义、畸形帧处理、close code；再用一个“黄金帧列表”测试同时约束后端常量和两端解析器。**删除或实现 `tool_call`；给 `confirm_result` 补客户端处理或明确“仅内部回执”。**

> **2026-12-20 落地状态：** 新增 `docs/design/ws-protocol.md`（帧表/顺序/去重/重连/错误/关闭码/未知帧）与
> `src/adapters/web/ws_contract.py`（常量唯一源 + 出站帧校验）。服务端明确不发 `tool_call`；
> `confirm_result` 增加 `unknown` 状态与「无跃迁提交补发回执」，`POST /chat` 响应体新增
> `confirm` 键（WS 断线兜底）；下行二进制帧改 1003 关闭。黄金帧测试见
> `tests/unit/test_ws_contract_frames.py`。**两端解析器尚未改造**（本轮只改服务端），
> `tool_call` 死分支与 `confirm_result` UI 处理按 `ws-protocol.md` §9 清单执行。

### 2.8 鉴权失败、权限不足、404 泄露

- 401：令牌缺失/错误同形同码（`__init__.py:1382-1388`），防 oracle；WS 用 4401 deny-before-accept（`__init__.py:1403-1421`）。**好。**
- 403：只用于只读库/内置库保护；本项目**没有用户角色**，不存在“已登录但无权限”的场景。**不要为了区分 401/403 引入 RBAC。**
- 404：`/assets/{id}` 的 404 文案带 id，但 id 本来就在路径里，**不构成额外泄露**；`/history?anchor=` 404 只影响本人历史。单用户模型下**没有跨租户泄露面**。
- `/healthz` 仅回环、非回环 404（`routers/middleware.py:43-48`），**好。**
- 内部端点（`/memory/sensitive/*`、`/config/capabilities*`、`/soul/operations/*`）与业务端点共用同一个 Bearer，远程可达。文档称“内部”，但**没有网络层隔离**（P2-11）。

### 2.9 请求 ID、限流、5xx

- **请求编号已补齐**（§0.2）：每个 HTTP 响应带 `X-Request-ID`，错误体带同值 `request_id`，日志按同一编号关联；客户端可传合法编号，非法值由服务端替换。
- **无限流/429**；单用户自部署应由反代/VPN 负责，**不建议应用层实现**。
- **全局异常处理器已补齐**：未捕获异常 → JSON 500 `internal_error`（带请求编号与堆栈日志），422/404/405 同信封。

---

## 3. 客户端实际消费

### 3.1 两端调用面

| 域 | 桌面 | 安卓 | 契约/测试 |
| --- | --- | --- | --- |
| 对话 `/chat`、`/chat/stop`、`/session` | 用 | 用 | 有幂等测试；无字段级契约 |
| 历史 `/history`、`/history/search`、`/history/voice` | 用 | `/history`、`/history/search` | `tests/unit/test_history_timeline_contract.py` 覆盖游标/错误码；桌面有 `history-merge` 测试 |
| WS `/stream/{sid}`、`/stream/{sid}/audio` | 用 | 用 | 只有行为测试（语音中断/流式），无帧契约测试 |
| 任务 `/tasks` | 用 | 用 | 有 `background_tasks`/`agent` 测试；无 HTTP 路由级错误码测试 |
| 配置/模型 `/config/*` | 用（设置页） | 只用 `/config` 探针 | 域单测有；**provider/speech CRUD 无 HTTP 路由测试** |
| 知识资料 `/knowledge/files` | 用（全量） | 用（全量） | `knowledge_documents_list_shape`；无分页契约 |
| 知识库/图库 `/knowledge/libraries/*` | 用（大部分） | 用（图库子集） | `knowledge_libraries_a9`/`knowledge_gallery_a9`；**6 个端点无客户端** |
| 日记 `/diary` | 用 | 用 | `diary_http` |
| 账本 `/accounting/*` | 用 | 用 | `accounting_http`；分页/日期错误形状未统一 |
| 媒体 `/assets`、`/audio`、`/images` | 用 | 用 | `local_assets`/`speech_persistence` |
| 形象 `/companion/*` | 用 | 只用 `/companion/config` + manifest | `companion_*_http` |
| MCP `/mcp/*` | 用（设置页） | 不用 | **只有路由快照，无行为测试** |
| 监测 `/monitor/*` | 用（设置页） | 不用 | `monitor_refine_status` 等 |
| 灵魂 `/soul*` | 用 `/soul`、`/soul/history*` | 不用 | `soul_admin_http` |
| 内部诊断 `/config/capabilities*`、`/memory/sensitive/*`、`/soul/operations/*` | 不用 | 不用 | `sensitive_http`；其余无客户端 |

### 3.2 “前端在调、后端没有”

- **HTTP：未发现。** 两端所有 `apiRequest`/`fetch` 路径都能在 167 条路由中找到对应。
- **WS：有 2 处（见 §2.7）**：`tool_call` 是客户端单方面期待；`confirm_result` 是服务端单方面推送。
- **字段：未发现 snake_case/camelCase 错配**；两端都在 normalize 层做映射。问题不是命名，而是 `error`/`status`/`count` 的**语义重载**（见 §2.1、§2.3）。

### 3.3 “后端有、无客户端”

见 §1.3。最值得处理的是：

1. **按库分页资料三件套**（`GET/POST/DELETE /knowledge/libraries/{id}/files`）——已经实现且更规范，但两端还在用全量的 `/knowledge/files`。
2. **`GET /knowledge/libraries/{id}/search`**——与 `items?q=` 语义重复，且两端都没用。
3. **旧 `/files` 族 + `promote`**——没有调用方，属于“为兼容而留”，应设下线时间。
4. **内部诊断面**——无客户端是设计意图，保留但要隔离。

### 3.4 客户端测试的真实覆盖

- 桌面 64 个测试文件、安卓 35 个；绝大多数是**mock fetch** 的组件/契约测试，不是与真实后端对跑。
- 因此它们能防“客户端内部回归”，不能防“服务端字段变了、客户端没变”。目前靠 `test_web_route_snapshot.py` 只冻结路径，**不冻结字段**。
- 建议只在关键面加“共享契约夹具”（`/chat`、`/history`、`/knowledge/libraries`、WS 帧），不要为 165 个端点生成全套客户端。

---

## 4. 行业规范对比

### 4.1 逐项判断

| 规范项 | 现状 | 判断 |
| --- | --- | --- |
| REST 资源命名 | 名词为主；`/chat/stop`、`/tasks/{id}/cancel` 是动作 RPC | **可接受**；不要为了纯 REST 改成 `PATCH /tasks/{id}` |
| 统一错误体 | 两代并存 + FastAPI 默认 | **必须补**（P1-1） |
| Problem Details（RFC 9457/7807） | 未采用 | **不必全量采用**；最小信封足够（见 4.2） |
| OpenAPI | 运行时关闭；无静态产物；无 schema/security/tags | **补静态产物**（P1-2）；不要求运行时暴露 |
| 游标分页 | 新 API 规范；历史/账本各一套 | **对齐知识域**；账本保留 offset |
| 幂等 | 聊天/任务有 body 键 | **够用**；不要全局加 header |
| 弃用策略 | 有 `deprecated` 标记 + 一个发布周期 | **够用**；补“下线日期/清单”即可 |
| 管理面隔离 | 同一 token；内部端点远程可达 | **补回环限制**（P2-11）；不引入 RBAC |
| 请求 ID | 无 | **补 `X-Request-ID` 回显**（P1-5，低成本） |
| 限流 | 无 | **不加**；交给反代/VPN |
| 401 语义 | 401 同形；无 `WWW-Authenticate` | **补头**（P1-6） |
| 403 语义 | 只读库/内置保护 | **保留**；无用户权限场景 |
| 404 不泄露 | 单用户；无跨租户 | **不是问题** |
| 422 校验 | FastAPI 默认 + 域 422 两种体 | **统一**（P1-1/P1-5） |
| 429/5xx | 无 429；5xx 有 text/plain | **只修 500 JSON** |
| Content-Type | JSON 不强制；multipart 严格 | **P2**；客户端始终发对，优先级低 |
| 版本握手 | `/version` + 客户端比较 | **保留**；不做 URL 版本化 |

### 4.2 关于 RFC 9457 的明确结论

**不要全量切换到 `application/problem+json`。** 理由：

- 本项目只有三个第一方客户端，没有第三方集成；`type/title/instance` 的收益很低。
- 现有客户端已经按 `{error, detail}` 解析；切换媒体类型会造成一次性大改，违背“存量改造、避免大跨度重写”。
- 真正缺的是**稳定 code + 统一形状 + 文档一致**，不是标准媒体类型。

如果未来要兼容标准工具，可以在现有信封上**加法**加 `type/title/status` 三个键，保持 `application/json` 和 `error` 不变；不需要改媒体类型。

---

## 5. 问题清单（P0 / P1 / P2）

> 建议列使用四个动作：**补齐 / 合并 / 下线 / 保留**。

### P0（0 项）

未发现会导致现有三端立即不可用、数据错误或越权的问题。现有路由快照测试通过（12 passed），两端消费的 HTTP 路径全部存在。

### P1（6 项，建议下一轮优先）

| # | 问题 | 证据（文件:行） | 影响 | 建议 |
| --- | --- | --- | --- | --- |
| P1-1 | 错误契约两代并存；文档承诺的稳定码未实现 | `docs/design/knowledge-api.md:180`；`knowledge.py:322-325,406-411`；`documents.py:340-358`；`chat.py:101`；`history.py:103`；`accounting.py:38` | 客户端无法可靠按码分支；文档误导 | **补齐**：`errors.py` 注册表 + 旧域迁移；`error` 恒为码，中文进 `detail`；保留 `error_kind` 一周期 |
| P1-2 | OpenAPI 不是可用契约；无静态产物；无 schema/security/tags；状态码不实 | `__init__.py:1290-1296`；`chat.py:44`；`app.openapi()` 统计（165 ops，0 schema，0 security，0 tags） | 新人/脚本无法据此开发；契约漂移无人发现 | **补齐**：CI 生成 `docs/openapi.json`（运行时仍关闭）；加 `HTTPBearer`、tags、关键 Pydantic 模型；快照测试比对 |
| P1-3 | `/knowledge/files` 全量、新分页端点无人用 | `KnowledgeFilesTable.vue:174-175`；`mobile/src/views/MemoryView.vue:136`；旧按库 files 端点已 410；`frontend/src/api/knowledge.ts:262` | 库大时两端慢；死 helper 待删 | **服务端已收口（2026-12-20）**：`/knowledge/files` 已游标分页且唯一入口；两端改按库分页与删死 helper 仍是客户端下一轮任务 |
| P1-4 | WS 帧无契约；`tool_call` 死解析；`confirm_result` 无客户端处理 | `__init__.py:534-574`；`frontend/src/ws/stream.ts:307`；`ChatView.vue:528`；`__init__.py:572-574,2911`；`mobile/src/ws/stream.ts:166-240` | 帧改动无人知；确认终态 UI 可能不更新 | **服务端已补齐（2026-12-20）**：`ws-protocol.md` + `ws_contract.py` + 确认回执双通道；`tool_call` 明确下线（客户端删分支待办）；两端 `confirm_result` 解析见契约 §9 |
| P1-5 | 无全局异常/校验 handler；500 是 text/plain；422 体形状不同；无请求 ID | 全仓无 `add_exception_handler`；实测 422/500；`__init__.py:1388` | 客户端错误处理分叉；线上 500 无法关联日志 | **已完成**：统一 422/500 JSON；`X-Request-ID` + 错误体 `request_id` + 日志绑定（§0.1/§0.2） |
| P1-6 | 401 缺 `WWW-Authenticate: Bearer` | `__init__.py:1382-1388` | 不符合 RFC 6750；通用 HTTP 客户端/网关行为不一致 | **已完成**：401 加头；WS 4401 已正确，不动（§0.2） |

### P2（14 项，按收益排序）

| # | 问题 | 证据 | 建议 |
| --- | --- | --- | --- |
| P2-1 | `api-inventory.md` 少 `GET /history/search` | `test_web_route_snapshot.py:44` vs `api-inventory.md:46-52` | **补齐**，并加“文档 ↔ 快照”测试 |
| P2-2 | 旧 `/files` 族与 `promote` 无调用方 | `knowledge.py` 旧实现 | **已完成（2026-12-20）**：旧族 410 下线；`promote` 迁到 `/knowledge/files/{doc_id}/promote`，确认流不变 |
| P2-3 | 两套状态映射表重复 | `knowledge.py:300-312` 与 `knowledge_libraries.py:752-765` | **合并**到 `errors.py`，防漂移 |
| P2-4 | 两套游标编码；非法游标行为不同 | `__init__.py:811-817`；`common/cursor.py:27-40`；`history.py:107-113` | **合并**：知识域统一 base64；非法游标统一 400 |
| P2-5 | `DELETE /sessions/{id}` 接受 request body | `history.py:294-296` | **下线**该端点时一并去掉；若保留，只用 query `reason` |
| P2-6 | `/assets` 存储未装配回 404 | `media.py:53` | 改 **503**，与“未装配”语义一致 |
| P2-7 | 201 无 `Location` | `knowledge_libraries.py:80`；`chat.py:233`；`accounting.py:60,144` | **补齐**关键资源；账本可不做 |
| P2-8 | OpenAPI 状态码与实现不符（201/202/4xx） | `chat.py:118,233`；`knowledge_libraries.py:183-189`；`app.openapi()` | **补齐**声明；与 P1-2 一起做 |
| P2-9 | MCP / provider / speech 路由无 HTTP 行为测试 | `tests/unit` 只有 `test_provider_admin.py` 等域测试；`/mcp` 只有快照 | **补齐**：至少测 503/400/409/404 的体形状 |
| P2-10 | 快照测试的“域覆盖”清单不完整 | `test_web_route_snapshot.py:231-236` 缺 `/tasks`、`/session`、`/sessions`、`/recall`、`/identity`、`/version`、`/healthz`、`/stream` | **补齐**断言列表（成本极低） |
| P2-11 | 内部诊断面远程可达 | `_sensitive_admin.py:56-139`；`_quality_admin.py:42,52`；`_soul_admin.py:28`；仅 `_check_http_auth` | **保留+隔离**：对无客户端的内部面加回环限制（与 `/healthz` 同口径） |
| P2-12 | 资产无 ETag / Range | `media.py:65-69`；`companion.py:427-431` | **保留现状**或加 `immutable` 长缓存；Range 是后续优化，不是现在必须 |
| P2-13 | 图库 `count` 语义是“本页条数”而非总数 | `gallery/service.py:235`；`frontend/src/api/knowledge.ts:107-111` | **补齐**文档，或改名 `page_count`；不要悄悄改值 |
| P2-14 | `GET /knowledge/libraries/{id}/search` 与 `items?q=` 重复 | `knowledge_libraries.py:531`；`mobile/src/api/gallery.ts:10-11`；`frontend/src/api/knowledge.ts:383` | **合并**：保留一个；另一方删除或标 deprecated |

---

## 6. 不建议做的过度项（本项目的“不要做”清单）

| 过度项 | 为什么不做 |
| --- | --- |
| 多用户 / RBAC / 角色权限 | 产品明确“每人独享一套”，没有第二类主体；引入只会增加 401/403 分支和测试面 |
| 独立管理 token / 管理端口 | 单用户单 token 已够；远程管理就是本人操作。内部诊断面用回环限制即可 |
| 全量 RFC 9457 `application/problem+json` | 三个第一方客户端，收益低、迁移面大；最小信封足够 |
| URL 版本化 `/v1` + 内容协商 | 三端同仓发布、契约只追加；URL 版本化会让所有客户端路径翻倍 |
| 全资源 ETag / If-Match | 库/品牌已有 `expected_revision`；给所有资源加 ETag 是平台化思维 |
| 应用层限流 / 429 / 配额 | 单用户自部署；反代/VPN 是正确位置 |
| OAuth2 / JWT / refresh token | 共享 Bearer 已满足“自部署 + 单用户”；JWT 只增加密钥管理 |
| 所有 POST 加 `Idempotency-Key` | 聊天/任务已有 body 键；账本重复可能是合法的；全局加会制造无意义状态 |
| GraphQL / BFF 聚合层 | 三端已经稳定按域调用；聚合层只会增加一层契约 |
| 请求签名 / HMAC | TLS + Bearer 已足够；自部署场景没有第三方调用方 |
| 账本改游标分页 | 账本 UI 需要页码与总数；offset 是正确选择 |
| 为每个端点自定义状态码（428/425 等） | 现有 400/409/413/415/503 已表达清楚；新增码只会增加客户端分支 |

---

## 7. 建议实施顺序（每步都可独立回归）

1. **统一错误信封（P1-1）**
   - 新建 `src/adapters/web/errors.py`：`code -> status/detail` 注册表；`ApiError` 基类。
   - 先迁 `chat/history/files/accounting/config/media/diary` 的中文 `error` 到 `detail`，`error` 改为码；保留旧文本一周期。
   - 更新 `docs/design/knowledge-api.md` 的错误码表，使之与实现一致。
   - 回归：现有 HTTP 集成测试 + 两端 `ApiError` 解析测试。

2. **机器契约与标准细节（P1-2 / P1-5 / P1-6 / P2-8）**
   - CI 里 `app.openapi()` 生成 `docs/openapi.json`（不部署、不暴露）；加 `HTTPBearer`、tags、关键 Pydantic 模型。
   - 加 `RequestValidationError`/`Exception` handler；统一 422/500 JSON；回显 `X-Request-ID`。
   - 401 加 `WWW-Authenticate: Bearer`。
   - 回归：新增 openapi 快照测试 + 422/500/401 头测试。

3. **知识入口收口（P1-3 / P2-14，服务端已完成 2026-12-20）**
   - 服务端：`/knowledge/files*` 唯一入口；旧 `/files*` 410；`file_search` 工具下线。
   - 客户端下一轮：桌面 `KnowledgeFilesTable` 与安卓 `MemoryView` 改用按库分页；
     删除 `restoreLibrary`/恢复按钮；确认删除文案写明不可恢复。
   - `/knowledge/libraries/{id}/search` 与 `items?q=` 二选一；建议保留 `items?q=`（可分页），把 `/search` 标 deprecated。

4. **WS 契约（P1-4）**
   - 写帧表；删除 `tool_call` 死分支或实现它；补 `confirm_result` 客户端处理或声明“仅内部回执”。
   - 加“黄金帧列表”测试，同时约束 `__init__.py` 常量和两端 parser。

5. **清理与隔离（P2-1/2/3/4/5/6/9/10/11）**
   - 加文档↔快照测试；删/并重复状态映射；统一游标；内部面回环限制；补 MCP/provider/speech 路由测试。
   - 按发布窗口下线 `/files`、`/sessions`、`/memory/status`、`/memory/embedding/*`；`promote` 先做产品决策。

---

## 附录 A：复现命令（只读）

```bash
# 1) 路由快照 + 文档开关测试（本次运行：12 passed）
PYTHONPATH=. python3 -m pytest tests/unit/test_web_route_snapshot.py \
  tests/unit/test_web_api_docs_toggle.py -q

# 2) 枚举实际路由与 OpenAPI（不写仓库）
PYTHONPATH=. python3 - <<'PY'
import asyncio, json, tempfile
from pathlib import Path
from types import SimpleNamespace
from src.adapters.web import WebAdapter

class K:
    def list_documents(self, library_id=None): return []

root = Path(tempfile.mkdtemp())
a = WebAdapter(SimpleNamespace(root=root), asyncio.Queue(),
               assets_root=root, knowledge_store=K())
print("routes:", len(a.app.routes))
spec = a.app.openapi()
ops = [op for item in spec["paths"].values() for op in item.values()]
print("ops:", len(ops), "security:", spec.get("components", {}).get("securitySchemes"))
print("tags:", {tuple(op.get("tags") or []) for op in ops})
PY

# 3) 错误形状实测（422/404/500）
#    见本次审计记录：POST /chat 传 JSON 数组 → 422 {"detail":[...]}；
#    GET /chat/nope → 404 {"detail":"Not Found"}；未捕获异常 → text/plain 500。
```

## 附录 B：统计口径

- “实际路由”= `WebAdapter.app.routes` 中带 `path` 的项，含 `APIWebSocketRoute`。
- “OpenAPI operation”= `app.openapi()["paths"]` 下每个方法一项；WS 不在 OpenAPI 中。
- “错误码”= 源码中 `'error': '<字面量>'` 的 ASCII 常量（去重后 64 个）；中文自由文本字面量单独统计（117 处）；`str(exc)` 动态值不计入。
- “客户端调用”= `frontend/src` 与 `mobile/src` 中 `apiRequest`/`apiUpload`/`fetch`/`joinUrl` 的路径字面量与模板串；已排除 CSS 类名、文件名、注释中的同形词。

## 客户端改造清单（下一轮，本期不改 frontend/mobile）

服务端已按本清单发布；客户端仍可运行，但以下行为需下一轮跟进。

### 桌面（frontend/）

| 文件 | 改动 |
|---|---|
| `frontend/src/api/knowledge.ts` | 删除按库资料死 helper（`listLibraryFiles`/`uploadLibraryFile`/`deleteLibraryFile`，服务端已 410）；删除“旧 `/files` 仍在”的注释；`deleteLibrary` 增加必填 `confirm` 参数并把返回类型改为 `{deleted, mode:'hard', library_id, documents_removed, assets_removed, restorable:false}`；删除 `restoreLibrary`；`listKnowledgeFiles` 的 options 增加 `status`/`q` |
| `frontend/src/views/settings/KnowledgeLibrariesCard.vue` | 删除“恢复”按钮与 `restoreLibrary` 调用（restore 已固定 410）；删除确认文案改为“不可恢复，将同时删除原件并释放空间”；成功后按 `documents_removed`/`assets_removed` 提示 |
| `frontend/src/views/settings/KnowledgeFilesTable.vue` | 资料管理页的库选择器排除 `diary`/`gallery`（或标只读并禁用删除）；继续用 `library_id` + `limit`/`cursor` 分页；列表统计用服务端 `total`/`total_bytes` |
| `frontend/src/views/MemoryView.vue` | 不加本地过滤：默认 `listKnowledgeFiles({limit:1})` 已隐藏日记/图库；若要按库查看，传 `library_id` |
| 全端 grep | 确认无 `'/files'`、`'/files/'`、`file_search` 调用；旧路径会 410，不得靠它做聊天上传 |

### 安卓（mobile/）

| 文件 | 改动 |
|---|---|
| `mobile/src/api/knowledge.ts` | `listKnowledgeFiles` 增加可选 `library_id`/`status`/`q`；错误处理识别 410 `endpoint_gone`（提示升级）与 403 `library_readonly`（日记只读） |
| `mobile/src/views/MemoryView.vue` | 资料列表增加“全部 / 按库”筛选（`library_id` 传服务端）；默认不传即隐藏日记与图库；删除资料后同时刷新 `total`/`total_bytes` |
| `mobile/src/views/MemoryView.vue` | 删除成功后本地立即移除该 `doc_id`，不靠重新拉全量；日记条目不提供删除入口 |
| 全端 grep | 确认无 `restoreLibrary`、`/files`、`file_search`；安卓当前无恢复入口，无需删除 UI |

### 验收

1. 桌面删库二次确认写明不可恢复；删完列表消失、占用下降。
2. 两端资料列表默认不出现日记/图库；选择某库后只显示该库且分页正确。
3. 两端请求旧 `/files*` 时展示“接口已下线”而不是空白或无限 loading。
