"""adapters/web/routers/history.py ——web 感官的全局时间线历史路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

GET /history 是唯一历史主路径：一个服务端只有一条全局时间线，按 (ts, event_id)
降序做 keyset 分页（存储层 SQL 查询命中 019 索引），消息视图不含 session_id。
旧会话作用域接口（GET /history/{sid}、GET /sessions、DELETE /sessions/{sid}）与
旧游标参数（before_ts/before_id/session_id）已随单时间线下线。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.adapters.web import (
    _GLOBAL_LIMIT_DEFAULT,
    _GLOBAL_LIMIT_MAX,
    _LIMIT_DIGITS_RE,
    _history_cursor,
    _parse_history_cursor,
)
from src.adapters.web.errors import error_response


# 消息查找（UI2）：limit 缺省 20、上限 50 钳制；q 上限 200 字符（显式 400，不截断猜测）。
_SEARCH_LIMIT_DEFAULT = 20
_SEARCH_LIMIT_MAX = 50
_SEARCH_QUERY_MAX = 200
# 每条结果带前后各 2 条上下文（同一全局时间线内的相邻 message）。
_SEARCH_CONTEXT = 2
# 摘要窗口：命中处前 40 / 后 120 字符，越界加省略号。
_EXCERPT_BEFORE = 40
_EXCERPT_AFTER = 120


def _search_excerpt(content: str, needle: str) -> str:
    """命中摘要：围绕首个命中位置的窗口切片（大小写不敏感，索引按 lower 对齐）。"""
    index = content.lower().find(needle)
    if index < 0:
        return content[:_EXCERPT_BEFORE + _EXCERPT_AFTER]
    start = max(0, index - _EXCERPT_BEFORE)
    end = min(len(content), index + len(needle) + _EXCERPT_AFTER)
    head = "…" if start > 0 else ""
    tail = "…" if end < len(content) else ""
    return f"{head}{content[start:end]}{tail}"


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册全局历史时间线（历史检索与语音资产映射）。"""
    @app.get("/history")
    async def global_history(
        request: Request,
        limit: str | None = None,
        before: str | None = None,
        anchor: str | None = None,
    ) -> JSONResponse:
        """GET /history：唯一历史主路径（只读分页）。

        口径：时间线事件收集——type=="message" 消息（web/terminal 全渠道；tool/
        系统事件不入窗，历史 ses_*、来源标记 timeline 与 session_id NULL 的主动
        消息同属一条时间线）以及已落账的 intention_created / intention_cancelled
        （映射为「安排变更通知卡片」条目：role="system"、content=""、
        intention_notice={action,intention_id,title,horizon,due_at?,recur?,reason?}，
        旧客户端按非用户/助手消息自动忽略）。按 (ts, event_id) 降序（新→旧）取
        limit 条；游标语义 = "严格更旧"——(ts < cursor_ts) or (ts == cursor_ts and
        event_id < cursor_id)（event_id 字典序 tiebreak，稳定且实现无关）；缺席
        游标 = 从最新起。

        唯一游标参数 `before` = 上一页 next_before（不透明串 "<ts>|<event_id>"）；
        唯一游标字段 `next_before`（仅 has_more=true 时给出）。信封
        {"messages", "has_more", "next_before", "total", "has_newer"}；消息视图
        不含 session_id。`total` 是整条时间线条目总数（消息与安排卡片同口径，
        与分页无关）。

        `anchor`：跳转锚点 event_id。给出时返回以锚点为最新端的 limit 条（锚点
        及其更旧），供「搜索 → 跳到对应消息」定位；锚点不在时间线 → 404。
        `has_newer`：本次页顶之前是否还有更新的条目（锚点跳转后「回到最新」据此
        显形；普通首页恒 false，before 翻页恒 true）。

        错误与边界：空时间线 → 冻结空信封；before 非法 → 400（显式拒绝不猜）；
        limit 非 ASCII 数字 → 400、超限钳制 200；已下线的旧参数
        `session_id`/`before_ts`/`before_id` 只要传入 → 400 deprecated_parameter。"""
        query_params = request.query_params
        if any(name in query_params for name in ("session_id", "before_ts", "before_id")):
            return error_response(
                "deprecated_parameter",
                "session_id/before_ts/before_id 已下线；请使用 before=<next_before> 游标",
            )
        limit_value = _GLOBAL_LIMIT_DEFAULT
        if limit is not None:
            if not _LIMIT_DIGITS_RE.fullmatch(limit):
                return error_response("invalid_parameter", "limit 必须为非负整数")
            limit_value = min(int(limit), _GLOBAL_LIMIT_MAX)
        cursor: tuple[str, str] | None = None
        if before is not None:
            cursor = _parse_history_cursor(before)
            if cursor is None:
                return error_response(
                    "invalid_parameter",
                    "before 非法（须为上页返回的 next_before）",
                )
        anchor_id = (anchor or "").strip()
        result = web._timeline_page(
            limit=limit_value, before=cursor, anchor=anchor_id or None,
        )
        if anchor_id and not result.get("anchor_found", True):
            return error_response(
                "not_found", "anchor 不存在（消息可能已不存在）",
            )
        page = list(result.get("events") or [])
        need_snapshots = any(
            event.type == "intention_cancelled"
            and not (
                isinstance(event.payload, dict)
                and isinstance(event.payload.get("title"), str)
                and event.payload.get("title")
                and isinstance(event.payload.get("horizon"), str)
                and event.payload.get("horizon")
            )
            for event in page
        )
        snapshots = web._intention_cancel_snapshots() if need_snapshots else {}
        has_more = bool(result.get("has_more"))
        return JSONResponse(
            {
                "messages": [
                    web._history_entry_view(event, snapshots) for event in page
                ],
                "has_more": has_more,
                "next_before": (
                    _history_cursor(page[-1].ts, page[-1].event_id)
                    if page and has_more else None
                ),
                "total": int(result.get("total") or 0),
                "has_newer": bool(result.get("has_newer")),
            }
        )

    @app.get("/history/voice")
    async def history_voice() -> JSONResponse:
        """GET /history/voice：交付事实附带的资产引用映射（只读）。

        信封 {"messages": {<assistant message event_id>: [asset…]}}；
        条目 = {asset_id, format, group_id, seq}。数据源 = delivery 事件
        optional media_assets（只有成功投递的轮次才有）——刷新后回放用。
        无数据 = 空映射 200；非法条目跳过。既有 /history* 条目字段集零改动。"""
        return JSONResponse({"messages": web._delivery_media_map()})

    @app.get("/history/search")
    async def history_search(
        request: Request,
        q: str | None = None,
        limit: str | None = None,
    ) -> JSONResponse:
        """GET /history/search：全局历史关键词查找（只读，覆盖全部历史）。

        口径：对 `_global_timeline_messages()`（与 GET /history 同一读面、同一
        降序）逐条做大小写不敏感的内容子串匹配——零新表、零新索引、零写入
        （CQRS 读旁路）。`session_id` 已下线（单时间线没有会话作用域），传入 →
        400 deprecated_parameter。

        命中返回 `{"items": [...], "total": n}`，`items` 与时间线同序（新→旧）；
        每条 = `{event_id, ts, role, excerpt, before, after}`：
        - `event_id` 是跳转锚点（客户端用 `GET /history?anchor=<event_id>` 定位）；
        - `excerpt` = 命中处前 40 / 后 120 字符窗口（越界补省略号）；
        - `before` / `after` = 时间线内更旧 / 更新各至多 2 条 message_view
          （均按时间升序，便于原样渲染为前后文）。
        `total` = 命中总数（未受 limit 影响），供「共 N 条」展示。

        错误与边界：`q` 缺席/空白 → 400；`q` 超 200 字符 → 400（显式拒绝不截断）；
        `limit` 非数字 → 400、缺省 20、超 50 钳制；无命中 → 200 + 空 items
        （不是 404）。"""
        if "session_id" in request.query_params:
            return error_response(
                "deprecated_parameter",
                "session_id 已下线（服务端只有一条全局时间线）",
            )
        query = (q or "").strip()
        if not query:
            return error_response("invalid_parameter", "q 不能为空")
        if len(query) > _SEARCH_QUERY_MAX:
            return error_response(
                "invalid_parameter", f"q 不能超过 {_SEARCH_QUERY_MAX} 个字符"
            )
        limit_value = _SEARCH_LIMIT_DEFAULT
        if limit is not None:
            if not _LIMIT_DIGITS_RE.fullmatch(limit):
                return error_response("invalid_parameter", "limit 必须为非负整数")
            limit_value = min(int(limit), _SEARCH_LIMIT_MAX)
        messages = web._global_timeline_messages()
        needle = query.lower()
        hits: list[tuple[int, object]] = []
        for index, event in enumerate(messages):
            content = event.payload.get("content")
            if isinstance(content, str) and needle in content.lower():
                hits.append((index, event))
        items = []
        for index, event in hits[:limit_value]:
            older = messages[index + 1:index + 1 + _SEARCH_CONTEXT]
            newer = messages[max(0, index - _SEARCH_CONTEXT):index]
            items.append({
                "event_id": event.event_id,
                "ts": event.ts,
                "role": event.payload.get("role"),
                "excerpt": _search_excerpt(
                    event.payload.get("content") or "", needle),
                "before": [
                    web._message_view(item) for item in reversed(older)
                ],
                "after": [
                    web._message_view(item) for item in reversed(newer)
                ],
            })
        return JSONResponse({"items": items, "total": len(hits)})