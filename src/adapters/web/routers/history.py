"""adapters/web/routers/history.py ——web 感官的历史时间线路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

GET /history 是唯一历史主路径（跨会话、游标分页）；旧 /history/{sid}、/sessions* 保留为 deprecated
兼容/内部面，客户端已不再调用。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import datetime
from pathlib import Path

from loguru import logger

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from src.adapters.web import (
    _GLOBAL_LIMIT_DEFAULT,
    _GLOBAL_LIMIT_MAX,
    _LIMIT_DIGITS_RE,
    _history_cursor,
    _parse_history_cursor,
    new_event,
    spool_append,
)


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
    """注册全局历史时间线与已废弃的会话作用域面。"""
    @app.get("/history")
    async def global_history(
        limit: str | None = None,
        before_ts: str | None = None,
        before_id: str | None = None,
        before: str | None = None,
        session_id: str | None = None,
        anchor: str | None = None,
    ) -> JSONResponse:
        """GET /history：唯一历史主路径（只读分页）。

        口径：type=="message" 事件收集（web/feishu/terminal 全渠道；tool/系统
        事件不入窗），按 (ts, event_id) 降序（新→旧）取 limit 条；游标语义 =
        "严格更旧"——(ts < cursor_ts) or (ts == cursor_ts and event_id <
        cursor_id)（event_id 字典序 tiebreak，稳定且实现无关）；缺席游标 = 从
        最新起。信封 {"messages", "has_more", "next_before", "oldest_ts",
        "oldest_id"}；条目形态 = _message_view（零新字段）。读路径 CQRS：
        iter_events 复用、零写入、零新事件类型；全量收集后内存排序（当前量级
        千条/日可接受，按事件日倒序短路 = 后续优化位）。

        统一契约（A3）：`before` = 上一页 next_before（不透明串 "<ts>|<event_id>"）；
        `session_id` = 可选会话作用域过滤（取代客户端对 GET /history/{sid} 的
        调用）。next_before 仅在 has_more=true 时给出。oldest_ts/oldest_id 与
        before_ts/before_id 为兼容窗口字段（旧客户端），新客户端不再读取/发送。

        UI2 追加（向旧客户端兼容，纯增量键）：
        - `total`：作用域内（会话过滤后、游标之前）的 message 总数——侧栏总消息数。
        - `anchor`：跳转锚点 event_id。给出时忽略 before/before_ts，返回以锚点为
          最新端的 limit 条（锚点及其更旧），供「搜索 → 跳到对应消息」定位。
          锚点不在作用域内 → 404（消息可能属于其他会话或已不存在）。
        - `has_newer`：本次页顶之前是否还有更新的消息（锚点跳转后「回到最新」据此
          显形；普通首页恒 false）。

        错误与边界：空日志 → 冻结空信封；before/before_ts 非法 → 400（显式拒绝
        不猜）；limit 非数字 → 400、超限钳制 200；session_id 空串 → 400。
        before_ts 缺席 = 无游标（before_id 单独出现被忽略）；before 与 before_ts
        同时出现以 before 为准。GET /history/{session_id} 保留为 deprecated
        兼容面（旧客户端），本路由先注册表意精确面优先。"""
        limit_value = _GLOBAL_LIMIT_DEFAULT
        if limit is not None:
            if not _LIMIT_DIGITS_RE.fullmatch(limit):
                return JSONResponse(
                    {"error": "limit 必须为非负整数"}, status_code=400
                )
            limit_value = min(int(limit), _GLOBAL_LIMIT_MAX)
        cursor: tuple[str, str] | None = None
        if before is not None:
            cursor = _parse_history_cursor(before)
            if cursor is None:
                return JSONResponse(
                    {"error": "before 非法（须为上页返回的 next_before）"},
                    status_code=400,
                )
        elif before_ts is not None:
            try:
                datetime.datetime.fromisoformat(before_ts)
            except ValueError:
                return JSONResponse(
                    {"error": "before_ts 非法（须为 ISO 8601 时间戳）"},
                    status_code=400,
                )
            cursor = (before_ts, before_id if before_id is not None else "")
        scope_sid: str | None = None
        if session_id is not None:
            scope_sid = session_id.strip()
            if not scope_sid:
                return JSONResponse(
                    {"error": "session_id 不能为空"}, status_code=400
                )
        messages = web._global_timeline_messages()
        if scope_sid is not None:
            messages = [event for event in messages if event.session_id == scope_sid]
        # 作用域内总数（游标之前）——侧栏「总消息数」，与分页无关
        total = len(messages)
        anchor_id = (anchor or "").strip()
        if anchor_id:
            anchor_index = next(
                (index for index, event in enumerate(messages)
                 if event.event_id == anchor_id),
                None,
            )
            if anchor_index is None:
                return JSONResponse(
                    {"error": "anchor 不存在（消息可能属于其他会话或已不存在）"},
                    status_code=404,
                )
            page = messages[anchor_index:anchor_index + limit_value]
            has_more = len(messages) > anchor_index + limit_value
            return JSONResponse(
                {
                    "messages": [web._message_view(event) for event in page],
                    "has_more": has_more,
                    "next_before": (
                        _history_cursor(page[-1].ts, page[-1].event_id)
                        if page and has_more else None
                    ),
                    "oldest_ts": page[-1].ts if page else None,
                    "oldest_id": page[-1].event_id if page else None,
                    "total": total,
                    "has_newer": anchor_index > 0,
                }
            )
        if cursor is not None:
            cursor_ts, cursor_id = cursor
            messages = [
                event
                for event in messages
                if event.ts < cursor_ts
                or (event.ts == cursor_ts and event.event_id < cursor_id)
            ]
        page = messages[:limit_value]
        has_more = len(messages) > limit_value
        return JSONResponse(
            {
                "messages": [web._message_view(event) for event in page],
                "has_more": has_more,
                "next_before": (
                    _history_cursor(page[-1].ts, page[-1].event_id)
                    if page and has_more else None
                ),
                # 兼容窗口字段（deprecated）：旧客户端仍读；下一个发布周期后移除
                "oldest_ts": page[-1].ts if page else None,
                "oldest_id": page[-1].event_id if page else None,
                "total": total,
                "has_newer": cursor is not None,
            }
        )

    @app.get("/history/voice")
    async def history_voice() -> JSONResponse:
        """GET /history/voice：交付事实附带的资产引用映射（只读）。

        信封 {"messages": {<assistant message event_id>: [asset…]}}；
        条目 = {asset_id, format, group_id, seq}。数据源 = delivery 事件
        optional media_assets（只有成功投递的轮次才有）——刷新后回放用。
        无数据 = 空映射 200；非法条目跳过。既有 /history* 条目字段集零改动。
        路由必须先于 /history/{session_id} 字面注册（精确段优先）。"""
        return JSONResponse({"messages": web._delivery_media_map()})

    @app.get("/history/search")
    async def history_search(
        q: str | None = None,
        limit: str | None = None,
        session_id: str | None = None,
    ) -> JSONResponse:
        """GET /history/search：全局历史关键词查找（只读，覆盖全部历史）。

        口径：对 `_global_timeline_messages()`（与 GET /history 同一读面、同一
        降序）逐条做大小写不敏感的内容子串匹配——复用内存时间线，零新表、零
        新索引、零写入（CQRS 读旁路）。`session_id` 给出时先按会话过滤再匹配。

        命中返回 `{"items": [...], "total": n}`，`items` 与时间线同序（新→旧）；
        每条 = `{event_id, ts, session_id, role, excerpt, before, after}`：
        - `event_id` 是跳转锚点（客户端用 `GET /history?anchor=<event_id>` 定位）；
        - `excerpt` = 命中处前 40 / 后 120 字符窗口（越界补省略号）；
        - `before` / `after` = 同一作用域内更旧 / 更新各至多 2 条 message_view
          （均按时间升序，便于原样渲染为前后文）。
        `total` = 命中总数（未受 limit 影响），供「共 N 条」展示。

        错误与边界：`q` 缺席/空白 → 400；`q` 超 200 字符 → 400（显式拒绝不截断）；
        `limit` 非数字 → 400、缺省 20、超 50 钳制；`session_id` 空串 → 400；
        无命中 → 200 + 空 items（不是 404）。本路由须先于 /history/{session_id}
        字面注册（精确段优先）。"""
        query = (q or "").strip()
        if not query:
            return JSONResponse({"error": "q 不能为空"}, status_code=400)
        if len(query) > _SEARCH_QUERY_MAX:
            return JSONResponse(
                {"error": f"q 不能超过 {_SEARCH_QUERY_MAX} 个字符"},
                status_code=400,
            )
        limit_value = _SEARCH_LIMIT_DEFAULT
        if limit is not None:
            if not _LIMIT_DIGITS_RE.fullmatch(limit):
                return JSONResponse(
                    {"error": "limit 必须为非负整数"}, status_code=400
                )
            limit_value = min(int(limit), _SEARCH_LIMIT_MAX)
        scope_sid: str | None = None
        if session_id is not None:
            scope_sid = session_id.strip()
            if not scope_sid:
                return JSONResponse(
                    {"error": "session_id 不能为空"}, status_code=400
                )
        messages = web._global_timeline_messages()
        if scope_sid is not None:
            messages = [event for event in messages if event.session_id == scope_sid]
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
                "session_id": event.session_id,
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

    @app.get("/history/{session_id}", deprecated=True)
    async def history(session_id: str) -> JSONResponse:
        """GET /history/{sid}：**deprecated 兼容面**（旧客户端）。

        新客户端统一走 GET /history?session_id={sid} 的同一游标契约；本端点
        只为已安装的旧版桌面/安卓保留，至少一个发布周期后评估移除。
        语义不变：PG 直查会话投影（按落账顺序的 message 视图列表）。"""
        return JSONResponse(web._storage.history(session_id))

    @app.get("/sessions", deprecated=True)
    async def sessions() -> JSONResponse:
        """GET /sessions：会话列表（PG 直查投影，按最近一条消息的时间升序）。

        **内部/运维接口（OpenAPI deprecated）**：产品是单窗口全局时间线，
        客户端不提供会话列表/切换——桌面端与安卓端都不调用本端点（客户端
        时间线只走 GET /history）。保留供运维排查、诊断脚本与内部工具使用；
        不承诺长期稳定，客户端不得依赖。"""
        return JSONResponse(web._storage.session_summaries())

    @app.delete("/sessions/{session_id}", deprecated=True)
    async def end_session(
        session_id: str, payload: dict | None = None, reason: str = ""
    ) -> JSONResponse:
        """DELETE /sessions/{sid}（结束动作面，内部接口；OpenAPI deprecated）：
        显式结束会话 → session_ended 事件落 T0 → 入队（kernel 消费 →
        kb_drop 临时知识失效）。reason 透传：请求携带值原样入
        payload.reason（body JSON 的 reason 键优先，query 形态兜底，均缺省
        用默认事由）；会话存在性不校验——空会话结束（ended 先于任何消息）
        是合法事件序列（错误与边界，kb_drop 幂等承接）；进程重启
        不产 ended（不视为结束）。先落盘后入队；
        降级分支同 _ingest_chat 口径（spool 保全 + degraded 标记）。

        客户端面：单窗口产品的客户端不提供「结束会话」按钮，两端均不调用；
        本端点保留为内部/运维面（清理临时知识、脚本化收尾），语义与失败
        方向不变。生命周期结论见 docs/design/conversation-history.md。"""
        reason_value = (
            str((payload or {}).get("reason") or reason or "").strip()
            or "web 显式结束"
        )
        ended = new_event("session_ended", session_id, reason=reason_value)
        degraded = False
        try:
            await web._storage.append(ended)   # ① 先落盘
        except OSError:
            root = getattr(web._storage, "root", None)
            if root is None:
                raise
            await spool_append(Path(root), ended)  # ①' 降级落盘（先于入队）
            degraded = True
        await web._queue.put(ended)            # ② 后入队（kernel 消费）
        logger.bind(session_id=session_id, event_id=ended.event_id).info(
            "web 显式结束会话，session_ended 已落盘入队（reason={!r}）",
            reason_value,
        )
        body: dict = {"session_id": session_id, "status": "ended"}
        if degraded:
            body["status"] = "degraded"
            body["degraded"] = True
        return JSONResponse(body)
