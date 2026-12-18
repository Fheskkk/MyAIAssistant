"""Authenticated /config/brand/names route; auth/front-door stays in WebAdapter.

Body-shape convention: a non-object JSON body or an unparsable body is the
local ``invalid_content`` code (400). Field-level problems use the domain
error codes from ``src.brand.names`` instead.
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from src.brand.names import (
    NameValidationError,
    NamesRevisionConflict,
    NamesUnavailable,
)


def register(app, adapter):
    async def body(request: Request) -> dict:
        try:
            result = await request.json()
        except Exception:
            raise ValueError("invalid_content") from None
        if not isinstance(result, dict):
            raise ValueError("invalid_content")
        return result

    @app.put("/config/brand/names")
    async def put_brand_names(request: Request) -> JSONResponse:
        """PUT /config/brand/names：改 AI 名/用户名（独立名称记录）。

        请求体 {ai_name?, user_name?, expected_revision?}；成功 -> 200
        GET /config/brand 同形态 + names_revision；400 invalid_name（field,
        reason）或 invalid_content（非对象体/字段类型错）；409
        names_revision_conflict（current_revision）；503 names_unavailable。
        """
        try:
            payload = await body(request)
        except ValueError:
            return JSONResponse({"error": "invalid_content"}, status_code=400)

        ai_name = payload.get("ai_name") if "ai_name" in payload else None
        user_name = payload.get("user_name") if "user_name" in payload else None
        expected_revision = payload.get("expected_revision")
        if expected_revision is not None and (
            not isinstance(expected_revision, int) or isinstance(expected_revision, bool)
        ):
            return JSONResponse({"error": "invalid_content"}, status_code=400)
        if ai_name is None and user_name is None:
            return JSONResponse(
                {"error": "invalid_name", "field": None, "reason": "empty_request"},
                status_code=400,
            )

        root = adapter._events_root()
        if root is None:
            return JSONResponse({"error": "names_unavailable"}, status_code=503)

        from src.brand.names import write_names

        try:
            names = await _run(write_names, root, ai_name=ai_name, user_name=user_name,
                                expected_revision=expected_revision, actor="user")
        except NameValidationError as exc:
            return JSONResponse(
                {"error": "invalid_name", "field": exc.field, "reason": exc.reason},
                status_code=400,
            )
        except NamesRevisionConflict as exc:
            return JSONResponse(
                {"error": "names_revision_conflict", "current_revision": exc.current_revision},
                status_code=409,
            )
        except NamesUnavailable:
            return JSONResponse({"error": "names_unavailable"}, status_code=503)

        # 名字落定后刷新 brand.json：头像随新名字搬运（BrandStore.ensure）。
        store = adapter._brand_store
        config = None
        if store is not None:
            defaults = {"ai_name": names.ai_name, "user_name": names.user_name,
                        "app_title": names.ai_name}
            config = await _run(store.ensure, defaults)
        payload_out = adapter._brand_payload(config)
        payload_out["names_revision"] = names.revision
        return JSONResponse(payload_out)


async def _run(func, *args, **kwargs):
    import asyncio

    return await asyncio.to_thread(func, *args, **kwargs)
