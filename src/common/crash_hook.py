"""common/crash_hook.py ——崩溃仿真注入缝（生产形态 no-op）。

我是：写面关键点的具名回调缝——生产路径恒调用本模块的 ``_crash_hook``，它什么
也不做、不读不写、不持状态；测试把模块属性 ``_crash_hook`` 换成抛异常的替身，
在指定写点模拟进程死亡（注入异常模拟，真进程 kill 禁止）。我不是：故障恢复
机制——恢复语义归各写面自己的纪律（state_store 原子位点 / 投影可重建）。

调用纪律：调用方一律 ``crash_hook._crash_hook(...)`` 经模块属性调用（monkeypatch
探测面，禁 from-import 早绑定）。

具名写点（WRITE_POINTS）：
- mid_projection：派生物化落盘之前（intention.json 视图缓存）；
- after_cursor_write：位点/状态文件 os.replace 落定之后（state_store）。
storage/governance 的写面另按 ``<域>.<阶段>`` 动态命名写点，不在此枚举。

零模块级可变状态（常量 + 纯函数）。
"""

from __future__ import annotations

WRITE_POINTS: frozenset[str] = frozenset({"mid_projection", "after_cursor_write"})


def _crash_hook(point: str, **context) -> None:
    """写点回调（生产 no-op）。point 为写点名；context 为写点上下文
    （path/kind/domain/stage 等，替身据此过滤）。"""
    return None
