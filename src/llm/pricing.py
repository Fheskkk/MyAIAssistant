"""llm/pricing.py ——模型价格字段、币种与花费估算的纯计算面。

我是：模型库价格元数据的值域常量与纯函数——币种（CNY/USD，缺省 CNY）、
渠道计费方式（api/plan，缺省 api）、DeepSeek 峰谷时段判定与单次调用花费
估算。我不是：配置读写（provider_admin）、参考价拉取（reference_prices）
或遥测聚合（adapters/web/monitor）。

价格语义：
- 价目单位 = 每百万 token 的价格，币种由 `currency` 决定；人民币与美元分开
  统计，**不做汇率换算**。
- `price` 五键（input/output/cache_write/cache_hit_5m/cache_hit_1h）= 标准
  （峰时）价；可选 `off_peak` 同形 = 谷时价（缺键回退到标准价同键）。
- 分时规则（DeepSeek 公开口径）：北京时间周一至周五 9:00–12:00、14:00–18:00
  为峰时，其余时段、周末及中国法定节假日全天为谷时。法定节假日来自
  common.holidays 的 holidays 表（未配置时只按周末/时段判断）。
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

# 价格键（顺序即界面/落盘键序）与值域
PRICE_KEYS = ("input", "output", "cache_write", "cache_hit_5m", "cache_hit_1h")
CURRENCIES = ("CNY", "USD")
DEFAULT_CURRENCY = "CNY"
BILLING_MODES = ("api", "plan")
DEFAULT_BILLING = "api"

_CN_TZ = ZoneInfo("Asia/Shanghai")
# DeepSeek 峰时窗口（北京时间，左闭右开；仅周一至周五、非中国法定节假日）
_PEAK_HOURS = ((9, 12), (14, 18))
_MILLION = 1_000_000.0


def normalize_currency(value: object, default: str = DEFAULT_CURRENCY) -> str:
    """币种归一：合法值原样返回，其余回落缺省（读取面宽容；写面另行拒绝）。"""
    text = str(value or "").strip().upper()
    return text if text in CURRENCIES else default


def normalize_billing(value: object, default: str = DEFAULT_BILLING) -> str:
    """渠道计费方式归一：api/plan，其余回落 api（读取面宽容）。"""
    text = str(value or "").strip().lower()
    return text if text in BILLING_MODES else default


def price_number(value: object) -> float | None:
    """单个价格数值：非负有限数（bool/None/字符串 → None）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number < 0:  # NaN 或负数
        return None
    return number


def has_off_peak(price: object) -> bool:
    """该价格是否填了至少一项谷时价（空映射/全 null = 未启用分时价）。"""
    if not isinstance(price, dict):
        return False
    off = price.get("off_peak")
    if not isinstance(off, dict):
        return False
    return any(price_number(off.get(key)) is not None for key in PRICE_KEYS)


def is_deepseek_peak(at: datetime | None,
                     holidays: frozenset[date] = frozenset()) -> bool:
    """给定时刻是否落在 DeepSeek 峰时（北京时间工作日 9–12、14–18 点，节假日除外）。

    `at` 必须是带时区的时间；缺失/无时区按峰时处理（用标准价，保守不低估）。
    """
    if at is None or at.tzinfo is None:
        return True
    local = at.astimezone(_CN_TZ)
    if local.weekday() >= 5:
        return False
    if local.date() in holidays:
        return False
    hour = local.hour
    return any(start <= hour < end for start, end in _PEAK_HOURS)


def effective_price(price: dict, at: datetime | None = None,
                    holidays: frozenset[date] = frozenset()) -> dict[str, float | None]:
    """单次调用适用的五档价格：峰时/未填谷时价用标准价；谷时逐键用谷时价（缺则回退）。"""
    base = {key: price_number(price.get(key)) for key in PRICE_KEYS}
    if not has_off_peak(price) or is_deepseek_peak(at, holidays):
        return base
    off = price.get("off_peak") if isinstance(price.get("off_peak"), dict) else {}
    for key in PRICE_KEYS:
        value = price_number(off.get(key))
        if value is not None:
            base[key] = value
    return base


def _token_count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    number = float(value)
    if number != number or number <= 0:
        return 0
    return int(number)


def estimate_cost(usage: dict, price: dict, at: datetime | None = None,
                  holidays: frozenset[date] = frozenset()) -> float | None:
    """按归一后的 token 用量与价格估算花费；缺必要价格 → None（未定价）。

    usage 键：input_tokens（未命中缓存输入）/ output_tokens / cache_read_tokens /
    cache_write_tokens。缓存命中价缺省按 cache_hit_5m → cache_hit_1h → 输入价
    回退；缓存写入价缺省按 cache_write → 缓存命中价 → 输入价回退（与
    claude-code-router / OpenCode 的保守回退口径一致）。未用到的桶缺价不影响。
    """
    if not isinstance(usage, dict) or not isinstance(price, dict):
        return None
    units = effective_price(price, at, holidays)
    fresh = _token_count(usage.get("input_tokens"))
    output = _token_count(usage.get("output_tokens"))
    cache_read = _token_count(usage.get("cache_read_tokens"))
    cache_write = _token_count(usage.get("cache_write_tokens"))

    cache_hit_unit = units["cache_hit_5m"]
    if cache_hit_unit is None:
        cache_hit_unit = units["cache_hit_1h"]
    if cache_hit_unit is None:
        cache_hit_unit = units["input"]
    cache_write_unit = units["cache_write"]
    if cache_write_unit is None:
        cache_write_unit = cache_hit_unit

    parts: list[float | None] = [
        fresh * units["input"] / _MILLION if units["input"] is not None
        else (0.0 if fresh == 0 else None),
        output * units["output"] / _MILLION if units["output"] is not None
        else (0.0 if output == 0 else None),
        cache_read * cache_hit_unit / _MILLION if cache_hit_unit is not None
        else (0.0 if cache_read == 0 else None),
        cache_write * cache_write_unit / _MILLION if cache_write_unit is not None
        else (0.0 if cache_write == 0 else None),
    ]
    if any(part is None for part in parts):
        return None
    return round(sum(part for part in parts if part is not None), 10)
