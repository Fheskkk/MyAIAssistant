"""Authenticated sensitive-governance routes.

Authentication/front-door stays in WebAdapter (`/memory` 首段已在前门清单内）。
数据源由装配根注入（缺席 = 503 声明式降级）。本模块只做请求校验与结果信封：
来源定位预览、停止使用请求（屏障先行，只登记与定位，不执行任何破坏性动作）、
状态/重试/撤销、受管理资产盘点。控制面方法是同步阻塞调用（PG、账本文件、flock），
一律放进线程执行，不占用事件循环。
物理擦除/硬删除未启用 → 明确 409，不以免禁用按钮冒充已交付。

客户端面说明：`/memory/sensitive/*` 是内部治理/运维控制面，桌面端与安卓端
当前均不调用（设置页无对应入口）。保留为内部使用——写面需要治理服务装配，
未装配时 503 声明式缺席；不是客户端功能承诺。

A7 标记（docs/design/observability.md §4）：本组端点保留为**内部诊断/运维面**，
不新增用户入口、不发明新的删除/擦除行为；产品决定是否给用户入口之前，路径与
错误码保持不变。物理擦除未启用 → `/memory/sensitive/erase` 始终 409。
"""
from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import JSONResponse

# 控制面抛出的 ValueError 短码 → 默认 HTTP 状态；不在表内的 ValueError 视为内部故障，
# 不把异常文本回给调用方。
_REJECTIONS = {
    'confirm_required': 400,
    'invalid_request_id': 400,
    'invalid_scope': 400,
    'invalid_source_version': 400,
    'hard_delete_unavailable': 409,
    'request_id_reused': 409,
    'request_revoked': 409,
}


def _reject(exc: ValueError, *, status: int | None = None) -> JSONResponse:
    code = str(exc)
    if code not in _REJECTIONS:
        return JSONResponse({'error': 'state_unreadable'}, status_code=503)
    return JSONResponse({'error': code}, status_code=status or _REJECTIONS[code])


def register(app, adapter):
    def service():
        return getattr(adapter, 'sensitive_governance', None)

    async def payload(request: Request) -> dict:
        try:
            value = await request.json()
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}

    @app.post('/memory/sensitive/preview')
    async def preview(request: Request):
        runner = service()
        if runner is None:
            return JSONResponse({'error': 'sensitive_unavailable'}, status_code=503)
        body = await payload(request)
        try:
            return JSONResponse(await asyncio.to_thread(runner.preview, body.get('scope') or body))
        except ValueError as exc:
            return _reject(exc)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.post('/memory/sensitive/requests')
    async def submit(request: Request):
        runner = service()
        if runner is None:
            return JSONResponse({'error': 'sensitive_unavailable'}, status_code=503)
        body = await payload(request)
        try:
            return JSONResponse(await asyncio.to_thread(runner.submit, body))
        except ValueError as exc:
            return _reject(exc)
        except BlockingIOError:
            return JSONResponse({'error': 'barrier_busy'}, status_code=503)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.get('/memory/sensitive/requests/{request_id}')
    async def status(request_id: str):
        runner = service()
        if runner is None:
            return JSONResponse({'error': 'sensitive_unavailable'}, status_code=503)
        try:
            result = await asyncio.to_thread(runner.status, request_id)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)
        if result is None:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        return JSONResponse(result)

    @app.post('/memory/sensitive/requests/{request_id}/retry')
    async def retry(request_id: str):
        runner = service()
        if runner is None:
            return JSONResponse({'error': 'sensitive_unavailable'}, status_code=503)
        try:
            return JSONResponse(await asyncio.to_thread(runner.retry, request_id))
        except KeyError:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        except ValueError as exc:
            return _reject(exc, status=409)  # 账本里记录的范围无法重新定位 = 与请求现状冲突
        except BlockingIOError:
            return JSONResponse({'error': 'barrier_busy'}, status_code=503)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.post('/memory/sensitive/requests/{request_id}/undo')
    async def undo(request_id: str):
        runner = service()
        if runner is None:
            return JSONResponse({'error': 'sensitive_unavailable'}, status_code=503)
        try:
            return JSONResponse(await asyncio.to_thread(runner.undo, request_id))
        except KeyError:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        except ValueError as exc:
            return _reject(exc)
        except BlockingIOError:
            return JSONResponse({'error': 'barrier_busy'}, status_code=503)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.get('/memory/sensitive/assets')
    async def assets():
        runner = getattr(adapter, 'sensitive_assets_source', None)
        if runner is None:
            return JSONResponse({'error': 'sensitive_unavailable'}, status_code=503)
        try:
            return JSONResponse({'items': await asyncio.to_thread(runner)})
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.post('/memory/sensitive/erase')
    async def erase(request: Request):
        # 受控物理擦除未启用：如实拒绝，绝不伪造彻底删除完成
        return JSONResponse({'error': 'hard_delete_unavailable'}, status_code=409)
