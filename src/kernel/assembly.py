"""kernel/assembly.py ——感官对知识面的装配桥。

adapters 不直接 import tools；web 资料面需要的知识面（/knowledge/files 的知识语义层）
缺省经 kernel 自装。本模块是 kernel 对 knowledge 的薄中转：把知识面的**静态可达性**
以函数面供给感官装配——构造决策（何时
建、建在哪、注入还是自装）仍归调用方（web 装配缝 / 装配根 main），本模块
不持状态、不做装配决策。main 显式 kb= 注入优先于本桥（自装是 3 参冻结形态
下的缺省面，落库态经同一数据根与外部知识面实例共享）。

本模块零模块级可变状态（import + 纯函数）；导入取模块名。
"""

from __future__ import annotations

from src import knowledge as _knowledge_unit
from src.tools import mcp_bridge as _mcp_bridge_unit


def build_default_kb(collections):
    """知识面构造（KnowledgeBase(collections) 形态的可达面）。"""
    return _knowledge_unit.KnowledgeBase(collections)


def get_mcp_bridge():
    """进程活动 MCP 桥定位（web 管理端点族的自装面）。

    kernel 对 tools 的薄中转（adapters 不直接 import tools）：返回
    tools/mcp_bridge 的进程活动桥实例（装配根 main 构造即登记；缺席 = None，
    调用方降级）。本模块零模块级可变状态——活动桥的持有在 tools
    单元内，本函数只读。"""
    return _mcp_bridge_unit.get_active_bridge()


def soul_operation_service(writer):
    """灵魂受控变更服务（管理读面与 _soul_admin 写面经 adapters→kernel→
    soul 自装）。装配根 main 显式注入 refinement_runtime.soul_operations
    优先（实例属性遮蔽 web 缺省自装缝）；本模块不持状态、不做装配决策。"""
    from src.soul import operations as _operations_unit

    return _operations_unit.SoulOperations(writer)


def build_refinement_runtime(*, writer, soul_llm, diary_dir, now_fn, queue=None,
                             intention_view=None, ingest_runner=None,
                             soul_review_llm=None, lookback=None,
                             diary_access_check=None, scheduled_task_view=None):
    """灵魂演化运行时装配（只剩灵魂管道）。

    返回 SimpleNamespace(soul_refiner, soul_operations, clock)：
    - soul_refiner：SoulRefiner——时钟每小时/03:33 直调，`--refine-now` 手动档同用；
      lookback（可选）= 回看历史对话的只读工具循环（src/soul/lookback.py 的契约，
      本模块不 import 它，只透传注入；服务路径在场，`--refine-now` 缺省不传）；
      diary_access_check（可选）= 零参 callable，返回 'diary' 库当前是否已授权 AI 访问——
      缺省 ``lambda: True``（只有装配根显式传 ``lambda: library_access.is_authorised('diary')``
      时才真正门禁日记读取；见 SoulRefiner 文档）；
    - soul_operations：SoulOperations——/soul 只读管理面（装配根注入 web 适配器）；
    - clock：时钟感官，只持 soul_refiner（queue/intention_view/ingest_runner 缺省 =
      空信箱/不扫视图/不摄取，供手动档与测试使用）；scheduled_task_view 缺省 = 到期
      扫描只覆盖意图半边（006-scheduled-task-decouple，定时任务由装配根显式传入）。"""
    from types import SimpleNamespace
    from src.soul import refine as soul_unit
    from src.soul import operations as soul_operations_unit
    from src.adapters import clock as clock_unit
    import asyncio

    soul = soul_unit.SoulRefiner(writer, soul_llm, diary_dir, llm_review=soul_review_llm,
                                 lookback=lookback, diary_access_check=diary_access_check)
    operations = soul_operations_unit.SoulOperations(writer)
    soul.operations = operations
    clock = clock_unit.Clock(writer, queue if queue is not None else asyncio.Queue(), intention_view,
        soul, now=now_fn, ingest_runner=ingest_runner,
        scheduled_task_view=scheduled_task_view)
    return SimpleNamespace(soul_refiner=soul, soul_operations=operations, clock=clock)
