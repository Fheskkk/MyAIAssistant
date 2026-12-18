"""recall/scope.py ——摄取范围：哪些事件算用户可见的对话正文。

只收 `type == "message"`、`payload.role` 为 user/assistant、正文非空的事件；以下排除：
- `execution_failed` 为真的错误兜底回复；
- `system_notice` 非空的系统兜底回复（例如工具上限兜底 `tool_cap_fallback`）。

工具调用与结果、任务事件、`turn_execution`、压缩摘要不是 `message`，天然不进入。
主动消息（session_id 为空）、交付回复和各渠道消息同样是 `message`，一律照收：
时间线按 `events.seq` 排列，不按 session 划分。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.recall.types import ROLES

if TYPE_CHECKING:  # 只用于注解，运行期不引入事件模块的依赖
    from src.events import Event


def visible_text(event: "Event") -> str | None:
    """事件进入对话原文库时的正文；不在摄取范围内返回 None。

    返回 `payload.content` 原样（不 strip），切块与展示都以它为准。
    """
    if event.type != "message":
        return None
    payload = event.payload
    if not isinstance(payload, dict):
        return None
    role = payload.get("role")
    if role not in ROLES:
        return None
    if payload.get("execution_failed") or payload.get("system_notice"):
        return None
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    return content
