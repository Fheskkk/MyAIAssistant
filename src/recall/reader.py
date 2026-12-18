"""recall/reader.py ——命中组装、锚点续读与输出格式（纯逻辑，只经 ConversationStore 取数）。

我是：把检索命中的 chunk 还原成可读的对话原文，并以消息为锚点有界续读。命中消息取
权威事件正文，附带时间线上真实相邻的前一条与后一条可见消息；窗口重叠或相邻时合并
成一段，不相邻的段分开列出，不拼成连续对话。我不是：摘要器——不调用 LLM、不改写
正文、不推断问答配对；也不是检索器（命中从哪来归 search）。

输出格式（assemble 与 read 一致）：第一段是索引摘要（开头注明“时间为北京时间”，列出
命中或读取范围及 event_id，供历史折叠后仍能续读），之后单独一行 INDEX_SEPARATOR，
再是正文。每条消息先写头行 `[event_id] YYYY-MM-DD HH:MM:SS 用户|AI`（取 ts_text 前
19 位并把 T 换成空格），命中消息在头行末尾加“（命中）”，下一行起是正文。

资源上限（types 常量）：单条消息显示 MESSAGE_DISPLAY_CHARS，单次输出总长 OUTPUT_MAX_CHARS；
触顶时停在消息或段的边界并说明范围，绝不假装已读完。无命中、锚点不存在等情形返回
一段不含分隔行的说明文字。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.recall.types import (
    INDEX_SEPARATOR,
    MESSAGE_DISPLAY_CHARS,
    OUTPUT_MAX_CHARS,
    READ_DEFAULT_COUNT,
    READ_DIRECTIONS,
    READ_MAX_COUNT,
    SEARCH_DEFAULT_K,
    SEARCH_MAX_K,
    TimelineEntry,
)

_ROLE_LABELS = {"user": "用户", "assistant": "AI"}
_CONTEXT_HEAD_CHARS = MESSAGE_DISPLAY_CHARS // 4  # 作上下文的长消息只显示开头这么多字
_SUMMARY_RESERVE = 800  # read 先给索引摘要预留的字数（摘要最长约 600 字）
_TIME_NOTE = "时间为北京时间"

_EARLIER = {True: "更早还有消息", False: "更早没有消息了"}
_LATER = {True: "更晚还有消息", False: "更晚没有消息了"}

NO_HIT_TEXT = (
    "没有找到相关的对话原文。可以换一个检索词（换种说法或用更具体的关键词），"
    "或调整 since/until 时间范围、role 后重试。"
)


# ------------------------------------------------------------------ 通用小件


def clamp_int(value, default: int, low: int, high: int) -> int:
    """value 转 int 并夹到 [low, high]；无法转换时用 default（同样夹取）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _fmt_time(ts_text: str) -> str:
    return str(ts_text or "")[:19].replace("T", " ")


def _header(entry: TimelineEntry, *, hit: bool = False) -> str:
    label = _ROLE_LABELS.get(entry.role, str(entry.role))
    incomplete_mark = "（未完成）" if getattr(entry, "incomplete", False) else ""
    return (f"[{entry.event_id}] {_fmt_time(entry.ts_text)} {label}"
            + incomplete_mark + ("（命中）" if hit else ""))


# 头行解析（_header 的逆映射）：只认行首恰好匹配本格式的整行，供灵魂回看从工具输出
# 文本里找出引用候选 event_id。消息正文里出现的相似文字不会被这里误认——调用方
# 仍必须用 RecallService 按 event_id 校验角色，本函数只是“看起来像头行”的候选提取，
# 不构成任何信任凭证。（未完成）标记（若有）恒在（命中）之前，与 _header 的拼接
# 顺序一致；两者都不参与 (event_id, role) 的提取。
_HEADER_RE = re.compile(
    r"^\[(?P<event_id>[^\[\]\n]+)\] (?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) "
    r"(?P<role_label>用户|AI)(?:（未完成）)?(?:（命中）)?$"
)
_ROLE_LABELS_REVERSE = {label: role for role, label in _ROLE_LABELS.items()}


def parse_header(line: str) -> tuple[str, str] | None:
    """单行文本是否为合法头行 → (event_id, role)；不匹配返回 None。

    只做格式识别（与 _header 的输出逐字节对应），不验证 event_id 是否真实存在、
    角色是否属实——正文里模仿头行格式的一行也会在这里“看起来像”，调用方
    （灵魂回看）必须再用 RecallService 的角色校验接口确认，不能单凭本函数的
    结果直接当作证据来源。
    """
    match = _HEADER_RE.match(line.strip("\r\n"))
    if match is None:
        return None
    role = _ROLE_LABELS_REVERSE.get(match.group("role_label"))
    if role is None:
        return None
    return match.group("event_id"), role


def parse_header_event_ids(text: str) -> tuple[str, ...]:
    """文本中所有“看起来像头行”的行 → 去重、保持首次出现顺序的 event_id 列表。

    逐行扫描：只有整行恰好匹配头行格式才计入，消息正文中间出现的相似片段
    （例如消息内容模仿头行、但前后还有其它字符的一行）不计入。调用方仍须
    用角色校验接口确认每个 id 真实可见且角色正确。
    """
    seen: dict[str, None] = {}
    for raw_line in str(text or "").splitlines():
        parsed = parse_header(raw_line)
        if parsed is not None:
            seen.setdefault(parsed[0], None)
    return tuple(seen)


def _id_list(event_ids) -> str:
    return "、".join(f"[{event_id}]" for event_id in event_ids)


def _read_call(event_id: str, direction: str, part: int | None = None) -> str:
    extra = f", part={part}" if part is not None else ""
    return f'conversation_read(event_id="{event_id}", direction="{direction}"{extra})'


# ------------------------------------------------------------- 单条消息渲染


def _expand_window(parts: list[str], anchor: int, limit: int) -> tuple[int, int]:
    """以命中段为中心向前后各扩一段（先前后后），直到再加一段会超过 limit。"""
    low = high = anchor
    used = len(parts[anchor])
    grow_before = grow_after = True
    while grow_before or grow_after:
        if grow_before:
            if low > 0 and used + len(parts[low - 1]) <= limit:
                low -= 1
                used += len(parts[low])
            else:
                grow_before = False
        if grow_after:
            if high < len(parts) - 1 and used + len(parts[high + 1]) <= limit:
                high += 1
                used += len(parts[high])
            else:
                grow_after = False
    return low, high


def _render_long_hit(store, entry: TimelineEntry, text: str, chunk_indexes: list[int],
                     header: str) -> str:
    """命中的长消息：显示命中段及其前后段（不超过单条上限），并注明段号范围。"""
    parts = store.message_chunks(entry.event_id)
    if not parts:  # chunk 暂不可读：退回正文开头
        return (f"{header}\n{text[:MESSAGE_DISPLAY_CHARS]}\n"
                f"（已截取开头，可用 conversation_read 续读：direction=message；本条共 {len(text)} 字）")
    anchor = max(0, min(chunk_indexes[0] if chunk_indexes else 0, len(parts) - 1))
    low, high = _expand_window(parts, anchor, MESSAGE_DISPLAY_CHARS)
    shown = "".join(parts[low:high + 1])
    clipped = ""
    if len(shown) > MESSAGE_DISPLAY_CHARS:  # 单段本身超限（切块配置被改大）：硬截断并说明
        shown = shown[:MESSAGE_DISPLAY_CHARS]
        clipped = f"，该段已截取前 {MESSAGE_DISPLAY_CHARS} 字"
    return (f"{header}\n{shown}\n"
            f"（共 {len(parts)} 段，显示第 {low}–{high} 段（从 0 起）{clipped}；"
            f"其余段可用 conversation_read 的 direction=message 配合 part 读取）")


def _render_context(text: str | None, header: str) -> str:
    if text is None:
        return f"{header}\n（该消息正文暂不可读）"
    if len(text) <= MESSAGE_DISPLAY_CHARS:
        return f"{header}\n{text}"
    return (f"{header}\n{text[:_CONTEXT_HEAD_CHARS]}\n"
            f"（已截取开头，可用 conversation_read 续读：direction=message；本条共 {len(text)} 字）")


def _render_clipped(entry: TimelineEntry, text: str | None) -> str:
    """续读中的消息：超长只显示开头 MESSAGE_DISPLAY_CHARS 字，并提示读全文的办法。"""
    header = _header(entry)
    if text is None:
        return f"{header}\n（该消息正文暂不可读）"
    if len(text) <= MESSAGE_DISPLAY_CHARS:
        return f"{header}\n{text}"
    return (f"{header}\n{text[:MESSAGE_DISPLAY_CHARS]}\n"
            f"（已截取前 {MESSAGE_DISPLAY_CHARS} 字，本条共 {len(text)} 字；"
            f"读全文用 {_read_call(entry.event_id, 'message')}）")


# ---------------------------------------------------------------- 命中组装


@dataclass
class _Hit:
    entry: TimelineEntry
    chunks: list[int]  # 本消息的命中 chunk 序号，最相关的在前
    rank: int  # 相关度名次，0 最相关


@dataclass
class _Segment:
    entries: list[TimelineEntry]  # 按 seq 升序、各条在时间线上互相紧邻
    hits: list[_Hit]  # 按 seq 升序

    @property
    def rank(self) -> int:
        return min(hit.rank for hit in self.hits)


@dataclass
class _View:
    """一段的渲染结果（段内消息块已定稿；超限时可从尾部裁掉若干条）。"""

    number: int
    entries: list[TimelineEntry]
    blocks: list[str]
    hits: list[_Hit]
    earlier: bool
    later: bool
    cut: bool = False  # 因单次上限裁掉了本段尾部的消息

    def _span(self) -> str:
        first, last = self.entries[0], self.entries[-1]
        return f"{_fmt_time(first.ts_text)} ~ {_fmt_time(last.ts_text)}，共 {len(self.entries)} 条"

    def summary(self) -> str:
        first, last = self.entries[0], self.entries[-1]
        parts = [f"第 {self.number} 段：{self._span()}（[{first.event_id}] ~ [{last.event_id}]）"]
        if self.hits:
            parts.append(f"命中 {_id_list(h.entry.event_id for h in self.hits)}")
        parts += [_EARLIER[self.earlier], _LATER[self.later]]
        if self.cut:
            parts.append("本段后续消息因达到单次上限未展示，"
                         f"可用 {_read_call(last.event_id, 'after')} 继续")
        return "；".join(parts)

    def body(self) -> str:
        head = f"【第 {self.number} 段】{self._span()}；{_EARLIER[self.earlier]}；{_LATER[self.later]}"
        return head + "\n\n" + "\n\n".join(self.blocks)

    def trimmed(self, keep: int) -> "_View":
        kept = self.entries[:keep]
        kept_ids = {entry.event_id for entry in kept}
        return _View(self.number, kept, self.blocks[:keep],
                     [h for h in self.hits if h.entry.event_id in kept_ids],
                     self.earlier, True, cut=True)


def _resolve_hits(store, hits, limit: int) -> list[_Hit]:
    """chunk 命中 → 命中消息：去重、保持首次出现顺序、最多 limit 条；不在时间线上的跳过。"""
    chunks_by_event: dict[str, list[int]] = {}
    for hit in hits:
        chunks_by_event.setdefault(str(hit[0]), []).append(int(hit[1]))
    resolved: list[_Hit] = []
    for event_id, chunks in chunks_by_event.items():
        if len(resolved) >= limit:
            break
        entry = store.entry(event_id)
        if entry is None:
            continue
        resolved.append(_Hit(entry=entry, chunks=chunks, rank=len(resolved)))
    return resolved


def _joins(store, segment: _Segment, window: list[TimelineEntry]) -> bool:
    """窗口与已有段有共同消息，或两者之间没有其他可见消息，则并入同一段。"""
    last, first = segment.entries[-1], window[0]
    return first.seq <= last.seq or store.count_between(last.seq, first.seq) == 0


def _build_segments(store, resolved: list[_Hit]) -> list[_Segment]:
    segments: list[_Segment] = []
    for hit in sorted(resolved, key=lambda h: h.entry.seq):
        seq = hit.entry.seq
        window = [*store.entries_before(seq, 1), hit.entry, *store.entries_after(seq, 1)]
        if segments and _joins(store, segments[-1], window):
            segment = segments[-1]
            last_seq = segment.entries[-1].seq
            segment.entries.extend(e for e in window if e.seq > last_seq)
            segment.hits.append(hit)
        else:
            segments.append(_Segment(entries=window, hits=[hit]))
    return sorted(segments, key=lambda s: s.rank)  # 稳定排序：同名次保持时间序


def _render_segment(store, segment: _Segment, number: int, texts: dict[str, str]) -> _View:
    by_id = {hit.entry.event_id: hit for hit in segment.hits}
    blocks: list[str] = []
    for entry in segment.entries:
        hit = by_id.get(entry.event_id)
        text = texts.get(entry.event_id)
        header = _header(entry, hit=hit is not None)
        if hit is not None and text is not None and len(text) > MESSAGE_DISPLAY_CHARS:
            blocks.append(_render_long_hit(store, entry, text, hit.chunks, header))
        else:
            blocks.append(_render_context(text, header))
    return _View(
        number=number,
        entries=segment.entries,
        blocks=blocks,
        hits=segment.hits,
        earlier=bool(store.entries_before(segment.entries[0].seq, 1)),
        later=bool(store.entries_after(segment.entries[-1].seq, 1)),
    )


def _compose_search(total_hits: int, shown: list[_View], hidden: list[_Hit]) -> str:
    lines = [f"{_TIME_NOTE}。对话原文检索：命中 {total_hits} 条消息，展示 {len(shown)} 段（按相关度排序）："]
    lines.extend(view.summary() for view in shown)
    if hidden:
        lines.append(
            f"另有 {len(hidden)} 条命中未展示（已达单次上限）："
            f"{_id_list(h.entry.event_id for h in hidden)}。"
            "可用 conversation_read 以这些 event_id 为锚点读取，或缩小检索范围后重试。")
    lines.append("需要更多上下文时，用 conversation_read 以上述 event_id 为锚点向前或向后续读。")
    body = "\n\n".join(view.body() for view in shown)
    return "\n".join(lines) + f"\n{INDEX_SEPARATOR}\n" + body


def _by_rank(hits) -> list[_Hit]:
    return sorted(hits, key=lambda h: h.rank)


def assemble(store, hits, k) -> str:
    """检索命中 [(event_id, chunk_index, score)] → 对话原文文本（索引摘要 + 正文）。

    命中消息去重并保持首次出现顺序，最多 k 条；不在时间线上的命中跳过。每条命中带
    时间线上相邻的前一条与后一条；相邻或重叠的窗口合并成段，段按段内最佳命中的相关度
    排序。总长超过 OUTPUT_MAX_CHARS 时停止追加段，并在索引摘要里写明未展示的命中。
    """
    limit = clamp_int(k, SEARCH_DEFAULT_K, 1, SEARCH_MAX_K)
    resolved = _resolve_hits(store, hits, limit)
    if not resolved:
        return NO_HIT_TEXT
    segments = _build_segments(store, resolved)
    texts = store.message_texts(list(dict.fromkeys(
        entry.event_id for segment in segments for entry in segment.entries)))

    shown = [_render_segment(store, segments[0], 1, texts)]
    for number, segment in enumerate(segments[1:], start=2):
        candidate = shown + [_render_segment(store, segment, number, texts)]
        hidden = _by_rank(h for s in segments[number:] for h in s.hits)
        if len(_compose_search(len(resolved), candidate, hidden)) > OUTPUT_MAX_CHARS:
            break
        shown = candidate
    omitted = _by_rank(h for s in segments[len(shown):] for h in s.hits)
    text = _compose_search(len(resolved), shown, omitted)

    # 只展示一段仍超限：按消息边界裁掉本段尾部，未展示的命中算入“另有 N 条”
    first = shown[0]
    keep = len(first.entries)
    while len(text) > OUTPUT_MAX_CHARS and len(shown) == 1 and keep > 1:
        keep -= 1
        first = shown[0].trimmed(keep)
        dropped = [h for h in shown[0].hits if h not in first.hits]
        text = _compose_search(len(resolved), [first], _by_rank([*omitted, *dropped]))
    return text


# -------------------------------------------------------------------- 续读


def _fit_range(blocks: list[str], anchor_index: int, direction: str, budget: int) -> tuple[int, int]:
    """在 budget 内选一段连续的消息块，返回 (起, 止) 下标（含）。

    before 优先保留最靠近锚点（末尾）的消息，after 优先保留最靠近锚点（开头）的消息，
    around 先保证锚点再交替向前后扩展；至少取一条。
    """
    sizes = [len(block) + 2 for block in blocks]  # 含块间空行
    count = len(blocks)
    if direction == "after":
        high, used = 0, sizes[0]
        while high + 1 < count and used + sizes[high + 1] <= budget:
            high += 1
            used += sizes[high]
        return 0, high
    if direction == "before":
        low, used = count - 1, sizes[-1]
        while low > 0 and used + sizes[low - 1] <= budget:
            low -= 1
            used += sizes[low]
        return low, count - 1
    low = high = anchor_index
    used = sizes[anchor_index]
    grow_before = grow_after = True
    while grow_before or grow_after:
        if grow_before:
            if low > 0 and used + sizes[low - 1] <= budget:
                low -= 1
                used += sizes[low]
            else:
                grow_before = False
        if grow_after:
            if high < count - 1 and used + sizes[high + 1] <= budget:
                high += 1
                used += sizes[high]
            else:
                grow_after = False
    return low, high


def _around(store, anchor: TimelineEntry, count: int) -> list[TimelineEntry]:
    """锚点居中且含锚点：前 count // 2 条，其余在后，总数不超过 count。

    一侧先到时间线边界时，把没用掉的名额让给另一侧（总数仍不超过 count）。
    """
    before = count // 2
    after = count - 1 - before
    earlier = store.entries_before(anchor.seq, before) if before else []
    later = store.entries_after(anchor.seq, after) if after else []
    spare = count - 1 - len(earlier) - len(later)
    if spare > 0 and len(earlier) < before and len(later) == after:
        later = store.entries_after(anchor.seq, after + spare)
    elif spare > 0 and len(later) < after and len(earlier) == before:
        earlier = store.entries_before(anchor.seq, before + spare)
    return [*earlier, anchor, *later]


def _read_range(store, anchor: TimelineEntry, direction: str, count: int) -> str:
    if direction == "before":
        entries = store.entries_before(anchor.seq, count)
    elif direction == "after":
        entries = store.entries_after(anchor.seq, count)
    else:
        entries = _around(store, anchor, count)
    if not entries:
        where = "更早" if direction == "before" else "更晚"
        edge = "起点" if direction == "before" else "末尾"
        return f"锚点 {_header(anchor)} 之{'前' if direction == 'before' else '后'}没有{where}的消息（已到时间线{edge}）。"

    texts = store.message_texts([entry.event_id for entry in entries])
    blocks = [_render_clipped(entry, texts.get(entry.event_id)) for entry in entries]
    anchor_index = next((i for i, e in enumerate(entries) if e.event_id == anchor.event_id), 0)
    low, high = _fit_range(blocks, anchor_index, direction, OUTPUT_MAX_CHARS - _SUMMARY_RESERVE)
    shown = entries[low:high + 1]
    first, last = shown[0], shown[-1]

    notes: list[str] = []
    if high < len(entries) - 1:
        notes.append(f"已达单次输出上限：读到 [{last.event_id}] 为止，可从它继续："
                     f"{_read_call(last.event_id, 'after')}")
    if low > 0:
        notes.append(f"已达单次输出上限：向前读到 [{first.event_id}] 为止，可从它继续向前："
                     f"{_read_call(first.event_id, 'before')}")
    lines = [
        f"{_TIME_NOTE}。续读（direction={direction}，锚点 [{anchor.event_id}]）：实际读取 {len(shown)} 条，"
        f"[{first.event_id}] {_fmt_time(first.ts_text)} ~ [{last.event_id}] {_fmt_time(last.ts_text)}；"
        f"{_EARLIER[bool(store.entries_before(first.seq, 1))]}；"
        f"{_LATER[bool(store.entries_after(last.seq, 1))]}。",
        *notes,
    ]
    return "\n".join(lines) + f"\n{INDEX_SEPARATOR}\n" + "\n\n".join(blocks[low:high + 1])


def _read_message(store, anchor: TimelineEntry, part: int) -> str:
    parts = store.message_chunks(anchor.event_id)
    if not parts:
        text = store.message_texts([anchor.event_id]).get(anchor.event_id)
        parts = [text] if text else []
    header = _header(anchor)
    if not parts:
        return f"消息 {header} 的正文暂不可读。"
    total = len(parts)
    if part >= total:
        return (f"消息 {header} 共 {total} 段（从 0 起），part={part} 超出范围；"
                f"请把 part 设为 0–{total - 1}。")
    budget = OUTPUT_MAX_CHARS - _SUMMARY_RESERVE - len(header)
    end, used = part, len(parts[part])
    while end + 1 < total and used + len(parts[end + 1]) <= budget:
        end += 1
        used += len(parts[end])
    remaining = total - 1 - end
    if remaining:
        more = (f"剩余 {remaining} 段，可继续："
                f"{_read_call(anchor.event_id, 'message', end + 1)}")
    else:
        more = "已读到该消息末尾"
    summary = (f"{_TIME_NOTE}。长消息分段读取：{header}，共 {total} 段，"
               f"显示第 {part}–{end} 段（从 0 起）；{more}；"
               f"{_EARLIER[bool(store.entries_before(anchor.seq, 1))]}；"
               f"{_LATER[bool(store.entries_after(anchor.seq, 1))]}。")
    return f"{summary}\n{INDEX_SEPARATOR}\n{header}\n" + "".join(parts[part:end + 1])


def read(store, event_id, direction="around", count=READ_DEFAULT_COUNT, part=0) -> str:
    """以 event_id 为锚点有界读取对话原文。

    direction：before/after 读锚点之前/之后的 count 条（不含锚点）；around 锚点居中且含锚点
    （共不超过 count 条）；message 读锚点这条长消息从第 part 段起的内容。count 夹到
    1..READ_MAX_COUNT。锚点不存在或不在可见时间线上时返回明确说明，不猜测。
    """
    if direction not in READ_DIRECTIONS:
        return f"参数错误：direction 必须是 {' / '.join(READ_DIRECTIONS)} 之一，收到 {direction!r}。"
    anchor_id = str(event_id or "").strip()
    if not anchor_id:
        return "参数错误：event_id 不能为空；请使用 conversation_search 或 conversation_read 结果里的 event_id。"
    anchor = store.entry(anchor_id)
    if anchor is None:
        return (f"没有找到 event_id={anchor_id} 对应的可见对话消息（它可能不存在、不是对话消息，"
                "或已不在当前时间线上）。请核对 event_id 是否完整，或用 conversation_search 重新检索。")
    if direction == "message":
        return _read_message(store, anchor, clamp_int(part, 0, 0, 10 ** 9))
    return _read_range(store, anchor, direction, clamp_int(count, READ_DEFAULT_COUNT, 1, READ_MAX_COUNT))
