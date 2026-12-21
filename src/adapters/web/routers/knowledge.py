"""adapters/web/routers/knowledge.py ——web 感官的唯一资料入口与知识库路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

入口唯一性（A2 收口）：`/knowledge/files*` 是资料上传/列表/详情/删除/转长期的
唯一主路径；旧 `/files*` 只保留 410 Gone 声明（`include_in_schema=False`），
不再提供第二套实现。响应身份统一为 `doc_id` + `library_id`。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse

from src.adapters.web import _MAX_UPLOAD_BYTES, valid_library_id
from src.adapters.web.errors import code_for_status, error_response, resolve_code
from src.knowledge.trash import TrashError

_LEGACY_FILES_DETAIL = (
    "旧 /files 资料入口已下线；请改用 /knowledge/files（上传/列表/详情/删除）"
    "与 /knowledge/files/{doc_id}/promote（临时资料转长期）。"
)


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册唯一资料入口 /knowledge/files* 与 /knowledge/* 权威面。"""
    # ------------------------------------------------- 旧 /files 入口（只留 410）
    # 不注册第二套业务实现：路由仍在（旧客户端得到明确下线答复），但不进
    # OpenAPI、不读 kb/store、不写任何数据。兼容窗口结束即可整段删除。

    @app.post("/files", include_in_schema=False)
    async def legacy_upload_file_gone() -> JSONResponse:
        return error_response("endpoint_gone", _LEGACY_FILES_DETAIL)

    @app.get("/files/{kb_id}", include_in_schema=False)
    async def legacy_file_meta_gone(kb_id: str) -> JSONResponse:
        return error_response(
            "endpoint_gone",
            f"旧 /files/{kb_id} 已下线；请改用 GET /knowledge/files/{kb_id}。",
        )

    @app.delete("/files/{kb_id}", include_in_schema=False)
    async def legacy_delete_file_gone(kb_id: str) -> JSONResponse:
        return error_response(
            "endpoint_gone",
            f"旧 DELETE /files/{kb_id} 已下线；请改用 "
            f"DELETE /knowledge/files/{kb_id}。",
        )

    @app.post("/files/{kb_id}/promote", include_in_schema=False)
    async def legacy_promote_file_gone(kb_id: str) -> JSONResponse:
        return error_response(
            "endpoint_gone",
            f"旧 /files/{kb_id}/promote 已下线；请改用 "
            f"POST /knowledge/files/{kb_id}/promote。",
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
                # 库实体面缺席（无 PG）时没有可读的说明：给空串而不是缺键，
                # 客户端读 description 不必判 undefined（增量键，旧客户端不受影响）。
                "description": "",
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
    # 不得用“不注册路由”伪装降级。本组端点是资料上传/列表/详情/删除的唯一入口。
    knowledge = web._knowledge_store

    @app.post("/knowledge/files/{doc_id}/promote")
    async def knowledge_file_promote(doc_id: str) -> JSONResponse:
        """POST /knowledge/files/{doc_id}/promote：会话临时件转长期（只登记提案）。

        临时资料转长期不直接迁移——本路由只登记提案（kernel 确认流
        ConfirmFlow.propose）并返回 proposal_id；确认（interactive_action 按钮
        value 携 proposal_id）到达后由确认流执行落账（KB scope 迁移 permanent）。
        确认前 KB 零迁移。高危动作的失败方向：确认流缺席 = 503（不默认放行）；
        仅会话临时件可转长期（永久件 400）；资料缺席 410。
        """
        kb = web._kb
        if kb is None:
            return error_response("unavailable", "知识面未装配（临时资料转长期缺席）")
        info = kb.meta(doc_id)
        if info is None:
            return error_response("gone", f"资料不存在或已删除：{doc_id}")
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
            "doc_id": doc_id,
            "title": str(info.get("title") or ""),
            "filename": str(info.get("filename") or ""),
        }
        logger.bind(session_id=sid, doc_id=doc_id).info(
            "web 转长期请求经确认流登记提案（scene=promote_to_permanent）"
        )
        try:
            proposal_id = await flow.propose("promote_to_permanent", proposal)
        except Exception as exc:  # noqa: BLE001 — 提案登记失败带说明
            logger.bind(session_id=sid, doc_id=doc_id).warning(
                "promote 提案登记失败：{!r}", exc
            )
            return error_response("internal_error", f"promote 提案登记失败：{exc}")
        return JSONResponse(
            {
                "proposal_id": proposal_id,
                "scene": "promote_to_permanent",
                "doc_id": doc_id,
                "session_id": sid,
                "status": "pending_confirmation",
            }
        )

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
                "library_not_found": 404,
                "library_type_mismatch": 400,
                "library_readonly": 403,
            }.get(str(kind or ""), 400)

        @app.get("/knowledge/files")
        async def knowledge_files_list(library_id: str | None = None,
                                       q: str | None = None,
                                       status: str | None = None,
                                       limit: int = 50,
                                       cursor: str | None = None) -> JSONResponse:
            """GET /knowledge/files：资料列表（唯一主路径，游标分页）。

            `?library_id=` 精确过滤某个逻辑库（缺省 = 全部普通资料，内置日记库与
            图库不出现）；传了才按库查（`library_id=diary` 可只读查看日记索引，
            `library_id=gallery` 可查看图库条目文档）。`?q=` 在服务端按文件名模糊
            搜索、`?status=` 精确过滤状态，两者与分页同时生效，`total` 与
            `total_bytes` 始终是过滤后的全量口径（不是当前页）。翻页用响应里的
            `next_cursor` 原样回传，直到其为 `null`；游标不透明、非法游标按第一页
            降级。`limit` 缺省 50，收口到 1..200。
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
            """DELETE /knowledge/files/{doc_id}：移入「最近删除」（可恢复，保留 N 天）。

            成功返回 `{deleted:true, trash:true, doc_id, library_id, item_type,
            retention_days, expires_at, status:"ok"}`；原件从 assets 挪进
            `data/knowledge_trash/<library_id>/`（共享资产只复制）。日记库 403
            `library_readonly`；目录同步资料 409 `library_directory_managed`；
            图库条目同样走回收站（不再硬删绕过）；不存在/已在回收站 404。
            """
            trash = getattr(web, "_trash_service", None)
            if trash is None:
                return error_response("unavailable", "知识回收站未装配，暂时无法删除资料")
            try:
                result = await asyncio.to_thread(trash.trash_document, doc_id)
            except TrashError as exc:
                extra = dict(exc.extra or {})
                if exc.code == "library_readonly":
                    # 内置日记库在资料面只读：删了也会被夜间对账重建，必须 403。
                    logger.info("拒绝从资料面删除内置库文档：{}", doc_id)
                    extra.setdefault("library_readonly", True)
                return error_response(
                    exc.code, exc.detail, status=exc.status, extra=extra or None)
            except Exception as exc:  # noqa: BLE001 — 删除失败带说明
                logger.warning("知识资料删除失败：{}", exc.__class__.__name__)
                return error_response(
                    "pg_failed", f"知识资料删除失败：{exc.__class__.__name__}")
            return JSONResponse(result)
