"""knowledge/summary.py —— 中档资料摘要的模型生成（A8，默认关闭）。

我是：上传后后台改写待注入摘要的异步精炼器——复用现有 `compress` 角色（装配根
按既有角色回退链构造的 LLM 客户端），失败/超时/空结果自动降级为规则摘要。
我不是：入库路由（归 KnowledgeBase.ingest）、待注入态存储（归 KnowledgeBase）、
上传接口（归 adapters/web）。本模块不 import 任何 provider 实现，只依赖
`chat(ctx)` 异步流鸭子面。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from loguru import logger

# 送入模型的资料正文上限（字符）：中档资料最长接近 large_tier_min_chars（20K），
# 截断到 12K 控制单次成本；摘要本身另有 summary_max_chars 上限。
MAX_INPUT_CHARS = 12_000

# 单次摘要墙钟护栏（秒）；到点放弃 = 保留规则摘要（不阻塞上传返回）。
DEFAULT_TIMEOUT_S = 20.0


class ModelSummaryRefiner:
    """中档资料摘要精炼器：`await refine(title, text)` → 摘要文本 | None。"""

    def __init__(self, llm, *, timeout_s: float = DEFAULT_TIMEOUT_S,
                 max_input_chars: int = MAX_INPUT_CHARS) -> None:
        self._llm = llm
        self._timeout_s = max(1.0, float(timeout_s))
        self._max_input_chars = max(200, int(max_input_chars))

    async def refine(self, title: str, text: str) -> str | None:
        """生成资料摘要；模型缺席/异常/超时/空输出一律 None（调用方保留规则摘要）。"""
        if self._llm is None:
            return None
        body = str(text or "").strip()
        if not body:
            return None
        prompt = (
            f"标题：{str(title or '').strip() or '未命名资料'}\n\n"
            f"正文：\n{body[: self._max_input_chars]}"
        )
        ctx = SimpleNamespace(
            system=(
                "【资料摘要】你在为个人知识库生成资料摘要，供之后的对话快速参考。"
                "只输出摘要正文，不要寒暄、不要解释过程。格式：第一行「【资料】标题」，"
                "随后每节一行「- 节标题：一句话要点」；没有明显分节时按主题归纳 3–6 行。"
                "忠实于原文，不要编造原文没有的信息。"
            ),
            history=[],
            injected=[],
            tools=[],
            current=_user_event(prompt),
        )
        parts: list[str] = []
        try:
            async with asyncio.timeout(self._timeout_s):
                async for chunk in self._llm.chat(ctx):
                    delta = getattr(chunk, "delta", None)
                    if isinstance(delta, str) and delta:
                        parts.append(delta)
        except TimeoutError:
            logger.warning("模型摘要超时（{}s，保留规则摘要）", self._timeout_s)
            return None
        except Exception as exc:  # noqa: BLE001 — 摘要失败自动降级
            logger.warning("模型摘要生成失败（保留规则摘要）：{!r}", exc)
            return None
        out = "".join(parts).strip()
        return out or None


def _user_event(text: str):
    """最小 user 事件鸭子面（translate 只读 payload.content / role）。"""
    return SimpleNamespace(
        type="message", session_id=None,
        payload={"role": "user", "content": text},
    )


__all__ = ["ModelSummaryRefiner", "MAX_INPUT_CHARS", "DEFAULT_TIMEOUT_S"]
