"""adapters/web/routers/monitor.py ——web 感官的监测路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

只读监测端点；聚合逻辑在 adapters/web/monitor.py，本模块只做参数解析与线程池调度。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from loguru import logger

from src.adapters.web import (
    _LIMIT_DIGITS_RE,
    _SPEECH_MONITOR_LIMIT_DEFAULT,
    _SPEECH_MONITOR_LIMIT_MAX,
    _TASK_MONITOR_LIMIT_DEFAULT,
    _TASK_MONITOR_LIMIT_MAX,
    _monitor,
)
from src.adapters.web.errors import error_response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册只读监测端点（聚合实现在 monitor.py）。"""
    # ------------------------------------- /monitor 后台监测只读面

    @app.get("/monitor/storage")
    async def monitor_storage() -> JSONResponse:
        """GET /monitor/storage：PostgreSQL/pgvector、投影与本地资产目录状态。"""
        return await web._monitor_response(_monitor.storage_health)

    @app.get("/monitor/eventstream")
    async def monitor_eventstream(days: str | None = None) -> JSONResponse:
        """GET /monitor/eventstream：PG 事件流统计——事件总量/体积/类型分布，
        以及最近 days 个有事件的统计日的按天分布（缺省 30、上限 366、非数字 400）。"""
        if days is None:
            n = _monitor.EVENTSTREAM_DAYS_DEFAULT
        elif _LIMIT_DIGITS_RE.fullmatch(days):
            n = min(int(days), _monitor.EVENTSTREAM_DAYS_MAX)
        else:
            return error_response("invalid_parameter", "days 必须为非负整数")
        return await web._monitor_response(_monitor.eventstream, n)

    @app.get("/monitor/projections")
    async def monitor_projections() -> JSONResponse:
        """GET /monitor/projections：soul 事件位点与落后水位、
        会话快照物化态、意图视图计数与水位、节流最近放行。"""
        return await web._monitor_response(_monitor.projections, web._events_root())

    @app.get("/monitor/refine")
    async def monitor_refine() -> JSONResponse:
        """GET /monitor/refine：灵魂演化/压缩/定时任务健康度（事件流落账导出）。"""
        return await web._monitor_response(
            _monitor.refine, web._events_root(), web._monitor_now())

    @app.get("/monitor/refine/status")
    async def monitor_refine_status() -> JSONResponse:
        """GET /monitor/refine/status：灵魂演化管道运行状态（轻量状态镜像，
        客户端同步 UI 用；不扫描事件流）。"""
        return await web._monitor_response(
            _monitor.refine_runtime, web._events_root())

    @app.get("/monitor/tasks")
    async def monitor_tasks(limit: str | None = None) -> JSONResponse:
        """GET /monitor/tasks?limit=N：最近定时任务运行（task_decision 派生，
        最近优先；缺省 50、上限 200、非数字 400）。只回触发/状态/预算/model/
        result_ref，不回 prompt/instruction/context/summary。"""
        if limit is None:
            n = _TASK_MONITOR_LIMIT_DEFAULT
        elif _LIMIT_DIGITS_RE.fullmatch(limit):
            n = min(int(limit), _TASK_MONITOR_LIMIT_MAX)
        else:
            return error_response("invalid_parameter", "limit 必须为非负整数")
        return await web._monitor_response(_monitor.tasks, web._events_root(), n)

    @app.get("/monitor/llm")
    async def monitor_llm(window: str = "24h") -> JSONResponse:
        """GET /monitor/llm：llm_calls.jsonl 遥测窗口聚合
        （window ∈ 24h|7d，其余 400）。附带当前价目快照估算花费（人民币/美元分开）。"""
        if window not in _monitor.LLM_WINDOWS:
            return error_response("invalid_parameter", "window 仅支持 24h / 7d")
        price_book = None
        pa = getattr(web, "_provider_admin", None)
        if pa is not None:
            snapshot = getattr(pa, "pricing_snapshot", None)
            if callable(snapshot):
                try:
                    price_book = snapshot()
                except Exception as exc:  # noqa: BLE001 — 价目缺席不拖垮监测
                    logger.warning("/monitor/llm 价目快照失败（按无价目处理）：{!r}", exc)
                    price_book = None
        holidays: frozenset = frozenset()
        try:
            from src.common import holidays as holidays_unit

            holidays = holidays_unit.load_holiday_tables(web._events_root())[0]
        except Exception:  # noqa: BLE001 — 节假日缺席降级为只按周末/时段
            holidays = frozenset()
        return await web._monitor_response(
            _monitor.llm, web._monitor_log_root(), window, web._monitor_now(),
            price_book, holidays)

    @app.get("/monitor/proactive")
    async def monitor_proactive() -> JSONResponse:
        """GET /monitor/proactive：主动性判定复盘（落账）。"""
        return await web._monitor_response(
            _monitor.proactive, web._events_root(), web._monitor_now(),
            web._proactive_status())

    @app.get("/monitor/speech")
    async def monitor_speech(limit: str | None = None) -> JSONResponse:
        """GET /monitor/speech?limit=N：speech_calls.jsonl
        最近 N 行（缺省 200、上限 5000、非数字 400）聚合——首响 p50/p90、降级率、
        按 mode/provider 计数；只回聚合数字，零正文零密钥；只读。"""
        if limit is None:
            n = _SPEECH_MONITOR_LIMIT_DEFAULT
        elif _LIMIT_DIGITS_RE.fullmatch(limit):
            n = min(int(limit), _SPEECH_MONITOR_LIMIT_MAX)
        else:
            return error_response("invalid_parameter", "limit 必须为非负整数")
        return await web._monitor_response(_monitor.speech, web._monitor_log_root(), n)
