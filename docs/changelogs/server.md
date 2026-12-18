# 服务器后端发布说明

## 未发布（0.10.0 之后）

* 变更内容：
  * 内部重构（无接口变化）：知识域单一写入管线——`knowledge_documents` / `knowledge_document_versions` / `knowledge_chunks` / `knowledge_chunk_vectors` 四张表的 DML 收口到 `src/knowledge/writes.py`（`KnowledgeWrites`），上传（`/knowledge/files`）、会话/摄取集合投影与日记索引共用同一条写入路径，日记不再直接持有知识表 SQL。
  * 内部重构（无接口变化）：知识文档权威面从 `src/storage/pg_knowledge.py` 迁到 `src/knowledge/documents.py`（类名 `PGKnowledgeStore` 与行为不变），知识资料存储归知识域负责人。
  * 内部重构（无接口变化）：切断 `src/storage` 对上层领域的反向依赖——会话读模型映射改为 `PgEventStore(..., message_view=...)` 端口注入（装配根注入 `projections.conversations.message_view`）；备份恢复的知识域对账改为 `verify_restored(..., knowledge_check=...)` 端口注入（`scripts/restore.py` 注入 `knowledge.backup_check.verify_knowledge`）。storage 不再 import `knowledge` / `projections` / `diary`（含函数内局部导入），并由单测分层守卫防回归。
  * `GET /version` 增加 `min_pc_version` / `min_android_version`（空串 = 不限制）；缺省值在 `src/version.py` 声明，可用 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 覆盖。门槛只声明不强制，服务端不拒绝低版本客户端。
  * 服务端接收并记录请求头 `X-Client-Version` / `X-Client-Platform`（只进日志上下文，不参与认证或版本裁决）。
  * 高危操作确认闭环：确认流登记提案后向发起会话推送 WebSocket `confirm_request` 帧（`id` / `question` / `options`，与桌面端确认卡既有解析面一致），客户端经 `POST /chat` 的 `interactive_action` 回传确认或拒绝；确认后执行、拒绝/超时零执行，重复确认幂等无效。确认终态另推增量帧 `confirm_result`。`POST /chat` 的交互响应体新增 `consumed` 键。
  * `GET /assets/{ast_id}` 在保留 `Authorization: Bearer` 的同时，允许该读路径用 `?token=` 查询参数认证（桌面端 `<img>` / `<a>` 无法附加请求头）；其余端点仍只认请求头。
  * 接口盘点：`GET /sessions`、`DELETE /sessions/{sid}` 在单窗口产品下保留为内部/运维接口（客户端不使用，不承诺稳定）；`POST /files`、`GET /files/{kb_id}`、`DELETE /files/{kb_id}` 在 OpenAPI 标记 `deprecated`（客户端改走 `/knowledge/*`），`POST /files/{kb_id}/promote` 仍是会话临时件转长期的唯一入口，未废弃；`/config/capabilities`、`/memory/sensitive/*` 为内部管理/诊断面（客户端不调用），`/accounting/meta` 为安卓端账本在用的客户端接口。
* 是否不兼容：否。全部为增量键/增量帧/增补认证通道；旧客户端不传 `X-Client-*` 头、不解析新帧时行为不变。
* 用户操作：无需操作。如需声明客户端最低版本，在 `.env` 中设置 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 后重启后端。

## 0.10.0

* 变更内容：首次发布。后端采用 PostgreSQL/pgvector 存储与本地分类资产目录，提供 HTTP/WebSocket 接口、对话原文回忆、知识库、日记与灵魂演化等能力；提供只读版本查询接口 `GET /version`。
* 是否不兼容：否（首个版本）。
* 用户操作：按[快速开始](../getting-started.md)初始化 `.env` 与模型配置后启动即可。
