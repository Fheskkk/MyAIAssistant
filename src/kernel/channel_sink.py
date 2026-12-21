"""kernel/channel_sink.py —— 渠道交付面：渲染路由 + 本轮锚点账 + 集中回执。

我是：注册表渲染（渠道 → 消费者）、生成完成冲刷（flush 检查点）、delivery 回执
的唯一写者。我不是：认知循环（kernel 对话轮）、主动开口判定（proactive_ring）。
本模块只做协议转换，不 import 任何具体感官实现——消费者是注入的鸭子面。

锚点账（事件锚点主口径）：session_id → 本轮 assistant 事件 event_id。写入方：
- 对话轮收尾（kernel）置位本轮回复；
- 主动消息发布（proactive_ring.ProactivePublisher）置位 None（系统级会话键）。
读取方：集中回执（本模块）与 self 模式适配器（kernel.round_assistant_event_id）。
"""

from __future__ import annotations

import inspect
from typing import Any

from loguru import logger

from src.events import new_event
from src.kernel import channel_caps


class ChannelSink:
    """渠道交付面（注册表、锚点账、回执）。构造注入 renderer 与 storage。"""

    def __init__(self, storage, renderer) -> None:
        self._storage = storage
        self._renderer = renderer
        # 多渠道渲染注册表（CapabilityRegistry：注册读能力表校验，读后封存）。
        self.registry = channel_caps.CapabilityRegistry()
        # 本轮 assistant 事件锚点账（session_id → event_id；None = 系统级会话）。
        self.anchors: dict[str | None, str] = {}

    # ------------------------------------------------------------- 锚点账

    def set_anchor(self, session_id: str | None, event_id: str | None) -> None:
        if event_id:
            self.anchors[session_id] = event_id
        else:
            self.anchors.pop(session_id, None)

    def anchor(self, session_id: str | None) -> str | None:
        return self.anchors.get(session_id)

    # --------------------------------------------------------- 渲染路由

    @staticmethod
    def annotate(chunk, channel: str | None, session_id: str | None) -> None:
        """chunk 附着路由事实（session_id/channel）——注册表消费者按事件归属
        分发（chunk 按事件 session 的 channel 字段路由）。
        chunk 形态不可写（frozen 等）时静默容忍（渲染面不因注解失败中断）。"""
        try:
            chunk.session_id = session_id
            chunk.channel = channel
        except (AttributeError, TypeError):
            pass

    @staticmethod
    def attach_citations(chunk, citations) -> None:
        """chunk 附着本轮引用 DTO（鸭子面）。

        引用与正文分离：只挂独立字段，web 消费者按帧下发（其他消费者零感知）；
        chunk 不可写时静默容忍（引用是展示增强面，不阻断回答）。
        """
        try:
            chunk.citations = list(citations or [])
        except (AttributeError, TypeError):
            pass

    async def render_via(self, consumer, chunk) -> None:
        """单渠道交付：注册表消费者优先，缺席回退缺省 renderer（构造注入，
        可为 None = 无缺省渲染静默丢弃）；同步/异步 render 返回皆容忍。"""
        if consumer is None:
            if self._renderer is None:
                return
            result = self._renderer.render(chunk)
        else:
            result = consumer.render(chunk)
        if inspect.isawaitable(result):
            await result

    async def flush_via(self, consumer, session_id: str | None):
        """生成完成信号：一轮流收尾后冲刷渠道缓冲——真实 provider 的
        流尾没有终结 chunk（SSE 正常结束即止），卡片"生成完成后一次发出"由
        此保证；无 flush 缝的消费者为 noop。 flush 兼任投递
        检查点（web 零连接抛错）——失败上抛由调用方定夺（不落回执）。
        返回值透传播放器 flush() 的结果（web = 本轮已投递资产引用列表；
        其余渠道 None）——调用方只作 delivery 可选载荷，不解释业务语义。"""
        if consumer is None:
            return None
        flush = getattr(consumer, "flush", None)
        if not callable(flush):
            return None
        result = flush(session_id)
        if inspect.isawaitable(result):
            result = await result
        return result

    # --------------------------------------------------------- 集中回执

    def receipt_mode(self, channel: str) -> str:
        """渠道回执写者模式查询（鸭子面）：注册表的 delivery_receipt(channel)
        能力缝（CapabilityRegistry）；形态缺席/查询失败 = 'none'（豁免方向——
        回执分派失败不炸渲染环；注册校验从严、回执查询从宽）。"""
        getter = getattr(self.registry, "delivery_receipt", None)
        if not callable(getter):
            return "none"
        try:
            mode = getter(channel)
        except Exception as exc:  # noqa: BLE001 — 能力查询失败面不设限（豁免）
            logger.warning("渠道能力查询失败（按豁免处理，不落集中回执）：{}", exc)
            return "none"
        return mode if mode in ("self", "kernel", "none") else "none"

    async def emit_kernel_receipt(self, channel: str, session_id: str | None,
                                  delivered: bool, media_assets: Any = None) -> None:
        """集中回执（接口契约）：对 delivery_receipt=
        kernel 的已注册渠道 append delivery——message_id = 本轮 assistant 事件的
        event_id（事件锚点主口径），channel = 渠道名，card_id = ""（无平台卡片
        形态；platform_message_id 可选键为 self 模式渠道预留）。

        四道门（缺一不落）：
        - flush 成功（delivered）——投递失败不落回执（未送达不是事实）；
        - 渠道在注册表——未注册渠道（含注册表为空）零回执；
        - 能力表声明 delivery_receipt=kernel——self 模式归适配器自写（平台 id
          只有发送方拿得到），none 声明豁免；
        - 本轮 assistant 事件已落账（锚点在场）——流中断轮无锚点事件即无回执
          （语义自洽：回执时点 = flush 成功，无锚点即无回执）。

        每轮恰一条（flush 一次 = 一条回执；锚点在轮起点清位，重复冲刷不重复
        落账）。回执只落盘不入信箱（自产事件铁律延伸）；落盘失败降级留
        日志（回执是事后留痕，不阻塞主循环——意图视图刷新同款降级口径）。
        """
        if not delivered or channel not in self.registry:
            return
        if self.receipt_mode(channel) != "kernel":
            return
        anchor = self.anchors.get(session_id)
        if not anchor:
            return  # 流中断/无 assistant 落账的轮次：无锚点即无回执
        payload = {
            "message_id": anchor,
            "channel": channel,
            "card_id": "",
        }
        if isinstance(media_assets, list) and media_assets:
            # 交付事实：该渠道本轮实际送达的资产引用（渲染产物本身不落事件，
            # 这里只留回放所需的引用；可选键）。
            payload["media_assets"] = media_assets
        receipt = new_event("delivery", session_id, **payload)
        try:
            await self._storage.append(receipt)  # 只落盘不入信箱
        except Exception as exc:  # noqa: BLE001 — 回执落盘失败面不设限（降级留痕）
            logger.bind(session_id=session_id, event_id=receipt.event_id).warning(
                "delivery 回执落盘失败（降级，不阻塞主循环）：{!r}", exc
            )
            return
        logger.bind(session_id=session_id, event_id=receipt.event_id).info(
            "delivery 回执已落账（channel={}，message_id=本轮 assistant 事件锚点）",
            channel,
        )
