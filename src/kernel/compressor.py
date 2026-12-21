"""kernel/compressor.py ——ContextCompressor：只动滚动历史段。

 我是：上下文压缩的生产者——长会话
滚动历史超触发阈值时摘要最旧段、落 context_compressed 事件（截断安全
三保障第一条「被截掉的内容已在压缩摘要里」从叙事变为事实）。我不是：折叠态的
决策者（预算制装箱/摘要钉前/stop 无空洞全在 projections/folded 既有面，本实现
零改动复用），也不是存储层——写经注入的 append 可调用（事件存储 append
同款鸭子面，写边界校验/哈希链/唯一约束全量生效）。

触发形态 = 方案 A 对话时同步：kernel.handle_message 全局回合锁内、
history_view 派生前 due → compress（落点）——压缩先于本轮 ctx 组装
⇒ 本轮 ctx 恒含摘要（的机械保证）。压缩零删除：摘要 = T0
append-only 事件（summary_ref 即摘要正文），原始消息永不删改、重放可还原。

幂等语义（「同 kept_until 同摘要 = 同 content_hash → 唯一约束冲突 →
fail-open False」的机械基础）：压缩事件的身份确定派生——event_id = 类型前缀 +
UUIDv5（命名空间摘要 canonical 内容）；ts = 北京时区当日零点（日粒度因果锚）。
同会话同 kept_until 同摘要的同日重复压缩 ⇒ 六字段 envelope 逐字节相等 ⇒
content_hash 相等 ⇒ 事件库对 event_id 与 content_hash 的唯一约束拒绝重复写入
（append 抛 DuplicateEventError）→ fail-open False 不重复落账。代价 = 事件 ts
精度为日（压缩是段级事实，精确时刻语义由 payload kept_until 承载；折叠规则 3 的
摘要替换不受 ts 影响——无条件最近一次优先）。

依赖面：LLM 客户端鸭子面（model 属性 + chat(ctx) 异步迭代器），不 import 任何
具体 provider；折叠态经鸭子面访问（messages 列表 + 条目 kind/content/
ts/role/incomplete 公开形态， 契约面）；ctx 构造用本单元 SemanticContext（极简组装，
不经 ContextBuilder——红线）。本模块无状态（模块顶层仅不可变
常量，无模块级可变状态/可变默认参数）。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from loguru import logger

from src.events import Event, new_event
from src.kernel.context import SemanticContext
# 别名导入：compress/due 的折叠态形参名为 folded（冻结签名），模块名
# 让位——FoldedMessage 构造经 folded_unit 取用（kernel→projections 导入方向）。
from src.projections import folded as folded_unit

# 触发阈值（冻结常量，与 history 8_000 同约定；配置化留 不做）
_TRIGGER_TOKENS = 12_000   # 滚动段粗估触发阈值（> 8_000 预算留缓冲带）
_KEEP_RECENT_TOKENS = 4_000  # 保留最近段原文不动的窗口

# 压缩摘要指令（极简组装的 system 段；措辞未冻结面，归实现裁量）
_SUMMARY_DIRECTIVE = (
    "【系统指令】你是会话历史压缩器。请把下面的历史对话段压缩成一段简洁摘要："
    "保留用户的偏好、已做的决定、未完成事项与关键事实，忠实于原文、"
    "不添加原文没有的内容；只输出摘要正文，不要任何解释或前缀。"
)

# 未完成回复（被停止/中断落账的 assistant 残篇，FoldedMessage.incomplete）：摘要输入里换成
# 带标记的角色标签，与 llm/translate 给主模型历史加的「【回复未完成…】」同一语义——否则
# 摘要模型把残篇当成已讲完的回答，摘要里就留下「助手已完整回答」的错误事实。
_INCOMPLETE_ROLE_LABEL = "assistant（回复未完成，被中途打断）"
# 候选段里真有残篇时才追加到系统指令之后；没有残篇时指令逐字不变。
_INCOMPLETE_DIRECTIVE = (
    "对话里标注「回复未完成」的助手发言是被停止或打断的残篇：只概括它实际说出的部分，"
    "并保留它没有说完这一事实，不要写成助手已经完整回答。"
)

# 幂等身份的命名空间锚（UUIDv5 摘要输入 = 本锚 + 会话 + kept_until + 摘要正文）
_COMPRESS_ID_NAMESPACE = "lz51-context-compressed"


def _rolling_tokens(folded) -> int:
    """滚动段 token 粗估：非 summary 条目 content 字符数合计 // 2
    （预算制同源口径， 契约注释字面）。既有摘要条目不计入——摘要已被
    消费进滚动段语义，重复计入会令压缩后再触发（摘要豁免锚）。"""
    total = 0
    for entry in getattr(folded, "messages", None) or []:
        if getattr(entry, "kind", None) == "summary":
            continue
        content = getattr(entry, "content", None)
        if isinstance(content, str):
            total += len(content)
    return total // 2


def _is_incomplete_reply(entry) -> bool:
    """被停止/中断落账的 assistant 残篇（折叠态条目 incomplete=True）。"""
    return getattr(entry, "role", None) == "assistant" and bool(
        getattr(entry, "incomplete", False)
    )


def _render_candidate(entry) -> str:
    """候选段渲染（摘要调用的 user 载体）：对话条目按 role 前缀（未完成回复换成带
    标记的 assistant 标签）、工具往返整体一条（kind="tool" 的 content 已是折叠层
    渲染文本）。"""
    if getattr(entry, "kind", None) == "tool":
        return f"[tool] {entry.content}"
    if _is_incomplete_reply(entry):
        return f"[{_INCOMPLETE_ROLE_LABEL}] {entry.content}"
    role = str(getattr(entry, "role", None) or "message")
    return f"[{role}] {entry.content}"


def _compress_event_id(session_id, kept_until: str, summary_ref: str) -> str:
    """压缩事件的确定身份（幂等语义，见模块 docstring）：同会话同边界同摘要
    ⇒ 同 event_id。UUIDv5（SHA-1 命名空间摘要）对同内容确定、对不同内容
    实际唯一； 的「前缀 + UUIDv7」在本事件类型上让位于幂等键语义
    （version 位 = 5——确定性重放身份优先于时间有序性，时间语义由 ts 承载）。"""
    name = "|".join(
        (_COMPRESS_ID_NAMESPACE, str(session_id), str(kept_until), str(summary_ref))
    )
    return "evt_" + str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _compress_event_ts() -> str:
    """压缩事件的因果时刻（日粒度锚，见模块 docstring）：北京时区当日零点。
    同日重复压缩 ⇒ 同 ts ⇒ 同 content_hash ⇒ 事件库唯一约束拒绝重复写入。"""
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()


class ContextCompressor:
    """上下文压缩器（类名/模块位冻结； 实装）。

    构造依赖：llm = compress 角色客户端（鸭子面 chat(ctx) 异步迭代器——
    流式聚合消费形态；装配根共享实例，_pa_swap_client 热载经公开属性 llm 换入）。
    """

    def __init__(self, llm) -> None:
        self.llm = llm  # 公开属性：热载换入缝（main._pa_swap_client compress 分支）

    # ------------------------------------------------------------- 触发判定

    def due(self, folded) -> bool:
        """触发判定双支：滚动段粗估 > 阈值 → True。零 LLM 零落账
        （纯计算）；既有摘要条目豁免（_rolling_tokens）。"""
        return _rolling_tokens(folded) > _TRIGGER_TOKENS

    # ------------------------------------------------------------- 压缩落账

    async def compress(self, session_id, folded, append) -> bool:
        """压缩最旧段并落账：

        - 保留窗复用预算制原语：kept = folded.history_budget
          (_KEEP_RECENT_TOKENS) 的非 summary 连续后缀（stop 语义，tool 对为
          单条目 kind="tool" 天然不被切在中间）；degenerate 守卫——kept 空
          （单条超窗）时最新一条恒保留不入摘要；
        - 候选段 = 非 summary 且不在 kept 的条目；候选空 → False（取段在前
          摘要在后，零 LLM）；
        - 摘要 = compress 角色 LLM 流式聚合（chat(ctx) 消费 delta 拼接 strip；
          ctx = 本单元极简组装，不经 ContextBuilder）；异常/空摘要
          → False 不落账（fail-open）；
        - 落账 = new_event("context_compressed", …) 换装确定身份后经 append
          写边界（校验/哈希链/唯一约束全量生效；DuplicateEventError 同归
          False——幂等语义见模块 docstring）；append 成功后自调 folded.apply
          （自包含应用：摘要入位最前 + ts<kept_until 出窗，本轮 ctx
          恒含摘要）→ True。
        """
        entries = [m for m in getattr(folded, "messages", None) or []
                   if getattr(m, "kind", None) != "summary"]
        if not entries:
            return False  # 无原文素材（候选段空的退化前置形态）
        kept = [m for m in folded.history_budget(_KEEP_RECENT_TOKENS)
                if getattr(m, "kind", None) != "summary"]
        if not kept:
            kept = [entries[-1]] # degenerate 守卫：最新一条恒保留
        kept_ids = {id(m) for m in kept}
        candidates = [m for m in entries if id(m) not in kept_ids]
        if not candidates:
            return False # 候选段空：零 LLM 零落账
        kept_until = kept[0].ts
        rendered = "\n".join(_render_candidate(m) for m in candidates)
        system = _SUMMARY_DIRECTIVE
        if any(_is_incomplete_reply(m) for m in candidates):
            system = f"{_SUMMARY_DIRECTIVE}\n{_INCOMPLETE_DIRECTIVE}"
        ctx = SemanticContext(
            system=system,
            history=[
                folded_unit.FoldedMessage(
                    kind="message", content=rendered, ts=kept_until, role="user",
                )
            ],
            injected=[],
            tools=[],
            current=None,
        )
        deltas: list[str] = []
        try:
            async for chunk in self.llm.chat(ctx):
                delta = getattr(chunk, "delta", None)
                if isinstance(delta, str) and delta:
                    deltas.append(delta)
        except Exception as exc:  # noqa: BLE001 — LLM 异常面不设限（fail-open）
            logger.bind(session_id=str(session_id or "") or None).warning(
                "上下文压缩 LLM 调用失败（fail-open，不落账不应用）：{!r}", exc
            )
            return False
        summary = "".join(deltas).strip()
        if not summary:
            logger.bind(session_id=str(session_id or "") or None).info(
                "上下文压缩摘要为空（fail-open，不落账不应用）"
            )
            return False
        base = new_event(
            "context_compressed", session_id,
            kept_until=kept_until, summary_ref=summary,
        )
        # 确定身份换装（幂等语义，模块 docstring）：payload 原样、type/session
        # 原样，仅 event_id/ts 换为内容派生值（写边界校验/去重/链式全量生效）。
        event = Event(
            event_id=_compress_event_id(session_id, kept_until, summary),
            ts=_compress_event_ts(),
            version=base.version,
            type=base.type,
            session_id=base.session_id,
            payload=base.payload,
        )
        try:
            await append(event)
        except Exception as exc:  # noqa: BLE001 — 写边界失败面（含唯一约束冲突）
            logger.bind(session_id=str(session_id or "") or None).warning(
                "上下文压缩落账被拒（fail-open，不落账不应用——同内容重复写入/"
                "写边界校验归此通道）：{!r}", exc,
            )
            return False
        folded.apply(event) # 自包含应用：摘要入位最前 + 出窗即生效
        logger.bind(session_id=str(session_id or "") or None,
                    event_id=event.event_id).info(
            "上下文压缩已落账：kept_until={}（候选 {} 条 → 摘要 {} 字）",
            kept_until, len(candidates), len(summary),
        )
        return True
