"""brand/names.py —— 独立名称记录：AI 名与用户名的唯一权威。

我是：``<root>/state/identity_names.json`` 的读写面（经
``src.storage.governance`` 的原子写与域锁 ``identity_names``）。灵魂文本、界面
展示与演化材料都读同一条记录。我不是：灵魂渲染器
（占位符替换归 render.py）、品牌文件（brand.json 跟随本记录，归 brand/store.py）。

``read_names`` 永不抛错：记录缺席 = 默认值 + revision 0 + state='default'；
记录损坏 = 本进程上一次成功读到的值（没有就用默认值）+ state='degraded'，
只在状态发生转变时记一条 warning（不是每次调用都记）。``write_names`` 在域锁
内重读、校验、冲突检测、原子写入，返回新记录。

``ensure_names_record`` 只负责首次初始化：记录已存在（哪怕不可读）就什么也不做；
否则创建一条使用默认名称的记录。
"""

from __future__ import annotations

import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger

from src.storage import governance as durable

DEFAULT_AI_NAME = "zero"
DEFAULT_USER_NAME = "用户"

_STATE_NAME = "identity_names"
_LOCK_NAME = "identity_names"
_MAX_LENGTH = 32
_FORBIDDEN_CHARS = ("{", "}", "/", "\\", "\x00")
_RESERVED_VALUES = (".", "..")

# 域锁重试预算：同步、非阻塞（fcntl LOCK_NB），争用时短退避重试，总预算几秒；
# 仍拿不到锁才升级为不可用（写入面 NamesUnavailable / 初始化面放弃本次）。
_LOCK_RETRY_INTERVAL_S = 0.1
_LOCK_RETRY_BUDGET_S = 3.0


@contextmanager
def _locked(root, *, retry_interval=None, retry_budget=None):
    """``durable.domain_lock`` 的有界重试包装：争用时退避重试，预算耗尽才抛出。

    与 ``src/storage/diary_source.py`` 的同类重试同款口径，只是这里是同步调用
    （``write_names``/``ensure_names_record`` 经 ``asyncio.to_thread`` 在工作线程
    执行，不在事件循环里，可以用阻塞 ``time.sleep``）。预算耗尽后原样抛出
    ``BlockingIOError``，调用方按各自语义转换（写入面 503，初始化面跳过本次）。

    间隔与预算缺省取模块常量，每次调用时读取（不是在定义时绑成默认参数）：改常量立即
    生效，测试可以把预算压到毫秒级。
    """
    interval = _LOCK_RETRY_INTERVAL_S if retry_interval is None else retry_interval
    budget = _LOCK_RETRY_BUDGET_S if retry_budget is None else retry_budget
    deadline = time.monotonic() + budget
    while True:
        try:
            with durable.domain_lock(root, _LOCK_NAME):
                yield
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(interval)

# 进程内「上一次成功读到的值」缓存，按数据根区分（degraded 回退用）。
_LAST_GOOD: dict[str, "Names"] = {}
_LAST_STATE: dict[str, str] = {}
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Names:
    ai_name: str
    user_name: str
    revision: int
    state: str
    updated_at: str | None = None
    updated_by: str | None = None


class NameValidationError(ValueError):
    """名称校验失败：``field`` 是 'ai_name'/'user_name'/None，``reason`` 是机器码。"""

    def __init__(self, field: str | None, reason: str) -> None:
        super().__init__("invalid_name")
        self.field = field
        self.reason = reason


class NamesRevisionConflict(ValueError):
    """``expected_revision`` 与当前记录不一致（乐观并发冲突）。"""

    def __init__(self, current_revision: int) -> None:
        super().__init__("names_revision_conflict")
        self.current_revision = current_revision


class NamesUnavailable(RuntimeError):
    """记录不可读（损坏），写入面拒绝覆盖，不做修复。"""

    def __init__(self) -> None:
        super().__init__("names_unavailable")


def _root_key(root) -> str:
    return str(Path(root))


def _defaults() -> Names:
    return Names(ai_name=DEFAULT_AI_NAME, user_name=DEFAULT_USER_NAME, revision=0, state="default")


def _mark_state(root, state: str, *, warn: str | None = None) -> None:
    key = _root_key(root)
    previous = _LAST_STATE.get(key)
    _LAST_STATE[key] = state
    if warn and previous != state:
        logger.warning(warn)


def _from_record(record: dict) -> Names:
    return Names(
        ai_name=str(record.get("ai_name") or DEFAULT_AI_NAME),
        user_name=str(record.get("user_name") or DEFAULT_USER_NAME),
        revision=int(record.get("revision") or 0),
        state="ok",
        updated_at=record.get("updated_at"),
        updated_by=record.get("updated_by"),
    )


def read_names(root) -> Names:
    """查询期读取名称记录，永不抛错（失败降级，细节只进日志）。"""
    key = _root_key(root)
    try:
        record = durable.read_state(root, _STATE_NAME)
    except durable.StateUnreadable as exc:
        with _LOCK:
            fallback = _LAST_GOOD.get(key, _defaults())
        result = Names(**{**fallback.__dict__, "state": "degraded"})
        _mark_state(
            root, "degraded",
            warn=f"名称记录读取失败（记录损坏，回退上一次成功值或默认值）：{root}：{exc!r}",
        )
        return result
    if record.get("ai_name") is None:
        # read_state 对缺席文件返回 {schema_version: 1}：没有 ai_name 键即「记录不存在」。
        _mark_state(root, "default")
        return _defaults()
    names = _from_record(record)
    with _LOCK:
        _LAST_GOOD[key] = names
    _mark_state(root, "ok")
    return names


def validate_name(value, *, field: str) -> str:
    """校验并返回规整后的名称；不合规 -> ``NameValidationError(field, reason)``。"""
    if not isinstance(value, str):
        raise NameValidationError(field, "not_string")
    text = value.strip()
    if not text:
        raise NameValidationError(field, "empty")
    if len(text) > _MAX_LENGTH:
        raise NameValidationError(field, "too_long")
    if text in _RESERVED_VALUES:
        raise NameValidationError(field, "reserved")
    for ch in text:
        if ch in _FORBIDDEN_CHARS or ch in ("\n", "\r"):
            raise NameValidationError(field, "forbidden_character")
        if unicodedata.category(ch) in ("Cc", "Cf"):
            raise NameValidationError(field, "forbidden_character")
    return text


def write_names(root, *, ai_name=None, user_name=None, expected_revision=None,
                 actor="user", now=None) -> Names:
    """校验、加锁重读、乐观并发检查后原子写入，返回新记录。"""
    if ai_name is None and user_name is None:
        raise NameValidationError(None, "empty_request")
    new_ai = validate_name(ai_name, field="ai_name") if ai_name is not None else None
    new_user = validate_name(user_name, field="user_name") if user_name is not None else None
    clock = now or (lambda: datetime.now(timezone.utc))
    next_record = None
    try:
        with _locked(root):
            try:
                record = durable.read_state(root, _STATE_NAME)
            except durable.StateUnreadable as exc:
                raise NamesUnavailable() from exc
            current = _from_record(record) if record.get("ai_name") is not None else _defaults()
            if expected_revision is not None and expected_revision != current.revision:
                raise NamesRevisionConflict(current.revision)
            final_ai = new_ai if new_ai is not None else current.ai_name
            final_user = new_user if new_user is not None else current.user_name
            if final_ai == final_user:
                raise NameValidationError("user_name", "same_as_ai_name")
            updated_at = clock().strftime("%Y-%m-%dT%H:%M:%SZ")
            next_record = {
                "schema_version": 1,
                "ai_name": final_ai,
                "user_name": final_user,
                "revision": current.revision + 1,
                "updated_at": updated_at,
                "updated_by": actor,
            }
            durable.write_state(root, _STATE_NAME, next_record)
    except BlockingIOError as exc:
        raise NamesUnavailable() from exc
    result = _from_record(next_record)
    with _LOCK:
        _LAST_GOOD[_root_key(root)] = result
    _mark_state(root, "ok")
    return result


def ensure_names_record(root, *, now=None) -> tuple[Names, bool]:
    """记录不存在时创建默认名称；返回 ``(Names, created)``。

    已存在或不可读的记录都不改写。域锁内重读，避免并发启动重复创建。
    """
    root = Path(root)
    try:
        existing = durable.read_state(root, _STATE_NAME)
        record_exists = existing.get("ai_name") is not None
    except durable.StateUnreadable:
        record_exists = True
    if record_exists:
        return read_names(root), False

    clock = now or (lambda: datetime.now(timezone.utc))
    record = None
    try:
        with _locked(root):
            try:
                recheck = durable.read_state(root, _STATE_NAME)
                if recheck.get("ai_name") is not None:
                    return read_names(root), False
            except durable.StateUnreadable:
                return read_names(root), False
            record = {
                "schema_version": 1,
                "ai_name": DEFAULT_AI_NAME,
                "user_name": DEFAULT_USER_NAME,
                "revision": 1,
                "updated_at": clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "updated_by": "system",
            }
            durable.write_state(root, _STATE_NAME, record)
    except BlockingIOError:
        logger.warning("名称记录初始化锁争用，本次按现状读取：{}", root)
        return read_names(root), False
    names = _from_record(record)
    with _LOCK:
        _LAST_GOOD[_root_key(root)] = names
    _mark_state(root, "ok")
    return names, True
