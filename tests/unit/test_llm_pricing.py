"""模型价格元数据、DeepSeek 峰谷估算、用量归一与 models.dev 参考价映射（纯函数）。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src.llm import health
from src.llm import pricing
from src.llm import reference_prices
from src.llm import telemetry

SH = ZoneInfo("Asia/Shanghai")


# --------------------------------------------------------------- normalize_usage


def test_normalize_usage_openai_style_with_cached_details():
    usage = telemetry.normalize_usage({
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "total_tokens": 1200,
        "prompt_tokens_details": {"cached_tokens": 300, "cache_write_tokens": 50},
    })

    assert usage == {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "total_tokens": 1200,
        "input_tokens": 650,
        "cache_read_tokens": 300,
        "cache_write_tokens": 50,
        "output_tokens": 200,
    }


def test_normalize_usage_deepseek_cache_hit_and_miss():
    usage = telemetry.normalize_usage({
        "prompt_tokens": 900,
        "completion_tokens": 100,
        "total_tokens": 1000,
        "prompt_cache_hit_tokens": 400,
        "prompt_cache_miss_tokens": 500,
    })

    assert usage["input_tokens"] == 500
    assert usage["cache_read_tokens"] == 400
    assert usage["cache_write_tokens"] == 0
    assert usage["output_tokens"] == 100


def test_normalize_usage_anthropic_style_input_excludes_cache():
    usage = telemetry.normalize_usage({
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 50,
    })

    assert usage == {
        "prompt_tokens": 450,
        "completion_tokens": 20,
        "total_tokens": 470,
        "input_tokens": 100,
        "cache_read_tokens": 300,
        "cache_write_tokens": 50,
        "output_tokens": 20,
    }


def test_normalize_usage_embedding_without_completion_tokens():
    usage = telemetry.normalize_usage({"prompt_tokens": 12, "total_tokens": 12})

    assert usage["input_tokens"] == 12
    assert usage["output_tokens"] == 0
    assert usage["total_tokens"] == 12


def test_normalize_usage_total_only_and_missing():
    assert telemetry.normalize_usage({"total_tokens": 77}) == {"total_tokens": 77}
    assert telemetry.normalize_usage({}) is None
    assert telemetry.normalize_usage({"unrelated": 1}) is None
    assert telemetry.normalize_usage(["bad"]) is None
    assert telemetry.normalize_usage({"prompt_tokens": True}) is None


def test_usage_from_payload_accepts_choices_nested_usage():
    nested = {"choices": [{"usage": {"prompt_tokens": 3}}]}
    assert telemetry.usage_from_payload(nested) == {"prompt_tokens": 3}
    top = {"choices": [], "usage": {"prompt_tokens": 4}}
    assert telemetry.usage_from_payload(top) == {"prompt_tokens": 4}
    assert telemetry.usage_from_payload({"choices": []}) is None


# ------------------------------------------------------------------ pricing


def _price(**overrides):
    base = {
        "currency": "CNY",
        "input": 2.0,
        "output": 8.0,
        "cache_write": None,
        "cache_hit_5m": 0.5,
        "cache_hit_1h": None,
        "off_peak": None,
    }
    base.update(overrides)
    return base


def test_estimate_cost_uses_each_bucket_and_cache_fallbacks():
    usage = {"input_tokens": 1_000_000, "output_tokens": 500_000,
             "cache_read_tokens": 2_000_000, "cache_write_tokens": 0}
    cost = pricing.estimate_cost(usage, _price())
    assert cost == pytest.approx(2.0 + 4.0 + 1.0)

    # 缓存命中价缺省 → 回退输入价；缓存写入价缺省 → 回退命中价（再回退输入价）
    fallback = _price(cache_hit_5m=None, cache_hit_1h=None)
    usage2 = {"input_tokens": 0, "output_tokens": 0,
              "cache_read_tokens": 1_000_000, "cache_write_tokens": 1_000_000}
    assert pricing.estimate_cost(usage2, fallback) == pytest.approx(2.0 + 2.0)


def test_estimate_cost_returns_none_when_required_price_missing():
    usage = {"input_tokens": 10, "output_tokens": 5,
             "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert pricing.estimate_cost(usage, _price(input=None)) is None
    assert pricing.estimate_cost(usage, _price(output=None)) is None
    # 用不到的桶缺价不影响
    zero_out = {"input_tokens": 10, "output_tokens": 0,
                "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert pricing.estimate_cost(zero_out, _price(output=None)) == pytest.approx(20 / 1_000_000)


def test_off_peak_only_applies_outside_deepseek_peak_window():
    peak_price = _price(input=9.0, output=27.0, cache_hit_5m=0.30, off_peak={
        "input": 4.5, "output": 13.5, "cache_write": None,
        "cache_hit_5m": 0.15, "cache_hit_1h": None,
    })
    usage = {"input_tokens": 1000, "output_tokens": 500,
             "cache_read_tokens": 200, "cache_write_tokens": 0}
    holidays = frozenset()

    tuesday_peak = datetime(2026, 12, 22, 10, 0, tzinfo=SH)       # 周二 10:00 北京
    tuesday_gap = datetime(2026, 12, 22, 12, 30, tzinfo=SH)       # 午间谷时
    tuesday_evening = datetime(2026, 12, 22, 21, 0, tzinfo=SH)    # 晚间谷时
    saturday = datetime(2026, 12, 26, 10, 0, tzinfo=SH)
    holiday = datetime(2026, 12, 22, 10, 0, tzinfo=SH)

    assert pricing.is_deepseek_peak(tuesday_peak) is True
    assert pricing.is_deepseek_peak(tuesday_gap) is False
    assert pricing.is_deepseek_peak(tuesday_evening) is False
    assert pricing.is_deepseek_peak(saturday) is False
    assert pricing.is_deepseek_peak(holiday, frozenset({date(2026, 12, 22)})) is False
    # UTC 等价时刻（周二 02:00 UTC = 北京 10:00）同样判峰时
    assert pricing.is_deepseek_peak(datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)) is True

    peak_cost = (1000 * 9.0 + 500 * 27.0 + 200 * 0.30) / 1_000_000
    off_cost = (1000 * 4.5 + 500 * 13.5 + 200 * 0.15) / 1_000_000
    assert pricing.estimate_cost(usage, peak_price, tuesday_peak, holidays) == pytest.approx(peak_cost)
    assert pricing.estimate_cost(usage, peak_price, tuesday_gap, holidays) == pytest.approx(off_cost)
    assert pricing.estimate_cost(
        usage, peak_price, holiday, frozenset({date(2026, 12, 22)})) == pytest.approx(off_cost)
    assert pricing.is_deepseek_peak(datetime(2026, 12, 22, 10, 0)) is True  # 无时区按峰时


# ---------------------------------------------------------- reference_prices


def _models_dev_doc() -> dict:
    return {
        "deepseek": {
            "id": "deepseek",
            "api": "https://api.deepseek.com",
            "models": {
                "deepseek-v4-pro": {"cost": {
                    "input": 0.66, "output": 1.98, "cache_read": 0.022}},
                "deepseek-flash": {"cost": {
                    "input": 0.15, "output": 0.6, "cache_read": 0.003}},
            },
        },
        "moonshotai-cn": {
            "id": "moonshotai-cn",
            "api": "https://api.moonshot.cn/v1",
            "models": {
                "kimi-k3.1-pro": {"cost": {
                    "input": 1.94, "output": 10.1, "cache_read": 0.19,
                    "cache_write": 1.94}},
                "Kimi-Upper": {"cost": {"input": 1, "output": 2}},
            },
        },
    }


def test_reference_lookup_matches_base_url_and_maps_fields():
    doc = _models_dev_doc()
    result = reference_prices.lookup_prices(
        doc, "https://api.moonshot.cn/v1", ["kimi-k3.1-pro", "kimi-upper", "missing"])

    assert result["available"] is True
    assert result["matched_provider"] == "moonshotai-cn"
    assert result["missing"] == ["missing"]
    kimi = result["prices"]["kimi-k3.1-pro"]
    assert kimi["currency"] == "USD"
    assert kimi["off_peak"] is None
    assert kimi["price"] == {
        "input": 1.94, "output": 10.1, "cache_write": 1.94,
        "cache_hit_5m": 0.19, "cache_hit_1h": None,
    }
    # 大小写不敏感的回退匹配
    assert result["prices"]["kimi-upper"]["price"]["input"] == 1


def test_reference_lookup_deepseek_fills_peak_and_off_peak():
    result = reference_prices.lookup_prices(
        _models_dev_doc(), "https://api.deepseek.com/", ["deepseek-v4-pro"])

    assert result["matched_provider"] == "deepseek"
    entry = result["prices"]["deepseek-v4-pro"]
    assert entry["currency"] == "USD"
    assert entry["price"] == {
        "input": 1.32, "output": 3.96, "cache_write": None,
        "cache_hit_5m": 0.044, "cache_hit_1h": None,
    }
    assert entry["off_peak"] == {
        "input": 0.66, "output": 1.98, "cache_write": None,
        "cache_hit_5m": 0.022, "cache_hit_1h": None,
    }
    # 渠道地址带 /v1 也能匹配
    with_v1 = reference_prices.lookup_prices(
        _models_dev_doc(), "https://api.deepseek.com/v1", ["deepseek-v4-pro"])
    assert with_v1["matched_provider"] == "deepseek"


def test_reference_lookup_unknown_provider_or_bad_doc_degrades():
    doc = _models_dev_doc()
    unknown = reference_prices.lookup_prices(
        doc, "https://api.example.test/v1", ["m"])
    assert unknown["available"] is True
    assert unknown["matched_provider"] is None
    assert unknown["prices"] == {} and unknown["missing"] == ["m"]
    assert unknown["note"]

    bad = reference_prices.lookup_prices(["not-a-doc"], "https://api.deepseek.com", ["m"])
    assert bad["available"] is False
    assert bad["missing"] == ["m"]
    # 无 cost 的模型记为 missing
    doc["deepseek"]["models"]["no-cost"] = {}
    miss = reference_prices.lookup_prices(
        doc, "https://api.deepseek.com", ["no-cost"])
    assert miss["prices"] == {}
    assert miss["missing"] == ["no-cost"]


# ------------------------------------------------------------ telemetry emit


def test_call_scope_merges_anchors_and_emit_call_logs(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(telemetry, "log_llm_call", lambda **fields: captured.append(fields))

    with telemetry.call_scope(session_id="s1", event_id="e1", attempt=2):
        with telemetry.call_scope(purpose="proactive", role="task_runner"):
            telemetry.emit_call(
                provider="p", model="m", role="chat", ok=True,
                latency_ms=12.3, completion_chars=4,
                usage={"input_tokens": 1, "output_tokens": 2})

    assert len(captured) == 1
    record = captured[0]
    assert record["provider"] == "p" and record["model"] == "m"
    assert record["role"] == "task_runner"  # 作用域角色优先于客户端角色
    assert record["session_id"] == "s1" and record["event_id"] == "e1"
    assert record["attempt"] == 2 and record["purpose"] == "proactive"
    assert record["ok"] is True and record["error"] == ""
    assert record["input_tokens"] == 1 and record["output_tokens"] == 2

    # 退出作用域后锚点不残留
    telemetry.emit_call(provider="p", model="m", role="chat", ok=False,
                        error="boom", latency_ms=1.0)
    second = captured[1]
    assert second["role"] == "chat" and second["ok"] is False
    assert "session_id" not in second and "attempt" not in second


def test_emit_call_adds_channel_error_fields(monkeypatch):
    captured: list[dict] = []
    exc = health.LLMChannelError("bad", provider="p", model="m", info=health.FailureInfo(
        error_code="rate_limited", error_source="rate_limit", retryable=True,
        pause=False, http_status=429, provider_code="rate_limit_exceeded",
        request_id="req-1",
    ))
    monkeypatch.setattr(telemetry, "log_llm_call", lambda **fields: captured.append(fields))
    telemetry.emit_call(provider="p", model="m", role="chat", ok=False,
                        error=repr(exc), latency_ms=5.0, error_exc=exc)

    record = captured[0]
    assert record["ok"] is False
    assert record["error_code"] == "rate_limited"
    assert record["error_source"] == "rate_limit"
    assert record["http_status"] == 429
    assert record["provider_code"] == "rate_limit_exceeded"
    assert record["request_id"] == "req-1"
    assert record["retryable"] is True
    assert record["error_type"] == "LLMChannelError"
