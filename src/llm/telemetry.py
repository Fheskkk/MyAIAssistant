"""llm/telemetry.py ——LLM 调用用量归一、调用锚点作用域与遥测写入。

我是：LLM 客户端层的遥测唯一入口——
- normalize_usage(payload 的 usage) → 统一 token 字段（供 llm_calls.jsonl 与
  监测花费估算消费）；
- call_scope(...) → 调用方补充 session_id/event_id/attempt/purpose/role 锚点
  （主对话、主动任务环），客户端完成一次上游调用时与自身 role/provider/model
  合并写出；
- emit_call(...) → 组装字段调用 common.logging.log_llm_call。

我不是：花费计算（llm/pricing）或监测聚合（adapters/web/monitor）。用量字段
只在回包确实带 usage 时写出——缺就缺，不估算、不伪造。
"""

from __future__ import annotations

from src.common.logging import call_scope, current_call_scope, log_llm_call
from src.llm import health as _health

_ERROR_FIELDS = ("error_code", "error_source", "http_status", "provider_code",
                 "request_id", "retryable")


__all__ = ["call_scope", "normalize_usage", "usage_from_payload", "emit_call"]


def _int(value: object) -> int | None:
    """token 数宽容解析：非负整数（整值浮点亦接受），bool/负数/非数 → None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if value != value or value < 0 or not value.is_integer():
            return None
        return int(value)
    return value if value >= 0 else None


def _first_int(*values: object) -> int | None:
    for value in values:
        parsed = _int(value)
        if parsed is not None:
            return parsed
    return None


def usage_from_payload(payload: object) -> dict | None:
    """从 OpenAI 兼容回包/chunk 里取 usage 对象（顶层；兼容 choices[0].usage 嵌套）。"""
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if isinstance(usage, dict) and usage:
        return usage
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        nested = choices[0].get("usage")
        if isinstance(nested, dict) and nested:
            return nested
    return None


def normalize_usage(raw: object) -> dict | None:
    """API usage → 归一 token 字段；无任何可用字段 → None。

    兼容形态：
    - OpenAI 兼容：prompt_tokens/completion_tokens/total_tokens，
      prompt_tokens_details.cached_tokens / cache_write_tokens；
    - DeepSeek：prompt_cache_hit_tokens / prompt_cache_miss_tokens；
    - Anthropic 风格：input_tokens / output_tokens / cache_read_input_tokens /
      cache_creation_input_tokens。

    返回（有输入/输出明细时）：
      prompt_tokens（输入总量=新增+缓存读+缓存写）、completion_tokens、total_tokens、
      input_tokens（未命中缓存的新增输入）、cache_read_tokens、cache_write_tokens、
      output_tokens。只有 total_tokens 可用时仅返回 {"total_tokens": n}。
    """
    if not isinstance(raw, dict) or not raw:
        return None
    prompt = _int(raw.get("prompt_tokens"))
    completion = _int(raw.get("completion_tokens"))
    style_input = _int(raw.get("input_tokens"))
    style_output = _int(raw.get("output_tokens"))
    total = _int(raw.get("total_tokens"))
    details = raw.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}

    cache_read = _first_int(
        details.get("cached_tokens"),
        raw.get("prompt_cache_hit_tokens"),
        raw.get("cache_read_input_tokens"),
    )
    cache_write = _first_int(
        details.get("cache_write_tokens"),
        details.get("cache_creation_tokens"),
        raw.get("cache_creation_input_tokens"),
    )
    if prompt is None:
        miss = _int(raw.get("prompt_cache_miss_tokens"))
        if miss is not None:
            prompt = miss + (cache_read or 0)

    output = completion if completion is not None else style_output
    if prompt is not None:
        total_input: int | None = prompt
        fresh: int | None = max(prompt - (cache_read or 0) - (cache_write or 0), 0)
    elif style_input is not None:
        fresh = style_input
        total_input = style_input + (cache_read or 0) + (cache_write or 0)
    else:
        total_input = None
        fresh = None
    if total_input is None and output is None and total is None:
        return None
    if total_input is None:
        return {"total_tokens": total}
    completion_total = output if output is not None else 0
    return {
        "prompt_tokens": total_input,
        "completion_tokens": completion_total,
        "total_tokens": total if total is not None else total_input + completion_total,
        "input_tokens": fresh if fresh is not None else total_input,
        "cache_read_tokens": cache_read or 0,
        "cache_write_tokens": cache_write or 0,
        "output_tokens": completion_total,
    }


def _error_fields(exc: BaseException | None) -> dict:
    if exc is None or not _health.is_channel_error(exc):
        return {}
    fields = {key: getattr(exc, key, None) for key in _ERROR_FIELDS}
    fields["error_type"] = type(exc).__name__
    return fields


def emit_call(*, provider: str, model: str, role: str = "", ok: bool,
              error: str = "", latency_ms: float, completion_chars: int = 0,
              usage: dict | None = None,
              error_exc: BaseException | None = None) -> None:
    """写一条 llm_calls.jsonl 记录（调用方锚点来自 call_scope，客户端字段优先）。"""
    scope = current_call_scope()
    fields: dict = {
        "provider": str(provider or ""),
        "model": str(model or "unknown"),
        "latency_ms": latency_ms,
        "completion_chars": int(completion_chars or 0),
        "ok": bool(ok),
        "error": error,
    }
    effective_role = scope.get("role") or role
    if effective_role:
        fields["role"] = str(effective_role)
    for key in ("session_id", "event_id", "attempt", "purpose"):
        if key in scope and scope[key] is not None:
            fields[key] = scope[key]
    if isinstance(usage, dict):
        fields.update(usage)
    fields.update(_error_fields(error_exc))
    log_llm_call(**fields)
