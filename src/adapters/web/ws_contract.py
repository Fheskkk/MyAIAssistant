"""adapters/web/ws_contract.py ——WS 实时消息契约的唯一常量源。

契约文档：`.agent/docs/notes/design/ws-protocol.md`（字段、顺序、重连、错误与关闭语义）。
本模块只放「协议事实」：帧类型、必填字段、确认终态、关闭码与出站帧校验；
不放发送逻辑（发送面在 `__init__.py` 与 `_capture.py`，常量一律从本模块引用）。

两类通道（单时间线：一个服务端一条全局时间线、全部连接同桶广播）：
- 下行 `/stream`：服务端 → 客户端的数据帧（DOWNLINK_FRAME_TYPES）+
  壳控制帧 capture_request（SHELL_CONTROL_FRAME_TYPES）；
- 上行 `/stream/audio`：客户端 → 服务端的二进制 PCM 帧与文本控制帧（全局单路）。

硬约束：
- 帧类型只增不改。删除某个类型必须先让两端停止发送/解析并同步契约版本说明；
- `tool_call` 不是、也不得成为下行帧（历史客户端残留的解析分支必须删除）；
- 未知帧由客户端忽略（连接保持），服务端不得因未知下行帧断开。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 下行数据帧

FRAME_CHUNK = "chunk"
FRAME_AUDIO = "audio"
FRAME_AUDIO_CHUNK = "audio_chunk"
FRAME_AUDIO_DONE = "audio_done"
FRAME_EMOTION = "emotion"
FRAME_DONE = "done"
FRAME_CITATIONS = "citations"
FRAME_TOOL_RESULT = "tool_result"
FRAME_RUN_STATE = "run_state"
FRAME_COMMAND = "command"
FRAME_CONFIRM_REQUEST = "confirm_request"
FRAME_CONFIRM_RESULT = "confirm_result"
FRAME_USER_MESSAGE = "user_message"
FRAME_ASR_PARTIAL = "asr_partial"
FRAME_ASR_DISCARDED = "asr_discarded"
FRAME_USER_ACTIVITY = "user_activity"
FRAME_AVATAR_ACTION = "avatar_action"
FRAME_SPEECH_NOTICE = "speech_notice"
FRAME_INTENTION_NOTICE = "intention_notice"

# 下行数据帧全集（黄金帧列表测试以此为准）
DOWNLINK_FRAME_TYPES = frozenset({
    FRAME_CHUNK,
    FRAME_AUDIO,
    FRAME_AUDIO_CHUNK,
    FRAME_AUDIO_DONE,
    FRAME_EMOTION,
    FRAME_DONE,
    FRAME_CITATIONS,
    FRAME_TOOL_RESULT,
    FRAME_RUN_STATE,
    FRAME_COMMAND,
    FRAME_CONFIRM_REQUEST,
    FRAME_CONFIRM_RESULT,
    FRAME_USER_MESSAGE,
    FRAME_ASR_PARTIAL,
    FRAME_ASR_DISCARDED,
    FRAME_USER_ACTIVITY,
    FRAME_AVATAR_ACTION,
    FRAME_SPEECH_NOTICE,
    FRAME_INTENTION_NOTICE,
})

# 壳控制帧（服务端 → 壳，走同一条下行连接；壳收到后回 capture_result/capture_error）
FRAME_CAPTURE_REQUEST = "capture_request"
SHELL_CONTROL_FRAME_TYPES = frozenset({FRAME_CAPTURE_REQUEST})

# 每帧必填字段（不含 type）。只校验「键存在」，允许 null（如广播帧的 session_id）。
FRAME_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    FRAME_CHUNK: ("session_id", "delta"),
    FRAME_AUDIO: ("session_id", "asset_id", "format", "speech_id", "seq", "generation"),
    FRAME_AUDIO_CHUNK: (
        "session_id", "speech_id", "generation", "seq",
        "sample_rate", "channels", "encoding",
    ),
    FRAME_AUDIO_DONE: ("session_id", "speech_id", "generation", "seq"),
    FRAME_EMOTION: ("session_id", "label"),
    FRAME_DONE: (),
    FRAME_CITATIONS: ("session_id", "citations"),
    FRAME_TOOL_RESULT: ("session_id", "call_id", "tool_name", "assets"),
    FRAME_RUN_STATE: ("session_id", "turn_ref", "state"),
    FRAME_COMMAND: ("session_id", "name", "result_summary", "args"),
    FRAME_CONFIRM_REQUEST: (
        "session_id", "id", "proposal_id", "scene", "question", "options",
    ),
    FRAME_CONFIRM_RESULT: ("session_id", "id", "proposal_id", "status", "message"),
    FRAME_USER_MESSAGE: ("session_id", "event_id", "ts", "content", "channel"),
    FRAME_ASR_PARTIAL: ("session_id", "text"),
    FRAME_ASR_DISCARDED: ("session_id",),
    FRAME_USER_ACTIVITY: ("session_id", "interrupted_speech_id", "generation"),
    FRAME_AVATAR_ACTION: (
        "session_id", "request_id", "avatar_id", "action", "fade_ms",
    ),
    FRAME_SPEECH_NOTICE: ("session_id", "kind", "code", "message"),
    FRAME_INTENTION_NOTICE: (
        "session_id", "action", "intention_id", "title", "horizon",
    ),
    FRAME_CAPTURE_REQUEST: ("request_id",),
}

SPEECH_NOTICE_KINDS = ("asr", "tts")

# 意图通知卡片帧的 action 取值：created = 添加安排，cancelled = 取消安排。
# 可选字段：due_at / recur（添加时）、reason（取消时）。
INTENTION_NOTICE_ACTIONS = ("created", "cancelled")

# 形象动作帧的 action 取值（表达式开/关、清空、播动作）；expression/motion 必须
# 带 capability_id（客户端在自己已加载的 descriptor 里查，帧里不下发文件路径），
# clear_expressions 不带 capability_id。
AVATAR_ACTIONS = (
    "expression_on",
    "expression_off",
    "clear_expressions",
    "motion",
)
AVATAR_ACTIONS_WITH_CAPABILITY = ("expression_on", "expression_off", "motion")

# 运行终态取值（kernel turn_execution 落账后的真实状态）
RUN_STATES = ("completed", "failed", "cancelled")

# ---------------------------------------------------------------- 确认流

# 确认卡按钮字面（桌面端「确认」主按钮；取消由界面缺省补）
CONFIRM_REQUEST_OPTIONS = ("确认", "取消")

# confirm_result.status 取值：
# executed/rejected/expired/failed = 确认流真实终态；
# unknown = 客户端提交了配对不上的提案 id（已失效/服务重启），未执行任何改动。
CONFIRM_STATUS_EXECUTED = "executed"
CONFIRM_STATUS_REJECTED = "rejected"
CONFIRM_STATUS_EXPIRED = "expired"
CONFIRM_STATUS_FAILED = "failed"
CONFIRM_STATUS_UNKNOWN = "unknown"
CONFIRM_STATUSES = (
    CONFIRM_STATUS_EXECUTED,
    CONFIRM_STATUS_REJECTED,
    CONFIRM_STATUS_EXPIRED,
    CONFIRM_STATUS_FAILED,
    CONFIRM_STATUS_UNKNOWN,
)
CONFIRM_STATUS_MESSAGES = {
    CONFIRM_STATUS_EXECUTED: "已确认并执行。",
    CONFIRM_STATUS_REJECTED: "已拒绝，未执行任何改动。",
    CONFIRM_STATUS_EXPIRED: "确认已超时，未执行任何改动。",
    CONFIRM_STATUS_FAILED: "已确认但执行失败。",
    CONFIRM_STATUS_UNKNOWN: "确认已失效（提案不存在或服务已重启），未执行任何改动。",
}


def confirm_result_message(status: str) -> str:
    """终态 → 用户可读中文（未知取值按中性收尾）。"""
    return CONFIRM_STATUS_MESSAGES.get(str(status or ""), "确认已结束。")


# ---------------------------------------------------------------- 上行控制帧

UPLINK_STREAM_TYPES = frozenset({"interrupt", "capture_result", "capture_error"})
UPLINK_AUDIO_TEXT_TYPES = frozenset(
    {"end", "cancel", "interrupt", "capture_result", "capture_error"}
)
UPLINK_AUDIO_END_REASONS = ("manual", "auto")

# ---------------------------------------------------------------- 关闭码

WS_CLOSE_NORMAL = 1000
WS_CLOSE_UNSUPPORTED = 1003   # 帧形态/类型不在白名单、下行收到二进制帧
WS_CLOSE_POLICY = 1008        # 全局并发第二条上行采集
WS_CLOSE_TOO_BIG = 1009       # 上行二进制单帧超长
WS_CLOSE_UNAVAILABLE = 1013   # ASR/资产存储未装配
WS_CLOSE_UNAUTHORIZED = 4401  # 令牌缺失/错误（deny-before-accept）

# 上行关闭帧 reason（短 ASCII 机器码，向后兼容：旧客户端只读 code 不读 reason）
CLOSE_REASON_UPLINK_BUSY = "uplink_busy"
CLOSE_REASON_FRAME_INVALID = "uplink_frame_invalid"
CLOSE_REASON_FRAME_TOO_LARGE = "uplink_frame_too_large"
CLOSE_REASON_CANCELLED = "cancelled"

# /stream/audio query 与 /audio 表单可选参数：值为 discard 时，识别失败/空结果
# 不落盘录音、不落 (语音) 占位事件、不入队 AI，直接回原因（speech_notice / 非 2xx）。
ASR_FAILURE_PARAM = "on_asr_failure"
ASR_FAILURE_DISCARD = "discard"


def frame_spec_errors(frame: object) -> list[str]:
    """出站帧契约校验（测试/调试用）：返回违规描述，空列表 = 合规。

    只校验结构事实（type 已知、必填键存在、确认状态可枚举），不校验业务语义。
    `tool_call` 等未登记类型会直接判违规——防止旧格式回流。
    """
    if not isinstance(frame, dict):
        return ["帧不是 JSON 对象"]
    kind = frame.get("type")
    if not isinstance(kind, str) or not kind:
        return ["type 缺失或不是字符串"]
    required = FRAME_REQUIRED_FIELDS.get(kind)
    if required is None:
        return [f"未登记的帧类型：{kind!r}"]
    errors = [f"{kind} 缺必填字段 {name!r}" for name in required if name not in frame]
    if kind == FRAME_CONFIRM_RESULT:
        status = frame.get("status")
        if status not in CONFIRM_STATUSES:
            errors.append(f"confirm_result.status 非法：{status!r}")
    if kind == FRAME_RUN_STATE:
        state = frame.get("state")
        if state not in RUN_STATES:
            errors.append(f"run_state.state 非法：{state!r}")
    if kind == FRAME_SPEECH_NOTICE:
        if frame.get("kind") not in SPEECH_NOTICE_KINDS:
            errors.append(f"speech_notice.kind 非法：{frame.get('kind')!r}")
    if kind == FRAME_INTENTION_NOTICE:
        if frame.get("action") not in INTENTION_NOTICE_ACTIONS:
            errors.append(f"intention_notice.action 非法：{frame.get('action')!r}")
    if kind == FRAME_AVATAR_ACTION:
        action = frame.get("action")
        if action not in AVATAR_ACTIONS:
            errors.append(f"avatar_action.action 非法：{action!r}")
        elif action in AVATAR_ACTIONS_WITH_CAPABILITY:
            if not isinstance(frame.get("capability_id"), str) or not frame["capability_id"]:
                errors.append(f"avatar_action（{action}）缺 capability_id")
        elif "capability_id" in frame:
            errors.append("avatar_action（clear_expressions）不得带 capability_id")
    return errors
