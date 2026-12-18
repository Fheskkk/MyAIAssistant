"""projections/ ——投影（T1）：折叠态重建 · 意图视图。

我是：f(事件流前缀) 的物化，天生用来扔的。我不是：服务层/索引层——无接口
承诺、无 write-through、不给模块"提供索引服务"。
（实现分布：folded.py 与 intention_view.py；本包只定 Projection 协议这一最小契约。）

Projection 协议 = "drop 后可从 T0 重建"的最小接口。
FoldedSession 刻意不遵守它：其 rebuild 是类方法构造器（返回新实例，内存
折叠态），而协议语义是"原地刷新视图并物化"（IntentionView）——两者不强行统一。
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class Projection(Protocol):
    """投影最小协议：从 T0 数据根重建视图（投影可重建）。"""

    def rebuild(self, root: Path) -> None: ...
