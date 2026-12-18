"""存储层公共异常，供运行时装配共享。"""

from __future__ import annotations


class DuplicateEventError(Exception):
    """事件已存在（同 event_id 或同 content_hash）。"""
