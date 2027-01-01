"""projections/conversations.py ——事件到会话读模型（GET /history）的唯一映射。"""

from __future__ import annotations

from src.events import Event

INTENTION_NOTICE_EVENT_TYPES = frozenset({"intention_created", "intention_cancelled"})


def message_view(event: Event) -> dict:
    """GET /history* 的 MessageView：message 事件逐字段映射；assets 仅非空时透传。

    单时间线：事件表 session_id 是服务端来源标记，不属于客户端消息契约——
    消息视图不再包含 session_id 键（客户端不生成、不保存、不提交会话身份）。
    """
    payload = event.payload
    view = {
        "event_id": event.event_id,
        "ts": event.ts,
        "role": payload.get("role"),
        "content": payload.get("content"),
        "channel": payload.get("channel"),
        "model": payload.get("model"),
        "proactive": bool(payload.get("proactive")),
    }
    assets = payload.get("assets")
    if assets:
        view["assets"] = list(assets)
        if payload.get("asset_kind"):
            view["asset_kind"] = payload["asset_kind"]
    # 移动端幂等键条件透传（非空 string 才注入）
    client_message_id = payload.get("client_message_id")
    if isinstance(client_message_id, str) and client_message_id:
        view["client_message_id"] = client_message_id
    # 未完成回复标记：只在为真时才出现。
    if payload.get("incomplete"):
        view["incomplete"] = True
    # 错误提示标记：后一轮失败时，已展示文本先落成未完成回复，紧跟一条 execution_failed
    # 错误提示。客户端据此把错误提示放在已声明未完成的回复之后。同样只在为真时出现。
    if payload.get("execution_failed"):
        view["execution_failed"] = True
    return view


def intention_notice_view(
    event: Event,
    *,
    title_fallback: str = "",
    horizon_fallback: str = "",
) -> dict:
    """intention_created / intention_cancelled 事件 → 时间线通知卡片视图。

    只读派生：复用已落账事件，不新增事件类型、不改写已有数据。role 固定
    "system"、content 空串，旧客户端按非用户/助手消息自动忽略；新客户端凭
    intention_notice 对象在消息流中按时间顺序渲染无按钮卡片。
    取消事件缺 title/horizon（历史旧事件）时用读侧回溯值兜底。
    """
    payload = event.payload if isinstance(event.payload, dict) else {}
    action = "created" if event.type == "intention_created" else "cancelled"
    title = payload.get("title")
    horizon = payload.get("horizon")
    notice: dict = {
        "action": action,
        "intention_id": str(payload.get("intention_id") or ""),
        "title": title if isinstance(title, str) and title else title_fallback,
        "horizon": horizon if isinstance(horizon, str) and horizon else horizon_fallback,
    }
    for key in ("due_at", "recur", "reason"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            notice[key] = value
    return {
        "event_id": event.event_id,
        "ts": event.ts,
        "role": "system",
        "content": "",
        "intention_notice": notice,
    }
