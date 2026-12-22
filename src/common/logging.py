"""common/logging.py ——loguru 双 sink 日志机制（唯一实现）。

遥测进日志，不进事件流。

双 sink（契约，失败语义 = 写失败降级不停机，arch）：
- logs/app.jsonl        rotation="7 day"  retention="30 day"  无过滤（全量档案）
  loguru serialize envelope（嵌套结构，app 档案不在乎形态）。
- logs/llm_calls.jsonl  rotation="1 day"  retention="1 year"  filter stream=="llm"
  每行 = **扁平 JSON 对象**（{ts, message, stream, **fields}）：token/耗时/费用等
  字段以结构化键值出现在记录顶层（成本分析所需——不用嵌套 envelope，也不用
  字符串拼接）。
  实现方式：log_llm_call 预序列化一行 JSON 放入 extra["llm_line"]，sink 以
  format="{extra[llm_line]}" 原样落盘——不依赖 loguru 自定义 serializer。

  JSONL 完整性：format 不写显式换行符，行终止唯一交给 sink（显式换行符与 sink
  自身的行终止叠加会让一行变两行）。序列化侧无裸换行之忧：
  json.dumps 对字符串值内换行必然转义（JSON 语法层面 control char 不可能
  原样出现，ensure_ascii=False 只影响非 ASCII 可打印字符），遥测字段含换行
  （多行异常 repr 等）由转义保证单行。

幂等语义：以 logger.remove 开头——
重复调用 setup_logging() 是"整体重建"而非叠加 sink，进程内以最后一次装配为准。
日志根经 src/common/paths.log_dir() 在每次装配时解析：ASSISTANT_LOG_DIR 显式
设置则落该目录；缺省为进程 CWD 相对 logs/。测试身份下解析落到仓库真实
logs/ 即拒绝（paths 哨兵）。

第三 sink：
- logs/speech_calls.jsonl  rotation="1 day"  retention="90 days"  filter stream=="speech"
  每行 = 扁平 JSON（{ts, message, stream, **白名单字段}），实现与 llm sink 同构
  （log_speech_call 预序列化放入 extra["speech_line"]）。字段白名单 = SPEECH_FIELDS
  21 键：白名单外的键丢弃、缺席的键补 None——零密钥零文本正文（调用方只给计时/计数）。
"""

import json
import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from loguru import logger

from src.common import paths

# LLM 调用遥测的调用锚点（session_id/event_id/attempt/purpose/role）：
# 调用方用 call_scope(...) 在异步上下文里补充，LLM 客户端写遥测时合并读取。
_LLM_CALL_SCOPE: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "llm_call_scope", default=None)
_LLM_SCOPE_KEYS = ("session_id", "event_id", "attempt", "purpose", "role")

_APP_SINK = "logs/app.jsonl"  # 缺省形态（日志根缺省 = CWD 相对 logs/）
_LLM_SINK = "logs/llm_calls.jsonl"
_APP_NAME = "app.jsonl"
_LLM_NAME = "llm_calls.jsonl"
_SPEECH_NAME = "speech_calls.jsonl"

# 语音遥测字段白名单（顺序即落盘键序）
SPEECH_FIELDS = ("ts", "session_id", "speech_id", "seq", "kind", "provider", "model", "mode",
                 "submit_ms", "first_chunk_ms", "done_ms", "chars", "bytes", "ok", "reason",
                 "persist_ok", "persist_ms", "first_audio_ms", "gap_ms", "prefetch_lag_ms",
                 "underrun", "sequence_ok", "generation", "cancel_ms", "late_audio_dropped",
                 "endpoint_early_truncated")


def setup_logging() -> None:
    """装配双 sink（先 remove 清场，保证幂等——不叠加、不重复轮转配置）。"""
    root = paths.log_dir()
    logger.remove()
    logger.add(
        str(root / _APP_NAME),
        serialize=True,
        rotation="7 day",
        retention="30 day",
        level="INFO",
    )
    logger.add(
        str(root / _LLM_NAME),
        rotation="1 day",
        retention="1 year",
        level="INFO",
        filter=lambda record: record["extra"].get("stream") == "llm",
        format="{extra[llm_line]}",  # 扁平 JSONL；行终止唯一交给 sink（显式 \n 叠出空行坏行）
    )
    logger.add(
        str(root / _SPEECH_NAME),
        rotation="1 day",
        retention="90 days",
        level="INFO",
        filter=lambda record: record["extra"].get("stream") == "speech",
        format="{extra[speech_line]}",  # 同 llm sink：扁平 JSONL，行终止交给 sink
    )


def log_llm_call(**fields) -> None:
    """记录一次 LLM 调用遥测（token/耗时/费用），结构化写入 llm_calls.jsonl。

    全部 kwargs 以结构化键值进入记录顶层；session_id/event_id 锚点与其他
    字段同层（arch 锚点绑定：每条日志能定位回事件时间线的具体一点）。
    注意：llm_line 为内部保留键（调用方若显式传入会被覆盖）；
    若绕过本函数直接 bind(stream="llm") 写日志，因缺少 llm_line 会被
    loguru 丢弃（stderr 报警）——llm sink 的唯一合法入口是本函数。
    """
    record = {
        "ts": datetime.now().astimezone().isoformat(),
        "message": "llm_call",
        "stream": "llm",
        **fields,
    }
    logger.bind(stream="llm", llm_line=json.dumps(record, ensure_ascii=False, default=str)).info(
        "llm_call"
    )


@contextmanager
def call_scope(**fields: object) -> Iterator[None]:
    """为当前异步上下文中的 LLM 调用补充遥测锚点（嵌套合并，退出恢复）。"""
    merged = dict(_LLM_CALL_SCOPE.get() or {})
    for key in _LLM_SCOPE_KEYS:
        if key in fields:
            merged[key] = fields[key]
    token = _LLM_CALL_SCOPE.set(merged)
    try:
        yield
    finally:
        _LLM_CALL_SCOPE.reset(token)


def current_call_scope() -> dict:
    """当前异步上下文的 LLM 调用锚点（无则空 dict）。"""
    return dict(_LLM_CALL_SCOPE.get() or {})


def log_speech_call(**fields) -> None:
    """记录一次语音调用遥测（每句 TTS / 每次 ASR 一行），写入 speech_calls.jsonl。

    只收 SPEECH_FIELDS 白名单键（其余丢弃、缺席补 None；ts 缺席自动取当前时刻）——
    调用方不得也无从传入文本正文或密钥。speech_line 为内部保留键；speech sink 的
    唯一合法入口是本函数。遥测失败不连坐语音链路（异常吞没，loguru 自身 catch 兜底）。
    """
    try:
        record = {name: fields.get(name) for name in SPEECH_FIELDS}
        if not record["ts"]:
            record["ts"] = datetime.now().astimezone().isoformat()
        line = json.dumps({**record, "message": "speech_call", "stream": "speech"},
                          ensure_ascii=False, default=str)
        logger.bind(stream="speech", speech_line=line).info("speech_call")
    except Exception:  # noqa: BLE001 — 遥测是观测面，永不拖垮语音链路
        pass
