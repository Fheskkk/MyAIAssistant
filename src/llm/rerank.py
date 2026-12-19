"""llm/rerank.py ——标准 Rerank 端点客户端（专用重排模型；不做对话打分）。

我是：`POST {base_url}{path}` 的重排客户端，请求体 `{model, query, documents[],
top_n}`，回包解析 `{"results":[{"index","relevance_score"}]}`（cohere 族：Cohere /
Jina / SiliconFlow / vLLM 的 `/v1/rerank`）或裸数组 `[{"index","score"}]`（TEI 的
`/rerank`）。鸭子面 `rerank(query, documents, top_n=None) -> [(index, score), ...]`
（按分数降序；**index 是上游的 0-based 下标**，映射回业务顺序归调用方——本模块
只做协议与校验，不改写编号语义）。我不是：召回/融合/降级——归 src/retrieval；
也不是聊天模型打分（旧 LLM 精排已移除：聊天模型永远不是重排模型）。

协议与路径：protocol ∈ {"cohere", "tei"}；路径缺省按协议（cohere → `/v1/rerank`，
tei → `/rerank`），可经调用方显式覆盖（base_url 自带版本段的渠道也能用）。
鉴权：`bearer`（Authorization: Bearer，缺省）/ `header`（自定义头名，如 Azure 式
api-key）/ `none`（本地无鉴权端点）；空密钥 = 不发鉴权头（本地哨兵同口径）。

错误面：非 2xx 与传输失败经 llm/health 归一（error_code 可透出到管理面）；回包
结构坏 = RerankResponseError（带 code：invalid_upstream_response /
rerank_empty_result / rerank_index_invalid / rerank_score_invalid）。客户端不重试
——处置权在检索面（回退融合序）。

预算：timeout 构造面必带（R2；显式 None = ValueError）。
"""

from __future__ import annotations

import httpx

from src.llm import health as _health

# 出厂超时（秒；memory.yaml retrieval.rerank_timeout 可调）
RERANK_TIMEOUT = 8.0
# 协议值域（cohere 的版本段 `/v1` 由渠道 base_url 是否已带 /v1 决定，见 default_path）
PROTOCOL_PATHS = {"cohere": "/v1/rerank", "tei": "/rerank"}
PROTOCOLS = tuple(PROTOCOL_PATHS)
AUTH_MODES = ("bearer", "header", "none")

# 回包解析错误码（管理面透出用；不是上游 HTTP 错误码）
ERR_INVALID_RESPONSE = "invalid_upstream_response"
ERR_EMPTY_RESULT = "rerank_empty_result"
ERR_INDEX_INVALID = "rerank_index_invalid"
ERR_SCORE_INVALID = "rerank_score_invalid"


class RerankResponseError(RuntimeError):
    """200 的回包本身不合协议（重试同输入不会变好）。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def default_path(protocol: str, base_url: str = "") -> str:
    """协议 + 渠道 base_url → 缺省路径（未知协议 = ValueError，不猜）。

    两种常见形态都覆盖：base_url 不带版本段（`https://api.cohere.com` →
    `/v1/rerank`），或已带 `/v1`（`https://api.siliconflow.cn/v1` → `/rerank`，
    避免拼成 `/v1/v1/rerank`）。TEI 两种都是 `/rerank`。
    """
    if protocol not in PROTOCOL_PATHS:
        raise ValueError(f"未知重排协议：{protocol!r}（{'/'.join(PROTOCOLS)}）")
    if protocol == "tei":
        return "/rerank"
    tail = str(base_url or "").strip().rstrip("/").lower()
    return "/rerank" if tail.endswith("/v1") else "/v1/rerank"


# 注册表协议名 → 本客户端协议名（registry 值域见 llm/registry.RERANK_PROTOCOLS）
REGISTRY_PROTOCOLS = {"rerank_cohere": "cohere", "rerank_tei": "tei"}


def resolve_protocol(configured: str, model: str, registry=None) -> tuple[str | None, str]:
    """重排协议解析 → (协议, 来源)。

    来源顺序：显式配置（memory.yaml retrieval.rerank_protocol）> 注册表按模型名
    登记的重排协议 > 未配置（None）。**不做任何猜测性兜底**：两者皆无 = 未配置，
    调用方按「不做重排」处理并在状态里指名原因。
    """
    value = str(configured or "").strip().lower()
    if value:
        return (value if value in PROTOCOL_PATHS else None), "config"
    try:
        if registry is None:
            from src.llm import registry as _registry

            registry = _registry.get_registry()
        matched = registry.rerank_protocol_for_model(model)
    except Exception:  # noqa: BLE001 — 注册表不可用 = 未配置（装配期另有拒绝面）
        matched = None
    if matched:
        return REGISTRY_PROTOCOLS.get(matched), "registry"
    return None, "none"


class RerankClient:
    """标准 Rerank 端点客户端（同步面；httpx.Client 每请求短连接）。"""

    def __init__(self, config, *, protocol: str, path: str | None = None,
                 auth: str = "bearer", auth_header: str | None = None,
                 timeout: float = RERANK_TIMEOUT, transport=None) -> None:
        if timeout is None:
            raise ValueError("RerankClient 构造禁止 timeout=None 裸覆盖（R2：必带 timeout）")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError(f"timeout 必须是正数（秒），得到 {timeout!r}")
        if auth not in AUTH_MODES:
            raise ValueError(f"未知重排鉴权模式：{auth!r}（{'/'.join(AUTH_MODES)}）")
        if auth == "header" and not str(auth_header or "").strip():
            raise ValueError("auth=header 时必须提供 auth_header（鉴权头名）")
        if protocol not in PROTOCOL_PATHS:
            raise ValueError(f"未知重排协议：{protocol!r}（{'/'.join(PROTOCOLS)}）")
        self._config = config
        self.protocol = str(protocol)
        self.path = str(path or "").strip() or default_path(
            self.protocol, getattr(config, "base_url", ""))
        if not self.path.startswith("/"):
            raise ValueError(f"重排路径须以 / 开头（拼在渠道 base_url 之后）：{self.path!r}")
        self._auth = auth
        self._auth_header = str(auth_header or "").strip() or None
        self._timeout = float(timeout)
        self.model = config.model  # 客户端自述模型名（管理面/状态面的展示源）
        self.provider = config.provider
        self._transport = transport  # httpx 传输注入缝（测试 MockTransport；生产 None）

    # ------------------------------------------------------------------ 请求面

    def _headers(self) -> dict:
        key = str(getattr(self._config, "api_key", "") or "")
        if not key or self._auth == "none":
            return {}
        if self._auth == "header":
            return {self._auth_header: key}
        return {"Authorization": f"Bearer {key}"}

    def rerank(self, query: str, documents, top_n: int | None = None) -> list[tuple[int, float]]:
        """查询 + 文档列表 → [(0-based 下标, 分数)]（降序）；空文档 = []（零请求）。"""
        docs = [str(doc) for doc in documents]
        if not docs:
            return []
        limit = len(docs) if top_n is None else int(top_n)
        limit = max(1, min(limit, len(docs)))
        body = {"model": self.model, "query": str(query or ""),
                "documents": docs, "top_n": limit}
        provider = str(getattr(self._config, "provider", "") or "")
        _health.ensure_available(provider, self.model)
        extra = {"transport": self._transport} if self._transport is not None else {}
        with httpx.Client(base_url=self._config.base_url, timeout=self._timeout, **extra) as client:
            try:
                response = client.post(self.path, json=body, headers=self._headers())
            except httpx.TransportError as exc:
                raise _health.transport_error(
                    exc, provider=provider, model=self.model) from exc
        _health.check_response(response, provider=provider, model=self.model)
        try:
            payload = response.json()
        except ValueError as exc:  # JSONDecodeError 与编码错误都是 ValueError
            raise RerankResponseError(
                "重排回包不是合法 JSON", code=ERR_INVALID_RESPONSE) from exc
        return self._parse(payload, len(docs))

    # ------------------------------------------------------------------ 解析面

    def _parse(self, payload, expected: int) -> list[tuple[int, float]]:
        if self.protocol == "tei":
            rows = payload if isinstance(payload, list) else None
            if rows is None:
                raise RerankResponseError(
                    "TEI 重排回包须为 JSON 数组", code=ERR_INVALID_RESPONSE)
        else:
            rows = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise RerankResponseError(
                    "重排回包缺 results 数组", code=ERR_INVALID_RESPONSE)
        if not rows:
            raise RerankResponseError("重排回包结果为空", code=ERR_EMPTY_RESULT)
        seen: dict[int, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise RerankResponseError(
                    "重排回包条目须为对象", code=ERR_INVALID_RESPONSE)
            index = row.get("index")
            if isinstance(index, bool) or not isinstance(index, int) \
                    or not 0 <= index < expected:
                raise RerankResponseError(
                    f"重排回包 index 非法（0-based，期望 0..{expected - 1}）：{index!r}",
                    code=ERR_INDEX_INVALID)
            raw = row.get("relevance_score", row.get("score"))
            try:
                score = float(raw)
            except (TypeError, ValueError, OverflowError):
                raise RerankResponseError(
                    f"重排回包条目缺可解析分数：{raw!r}",
                    code=ERR_SCORE_INVALID) from None
            if index in seen:  # 重复下标：保留高分（同一下标出现多次）
                seen[index] = max(seen[index], score)
            else:
                seen[index] = score
        ranked = sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))
        return ranked
