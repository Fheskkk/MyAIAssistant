"""projections/conversations.py ——message 事件到会话读模型的唯一映射。"""

from __future__ import annotations

from src.events import Event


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
