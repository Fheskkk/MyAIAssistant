"""Authenticated capability, vector-space and rerank management routes.

Authentication/front-door stays in WebAdapter (`/memory`, `/config` 首段已在前门
清单内）。数据源由装配根注入为属性（缺席 = 503 声明式降级，零臆造）：能力声明/
显式自检、向量空间状态与作业、精排开关。本模块不持状态、不 import
knowledge/llm——只做请求校验 + 结果信封。

客户端面说明：`/knowledge/embeddings/*` 是桌面端设置页「向量模型」状态卡调用的规范
路径（清单 / 作业进度 / 重试 / 检测）；`/config/capabilities` 等内部管理/诊断面
保留给运维排查与内部工具使用，不是客户端功能承诺。

向量模型配置托管（embedding 模型只在 models.yaml 维护、改绑 = 改文件 + 重启）后，
手动「构建 / 切换默认空间 / 归档」端点已下线：换模型由启动对账
（storage/pg_embedding_spaces.EmbeddingSpaceService.reconcile_configured）清空旧向量
并登记切换作业全量重嵌，客户端只看进度、重试失败、检测解除暂停。

A7 命名收口（.agent/docs/notes/design/observability.md）：知识向量空间端点的规范路径是
`/knowledge/embeddings/*`（唯一的向量空间管理路径）。

暂停语义（.agent/docs/notes/design/knowledge-libraries-architecture.md §1.5）：
重建/补嵌失败于渠道级原因（超时/鉴权/限流/5xx）后空间进入「已暂停」，重试
被拒绝（400 `embedding_paused`），只有本组的 `.../spaces/{space_id}/probe`
（手动检测）成功才解除。检测失败返回 200 + `ok=false` + 原因，不是服务端故障。
"""
from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import JSONResponse

from src.adapters.web.errors import error_response, resolve_code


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
        return error_response(key)

    # ------------------------------------------------------ 能力声明 / 显式自检
    @app.get('/config/capabilities')
    async def capability_status():
        runner = source('capability_status_source')
        if runner is None:
            return unavailable('capabilities_unavailable')
        try:
            return JSONResponse(runner())
        except Exception:
            return error_response('capabilities_unavailable')

    @app.post('/config/capabilities/probe')
    async def capability_probe(request: Request):
        runner = source('capability_probe_source')
        if runner is None:
            return unavailable('capability_probe_unavailable')
        body = await payload(request)
        role = str(body.get('role') or 'chat')
        if role not in ('chat', 'embedding', 'vision'):
            return error_response('invalid_role')
        try:
            return JSONResponse(runner(role))
        except Exception:
            return error_response('probe_failed')

    # ------------------------------------------- 向量空间状态 / 作业（配置托管后
    # 只剩读面与恢复面；构建/切换/归档由启动对账驱动，见模块 docstring）。
    # A7 命名收口：/knowledge/embeddings/* 是知识向量空间管理的唯一路径。
    # 设计说明见 .agent/docs/notes/design/observability.md。
    async def spaces_body() -> JSONResponse:
        runner = source('embedding_spaces_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(await asyncio.to_thread(runner))
        except Exception:
            return error_response('state_unreadable')

    async def job_body(job_id: str) -> JSONResponse:
        runner = source('embedding_job_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(await asyncio.to_thread(runner, job_id))
        except KeyError:
            return error_response('not_found')
        except Exception:
            return error_response('state_unreadable')

    async def retry_body(job_id: str) -> JSONResponse:
        runner = source('embedding_retry_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(await asyncio.to_thread(runner, job_id))
        except KeyError:
            return error_response('not_found')
        except ValueError as exc:
            code, detail = resolve_code(str(exc), fallback='not_retryable')
            status = 409 if code == 'job_running' else 400
            return error_response(code, detail, status=status)
        except Exception:
            return error_response('retry_failed')

    async def probe_body(space_id: str) -> JSONResponse:
        """手动检测：成功解除暂停/失败保持暂停。

        检测失败是**结果**（200 + ``ok=false`` + 原因码），不是服务端故障；
        只有数据源缺席（503）、空间不存在（404）与参数非法（400）走错误码。
        """
        runner = source('embedding_probe_source')
        if runner is None:
            return unavailable('embedding_spaces_unavailable')
        try:
            return JSONResponse(await asyncio.to_thread(runner, space_id))
        except KeyError:
            return error_response('not_found')
        except ValueError as exc:
            code, detail = resolve_code(str(exc), fallback='invalid_space')
            return error_response(code, detail, status=400)
        except Exception:
            return error_response('probe_failed')

    @app.get('/knowledge/embeddings/spaces')
    async def knowledge_embedding_spaces():
        """GET /knowledge/embeddings/spaces：向量空间状态（当前默认空间 = 配置的 embedding
        模型；旧模型空间只以归档、0 向量留档）。构建/切换/归档端点已下线——换模型走
        「改 models.yaml roles.embedding + 重启」，启动对账自动清空重建。"""
        return await spaces_body()

    @app.get('/knowledge/embeddings/jobs/{job_id}')
    async def knowledge_embedding_job(job_id: str):
        """GET /knowledge/embeddings/jobs/{job_id}：重建（切换）作业状态。"""
        return await job_body(job_id)

    @app.post('/knowledge/embeddings/jobs/{job_id}/retry')
    async def knowledge_embedding_retry(job_id: str):
        """POST /knowledge/embeddings/jobs/{job_id}/retry：重试失败的重建作业。"""
        return await retry_body(job_id)

    @app.post('/knowledge/embeddings/spaces/{space_id}/probe')
    async def knowledge_embedding_probe(space_id: str):
        """POST /knowledge/embeddings/spaces/{space_id}/probe：手动检测模型可用性。

        成功 = 解除该空间的「已暂停」；失败 = 保持暂停并更新原因（超时/鉴权/限流等）。
        """
        return await probe_body(space_id)
    # ------------------------------------------- 精排独立开关（不触发重嵌）
    @app.get('/config/rerank')
    async def rerank_status():
        runner = source('rerank_status_source')
        if runner is None:
            return unavailable('rerank_unavailable')
        try:
            return JSONResponse(await asyncio.to_thread(runner))
        except Exception:
            return error_response('state_unreadable')

    @app.put('/config/rerank')
    async def rerank_update(request: Request):
        runner = source('rerank_update_source')
        if runner is None:
            return unavailable('rerank_unavailable')
        try:
            return JSONResponse(await asyncio.to_thread(runner, await payload(request)))
        except ValueError as exc:
            code, detail = resolve_code(str(exc), fallback='invalid_rerank')
            return error_response(code, detail, status=400)
        except Exception:
            return error_response('state_unreadable')
