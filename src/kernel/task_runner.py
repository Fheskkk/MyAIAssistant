"""kernel/task_runner.py ——受限任务执行环的纯函数与冻结常量。

我是：定时任务 llm 档的声明面——工具白名单（硬编码冻结，不进配置——改白名单
= 改代码 = 走评审，与提示词模板同纪律）、系统提示词模板（接口契约
逐字骨架）、预算三段式的机械钳制、终态解析（parse_review_decision 解析先例
同型）。我不是：循环驱动器（异步编排归 kernel/task_ring.py 的 TaskRing._loop；复用
agent_runner.AgentRunner 的有界 context→model→tool→observation→terminal 环，
任务模式经独立 budget/提示词/只读工具参数注入，runner 不读信箱不路由渠道）。

预算三段式（接口契约，_MAX_TOOL_CALLS_PER_TURN 约定参数化）：
① max_rounds 取意图字段（clamp_max_rounds 机械钳 [2,16] 缺省 8）→
② 循环驱动器机械计数（工具轮）→ ③ 达上限注入终态通告（_TASK_FINAL_NOTICE）
→ 收尾轮产出；收尾轮仍无合法终态 → 机械降级（verdict=degraded，永不静默）。

终态契约（parse_task_terminal）：首行 "SKIP:" 前缀 → skip（reason = 前缀后
原文，缺省给占位理由——task_decision verdict=skip 必带 reason 的构造闸）；否则
全文 = message；空白输出 = 非法终态（None → 调用方机械降级）。
"""

from __future__ import annotations

import json
from datetime import datetime

from src.common.timeutil import SHANGHAI
from src.tools.families import KNOWLEDGE_TOOL_NAMES, NOTES_READ_TOOL_NAMES

# 自主上下文基础只读工具（接口契约硬编码冻结：全只读硬禁写——比确认流
# 更硬的闸门，ConfirmFlow 接入自主上下文留）。基础集 + 知识家族（单一来源
# src/tools/families.py）= 本白名单；白名单外工具调用一律 ok=false 拒绝
# （结果回模型并留 tool_result 留痕）。
AUTONOMOUS_BASE_TOOL_NAMES: frozenset[str] = frozenset({
    "web_search",
    "read_file",
    "list_files",
    "intention_list",
})

# 任务执行体白名单 = 基础只读 + 知识家族（knowledge_search / knowledge_read）+
# 笔记只读工具（notes_list / notes_read / notes_search / notes_trash_list：
# 任务体不写用户可见区域，也不清空回收站）。
# 知识工具与主对话同源同形，差异只在「是否直调」：主对话直调（结果回传同一个
# 模型续跑），本环按只读工具轮计预算。旧 file_search 已下线，大文件检索统一走
# knowledge_search(scope="files")。
AUTONOMOUS_TOOL_WHITELIST: frozenset[str] = (
    AUTONOMOUS_BASE_TOOL_NAMES | KNOWLEDGE_TOOL_NAMES | NOTES_READ_TOOL_NAMES
)

# 系统提示词模板（接口契约骨架，代码常量冻结不进配置）：title/instruction
# 注入首轮 ctx（作为宽检索 token）；calendar_facts = 日历事实 JSON（holidays/
# workdays 当年数据；表空 = 「无日历数据」——日历事实数据优先的）。
TASK_SYSTEM_TEMPLATE = (
    "【系统指令】你是定时任务执行环。任务：{title}（原文：{instruction}）。\n"
    "今日：{today} {weekday}；日历事实：{calendar_facts}。可用工具：{whitelist}。\n"
    "1) 先判断今日是否应执行（日历事实优先，不确定可用 web_search 核实）；\n"
    "   不应执行 → 立即终态输出「SKIP: <理由>」，不再调用工具。\n"
    "2) 应执行 → 用可用工具完成任务，产出最终推送内容。\n"
    "3) 终态二选一：「SKIP: <理由>」或直接输出内容（首行不得以 \"SKIP:\" 头）。\n"
    "4) 你没有写类工具；无法完成如实说明，不得虚构结果。"
)

# 预算终态通告（接口契约黑字；达上限注入收尾轮 system 段尾——
# agent_runner.TOOL_CAP_HINT 同落点）
TASK_FINAL_NOTICE = "【系统指令】预算已用尽，本轮必须产出终态：SKIP 或 MESSAGE。"

# 轮次预算机械钳制带（[2,16]，缺省 8——创建时模型自估填入，
# 消费侧机械钳制；钳制落点 = 循环驱动器，事件存储值不改写）
TASK_BUDGET_MIN = 2
TASK_BUDGET_MAX = 16
TASK_BUDGET_DEFAULT = 8

# SKIP 前缀（终态解析判别字面）
_SKIP_PREFIX = "SKIP:"

# skip 缺省理由（模型输出裸 "SKIP:" 无理由时的占位——task_decision verdict=skip
# 必带 reason 的构造闸兜底；占位可检索、不虚构具体原因）
_SKIP_REASON_PLACEHOLDER = "（模型未给出跳过理由）"

_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def clamp_max_rounds(value: object) -> int:
    """max_rounds 机械钳制：None → 缺省 8；越界钳 [2,16]；
    非 int（含 bool）→ 缺省 8（创建闸已拒非法形态，本函数是消费侧机械防御）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return TASK_BUDGET_DEFAULT
    return min(max(value, TASK_BUDGET_MIN), TASK_BUDGET_MAX)


def parse_task_terminal(text: object) -> tuple[str, str] | None:
    """循环产出 → 终态二元组 (verdict, payload) 或 None（非法终态）。

    - 首行以 "SKIP:" 头 → ("skip", reason)：reason = 首行前缀后原文（多行
      输出的后续行并入——理由完整性优先），空白理由给占位（skip 必带 reason）；
    - 其余非空全文 → ("message", 全文)（首行不以 "SKIP:" 头即产出内容）；
    - 空白/非字符串 → None（无合法终态形态——调用方机械降级，永不静默）。
    """
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    first_line, _, rest = raw.partition("\n")
    if first_line.strip().startswith(_SKIP_PREFIX):
        reason = first_line.strip()[len(_SKIP_PREFIX):].strip()
        tail = rest.strip()
        if tail:
            reason = f"{reason} {tail}".strip() if reason else tail
        return "skip", reason or _SKIP_REASON_PLACEHOLDER
    return "message", raw


def render_task_system_prompt(title: str, instruction: str, fire_dt: datetime | None,
                              holidays=(), workdays=()) -> str:
    """任务环系统提示词（TASK_SYSTEM_TEMPLATE 渲染）：today/weekday 取 fire_dt
    的日历日（fire 缺席回退当刻——迟到补发场景按消费时刻裁量）；calendar_facts =
    当年 holidays/workdays JSON（表空 = 「无日历数据」）；whitelist = 白名单名册。"""
    if isinstance(fire_dt, datetime):
        day = fire_dt.astimezone(SHANGHAI).date() \
            if fire_dt.tzinfo is not None else fire_dt.date()
    else:
        day = datetime.now(SHANGHAI).date()
    facts = {
        "holidays": sorted(d.isoformat() for d in holidays or () if d.year == day.year),
        "workdays": sorted(d.isoformat() for d in workdays or () if d.year == day.year),
    }
    if facts["holidays"] or facts["workdays"]:
        calendar_facts = json.dumps(facts, ensure_ascii=False)
    else:
        calendar_facts = "无日历数据"
    return TASK_SYSTEM_TEMPLATE.format(
        title=title,
        instruction=instruction,
        today=day.isoformat(),
        weekday=_WEEKDAY_NAMES[day.weekday()],
        calendar_facts=calendar_facts,
        whitelist="、".join(sorted(AUTONOMOUS_TOOL_WHITELIST)),
    )
