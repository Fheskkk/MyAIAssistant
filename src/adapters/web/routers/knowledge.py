"""adapters/web/routers/knowledge.py ——web 感官的资料与知识库路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

旧 /files 资料面保留兼容（deprecated，promote 仍在用）；/knowledge/* 是逻辑库与文档的权威面，过滤与只读判决在知识域服务内。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse

from src.adapters.web import (
    DEFAULT_LIBRARY_ID,
    _IMAGE_UPLOAD_EXTS,
    _MAX_UPLOAD_BYTES,
    valid_library_id,
)
from src.adapters.web.errors import code_for_status, error_response, resolve_code


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册旧 /files 资料面与 /knowledge/* 权威面。"""
    # ------------------------------------------------- /files 资料

    # 旧资料面（保留兼容，已标记 deprecated）：客户端已改走 /knowledge/*，
    # 这两个族里 /files/{kb_id}/promote 仍是会话临时件转长期的唯一入口（不废弃）。
    @app.post("/files", deprecated=True)
    async def upload_file(
        file: UploadFile | None = File(default=None),
        scope: str = Form(default=""),
        session_id: str = Form(default=""),
    ) -> JSONResponse:
        """POST /files（旧上传 API，已废弃：请改用 POST /knowledge/files）。

        multipart 上传 → 图片字节（魔数嗅探/
        扩展名自称图片）走 caption-then-embed 支路（_ingest_kb_image）；
        其余 → file_parser 解析 → 知识面三档路由 → {kb_id, mode}。scope 缺省 =
        长期库；会话临时件有两种写法：scope=session:{sid}，或 scope=session 加
        session_id 表单字段。20MB 上限（413）；
        解析失败已由 file_parser 降级——本路由对损坏文件照常返回 <400
        （不炸上传 API）。上传不产 T0 事件（资料不入对话流）。"""
        kb = web._kb
        if kb is None:
            return error_response("unavailable", "知识面未装配（/files 资料功能缺席）")
        if file is None:
            return error_response("missing_file", "multipart 缺 file 字段（上传文件必填）")
        content = await file.read()
        if len(content) > _MAX_UPLOAD_BYTES:
            return error_response("file_too_large", "文件超过上传上限 20MB")
        # —— 图片类型白名单扩展：魔数嗅探命中的字节（或扩展名自称
        # 图片）走 caption-then-embed 支路（_ingest_kb_image）；其余类型
        # 走 file_parser 三档路由。
        filename = str(file.filename or "")
        # 音视频闸（A9a）：解析前拦下，返回 415 + 明确文案，不给 file_parser
        # 把容器降级成乱码资料入库的机会（此前是静默错误数据）。
        from src.common.media import UNSUPPORTED_MEDIA_MESSAGE, is_media_upload

        if is_media_upload(filename, content):
            return error_response("unsupported_media", UNSUPPORTED_MEDIA_MESSAGE)
        _stem, _dot, _ext = filename.rpartition(".")
        from src.storage.assets import sniff_image_ext # 魔数表单点（纯函数）
        sniffed = sniff_image_ext(content)
        if sniffed is not None or (_dot and _ext.lower() in _IMAGE_UPLOAD_EXTS):
            return await web._ingest_kb_image(
                content, sniffed, filename,
                (scope or "").strip(), (session_id or "").strip(),
            )
        from src.storage.file_parser import parse # 解析引擎归 storage

        doc = parse(content, file.filename or "")
        scope_value = (scope or "").strip()
        sid_value = (session_id or "").strip()
        logger.bind(session_id=sid_value or None).info(
            "web 资料上传：{}（{} bytes，scope={!r}）",
            file.filename, len(content), scope_value or "permanent",
        )
        try:
            kb_id, mode = kb.ingest(doc, scope=scope_value,
                                    session_id=sid_value, filename=file.filename or "")
        except Exception as exc:  # noqa: BLE001 — 入库失败不炸 API（带说明 4xx）
            logger.warning("资料入库失败（{}）：{}", file.filename, exc)
            return error_response("invalid_content", f"资料入库失败：{exc}")
        # A8 中档资料摘要用模型（默认关闭）：上传仍按规则摘要立即返回，模型摘要
        # 作为后台任务替换待注入态；失败/超时保留规则摘要。mode 字面值与
        # knowledge.names.MODE_INDEXED 契约同源（adapters 不 import 知识单元）。
        if mode == "indexed":
            web.schedule_summary_refinement(str(doc.title), str(doc.text))
        # A2 身份增量：kb_id 即 doc_id（集合路径以 doc_id=kb_id 落库），聊天
        # 资料落在 default 库；旧键 kb_id/mode 不变（薄适配层）。
        return JSONResponse({
            "kb_id": kb_id,
            "mode": mode,
            "doc_id": kb_id,
            "library_id": DEFAULT_LIBRARY_ID,
        })

    @app.get("/files/{kb_id}", deprecated=True)
    async def file_meta(kb_id: str) -> JSONResponse:
        """GET /files/{kb_id}（旧上传 API，已废弃：改用 GET /knowledge/files）。

        资料元信息。未知/已删除
        → 410 Gone——路由面冻结（/files/{kb_id} 恒在），404 表示路由缺席，
        资源缺席须与之可区分：元信息缺席恒 410。"""
        kb = web._kb
        if kb is None:
            return error_response("unavailable", "知识面未装配（/files 资料功能缺席）")
        info = kb.meta(kb_id)
        if info is None:
            return error_response("gone", f"资料不存在或已删除：{kb_id}")
        # A2 身份增量：同一资料的身份统一为 doc_id + library_id；旧键不变。
        info = dict(info)
        info.setdefault("doc_id", info.get("kb_id") or kb_id)
        info.setdefault("library_id", DEFAULT_LIBRARY_ID)
        return JSONResponse(info)

    @app.delete("/files/{kb_id}", deprecated=True)
    async def delete_file(kb_id: str) -> JSONResponse:
        """DELETE /files/{kb_id}（旧上传 API，已废弃：改用 DELETE /knowledge/files/{id}）。

        仅长期库（用户手术权
        作用于资料）；会话临时件 403（随会话清理或 promote，不走手术）；
        未知 404。删除后检索不再命中（手术权闭环）。"""
        kb = web._kb
        if kb is None:
            return error_response("unavailable", "知识面未装配（/files 资料功能缺席）")
        try:
            kb.delete(kb_id)
        except KeyError:
            return error_response("not_found", f"未知资料 kb_id：{kb_id}")
        except PermissionError as exc:
            return error_response("forbidden", str(exc))
        except Exception as exc:  # noqa: BLE001 — 删除失败带说明（不炸 5xx 之外面）
            return error_response("invalid_content", f"资料删除失败：{exc}")
        return JSONResponse({"deleted": kb_id, "status": "ok"})

    @app.post("/files/{kb_id}/promote")
    async def promote_file(kb_id: str, payload: dict | None = None) -> JSONResponse:
        """POST /files/{kb_id}/promote：临时资料转长期不直接
        迁移——本路由只**登记提案**（kernel 确认流 ConfirmFlow.propose）并
        返回 proposal_id；确认（interactive_action 按钮 value 携 proposal_id）
        到达后由确认流执行落账（KB scope 迁移 permanent）。确认前 KB 零迁移。
        高危动作的失败方向：确认流缺席 = 503（不默认放行）；仅会话临时件可
        转长期（永久件 400）；资料缺席 410（元信息路由同款语义）。

        提案登记后经确认流观察缝向发起的会话推 confirm_request 帧（桌面端
        确认卡：id=proposal_id、question、options），用户确认/拒绝以
        POST /chat {interactive_action} 回传；/files 族其余端点已标记废弃，
        本端点仍是会话临时件转长期的唯一业务入口。"""
        kb = web._kb
        if kb is None:
            return error_response("unavailable", "知识面未装配（/files 资料功能缺席）")
        info = kb.meta(kb_id)
        if info is None:
            return error_response("gone", f"资料不存在或已删除：{kb_id}")
        scope_value = str(info.get("scope") or "")
        if not scope_value.startswith("session:"):
            return error_response(
                "invalid_content", "仅会话临时件可转长期（永久件已在长期库）")
        flow = getattr(web._kernel_ref, "confirm_flow", None)
        if flow is None or not callable(getattr(flow, "propose", None)):
            return error_response(
                "unavailable", "确认流未装配（转长期需用户确认，拒绝直接迁移）")
        sid = scope_value.split(":", 1)[1].strip()
        proposal = {
            "session_id": sid,
            "kb_id": kb_id,
            "title": str(info.get("title") or ""),
            "filename": str(info.get("filename") or ""),
        }
        logger.bind(session_id=sid, kb_id=kb_id).info(
            "web 转长期请求经确认流登记提案（scene=promote_to_permanent）"
        )
        try:
            proposal_id = await flow.propose("promote_to_permanent", proposal)
        except Exception as exc:  # noqa: BLE001 — 提案登记失败带说明
            logger.bind(session_id=sid, kb_id=kb_id).warning(
                "promote 提案登记失败：{!r}", exc
            )
            return error_response("internal_error", f"promote 提案登记失败：{exc}")
        return JSONResponse(
            {
                "proposal_id": proposal_id,
                "scene": "promote_to_permanent",
                "kb_id": kb_id,
                "session_id": sid,
                "status": "pending_confirmation",
            }
        )

    # ------------------------------------------------- /knowledge/libraries 逻辑库
    @app.get("/knowledge/libraries")
    async def knowledge_libraries(include: str | None = None,
                                  include_archived: int = 0) -> JSONResponse:
        """逻辑知识库清单与逐库生效方案。

        A9a 起：注入了库实体面时改读 `LibraryService`（响应**只增键**：
        `name/description/type/type_label/builtin/source_kind/status/created_at/
        updated_at/revision`，`retrieval`/`generation`/`ai_access` 与
        `default_library_id`/`count` 逐字不变；`?include=index` 才附带 `index`
        ——避免每次列表都做逐库聚合查询）。库实体面缺席时沿用配置装载（旧行为）。
        """
        from dataclasses import asdict

        from src.knowledge.config import load_library_plans

        service = getattr(web, "_library_service", None)
        if service is not None:
            wanted = {
                part.strip() for part in str(include or "").split(",") if part.strip()
            }
            try:
                body = await asyncio.to_thread(
                    service.list_libraries,
                    include_index="index" in wanted,
                    include_archived=bool(include_archived),
                )
            except Exception as exc:  # noqa: BLE001 — 库实体面失败明确降级
                logger.warning("知识库清单读取失败：{}", exc.__class__.__name__)
                return error_response("catalog_unavailable", "知识库清单读取失败")
            return JSONResponse(body)

        try:
            plans = await asyncio.to_thread(load_library_plans)
        except Exception as exc:  # noqa: BLE001 — 配置坏 = 明确降级
            logger.warning("知识库方案读取失败：{}", exc.__class__.__name__)
            return error_response(
                "catalog_unavailable",
                f"知识库方案读取失败：{exc.__class__.__name__}")
        access = web._library_access
        authorised = frozenset()
        if access is not None:
            try:
                authorised = await asyncio.to_thread(access.authorised_ids)
            except Exception as exc:  # noqa: BLE001 — 授权读取失败按未授权报告
                logger.warning("知识库授权读取失败（按未授权报告）：{}", exc.__class__.__name__)
        libraries = [
            {
                "library_id": plan.library_id,
                "name": plan.name,
                "retrieval": asdict(plan.retrieval),
                "generation": asdict(plan.generation),
                "ai_access": plan.library_id in authorised,
            }
            for plan in sorted(plans.values(), key=lambda item: item.library_id)
        ]
        return JSONResponse({
            "default_library_id": "default",
            "libraries": libraries,
            "count": len(libraries),
        })

    # ------------------------------------------------- /knowledge/files 资料（PG 权威面）
    # PG-only 启动装配必然注入 knowledge_store；装配失败即启动失败关闭，
    # 不得用“不注册路由”伪装降级。本组端点按逻辑库管理文档；/files 族经
    # KnowledgeBase 处理聊天里的临时资料（底层同为 PostgreSQL 集合面）。
    knowledge = web._knowledge_store
    if knowledge is not None:

        def _knowledge_failure_status(kind: str | None) -> int:
            return {
                "unsupported": 415,
                "unsupported_media": 415,
                "empty_text": 422,
                "parse_failed": 422,
                "asset_store_missing": 503,
                "storage_failed": 503,
                "pg_failed": 503,
                "invalid_library": 400,
                "library_type_mismatch": 400,
                "library_readonly": 403,
            }.get(str(kind or ""), 400)

        @app.get("/knowledge/files")
        async def knowledge_files_list(library_id: str | None = None,
                                       q: str | None = None,
                                       status: str | None = None,
                                       limit: int = 50,
                                       cursor: str | None = None) -> JSONResponse:
            """GET /knowledge/files：资料列表（主路径，游标分页）。

            `?library_id=` 精确过滤某个逻辑库（缺省 = 全部可展示库）；内置日记库
            不出现在列表里（查询层过滤，不靠前端）。`?q=` 在服务端按文件名模糊
            搜索、`?status=` 精确过滤状态，两者与分页同时生效，`total` 与
            `total_bytes` 始终是过滤后的全量口径（不是当前页）。翻页用响应里的
            `next_cursor` 原样回传，直到其为 `null`；游标不透明、非法游标按第一页
            降级。`limit` 缺省 50，收口到 1..200。契约见 docs/design/knowledge-api.md §2.1。
            """
            if library_id is not None and not valid_library_id(library_id):
                return error_response("invalid_library", f"知识库标识非法：{library_id}")
            try:
                page = await asyncio.to_thread(
                    knowledge.page_documents, library_id, status=status,
                    query=q, limit=limit, cursor=cursor,
                )
            except Exception as exc:  # noqa: BLE001 — 读面失败明确降级
                logger.warning("知识资料列表读取失败：{}", exc.__class__.__name__)
                return error_response(
                    "pg_failed", f"知识资料读取失败：{exc.__class__.__name__}")
            documents = page["items"]
            return JSONResponse({
                "documents": documents,
                "count": len(documents),
                "total": page["total"],
                "total_bytes": page["total_bytes"],
                "limit": page["limit"],
                "next_cursor": page["next_cursor"],
            })

        @app.post("/knowledge/files")
        async def knowledge_files_upload(
            file: UploadFile | None = File(default=None),
            library_id: str | None = Form(default=None),
        ) -> JSONResponse:
            if file is None:
                return error_response("missing_file", "multipart 缺 file 字段（上传文件必填）")
            content = await file.read(_MAX_UPLOAD_BYTES + 1)
            if len(content) > _MAX_UPLOAD_BYTES:
                return error_response("file_too_large", "文件超过上传上限 20MB")
            try:
                result = await asyncio.to_thread(
                    knowledge.ingest,
                    str(file.filename or ""),
                    content,
                    file.content_type,
                    library_id=library_id or None,
                )
            except Exception as exc:  # noqa: BLE001 — 入库异常不伪造成功
                logger.warning(
                    "知识资料入库失败（{}）：{}",
                    file.filename, exc.__class__.__name__,
                )
                return error_response(
                    "pg_failed", f"知识资料入库失败：{exc.__class__.__name__}",
                    extra={"status": "failed"})
            if result.get("status") != "ready":
                # 结构化失败结果（status=failed + error_kind）也收口同一信封：
                # error 取 error_kind（须是注册表稳定码），中文原文进 detail。
                kind = str(result.get("error_kind") or "")
                status = _knowledge_failure_status(kind)
                code, _fallback = resolve_code(kind, fallback=code_for_status(status))
                return error_response(
                    code, result.get("error"), status=status,
                    extra={"error_kind": kind})
            return JSONResponse(
                result, status_code=200 if result.get("duplicate") else 201
            )

        @app.get("/knowledge/files/{doc_id}")
        async def knowledge_file_detail(doc_id: str) -> JSONResponse:
            try:
                detail = await asyncio.to_thread(knowledge.get, doc_id)
            except Exception as exc:  # noqa: BLE001 — 读面失败明确降级
                logger.warning("知识资料读取失败：{}", exc.__class__.__name__)
                return error_response(
                    "pg_failed", f"知识资料读取失败：{exc.__class__.__name__}")
            if detail is None:
                return error_response("not_found", f"知识资料不存在或已删除：{doc_id}")
            return JSONResponse(detail)

        @app.delete("/knowledge/files/{doc_id}")
        async def knowledge_file_delete(doc_id: str) -> JSONResponse:
            from src.knowledge.documents import ReadOnlyLibraryError

            try:
                deleted = await asyncio.to_thread(knowledge.delete, doc_id)
            except ReadOnlyLibraryError as exc:
                # 内置日记库在资料面只读：删了也会被夜间对账重建，必须 403。
                logger.info("拒绝从资料面删除内置库文档：{}", doc_id)
                return error_response(
                    "library_readonly", str(exc), extra={"library_readonly": True})
            except Exception as exc:  # noqa: BLE001 — 删除失败带说明
                logger.warning("知识资料删除失败：{}", exc.__class__.__name__)
                return error_response(
                    "pg_failed", f"知识资料删除失败：{exc.__class__.__name__}")
            if not deleted:
                return error_response("not_found", f"知识资料不存在或已删除：{doc_id}")
            return JSONResponse({"deleted": doc_id, "status": "ok"})
