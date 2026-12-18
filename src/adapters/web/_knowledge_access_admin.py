"""Authenticated /knowledge/access routes; auth/front-door stays in WebAdapter.

Body-shape convention matches ``_brand_admin.py``: a non-object JSON body or an
unparsable body is the local ``invalid_content`` code (400). Field-level problems
use the domain error codes from ``src.knowledge.access`` instead.
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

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
            return JSONResponse({"error": "invalid_content"}, status_code=400)

        ai_access = payload.get("ai_access")
        if not isinstance(ai_access, bool):
            return JSONResponse({"error": "invalid_content"}, status_code=400)
        expected_revision = payload.get("expected_revision")
        if expected_revision is not None and (
            not isinstance(expected_revision, int) or isinstance(expected_revision, bool)
        ):
            return JSONResponse({"error": "invalid_content"}, status_code=400)

        access = adapter._library_access
        if access is None:
            return JSONResponse({"error": "library_access_unavailable"}, status_code=503)

        try:
            view = await _run(
                access.set_access, library_id, ai_access,
                expected_revision=expected_revision, actor="user",
            )
        except UnknownLibrary:
            return JSONResponse({"error": "unknown_library"}, status_code=404)
        except AccessRevisionConflict as exc:
            return JSONResponse(
                {"error": "library_access_revision_conflict",
                 "current_revision": exc.current_revision},
                status_code=409,
            )
        except AccessUnavailable:
            return JSONResponse({"error": "library_access_unavailable"}, status_code=503)
        return JSONResponse(view)


async def _run(func, *args, **kwargs):
    import asyncio

    return await asyncio.to_thread(func, *args, **kwargs)
