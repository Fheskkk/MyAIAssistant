"""adapters/web/routers/system.py ——web 感官的系统、记忆状态与治理面路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

记忆状态、能力声明、敏感治理、灵魂/身份/版本只读面；治理服务全部经 main 注入，缺席 = 503 声明式缺席。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from src.adapters.web import (
    HEALTHZ_PATH,
    _MIN_ANDROID_VERSION_ENV_VAR,
    _MIN_PC_VERSION_ENV_VAR,
    _load_min_client_version,
)


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册记忆状态、质量/敏感/品牌/访问管理与灵魂/身份/版本。"""
    # ------------------------------------- /recall/status 对话原文索引状态卡

    async def conversation_index_body() -> JSONResponse:
        """对话原文索引状态卡响应体（新旧路径共用，形状逐字节一致）。"""
        body: dict = {}
        # 对话原文库状态含 PG 计数查询：放工作线程，不占事件循环
        index = await asyncio.to_thread(web._conversation_index)
        if index is not None:
            body["conversation_index"] = index
        return JSONResponse(body)

    @app.get("/recall/status")
    async def recall_status() -> JSONResponse:
        """GET /recall/status（接口契约，A7 起的规范路径）：只读状态卡，只有
        conversation_index 一个键（对话原文索引状态）；数据源缺席或读取失败 =
        键缺席，body 为 {}。不读取任何记忆表——PG 里没有记忆表时照常 200。
        零写入零新事件类型。命名收口见 docs/design/observability.md。"""
        return await conversation_index_body()

    @app.get("/memory/status", deprecated=True)
    async def memory_status() -> JSONResponse:
        """GET /memory/status（**deprecated 兼容面**，A7 起）：与 /recall/status
        同一实现、同一响应形状；旧客户端/脚本保留一个发布周期，之后移除。"""
        return await conversation_index_body()

    from src.adapters.web import _soul_admin
    _soul_admin.register(app, web)
    from src.adapters.web import _quality_admin
    _quality_admin.register(app, web)
    from src.adapters.web import _sensitive_admin
    _sensitive_admin.register(app, web)
    from src.adapters.web import _brand_admin
    _brand_admin.register(app, web)
    from src.adapters.web import _knowledge_access_admin
    _knowledge_access_admin.register(app, web)

    # ------------------------------------- /soul 只读面

    @app.get("/soul")
    async def soul_view() -> JSONResponse:
        """GET /soul（接口契约）：灵魂层只读快照——三文件 MD 原文
        （soul/identity.md、values.md、relationship.md，查询期直读零缓存
        ——两次 GET 之间手改文件第二次即反映）+ 状态卡
        （rewrite_count/last_rewrite_ts 由 iter_events 扫 soul_rewritten
        派生——/continue 读旁路同款；零条 → 0/null，soul_cursor 不进本
        端点——派生不了的不伪造）。

        缺席形态（冻结）：文件缺席/读取 IO 错 → 该 files 条目整体缺席
        （不伪造空串/占位条目；IO 错留日志，单文件故障不拖垮端点）；全缺席 →
        files 空列表。wire path = 部署布局冻结字面（data/soul/...）。零写入面：
        本端点 GET 单方法，灵魂页纯只读。"""
        service = getattr(web, 'soul_operations', None)
        if service is None:
            return JSONResponse({'error': 'soul_operations_unavailable'}, status_code=503)
        try:
            return JSONResponse({**service.view(), 'status': web._soul_status()})
        except Exception:
            return JSONResponse({'error': 'state_unreadable'}, status_code=503)

    # ------------------------------------- /identity 服务端持久身份

    @app.get("/identity")
    async def identity() -> JSONResponse:
        """GET /identity：返回服务端持久随机 ``server_id``（无凭证/无地址）。

        数据根 ``server_identity.json`` 首次生成、重启复用；文件写入原子，
        并发首启经文件锁串行化。数据根缺席（测试替身无 root）→ 503 声明式
        缺席；读取/写盘失败同 503，不回显任何内部路径或凭证。
        """
        root = web._events_root()
        if root is None:
            return JSONResponse({"error": "identity_unavailable"}, status_code=503)
        from src.storage.server_identity import get_or_create_server_id

        try:
            server_id = await asyncio.to_thread(get_or_create_server_id, root)
        except OSError as exc:
            logger.warning("/identity 读取/生成失败：{!r}", exc)
            return JSONResponse({"error": "identity_unavailable"}, status_code=503)
        return JSONResponse({"server_id": server_id})

    @app.get("/version")
    async def version() -> JSONResponse:
        """GET /version：服务端版本 + 客户端最低版本门槛（增量键，向后兼容）。

        min_pc_version / min_android_version：空串 = 不限制。门槛只声明不强制
        （本端点不因客户端版本低而拒绝任何请求），由客户端比较后自行提示升级；
        缺省取自 src/version.py 常量，本机差异经 ASSISTANT_MIN_PC_VERSION /
        ASSISTANT_MIN_ANDROID_VERSION 覆盖。请求头 X-Client-Version /
        X-Client-Platform 只记录（进入该请求的日志上下文），不影响本响应。"""
        from src.version import (
            MIN_ANDROID_VERSION,
            MIN_PC_VERSION,
            SERVER_VERSION,
        )

        return JSONResponse(
            {
                "version": SERVER_VERSION,
                "min_pc_version": _load_min_client_version(
                    _MIN_PC_VERSION_ENV_VAR, MIN_PC_VERSION),
                "min_android_version": _load_min_client_version(
                    _MIN_ANDROID_VERSION_ENV_VAR, MIN_ANDROID_VERSION),
            }
        )

    @app.get(HEALTHZ_PATH)
    async def healthz() -> JSONResponse:
        """GET /healthz：进程存活探针（容器/落地探针专用）。

        刻意保持轻量——只看 HTTP 服务能否应答，不查 PostgreSQL、不调模型、
        不读配置，避免把存储抖动或模型渠道故障误判成「进程已死」。不要求
        token（token 是远程访问控制，探针只在本机/容器内部发起），但仅回环
        客户端可达：非回环请求由认证中间件统一回 404（不宣告该路径存在）。
        响应体只有 status 一个键，不携带版本或依赖细节。"""
        return JSONResponse({"status": "ok"})
