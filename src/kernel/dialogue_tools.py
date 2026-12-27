"""kernel/dialogue_tools.py —— 主对话直调工具集合的唯一定义。

对话轮与接力交付轮共用同一个 dialogue 执行器；白名单内的直调工具集合必须一致
（main._dialogue_tool_whitelist 去掉两个控制动作 = DIRECT_TOOL_NAMES，有测试守护）。
漏掉一个工具，该工具一执行本轮就收尾，结果无人读取，用户得不到回答。

A8 起直调集合分两层：
- 只读直调：对话原文、知识检索/续读、意图列表、定时任务列表、只读文件、
  预算延期、看图/看屏、形象表情/动作、生图——执行后不刷新待办视图；
- 写直调：账本写入、意图 create/update/complete/cancel、定时任务
  create/cancel——写事件后刷新对应视图。其中 month/year create 与任何
  intention cancel 的工具内部仍走确认流，未确认零落账；定时任务
  create/cancel 不走确认流（技术性自动化开关，006-scheduled-task-decouple）。

本模块只做常量聚合（导入工具包即读其工具名），零业务逻辑、零状态。
"""

from __future__ import annotations

from src.tools import (
    accounting_tools,
    avatar_tools,
    builtin as tools_builtin,
    gallery_tools,
    imagegen,
    imagelook,
    notes_tools,
    recall_tools,
    screencap,
)

# 主对话直调工具（不经 dispatch_task）：账本、对话原文回忆、知识库检索/续读、
# 意图五件、只读文件两件、预算延期、AI 文档区（笔记）十件，以及看图（回看对话
# 图片）、看屏（实时截屏）、形象表情/动作与生图。它们的结果必须回传给同一个
# 模型继续生成，所以对话轮与接力交付轮的 runner 都把它们列为「继续」工具。
# 看图/看屏/形象/生图工具按能力条件注册：视觉能力、截屏链、当前形象能力或
# 生图渠道缺席时不在 REGISTRY，schema 自然不出现；主对话模型自带生图时
# image_gen 另经 ToolExecutor 的动态隐藏缝对主对话不可见。
DIRECT_TOOL_NAMES = (
    accounting_tools.ACCOUNTING_TOOL_NAMES
    | recall_tools.RECALL_TOOL_NAMES
    | tools_builtin.KNOWLEDGE_TOOL_NAMES
    | tools_builtin.INTENTION_TOOL_NAMES
    | tools_builtin.SCHEDULED_TASK_TOOL_NAMES
    | tools_builtin.FILE_READ_TOOL_NAMES
    | tools_builtin.BUDGET_TOOL_NAMES
    | notes_tools.NOTES_TOOL_NAMES
    | gallery_tools.GALLERY_TOOL_NAMES
    | frozenset({imagelook.TOOL_NAME, screencap.TOOL_NAME})
    | frozenset(avatar_tools.TOOL_NAMES)
    | frozenset({imagegen.TOOL_NAME})
)

# 直调工具里只读、不产生任何会进待办/意图视图的事件的那部分（账本工具会写账，
# 意图写四件会写事件，都不在此列）：工具轮后不必刷新待办视图。笔记工具写的是
# 文件系统而不是事件流，也不改待办/意图视图；看图/看屏只读图或落资产与工具结果，
# 形象工具只下发一帧形象指令，生图只落资产与工具结果，都不改变待办/意图视图。
READ_ONLY_DIRECT_TOOL_NAMES = (
    recall_tools.RECALL_TOOL_NAMES
    | tools_builtin.KNOWLEDGE_TOOL_NAMES
    | tools_builtin.FILE_READ_TOOL_NAMES
    | tools_builtin.BUDGET_TOOL_NAMES
    | notes_tools.NOTES_TOOL_NAMES
    | gallery_tools.GALLERY_READ_TOOL_NAMES
    | frozenset({
        "intention_list", "scheduled_task_list",
        imagelook.TOOL_NAME, screencap.TOOL_NAME,
    })
    | frozenset(avatar_tools.TOOL_NAMES)
    | frozenset({imagegen.TOOL_NAME})
)

__all__ = ["DIRECT_TOOL_NAMES", "READ_ONLY_DIRECT_TOOL_NAMES"]
