"""WS 实时消息契约：黄金帧列表、必填字段、确认终态与出站帧校验。

只用合成数据；不读仓库 data/、不联网、不依赖 PostgreSQL。
契约文档：.agent/docs/notes/design/ws-protocol.md；常量唯一源：src/adapters/web/ws_contract.py。
"""

from __future__ import annotations

import json

import src.adapters.web as web_adapter
from src.adapters.web import ws_contract

# 契约文档 §2/§3 的黄金帧列表（改动必须同步文档与两端解析器）
GOLDEN_DOWNLINK_TYPES = {
    "chunk", "audio", "audio_chunk", "audio_done", "emotion", "done",
    "citations", "tool_result", "run_state", "command",
    "confirm_request", "confirm_result",
    "user_message", "asr_partial", "asr_discarded", "user_activity",
    "avatar_action",
}

# 旧客户端已依赖的下行帧全集（加法演进红线：一个都不许删、不许改名）
LEGACY_DOWNLINK_TYPES = set(GOLDEN_DOWNLINK_TYPES)
GOLDEN_DOWNLINK_TYPES = LEGACY_DOWNLINK_TYPES | {"speech_notice", "intention_notice"}

GOLDEN_SHELL_TYPES = {"capture_request"}

VALID_FRAMES = [
    {"type": "chunk", "session_id": "ses_1", "delta": "你好"},
    {"type": "audio", "session_id": "ses_1", "asset_id": "ast_0123456789abcdef0123456789abcdef",
     "format": "wav", "seq": 0, "speech_id": "sp_1", "generation": 1},
    {"type": "audio_chunk", "session_id": "ses_1", "speech_id": "sp_1",
     "generation": 1, "seq": 0, "sample_rate": 24000, "channels": 1,
     "encoding": "pcm16"},
    {"type": "audio_done", "session_id": "ses_1", "speech_id": "sp_1",
     "generation": 1, "seq": 0},
    {"type": "emotion", "session_id": "ses_1", "label": "happy"},
    {"type": "done"},
    {"type": "citations", "session_id": "ses_1",
     "citations": [{"filename": "a.pdf", "location": "第 1 页"}]},
    {"type": "tool_result", "session_id": "ses_1", "call_id": "call_1",
     "tool_name": "generate_image",
     "assets": ["ast_0123456789abcdef0123456789abcdef"]},
    {"type": "run_state", "session_id": "ses_1", "turn_ref": "evt_1",
     "state": "completed"},
    {"type": "command", "session_id": "ses_1", "name": "ingest-status",
     "result_summary": "摄取状态：…", "args": {}},
    {"type": "confirm_request", "session_id": "ses_1", "id": "prop_1",
     "proposal_id": "prop_1", "scene": "dangerous_op",
     "question": "确认吗？", "options": ["确认", "取消"]},
    {"type": "confirm_result", "session_id": "ses_1", "id": "prop_1",
     "proposal_id": "prop_1", "status": "executed", "message": "已确认并执行。"},
    {"type": "user_message", "session_id": "ses_1", "event_id": "evt_1",
     "ts": "2026-12-20T19:20:00+08:00", "content": "你好", "channel": "web"},
    {"type": "asr_partial", "session_id": "ses_1", "text": "你"},
    {"type": "asr_discarded", "session_id": "ses_1"},
    {"type": "user_activity", "session_id": "ses_1",
     "interrupted_speech_id": "sp_1", "generation": 1},
    {"type": "avatar_action", "session_id": "ses_1", "request_id": "ava_1",
     "avatar_id": "hiyori", "action": "motion",
     "capability_id": "motion:Idle:1", "fade_ms": 300},
    {"type": "avatar_action", "session_id": "ses_1", "request_id": "ava_2",
     "avatar_id": "hiyori", "action": "clear_expressions", "fade_ms": 300},
    {"type": "capture_request", "request_id": "cap_1"},
    {"type": "speech_notice", "session_id": None, "kind": "tts",
     "code": "tts_auth_failed", "message": "语音播报失败：密钥无效"},
    {"type": "intention_notice", "session_id": "ses_1", "action": "created",
     "intention_id": "int_1", "title": "买牛奶", "horizon": "today",
     "due_at": "2026-12-28T18:00:00+08:00", "recur": "daily",
     "event_id": "evt_1", "ts": "2026-12-28T10:00:00+08:00"},
    {"type": "intention_notice", "session_id": "ses_1", "action": "cancelled",
     "intention_id": "int_1", "title": "买牛奶", "horizon": "today",
     "reason": "不需要了"},
]


def test_golden_frame_lists_match_contract():
    assert ws_contract.DOWNLINK_FRAME_TYPES == GOLDEN_DOWNLINK_TYPES
    assert ws_contract.SHELL_CONTROL_FRAME_TYPES == GOLDEN_SHELL_TYPES
    # 每个帧类型都有必填字段声明，且没有多余的幽灵条目
    assert set(ws_contract.FRAME_REQUIRED_FIELDS) == (
        GOLDEN_DOWNLINK_TYPES | GOLDEN_SHELL_TYPES
    )


def test_adapter_frame_constants_alias_contract():
    assert web_adapter._FRAME_KIND_CHUNK == ws_contract.FRAME_CHUNK
    assert web_adapter._FRAME_KIND_AUDIO == ws_contract.FRAME_AUDIO
    assert web_adapter._FRAME_KIND_AUDIO_CHUNK == ws_contract.FRAME_AUDIO_CHUNK
    assert web_adapter._FRAME_KIND_AUDIO_DONE == ws_contract.FRAME_AUDIO_DONE
    assert web_adapter._FRAME_KIND_EMOTION == ws_contract.FRAME_EMOTION
    assert web_adapter._FRAME_KIND_DONE == ws_contract.FRAME_DONE
    assert web_adapter._FRAME_KIND_CITATIONS == ws_contract.FRAME_CITATIONS
    assert web_adapter._FRAME_KIND_TOOL_RESULT == ws_contract.FRAME_TOOL_RESULT
    assert web_adapter._FRAME_KIND_RUN_STATE == ws_contract.FRAME_RUN_STATE
    assert web_adapter._FRAME_KIND_COMMAND == ws_contract.FRAME_COMMAND
    assert web_adapter._FRAME_KIND_CONFIRM_REQUEST == ws_contract.FRAME_CONFIRM_REQUEST
    assert web_adapter._FRAME_KIND_CONFIRM_RESULT == ws_contract.FRAME_CONFIRM_RESULT
    assert web_adapter._FRAME_KIND_USER_MESSAGE == ws_contract.FRAME_USER_MESSAGE
    assert web_adapter._FRAME_KIND_ASR_PARTIAL == ws_contract.FRAME_ASR_PARTIAL
    assert web_adapter._FRAME_KIND_ASR_DISCARDED == ws_contract.FRAME_ASR_DISCARDED
    assert web_adapter._FRAME_KIND_USER_ACTIVITY == ws_contract.FRAME_USER_ACTIVITY
    assert web_adapter._FRAME_KIND_AVATAR_ACTION == ws_contract.FRAME_AVATAR_ACTION
    assert web_adapter._FRAME_KIND_SPEECH_NOTICE == ws_contract.FRAME_SPEECH_NOTICE
    assert web_adapter._FRAME_KIND_INTENTION_NOTICE == ws_contract.FRAME_INTENTION_NOTICE
    assert tuple(web_adapter._CONFIRM_OPTIONS) == ws_contract.CONFIRM_REQUEST_OPTIONS


def test_valid_frames_have_no_spec_errors():
    for frame in VALID_FRAMES:
        assert ws_contract.frame_spec_errors(frame) == [], frame


def test_legacy_downlink_types_and_required_fields_are_preserved():
    """已发布客户端认识的帧类型与必填字段不因新增提示帧而减少或改名。"""
    assert LEGACY_DOWNLINK_TYPES <= ws_contract.DOWNLINK_FRAME_TYPES
    for frame_type in LEGACY_DOWNLINK_TYPES:
        assert frame_type in ws_contract.FRAME_REQUIRED_FIELDS


def test_speech_notice_frame_validation():
    """语音提示帧必须带 kind/code/message，kind 只认 asr / tts。"""
    good = {"type": "speech_notice", "session_id": None, "kind": "asr",
            "code": "asr_timeout", "message": "语音识别超时"}
    assert ws_contract.frame_spec_errors(good) == []
    assert ws_contract.frame_spec_errors({**good, "kind": "other"})
    assert ws_contract.frame_spec_errors({k: v for k, v in good.items() if k != "code"})
    assert ws_contract.frame_spec_errors({k: v for k, v in good.items() if k != "message"})


def test_intention_notice_frame_validation():
    """安排通知卡片帧必须带 action/intention_id/title/horizon，action 只认 created / cancelled。"""
    good = {"type": "intention_notice", "session_id": "ses_1", "action": "created",
            "intention_id": "int_1", "title": "买牛奶", "horizon": "today"}
    assert ws_contract.frame_spec_errors(good) == []
    assert ws_contract.frame_spec_errors({**good, "action": "updated"})
    for key in ("action", "intention_id", "title", "horizon"):
        assert ws_contract.frame_spec_errors({k: v for k, v in good.items() if k != key})
    assert ws_contract.INTENTION_NOTICE_ACTIONS == ("created", "cancelled")


def test_tool_call_is_not_a_contract_frame():
    """旧格式下线：tool_call 既不在常量里，也必须被校验器判违规。"""
    assert "tool_call" not in ws_contract.DOWNLINK_FRAME_TYPES
    assert "tool_call" not in ws_contract.FRAME_REQUIRED_FIELDS
    errors = ws_contract.frame_spec_errors(
        {"type": "tool_call", "id": "x", "name": "t", "args": {}})
    assert errors and "未登记" in errors[0]


def test_missing_required_field_and_bad_enums_are_reported():
    missing = dict(VALID_FRAMES[0])
    missing.pop("delta")
    assert "delta" in ws_contract.frame_spec_errors(missing)[0]

    bad_state = dict(VALID_FRAMES[8])
    bad_state["state"] = "running"
    assert any("run_state.state" in e for e in ws_contract.frame_spec_errors(bad_state))

    bad_confirm = dict(VALID_FRAMES[11])
    bad_confirm["status"] = "applied"
    assert any("confirm_result.status" in e
               for e in ws_contract.frame_spec_errors(bad_confirm))

    assert ws_contract.frame_spec_errors("nope")
    assert ws_contract.frame_spec_errors({"type": 1})


def test_avatar_action_requires_capability_except_clear():
    base = {"type": "avatar_action", "session_id": "ses_1", "request_id": "ava_1",
            "avatar_id": "hiyori", "fade_ms": 300}
    assert ws_contract.frame_spec_errors({**base, "action": "expression_on"})
    assert ws_contract.frame_spec_errors(
        {**base, "action": "expression_on", "capability_id": "exp:微笑"}) == []
    assert ws_contract.frame_spec_errors(
        {**base, "action": "motion", "capability_id": "motion:Idle:1"}) == []
    assert ws_contract.frame_spec_errors(
        {**base, "action": "clear_expressions", "capability_id": "exp:微笑"})
    assert ws_contract.frame_spec_errors({**base, "action": "wave"})
    assert ws_contract.AVATAR_ACTIONS == (
        "expression_on", "expression_off", "clear_expressions", "motion",
    )


def test_avatar_action_frame_carries_no_file_paths():
    """帧里只有稳定 id：无文件字段、无路径分隔符（防泄露/防伪造）。"""
    frames = [f for f in VALID_FRAMES if f.get("type") == "avatar_action"]
    assert len(frames) == 2
    for frame in frames:
        assert "file" not in frame
        assert "model_url" not in frame
        if "capability_id" in frame:
            assert "/" not in frame["capability_id"]
        assert ".json" not in json.dumps(frame, ensure_ascii=False)


def test_confirm_statuses_and_messages_are_total():
    assert set(ws_contract.CONFIRM_STATUSES) == {
        "executed", "rejected", "expired", "failed", "unknown",
    }
    for status in ws_contract.CONFIRM_STATUSES:
        assert ws_contract.confirm_result_message(status)
    assert ws_contract.confirm_result_message("no_such_status") == "确认已结束。"


def test_uplink_types_and_close_codes():
    assert ws_contract.UPLINK_STREAM_TYPES == {
        "interrupt", "capture_result", "capture_error",
    }
    assert ws_contract.UPLINK_AUDIO_TEXT_TYPES == {
        "end", "cancel", "interrupt", "capture_result", "capture_error",
    }
    assert ws_contract.UPLINK_AUDIO_END_REASONS == ("manual", "auto")
    assert ws_contract.WS_CLOSE_NORMAL == 1000
    assert ws_contract.WS_CLOSE_UNSUPPORTED == 1003
    assert ws_contract.WS_CLOSE_POLICY == 1008
    assert ws_contract.WS_CLOSE_TOO_BIG == 1009
    assert ws_contract.WS_CLOSE_UNAVAILABLE == 1013
    assert ws_contract.WS_CLOSE_UNAUTHORIZED == 4401
