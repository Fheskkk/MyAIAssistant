"""形象表情/动作工具（tools/avatar_tools.py）行为基线。

冻结的契约：无能力不注册（模型不可见）；只注册有对应 kind 的工具；名字精确匹配、
kind 校验、supported 校验；服务端节流（表情 ≥1000ms、动作 ≥400ms）；无连接返回
「当前没有能显示形象的桌面端」；成功文案只说「已下发」。
"""

from __future__ import annotations

import asyncio

import pytest

from src.tools import avatar_tools
from src.tools.registry import REGISTRY, ToolFailed

AVATAR_ID = "hiyori"


def _expression(name: str, *, supported: bool = True, capability_id: str | None = None) -> dict:
    return {
        "id": capability_id or f"exp:{name}",
        "kind": "expression_toggle",
        "name": name,
        "source": "model3",
        "file": f"expressions/{name}.exp3.json",
        "supported": supported,
    }


def _motion(name: str, *, supported: bool = True, index: int = 0) -> dict:
    return {
        "id": f"motion:Idle:{index}",
        "kind": "action",
        "name": name,
        "source": "model3",
        "group": "Idle",
        "index": index,
        "file": f"motions/{name}.motion3.json",
        "supported": supported,
    }


class FakeDispatcher:
    """下发面鸭子面：记录调用，返回是否送达。"""

    def __init__(self, delivered: bool = True) -> None:
        self.delivered = delivered
        self.calls: list[dict] = []

    async def __call__(self, session_id, *, avatar_id, action, capability_id, fade_ms):
        self.calls.append(
            {
                "session_id": session_id,
                "avatar_id": avatar_id,
                "action": action,
                "capability_id": capability_id,
                "fade_ms": fade_ms,
            }
        )
        return self.delivered


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _clean_registry():
    avatar_tools.deactivate_avatar_tools()
    yield
    avatar_tools.deactivate_avatar_tools()
    avatar_tools._SLOT["clock"] = avatar_tools.time.monotonic


def _activate(capabilities, dispatcher=None, clock=None):
    dispatcher = dispatcher or FakeDispatcher()
    avatar_tools.activate_avatar_tools(
        lambda: (AVATAR_ID, list(capabilities)), dispatcher
    )
    if clock is not None:
        avatar_tools._SLOT["clock"] = clock
    return dispatcher


def test_no_capabilities_registers_nothing():
    _activate([])

    for name in avatar_tools.TOOL_NAMES:
        assert name not in REGISTRY


def test_only_expression_capabilities_register_expression_and_clear():
    _activate([_expression("微笑")])

    assert avatar_tools.TOOL_SET_EXPRESSION in REGISTRY
    assert avatar_tools.TOOL_CLEAR_EXPRESSION in REGISTRY
    assert avatar_tools.TOOL_PLAY_MOTION not in REGISTRY


def test_only_action_capabilities_register_motion_only():
    _activate([_motion("Idle 1")])

    assert avatar_tools.TOOL_PLAY_MOTION in REGISTRY
    assert avatar_tools.TOOL_SET_EXPRESSION not in REGISTRY
    assert avatar_tools.TOOL_CLEAR_EXPRESSION not in REGISTRY


def test_clear_only_capability_registers_clear():
    _activate([{
        "id": "vts:clear-expressions",
        "kind": "clear_expressions",
        "name": "清除全部表情",
        "supported": True,
    }])

    assert avatar_tools.TOOL_CLEAR_EXPRESSION in REGISTRY
    assert avatar_tools.TOOL_SET_EXPRESSION not in REGISTRY


def test_supported_false_capabilities_do_not_register_tools():
    _activate([_expression("冷汗", supported=False), _motion("挥手", supported=False)])

    assert avatar_tools.TOOL_SET_EXPRESSION not in REGISTRY
    assert avatar_tools.TOOL_PLAY_MOTION not in REGISTRY
    # 表情项存在（虽不支持）→ 清除仍可用（客户端 clearExpressions 恒可用）
    assert avatar_tools.TOOL_CLEAR_EXPRESSION in REGISTRY


def test_schema_enum_lists_names_and_degrades_when_too_many():
    _activate([_expression("微笑"), _motion("Idle 1")])

    expression_schema = REGISTRY[avatar_tools.TOOL_SET_EXPRESSION].schema
    assert expression_schema.parameters["properties"]["name"]["enum"] == ["微笑"]
    motion_schema = REGISTRY[avatar_tools.TOOL_PLAY_MOTION].schema
    assert motion_schema.parameters["properties"]["name"]["enum"] == ["Idle 1"]

    many = [_expression(f"e{index}") for index in range(40)]
    _activate(many)
    schema = REGISTRY[avatar_tools.TOOL_SET_EXPRESSION].schema
    assert "enum" not in schema.parameters["properties"]["name"]
    assert "e0" in schema.description


def test_set_expression_dispatches_expression_on():
    dispatcher = _activate([_expression("微笑")])

    text = asyncio.run(avatar_tools.avatar_set_expression("微笑"))

    assert text == "已下发：表情「微笑」"
    assert dispatcher.calls == [{
        "session_id": None,
        "avatar_id": AVATAR_ID,
        "action": "expression_on",
        "capability_id": "exp:微笑",
        "fade_ms": avatar_tools.FADE_MS,
    }]


def test_play_motion_dispatches_motion():
    dispatcher = _activate([_motion("Idle 2", index=1)])

    text = asyncio.run(avatar_tools.avatar_play_motion("Idle 2"))

    assert text == "已下发：动作「Idle 2」"
    assert dispatcher.calls[0]["action"] == "motion"
    assert dispatcher.calls[0]["capability_id"] == "motion:Idle:1"


def test_clear_expression_dispatches_without_capability_id():
    dispatcher = _activate([_expression("微笑")])

    text = asyncio.run(avatar_tools.avatar_clear_expression())

    assert text == "已下发：清除表情"
    assert dispatcher.calls[0]["action"] == "clear_expressions"
    assert dispatcher.calls[0]["capability_id"] is None


def test_unknown_name_lists_available_names():
    _activate([_expression("微笑")])

    with pytest.raises(ToolFailed) as excinfo:
        asyncio.run(avatar_tools.avatar_set_expression("生气"))

    assert "没有叫「生气」的表情" in str(excinfo.value)
    assert "微笑" in str(excinfo.value)


def test_wrong_kind_is_refused():
    _activate([_expression("微笑"), _motion("挥手")])

    with pytest.raises(ToolFailed) as excinfo:
        asyncio.run(avatar_tools.avatar_play_motion("微笑"))

    assert "不是动作" in str(excinfo.value)


def test_unsupported_capability_is_refused():
    _activate([_expression("冷汗", supported=False)])

    with pytest.raises(ToolFailed) as excinfo:
        asyncio.run(avatar_tools.avatar_set_expression("冷汗"))

    assert "不支持" in str(excinfo.value)


def test_expression_throttle_blocks_within_one_second():
    clock = Clock()
    dispatcher = _activate([_expression("微笑"), _expression("惊讶")], clock=clock)

    asyncio.run(avatar_tools.avatar_set_expression("微笑"))
    clock.advance(0.5)
    with pytest.raises(ToolFailed) as excinfo:
        asyncio.run(avatar_tools.avatar_set_expression("惊讶"))
    assert "等一下" in str(excinfo.value)
    assert len(dispatcher.calls) == 1

    clock.advance(0.6)
    asyncio.run(avatar_tools.avatar_set_expression("惊讶"))
    assert len(dispatcher.calls) == 2


def test_motion_throttle_uses_four_hundred_ms():
    clock = Clock()
    _activate([_motion("Idle 1"), _motion("Idle 2", index=1)], clock=clock)

    asyncio.run(avatar_tools.avatar_play_motion("Idle 1"))
    clock.advance(0.3)
    with pytest.raises(ToolFailed):
        asyncio.run(avatar_tools.avatar_play_motion("Idle 2"))
    clock.advance(0.2)
    asyncio.run(avatar_tools.avatar_play_motion("Idle 2"))


def test_no_connection_is_reported_honestly():
    _activate([_expression("微笑")], dispatcher=FakeDispatcher(delivered=False))

    with pytest.raises(ToolFailed) as excinfo:
        asyncio.run(avatar_tools.avatar_set_expression("微笑"))

    assert "当前没有能显示形象的桌面端" in str(excinfo.value)


def test_capabilities_are_reread_each_call():
    capabilities = [_expression("微笑")]
    dispatcher = FakeDispatcher()
    avatar_tools.activate_avatar_tools(
        lambda: (AVATAR_ID, list(capabilities)), dispatcher
    )

    asyncio.run(avatar_tools.avatar_set_expression("微笑"))
    capabilities.clear()  # 模拟形象被切换：能力清单变为空

    with pytest.raises(ToolFailed):
        asyncio.run(avatar_tools.avatar_play_motion("微笑"))


def test_deactivate_removes_all_tools():
    _activate([_expression("微笑"), _motion("Idle 1")])

    avatar_tools.deactivate_avatar_tools()

    for name in avatar_tools.TOOL_NAMES:
        assert name not in REGISTRY


class _RecordingStorage:
    """只记录落账事件的存储替身（ToolExecutor 构造与执行用）。"""

    def __init__(self, root) -> None:
        self.root = root
        self.events: list = []

    async def append(self, event) -> None:
        self.events.append(event)


def test_main_dialogue_exposes_and_allows_avatar_tools(monkeypatch, tmp_path):
    """主对话模型能看到并调用形象表情/动作工具（此前不在主对话工具清单里，模型看不见）。"""
    from src.main import _dialogue_tool_whitelist
    from src.tools import builtin
    from src.tools.registry import ToolExecutor

    monkeypatch.setattr(builtin, "_RUNTIME", dict(builtin._RUNTIME))
    dispatcher = _activate([_expression("微笑"), _motion("Idle 1")])
    executor = ToolExecutor(
        _RecordingStorage(tmp_path), whitelist=_dialogue_tool_whitelist()
    )

    names = {schema.name for schema in executor.render_schemas()}
    assert set(avatar_tools.TOOL_NAMES) <= names

    motion = asyncio.run(executor.execute(
        "call_motion", avatar_tools.TOOL_PLAY_MOTION, {"name": "Idle 1"}, "timeline"))
    assert motion.payload["ok"] is True, motion.payload["result"]
    assert motion.payload["result"] == "已下发：动作「Idle 1」"

    expression = asyncio.run(executor.execute(
        "call_expression", avatar_tools.TOOL_SET_EXPRESSION, {"name": "微笑"}, "timeline"))
    assert expression.payload["ok"] is True, expression.payload["result"]
    assert expression.payload["result"] == "已下发：表情「微笑」"
    assert [call["action"] for call in dispatcher.calls] == ["motion", "expression_on"]
