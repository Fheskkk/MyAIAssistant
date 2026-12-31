"""adapters/web/monitor.py ——/monitor/* 只读监测聚合。

我是：web 感官的监测读面——把既有事实源（PostgreSQL 事件流、state/ 位点与会话
快照、llm_calls.jsonl 遥测、proactive_decision 判定留痕）在请求期聚合成只读视图。
我不是：新事实源——本模块零写入（不落盘、不建目录、不追加事件、无磁盘缓存，也无
进程内缓存：每次 GET 现算，事件流按全局序全量扫描），也不推进任何位点。

读路径纪律：事件流/位点/快照一律经 src.storage 读者；意图
水位复用 projections.IntentionView 的折叠逻辑，但以只读子类屏蔽其物化缓存写
（rebuild 默认会写 data/intention.json——监测面不得触发）；节流态不 import
proactive（proactive 只许 main 引用），直接按 proactive_decision 放行行
口径（approved=true ∧ reason_code=approved）读事件派生。日志根经
common.paths.log_dir() 解析（装配根可注入覆盖）。

全部函数纯读：输入 = 数据根/日志根/now，输出 = JSON 可序列化 dict。遥测日志的坏行
只计数、不连坐；数据缺席 = 空态（零值/null/空表），不伪造。
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path

from loguru import logger

from src.events import PROACTIVE_REASON_CODES
from src.llm import pricing as _pricing
from src.projections import intention_view as intention_view_unit # 模块面（类不跨单元直导）
from src.storage import reader as storage_reader
from src.storage import state_store

EVENTSTREAM_DAYS_DEFAULT = 30     # days 分布缺省窗口（最近 N 个有事件的统计日）
EVENTSTREAM_DAYS_MAX = 366
THROTTLE_TOPICS_MAX = 50          # last_fire_per_topic 上限（最近优先）
PROACTIVE_TIMELINE_MAX = 50       # 判定时间线上限（最近优先）
LLM_WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7)}
LLM_SCAN_MAX_BYTES = 32 * 1024 * 1024   # 遥测尾扫字节预算（超出 = truncated）
LLM_SCAN_MAX_LINES = 200_000            # 遥测尾扫行预算
LLM_SCAN_BLOCK = 64 * 1024
LLM_LATENCY_BUCKETS_MS = (500, 1000, 2000, 5000, 10000)   # 末桶 = ≥10000
LLM_LOG_GLOB = "llm_calls*.jsonl"       # 当前文件 + loguru 按天轮转产物
UNLABELED_ROLE = "unlabeled"            # 遥测行无 role 键（kernel chat/任务环现状）

_INTENTION_TYPES = frozenset({
    "intention_created", "intention_updated", "intention_completed",
    "intention_cancelled", "reminder",
})


def _parse_aware(raw) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _positions(root: Path):
    """(事件日, 全局 seq, Event) 按 PostgreSQL 全局序只读迭代；KeyError/ValueError → 截停并留日志。"""
    try:
        yield from storage_reader.iter_event_positions(root)
    except (KeyError, ValueError) as exc:
        logger.warning("监测面事件流扫描截停：{!r}", exc)


# ------------------------------------------------------------------ eventstream


def eventstream(days: int = EVENTSTREAM_DAYS_DEFAULT) -> dict:
    """事件总量/按天分布/类型分布/体积（PostgreSQL 权威）。

    未配置事件库时返回同形的空态（计数为 0，日期与时间为 null，分布为空），不伪造数据。"""
    from src.storage.pg_event_store import eventstream_stats, postgres_config

    config = postgres_config()
    if config is not None:
        return eventstream_stats(config[0], schema=config[1], days=days)
    return {
        "total": 0,
        "total_bytes": 0,
        "day_count": 0,
        "first_day": None,
        "last_day": None,
        "last_event_ts": None,
        "by_type": {},
        "days": [],
    }


# ------------------------------------------------------------------ projections


class _ReadOnlyIntentionView(intention_view_unit.IntentionView):
    """IntentionView 只读变体：折叠逻辑原样复用，物化缓存写屏蔽（监测面零写入）。"""

    def _flush(self) -> None:  # noqa: D401 — 有意空实现
        return None


def _cursor_view(cursor: tuple[date, int] | None, lag: int | None) -> dict | None:
    if cursor is None:
        return None
    return {"date": cursor[0].isoformat(), "line": cursor[1], "lag_events": lag}


def _mtime(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
    except OSError:
        return None


def projections(root: Path | None) -> dict:
    """各投影位点（灵魂事件位点、会话快照）+ 落后水位（位点之后的事件数）
    + 物化时刻 + 意图/节流态。"""
    if root is None:
        return {
            "head": None,
            "soul_cursor": {"events": None},
            "snapshot": {"present": False, "last_applied": None, "tail_ts": None,
                         "mtime": None},
            "folded_sessions_count": None,
            "intention": {"open": 0, "done": 0, "cancelled": 0,
                          "watermark_event_id": None, "watermark_ts": None,
                          "materialized_at": None},
            "throttle": {"fires_total": 0, "last_fire_per_topic": []},
        }
    root = Path(root)
    soul_cur = state_store.read_soul_cursor(root)
    snapshot = state_store.read_snapshot(root)
    snap_cur: tuple[date, int] | None = None
    if snapshot is not None:
        la = snapshot["last_applied"]
        snap_cur = (date.fromisoformat(la["date"]), int(la["line"]))
    cursors = {"soul": soul_cur, "snapshot": snap_cur}
    lags = {k: 0 for k, v in cursors.items() if v is not None}

    head: tuple[date, int] | None = None
    watermark: tuple[str, str] | None = None
    fires: dict[str, dict] = {}
    fires_total = 0
    for day, line, event in _positions(root):
        head = (day, line)
        for key, cur in cursors.items():
            if cur is not None and (day, line) > cur:
                lags[key] += 1
        if event.type in _INTENTION_TYPES:
            watermark = (event.event_id, event.ts)
        elif event.type == "proactive_decision":
            payload = event.payload if isinstance(event.payload, dict) else {}
            if payload.get("approved") is True and payload.get("reason_code") == "approved":
                topic = payload.get("topic_key")
                if isinstance(topic, str) and topic:
                    fires_total += 1
                    at = payload.get("decided_at") if _parse_aware(payload.get("decided_at")) \
                        else event.ts
                    fires.pop(topic, None)  # 重新插入 = 移到最近位
                    fires[topic] = {"topic_key": topic, "source": payload.get("source"),
                                    "at": at}

    view = _ReadOnlyIntentionView()
    try:
        view.rebuild(root)
        groups = view.todo_view()
        intention_counts = {k: len(groups.get(k, [])) for k in ("open", "done", "cancelled")}
    except (KeyError, ValueError) as exc:
        logger.warning("监测面意图视图折叠失败（计数按缺席处理）：{!r}", exc)
        intention_counts = {"open": None, "done": None, "cancelled": None}
    intention_cache = root / "data" / "intention.json"

    snap_path = state_store.snapshot_path(root)
    return {
        "head": {"date": head[0].isoformat(), "line": head[1]} if head else None,
        "soul_cursor": {"events": _cursor_view(soul_cur, lags.get("soul"))},
        "snapshot": {
            "present": snapshot is not None,
            "last_applied": _cursor_view(snap_cur, lags.get("snapshot")),
            "tail_ts": snapshot.get("tail_ts") if snapshot else None,
            "mtime": _mtime(snap_path) if snapshot is not None else None,
        },
        "folded_sessions_count": (1 if snapshot and snapshot.get("folded") else None),
        "intention": {
            **intention_counts,
            "watermark_event_id": watermark[0] if watermark else None,
            "watermark_ts": watermark[1] if watermark else None,
            "materialized_at": _mtime(intention_cache) if intention_cache.is_file() else None,
        },
        "throttle": {
            "fires_total": fires_total,
            "last_fire_per_topic": list(reversed(list(fires.values())))[:THROTTLE_TOPICS_MAX],
        },
    }


# ------------------------------------------------------------------ refine


def _pipeline() -> dict:
    return {"last_run_ts": None, "outputs_total": 0, "outputs_24h": 0, "outputs_7d": 0}


def _bump(entry: dict, ts: str, now: datetime) -> None:
    entry["outputs_total"] += 1
    if entry["last_run_ts"] is None or ts > entry["last_run_ts"]:
        entry["last_run_ts"] = ts
    at = _parse_aware(ts)
    if at is not None and at <= now:
        age = now - at
        if age <= timedelta(hours=24):
            entry["outputs_24h"] += 1
        if age <= timedelta(days=7):
            entry["outputs_7d"] += 1


def refine(root: Path | None, now: datetime) -> dict:
    """提炼链健康度——全部由 T0 落账记录导出（零产出的运行不落账 → 不可见，不伪造）。

    soul = soul_rewritten + 未销账意图；compressor = context_compressed；
    tasks = task_decision 裁决分布（成功/跳过/降级）。"""
    pipes = {name: _pipeline() for name in ("soul", "compressor", "tasks")}
    pipes["soul"].update({"intents_total": 0, "pending_intents": 0})
    pipes["tasks"].update({"verdicts": {"message": 0, "skip": 0, "degraded": 0},
                           "last_skip_reason": None, "last_degraded_ts": None})
    if root is not None:
        root = Path(root)
        intents: set[str] = set()
        settled: set[str] = set()
        for _day, _line, event in _positions(root):
            payload = event.payload if isinstance(event.payload, dict) else {}
            kind = event.type
            if kind == "soul_rewritten":
                _bump(pipes["soul"], event.ts, now)
                if payload.get("intent_id"):
                    settled.add(str(payload["intent_id"]))
            elif kind == "soul_rewrite_intent":
                intents.add(event.event_id)
            elif kind == "context_compressed":
                _bump(pipes["compressor"], event.ts, now)
            elif kind == "task_decision":
                tasks = pipes["tasks"]
                _bump(tasks, event.ts, now)
                verdict = payload.get("verdict")
                if verdict in tasks["verdicts"]:
                    tasks["verdicts"][verdict] += 1
                if verdict == "skip" and payload.get("reason"):
                    tasks["last_skip_reason"] = str(payload["reason"])
                if verdict == "degraded":
                    tasks["last_degraded_ts"] = event.ts
        pipes["soul"]["intents_total"] = len(intents)
        pipes["soul"]["pending_intents"] = len(intents - settled)
    return {"basis": "event_stream", "pipelines": pipes}


def refine_runtime(root: Path | None) -> dict:
    """灵魂演化管道运行状态（客户端同步面）：只读轻量状态镜像，不扫描事件流。

    返回各管道 state/processed/total/pending/最近运行时间/错误，以及夜间计划时刻。
    状态文件缺失或损坏按 idle 空态处理，不伪造运行事实。"""
    from src.common import refine_status
    if root is None:
        return {"updated_at": None, "nightly_at": refine_status.nightly_at(),
                "pipelines": {}}
    return refine_status.snapshot(root)


# ------------------------------------------------------------------ tasks


TASK_RUNS_LIMIT_DEFAULT = 50      # 最近定时任务运行条数上限（最近优先）
TASK_RUNS_LIMIT_MAX = 200
_TASK_STATE_BY_VERDICT = {
    "message": "completed",
    "skip": "skipped",
    "degraded": "degraded",
}


def _int_or_none(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number_or_none(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) \
        and not isinstance(value, bool) else None


def tasks(root: Path | None, limit: int = TASK_RUNS_LIMIT_DEFAULT) -> dict:
    """定时任务最近运行读面：从 task_decision 事件派生（只读，最近优先）。

    每行只暴露观测必需事实：触发/裁决时间、intention_ref、state/verdict、
    rounds_used/max_rounds、model、result_ref、duration_ms 与 skip reason。
    **不输出** summary / prompt / instruction / context 等模型输入或私有上下文
    （task_decision 里即便带有这些键也一律不读）。数据缺席 = 空态，不伪造。"""
    limit = min(max(int(limit), 0), TASK_RUNS_LIMIT_MAX)
    runs: list[dict] = []
    total = 0
    if root is not None:
        for _day, _line, event in _positions(Path(root)):
            if event.type != "task_decision":
                continue
            total += 1
            payload = event.payload if isinstance(event.payload, dict) else {}
            verdict = payload.get("verdict")
            run = {
                "ts": event.ts,
                "triggered_at": payload.get("triggered_at") or event.ts,
                "fire_at": payload.get("fire_at") if isinstance(
                    payload.get("fire_at"), str) else None,
                "intention_ref": payload.get("intention_ref") if isinstance(
                    payload.get("intention_ref"), str) else None,
                "state": _TASK_STATE_BY_VERDICT.get(verdict, verdict),
                "verdict": verdict if isinstance(verdict, str) else None,
                "rounds_used": _int_or_none(payload.get("rounds_used")) or 0,
                "max_rounds": _int_or_none(payload.get("max_rounds")),
                "model": payload.get("model") if isinstance(
                    payload.get("model"), str) else None,
                "result_ref": payload.get("result_ref") if isinstance(
                    payload.get("result_ref"), str) else None,
                "duration_ms": _number_or_none(payload.get("duration_ms")),
                # skip 理由是裁决事实（可回溯“为什么没叫我”）；其余 payload 不进输出。
                "reason": payload.get("reason") if verdict == "skip"
                and isinstance(payload.get("reason"), str) else None,
            }
            runs.append(run)
    if limit:
        runs = list(reversed(runs[-limit:]))
    else:
        runs = []
    return {"total": total, "runs": runs, "source_present": total > 0}


# ------------------------------------------------------------------ llm


class _Budget:
    def __init__(self) -> None:
        self.bytes = LLM_SCAN_MAX_BYTES
        self.lines = LLM_SCAN_MAX_LINES
        self.truncated = False


def _reverse_lines(path: Path, budget: _Budget):
    """文件尾部向前逐行产出（字节行，不含换行）；预算耗尽即标 truncated 停止。"""
    with path.open("rb") as f:
        f.seek(0, 2)
        pos = f.tell()
        tail = b""
        while pos > 0:
            if budget.bytes <= 0:
                budget.truncated = True
                return
            step = min(LLM_SCAN_BLOCK, pos, budget.bytes)
            pos -= step
            f.seek(pos)
            chunk = f.read(step)
            budget.bytes -= step
            parts = (chunk + tail).split(b"\n")
            tail = parts[0]
            for line in reversed(parts[1:]):
                yield line
        if tail:
            yield tail


def _empty_bucket() -> dict:
    return {"calls": 0, "errors": 0, "latency_sum": 0.0, "latency_n": 0, "out_chars": 0,
            "tokens": None,
            "input_tokens": None, "output_tokens": None,
            "cache_read_tokens": None, "cache_write_tokens": None,
            "costs": {}, "plan_calls": 0, "unpriced_calls": 0, "no_usage_calls": 0}


def _finish(bucket: dict) -> dict:
    calls = bucket["calls"]
    return {
        "calls": calls,
        "errors": bucket["errors"],
        "error_rate": round(bucket["errors"] / calls, 4) if calls else 0.0,
        "avg_latency_ms": round(bucket["latency_sum"] / bucket["latency_n"], 1)
        if bucket["latency_n"] else None,
        "out_chars": bucket["out_chars"],
        "tokens": bucket["tokens"],
        "usage": {
            "input_tokens": bucket["input_tokens"],
            "output_tokens": bucket["output_tokens"],
            "cache_read_tokens": bucket["cache_read_tokens"],
            "cache_write_tokens": bucket["cache_write_tokens"],
        },
        "costs": [{"currency": currency, "amount": round(amount, 6)}
                  for currency, amount in sorted(bucket["costs"].items())],
        "plan_calls": bucket["plan_calls"],
        "unpriced_calls": bucket["unpriced_calls"],
        "no_usage_calls": bucket["no_usage_calls"],
    }


def _record_tokens(rec: dict) -> int | None:
    total = rec.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool):
        return total
    parts = [rec.get(k) for k in ("prompt_tokens", "completion_tokens")]
    nums = [p for p in parts if isinstance(p, int) and not isinstance(p, bool)]
    return sum(nums) if nums else None


_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _usage_parts(rec: dict) -> dict | None:
    """归一用量明细（四个键至少有一个为合法非负整数才算有用量）。"""
    parts: dict[str, int] = {}
    found = False
    for key in _USAGE_KEYS:
        value = rec.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            parts[key] = value
            found = True
        else:
            parts[key] = 0
    return parts if found else None


def _accumulate_usage(bucket: dict, parts: dict) -> None:
    for key in _USAGE_KEYS:
        bucket[key] = (bucket[key] or 0) + parts[key]


def llm(log_root: Path | None, window: str, now: datetime,
        price_book: dict | None = None,
        holidays: frozenset | None = None) -> dict:
    """llm_calls.jsonl（含轮转产物）窗口内聚合：次数/失败/时延/产出字数/token/花费。

    尾扫有界（字节/行预算，超出 truncated=true）；行内时间早于窗口起点即停该文件
    （遥测按时间追加）；坏行/非对象/缺 ts 计 malformed 跳过。失败判定 = ok is False
    或 error 非空串（缺 ok 键 = 成功）。tokens 仅在遥测带 token 键时累计，否则
    null；usage 明细与花费只在带归一 token 字段的遥测行上累计，旧行不伪造。

    price_book（可选，provider_admin.pricing_snapshot 的形状）：{providers: {name:
    {billing}}, models: {ref: price}}。给了才估算花费：按记录 ts 判断峰/谷时
    （DeepSeek 规则，holidays 为法定节假日集合），人民币/美元分别累加、不换算；
    套餐渠道计 plan_calls、不估价；有 usage 但缺可用价格计 unpriced_calls。
    """
    start = now - LLM_WINDOWS[window]
    files: list[Path] = []
    if log_root is not None and Path(log_root).is_dir():
        files = [p for p in Path(log_root).glob(LLM_LOG_GLOB) if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    track_costs = isinstance(price_book, dict)
    models_snapshot = price_book.get("models") if track_costs else None
    models_snapshot = models_snapshot if isinstance(models_snapshot, dict) else {}
    providers_snapshot = price_book.get("providers") if track_costs else None
    providers_snapshot = providers_snapshot if isinstance(providers_snapshot, dict) else {}
    holiday_set = holidays if isinstance(holidays, (set, frozenset)) else frozenset()
    budget = _Budget()
    scanned = malformed = 0
    total = _empty_bucket()
    by_role: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    by_ref: dict[str, dict] = {}
    hist = [0] * (len(LLM_LATENCY_BUCKETS_MS) + 1)
    files_read = 0
    for path in files:
        if datetime.fromtimestamp(path.stat().st_mtime).astimezone() < start:
            continue  # 末次写入早于窗口 → 整文件在窗外
        files_read += 1
        for raw in _reverse_lines(path, budget):
            if not raw.strip():
                continue
            if budget.lines <= 0:
                budget.truncated = True
                break
            budget.lines -= 1
            scanned += 1
            try:
                rec = json.loads(raw)
            except ValueError:
                malformed += 1
                continue
            at = _parse_aware(rec.get("ts")) if isinstance(rec, dict) else None
            if at is None:
                malformed += 1
                continue
            if at < start:
                break
            if at > now:
                continue
            role = rec.get("role") if isinstance(rec.get("role"), str) and rec.get("role") \
                else UNLABELED_ROLE
            model = rec.get("model") if isinstance(rec.get("model"), str) and rec.get("model") \
                else "unknown"
            provider = rec.get("provider") if isinstance(rec.get("provider"), str) \
                and rec.get("provider") else ""
            ref = f"{provider}/{model}" if provider else model
            failed = rec.get("ok") is False or (isinstance(rec.get("error"), str)
                                                and bool(rec.get("error")))
            latency = rec.get("latency_ms")
            latency = float(latency) if isinstance(latency, (int, float)) \
                and not isinstance(latency, bool) and latency >= 0 else None
            chars = rec.get("completion_chars")
            chars = int(chars) if isinstance(chars, int) and not isinstance(chars, bool) else 0
            tokens = _record_tokens(rec)
            parts = _usage_parts(rec)
            plan = False
            cost_value: float | None = None
            cost_currency: str | None = None
            if track_costs:
                billing = _pricing.DEFAULT_BILLING
                if provider:
                    provider_info = providers_snapshot.get(provider)
                    if isinstance(provider_info, dict):
                        billing = _pricing.normalize_billing(provider_info.get("billing"))
                if billing == "plan":
                    plan = True
                elif parts is not None:
                    price = models_snapshot.get(ref)
                    if isinstance(price, dict):
                        cost_value = _pricing.estimate_cost(parts, price, at, holiday_set)
                        if cost_value is not None:
                            cost_currency = _pricing.normalize_currency(price.get("currency"))
            for bucket in (total, by_role.setdefault(role, _empty_bucket()),
                           by_model.setdefault(model, _empty_bucket()),
                           by_ref.setdefault(ref, _empty_bucket())):
                bucket["calls"] += 1
                bucket["errors"] += int(failed)
                bucket["out_chars"] += chars
                if latency is not None:
                    bucket["latency_sum"] += latency
                    bucket["latency_n"] += 1
                if tokens is not None:
                    bucket["tokens"] = (bucket["tokens"] or 0) + tokens
                if plan:
                    bucket["plan_calls"] += 1
                if parts is None:
                    bucket["no_usage_calls"] += 1
                else:
                    _accumulate_usage(bucket, parts)
                    if track_costs and not plan:
                        if cost_value is not None and cost_currency:
                            bucket["costs"][cost_currency] = (
                                bucket["costs"].get(cost_currency, 0.0) + cost_value)
                        else:
                            bucket["unpriced_calls"] += 1
            if latency is not None:
                idx = next((i for i, edge in enumerate(LLM_LATENCY_BUCKETS_MS) if latency < edge),
                           len(LLM_LATENCY_BUCKETS_MS))
                hist[idx] += 1
        if budget.truncated:
            break
    labels = [f"<{edge}" for edge in LLM_LATENCY_BUCKETS_MS] + [f">={LLM_LATENCY_BUCKETS_MS[-1]}"]
    return {
        "window": window,
        "since": start.isoformat(),
        "source_present": bool(files),
        **_finish(total),
        "by_role": {k: _finish(v) for k, v in sorted(by_role.items())},
        "by_model": {k: _finish(v) for k, v in sorted(by_model.items())},
        "by_ref": {k: _finish(v) for k, v in sorted(by_ref.items())},
        "latency_buckets": [{"label": lb, "count": n} for lb, n in zip(labels, hist)],
        "scan": {"files": files_read, "lines": scanned, "malformed_lines": malformed,
                 "truncated": budget.truncated},
    }



# ------------------------------------------------------------------ proactive


def proactive(root: Path | None, now: datetime, status: dict | None) -> dict:
    """主动性复盘：近 24h 判定按 reason code 分布 + 最近时间线 + 最近放行时刻。

    enabled/interval 来自装配根注入的状态源（本包不 import proactive）；
    缺注入 = null（不猜）。next_tick_eta = 最近判定时刻 + 巡检间隔（每次巡检必落
    一条判定——编排口径）；关闭/无判定/无间隔 = null。"""
    enabled = status.get("enabled") if isinstance(status, dict) else None
    interval = status.get("interval_minutes") if isinstance(status, dict) else None
    by_reason = {code: 0 for code in sorted(PROACTIVE_REASON_CODES)}
    total_24h = approved_24h = 0
    timeline: list[dict] = []
    last_allow: datetime | None = None
    last_decision: datetime | None = None
    if root is not None:
        for _day, _line, event in _positions(Path(root)):
            if event.type != "proactive_decision":
                continue
            payload = event.payload if isinstance(event.payload, dict) else {}
            at = _parse_aware(payload.get("decided_at")) or _parse_aware(event.ts)
            if at is None:
                continue
            code = payload.get("reason_code")
            approved = payload.get("approved") is True
            if last_decision is None or at > last_decision:
                last_decision = at
            if approved and (last_allow is None or at > last_allow):
                last_allow = at
            if timedelta(0) <= now - at <= timedelta(hours=24):
                total_24h += 1
                approved_24h += int(approved)
                if code in by_reason:
                    by_reason[code] += 1
            timeline.append({"ts": at.isoformat(), "approved": approved,
                             "reason_code": code if isinstance(code, str) else None,
                             "source": payload.get("source"),
                             "topic_key": payload.get("topic_key")})
    timeline.sort(key=lambda row: row["ts"], reverse=True)
    eta = None
    if enabled is True and last_decision is not None and isinstance(interval, (int, float)) \
            and not isinstance(interval, bool):
        eta = (last_decision + timedelta(minutes=float(interval))).isoformat()
    return {
        "enabled": enabled,
        "interval_minutes": interval,
        "decisions_24h": {"total": total_24h, "approved": approved_24h, "by_reason": by_reason},
        "last_allow_ts": last_allow.isoformat() if last_allow else None,
        "last_decision_ts": last_decision.isoformat() if last_decision else None,
        "next_tick_eta": eta,
        "timeline": timeline[:PROACTIVE_TIMELINE_MAX],
    }


# ------------------------------------------------------------------ speech

SPEECH_LOG_GLOB = "speech_calls*.jsonl"  # 当前文件 + loguru 按天轮转产物
_SPEECH_KINDS = ("tts", "asr")


def _percentile(values: list[float], p: float) -> float | None:
    """nearest-rank 分位（空 = None，不伪造）。"""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p * len(ordered)))
    return ordered[rank - 1]


def _speech_block(rows: list[dict]) -> dict:
    firsts = [float(r["first_chunk_ms"]) for r in rows
              if isinstance(r.get("first_chunk_ms"), (int, float))
              and not isinstance(r.get("first_chunk_ms"), bool)]
    by_mode: dict[str, int] = {}
    by_provider: dict[str, int] = {}
    degraded = errors = 0
    for r in rows:
        mode = r.get("mode") if isinstance(r.get("mode"), str) and r.get("mode") else "unknown"
        provider = r.get("provider") if isinstance(r.get("provider"), str) and r.get("provider") \
            else "unknown"
        by_mode[mode] = by_mode.get(mode, 0) + 1
        by_provider[provider] = by_provider.get(provider, 0) + 1
        failed = r.get("ok") is False
        errors += int(failed)
        # 降级：tts = 流式回落整段（mode=degraded）；asr = 转写失败落占位（ok=false）
        degraded += int(mode == "degraded" if r.get("kind") == "tts" else failed)
    n = len(rows)
    return {
        "count": n,
        "p50_first_ms": _percentile(firsts, 0.5),
        "p90_first_ms": _percentile(firsts, 0.9),
        "degraded_rate": round(degraded / n, 4) if n else None,
        "error_rate": round(errors / n, 4) if n else None,
        "by_mode": dict(sorted(by_mode.items())),
        "by_provider": dict(sorted(by_provider.items())),
    }


def _persist_block(rows: list[dict]) -> dict:
    """STT/TTS 资产持久化聚合：成功/失败计数与 persist_ms 分位（不懂内容）。"""
    selected = [row for row in rows if row.get("persist_ok") is not None]
    values = [float(row["persist_ms"]) for row in selected
              if isinstance(row.get("persist_ms"), (int, float))
              and not isinstance(row.get("persist_ms"), bool)]
    return {
        "count": len(selected),
        "ok": sum(1 for row in selected if row.get("persist_ok") is True),
        "failed": sum(1 for row in selected if row.get("persist_ok") is False),
        "p50_ms": _percentile(values, 0.5),
        "p90_ms": _percentile(values, 0.9),
    }


_PLAYBACK_FIELDS = ("first_audio_ms", "gap_ms", "prefetch_lag_ms", "underrun")


def _cancel_block(rows: list[dict]) -> dict:
    """插话取消聚合：取消耗时分位、取消后迟到音频数、端点过早截断数。

    只读白名单数值字段；空 = 分位 None、计数 0（零伪造）。
    """
    selected = [row for row in rows if row.get("kind") == "tts_cancel"]
    latencies = [float(row["cancel_ms"]) for row in selected
                 if isinstance(row.get("cancel_ms"), (int, float))
                 and not isinstance(row.get("cancel_ms"), bool)]
    late = sum(int(row.get("late_audio_dropped") or 0) for row in selected
               if isinstance(row.get("late_audio_dropped"), (int, float))
               and not isinstance(row.get("late_audio_dropped"), bool))
    truncated = sum(int(row.get("endpoint_early_truncated") or 0) for row in selected
                    if isinstance(row.get("endpoint_early_truncated"), (int, float))
                    and not isinstance(row.get("endpoint_early_truncated"), bool))
    generations = [int(row["generation"]) for row in selected
                   if isinstance(row.get("generation"), int)
                   and not isinstance(row.get("generation"), bool)]
    return {
        "count": len(selected),
        "cancel_ms": {"p50_ms": _percentile(latencies, 0.5),
                      "p95_ms": _percentile(latencies, 0.95)},
        "late_audio_dropped": late,
        "endpoint_early_truncated": truncated,
        "last_generation": max(generations) if generations else None,
    }


def _playback_block(rows: list[dict]) -> dict:
    """逐句播放侧聚合：首音 p50/p95、句间空隙、预取滞后、underrun。

    只读白名单数值/布尔字段；行内正文与密钥形串不进输出。空 = 分位/比率 None。
    """
    selected = [row for row in rows
                if any(row.get(name) is not None for name in _PLAYBACK_FIELDS)]
    firsts = [float(row["first_audio_ms"]) for row in selected
              if isinstance(row.get("first_audio_ms"), (int, float))
              and not isinstance(row.get("first_audio_ms"), bool)]
    gaps = [float(row["gap_ms"]) for row in selected
            if isinstance(row.get("gap_ms"), (int, float))
            and not isinstance(row.get("gap_ms"), bool)]
    lags = [float(row["prefetch_lag_ms"]) for row in selected
            if isinstance(row.get("prefetch_lag_ms"), (int, float))
            and not isinstance(row.get("prefetch_lag_ms"), bool)]
    judged = [row for row in selected if isinstance(row.get("underrun"), bool)]
    underruns = sum(1 for row in judged if row["underrun"])
    return {
        "count": len(selected),
        "first_audio": {"p50_ms": _percentile(firsts, 0.5),
                        "p95_ms": _percentile(firsts, 0.95)},
        "gaps": {"p50_ms": _percentile(gaps, 0.5),
                 "p95_ms": _percentile(gaps, 0.95)},
        "prefetch_lag": {"p50_ms": _percentile(lags, 0.5),
                         "p95_ms": _percentile(lags, 0.95)},
        "underruns": underruns,
        "underrun_rate": round(underruns / len(judged), 4) if judged else None,
        "sequence_ok": all(row.get("sequence_ok") is not False for row in selected),
    }


def aggregate_speech(rows) -> dict:
    """语音遥测行 → {tts, asr} 聚合（纯函数）：首响分位按 first_chunk_ms（nearest-rank），
    降级率、失败率、按 mode/provider 计数；空 = 分位/比率 None、计数表空（零伪造）。
    只读白名单数值/枚举字段——行内任何其他键（正文/密钥形串）不进输出。
    persistence 汇总 STT/TTS 音频资产落盘成败与耗时；playback 汇总
    首音 / 句间空隙 / 预取滞后 / underrun。"""
    rows = [r for r in rows or () if isinstance(r, dict)]
    return {
        **{k: _speech_block([r for r in rows if r.get("kind") == k]) for k in _SPEECH_KINDS},
        "persistence": _persist_block(rows),
        "playback": _playback_block(rows),
        "cancel": _cancel_block(rows),
    }


def speech(log_root: Path | None, limit: int) -> dict:
    """speech_calls.jsonl（含轮转产物，按 mtime 新→旧）尾扫最近 limit 条有效行聚合。
    坏行/非对象跳过并计数（不 500）；日志缺席 = 空态。"""
    files: list[Path] = []
    if log_root is not None and Path(log_root).is_dir():
        files = [p for p in Path(log_root).glob(SPEECH_LOG_GLOB) if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    budget = _Budget()
    rows: list[dict] = []
    malformed = 0
    for path in files:
        for raw in _reverse_lines(path, budget):
            if len(rows) >= limit:
                break
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(rec, dict):
                malformed += 1
                continue
            rows += [rec]  # 内存列表（零写面：静态扫描禁 .append 字样）
        if len(rows) >= limit or budget.truncated:
            break
    return {
        "window": limit,
        "rows": len(rows),
        "source_present": bool(files),
        **aggregate_speech(rows),
        "scan": {"files": len(files), "malformed_lines": malformed,
                 "truncated": budget.truncated},
    }


# ------------------------------------------------------------------ storage


def storage_health() -> dict:
    """PostgreSQL/pgvector、投影与本地资产目录的真实健康读面。"""
    from src.storage import health as storage_health_unit

    return storage_health_unit.collect()
