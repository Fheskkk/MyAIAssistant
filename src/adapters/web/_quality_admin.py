"""Authenticated capability, vector-space and rerank management routes.

Authentication/front-door stays in WebAdapter (`/memory`, `/config` 首段已在前门
清单内）。数据源由装配根注入为属性（缺席 = 503 声明式降级，零臆造）：能力声明/
显式自检、向量空间生命周期与构建作业、精排开关。本模块不持状态、不 import
knowledge/llm——只做请求校验 + 结果信封。

客户端面说明：本组端点是内部管理/诊断面（`GET /config/capabilities` 等），
桌面端与安卓端当前均不调用；设置页的向量空间与精排管理走 `/config/*` 顶层
端点。保留供运维排查与内部工具使用，不是客户端功能承诺。

A7 命名收口（docs/design/observability.md）：知识向量空间端点的规范路径是
`/knowledge/embeddings/*`；`/memory/embedding/*` 保留为 deprecated 兼容面
（同一实现、同一响应形状），至少一个发布周期。

向量空间构建的暂停语义（docs/design/knowledge-libraries-architecture.md §1.5）：
构建失败于渠道级原因（超时/鉴权/限流/5xx）后空间进入「已暂停」，构建与重试
都被拒绝（400 `embedding_paused`），只有本组的 `.../spaces/{space_id}/probe`
（手动检测）成功才解除。检测失败返回 200 + `ok=false` + 原因，不是服务端故障。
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
    # A7 命名收口：/knowledge/embeddings/* 是规范路径；/memory/embedding/* 保留为
    # deprecated 兼容面（同一实现、同一响应形状、同一错误码），至少一个发布周期。
    # 映射与弃用窗口见 docs/design/observability.md。
    def spaces_body() -> JSONResponse:
        runner = source('embedding_spaces_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner())
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    async def build_body(request: Request) -> JSONResponse:
        runner = source('embedding_build_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner(await payload(request)))
        except ValueError as exc:
            return JSONResponse({'error': str(exc) or 'invalid_request'}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'build_failed'}, status_code=503)

    def job_body(job_id: str) -> JSONResponse:
        runner = source('embedding_job_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner(job_id))
        except KeyError:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    def switch_body(space_id: str) -> JSONResponse:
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

    def retry_body(job_id: str) -> JSONResponse:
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

    def probe_body(space_id: str) -> JSONResponse:
        """手动检测：成功解除暂停/失败保持暂停。

        检测失败是**结果**（200 + ``ok=false`` + 原因码），不是服务端故障；
        只有数据源缺席（503）、空间不存在（404）与参数非法（400）走错误码。
        """
        runner = source('embedding_probe_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(runner(space_id))
        except KeyError:
            return JSONResponse({'error': 'not_found'}, status_code=404)
        except ValueError as exc:
            return JSONResponse({'error': str(exc) or 'invalid_space'}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'probe_failed'}, status_code=503)

    @app.get('/knowledge/embeddings/spaces')
    async def knowledge_embedding_spaces():
        """GET /knowledge/embeddings/spaces：向量空间清单（规范路径，A7 起）。"""
        return spaces_body()

    @app.post('/knowledge/embeddings/spaces')
    async def knowledge_embedding_build(request: Request):
        """POST /knowledge/embeddings/spaces：登记/启动向量空间构建作业。"""
        return await build_body(request)

    @app.get('/knowledge/embeddings/jobs/{job_id}')
    async def knowledge_embedding_job(job_id: str):
        """GET /knowledge/embeddings/jobs/{job_id}：构建作业状态。"""
        return job_body(job_id)

    @app.post('/knowledge/embeddings/spaces/{space_id}/switch')
    async def knowledge_embedding_switch(space_id: str):
        """POST /knowledge/embeddings/spaces/{space_id}/switch：切换活动空间。"""
        return switch_body(space_id)

    @app.post('/knowledge/embeddings/jobs/{job_id}/retry')
    async def knowledge_embedding_retry(job_id: str):
        """POST /knowledge/embeddings/jobs/{job_id}/retry：重试失败的构建作业。"""
        return retry_body(job_id)

    @app.post('/knowledge/embeddings/spaces/{space_id}/probe')
    async def knowledge_embedding_probe(space_id: str):
        """POST /knowledge/embeddings/spaces/{space_id}/probe：手动检测模型可用性。

        成功 = 解除该空间的「已暂停」；失败 = 保持暂停并更新原因（超时/鉴权/限流等）。
        """
        return probe_body(space_id)

    @app.get('/memory/embedding/spaces', deprecated=True)
    async def embedding_spaces():
        """GET /memory/embedding/spaces（**deprecated**，A7 起改用
        /knowledge/embeddings/spaces；同一实现）。"""
        return spaces_body()

    @app.post('/memory/embedding/spaces', deprecated=True)
    async def embedding_build(request: Request):
        """POST /memory/embedding/spaces（**deprecated**，同上）。"""
        return await build_body(request)

    @app.get('/memory/embedding/jobs/{job_id}', deprecated=True)
    async def embedding_job(job_id: str):
        """GET /memory/embedding/jobs/{job_id}（**deprecated**，同上）。"""
        return job_body(job_id)

    @app.post('/memory/embedding/spaces/{space_id}/switch', deprecated=True)
    async def embedding_switch(space_id: str):
        """POST /memory/embedding/spaces/{space_id}/switch（**deprecated**，同上）。"""
        return switch_body(space_id)

    @app.post('/memory/embedding/jobs/{job_id}/retry', deprecated=True)
    async def embedding_retry(job_id: str):
        """POST /memory/embedding/jobs/{job_id}/retry（**deprecated**，同上）。"""
        return retry_body(job_id)

    @app.post('/memory/embedding/spaces/{space_id}/probe', deprecated=True)
    async def embedding_probe(space_id: str):
        """POST /memory/embedding/spaces/{space_id}/probe（**deprecated**，同上）。"""
        return probe_body(space_id)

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
