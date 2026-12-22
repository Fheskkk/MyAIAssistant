"""llm/reference_prices.py ——models.dev 公开参考价的纯映射面。

我是：把 models.dev 的 `api.json`（providers → models → cost，USD / 百万
tokens）按渠道 base_url 与模型名映射成模型库价格形状的纯函数。我不是：
网络请求或缓存（provider_admin 经注入的 http_get 拉取并缓存）。

映射规则：
- 渠道 base_url 对 models.dev provider 的 `api` 地址（规范化：小写
  scheme/host、去尾斜杠、忽略末尾 `/v1`），不做模糊/主机级猜测；未命中
  → 全部模型记为 missing。
- 模型名精确匹配 models.dev 的模型键，再试小写匹配。
- cost.input/output/cache_read/cache_write → input/output/cache_hit_5m/
  cache_write；cache_hit_1h 留空；币种固定 USD（不换算）。上下文分段价
  （tiers）本轮不存，取基础价。
- DeepSeek：models.dev 基础价是谷时价，官方口径谷时价为峰时价一半 →
  自动填 `price` = 基础价 ×2（峰时/标准价），`off_peak` = 基础价（谷时价）。
"""

from __future__ import annotations

from urllib.parse import urlsplit

from src.llm import pricing as _pricing

MODELS_DEV_URL = "https://models.dev/api.json"
REFERENCE_SOURCE = "models.dev"
REFERENCE_CURRENCY = "USD"
# 内存缓存时长：成功 6 小时（CC Switch 同量级），失败 60 秒（避免离线时反复等超时）
REFERENCE_TTL_SECONDS = 6 * 3600
REFERENCE_FAILURE_TTL_SECONDS = 60.0

_DEEPSEEK_HOST = "https://api.deepseek.com"


def normalize_base_url(raw: object) -> str:
    """base_url 规范化（比较用）：小写 scheme/host、去尾斜杠、忽略末尾 `/v1`。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.scheme or not parts.netloc:
        return ""
    path = parts.path.rstrip("/")
    if path.lower().endswith("/v1"):
        path = path[:-3].rstrip("/")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"


def _match_provider(doc: object, base_url: object) -> tuple[str | None, dict | None]:
    """按规范化 base_url 匹配 models.dev provider（按 provider id 排序确定性取首个）。"""
    if not isinstance(doc, dict):
        return None, None
    target = normalize_base_url(base_url)
    if not target:
        return None, None
    for provider_id in sorted(str(key) for key in doc):
        provider = doc.get(provider_id)
        if not isinstance(provider, dict):
            continue
        api = provider.get("api")
        if isinstance(api, str) and normalize_base_url(api) == target:
            return provider_id, provider
    return None, None


def _map_cost(cost: object, *, deepseek: bool) -> dict | None:
    """models.dev cost 映射为 {currency, price, off_peak}；无任何有效价格 → None。"""
    if not isinstance(cost, dict):
        return None
    base = {
        "input": _pricing.price_number(cost.get("input")),
        "output": _pricing.price_number(cost.get("output")),
        "cache_write": _pricing.price_number(cost.get("cache_write")),
        "cache_hit_5m": _pricing.price_number(cost.get("cache_read")),
        "cache_hit_1h": None,
    }
    if all(value is None for value in base.values()):
        return None
    if not deepseek:
        return {"currency": REFERENCE_CURRENCY, "price": base, "off_peak": None}
    # DeepSeek：models.dev 基础价 = 谷时价；峰时 = 谷时 ×2（官方：谷时为峰时一半）
    off_peak = dict(base)
    peak = {
        key: (value * 2 if value is not None else None)
        for key, value in base.items()
    }
    return {"currency": REFERENCE_CURRENCY, "price": peak, "off_peak": off_peak}


def lookup_prices(doc: object, base_url: object,
                  models: list[str]) -> dict:
    """按渠道 base_url 与请求的模型名查询参考价（纯函数）。

    返回 {source, available, matched_provider, prices: {模型名: {currency, price,
    off_peak}}, missing: [模型名]}；结构不可用也按 available=False 降级。
    """
    result: dict = {
        "source": REFERENCE_SOURCE,
        "available": True,
        "matched_provider": None,
        "prices": {},
        "missing": [],
    }
    if not isinstance(doc, dict):
        result["available"] = False
        result["note"] = f"{REFERENCE_SOURCE} 数据不可用"
        result["missing"] = list(models)
        return result
    provider_id, provider = _match_provider(doc, base_url)
    if provider is None or provider_id is None:
        result["missing"] = list(models)
        result["note"] = "未匹配到该渠道地址对应的公开价目"
        return result
    result["matched_provider"] = provider_id
    md_models = provider.get("models")
    if not isinstance(md_models, dict):
        result["missing"] = list(models)
        return result
    lower_index = {str(key).lower(): str(key) for key in md_models}
    deepseek = (provider_id == "deepseek"
                or normalize_base_url(base_url) == _DEEPSEEK_HOST)
    for model in models:
        name = str(model)
        actual = name if name in md_models else lower_index.get(name.lower())
        entry = md_models.get(actual) if actual is not None else None
        cost = entry.get("cost") if isinstance(entry, dict) else None
        mapped = _map_cost(cost, deepseek=deepseek)
        if mapped is None:
            result["missing"].append(name)
            continue
        result["prices"][name] = mapped
    return result
