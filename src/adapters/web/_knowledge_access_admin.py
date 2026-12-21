"""Authenticated /knowledge/access routes; auth/front-door stays in WebAdapter.

Body-shape convention matches ``_brand_admin.py``: a non-object JSON body or an
unparsable body is the local ``invalid_content`` code (400). Field-level problems
use the domain error codes from ``src.knowledge.access`` instead.
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from src.adapters.web.errors import error_response
from src.knowledge.access import (
    AccessRevisionConflict,
    AccessUnavailable,
    UnknownLibrary,
)


def register(app, adapter) -> None:
    async def body(request: Request) -> dict:
        try:
            result = await request.json()
        except Exception:
            raise ValueError("invalid_content") from None
        if not isinstance(result, dict):
            raise ValueError("invalid_content")
        return result

    @app.get("/knowledge/access")
    async def get_knowledge_access() -> JSONResponse:
        """GET /knowledge/access：库级 AI 访问授权视图（见 LibraryAccess.view）。"""
        access = adapter._library_access
        if access is None:
            return JSONResponse(
                {"state": "unavailable", "revision": 0, "libraries": []}
            )
        view = await _run(access.view)
        return JSONResponse(view)

    @app.put("/knowledge/access/{library_id}")
    async def put_knowledge_access(library_id: str, request: Request) -> JSONResponse:
        """PUT /knowledge/access/{library_id}：改单个库的 ai_access。

        请求体 {ai_access, expected_revision?}；成功 -> 200 与 GET 同形态视图；
        400 invalid_content（非对象体/字段类型错）；404 unknown_library（不在
        库目录里）；409 library_access_revision_conflict（current_revision）；
        503 library_access_unavailable。
        """
        try:
            payload = await body(request)
        except ValueError:
            return error_response("invalid_content")

        ai_access = payload.get("ai_access")
        if not isinstance(ai_access, bool):
            return error_response("invalid_content")
        expected_revision = payload.get("expected_revision")
        if expected_revision is not None and (
            not isinstance(expected_revision, int) or isinstance(expected_revision, bool)
        ):
            return error_response("invalid_content")

        access = adapter._library_access
        if access is None:
            return error_response("library_access_unavailable")
        try:
            before = await _run(
                lambda: library_id in (access.authorised_ids() or frozenset()))
        except Exception:  # noqa: BLE001 — 只用于事件的前值，读不到按未知（不改写事件语义）
            before = None

        try:
            view = await _run(
                access.set_access, library_id, ai_access,
                expected_revision=expected_revision, actor="user",
            )
        except UnknownLibrary:
            return error_response("unknown_library")
        except AccessRevisionConflict as exc:
            return error_response(
                "library_access_revision_conflict",
                extra={"current_revision": exc.current_revision},
            )
        except AccessUnavailable:
            return error_response("library_access_unavailable")
        # 库级 AI 访问变更属于库 update（knowledge_library_updated）：
        # PATCH /knowledge/libraries 已在自己的更新事件里记账；本端点单独改授权时
        # 在这里补发（事件失败不反转已写入的授权记录）。
        if before is not None and before != bool(ai_access):
            await _emit_update(adapter, library_id, "ai_access", before, bool(ai_access))
        return JSONResponse(view)


async def _run(func, *args, **kwargs):
    import asyncio

    return await asyncio.to_thread(func, *args, **kwargs)


async def _emit_update(adapter, library_id: str, key: str, before, after) -> None:
    """经装配根注入的生命周期事件发射器落账（同步 emit 放线程池；失败只记日志）。"""
    emitter = getattr(adapter, "_knowledge_events", None)
    if emitter is None:
        return
    emit = getattr(emitter, "emit", emitter)
    if not callable(emit):
        return
    try:
        await _run(
            emit, "knowledge_library_updated", library_id=library_id,
            changed_keys=[key], before={key: before}, after={key: after},
        )
    except Exception:  # noqa: BLE001 — 事件不拖垮授权接口
        pass
