"""Authenticated read-only soul routes; authentication/front-door stays in WebAdapter.

三条 GET（status、history、history_version）调用的 ``SoulOperations`` 方法是同步阻塞调用，
一律放进线程执行，不占用事件循环。
"""
from __future__ import annotations

import asyncio

from fastapi.responses import JSONResponse

from src.adapters.web.errors import error_response, resolve_code


def register(app, adapter):
    async def invoke(method, *args, **kwargs):
        try:
            service = getattr(adapter, 'soul_operations', None)
            if service is None:
                return error_response('soul_operations_unavailable')
            result = await asyncio.to_thread(getattr(service, method), *args, **kwargs)
            if result is None:
                return error_response('not_found')
            return JSONResponse(result)
        except ValueError as exc:
            code, detail = resolve_code(str(exc), fallback='invalid_parameter')
            return error_response(code, detail, status=400)
        except Exception:
            return error_response('state_unreadable')

    @app.get('/soul/operations/{request_id}')
    async def status(request_id: str):
        return await invoke('status', request_id)

    @app.get('/soul/history')
    async def history(file: str | None = None, limit: str = '20', cursor: str | None = None):
        try:
            value = int(limit)
        except ValueError:
            return error_response('invalid_limit')
        return await invoke('history', file=file, limit=value, cursor=cursor)

    @app.get('/soul/history/{version}')
    async def version(version: str):
        return await invoke('history_version', version)
