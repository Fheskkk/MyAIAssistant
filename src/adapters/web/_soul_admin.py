"""Authenticated read-only soul routes; authentication/front-door stays in WebAdapter.

三条 GET（status、history、history_version）调用的 ``SoulOperations`` 方法是同步阻塞调用，
一律放进线程执行，不占用事件循环。
"""
from __future__ import annotations

import asyncio

from fastapi.responses import JSONResponse


def register(app, adapter):
    async def invoke(method, *args, **kwargs):
        try:
            service = getattr(adapter, 'soul_operations', None)
            if service is None:
                return JSONResponse({'error': 'soul_operations_unavailable'}, status_code=503)
            result = await asyncio.to_thread(getattr(service, method), *args, **kwargs)
            if result is None:
                return JSONResponse({'error': 'not_found'}, status_code=404)
            return JSONResponse(result)
        except ValueError as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.get('/soul/operations/{request_id}')
    async def status(request_id: str):
        return await invoke('status', request_id)

    @app.get('/soul/history')
    async def history(file: str | None = None, limit: str = '20', cursor: str | None = None):
        try:
            value = int(limit)
        except ValueError:
            return JSONResponse({'error': 'invalid_limit'}, status_code=400)
        return await invoke('history', file=file, limit=value, cursor=cursor)

    @app.get('/soul/history/{version}')
    async def version(version: str):
        return await invoke('history_version', version)
