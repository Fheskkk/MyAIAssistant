"""adapters/web/routers/middleware.py ——web 感官的认证 / 客户端标识 / SPA 兜底中间件路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

中间件是单点纪律：HTTP 认证、客户端自述头记录、SPA 404 重写都只在这里实现一次，各 router 不重复鉴权，CORS 仍由 WebAdapter
统一安装（最外层）。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

from loguru import logger

from fastapi import FastAPI

from src.adapters.web import (
    _CLIENT_PLATFORM_HEADER,
    _CLIENT_VERSION_HEADER,
    HEALTHZ_PATH,
    _is_api_like_path,
    _is_loopback,
    _sanitize_client_header,
)
from src.adapters.web.errors import error_response
from src.adapters.web.request_id import (
    REQUEST_ID_HEADER,
    bind_request_id,
    new_request_id,
    normalize_request_id,
    remember_request_id,
    request_id_from,
    reset_request_id,
)


def register_middleware(app: FastAPI, web: "WebAdapter") -> None:
    """注册认证 / 客户端标识 / 请求编号统一挂面（单点，全部 HTTP 路由共用）。"""
    @app.middleware("http")
    async def _auth_guard(request, call_next):
        """认证统一挂面（一个注入点覆盖全部 API 路由、不逐路由
        改签名）：@app.middleware("http") 是 FastAPI 的单点形态——全部
        HTTP 路由（含未来新增）一个判定点，路由体与签名零改动；中间件
        只对 http scope 生效，WS 握手天然不经过（4401 deny-before-accept
        面由两条 /stream 端点内的 _check_ws_token 承接）。健康探针先于
        一切判定：仅回环放行、非回环一律 404（不宣告路径存在），且不要求
        token。静态面豁免先于认证判定——页面/资产/SPA 深链不带 token。"""
        if str(request.scope.get("path", "")) == HEALTHZ_PATH:
            client = getattr(request, "client", None)
            host = getattr(client, "host", "") if client is not None else ""
            if _is_loopback(host):
                return await call_next(request)
            return error_response("not_found")
        if web._static_exempts_auth(request):
            return await call_next(request)
        rejected = web._check_http_auth(request)
        if rejected is not None:
            return rejected
        return await call_next(request)

    @app.middleware("http")
    async def _client_identity(request, call_next):
        """客户端自述头记录面（X-Client-Version / X-Client-Platform）：
        只记录不裁决——不进认证判定、不改响应、不拒绝请求（向后兼容：
        老客户端不发这两个头，行为逐字节不变）。值入 loguru 上下文，
        该请求后续日志自动携带 client_version/client_platform；同一
        平台版本变化时记一条 info（去重，避免每请求刷屏）。"""
        version = _sanitize_client_header(
            request.headers.get(_CLIENT_VERSION_HEADER))
        platform = _sanitize_client_header(
            request.headers.get(_CLIENT_PLATFORM_HEADER))
        if version is None and platform is None:
            return await call_next(request)
        web._record_client_identity(platform, version)
        with logger.contextualize(client_version=version,
                                  client_platform=platform):
            return await call_next(request)

    @app.middleware("http")
    async def _request_id_guard(request, call_next):
        """请求编号统一挂面（最后声明 = 最外层用户中间件）：

        客户端传合法 ``X-Request-ID``（8–64 字符，``[A-Za-z0-9._-]``）就沿用，
        否则服务端生成 ``req_<32 位小写十六进制>``；编号写入 scope state（供
        异常 handler 与 SPA 重写读取）、contextvar（供 ``error_response`` 使用）
        与 loguru 上下文（该请求后续日志自动携带 ``request_id``），并在响应头
        回写。非法值不记录、不写任何日志——防止换行/控制字符/超长注入。

        编号只存在于本次请求的 scope/上下文，并发请求互不共享可变状态。
        """
        request_id = (
            normalize_request_id(request.headers.get(REQUEST_ID_HEADER))
            or new_request_id())
        remember_request_id(request, request_id)
        token = bind_request_id(request_id)
        try:
            with logger.contextualize(request_id=request_id):
                response = await call_next(request)
        finally:
            reset_request_id(token)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response


def register_spa_fallback(app: FastAPI, web: "WebAdapter") -> None:
    """注册SPA 404 重写中间件（最后安装 = 最外层，路由顺序契约不变）。"""
    # -------------------------------------------  静态托管 + SPA fallback
    # 路由顺序契约：不加 catch-all 路由（反代只做全量透传，不再维护资源
    # 前缀清单——见 scripts/web_proxy.py），SPA fallback 走 404
    # 重写中间件：API/WS 路由与 API 首段形态的 404 一律原样透传（逐字节
    # 等价现状），仅非 API 首段的 GET/HEAD 404 重写到静态面（文件 →
    # index.html）；未挂载 = 纯透传零行为差（静态托管出厂关闭）。
    @app.middleware("http")
    async def _static_spa_fallback(request, call_next):
        response = await call_next(request)
        if (response.status_code != 404
                or request.method not in ("GET", "HEAD")
                or (web._static_dir is None and web._brand_store is None)
                or _is_api_like_path(str(request.scope.get("path", "")))):
            return response
        trace_id = request_id_from(request)
        replacement = web._serve_static(
            str(request.scope.get("path", "")),
            request.headers.get("accept", ""),
            request_id=trace_id,
        )
        # SPA 重写替换了整个响应（含头），请求编号从 scope 重新补上。
        if trace_id:
            replacement.headers.setdefault(REQUEST_ID_HEADER, trace_id)
        async for _ in response.body_iterator:   # 丢弃原 404 体，防发送任务挂起
            pass
        return replacement
