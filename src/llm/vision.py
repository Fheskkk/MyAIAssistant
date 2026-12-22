"""llm/vision.py ——vision 角色转写客户端（②；第七角色 vision）。

POST /images 摄取链的 VL 转写面：OpenAI 兼容 chat/completions 非流式补全，消息形态 =
单轮 user [文本模板 + image content-part base64 data URI]。**直接构造请求，不过
translate / context-builder**（红线：零消息面改动——原生 content-part 当轮
通道归 ）；data URI 只用于本次内部转写调用，不进对话上下文。

transcribe(image, *, mime, prompt) -> str 为同步鸭子面（web 适配器经 asyncio.to_thread
+ 60s 护栏消费，AsrClient.transcribe 同构）；HTTP/传输异常原样上抛——降级处置权在
摄取端点（转写失败 ≠ 摄取失败，content 落「（图片）」占位）。

 治理：零 temperature；构造面预算必带——未传 = 角色预算（models.yaml
budgets.roles.vision）> 出厂常量 VISION_MAX_TOKENS / VISION_TIMEOUT；显式 None =
ValueError；请求体恒带 max_tokens。真实实例只在装配根 main 经 load_* 工厂配置构造。
"""

from __future__ import annotations

import base64
import threading
import time

import httpx

from src.llm import dialects as _dialects
from src.llm import health as _health
from src.llm import telemetry as _telemetry
from src.llm.providers import _UNSET, ChatModelConfig, _extract_message_content, _resolve_budget

# 出厂预算（models.yaml budgets 段缺席时的兜底——新增配置键必带出厂默认红线）：
# 转写是一段描述文本，1024 足够；超时与摄取端点 60s 护栏同口径
VISION_MAX_TOKENS = 1024
VISION_TIMEOUT = 60.0


def _content_text(payload: dict) -> str:
    """choices[0].message.content → 文本：str 原样；content-part 列表（部分兼容端
    回包形态）拼接其 text 段。"""
    text = _extract_message_content(payload)
    if text:
        return text
    choices = payload.get("choices") if isinstance(payload, dict) else None
    message = choices[0].get("message") if isinstance(choices, list) and choices \
        and isinstance(choices[0], dict) else None
    parts = message.get("content") if isinstance(message, dict) else None
    if not isinstance(parts, list):
        return ""
    return "".join(str(p.get("text") or "") for p in parts
                   if isinstance(p, dict) and p.get("type") in (None, "text"))


class VisionClient:
    """vision 角色真实客户端（OpenAI 兼容 image content-part 形态）。

    transport：httpx 传输注入缝（测试 MockTransport；生产缺省 None = 真实网络）。
    连接复用：持久 httpx.Client 首次转写懒建（线程安全；transport 即其
    transport），close() 幂等，装配根关闭钩子调用；关闭后再转写即重建。
    """

    def __init__(self, config: ChatModelConfig, timeout: float = _UNSET,
                 max_tokens: int = _UNSET, *, transport=None, dialect=None) -> None:
        self._config = config
        self.max_tokens, self.timeout = _resolve_budget(
            config, max_tokens=max_tokens, timeout=timeout,
            default_max_tokens=VISION_MAX_TOKENS, default_timeout=VISION_TIMEOUT)
        self.model = config.model
        self._transport = transport
        self.dialect = dialect #  方言（registry.Dialect；None = 基线形态）
        self.role = "vision"
        self._http: httpx.Client | None = None
        self._http_lock = threading.Lock()

    def _client(self) -> httpx.Client:
        with self._http_lock:
            if self._http is None or self._http.is_closed:
                self._http = httpx.Client(base_url=self._config.base_url, timeout=self.timeout,
                                          transport=self._transport)
            return self._http

    def close(self) -> None:
        """关闭持久客户端（幂等；未用过亦安全）。"""
        with self._http_lock:
            client, self._http = self._http, None
        if client is not None:
            client.close()

    def transcribe(self, image: bytes, *, mime: str, prompt: str) -> str:
        """图片字节 → 转写文本（单轮 user：文本模板 + data URI 图片段）。"""
        started = time.monotonic()
        failure: BaseException | None = None
        ok = False
        usage: dict | None = None
        content = ""
        try:
            _health.ensure_available(self._config.provider, self.model)
            data_uri = f"data:{mime};base64," + base64.b64encode(bytes(image)).decode("ascii")
            body = {
                "model": self.model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }],
                "stream": False,
                "max_tokens": self.max_tokens, #  R2：请求体恒带预算
            }
            body = _dialects.apply_body(body, self.dialect)
            headers = _dialects.auth_headers(self._config.api_key, self.dialect)
            try:
                response = self._client().post(
                    "/chat/completions", json=body, headers=headers)
            except httpx.TransportError as exc:
                raise _health.transport_error(
                    exc, provider=self._config.provider, model=self.model) from exc
            _health.check_response(
                response, provider=self._config.provider, model=self.model)
            payload = response.json()
            usage = _telemetry.normalize_usage(_telemetry.usage_from_payload(payload))
            content = _content_text(payload)
            ok = True
            return content
        except Exception as exc:  # noqa: BLE001 — 记录后原样上抛
            failure = exc
            raise
        finally:
            if ok or failure is not None:
                _telemetry.emit_call(
                    provider=self._config.provider, model=self.model, role=self.role,
                    ok=ok, error=repr(failure) if failure is not None else "",
                    latency_ms=round((time.monotonic() - started) * 1000, 1),
                    completion_chars=len(content), usage=usage, error_exc=failure,
                )
