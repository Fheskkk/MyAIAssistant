"""llm/health.py ——LLM 渠道/模型错误的统一分类、冷却与可观察状态。

我是：上游非 2xx 响应的归一化错误面（error_code / error_source / retryable /
provider_code / http_status / request_id）与进程内冷却闸。我不是：重试编排
（主对话归 kernel/agent_runner，维护管道归各自 caller）——只回答“这次失败是
什么、还能不能重试、下次什么时候允许探测”。

行为契约：
- 单轮重试预算：余额/鉴权/权限/限流 3 次；网络/超时/5xx 10 次；模型不存在/
  请求非法 1 次。网络/超时/5xx 指数退避（0.25s 起，封顶 2s）。
- 首次失败即记录渠道健康并打开冷却；同一轮内确认要重试的后续尝试经
  ``retry_session`` 绕过冷却，预算耗尽后停轮——不会因冷却把重试预算掐断。
- 计费/鉴权/模型不存在等永久错误预算耗尽后**不在夜间反复探测**，等到次日
  00:00（Asia/Shanghai）后的下一次触发再试；网络/5xx 预算耗尽后短冷却 30 秒。
  自动停下，下次续跑，不把永久错误当瞬时错误整夜打。
- 400 等请求级错误不进入渠道冷却（同一渠道的其他请求仍可用），但会记录在
  健康状态里供管理面展示。
- 冷却命中时客户端不发上游请求，直接抛 ``LLMChannelUnavailableError``。
- 状态持久化到 ``<data>/state/llm_channel_health.json``；未调用
  :func:`configure` 时只保存在进程内（测试默认隔离，不落真实 data/）。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import math
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from loguru import logger

from src.common.timeutil import SHANGHAI

# 瞬时错误短退避；计费/鉴权/模型等永久错误不在夜间反复探测，等到次日
# 本地零点后再允许下一次触发（后台每日轮次/用户次日消息自然续跑）。
RATE_LIMIT_COOLDOWN_S = 60
UPSTREAM_COOLDOWN_S = 30
_PERMANENT_PAUSE_CODES = frozenset({
    "insufficient_quota",
    "authentication_failed",
    "permission_denied",
    "model_not_found",
    "endpoint_not_found",
})
# 单轮尝试预算：余额/鉴权类可试 3 次；网络/超时/5xx 给更多机会（10 次）；
# 模型不存在/请求非法等重试无意义，只试 1 次。
_MAX_ATTEMPTS = {
    "insufficient_quota": 3,
    "authentication_failed": 3,
    "permission_denied": 3,
    "rate_limited": 3,
    "upstream_timeout": 10,
    "upstream_unavailable": 10,
    "connection_failed": 10,
}
_RETRY_BYPASS = contextvars.ContextVar("llm_retry_bypass", default=False)

_ERROR_LABELS = {
    "insufficient_quota": "额度不足",
    "authentication_failed": "API Key 无效或未授权",
    "permission_denied": "渠道权限不足",
    "model_not_found": "模型不存在",
    "endpoint_not_found": "接口地址不存在",
    "rate_limited": "触发上游限流",
    "upstream_unavailable": "上游服务不可用",
    "upstream_server_error": "上游服务异常",
    "upstream_timeout": "上游超时",
    "upstream_http_error": "上游 HTTP 错误",
    "request_invalid": "请求参数无效",
    "context_length_exceeded": "上下文超长",
    "connection_failed": "连接失败",
    "invalid_upstream_response": "上游响应格式异常",
    "internal_error": "内部错误",
    "unknown_error": "未知错误",
}

_BILLING_HINTS = (
    "insufficient_quota", "insufficient_balance", "quota_exhausted",
    "free quota", "arrearage", "billing", "insufficient credit",
    "余额", "欠费", "额度",
)
_AUTH_HINTS = (
    "invalid_api_key", "authentication", "unauthorized", "invalid key",
    "api key", "api_key", "鉴权", "密钥",
)
_MODEL_HINTS = (
    "model_not_found", "model not found", "model_not_exist", "unknown model",
    "does not exist", "模型不存在",
)
_RATE_HINTS = (
    "rate_limit", "rate limit", "too many requests", "tpm", "rpm",
    "limit exceeded", "限流",
)
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+\S+)", re.IGNORECASE)


@dataclass(frozen=True)
class FailureInfo:
    """一次上游失败的归一化描述（可安全进入日志/API）。"""

    error_code: str
    error_source: str
    retryable: bool
    pause: bool
    http_status: int | None = None
    provider_code: str | None = None
    provider_type: str | None = None
    message: str = ""
    request_id: str | None = None
    retry_after_s: int | None = None
    max_attempts: int = 1

    @property
    def label(self) -> str:
        return _ERROR_LABELS.get(self.error_code, self.error_code)


class LLMChannelError(RuntimeError):
    """渠道级错误基类：调用方据 ``pause``/``retryable`` 决定停轮与续跑。"""

    def __init__(self, message: str, *, provider: str, model: str,
                 info: FailureInfo, retry_at: str | None = None) -> None:
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.info = info
        self.error_code = info.error_code
        self.error_source = info.error_source
        self.retryable = info.retryable
        self.pause = info.pause
        self.http_status = info.http_status
        self.provider_code = info.provider_code
        self.request_id = info.request_id
        self.retry_at = retry_at
        self.max_attempts = info.max_attempts

    @property
    def next_probe_at(self) -> str | None:
        return self.retry_at


class LLMChannelUnavailableError(LLMChannelError):
    """冷却期内主动短路：本次请求没有发往上游。"""


class LLMUpstreamError(httpx.HTTPStatusError):
    """上游非 2xx：保留 httpx 兼容面，同时携带归一化错误字段。"""

    def __init__(self, message: str, *, request: httpx.Request,
                 response: httpx.Response, provider: str, model: str,
                 info: FailureInfo, retry_at: str | None = None) -> None:
        super().__init__(message, request=request, response=response)
        self.provider = provider
        self.model = model
        self.info = info
        self.error_code = info.error_code
        self.error_source = info.error_source
        self.retryable = info.retryable
        self.pause = info.pause
        self.http_status = info.http_status
        self.provider_code = info.provider_code
        self.request_id = info.request_id
        self.retry_at = retry_at
        self.max_attempts = info.max_attempts
        self.status_code = info.http_status

    @property
    def next_probe_at(self) -> str | None:
        return self.retry_at


class LLMTransportError(LLMChannelError):
    """连接/超时/协议等没有 HTTP 响应的传输失败（网络类，可多次重试）。"""


def is_channel_error(exc: BaseException) -> bool:
    """是否为本模块归一化的渠道/上游错误（含 HTTP 状态、错误码）。"""
    return isinstance(exc, (LLMChannelError, LLMUpstreamError))


def is_channel_pause_error(exc: BaseException) -> bool:
    """该异常是否应让当前轮/批次停下，等待渠道冷却后续跑。"""
    return is_channel_error(exc) and bool(getattr(exc, "pause", False))


def is_retryable_failure(exc: BaseException) -> bool:
    """本次失败是否允许在重试预算内继续尝试；非渠道异常保持既有“可重试”口径。"""
    if is_channel_error(exc):
        return bool(getattr(exc, "retryable", False))
    return True


def retry_budget(exc: BaseException, *, default: int = 1) -> int:
    """本次失败允许的总尝试次数（含首次）；非渠道异常回落到调用方默认值。"""
    if is_channel_error(exc):
        return max(1, int(getattr(exc, "max_attempts", 1) or 1))
    return max(1, int(default))


def retry_delay(exc: BaseException, attempt: int) -> float:
    """第 attempt 次失败后的退避秒数；网络/超时/5xx 指数退避，其余立即重试。"""
    if not is_channel_error(exc):
        return 0.0
    if exc.error_code in ("upstream_timeout", "upstream_unavailable",
                          "connection_failed"):
        return min(0.25 * (2 ** max(0, attempt - 1)), 2.0)
    return 0.0


@contextlib.contextmanager
def retry_session():
    """同一次逻辑调用的主动重试窗口：窗口内不再被渠道冷却短路。

    首次尝试不在窗口内（新消息/新轮次仍尊重冷却）；只有确认要重试的后续
    尝试才进入，避免冷却状态把“同一轮的重试预算”直接掐断。
    """
    token = _RETRY_BYPASS.set(True)
    try:
        yield
    finally:
        _RETRY_BYPASS.reset(token)


async def call_with_retry(factory):
    """按失败类型执行有界重试（后台提炼的单次 LLM 调用共用）。

    - 首次尝试不绕过渠道冷却；失败后才进入 ``retry_session`` 重试窗口。
    - 金额/鉴权/限流 3 次；网络/超时/5xx 10 次；其余 1 次。
    - 预算耗尽后原样抛出，调用方按 ``is_channel_pause_error`` 停轮/续跑。
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            if attempt > 1:
                with retry_session():
                    return await factory()
            return await factory()
        except Exception as exc:  # noqa: BLE001 — 重试预算内按类型判定
            if not is_retryable_failure(exc) or attempt >= retry_budget(exc):
                raise
            delay = retry_delay(exc, attempt)
            if delay > 0:
                await asyncio.sleep(delay)


def failure_label(exc: BaseException) -> str:
    if is_channel_error(exc):
        return exc.info.label
    return "模型调用失败"


def failure_reply(exc: BaseException, *, default: str, retried: int = 0) -> str:
    """把渠道错误转成用户可读提示；非渠道错误回落到既有文案。"""
    if not is_channel_error(exc):
        return default
    label = exc.info.label
    code = exc.error_code or "unknown_error"
    if code == "insufficient_quota":
        action = "请在“设置 → 模型渠道”充值、调整计费模式或切换到其他模型"
    elif code == "authentication_failed":
        action = "请在“设置 → 模型渠道”检查该渠道的 API Key"
    elif code == "permission_denied":
        action = "请在“设置 → 模型渠道”检查该渠道的权限或账户状态"
    elif code == "model_not_found":
        action = "请在“设置 → 用途配置”改绑其他可用模型"
    elif code == "rate_limited":
        action = "请稍后重试，系统会按上游限流窗口自动恢复"
    elif code in ("upstream_unavailable", "upstream_server_error",
                  "upstream_timeout", "connection_failed"):
        action = "请检查网络或渠道连接，系统会在渠道恢复后自动续跑"
    elif code == "request_invalid":
        action = "请检查当前模型或请求配置"
    else:
        action = "请在“设置 → 模型渠道”检查该渠道状态"
    retry_note = ""
    if exc.retry_at:
        try:
            at = datetime.fromisoformat(exc.retry_at).astimezone(SHANGHAI)
            today = _now().astimezone(SHANGHAI).date()
            when = (at.strftime('%H:%M') if at.date() == today
                    else f"{at.month}月{at.day}日 {at.strftime('%H:%M')}")
            retry_note = f"；渠道预计 {when} 恢复探测"
        except (TypeError, ValueError):
            retry_note = "；系统将在稍后自动恢复探测"
    elif exc.pause:
        retry_note = "；系统将在稍后自动恢复探测"
    prefix = f"（已重试 {retried} 次）" if retried else ""
    return f"【系统提示】{label}（{code}）{prefix}，本轮未能回答。{action}{retry_note}。"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _seconds_until_next_local_day(now: datetime | None = None) -> int:
    """到下一个本地零点（Asia/Shanghai）的秒数；夜间失败等次日再触发。"""
    current = (now or _now()).astimezone(SHANGHAI)
    next_day = (current + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return max(1, math.ceil((next_day - current).total_seconds()))


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _sanitize(value: object, *, limit: int = 300) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    text = _SECRET_RE.sub("***", text)
    return text[:limit]


def _as_text(value: object) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return text or None


def _body_dict(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — 非 JSON 错误体按空表处理
        try:
            body = json.loads(response.text)
        except Exception:  # noqa: BLE001 — 连文本都读不到时只保留状态码
            return {}
    return body if isinstance(body, dict) else {}


def _classify(status: int, provider_code: str | None, provider_type: str | None,
              message: str) -> tuple[str, str, bool, bool, int]:
    """→ (error_code, error_source, retryable, pause, cooldown_seconds)。"""
    haystack = " ".join(
        value for value in (provider_code, provider_type, message) if value
    ).lower()
    if any(hint in haystack for hint in _BILLING_HINTS):
        return "insufficient_quota", "billing", True, True, 0
    if status == 429 or (status != 401 and any(
            hint in haystack for hint in _RATE_HINTS)):
        return "rate_limited", "rate_limit", True, True, RATE_LIMIT_COOLDOWN_S
    if status == 401:
        return "authentication_failed", "auth", True, True, 0
    if status == 403:
        return "permission_denied", "auth", True, True, 0
    if status == 404 or any(hint in haystack for hint in _MODEL_HINTS):
        if "model" in haystack:
            return "model_not_found", "request", False, True, 0
        return "endpoint_not_found", "config", False, True, 0
    if any(hint in haystack for hint in _AUTH_HINTS):
        return "authentication_failed", "auth", True, True, 0
    if status in (408, 504):
        return "upstream_timeout", "network", True, True, UPSTREAM_COOLDOWN_S
    if status >= 500:
        return "upstream_unavailable", "upstream", True, True, UPSTREAM_COOLDOWN_S
    if status == 400 and ("context" in haystack or "token" in haystack
                          or "too long" in haystack or "maximum" in haystack):
        return "context_length_exceeded", "request", False, False, 0
    if status == 400:
        return "request_invalid", "request", False, False, 0
    if 400 <= status < 500:
        return "upstream_http_error", "upstream", False, False, 0
    return "upstream_http_error", "upstream", True, False, 0


def _retry_after_seconds(response: httpx.Response) -> int | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        seconds = int(float(raw.strip()))
    except (TypeError, ValueError):
        try:
            when = datetime.strptime(raw.strip(), "%a, %d %b %Y %H:%M:%S %Z")
            seconds = int((when.replace(tzinfo=timezone.utc) - _now()).total_seconds())
        except (TypeError, ValueError):
            return None
    return max(0, seconds)


def classify_response(response: httpx.Response) -> FailureInfo:
    """解析上游错误体 → FailureInfo（不抛异常；调用方决定如何上报）。"""
    status = int(response.status_code)
    body = _body_dict(response)
    error = body.get("error")
    provider_code = provider_type = message = None
    if isinstance(error, dict):
        provider_code = _as_text(error.get("code") or error.get("status"))
        provider_type = _as_text(error.get("type"))
        message = _as_text(error.get("message"))
    elif isinstance(error, str):
        message = _as_text(error)
    if not provider_code:
        provider_code = _as_text(body.get("code") or body.get("error_code"))
    if not provider_type:
        provider_type = _as_text(body.get("type"))
    if not message:
        message = _as_text(body.get("message") or body.get("detail") or body.get("raw"))
    if not message:
        try:
            message = _as_text(response.text)
        except Exception:  # noqa: BLE001 — 流式错误体可能不可读
            message = None
    message = _sanitize(message)
    request_id = _as_text(
        body.get("request_id")
        or response.headers.get("x-request-id")
        or response.headers.get("request-id")
    )
    error_code, source, retryable, pause, cooldown = _classify(
        status, provider_code, provider_type, message)
    retry_after = _retry_after_seconds(response)
    if retry_after is not None and pause:
        cooldown = retry_after if retry_after > 0 else cooldown
    return FailureInfo(
        error_code=error_code,
        error_source=source,
        retryable=retryable,
        pause=pause,
        http_status=status,
        provider_code=_sanitize(provider_code, limit=120) or None,
        provider_type=_sanitize(provider_type, limit=120) or None,
        message=message,
        request_id=_sanitize(request_id, limit=160) or None,
        retry_after_s=cooldown if pause else None,
        max_attempts=_MAX_ATTEMPTS.get(error_code, 1),
    )


def classify_transport_error(exc: BaseException) -> FailureInfo:
    """httpx 传输异常 → 网络类 FailureInfo（无 HTTP 状态）。"""
    timeout = isinstance(exc, httpx.TimeoutException)
    code = "upstream_timeout" if timeout else "connection_failed"
    return FailureInfo(
        error_code=code,
        error_source="network",
        retryable=True,
        pause=True,
        http_status=None,
        message=_sanitize(f"{type(exc).__name__}: {exc}"),
        retry_after_s=UPSTREAM_COOLDOWN_S,
        max_attempts=_MAX_ATTEMPTS.get(code, 10),
    )


def transport_error(exc: BaseException, *, provider: str,
                    model: str) -> LLMTransportError:
    """记录一次网络失败并构造可重试的结构化异常（调用方 raise from）。"""
    info = classify_transport_error(exc)
    retry_at = record_failure(provider, model, info)
    return LLMTransportError(
        f"LLM 渠道 {provider}/{model} 网络失败：{info.label}（{info.error_code}）",
        provider=provider, model=model, info=info, retry_at=retry_at,
    )


class ChannelHealthStore:
    """渠道/模型健康状态（进程内 + 可选单文件持久化）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._root: Path | None = None
        self._entries: dict[str, dict] = {}
        self._loaded = False

    # ------------------------------------------------------------- 配置 / 读盘
    def configure(self, root: str | Path | None) -> None:
        with self._lock:
            self._root = Path(root) if root is not None else None
            self._loaded = False
            self._entries = {}
            self._load_locked()

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self._root is None:
            return
        try:
            from src.storage import governance as durable
            state = durable.read_state(self._root, "llm_channel_health")
        except Exception as exc:  # noqa: BLE001 — 健康状态读失败不拖垮调用
            logger.warning("LLM 渠道健康状态读取失败（按空表继续）：{!r}", exc)
            return
        entries = state.get("entries")
        if isinstance(entries, dict):
            self._entries = {
                str(key): value for key, value in entries.items()
                if isinstance(value, dict)
            }

    def _save_locked(self) -> None:
        if self._root is None:
            return
        try:
            from src.storage import governance as durable
            durable.write_state(self._root, "llm_channel_health", {
                "entries": self._entries,
            })
        except Exception as exc:  # noqa: BLE001 — 状态写失败不影响熔断本身
            logger.warning("LLM 渠道健康状态写入失败（仅进程内生效）：{!r}", exc)

    @staticmethod
    def _key(provider: str, model: str) -> str:
        return f"{provider}/{model}"

    def _entry(self, provider: str, model: str) -> dict | None:
        return self._entries.get(self._key(provider, model)) or \
            self._entries.get(f"{provider}/*")

    # ------------------------------------------------------------- 闸门
    def ensure_available(self, provider: str, model: str) -> None:
        if not provider or not model:
            return
        if _RETRY_BYPASS.get():
            return
        with self._lock:
            self._load_locked()
            entry = self._entry(provider, model)
            if not entry or entry.get("status") != "paused":
                return
            until = _parse_dt(entry.get("next_probe_at"))
            now = _now()
            if until is not None and now < until:
                info = FailureInfo(
                    error_code=str(entry.get("error_code") or "unknown_error"),
                    error_source=str(entry.get("error_source") or "upstream"),
                    retryable=False,
                    pause=True,
                    http_status=entry.get("http_status"),
                    provider_code=entry.get("provider_code"),
                    message=str(entry.get("message") or ""),
                    request_id=entry.get("request_id"),
                )
                raise LLMChannelUnavailableError(
                    f"LLM 渠道 {provider}/{model} 冷却中（{info.error_code}），"
                    f"预计 {until.astimezone().strftime('%H:%M')} 后自动重试",
                    provider=provider, model=model, info=info,
                    retry_at=until.isoformat(),
                )

    # ------------------------------------------------------------- 记录
    def record_success(self, provider: str, model: str) -> None:
        if not provider or not model:
            return
        with self._lock:
            self._load_locked()
            key = self._key(provider, model)
            provider_key = f"{provider}/*"
            changed = False
            for candidate in (key, provider_key):
                entry = self._entries.get(candidate)
                if entry and entry.get("status") != "ok":
                    entry.update(status="ok", error_code=None, error_source=None,
                                 http_status=None, provider_code=None, message=None,
                                 request_id=None, retryable=True, pause=False,
                                 next_probe_at=None, consecutive_failures=0,
                                 last_success_at=_now().isoformat())
                    changed = True
                    logger.bind(provider=provider, model=model).info(
                        "LLM 渠道恢复：{}/{}", provider, model)
            if changed:
                self._save_locked()

    def record_failure(self, provider: str, model: str, info: FailureInfo) -> str | None:
        """记录一次失败；返回下次允许探测时间（ISO）或 None。"""
        if not provider or not model:
            return None
        now = _now()
        next_probe = None
        if info.pause:
            if info.error_code in _PERMANENT_PAUSE_CODES:
                # 夜间余额/鉴权/模型问题不整夜反复探测：等次日零点后的下一次
                # 触发（后台每日轮次或用户次日消息）再试。
                seconds = _seconds_until_next_local_day(now)
            else:
                seconds = max(1, int(info.retry_after_s or UPSTREAM_COOLDOWN_S))
            next_probe = (now + timedelta(seconds=seconds)).isoformat()
        # 401 是渠道级密钥问题，压整个 provider；配额/模型/限流按模型隔离。
        scope = f"{provider}/*" if info.error_code == "authentication_failed" \
            else self._key(provider, model)
        with self._lock:
            self._load_locked()
            previous = self._entries.get(scope) or {}
            entry = dict(previous)
            entry.update({
                "provider": provider,
                "model": model if scope != f"{provider}/*" else "*",
                "status": "paused" if info.pause else "error",
                "error_code": info.error_code,
                "error_source": info.error_source,
                "http_status": info.http_status,
                "provider_code": info.provider_code,
                "provider_type": info.provider_type,
                "message": info.message,
                "request_id": info.request_id,
                "retryable": info.retryable,
                "pause": info.pause,
                "max_attempts": info.max_attempts,
                "consecutive_failures": int(previous.get("consecutive_failures") or 0) + 1,
                "last_failure_at": now.isoformat(),
                "next_probe_at": next_probe,
                "last_success_at": previous.get("last_success_at"),
            })
            self._entries[scope] = entry
            self._save_locked()
        if info.pause:
            logger.bind(provider=provider, model=model,
                        error_code=info.error_code).warning(
                "LLM 渠道进入冷却：{}/{} code={} http={} provider_code={} "
                "next_probe={} message={}",
                provider, model, info.error_code, info.http_status,
                info.provider_code, next_probe, info.message,
            )
        else:
            logger.bind(provider=provider, model=model,
                        error_code=info.error_code).warning(
                "LLM 调用失败（请求级，不冷却渠道）：{}/{} code={} http={} message={}",
                provider, model, info.error_code, info.http_status, info.message,
            )
        return next_probe

    # ------------------------------------------------------------- 读面
    def snapshot(self) -> list[dict]:
        with self._lock:
            self._load_locked()
            return [dict(entry) for entry in self._entries.values()
                    if isinstance(entry, dict)]

    def model_state(self, provider: str, model: str) -> dict | None:
        with self._lock:
            self._load_locked()
            entry = self._entries.get(self._key(provider, model))
            return dict(entry) if isinstance(entry, dict) else None

    def provider_health(self, provider: str) -> dict:
        with self._lock:
            self._load_locked()
            entries = [
                dict(entry) for key, entry in self._entries.items()
                if key.startswith(f"{provider}/") and isinstance(entry, dict)
            ]
        errors = [entry for entry in entries if entry.get("status") in ("paused", "error")]
        status = "paused" if any(entry.get("status") == "paused" for entry in errors) \
            else ("error" if errors else "ok")
        return {"status": status, "errors": errors}

    def clear(self, provider: str, model: str | None = None) -> int:
        """清除健康状态（配置变更/删除时复位）；返回移除条数。"""
        with self._lock:
            self._load_locked()
            keys = ([self._key(provider, model), f"{provider}/*"] if model
                    else [key for key in self._entries
                          if key.startswith(f"{provider}/")])
            removed = 0
            for key in keys:
                if key in self._entries:
                    self._entries.pop(key, None)
                    removed += 1
            if removed:
                self._save_locked()
            return removed


_STORE = ChannelHealthStore()


def configure(root: str | Path | None) -> None:
    """装配根配置持久化根；测试不调用 = 纯进程内。"""
    _STORE.configure(root)


def ensure_available(provider: str, model: str) -> None:
    _STORE.ensure_available(provider, model)


def record_success(provider: str, model: str) -> None:
    _STORE.record_success(provider, model)


def record_failure(provider: str, model: str, info: FailureInfo) -> str | None:
    return _STORE.record_failure(provider, model, info)


def snapshot() -> list[dict]:
    return _STORE.snapshot()


def model_state(provider: str, model: str) -> dict | None:
    return _STORE.model_state(provider, model)


def provider_health(provider: str) -> dict:
    return _STORE.provider_health(provider)


def clear(provider: str, model: str | None = None) -> int:
    return _STORE.clear(provider, model)


def check_response(response: httpx.Response, *, provider: str, model: str) -> None:
    """同步客户端：2xx 记成功；非 2xx 解析、记录并抛结构化错误。"""
    if response.status_code < 400:
        record_success(provider, model)
        return
    info = classify_response(response)
    retry_at = record_failure(provider, model, info)
    raise LLMUpstreamError(
        f"LLM 渠道 {provider}/{model} 调用失败：{info.label}"
        f"（{info.error_code}，HTTP {info.http_status}）",
        request=response.request, response=response,
        provider=provider, model=model, info=info, retry_at=retry_at,
    )


async def check_response_async(response: httpx.Response, *, provider: str,
                               model: str) -> None:
    """流式客户端：错误体先读完再解析；2xx 记成功且不消费正常流。"""
    if response.status_code < 400:
        record_success(provider, model)
        return
    try:
        await response.aread()
    except Exception:  # noqa: BLE001 — 错误体读取失败仍按状态码归类
        pass
    info = classify_response(response)
    retry_at = record_failure(provider, model, info)
    raise LLMUpstreamError(
        f"LLM 渠道 {provider}/{model} 调用失败：{info.label}"
        f"（{info.error_code}，HTTP {info.http_status}）",
        request=response.request, response=response,
        provider=provider, model=model, info=info, retry_at=retry_at,
    )
