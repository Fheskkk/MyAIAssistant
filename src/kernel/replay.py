"""kernel/replay.py ——恢复态扫描 + 快照组装/水合（的共享判定真值源）。

我是：recover 折叠/台账判定的**唯一**逐事件实现——全量重放（recover 回退面）、
快照位点增量重放（recover 快照面）、夜间快照写者的状态收集（clock 03:33 旁路）
三路共用本模块的同一个 ReplayScanner（"快照+增量 ≡ 全量重放"的机械基础：
三路若各有各的扫描实现，只能靠巧合成立）。我不是：认知循环——本模块零 LLM
依赖、零 asyncio；也不是存储层——读经 storage/reader、快照落盘经
storage/state_store 的 write_snapshot/read_snapshot 函数面（消费口径）。

单时间线：一个服务端只有**一段折叠上下文**——扫描把所有 message（历史
`ses_*`、来源标记 `timeline` 与主动消息 `session_id=None`）折入同一个
FoldedSession；`session_id` 只作来源标记，不参与聚合。未决轮台账也是全局一份：
普通 user 开启一轮（带 task_ref/proactive 的合成 user 不开启），非主动/非接力
交付的 assistant 按 turn_ref=user.event_id 精确关闭对应一轮；缺失 turn_ref 的
旧事件回退 FIFO 关闭最旧一轮。流尾仍无回复的轮即为未决（流中断/悬空），
finish 一并倒进悬空集。

加载序（冻结）：快照在场且合法 → hydrate_snapshot 水合四件
（folded/open_rounds/reminders/proactive_refs）+ 自 last_applied 位点增量重放；
否则全量扫描（自然成为回退面）。位点 = (日期, seq) 二元组（since 开区间
游标同构；快照 JSON 里的 seq 数值键名为 line；处理到 seq 位点 = N），快照
`last_applied.position_type` 恒为 postgres_seq，类型不符即作废快照并全量重建。
位点也是台账 seq 的序列化形态——"seq" 即全局流序锚点，位点就是流序，跨快照
边界的悬空/补发序比较因此无需额外基准。

快照 schema（v4）：单折叠态 `folded`（FoldedSession.to_dict）+ 列表形态
`open_rounds`。旧版（v3 及以前）快照版本不符即作废回退全量重放（启动永不因
快照失败，安全重建）。

本模块零模块级可变状态（常量 + 纯函数 + 无状态类）。跨单元只 import 模块名，
不 from-import 大写名。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import NamedTuple

from src.common.timeline import TIMELINE_SESSION_ID
from src.events import Event, event_from_json, event_to_json, is_unknown_event
from src.projections import folded
from src.storage.reader import iter_event_positions

# 位点/seq 的 JSON 形态长度（[ISO 日, 行号]）
_SEQ_LEN = 2


class ReplayScan(NamedTuple):
    """一次扫描的恢复态（finish 产物）。

    folded = 唯一的时间线折叠态；open_rounds/reminders/proactive_refs/dangling
    的位置锚 = (日期, 行号)；dangling = 全部未决轮（流中被顶替 + 流尾仍开），按
    发现序（重入队前再按位点排序——recover 既有口径）。位点类型 =
    tuple[date, int]（内联注解——kernel 模块顶层只放行不可变常量赋值，类型别名不设）。
    """

    folded: folded.FoldedSession
    open_rounds: list[tuple[tuple[date, int], Event]]
    reminders: list[tuple[tuple[date, int], Event]]
    proactive_refs: list[tuple[tuple[date, int], str]]
    dangling: list[tuple[tuple[date, int], Event]]
    tail_ts: str | None
    tail_position: tuple[date, int] | None


class ReplayScanner:
    """逐事件判定累积器（recover/clock 共用；空实例 = 全量扫描起点）。

    快照水合 = 预填累积器（hydrate_snapshot）后继续 apply——增量段与台账/
    折叠态在同一套判定里续跑。
    """

    def __init__(self) -> None:
        self.folded: folded.FoldedSession = folded.FoldedSession(
            session_id=TIMELINE_SESSION_ID)
        self.open_rounds: list[tuple[tuple[date, int], Event]] = []
        self.reminders: list[tuple[tuple[date, int], Event]] = []
        self.proactive_refs: list[tuple[tuple[date, int], str]] = []
        self.tool_events: list[tuple[tuple[date, int], Event]] = []  # 流级工具事件日志
        self.tail_ts: str | None = None
        self.tail_position: tuple[date, int] | None = None

    def apply(self, position: tuple[date, int], event: Event) -> None:
        """单事件判定（位点 = 该事件的全局流序锚）。未知类型占位点不进折叠态、
        不参与完成度判定（前向容忍口径不变），但推进 tail_position——快照位点
        语义 = "已扫描到的最后一行"（含未知类型行，位点动态计数同口径）。"""
        if is_unknown_event(event):
            self.tail_position = position
            return
        self.tail_ts = event.ts
        self.tail_position = position
        if event.type == "reminder":
            self.reminders.append((position, event))
        elif (event.type == "message" and event.payload.get("proactive")
              and not event.payload.get("decision_ref")):  # 编排消息非提醒消费凭证
            self.proactive_refs.append((position, str(event.payload.get("intention_ref") or "")))
        if event.type in ("tool_call", "tool_result"):
            # 流级配对事实：工具事件无条件折叠入唯一时间线折叠态。
            self.tool_events.append((position, event))
            self.folded.apply(event)
            return
        if event.type == "message":
            role = event.payload.get("role")
            if role == "user":
                # 带 task_ref/proactive 的合成 user 不是用户开启的对话轮，不入列；
                # 普通 user 入列（前部遗留 = 流中悬空轮，finish 一并倒进悬空集）。
                if not event.payload.get("task_ref") and not event.payload.get("proactive"):
                    self.open_rounds.append((position, event))
            elif (role == "assistant" and not event.payload.get("proactive")
                  and not event.payload.get("task_ref")):
                # 完成轮出列（user 已在折叠态，无需再 fold）；主动消息与接力
                # 交付回复不是任何用户轮的回复，不得关闭未决轮。
                # 单锁下两台设备可能并发追加 U1,U2,A1：必须按 turn_ref=user.event_id
                # 精确关闭对应轮，不能 LIFO 猜最近一条；缺失 turn_ref 的旧事件才回退
                # FIFO 关闭最旧未决轮。
                if not self.open_rounds:
                    pass
                else:
                    turn_ref = str(event.payload.get("turn_ref") or "")
                    matched = -1
                    if turn_ref:
                        for index, (_pos, open_event) in enumerate(self.open_rounds):
                            if open_event.event_id == turn_ref:
                                matched = index
                                break
                    if matched >= 0:
                        self.open_rounds.pop(matched)
                    elif not turn_ref:
                        self.open_rounds.pop(0)
        self.folded.apply(event)

    def finish(self) -> ReplayScan:
        """收口：全部未决轮（流中被顶替的 + 流尾仍开的）倒进悬空集。"""
        return ReplayScan(
            folded=self.folded,
            open_rounds=list(self.open_rounds),
            reminders=self.reminders,
            proactive_refs=self.proactive_refs,
            dangling=list(self.open_rounds),
            tail_ts=self.tail_ts,
            tail_position=self.tail_position,
        )


def scan_replay(
    root: Path,
    *,
    since: tuple[date, int] | None = None,
    scanner: ReplayScanner | None = None,
) -> ReplayScan:
    """扫描事件流 → 恢复态。since 给定时自位点之后（开区间）增量续扫——
    必须配给已水合的 scanner（快照加载序：水合 + since 增量，冻结）。"""
    scanner = scanner if scanner is not None else ReplayScanner()
    for day, line, event in iter_event_positions(root, since=since):
        scanner.apply((day, line), event)
    return scanner.finish()


# ----------------------------------------------------------------- 快照组装/水合


def build_snapshot(scan: ReplayScan) -> dict | None:
    """恢复态 → 快照 dict（单时间线 schema v4）。

    空 T0（无任何可解析事件）→ None：无可锚定位点，写者跳过本次物化
    （快照是纯性能派生物，空态没有可保存的位点语义）。
    台账 seq 与 last_applied 同构 = [ISO 日, 行号]；事件经 event_to_json 的
    dict 形态入快照（roundtrip 稳定的唯一序列化真值源）。proactive_refs 条目为
    {seq, intention_ref}；水合同时只接受这个当前字段，不做旧键转换。
    """
    if scan.tail_position is None:
        return None
    from src.storage import positions as _positions
    from src.storage import state_store as _state_store

    tail_day, tail_line = scan.tail_position
    return {
        "snapshot_version": _state_store.SNAPSHOT_VERSION,
        "last_applied": {
            "date": tail_day.isoformat(),
            "line": int(tail_line),
            "position_type": _positions.current_position_type(),
        },
        "folded": scan.folded.to_dict(),
        "open_rounds": [_round_entry(pos, event) for pos, event in scan.open_rounds],
        "reminders": [_round_entry(pos, event) for pos, event in scan.reminders],
        "proactive_refs": [
            {"seq": _seq_of(pos), "intention_ref": ref} for pos, ref in scan.proactive_refs
        ],
        "tail_ts": scan.tail_ts or "",
    }


def _seq_of(position: tuple[date, int]) -> list:
    """位点 → seq 序列化形态 [ISO 日, 行号]。"""
    day, line = position
    return [day.isoformat(), int(line)]


def _round_entry(position: tuple[date, int], event: Event) -> dict:
    """台账条目 = {seq, event}（event 为 envelope dict——event_to_json 的解析回填）。"""
    return {"seq": _seq_of(position), "event": json.loads(event_to_json(event))}


def hydrate_snapshot(snapshot: dict) -> tuple[ReplayScanner, tuple[date, int]]:
    """快照 dict → 已水合的扫描器 + 增量重放起点（since 位点）。

    结构由 read_snapshot 的 validate_snapshot 前置保证；本函数再做内容重建
    （from_dict 真重建校验已在 validate 层跑过——此处信任并二次解析），任何
    重建失败抛 ValueError/KeyError/TypeError，由调用方（recover）按"快照不可
    用"回退全量重放（启动永不因快照失败）。

    流级工具事件日志一并重建（从折叠态的 tool_pairs 还原）。
    """
    scanner = ReplayScanner()
    scanner.folded = folded.FoldedSession.from_dict(snapshot["folded"])
    scanner.tool_events = _tool_log_from(scanner.folded.tool_pairs)
    scanner.open_rounds = [_round_of(entry) for entry in snapshot["open_rounds"]]
    scanner.reminders = [_round_of(entry) for entry in snapshot["reminders"]]
    scanner.proactive_refs = [
        (_position_of(entry["seq"]), str(entry["intention_ref"]))
        for entry in snapshot["proactive_refs"]
    ]
    scanner.tail_ts = str(snapshot["tail_ts"])
    la = snapshot["last_applied"]
    since = _position_of([la["date"], la["line"]])
    scanner.tail_position = since
    return scanner, since


def _tool_log_from(tool_pairs: dict) -> list[tuple[tuple[date, int], Event]]:
    """tool_pairs → 流级工具事件日志（session_id=None 合成事件，位点占位——
    日志只服务回填重放，位点不参与任何排序判定）。占位常量住函数体（
    kernel 模块顶层只放行不可变常量赋值，含构造调用（date(...)）的元组不设）。"""
    hydrated_pos = (date(1970, 1, 1), 0)
    entries: list[tuple[tuple[date, int], Event]] = []
    for call_id, exchange in tool_pairs.items():
        entries.append((hydrated_pos, Event(
            event_id=f"evt_hydrated_{call_id}",
            ts="",
            version=1,
            type="tool_call",
            session_id=None,
            payload=dict(exchange.call),
        )))
        if exchange.result is not None:
            entries.append((hydrated_pos, Event(
                event_id=f"evt_hydrated_{call_id}_result",
                ts="",
                version=1,
                type="tool_result",
                session_id=None,
                payload=dict(exchange.result),
            )))
    return entries


def _position_of(seq: object) -> tuple[date, int]:
    """seq [ISO 日, 行号] → (date, int) 位点（畸形抛 ValueError）。"""
    if not isinstance(seq, (list, tuple)) or len(seq) != _SEQ_LEN:
        raise ValueError(f"台账 seq 必须是二元组: {seq!r}")
    try:
        return date.fromisoformat(str(seq[0])), int(seq[1])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"台账 seq 不可解析为位点: {seq!r}（{exc}）") from None


def _round_of(entry: dict) -> tuple[tuple[date, int], Event]:
    """台账条目 → (位点, 事件)（event dict 经 event_from_json 容忍解析）。"""
    event = event_from_json(json.dumps(entry["event"], ensure_ascii=False))
    return _position_of(entry["seq"]), event
