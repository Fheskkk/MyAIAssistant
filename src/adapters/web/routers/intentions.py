"""adapters/web/routers/intentions.py ——待办 / 日程只读总览的接口注册面。

我是：一个只读 ``GET /intentions/overview`` 的协议转换——解析 ``limit``、把请求
转给注入的活投影实例（``IntentionView.overview_view``）、把结果包成稳定响应形状。
我不是：意图的写入口——**没有任何写接口**；创建/完成/取消只发生在 AI 的
``intention_*`` 工具调用里（事件契约与工具集零改动）。

读路径：复用 kernel/clock 共用的唯一活投影实例（装配根 main 注入），只做内存
遍历——不重建投影、不落盘、不每请求全量重放事件。投影缺席（测试替身或装配
失败）= 503 ``state_unreadable``；真实空数据 = 200 + 三个空分区。

本模块由 ``WebAdapter._register_routes()`` 末尾追加调用（路由快照测试守护顺序）。
"""

from __future__ import annotations

from loguru import logger

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from src.adapters.web import _LIMIT_DIGITS_RE
from src.adapters.web.errors import error_response
from src.common.timeutil import SHANGHAI

# 每区条数缺省 50、上限 200（与 IntentionView.overview_view 的钳制口径同源）
_LIMIT_DEFAULT = 50
_LIMIT_MAX = 200

# 响应里的时区标识（日界与 due_at 归一都用这一个口径）
_TIMEZONE = "Asia/Shanghai"


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册待办/日程只读总览（投影缺席 = 503，不隐藏端点）。"""

    @app.get("/intentions/overview")
    async def intentions_overview(limit: str | None = None) -> JSONResponse:
        """GET /intentions/overview?limit=N：待办与日程的只读总览（今天/接下来/已完成三区）。

        每区缺省 50 条、上限 200；不翻页，超出用 truncated 标记；只读，无写入口。
        """
        if limit is None:
            count = _LIMIT_DEFAULT
        elif _LIMIT_DIGITS_RE.fullmatch(limit):
            count = min(int(limit), _LIMIT_MAX)
            if count < 1:
                return error_response("invalid_limit", "limit 必须为 1 到 200 的整数")
        else:
            return error_response("invalid_limit", "limit 必须为 1 到 200 的整数")

        view = getattr(web, "_intention_view", None)
        if view is None:
            return error_response("state_unreadable")
        now = web._monitor_now()
        try:
            body = view.overview_view(now, count)
        except Exception as exc:  # noqa: BLE001 — 读面故障不拖垮服务（只读端点）
            logger.warning("意图总览读取失败：{!r}", exc)
            return error_response("state_unreadable")
        return JSONResponse({
            "generated_at": now.astimezone(SHANGHAI).isoformat(),
            "timezone": _TIMEZONE,
            "today": body["today"],
            "limit": count,
            "sections": body["sections"],
            "totals": body["totals"],
            "truncated": body["truncated"],
        })
