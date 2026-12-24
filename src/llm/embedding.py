"""llm/embedding.py ——embedding 角色客户端。

我是：OpenAI 兼容 `/embeddings` 端点的同步客户端（事实标准面——openai /
dashscope compatible-mode 等同形），鸭子面 `embed(texts) -> list[list[float]]`，
供向量写入与检索（storage 的 pg_* 向量服务）注入使用。我不是：
向量库——落库/检索/向量空间命名归 storage；也不是本地模型（红线：
embedding 本地自托管禁止；roles.embedding 未绑定时装配根降级为空，不回退
chat，知识库与记忆检索退回关键词并在状态里标注不可用）。

装配：roles.embedding（models.yaml 第八角色位，ROLE_FALLBACKS["embedding"] = None
——chat 模型不是 embedding 模型，缺席不回退）→ load_chat_config → make_client(
config, "embedding")（单一工厂）。密钥只进 Authorization 头、只发往绑定
渠道 base_url（同 OpenAICompatClient）。

预算（R2 同口径）：timeout 构造面必带——未传 = 角色预算（budgets.roles.
embedding.timeout）> 出厂常量 EMBEDDING_TIMEOUT；显式 None = ValueError。
embedding 无生成长度，max_tokens 不适用（请求体不带）。

重试（有限、只在本批内）：单批请求遇到超时/网络/限流/5xx 时当场重试，
总尝试次数封顶 EMBEDDING_MAX_ATTEMPTS（含首发），退避取 health.retry_delay
（0.25s 起、封顶 2s）；鉴权/额度/模型不存在这类重试无益的失败也仍按同一
上限尝试（短、有界），用尽后原样上抛。回包校验失败（EmbeddingResponseError、
EmbeddingDimensionError）是确定性坏结果，一次都不重试。重试不再向"下次"
蔓延：调用方（向量空间构建面）在尝试用尽后暂停该模型并停止自动重试。

维度校验（规格「embedding 维度不一致」裁量）：同一客户端实例输出维度必须恒定——
单次回包内条目维度不一致、或与本实例首次观测维度不同 = EmbeddingDimensionError
（不归一化、不截断：维度变 = 换了模型，混入同一向量空间即污染，换维度需
新建向量空间）。回包按 data[].index 归位。

回包校验（200 的回包本身有问题：不是 JSON 对象、缺 data 列表、条数不符、条目缺向量数组、
index 非法、向量为空或含非数值）= EmbeddingResponseError：RuntimeError 子类，带 code
（错误码登记表中的码），按 RuntimeError 处理的
调用方不受影响；对话原文索引据 code 区分「这批输入的确定性坏结果」与暂时性故障。
"""

from __future__ import annotations

import threading
import time

import httpx

from src.llm import dialects as _dialects
from src.llm import health as _health
from src.llm import telemetry as _telemetry

# 出厂预算（命名常量——R2：调用点禁裸数字覆盖）
EMBEDDING_TIMEOUT = 30.0
# 单请求批量上限（出厂默认 1 = 一条文本一次请求：上游/网关最容易卡死的是大包，
# 小包让单次失败只损失一条，也便于把「哪条文本出问题」定位到片段。经构造参数
# 覆盖——memory.yaml retrieval.embedding_batch_size，或构建作业的 batch_size）
EMBEDDING_BATCH_SIZE = 1
# 单批尝试次数上限（含首发）：2 次重试封顶，与 OpenAI SDK（默认 2 次重试）/
# LangChain（max_retries 默认 2）同量级。用尽即失败，不在进程里无限重打上游。
EMBEDDING_MAX_ATTEMPTS = 3

_UNSET: object = globals().get("_UNSET", object())


class EmbeddingDimensionError(RuntimeError):
    """embedding 输出维度不一致（同实例前后/同批内）——拒绝混入。"""


class EmbeddingResponseError(RuntimeError):
    """embedding 回包没通过校验：同一输入重试不会变好。

    code 取错误码登记表里的码：
    invalid_upstream_response（非 JSON、非对象、缺 data 列表、向量含非数值）、
    embedding_count_mismatch（条数不符）、embedding_index_invalid（条目缺 embedding
    数组或 index 非法）、embedding_vector_empty（向量为空）。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def _is_retryable(exc: BaseException) -> bool:
    """当场重试只针对归一化的渠道/传输失败（超时、网络、限流、5xx 等）。

    回包校验失败（EmbeddingResponseError / EmbeddingDimensionError）与其它非渠道
    异常都是同一输入的确定性结果，重试一次都不会变好，直接上抛。"""
    return _health.is_channel_error(exc) and _health.is_retryable_failure(exc)


class EmbeddingClient:
    """OpenAI 兼容 embedding 客户端（同步面）。"""

    def __init__(self, config, timeout: float = _UNSET, *,
                 batch_size: int = EMBEDDING_BATCH_SIZE, transport=None, dialect=None) -> None:
        if timeout is None:
            raise ValueError("EmbeddingClient 构造禁止 timeout=None 裸覆盖（R2：必带 timeout）")
        if timeout is _UNSET:
            timeout = config.timeout if getattr(config, "timeout", None) is not None else EMBEDDING_TIMEOUT
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError(f"timeout 必须是正数（秒），得到 {timeout!r}")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError(f"batch_size 必须是正整数，得到 {batch_size!r}")
        self._config = config
        self._timeout = float(timeout)
        self.batch_size = batch_size
        self.model = config.model  # 客户端自述模型名（向量空间标识的派生源）
        self.provider = config.provider
        self.role = "embedding"
        self.dim: int | None = None  # 首次观测维度（之后恒定）
        self._transport = transport  # httpx 传输注入缝（测试 MockTransport；生产 None）
        self.dialect = dialect
        # 连接复用：持久 httpx.Client 懒建（同一实例的多次 embed 共享连接池，
        # 构建/切换补齐与逐库补嵌不再每条片段重新建连）；close() 幂等，关闭后下次
        # 调用自动重建（与 VisionClient 同形）。
        self._http: httpx.Client | None = None
        self._http_lock = threading.Lock()

    def _client(self) -> httpx.Client:
        with self._http_lock:
            if self._http is None or self._http.is_closed:
                extra = {"transport": self._transport} if self._transport is not None else {}
                self._http = httpx.Client(
                    base_url=self._config.base_url, timeout=self._timeout, **extra)
            return self._http

    def close(self) -> None:
        """关闭持久客户端（幂等；未用过亦安全）。"""
        with self._http_lock:
            client, self._http = self._http, None
        if client is not None:
            client.close()

    def embed(self, texts) -> list[list[float]]:
        """文本列表 → 向量列表（顺序与输入一致）；空输入 = []。

        每批请求按 ``EMBEDDING_MAX_ATTEMPTS`` 有限重试（超时/网络/限流/5xx，短退避）；
        用尽后 HTTP/传输异常原样上抛（处置权在调用方：向量腿降级、构建面暂停该模型）。"""
        items = [str(t) for t in texts]
        if not items:
            return []
        out: list[list[float]] = []
        provider = str(getattr(self._config, "provider", "") or "")
        _health.ensure_available(provider, self.model)
        headers = _dialects.auth_headers(self._config.api_key, self.dialect)
        client = self._client()
        for start in range(0, len(items), self.batch_size):
            batch = items[start:start + self.batch_size]
            out.extend(self._embed_batch(client, batch, provider, headers))
        return out

    def _embed_batch(self, client, batch, provider, headers) -> list[list[float]]:
        """单批有限重试：可重试失败当场退避重试，其余（含回包校验失败）立即上抛。"""
        attempt = 0
        while True:
            attempt += 1
            try:
                if attempt > 1:
                    # 同一次逻辑调用的重试窗口：不被首次失败打开的渠道冷却短路
                    with _health.retry_session():
                        return self._post_batch(client, batch, provider, headers)
                return self._post_batch(client, batch, provider, headers)
            except Exception as exc:  # noqa: BLE001 — 只重试渠道/传输类，其余原样上抛
                if attempt >= self._max_attempts(exc) or not _is_retryable(exc):
                    raise
                delay = _health.retry_delay(exc, attempt)
                if delay > 0:
                    time.sleep(delay)

    @staticmethod
    def _max_attempts(exc: BaseException) -> int:
        """本次失败允许的总尝试次数：渠道错误取自身预算，封顶出厂上限。"""
        if not _health.is_channel_error(exc):
            return 1
        return min(EMBEDDING_MAX_ATTEMPTS,
                   _health.retry_budget(exc, default=EMBEDDING_MAX_ATTEMPTS))

    def _post_batch(self, client, batch, provider, headers) -> list[list[float]]:
        """一次 HTTP 尝试：传输失败归一化上抛，非 2xx 分类上抛，回包校验后返回向量。"""
        started = time.monotonic()
        failure: BaseException | None = None
        ok = False
        usage: dict | None = None
        try:
            try:
                response = client.post(
                    "/embeddings", json={"model": self.model, "input": batch},
                    headers=headers)
            except httpx.TransportError as exc:
                raise _health.transport_error(
                    exc, provider=provider, model=self.model) from exc
            _health.check_response(response, provider=provider, model=self.model)
            try:
                payload = response.json()
            except ValueError as exc:  # JSONDecodeError 与编码错误都是 ValueError
                raise EmbeddingResponseError(
                    "embedding 回包不是合法 JSON", code="invalid_upstream_response") from exc
            usage = _telemetry.normalize_usage(_telemetry.usage_from_payload(payload))
            vectors = self._parse(payload, len(batch))
            ok = True
            return vectors
        except Exception as exc:  # noqa: BLE001 — 记录后原样上抛
            failure = exc
            raise
        finally:
            if ok or failure is not None:
                _telemetry.emit_call(
                    provider=provider, model=self.model, role=self.role,
                    ok=ok, error=repr(failure) if failure is not None else "",
                    latency_ms=round((time.monotonic() - started) * 1000, 1),
                    completion_chars=0, usage=usage, error_exc=failure,
                )

    def _parse(self, payload, expected: int) -> list[list[float]]:
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            raise EmbeddingResponseError(
                f"embedding 回包条数不符（期望 {expected}，得到 非列表）",
                code="invalid_upstream_response")
        if len(data) != expected:
            raise EmbeddingResponseError(
                f"embedding 回包条数不符（期望 {expected}，得到 {len(data)}）",
                code="embedding_count_mismatch")
        slots: list[list[float] | None] = [None] * expected
        for pos, item in enumerate(data):
            if not isinstance(item, dict) or not isinstance(item.get("embedding"), list):
                raise EmbeddingResponseError(
                    "embedding 回包条目缺 embedding 数组", code="embedding_index_invalid")
            index = item.get("index", pos)
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < expected \
                    or slots[index] is not None:
                raise EmbeddingResponseError(
                    f"embedding 回包 index 非法：{index!r}", code="embedding_index_invalid")
            try:
                vector = [float(x) for x in item["embedding"]]
            except (TypeError, ValueError, OverflowError):
                raise EmbeddingResponseError(
                    "embedding 回包向量含非数值元素", code="invalid_upstream_response") from None
            if not vector:
                raise EmbeddingResponseError(
                    "embedding 回包向量为空", code="embedding_vector_empty")
            if self.dim is None:
                self.dim = len(vector)
            elif len(vector) != self.dim:
                raise EmbeddingDimensionError(
                    f"embedding 维度不一致：本实例已观测 {self.dim} 维，回包 {len(vector)} 维"
                    "（换模型须在知识库向量空间管理里新建空间并重建）")
            slots[index] = vector
        return [v for v in slots if v is not None]
