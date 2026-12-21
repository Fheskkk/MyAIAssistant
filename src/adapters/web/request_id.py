"""adapters/web/request_id.py ——HTTP 请求编号的生成、校验与绑定。

我是：一次 HTTP 请求的「可追踪编号」唯一实现点。全部 HTTP 响应（成功、
错误、未捕获异常）都带 ``X-Request-ID``；错误体同时带 ``request_id``
（见 ``errors.error_response``），日志用同一个编号（loguru extra）。

我不是：业务标识。``request_id`` 只用于日志/排障关联，不参与权限、幂等或
对账；业务请求标识（如敏感内容治理的 ``request_id``）是另一套语义。

规则（.agent/docs/notes/design/api-contract-audit.md P1-5）：
- 客户端可传 ``X-Request-ID``；合法（8–64 字符，``[A-Za-z0-9._-]``）则沿用，
  否则服务端生成 ``req_<32 位小写十六进制>``。
- 长度与字符集受限，且非法值不写日志——防止日志注入（换行/控制字符/超长）。
- 编号只放 scope state 与 contextvar：并发请求各持一份，不共享可变全局。
"""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID_STATE_KEY = "request_id"
REQUEST_ID_BODY_KEY = "request_id"
REQUEST_ID_MIN_LENGTH = 8
REQUEST_ID_MAX_LENGTH = 64
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")

_current_request_id: ContextVar[str | None] = ContextVar(
    "web_request_id", default=None)


def new_request_id() -> str:
    """服务端生成的请求编号（不可猜测、无需持久化）。"""
    return f"req_{uuid.uuid4().hex}"


def normalize_request_id(value) -> str | None:
    """客户端传入的编号 → 合法值或 None（不合法一律当作没传）。"""
    text = str(value or "").strip()
    if not (REQUEST_ID_MIN_LENGTH <= len(text) <= REQUEST_ID_MAX_LENGTH):
        return None
    if not _REQUEST_ID_PATTERN.fullmatch(text):
        return None
    return text


def remember_request_id(request, request_id: str) -> None:
    """把编号写进 scope state（异常 handler 与品牌公开文件兜底中间件从 request 读取）。"""
    request.scope.setdefault("state", {})[REQUEST_ID_STATE_KEY] = request_id


def bind_request_id(request_id: str):
    """绑定到当前上下文；返回 token 供 ``reset_request_id`` 复位。"""
    return _current_request_id.set(request_id)


def reset_request_id(token) -> None:
    _current_request_id.reset(token)


def current_request_id() -> str | None:
    """当前请求的编号（无请求上下文时为 None，例如直接单测 error_response）。"""
    return _current_request_id.get()


def request_id_from(request) -> str | None:
    """从请求读取编号：scope state 优先，其次 contextvar。"""
    scope = getattr(request, "scope", None) or {}
    state = scope.get("state") or {}
    value = state.get(REQUEST_ID_STATE_KEY)
    if isinstance(value, str) and value:
        return value
    return current_request_id()


__all__ = [
    "REQUEST_ID_BODY_KEY",
    "REQUEST_ID_HEADER",
    "REQUEST_ID_MAX_LENGTH",
    "REQUEST_ID_MIN_LENGTH",
    "REQUEST_ID_STATE_KEY",
    "bind_request_id",
    "current_request_id",
    "new_request_id",
    "normalize_request_id",
    "remember_request_id",
    "request_id_from",
    "reset_request_id",
]
