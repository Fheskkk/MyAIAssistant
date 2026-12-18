"""common/chunk.py ——检索命中片段数据结构（跨域契约唯一来源）。

Chunk 由知识域（KnowledgeBase 的 pending 注入面、知识检索器）与共享检索内核返回。
它放在 common：跨模块共享的数据结构统一来自 events/common 契约，
各域都只依赖 common，依赖方向不产生横向依赖。

语义冻结：content: str；metadata: dict（默认空 dict）。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Chunk:
    """检索命中片段（content + metadata {type, source, created_ts}）。"""

    content: str
    metadata: dict = field(default_factory=dict)
