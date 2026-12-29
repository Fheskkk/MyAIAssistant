"""空配置下灵魂演化不刷 ERROR：未配置对话模型时安静跳过本轮。

首次安装允许没有对话模型，装配根给 soul_refine 注入未配置占位客户端。
周期驱动（每小时 / 03:33）不应把占位调用当成代码异常记录 ERROR + 调用栈；
每段未配置期只记一条 INFO，后续降到 DEBUG。
"""

from __future__ import annotations

import asyncio
import contextlib

from loguru import logger

from src.llm.providers import UnconfiguredChatClient
from src.soul.refine import SoulRefiner
from src.storage import governance as durable
from tests._memory_event_store import MemoryEventStore
from tests.unit.test_soul_refine_per_diary import _root


@contextlib.contextmanager
def _captured_infos():
    records: list[dict] = []
    sink = logger.add(lambda message: records.append(message.record), level="INFO")
    try:
        yield records
    finally:
        logger.remove(sink)


def _refiner(tmp_path) -> SoulRefiner:
    root = _root(tmp_path)
    return SoulRefiner(
        MemoryEventStore(root),
        UnconfiguredChatClient("chat", "未绑定对话模型（roles.chat 缺席）"),
        tmp_path / "diary",
    )


def test_unconfigured_chat_skips_rounds_with_one_info_and_no_error(tmp_path):
    refiner = _refiner(tmp_path)

    with _captured_infos() as records:
        first = asyncio.run(refiner.refine())
        second = asyncio.run(refiner.refine())  # 模拟下一个周期窗口

    assert first == 0
    assert second == 0
    errors = [r for r in records if r["level"].name == "ERROR"]
    skips = [r for r in records if "对话模型未配置" in str(r["message"])]
    assert errors == []
    assert len(skips) == 1, [str(r["message"]) for r in skips]
    assert skips[0]["level"].name == "INFO"

    ledger = durable.read_state(tmp_path / "data", "soul_consumption")
    assert ledger.get("status") not in ("failed", "needs_review")


def test_skip_log_is_rearmed_after_model_is_configured(tmp_path):
    refiner = _refiner(tmp_path)
    asyncio.run(refiner.refine())
    assert refiner._unconfigured_skip_logged is True

    # 热载换入真实客户端后，下一次运行会重新武装「未配置」提示
    class _NoopLLM:
        model = "fake"
        unconfigured = False

        async def chat(self, _ctx):
            yield type("Chunk", (), {"delta": ""})()

    refiner._llm = _NoopLLM()
    asyncio.run(refiner.refine())

    assert refiner._unconfigured_skip_logged is False


def test_unconfigured_review_model_skips_round_without_failing_or_parking_diaries(tmp_path):
    """复核模型没配好时安静跳过本轮（不读日记、不计失败、不搁置）；配好后下一轮正常读。"""
    from src.diary.service import DiaryService
    from tests.unit.test_soul_refine_per_diary import FakeLLM, FakeReviewLLM, _no_change

    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save("2026-12-03", "# 12-03\n\n今天很开心。\n")
    llm = FakeLLM(_no_change)
    review = UnconfiguredChatClient("soul_review", "未绑定复核模型")
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=review)

    with _captured_infos() as records:
        assert asyncio.run(refiner.refine()) == 0

    assert llm.calls == []
    assert any("复核模型未配置" in str(r["message"]) for r in records)
    assert svc.read("2026-12-03")["ai_status"] == "unread"
    consumption = durable.read_state(root, "soul_consumption")
    assert consumption.get("status") not in ("failed", "needs_review")

    refiner._llm_review = FakeReviewLLM()
    assert asyncio.run(refiner.refine()) == 0
    assert len(llm.calls) == 1
    assert svc.read("2026-12-03")["ai_status"] == "read"
