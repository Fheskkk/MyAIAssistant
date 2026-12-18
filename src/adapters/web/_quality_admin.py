"""Authenticated capability, vector-space and rerank management routes.

Authentication/front-door stays in WebAdapter (`/memory`, `/config` 首段已在前门
清单内）。数据源由装配根注入为属性（缺席 = 503 声明式降级，零臆造）：能力声明/
显式自检、向量空间生命周期与构建作业、精排开关。本模块不持状态、不 import
knowledge/llm——只做请求校验 + 结果信封。

客户端面说明：本组端点是内部管理/诊断面（`GET /config/capabilities` 等），
桌面端与安卓端当前均不调用；设置页的向量空间与精排管理走 `/config/*` 顶层
端点。保留供运维排查与内部工具使用，不是客户端功能承诺。
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse


def register(app, adapter):
    def source(name):
        return getattr(adapter, name, None)

    async def payload(request: Request) -> dict:
        try:
            value = await request.json()
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}

    def unavailable(key: str):
        return JSONResponse({'error': key}, status_code=503)

    # ------------------------------------------------------ 能力声明 / 显式自检
    @app.get('/config/capabilities')
    async def capability_status():
        runner = source('capability_status_source')
        if runner is None:
            return unavailable('capabilities_unavailable')
        try:
            return JSONResponse(runner())
        except Exception:
            return JSONResponse({'error': 'capabilities_unavailable'}, status_code=503)

    @app.post('/config/capabilities/probe')
    async def capability_probe(request: Request):
        runner = source('capability_probe_source')
        if runner is None:
            return unavailable('capability_probe_unavailable')
        body = await payload(request)
        role = str(body.get('role') or 'chat')
        if role not in ('chat', 'embedding', 'vision'):
            return JSONResponse({'error': 'invalid_role'}, status_code=400)
        try:
            return JSONResponse(runner(role))
        except Exception:
            return JSONResponse({'error': 'probe_failed'}, status_code=503)

    # ------------------------------------------- 向量空间生命周期 / 构建作业
    @app.get('/memory/embedding/spaces')
    async def embedding_spaces():
        runner = source('embedding_spaces_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner())
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.post('/memory/embedding/spaces')
    async def embedding_build(request: Request):
        runner = source('embedding_build_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner(await payload(request)))
        except ValueError as exc:
            return JSONResponse({'error': str(exc) or 'invalid_request'}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'build_failed'}, status_code=503)

    @app.get('/memory/embedding/jobs/{job_id}')
    async def embedding_job(job_id: str):
        runner = source('embedding_job_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner(job_id))
        except KeyError:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.post('/memory/embedding/spaces/{space_id}/switch')
    async def embedding_switch(space_id: str):
        runner = source('embedding_switch_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner(space_id))
        except KeyError:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        except ValueError as exc:
            return JSONResponse({'error': str(exc) or 'space_not_ready'}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'switch_failed'}, status_code=503)

    @app.post('/memory/embedding/jobs/{job_id}/retry')
    async def embedding_retry(job_id: str):
        runner = source('embedding_retry_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner(job_id))
        except KeyError:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        except ValueError as exc:
            return JSONResponse({'error': str(exc) or 'not_retryable'}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'retry_failed'}, status_code=503)

    # ------------------------------------------- 精排独立开关（不触发重嵌）
    @app.get('/config/rerank')
    async def rerank_status():
        runner = source('rerank_status_source')
        if runner is None:
            return unavailable('rerank_unavailable')
        try:
            return JSONResponse(runner())
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    @app.put('/config/rerank')
    async def rerank_update(request: Request):
        runner = source('rerank_update_source')
        if runner is None:
            return unavailable('rerank_unavailable')
        try:
            return JSONResponse(runner(await payload(request)))
        except ValueError as exc:
            return JSONResponse({'error': str(exc) or 'invalid_rerank'}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)
