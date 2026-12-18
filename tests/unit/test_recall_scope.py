"""对话原文库摄取范围：只收用户实际可见的 user/assistant 消息正文。"""

from __future__ import annotations

import pytest

from src.events import Event
from src.recall.scope import visible_text


def _event(type_: str = "message", *, session_id="ses_a", **payload) -> Event:
    return Event(
        event_id="evt_x", ts="2026-12-13T10:00:00+08:00", version=1,
        type=type_, session_id=session_id, payload=dict(payload),
    )


def _message(role: str, content, **extra) -> Event:
    return _event(role=role, content=content, channel="web", **extra)


def test_user_and_assistant_messages_are_kept_verbatim():
    assert visible_text(_message("user", "你好")) == "你好"
    assert visible_text(_message("assistant", "你好呀", model="fake")) == "你好呀"


def test_content_is_returned_without_stripping():
    raw = "  首行缩进\n\n正文末尾有空行\n\n"
    assert visible_text(_message("user", raw)) == raw


def test_execution_failed_reply_is_excluded():
    event = _message("assistant", "【系统提示】模型调用失败", model="fake", execution_failed=True)
    assert visible_text(event) is None
    # 即便文案不带前缀，只要标了失败就不是用户该回忆的内容
    assert visible_text(_message("assistant", "出错了", model="fake", execution_failed=True)) is None


def test_system_notice_fallback_is_excluded():
    event = _message("assistant", "工具调用已达上限", model="fake", system_notice="tool_cap_fallback")
    assert visible_text(event) is None


def test_empty_system_notice_does_not_exclude():
    assert visible_text(_message("assistant", "正常回复", model="fake", system_notice="")) == "正常回复"
    assert visible_text(_message("assistant", "正常回复", model="fake", system_notice=None)) == "正常回复"


@pytest.mark.parametrize("content", ["", " ", "\n\t  \n", "　　"])
def test_blank_content_is_excluded(content):
    assert visible_text(_message("user", content)) is None
    assert visible_text(_message("assistant", content, model="fake")) is None


@pytest.mark.parametrize("content", [None, 123, ["你好"], {"text": "你好"}])
def test_non_string_content_is_excluded(content):
    assert visible_text(_message("user", content)) is None


@pytest.mark.parametrize("role", ["system", "tool", "", None, ["user"]])
def test_other_roles_are_excluded(role):
    assert visible_text(_message(role, "有正文")) is None


@pytest.mark.parametrize("type_,payload", [
    ("tool_call", {"call_id": "call_1", "tool_name": "web_search", "args": {}}),
    ("tool_result", {"call_id": "call_1", "ok": True, "result": "搜索结果"}),
    ("turn_execution", {"turn_ref": "evt_a", "execution_ref": "evt_b", "state": "completed",
                        "owner_ref": "evt_b", "reason": None, "evidence_event_ids": [],
                        "recovery_of": None}),
    ("context_compressed", {"kept_until": "evt_a", "summary_ref": "evt_s"}),
    # 即使别的类型碰巧带着 role/content 字段，也不是消息
    ("reminder", {"role": "assistant", "content": "该喝水了", "fire_at": "x", "text": "x",
                  "context": {}, "intention_ref": "int_water"}),
])
def test_non_message_events_are_excluded(type_, payload):
    assert visible_text(_event(type_, **payload)) is None


def test_proactive_message_without_session_is_kept():
    event = _message("assistant", "好久没聊了，最近怎么样？", model="fake",
                     proactive=True)
    event.session_id = None
    assert visible_text(event) == "好久没聊了，最近怎么样？"


def test_incomplete_assistant_reply_is_kept_not_excluded():
    """未完成回复（incomplete=True）是真实的 AI 回答，不是系统兜底文案：
    不得与 system_notice / execution_failed 混淆而被排除。"""
    event = _message("assistant", "部分", model="fake", incomplete=True)
    assert visible_text(event) == "部分"


def test_delivery_and_channel_messages_are_kept():
    for channel in ("web", "telegram", "relay"):
        event = _event(role="assistant", content=f"来自 {channel} 的回复", channel=channel,
                       model="fake")
        assert visible_text(event) == f"来自 {channel} 的回复"


def test_image_and_voice_message_text_is_kept_as_stored():
    # 图片是带标记的描述，语音是转写文本：按事件里保存的正文收录
    assert visible_text(_message("user", "[图片] 一只趴着的橘猫", assets=["ast_" + "a" * 32],
                                 asset_kind="image")) == "[图片] 一只趴着的橘猫"
    assert visible_text(_message("user", "今天天气不错", assets=["ast_" + "b" * 32])) == "今天天气不错"
