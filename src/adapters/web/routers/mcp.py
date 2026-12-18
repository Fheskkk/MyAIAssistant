"""adapters/web/routers/mcp.py ——web 感官的MCP 管理路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

MCP 桥以鸭子面注入（main 装配），适配器不自装、不探测进程活动桥；桥缺席 = 503 声明式缺席。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册MCP 服务管理端点族。"""
    # ------------------------------------------------- /mcp 服务管理

    @app.get("/mcp/servers")
    async def mcp_servers() -> JSONResponse:
        """GET /mcp/servers（端点族）：合并视图台账——配置声明
        （local > tracked，source 标注）⊕ 运行台账（state/tool_count/error）
        ⊕ 各 server 工具清单（mcp__ 前缀名 + 截断后描述）。桥缺席 = 503
        （端点缺席面，前端 placeholder-hint 承接，不伪造数据）。"""
        bridge = web._mcp
        if bridge is None:
            return JSONResponse(
                {"error": "MCP 桥未装配（/mcp 端点族缺席）"}, status_code=503
            )
        return JSONResponse({"servers": bridge.view_servers()})

    @app.post("/mcp/servers")
    async def mcp_add_server(payload: dict) -> JSONResponse:
        """POST /mcp/servers（端点族）：添加 server——schema 校验
        （缺必填 400 指名 / name 非法 400 / 覆盖层重名 409）经桥校验落
        mcp.local.yaml 覆盖层（tracked 永不改写）；成功后尾随 reload。"""
        bridge = web._mcp
        if bridge is None:
            return JSONResponse(
                {"error": "MCP 桥未装配（/mcp 端点族缺席）"}, status_code=503
            )
        status, body = bridge.add_server(dict(payload or {}))
        if status < 400:
            await web._mcp_tail_reload(bridge)
        return JSONResponse(body, status_code=status)

    @app.put("/mcp/servers/{name}")
    async def mcp_update_server(name: str, payload: dict | None = None) -> JSONResponse:
        """PUT /mcp/servers/{name}（端点族）：改配/启停——写覆盖层
        （tracked 声明以 local 同名条目覆盖表达）；成功后尾随 reload。"""
        bridge = web._mcp
        if bridge is None:
            return JSONResponse(
                {"error": "MCP 桥未装配（/mcp 端点族缺席）"}, status_code=503
            )
        status, body = bridge.update_server(name, dict(payload or {}))
        if status < 400:
            await web._mcp_tail_reload(bridge)
        return JSONResponse(body, status_code=status)

    @app.delete("/mcp/servers/{name}")
    async def mcp_delete_server(name: str) -> JSONResponse:
        """DELETE /mcp/servers/{name}（端点族）：删除——覆盖层条目
        摘除；tracked 声明以影删条目（deleted: true）表达（写面不碰 tracked）；
        成功后尾随 reload。"""
        bridge = web._mcp
        if bridge is None:
            return JSONResponse(
                {"error": "MCP 桥未装配（/mcp 端点族缺席）"}, status_code=503
            )
        status, body = bridge.delete_server(name)
        if status < 400:
            await web._mcp_tail_reload(bridge)
        return JSONResponse(body, status_code=status)

    @app.post("/mcp/reload")
    async def mcp_reload() -> JSONResponse:
        """POST /mcp/reload（端点族）：热重扫——重读 tracked+覆盖层
        合并配置后 discover（幂等：同名替换、enabled=false 摘除、零重启，
        对话轮下一轮即见）。失败 500 带说明（不炸进程——启动绿哲学同款）。"""
        bridge = web._mcp
        if bridge is None:
            return JSONResponse(
                {"error": "MCP 桥未装配（/mcp 端点族缺席）"}, status_code=503
            )
        try:
            specs = await bridge.reload()
        except Exception as exc:  # noqa: BLE001 — 重扫失败带说明（不炸 5xx 之外面）
            return JSONResponse(
                {"ok": False, "error": f"MCP 重扫失败：{exc}"}, status_code=500
            )
        return JSONResponse({"ok": True, "tool_count": len(specs)})
