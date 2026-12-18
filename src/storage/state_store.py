"""storage/state_store.py ——soul 提炼位点与会话快照的落盘原语（open() 归 storage/）。

我是：soul/ 管道的存储代理——位点文件（data_root/state/soul_cursor.json）与会话快照
session_snapshot.json 的读写都经本模块（storage/ 是唯一 open() 系统数据文件的模块）。
我不是：行为层——位点语义、查重、切段都归 soul/refine；本模块只认文件与行。

位点文件：data_root/state/soul_cursor.json。本模块 root 参数语义 = **数据根**，位点直接落
data_root/state/ 一层。单行 JSON
{"version": 2, "position_type": "postgres_seq", "date": "YYYY-MM-DD", "line": N}，
语义 = 已处理到位的最后一个事件的 PG 全局 seq（line 承载 seq，date 是该事件的归属日）。
position_type 不是 postgres_seq 的位点作废，从头补跑（查重兜底）。位点可回拨可重写（补跑语义），
覆盖写经 tmp + os.replace 原子落盘——崩溃不留半行位点；写坏/缺失按位点缺失
处理（从头补跑，查重兜底）。

soul/*.md 本体不经本模块（T2 写入者白名单：MD 落盘由 soul/ 管道代码亲写）；
本模块只管位点这类运行时游标。

会话快照 session_snapshot.json 的落盘原语同归本模块——SNAPSHOT_FILE + write_snapshot
（复用 _atomic_write_json）+ read_snapshot（缺失/损坏/version 不符/结构非法一律 None，不炸
——「启动永不因快照失败」）。快照是纯性能派生物，
schema 校验（validate_snapshot，含 folded_states 条目逐条真走折叠态序列化契约
校验——不能只查键型）也归本模块：快照文件格式是 state/ 落盘格式的一部分；
projections/folded.py 的 from_dict 复用同一校验函数（边向：projections→
storage 合法、反向非法，校验器只能住在 storage 侧）。
"""

import json
import os
from datetime import date
from pathlib import Path

from loguru import logger

from src.common import crash_hook

_SOUL_CURSOR_REL = Path("state") / "soul_cursor.json"

# 会话快照落在 <root>/data/state/ 下（数据根里再嵌一层 data/）：不在 backup.py 的
# DIR_SOURCES（state/）与联合备份的 data_dirs/state 之内，快照不进备份（可由事件重建）。
SNAPSHOT_FILE = "session_snapshot.json"
_SNAPSHOT_REL = Path("data") / "state" / SNAPSHOT_FILE

# 快照 schema 版本（last_applied 显式携带 position_type；版本不符即作废回退全量重放）
SNAPSHOT_VERSION = 3
_SNAPSHOT_CONTENT_KEYS = (
    "last_applied", "folded_states", "open_rounds", "reminders", "proactive_refs",
)
_FOLDED_ENTRY_KEYS = ("session_id", "summary", "messages", "tool_pairs")


def _read_event_cursor(path: Path, label: str) -> tuple[date, int] | None:
    """读取当前 PG 游标；缺键、损坏或类型不符都按无游标处理。"""
    from src.storage import positions

    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        day = date.fromisoformat(str(data["date"]))
        value = int(data["line"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning(
            "{}位点文件不可读，按位点缺失处理（从头补跑，查重兜底）：{}（{}）",
            label, path, exc,
        )
        return None
    if value < 0:
        return None
    stored_type = data.get("position_type")
    if stored_type == positions.POSITION_POSTGRES:
        return day, value
    logger.warning(
        "{}位点类型 {} 不是当前 PG 游标，作废位点并全量重建",
        label, stored_type or "（缺失）",
    )
    return None


def _write_event_cursor(path: Path, day: date, line: int) -> None:
    """覆盖写事件流游标（版本 + 位点类型 + date/line）。"""
    from src.storage import positions

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    payload = {
        "version": 2,
        "position_type": positions.current_position_type(),
        "date": day.isoformat(),
        "line": int(line),
    }
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)
    crash_hook._crash_hook("after_cursor_write", path=path)  # 仿真缝（生产 no-op）


def _atomic_write_json(path: Path, obj: dict) -> None:
    """单行 JSON 覆盖写（tmp + os.replace 原子落盘，与 _write_event_cursor 同款）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    crash_hook._crash_hook("after_cursor_write", path=path) #  仿真缝（生产 no-op）


# ----------------------------------------------------------------- soul 管道位点


def soul_cursor_path(root: Path) -> Path:
    """soul 提炼事件流位点路径（data_root/state/soul_cursor.json）。"""
    return Path(root) / _SOUL_CURSOR_REL


def read_soul_cursor(root: Path) -> tuple[date, int] | None:
    """读 soul 事件流位点 → (归属日, line/seq)；缺失/损坏/类型不符 = None。"""
    return _read_event_cursor(soul_cursor_path(root), "soul 提炼")


def write_soul_cursor(root: Path, day: date, line: int) -> None:
    """soul 事件流位点覆盖写（版本 + 位点类型；tmp + os.replace 原子落盘）。

    位点非 T0 事件流，可回拨重写（补跑语义）：本函数是事件流位点的唯一覆盖写入口。
    """
    _write_event_cursor(soul_cursor_path(root), day, line)


# ----------------------------------------------------------------- 会话快照


def snapshot_path(root: Path) -> Path:
    """会话快照路径（<root>/data/state/session_snapshot.json， 冻结名）。"""
    return Path(root) / _SNAPSHOT_REL


def write_snapshot(root: Path, snapshot: dict) -> None:
    """快照原子覆盖写（签名 root + snapshot）。

    复用 _atomic_write_json（tmp + os.replace）。单文件覆盖写，不做压缩/多代滚动
    （个人规模足够）。写序 = append → 派生存储 → 位点 → 快照（写者是最后一步，
    kernel 运行期零落盘不动）。
    """
    _atomic_write_json(snapshot_path(root), snapshot)


def read_snapshot(root: Path) -> dict | None:
    """读快照 → dict；缺失/损坏/version 不符/结构非法 → None（不炸）。

    「启动永不因快照失败」的存储层根基：快照是纯性能派生物，
    任何不可读形态都按无快照处理（回退全量重放），本函数对异常态留 warning
    日志（回退留痕）。结构校验（validate_snapshot）含 folded_states 条目逐条
    真走折叠态序列化契约校验——不能只查键型，校验失败的快照同样归 None。
    只捕 ValueError：损坏形态（JSONDecodeError ⊂ ValueError）与结构/版本
    不符都是本函数自产的 ValueError；其他异常（OSError 等环境故障）原样
    上抛不吞（fail-fast）。
    """
    path = snapshot_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        validate_snapshot(data)
    except ValueError as exc:
        logger.warning("会话快照不可读，按无快照处理（回退全量重放，可删除重建）：{}（{}）",
                       path, exc)
        return None
    return data


def validate_snapshot(data: object) -> None:
    """快照 schema 校验（非法抛 ValueError，合法静默返回）。

    七键口径（schema）：snapshot_version == SNAPSHOT_VERSION + 五内容键 + tail_ts；
    last_applied 只接受 postgres_seq；folded_states 条目逐条 validate_folded_entry；
    台账条目为 {seq: [ISO 日, PG seq], event|intention_ref}。
    """
    if not isinstance(data, dict):
        raise ValueError(f"快照必须是 JSON 对象，实际: {type(data).__name__}")
    if data.get("snapshot_version") != SNAPSHOT_VERSION:
        raise ValueError(
            f"快照版本不符: {data.get('snapshot_version')!r}（当前 {SNAPSHOT_VERSION}，"
            "演进只升位——不符即作废回退）"
        )
    for key in (*_SNAPSHOT_CONTENT_KEYS, "tail_ts"):
        if key not in data:
            raise ValueError(f"快照缺键 {key}（schema）：{sorted(data)}")
    _validate_last_applied(data["last_applied"])
    if not isinstance(data["tail_ts"], str):
        raise ValueError(f"tail_ts 必须是字符串: {data['tail_ts']!r}")
    folded = data["folded_states"]
    if not isinstance(folded, dict):
        raise ValueError(f"folded_states 必须是对象: {type(folded).__name__}")
    for sid, entry in folded.items():
        if not isinstance(sid, str):
            raise ValueError(f"folded_states 键（session_id）必须是字符串: {sid!r}")
        validate_folded_entry(entry)
    _validate_round_ledger(data["open_rounds"])
    _validate_seq_ledger(data["reminders"], with_event=True)
    _validate_seq_ledger(data["proactive_refs"], with_event=False)


def _validate_last_applied(la: object) -> None:
    """last_applied = {date, line, position_type}；类型必须匹配当前后端。"""
    if not isinstance(la, dict):
        raise ValueError(f"last_applied 必须是对象: {type(la).__name__}")
    day, line = la.get("date"), la.get("line")
    if not isinstance(day, str):
        raise ValueError(f"last_applied.date 必须是 ISO 日期串: {day!r}")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError(f"last_applied.date 不是合法 ISO 日期: {day!r}") from None
    if not isinstance(line, int) or isinstance(line, bool) or line < 0:
        raise ValueError(f"last_applied.line 必须是非负整数（1-based 行号/seq）: {line!r}")
    from src.storage import positions

    position_type = la.get("position_type")
    if not positions.is_known_position_type(position_type):
        raise ValueError(f"last_applied.position_type 非法或缺失: {position_type!r}")
    if position_type != positions.current_position_type():
        raise ValueError(
            f"last_applied.position_type={position_type!r} 与当前后端"
            f" {positions.current_position_type()!r} 不符"
        )


def _validate_seq(seq: object) -> None:
    """台账 seq = [ISO 日, 行号]（全局流序锚点，(日期, 行号) 序列化形态）。"""
    if not isinstance(seq, (list, tuple)) or len(seq) != 2:
        raise ValueError(f"台账 seq 必须是 [ISO 日, 行号] 二元组: {seq!r}")
    day, line = seq
    if not isinstance(day, str):
        raise ValueError(f"台账 seq[0] 必须是 ISO 日期串: {day!r}")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError(f"台账 seq[0] 不是合法 ISO 日期: {day!r}") from None
    if not isinstance(line, int) or isinstance(line, bool) or line < 0:
        raise ValueError(f"台账 seq[1] 必须是非负整数: {line!r}")


def _validate_event_dict(event: object) -> None:
    """台账 event = 事件 envelope 字典（结构性键齐全即可，payload 内容前向容忍）。

    payload 形态必须为对象（gate 收口，2026-09-04）：标量/数组 payload
    的台账事件会滑过 read_snapshot 捕获网，在增量扫描/补发判定的 payload.get 处
    AttributeError 上抛 → 启动失败，违背 "启动永不因快照失败"。
    """
    if not isinstance(event, dict):
        raise ValueError(f"台账 event 必须是对象: {type(event).__name__}")
    for key in ("event_id", "ts", "type"):
        if not isinstance(event.get(key), str):
            raise ValueError(f"台账 event 缺结构性字符串键 {key}: {event!r}")
    if not isinstance(event.get("payload"), dict):
        raise ValueError(f"台账 event payload 必须是对象: {event.get('payload')!r}")


def _validate_seq_ledger(ledger: object, *, with_event: bool) -> None:
    """[{seq, event}] / [{seq, intention_ref}] 形态的台账校验。"""
    if not isinstance(ledger, list):
        raise ValueError(f"台账必须是数组: {type(ledger).__name__}")
    for entry in ledger:
        if not isinstance(entry, dict):
            raise ValueError(f"台账条目必须是对象: {entry!r}")
        _validate_seq(entry.get("seq"))
        if with_event:
            _validate_event_dict(entry.get("event"))
        elif not isinstance(entry.get("intention_ref"), str):
            raise ValueError(f"proactive 台账条目缺 intention_ref 字符串: {entry!r}")


def _validate_round_ledger(open_rounds: object) -> None:
    """open_rounds = {session_id: [{seq, event}, ...]}（值 = 该会话未决轮列表，
    尾部为当前轮、前部为流中悬空轮——关键 的列表化口径）。"""
    if not isinstance(open_rounds, dict):
        raise ValueError(f"open_rounds 必须是对象: {type(open_rounds).__name__}")
    for sid, rounds in open_rounds.items():
        if not isinstance(sid, str):
            raise ValueError(f"open_rounds 键（session_id）必须是字符串: {sid!r}")
        _validate_seq_ledger(rounds, with_event=True)


def validate_folded_entry(data: object) -> None:
    """FoldedSession 序列化条目的结构校验（非法抛 ValueError，合法静默返回）。

    纯语义面四键（冻结：session_id/summary/messages/tool_pairs——
    不含 hydrated 标记/缓存计数等易变运行期字段）+ seen 去重身份集（可选键，
    在场必须是字符串数组——压缩丢弃条目的源事件身份只存于此，跨快照幂等的
    承重面， 续作）；messages 条目七字段 + event_id（源事件身份——
    from_dict 据此重建 event_id 去重集，快照路径与全量路径的折叠幂等行为
    无别）。本函数是 FoldedSession.from_dict 与 read_snapshot 的共用真值源
    （边向：只能住在 storage，见模块 docstring  节）。
    """
    if not isinstance(data, dict):
        raise ValueError(f"折叠态序列化必须是对象: {type(data).__name__}")
    for key in _FOLDED_ENTRY_KEYS:
        if key not in data:
            raise ValueError(f"折叠态序列化缺键 {key}：{sorted(data) if isinstance(data, dict) else data!r}")
    sid = data["session_id"]
    if sid is not None and not isinstance(sid, str):
        raise ValueError(f"session_id 必须是字符串或 None: {sid!r}")
    summary = data["summary"]
    if summary is not None and not isinstance(summary, str):
        raise ValueError(f"summary 必须是字符串或 None: {summary!r}")
    messages = data["messages"]
    if not isinstance(messages, list):
        raise ValueError(f"messages 必须是数组: {type(messages).__name__}")
    for index, item in enumerate(messages):
        _validate_message_entry(item, index)
    pairs = data["tool_pairs"]
    if not isinstance(pairs, dict):
        raise ValueError(f"tool_pairs 必须是对象: {type(pairs).__name__}")
    for call_id, pair in pairs.items():
        if not isinstance(call_id, str):
            raise ValueError(f"tool_pairs 键（call_id）必须是字符串: {call_id!r}")
        if not isinstance(pair, dict) or not isinstance(pair.get("call"), dict):
            raise ValueError(f"tool_pairs[{call_id!r}] 缺 call 对象: {pair!r}")
        result = pair.get("result")
        if result is not None and not isinstance(result, dict):
            raise ValueError(f"tool_pairs[{call_id!r}].result 必须是对象或 None: {result!r}")
    seen = data.get("seen")
    if seen is not None:
        if not isinstance(seen, list) or not all(isinstance(s, str) for s in seen):
            raise ValueError(f"seen（去重身份集）必须是字符串数组: {seen!r}")


def _validate_message_entry(item: object, index: int) -> None:
    """messages 条目校验：必填三元（kind/content/ts）+ 可选四元 + event_id。"""
    if not isinstance(item, dict):
        raise ValueError(f"messages[{index}] 必须是对象: {item!r}")
    for key in ("kind", "content", "ts", "event_id"):
        if not isinstance(item.get(key), str):
            raise ValueError(f"messages[{index}] 缺字符串键 {key}: {item!r}")
    for key in ("role", "call_id"):
        value = item.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"messages[{index}].{key} 必须是字符串或 None: {value!r}")
    for key in ("tool_call", "tool_result"):
        value = item.get(key)
        if value is not None and not isinstance(value, dict):
            raise ValueError(f"messages[{index}].{key} 必须是对象或 None: {value!r}")
