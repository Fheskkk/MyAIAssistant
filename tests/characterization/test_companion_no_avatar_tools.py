"""characterization：没有形象/没有能力时，旧路径逐字节等价。

冻结的行为：未激活形象或形象没有表情/动作能力 → 不注册任何 avatar_* 工具（模型
可见 schema 与变更前一致）；一轮普通回复的帧序仍是 chunk* → emotion → done，不
新增任何帧。只用合成数据 + tmp_path；不联网、不依赖 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import json

from src.adapters.web import WebAdapter, ws_contract
from src.storage.assets import AssetStore
from src.tools import avatar_tools
from src.tools.registry import REGISTRY
from tests._memory_event_store import MemoryEventStore

SID = "ses_char_avatar"


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


def _adapter(tmp_path) -> WebAdapter:
    root = tmp_path / "data"
    root.mkdir(exist_ok=True)
    return WebAdapter(MemoryEventStore(root), asyncio.Queue(),
                      asset_store=AssetStore(tmp_path / "assets"))


def _chunk(delta: str):
    return type("Chunk", (), {"delta": delta, "call": None, "citations": None})()


def test_no_capabilities_registers_no_avatar_tools():
    before = set(REGISTRY)
    try:
        avatar_tools.activate_avatar_tools(lambda: ("", []), object())
        assert set(REGISTRY) == before
    finally:
        avatar_tools.deactivate_avatar_tools()
    assert set(REGISTRY) == before


def test_plain_turn_frames_are_unchanged(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(SID, ws)
    adapter._pending_emotion[SID] = "happy"

    async def scenario():
        await adapter.render(_chunk("你好"), SID)
        await adapter.flush(SID)

    asyncio.run(scenario())

    assert [frame["type"] for frame in ws.sent] == ["chunk", "emotion", "done"]
    assert ws.sent[1] == {"type": "emotion", "session_id": SID, "label": "happy"}
    for frame in ws.sent:
        assert ws_contract.frame_spec_errors(frame) == []
