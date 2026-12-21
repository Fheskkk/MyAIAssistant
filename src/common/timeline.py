"""common/timeline.py —— 单时间线的服务端常量。

一个服务端只有一条全局时间线。事件表 ``session_id`` 列保留（历史行与哈希链
不可改），新写入的时间线事件统一使用 ``TIMELINE_SESSION_ID`` 作为来源标记；
``session_id=None`` 的系统事件（主动消息等）与历史 ``ses_*`` / ``timeline`` 行
都归属同一条时间线与同一段折叠上下文。客户端不生成、不保存、不提交会话身份。
"""

from __future__ import annotations

TIMELINE_SESSION_ID = "timeline"

__all__ = ["TIMELINE_SESSION_ID"]
