"""llm_calls.jsonl 聚合：token 明细、人民币/美元分开估算、套餐/未定价/无用量与旧行兼容。"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.adapters.web import monitor as monitor_unit

SH = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 22, 20, 0, tzinfo=SH)

DEEPSEEK_PRICE = {
    "currency": "CNY",
    "input": 9.0, "output": 27.0, "cache_write": None,
    "cache_hit_5m": 0.30, "cache_hit_1h": None,
    "off_peak": {
        "input": 4.5, "output": 13.5, "cache_write": None,
        "cache_hit_5m": 0.15, "cache_hit_1h": None,
    },
}
KIMI_PRICE = {
    "currency": "USD",
    "input": 1.0, "output": 2.0, "cache_write": None,
    "cache_hit_5m": 0.1, "cache_hit_1h": None,
    "off_peak": None,
}
PRICE_BOOK = {
    "providers": {
        "deepseek": {"billing": "api"},
        "kimi": {"billing": "api"},
        "kimi_code": {"billing": "plan"},
        "ghost": {"billing": "api"},
    },
    "models": {
        "deepseek/deepseek-v4-pro": DEEPSEEK_PRICE,
        "kimi/kimi-k3.1-pro": KIMI_PRICE,
        "kimi_code/glm-x": KIMI_PRICE,
    },
}


def _record(ts: str, *, provider: str, model: str, role: str = "chat",
            inp: int | None = None, out: int | None = None,
            cache_read: int | None = None, cache_write: int | None = None,
            ok: bool = True) -> dict:
    rec: dict = {
        "ts": ts, "message": "llm_call", "stream": "llm",
        "provider": provider, "model": model, "role": role,
        "latency_ms": 100.0, "completion_chars": 10, "ok": ok, "error": "",
    }
    if inp is not None:
        completion = out or 0
        prompt = inp + (cache_read or 0) + (cache_write or 0)
        rec.update({
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "input_tokens": inp,
            "output_tokens": completion,
            "cache_read_tokens": cache_read or 0,
            "cache_write_tokens": cache_write or 0,
        })
    return rec


def _write_logs(tmp_path, records: list[dict], at: datetime = NOW):
    log_root = tmp_path / "logs"
    log_root.mkdir(parents=True, exist_ok=True)
    path = log_root / "llm_calls.jsonl"
    path.write_text(
        "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records) + "\n",
        encoding="utf-8")
    stamp = at.timestamp()
    os.utime(path, (stamp, stamp))
    return log_root


def _sample_records() -> list[dict]:
    return [
        _record("2026-12-22T10:00:00+08:00", provider="deepseek",
                model="deepseek-v4-pro", inp=1000, out=500, cache_read=200),
        _record("2026-12-22T12:30:00+08:00", provider="deepseek",
                model="deepseek-v4-pro", inp=1000, out=500, cache_read=200),
        _record("2026-12-22T18:30:00+08:00", provider="kimi",
                model="kimi-k3.1-pro", role="soul_refine", inp=100, out=50),
        _record("2026-12-22T19:00:00+08:00", provider="kimi_code",
                model="glm-x", role="task_runner", inp=10, out=5),
        _record("2026-12-22T19:05:00+08:00", provider="ghost", model="m", inp=10, out=5),
        # 旧格式行：无 provider、无 token 明细
        {"ts": "2026-12-22T19:10:00+08:00", "message": "llm_call", "stream": "llm",
         "model": "old-model", "role": "chat", "latency_ms": 100.0,
         "completion_chars": 4, "ok": True, "error": ""},
    ]


def test_llm_aggregation_tracks_tokens_costs_currencies_and_plan(tmp_path):
    log_root = _write_logs(tmp_path, _sample_records())

    body = monitor_unit.llm(log_root, "24h", NOW, PRICE_BOOK, frozenset())

    assert body["calls"] == 6
    assert body["tokens"] == 1700 + 1700 + 150 + 15 + 15
    assert body["usage"] == {
        "input_tokens": 2120, "output_tokens": 1060,
        "cache_read_tokens": 400, "cache_write_tokens": 0,
    }
    assert body["costs"] == [
        {"currency": "CNY", "amount": 0.03384},
        {"currency": "USD", "amount": 0.0002},
    ]
    assert body["plan_calls"] == 1
    assert body["unpriced_calls"] == 1
    assert body["no_usage_calls"] == 1

    refs = body["by_ref"]
    deepseek = refs["deepseek/deepseek-v4-pro"]
    assert deepseek["calls"] == 2
    assert deepseek["costs"] == [{"currency": "CNY", "amount": 0.03384}]
    assert deepseek["usage"]["input_tokens"] == 2000
    assert refs["kimi/kimi-k3.1-pro"]["costs"] == [
        {"currency": "USD", "amount": 0.0002}]
    assert refs["kimi_code/glm-x"]["plan_calls"] == 1
    assert refs["kimi_code/glm-x"]["costs"] == []
    assert refs["ghost/m"]["unpriced_calls"] == 1
    assert refs["old-model"]["no_usage_calls"] == 1
    assert refs["old-model"]["tokens"] is None

    chat = body["by_role"]["chat"]
    assert chat["calls"] == 4
    assert chat["costs"] == [{"currency": "CNY", "amount": 0.03384}]
    assert chat["unpriced_calls"] == 1 and chat["no_usage_calls"] == 1
    assert body["by_role"]["task_runner"]["plan_calls"] == 1


def test_llm_cost_applies_holiday_off_peak_and_weekend(tmp_path):
    holiday_records = [
        _record("2026-12-22T10:00:00+08:00", provider="deepseek",
                model="deepseek-v4-pro", inp=1000, out=500, cache_read=200),
    ]
    log_root = _write_logs(tmp_path, holiday_records)
    holiday_body = monitor_unit.llm(
        log_root, "24h", NOW, PRICE_BOOK, frozenset({date(2026, 12, 22)}))
    assert holiday_body["costs"] == [{"currency": "CNY", "amount": 0.01128}]

    weekend_records = [
        _record("2026-12-19T10:00:00+08:00", provider="deepseek",
                model="deepseek-v4-pro", inp=1000, out=500, cache_read=200),
    ]
    weekend_root = _write_logs(tmp_path / "weekend", weekend_records, at=NOW)
    weekend_body = monitor_unit.llm(
        weekend_root, "7d", NOW, PRICE_BOOK, frozenset())
    assert weekend_body["costs"] == [{"currency": "CNY", "amount": 0.01128}]


def test_llm_aggregation_without_price_book_keeps_counts_and_no_fake_cost(tmp_path):
    log_root = _write_logs(tmp_path, _sample_records())

    body = monitor_unit.llm(log_root, "24h", NOW)

    assert body["calls"] == 6
    assert body["usage"]["input_tokens"] == 2120
    assert body["costs"] == []
    assert body["plan_calls"] == 0 and body["unpriced_calls"] == 0
    assert body["no_usage_calls"] == 1


def test_monitor_llm_http_route_uses_provider_admin_snapshot(tmp_path):
    log_root = _write_logs(tmp_path, _sample_records())
    fake_pa = SimpleNamespace(pricing_snapshot=lambda: PRICE_BOOK)
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        provider_admin=fake_pa)
    adapter.monitor_log_dir = log_root
    adapter.monitor_clock = lambda: NOW
    client = TestClient(adapter.app)

    response = client.get("/monitor/llm?window=24h")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["calls"] == 6
    assert body["costs"] == [
        {"currency": "CNY", "amount": 0.03384},
        {"currency": "USD", "amount": 0.0002},
    ]
    assert "deepseek/deepseek-v4-pro" in body["by_ref"]
