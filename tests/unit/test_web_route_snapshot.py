"""web 路由快照：拆分前后方法 / 路径 / handler 名逐条一致（A4 验收点 1）。

快照取自 A3 基线（拆分前）的 ``WebAdapter.app.routes``：路径、HTTP 方法、
handler 函数名与注册顺序全部冻结。handler 名是 OpenAPI operationId 的来源，
改名等于改契约，因此这里逐条比对而不是只比路径集合。

构造面：注入假 knowledge_store 以覆盖条件注册族（/knowledge/files* 只在
知识存储在场时注册）；diary / accounting 服务按 tmp 数据根缺省装配，与生产
启动形态一致。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from src.adapters.web import WebAdapter
from src.notes import NotesStore


class _Knowledge:
    """最小知识存储鸭子面（只要求 list_documents，路由注册期不调用）。"""

    def list_documents(self, library_id=None):
        return []


ROUTE_SNAPSHOT = [
    # 接口文档面（/openapi.json、/docs、/docs/oauth2-redirect、/redoc）
    # 出厂不注册：服务端只提供 API，不暴露可交互接口清单；开发态
    # ASSISTANT_WEB_DOCS=1 才追加这四条（见 test_web_api_docs_toggle.py）。
    ('APIRoute', 'POST', '/chat', 'chat'),
    ('APIRoute', 'POST', '/chat/stop', 'chat_stop'),
    ('APIRoute', 'POST', '/tasks', 'create_task'),
    ('APIRoute', 'GET', '/tasks', 'list_tasks'),
    ('APIRoute', 'GET', '/tasks/{task_id}', 'get_task'),
    ('APIRoute', 'POST', '/tasks/{task_id}/cancel', 'cancel_task'),
    ('APIRoute', 'POST', '/session', 'session_alloc'),
    ('APIWebSocketRoute', '', '/stream/{session_id}', 'stream'),
    ('APIWebSocketRoute', '', '/stream/{session_id}/audio', 'stream_audio'),
    ('APIRoute', 'GET', '/history', 'global_history'),
    ('APIRoute', 'GET', '/history/voice', 'history_voice'),
    # UI2：关键词查找（精确段，必须先于 /history/{session_id}）
    ('APIRoute', 'GET', '/history/search', 'history_search'),
    ('APIRoute', 'GET', '/history/{session_id}', 'history'),
    ('APIRoute', 'GET', '/sessions', 'sessions'),
    ('APIRoute', 'DELETE', '/sessions/{session_id}', 'end_session'),
    ('APIRoute', 'GET', '/config', 'get_config'),
    ('APIRoute', 'PUT', '/config', 'put_config'),
    ('APIRoute', 'GET', '/config/setup-status', 'setup_status'),
    ('APIRoute', 'GET', '/config/brand', 'get_brand_config'),
    ('APIRoute', 'POST', '/config/brand/avatar/{role}', 'upload_brand_avatar'),
    ('APIRoute', 'DELETE', '/config/brand/avatar/{role}', 'delete_brand_avatar'),
    # 旧 /files 族只留 410 声明（不进 OpenAPI），不再是第二套实现
    ('APIRoute', 'POST', '/files', 'legacy_upload_file_gone'),
    ('APIRoute', 'GET', '/files/{kb_id}', 'legacy_file_meta_gone'),
    ('APIRoute', 'DELETE', '/files/{kb_id}', 'legacy_delete_file_gone'),
    ('APIRoute', 'POST', '/files/{kb_id}/promote', 'legacy_promote_file_gone'),
    ('APIRoute', 'GET', '/knowledge/libraries', 'knowledge_libraries'),
    ('APIRoute', 'POST', '/knowledge/files/{doc_id}/promote', 'knowledge_file_promote'),
    ('APIRoute', 'GET', '/knowledge/files', 'knowledge_files_list'),
    ('APIRoute', 'POST', '/knowledge/files', 'knowledge_files_upload'),
    ('APIRoute', 'GET', '/knowledge/files/{doc_id}', 'knowledge_file_detail'),
    ('APIRoute', 'DELETE', '/knowledge/files/{doc_id}', 'knowledge_file_delete'),
    # A9a：库实体与图库端点（追加注册在资料面之后，旧路由逐条不动）
    ('APIRoute', 'POST', '/knowledge/libraries', 'library_create'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}', 'library_detail'),
    ('APIRoute', 'PATCH', '/knowledge/libraries/{library_id}', 'library_update'),
    ('APIRoute', 'DELETE', '/knowledge/libraries/{library_id}', 'library_delete'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/trash/restore', 'library_trash_restore_library'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/index', 'library_index_status'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/index/rebuild', 'library_index_rebuild'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/index/jobs/{job_id}', 'library_index_job'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/files', 'library_files_list'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/files', 'library_files_upload'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/files/{doc_id}', 'library_file_detail'),
    ('APIRoute', 'DELETE', '/knowledge/libraries/{library_id}/files/{doc_id}', 'library_file_delete'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/items', 'library_items_list'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/items/batch', 'library_items_batch'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/items', 'library_item_reference'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/images', 'library_image_upload'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/items/{doc_id}', 'library_item_detail'),
    ('APIRoute', 'PATCH', '/knowledge/libraries/{library_id}/items/{doc_id}', 'library_item_update'),
    ('APIRoute', 'DELETE', '/knowledge/libraries/{library_id}/items/{doc_id}', 'library_item_delete'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/items/{doc_id}/thumbnail', 'library_item_thumbnail'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/search', 'library_search'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/storage', 'library_storage'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/albums', 'library_albums_list'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/albums', 'library_album_create'),
    ('APIRoute', 'PATCH', '/knowledge/libraries/{library_id}/albums/{album_id}', 'library_album_update'),
    ('APIRoute', 'DELETE', '/knowledge/libraries/{library_id}/albums/{album_id}', 'library_album_delete'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/tags', 'library_tags_list'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/tags', 'library_tag_create'),
    ('APIRoute', 'PATCH', '/knowledge/libraries/{library_id}/tags/{tag_id}', 'library_tag_update'),
    ('APIRoute', 'DELETE', '/knowledge/libraries/{library_id}/tags/{tag_id}', 'library_tag_delete'),
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/trash', 'library_trash_list'),
    ('APIRoute', 'POST', '/knowledge/libraries/{library_id}/trash/{doc_id}/restore', 'library_trash_restore'),
    ('APIRoute', 'DELETE', '/knowledge/libraries/{library_id}/trash', 'library_trash_purge'),
    # 最近删除条目的鉴权预览（从回收目录读原件字节，不恢复/不删除）
    ('APIRoute', 'GET', '/knowledge/libraries/{library_id}/trash/{doc_id}/thumbnail', 'library_trash_item_thumbnail'),
    # 统一最近删除（资料 / 图库 / 自建库；跨库查询、恢复、清空）
    ('APIRoute', 'GET', '/knowledge/trash', 'knowledge_trash_list'),
    ('APIRoute', 'POST', '/knowledge/trash/{doc_id}/restore', 'knowledge_trash_restore'),
    ('APIRoute', 'DELETE', '/knowledge/trash', 'knowledge_trash_purge'),
    ('APIRoute', 'GET', '/diary', 'diary_list'),
    ('APIRoute', 'GET', '/diary/calendar', 'diary_calendar'),
    ('APIRoute', 'GET', '/diary/{day}', 'diary_read'),
    ('APIRoute', 'PUT', '/diary/{day}', 'diary_save'),
    ('APIRoute', 'POST', '/diary/import', 'diary_import'),
    ('APIRoute', 'GET', '/accounting/categories', 'accounting_categories'),
    ('APIRoute', 'POST', '/accounting/categories', 'accounting_category_create'),
    ('APIRoute', 'PUT', '/accounting/categories/{category_id}', 'accounting_category_update'),
    ('APIRoute', 'DELETE', '/accounting/categories/{category_id}', 'accounting_category_delete'),
    ('APIRoute', 'POST', '/accounting/categories/{category_id}/move', 'accounting_category_move'),
    ('APIRoute', 'GET', '/accounting/meta', 'accounting_meta'),
    ('APIRoute', 'GET', '/accounting/template', 'accounting_template'),
    ('APIRoute', 'GET', '/accounting/transactions', 'accounting_transactions'),
    ('APIRoute', 'POST', '/accounting/transactions', 'accounting_transaction_create'),
    ('APIRoute', 'GET', '/accounting/transactions/{txn_id}', 'accounting_transaction_read'),
    ('APIRoute', 'PUT', '/accounting/transactions/{txn_id}', 'accounting_transaction_update'),
    ('APIRoute', 'DELETE', '/accounting/transactions/{txn_id}', 'accounting_transaction_delete'),
    ('APIRoute', 'GET', '/accounting/stats', 'accounting_stats'),
    ('APIRoute', 'POST', '/accounting/import', 'accounting_import'),
    ('APIRoute', 'GET', '/accounting/export', 'accounting_export'),
    ('APIRoute', 'GET', '/assets/{ast_id}', 'get_asset'),
    ('APIRoute', 'POST', '/audio', 'audio_ingest'),
    ('APIRoute', 'POST', '/images', 'image_ingest'),
    ('APIRoute', 'GET', '/mcp/servers', 'mcp_servers'),
    ('APIRoute', 'POST', '/mcp/servers', 'mcp_add_server'),
    ('APIRoute', 'PUT', '/mcp/servers/{name}', 'mcp_update_server'),
    ('APIRoute', 'DELETE', '/mcp/servers/{name}', 'mcp_delete_server'),
    ('APIRoute', 'POST', '/mcp/reload', 'mcp_reload'),
    ('APIRoute', 'GET', '/config/providers', 'providers_list'),
    ('APIRoute', 'POST', '/config/providers', 'providers_add'),
    ('APIRoute', 'PUT', '/config/providers/{name}', 'providers_update'),
    ('APIRoute', 'DELETE', '/config/providers/{name}', 'providers_delete'),
    ('APIRoute', 'GET', '/config/providers/{name}/models', 'providers_models'),
    ('APIRoute', 'GET', '/config/providers/{name}/balance', 'providers_balance'),
    # 渠道预设（数据层 configs/channel_presets.yaml；自定义卡由前端固定排第一）
    ('APIRoute', 'GET', '/config/channel-presets', 'channel_presets'),
    ('APIRoute', 'GET', '/config/models', 'models_list'),
    ('APIRoute', 'PUT', '/config/models', 'models_upsert'),
    ('APIRoute', 'DELETE', '/config/models', 'models_delete'),
    ('APIRoute', 'GET', '/config/roles', 'roles_view'),
    ('APIRoute', 'PUT', '/config/roles/{role}', 'role_set'),
    ('APIRoute', 'GET', '/config/speech/providers', 'speech_providers_list'),
    ('APIRoute', 'POST', '/config/speech/providers', 'speech_providers_add'),
    ('APIRoute', 'PUT', '/config/speech/providers/{name}', 'speech_providers_update'),
    ('APIRoute', 'DELETE', '/config/speech/providers/{name}', 'speech_providers_delete'),
    ('APIRoute', 'GET', '/config/speech/roles', 'speech_roles_view'),
    ('APIRoute', 'PUT', '/config/speech/roles/{role}', 'speech_role_set'),
    ('APIRoute', 'GET', '/config/speech/params', 'speech_params_view'),
    ('APIRoute', 'PUT', '/config/speech/params', 'speech_params_set'),
    ('APIRoute', 'POST', '/config/speech/tts/test', 'speech_tts_test'),
    ('APIRoute', 'GET', '/recall/status', 'recall_status'),
    ('APIRoute', 'GET', '/memory/status', 'memory_status'),
    ('APIRoute', 'GET', '/soul/operations/{request_id}', 'status'),
    ('APIRoute', 'GET', '/soul/history', 'history'),
    ('APIRoute', 'GET', '/soul/history/{version}', 'version'),
    ('APIRoute', 'GET', '/config/capabilities', 'capability_status'),
    ('APIRoute', 'POST', '/config/capabilities/probe', 'capability_probe'),
    ('APIRoute', 'GET', '/knowledge/embeddings/spaces', 'knowledge_embedding_spaces'),
    ('APIRoute', 'POST', '/knowledge/embeddings/spaces', 'knowledge_embedding_build'),
    ('APIRoute', 'GET', '/knowledge/embeddings/jobs/{job_id}', 'knowledge_embedding_job'),
    ('APIRoute', 'POST', '/knowledge/embeddings/spaces/{space_id}/switch', 'knowledge_embedding_switch'),
    ('APIRoute', 'POST', '/knowledge/embeddings/jobs/{job_id}/retry', 'knowledge_embedding_retry'),
    # 暂停后的人工检测（成功解除暂停 / 失败保持并更新原因）
    ('APIRoute', 'POST', '/knowledge/embeddings/spaces/{space_id}/probe', 'knowledge_embedding_probe'),
    ('APIRoute', 'GET', '/memory/embedding/spaces', 'embedding_spaces'),
    ('APIRoute', 'POST', '/memory/embedding/spaces', 'embedding_build'),
    ('APIRoute', 'GET', '/memory/embedding/jobs/{job_id}', 'embedding_job'),
    ('APIRoute', 'POST', '/memory/embedding/spaces/{space_id}/switch', 'embedding_switch'),
    ('APIRoute', 'POST', '/memory/embedding/jobs/{job_id}/retry', 'embedding_retry'),
    ('APIRoute', 'POST', '/memory/embedding/spaces/{space_id}/probe', 'embedding_probe'),
    ('APIRoute', 'GET', '/config/rerank', 'rerank_status'),
    ('APIRoute', 'PUT', '/config/rerank', 'rerank_update'),
    ('APIRoute', 'POST', '/memory/sensitive/preview', 'preview'),
    ('APIRoute', 'POST', '/memory/sensitive/requests', 'submit'),
    ('APIRoute', 'GET', '/memory/sensitive/requests/{request_id}', 'status'),
    ('APIRoute', 'POST', '/memory/sensitive/requests/{request_id}/retry', 'retry'),
    ('APIRoute', 'POST', '/memory/sensitive/requests/{request_id}/undo', 'undo'),
    ('APIRoute', 'GET', '/memory/sensitive/assets', 'assets'),
    ('APIRoute', 'POST', '/memory/sensitive/erase', 'erase'),
    ('APIRoute', 'PUT', '/config/brand/names', 'put_brand_names'),
    ('APIRoute', 'GET', '/knowledge/access', 'get_knowledge_access'),
    ('APIRoute', 'PUT', '/knowledge/access/{library_id}', 'put_knowledge_access'),
    ('APIRoute', 'GET', '/soul', 'soul_view'),
    ('APIRoute', 'GET', '/identity', 'identity'),
    ('APIRoute', 'GET', '/version', 'version'),
    # 存活探针：仅回环可达（非回环由认证中间件回 404），不要求 token
    ('APIRoute', 'GET', '/healthz', 'healthz'),
    ('APIRoute', 'GET', '/monitor/storage', 'monitor_storage'),
    ('APIRoute', 'GET', '/monitor/eventstream', 'monitor_eventstream'),
    ('APIRoute', 'GET', '/monitor/projections', 'monitor_projections'),
    ('APIRoute', 'GET', '/monitor/refine', 'monitor_refine'),
    ('APIRoute', 'GET', '/monitor/refine/status', 'monitor_refine_status'),
    ('APIRoute', 'GET', '/monitor/tasks', 'monitor_tasks'),
    ('APIRoute', 'GET', '/monitor/llm', 'monitor_llm'),
    ('APIRoute', 'GET', '/monitor/proactive', 'monitor_proactive'),
    ('APIRoute', 'GET', '/monitor/speech', 'monitor_speech'),
    ('APIRoute', 'GET', '/companion/config', 'companion_config'),
    ('APIRoute', 'GET', '/companion/resources/manifest', 'companion_resource_manifest'),
    # 初始形象（日和）后台下载：状态/确保/跳过/手动重试（幂等只增）
    ('APIRoute', 'GET', '/companion/default-avatar/status', 'companion_default_avatar_status'),
    ('APIRoute', 'POST', '/companion/default-avatar/ensure', 'companion_default_avatar_ensure'),
    ('APIRoute', 'POST', '/companion/default-avatar/skip', 'companion_default_avatar_skip'),
    ('APIRoute', 'POST', '/companion/default-avatar/retry', 'companion_default_avatar_retry'),
    ('APIRoute', 'GET', '/companion/avatars', 'companion_avatars'),
    ('APIRoute', 'GET', '/companion/avatars/{avatar_id}', 'companion_avatar_descriptor'),
    ('APIRoute', 'POST', '/companion/avatars/{avatar_id}/activate', 'companion_avatar_activate'),
    ('APIRoute', 'POST', '/companion/avatars/import', 'companion_avatar_import'),
    ('APIRoute', 'GET', '/companion/avatars/{avatar_id}/export', 'companion_avatar_export'),
    ('APIRoute', 'DELETE', '/companion/avatars/{avatar_id}', 'companion_avatar_delete'),
    ('APIRoute', 'POST', '/companion/avatars/deactivate', 'companion_avatar_deactivate'),
    ('APIRoute', 'GET', '/companion/avatars/{avatar_id}/files/{file_path:path}', 'companion_avatar_file'),
    # AI 文档区（AI 的笔记）：只读两条，末尾追加（注册顺序 = 快照顺序）
    ('APIRoute', 'GET', '/notes/tree', 'notes_tree'),
    ('APIRoute', 'GET', '/notes/file', 'notes_file'),
    # 待办/日程只读总览：末尾追加（投影缺席 = 503，端点恒注册）
    ('APIRoute', 'GET', '/intentions/overview', 'intentions_overview'),
]


def _route_rows(tmp_path: Path) -> list[tuple[str, str, str, str]]:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, knowledge_store=_Knowledge(),
        notes_service=NotesStore(tmp_path),
    )
    rows = []
    for route in adapter.app.routes:
        path = getattr(route, "path", None)
        if path is None:
            continue
        endpoint = getattr(route, "endpoint", None)
        rows.append((
            type(route).__name__,
            ",".join(sorted(getattr(route, "methods", []) or [])),
            path,
            getattr(endpoint, "__name__", "") if endpoint is not None else "",
        ))
    return rows


def test_route_snapshot_matches_baseline(tmp_path):
    assert _route_rows(tmp_path) == ROUTE_SNAPSHOT


def test_snapshot_covers_every_router_domain():
    paths = {row[2] for row in ROUTE_SNAPSHOT}
    for prefix in ("/chat", "/history", "/files", "/knowledge", "/diary",
                   "/accounting", "/assets", "/audio", "/images", "/mcp",
                   "/config", "/memory", "/soul", "/monitor", "/companion",
                   "/notes", "/intentions"):
        assert any(p == prefix or p.startswith(prefix + "/") for p in paths), prefix
