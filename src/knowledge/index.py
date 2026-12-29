"""knowledge/index.py ——摄取索引投影。

我是：T0 摄取账本（ingested/updated/deleted）→ knowledge_permanent 向量切片
的投影消费器。我不是：摄取管道本体（扫描/指纹/事件落账归
`knowledge.ingest`）、调度/backfill 或逻辑库维度。

投影语义（索引 = T0 的投影，单 collection + 来源元数据）：
- 位点续读：state 文件记「已消费生命周期事件数」；`sync()` 只处理位点之后的
  ingested / updated / deleted（ingest_failed 无条目、不推进生命周期位点）。
  无新事件 = 三计数 0、位点与条目集不变（幂等）。
- 切片身份：id 冻结 `ingest:{file_id}:{version_hash}:{chunk_index}`；file_id
  由首个 INGESTED 的 `event_id + path` 确定性派生——跨版本/移动稳定，DELETED
  后同路径重建派生新值，state 删除后全量重放复现同值。
- 元数据九键（只存标量）：source=ingest / file_id / version_hash /
  content_time / event_id / filename / path（摄取根相对 POSIX）/ chunk_index
  （0-based）/ location（文本「第 N 段」；音频「[HH:MM:SS]~[HH:MM:SS]」+ start/end
  秒）。音频时间轴路径按 T0 `segments`（ASR 句级真实分段，秒级原值）的段文本
  拼接建立「字符偏移 → 时间」线性映射（段内比例，兼容行数≠段数），长行超
  `chunk_hard_max_chars` 时按句边界硬切；无分段或缺逐行时间戳时回退文本
  切块：location「第 N 段」、不写 start/end（元数据只存标量，宁缺勿假）。
  另有可选键 `library_id`（无登记表时可缺席/为空）。
- 库事件消费：`sync()` 在摄取事件之后按 T0 序消费
  library_renamed / library_retired / file_reassigned / library_policy_applied；
  库事件用独立 processed 集幂等应用，**不推进** lifecycle cursor。
  rename 零 chunk 改写（登记表投影，索引不动）；retire 按 library_id 条件
  摘除（删除条件保持 source=ingest 限定）；reassign 经 `update_metadatas`
  bulk 改 library_id、`to_library` 空/缺席时清旧键（零重嵌入、零
  delete-then-add）；policy_applied 该库整库重建（drop 该库切片 → 重放 T0
  整篇产物 → 按 policy 覆盖的切块参数重嵌入；零提取/零 ASR）。
- 版本手术：UPDATED（内容变化）= 按 file_id delete-then-add；DELETED = 按
  file_id 条件摘除；UPDATED 且 payload.moved_from = 仅改该 file_id 全部切片的
  path/filename 与库归属（纯 metadata 更新，零嵌入；id/正文/version_hash/
  file_id/content_time 不变；目标不属任何库时 library_id 清为空串）。
  重放幂等：确定性 id + upsert，state 删除后全量重放与
  线上条目集签名一致、无重复。
- drop：仅删 source=ingest 切片并复位位点（chat/kb_image 条目不动）；重复
  drop 幂等。

检索挂接：条目写入既有 knowledge_permanent，`KnowledgeBase.search` /
知识检索器自然命中（source=ingest 与对话上传 source=knowledge 可区分）；
本模块不新增检索入口、不扩精排、不做工具参数。

依赖方向：knowledge → common/storage/events 合法；本模块零
memory/tools/adapters/speech 依赖。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from loguru import logger

from src.knowledge.chunking import effective_chunk_limits, split_long
from src.knowledge.config import KnowledgeConfig, load_knowledge_config
from src.knowledge.ingest import (
    EVENT_DELETED,
    EVENT_INGESTED,
    EVENT_UPDATED,
)
from src.knowledge.libraries import (
    EVENT_FILE_REASSIGNED,
    EVENT_LIBRARY_POLICY_APPLIED,
    EVENT_LIBRARY_RENAMED,
    EVENT_LIBRARY_RETIRED,
    LIBRARY_EVENT_TYPES,
)
from src.knowledge.names import PERMANENT_COLLECTION
from src.knowledge.ports import DefaultChunker
from src.retrieval.config import embedding_input_char_budget
from src.storage import file_parser as _file_parser
from src.storage.reader import iter_events

SOURCE_INGEST = "ingest"

#: 消费的生命周期事件类型（顺序无关；计数按事件流顺序）
LIFECYCLE_TYPES = (EVENT_INGESTED, EVENT_UPDATED, EVENT_DELETED)

#: 库策略覆盖键（与 knowledge.yaml `knowledge.libraries` 同口径）
_POLICY_TARGET_KEY = "chunk_target_chars"
_POLICY_HARD_KEY = "chunk_hard_max_chars"

#: state 文件相对 data_root 的固定位置（派生数据，可删后由 T0 全量重放重建）
_STATE_RELATIVE = ("knowledge", "ingest_index_state.json")
_STATE_VERSION = 2

#: 音频扩展名（与 knowledge.ingest 的 ASR 提取器注册面同源）
_AUDIO_EXTENSIONS = ("mp3", "m4a", "wav")

_TS_RE = re.compile(r"\[(\d{2,}):(\d{2}):(\d{2})(?:\.\d+)?\]")


@dataclass
class IndexReport:
    """一轮同步摘要（五字段均为 int）。

    - ingested / updated / deleted：本轮消费的生命周期事件计数（事件数，
      非文件数；移动 UPDATED 计入 updated）；
    - entries：当前 source=ingest 的向量切片数；
    - cursor：已消费的生命周期事件总数（= 位点）。
    """

    ingested: int = 0
    updated: int = 0
    deleted: int = 0
    entries: int = 0
    cursor: int = 0


def _mapping(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _rel_path(value) -> str:
    """事件路径 → 摄取根相对 POSIX 字符串（空值 → ""）。"""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    return PurePosixPath(text.replace("\\", "/")).as_posix()


def _where_ingest(**conditions) -> dict:
    """`source=ingest` 限定的 metadata 删除条件（多条件用 `$and` 组合）。"""
    parts = [dict(conditions), {"source": SOURCE_INGEST}]
    return {"$and": parts}


def _file_id(first_event_id: str, relative_path: str) -> str:
    """文件身份确定性派生：`file_` + sha256(首 INGESTED event_id + path) 截断。

    同一事件的重复重放、state 删除后的全量重放复现同值；删除后同路径重建
    因首事件 id 变化而得到新值（旧 id 不复用）。
    """
    digest = hashlib.sha256(
        f"{first_event_id}\x00{relative_path}".encode("utf-8")
    ).hexdigest()
    return f"file_{digest[:32]}"


def _is_audio(relative_path: str) -> bool:
    return PurePosixPath(relative_path).suffix.lower().lstrip(".") in _AUDIO_EXTENSIONS


def _positive_int_or_none(value) -> int | None:
    """策略数值归一：bool/非 int/非正 → None（调用方回落生效配置）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return int(value)


def _format_timestamp(seconds) -> str:
    """秒 → `HH:MM:SS`（向下取整；小时可两位以上；与 ingest 产物同口径）。"""
    total = int(max(0.0, float(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _line_second(line: str, fallback: float) -> float:
    """单行首个 `[HH:MM:SS]` 时间戳（秒）；无时间戳沿用上一行（保序兜底）。"""
    match = _TS_RE.search(str(line))
    if match is None:
        return float(fallback)
    hours, minutes, secs = (int(part) for part in match.groups())
    return float(hours * 3600 + minutes * 60 + secs)


@dataclass(frozen=True)
class _TimedSegment:
    """T0 音频分段（start/end 秒 + 段文本；文本为空串时仍保留时间边界）。"""

    start: float
    end: float
    text: str


def _media_segments(payload: Mapping) -> list[_TimedSegment]:
    """事件 metadata.segments → 有效分段（按 start 升序）。

    仅收 start/end 均为数值且 end > start >= 0 的段；时长未知的单段
    （end=None）自然落空，由调用方走无坐标回退。
    """
    metadata = _mapping(payload.get("metadata"))
    raw = metadata.get("segments")
    if not isinstance(raw, (list, tuple)):
        return []
    segments: list[_TimedSegment] = []
    for item in raw:
        row = _mapping(item)
        try:
            start = float(row.get("start"))
            end = float(row.get("end"))
        except (TypeError, ValueError):
            continue
        if end > start >= 0:
            text = row.get("text")
            segments.append(
                _TimedSegment(start, end, "" if text is None else str(text))
            )
    segments.sort(key=lambda segment: segment.start)
    return segments


class _SegmentTimeline:
    """段文本按序拼接的「字符偏移 → 秒」映射（段内线性比例）。

    偏移空间 = `"".join(segment.text)`；空文本段不占偏移，其时间边界由相邻
    段的时间差自然跨过。切片字符区间 [start_offset, end_offset) 映射为
    [time_at(start), time_at(end, at_end=True)]。
    """

    def __init__(self, segments: list[_TimedSegment]) -> None:
        self._parts: list[str] = []
        self._spans: list[tuple[int, int, float, float]] = []
        offset = 0
        for segment in segments:
            length = len(segment.text)
            if length <= 0:
                continue
            self._parts.append(segment.text)
            self._spans.append(
                (offset, offset + length,
                 float(segment.start), float(segment.end))
            )
            offset += length
        self._length = offset

    @property
    def text(self) -> str:
        return "".join(self._parts)

    @property
    def length(self) -> int:
        return self._length

    def time_at(self, offset: int, *, at_end: bool = False) -> float:
        """字符偏移 → 秒；`at_end` 在对齐段尾时取该段 end（而非下一段 start）。"""
        if not self._spans:
            return 0.0
        if offset <= 0:
            return self._spans[0][2]
        if offset >= self._length:
            return self._spans[-1][3]
        for span_start, span_end, time_start, time_end in self._spans:
            if span_start <= offset < span_end:
                ratio = (offset - span_start) / (span_end - span_start)
                return time_start + (time_end - time_start) * ratio
            if at_end and offset == span_end:
                return time_end
        return self._spans[-1][3]


def _line_segment_indexes(timestamps: list[float],
                          segments: list[_TimedSegment]) -> list[int]:
    """行时间戳 → 分段下标（段文本与行文本对不齐时的回退：区间包含优先，
    就近单调兜底）。

    一行一段：行数与段数相等时按序一一对应（分段 start 渲染为秒级取整后
    可能与行时间戳差 <1s，序对应最精确）。其余形态先按「时间戳落在
    [segment.start, segment.end)」匹配，找不到才按 start 就近兜底；
    单调指针保证行序不漂移。
    """
    if not segments:
        return []
    if len(timestamps) == len(segments):
        return list(range(len(segments)))
    indexes: list[int] = []
    pointer = 0
    for second in timestamps:
        matched: int | None = None
        for index in range(pointer, len(segments)):
            if segments[index].start <= second < segments[index].end:
                matched = index
                break
        if matched is None:
            matched = pointer
            while (matched + 1 < len(segments)
                   and abs(segments[matched + 1].start - second)
                   < abs(segments[matched].start - second)):
                matched += 1
        pointer = max(pointer, matched)
        indexes.append(pointer)
    return indexes


class IngestIndexer:
    """T0 摄取账本 → knowledge_permanent 的投影消费器。

    构造 `IngestIndexer(data_root, collections)`：data_root 承载 state 文件与 T0
    事件流；collections 为 PG 知识集合面（单 collection，不建第二知识库）。
    `sync()` 同步消费至最新位点；`status()` 返回 {cursor, entries}；`drop()`
    仅摘除本投影条目并复位位点。
    """

    def __init__(self, data_root, collections, *, config: KnowledgeConfig | None = None,
                 library_registry=None, policies=None, after_sync=None) -> None:
        self._data_root = Path(data_root)
        self._collections = collections
        # 一轮投影完成后的向量补嵌回调（装配根注入；失败只告警）。
        self._after_sync = after_sync if callable(after_sync) else None
        self._config = config if config is not None else load_knowledge_config()
        self._chunker = DefaultChunker(self._config)
        self._library_registry = library_registry
        # 静态逐库策略（装配配置注入；T0 library_policy_applied 投影优先）
        self._policies = {
            str(key): dict(value) for key, value in _mapping(policies).items()
            if str(key or "").strip() and isinstance(value, Mapping)
        }
        self._state_path = self._data_root.joinpath(*_STATE_RELATIVE)
        self._cursor = 0
        # path → {"file_id", "first_event_id"}（派生状态；可删后重放重建）
        self._files: dict[str, dict] = {}
        # 已消费库事件 id（独立于 lifecycle cursor；幂等应用）
        self._library_processed: set[str] = set()
        self._load_state()

    # ------------------------------------------------------------- 只读面

    @property
    def data_root(self) -> Path:
        return self._data_root

    @property
    def collections(self):
        return self._collections

    @property
    def library_registry(self):
        """库登记表（None = 无库维度，不写 library_id 键）。"""
        return self._library_registry

    @property
    def policies(self) -> dict[str, dict]:
        """静态逐库策略（装配注入；T0 投影优先，见 `_policy_for`）。"""
        return {key: dict(value) for key, value in self._policies.items()}

    def _policy_for(self, library_id) -> dict | None:
        """该库生效策略：T0 投影（library_policy_applied）优先，缺省用装配注入。"""
        key = str(library_id or "").strip()
        if not key:
            return None
        getter = getattr(self._library_registry, "policies", None)
        if callable(getter):
            try:
                applied = getter().get(key)
            except Exception:  # noqa: BLE001 — 登记表异常不阻断投影
                applied = None
            if isinstance(applied, Mapping) and applied:
                return dict(applied)
        static = self._policies.get(key)
        return dict(static) if static else None

    @property
    def state_path(self) -> Path:
        """位点/派生状态文件（data_root 下 JSON；删除后 sync 全量重放）。"""
        return self._state_path

    def status(self) -> dict:
        """位点 + 条目计数（摄取报告/观测面消费）。

        位点每次从 state 文件读取（缺失 = 0，全量重放前提）；条目数按
        当前 source=ingest 切片实时计数（一次 collection_all 只读）。"""
        self._load_state()
        return {"cursor": int(self._cursor), "entries": self._count_entries()}

    # ------------------------------------------------------------- 同步

    def sync(self) -> IndexReport:
        """消费位点之后的摄取生命周期事件 → 向量切片；幂等可重放。"""
        self._load_state()
        lifecycle = self._lifecycle_events()
        pending = lifecycle[self._cursor:] if self._cursor < len(lifecycle) else []
        report = IndexReport()
        for event in pending:
            if event.type == EVENT_INGESTED:
                self._handle_ingested(event)
                report.ingested += 1
            elif event.type == EVENT_UPDATED:
                self._handle_updated(event)
                report.updated += 1
            elif event.type == EVENT_DELETED:
                self._handle_deleted(event)
                report.deleted += 1
            self._cursor += 1
        self._sync_library_events()
        self._save_state()
        report.entries = self._count_entries()
        report.cursor = int(self._cursor)
        logger.info(
            "摄取索引投影：ingested={} updated={} deleted={} entries={} cursor={}",
            report.ingested, report.updated, report.deleted,
            report.entries, report.cursor,
        )
        if self._after_sync is not None:
            try:
                self._after_sync()
            except Exception as exc:  # noqa: BLE001 — 向量补嵌降级，BM25 继续可用
                logger.warning("摄取投影后向量补嵌失败（BM25 继续可用）：{!r}", exc)
        return report

    def drop(self) -> None:
        """摘除 source=ingest 条目并复位位点（chat/kb_image 零波及；幂等）。"""
        self._collections.delete_documents(
            PERMANENT_COLLECTION, {"source": SOURCE_INGEST}
        )
        self._cursor = 0
        self._files = {}
        self._library_processed = set()
        self._save_state()
        logger.info("摄取索引投影已 drop（仅 source=ingest；位点复位）")

    # ------------------------------------------------------------- 事件分派

    def _lifecycle_events(self) -> list:
        """T0 全流 → 生命周期事件子序列（ingest_failed 不产条目、不计数）。"""
        events = []
        for event in iter_events(self._data_root):
            if event.type in LIFECYCLE_TYPES:
                events.append(event)
        return events

    # ------------------------------------------------------------- 库事件

    def _sync_library_events(self) -> None:
        """按 T0 序消费未处理的库事件（独立 processed 集；零 cursor 推进）。

        rename 仅登记表投影；retire 条件摘除；reassign bulk 改
        library_id；policy_applied 该库整库重建。全部幂等——processed 集
        落 state，删除 state 后全量重放得到同一终态。任一步异常不吞（数据
        一致性优先）；库登记表在消费后刷新以让库事件即时生效。
        """
        applied = 0
        for event in iter_events(self._data_root):
            if event.type not in LIBRARY_EVENT_TYPES:
                continue
            if event.event_id in self._library_processed:
                continue
            self._apply_library_event(event)
            self._library_processed.add(event.event_id)
            applied += 1
        if applied:
            logger.info("摄取索引投影：消费库事件 {} 条（lifecycle cursor 不变）",
                        applied)
            registry = self._library_registry
            refresh = getattr(registry, "refresh", None)
            if callable(refresh):
                try:
                    refresh()
                except Exception as exc:  # noqa: BLE001 — 登记表刷新失败不阻断索引
                    logger.warning("库登记表刷新失败（索引已按事件应用）：{}", exc)

    def _apply_library_event(self, event) -> None:
        payload = _mapping(event.payload)
        if event.type == EVENT_LIBRARY_RENAMED:
            # 只更新登记表：chunk 零改写（上文 _sync_library_events 末尾 refresh）
            return
        if event.type == EVENT_LIBRARY_RETIRED:
            self._apply_library_retired(payload)
            return
        if event.type == EVENT_FILE_REASSIGNED:
            self._apply_reassigned(payload)
            return
        if event.type == EVENT_LIBRARY_POLICY_APPLIED:
            self._apply_library_policy(payload)
            return
        logger.warning("未知库事件类型，跳过：{}", event.type)

    def _apply_reassigned(self, payload: Mapping) -> None:
        """file_reassigned：bulk 更新该文件全部切片的 library_id（零嵌入）。

        `to_library` 为 null/空 = 移出库到无库区域——清空旧
        `library_id`（不保留陈旧归属），终态与目录事实一致。
        """
        relative = _rel_path(payload.get("path"))
        target = "" if payload.get("to_library") is None else str(
            payload.get("to_library")
        ).strip()
        if not relative:
            return
        entries = [
            entry for entry in self._collections.collection_all(PERMANENT_COLLECTION)
            if _mapping(entry.get("metadata")).get("source") == SOURCE_INGEST
            and _rel_path(_mapping(entry.get("metadata")).get("path")) == relative
        ]
        if not entries:
            return  # 目标切片缺席：幂等 no-op（T0 重放会补齐终态）
        ids: list[str] = []
        metadatas: list[dict] = []
        for entry in entries:
            metadata = dict(_mapping(entry.get("metadata")))
            # update_metadatas 是 metadata 合并语义（不支持删键）：清空归属用空串
            # （与缺席等价，消费侧按「无库区域」处理）。
            metadata["library_id"] = target
            ids.append(str(entry.get("id")))
            metadatas.append(metadata)
        self._collections.update_metadatas(PERMANENT_COLLECTION, ids, metadatas)

    def _apply_library_retired(self, payload: Mapping) -> None:
        """library_retired：该库切片按 library_id 摘除。"""
        library_id = str(payload.get("library_id") or "").strip()
        if not library_id:
            return
        self._collections.delete_documents(
            PERMANENT_COLLECTION, _where_ingest(library_id=library_id)
        )

    def _apply_library_policy(self, payload: Mapping) -> None:
        """library_policy_applied：该库整库重建（重放 T0 产物，零提取/零 ASR）。

        该库现有切片先按 library_id 条件 drop（不波及其他库）；随后由 T0 当前 live
        版本的整篇产物按 policy 覆盖后的 target/hard_max 重新切块并重嵌入。
        """
        library_id = str(payload.get("library_id") or "").strip()
        if not library_id:
            return
        policy = _mapping(payload.get("policy"))
        target = _positive_int_or_none(policy.get(_POLICY_TARGET_KEY))
        hard_max = _positive_int_or_none(policy.get(_POLICY_HARD_KEY))
        if target is None:
            target = int(self._config.chunk_target_chars)
        if hard_max is None:
            hard_max = int(self._config.chunk_hard_max_chars)
        chunk_config = replace(
            self._config,
            chunk_target_chars=int(target),
            chunk_hard_max_chars=int(hard_max),
        )
        chunker = DefaultChunker(chunk_config)

        entries = [
            entry for entry in self._collections.collection_all(PERMANENT_COLLECTION)
            if _mapping(entry.get("metadata")).get("source") == SOURCE_INGEST
            and str(_mapping(entry.get("metadata")).get("library_id") or "")
            == library_id
        ]
        file_ids: dict[str, str] = {}
        for entry in entries:
            metadata = _mapping(entry.get("metadata"))
            relative = _rel_path(metadata.get("path"))
            if relative and relative not in file_ids:
                file_ids[relative] = str(metadata.get("file_id") or "")
        # 库内文件即使切片缺席（部分投影）也应重建：由登记表/派生状态补路径
        for relative, state_entry in self._files.items():
            if self._path_library(relative) == library_id:
                file_ids.setdefault(relative, str(state_entry.get("file_id") or ""))
        if not file_ids:
            return
        self._collections.delete_documents(
            PERMANENT_COLLECTION, _where_ingest(library_id=library_id)
        )
        live = self._latest_live_versions()
        for relative in sorted(file_ids):
            live_entry = live.get(relative)
            if live_entry is None:
                continue
            event, live_payload = live_entry
            file_id = file_ids.get(relative) or _file_id(
                str(getattr(event, "event_id", "") or ""), relative
            )
            self._write_version(
                relative, file_id, event, live_payload,
                chunker=chunker, config=chunk_config, library_id=library_id,
            )

    def _path_library(self, relative: str) -> str | None:
        registry = self._library_registry
        mapper = getattr(registry, "library_for", None)
        if callable(mapper):
            try:
                return mapper(relative)
            except Exception:  # noqa: BLE001 — 登记表异常不阻断重建
                return None
        return None

    def _latest_live_versions(self) -> dict[str, tuple]:
        """T0 当前 live 版本：path → (事件, payload)；DELETED/移动迁出即缺席。"""
        live: dict[str, tuple] = {}
        for event in iter_events(self._data_root):
            if event.type not in (EVENT_INGESTED, EVENT_UPDATED):
                continue
            payload = _mapping(event.payload)
            relative = _rel_path(payload.get("path"))
            if not relative:
                continue
            if event.type == EVENT_UPDATED:
                moved_from = _rel_path(payload.get("moved_from"))
                if moved_from and moved_from != relative:
                    live.pop(moved_from, None)
            live[relative] = (event, payload)
        return live

    def _handle_ingested(self, event) -> None:
        payload = _mapping(event.payload)
        relative = _rel_path(payload.get("path"))
        if not relative:
            logger.warning("ingested 事件缺 path，跳过（event_id={}）", event.event_id)
            return
        existing = self._files.get(relative)
        if existing and existing.get("first_event_id") == event.event_id:
            # 同一首事件的重复重放：身份复用（upsert 幂等）
            file_id = str(existing.get("file_id"))
        else:
            if existing:
                # 同路径出现新的首事件 = 新文件身份（旧切片不得残留）
                self._delete_file_id(existing.get("file_id"))
            file_id = _file_id(event.event_id, relative)
            self._files[relative] = {
                "file_id": file_id,
                "first_event_id": event.event_id,
            }
        self._write_version(relative, file_id, event, payload)

    def _handle_updated(self, event) -> None:
        payload = _mapping(event.payload)
        relative = _rel_path(payload.get("path"))
        if not relative:
            logger.warning("updated 事件缺 path，跳过（event_id={}）", event.event_id)
            return
        moved_from = _rel_path(payload.get("moved_from"))
        if moved_from and moved_from != relative:
            self._apply_move(event, payload, moved_from, relative)
        else:
            self._apply_content_update(event, payload, relative)

    def _handle_deleted(self, event) -> None:
        payload = _mapping(event.payload)
        relative = _rel_path(payload.get("path"))
        if not relative:
            logger.warning("deleted 事件缺 path，跳过（event_id={}）", event.event_id)
            return
        state_entry = self._files.pop(relative, None)
        file_id = (
            str(state_entry.get("file_id")) if state_entry
            else self._lookup_file_id_by_path(relative)
        )
        if file_id:
            self._delete_file_id(file_id)

    # ------------------------------------------------------------- 版本手术

    def _apply_content_update(self, event, payload: Mapping, relative: str) -> None:
        """UPDATED（内容变化）：按 file_id delete-then-add（幂等 id 确定性）。"""
        state_entry = self._files.get(relative)
        file_id = (
            str(state_entry.get("file_id")) if state_entry
            else self._lookup_file_id_by_path(relative)
        )
        first_event_id = (
            str(state_entry.get("first_event_id")) if state_entry
            else event.event_id
        )
        if not file_id:
            file_id = _file_id(first_event_id, relative)
        else:
            self._delete_file_id(file_id)
        self._files[relative] = {
            "file_id": file_id,
            "first_event_id": first_event_id,
        }
        self._write_version(relative, file_id, event, payload)

    def _apply_move(self, event, payload: Mapping, moved_from: str,
                    relative: str) -> None:
        """UPDATED 且 moved_from：仅改 path/filename metadata（零重嵌入）。"""
        state_entry = self._files.pop(moved_from, None)
        file_id = (
            str(state_entry.get("file_id")) if state_entry
            else self._lookup_file_id_by_path(moved_from)
        )
        first_event_id = (
            str(state_entry.get("first_event_id")) if state_entry
            else event.event_id
        )
        # 目标路径的陈旧异身份映射：旧切片按 file_id 清掉（不误伤本移动身份）
        stale_dest = self._files.get(relative)
        if stale_dest and str(stale_dest.get("file_id")) != file_id:
            self._delete_file_id(stale_dest.get("file_id"))

        if not file_id:
            # 派生状态与条目均缺失（异常形态）：按新身份补写，保证可检索
            file_id = _file_id(first_event_id, relative)
            self._write_version(relative, file_id, event, payload)
        else:
            entries = self._entries_of_file(file_id)
            incoming_hash = str(payload.get("content_hash") or "")
            if entries and incoming_hash and any(
                str(_mapping(entry.get("metadata")).get("version_hash"))
                != incoming_hash
                for entry in entries
            ):
                # 移动事件携新内容（非纯移动）：旧版本摘除 + 新版本写入
                self._delete_file_id(file_id)
                self._write_version(relative, file_id, event, payload)
            elif entries:
                self._update_path_metadatas(entries, relative)
            else:
                # 条目缺席（投影曾 drop 但 state 尚在的中间态）：补写
                self._write_version(relative, file_id, event, payload)
        self._files[relative] = {
            "file_id": file_id,
            "first_event_id": first_event_id,
        }

    def _write_version(self, relative: str, file_id: str, event,
                       payload: Mapping, *, chunker=None,
                       config: KnowledgeConfig | None = None,
                       library_id: str | None = None) -> None:
        """版本切片写入（parse + 切块；音频按时间戳行分组）。

        `chunker` / `config` 为逐库策略重建的覆盖缝（缺省 = 本实例
        配置；常规投影按 library_id 选择 T0 投影/装配注入的逐库策略）；
        `library_id` 缺省按登记表解析（无登记表 = 不写该键）。
        """
        if library_id is None:
            library_id = self._path_library(relative)
        active_config = config if config is not None else self._config
        active_chunker = chunker if chunker is not None else self._chunker
        if config is None and chunker is None:
            policy = self._policy_for(library_id)
            if policy:
                target = _positive_int_or_none(policy.get(_POLICY_TARGET_KEY))
                hard_max = _positive_int_or_none(policy.get(_POLICY_HARD_KEY))
                target = int(target if target is not None
                             else self._config.chunk_target_chars)
                hard_max = int(hard_max if hard_max is not None
                               else self._config.chunk_hard_max_chars)
                if (target, hard_max) != (
                    int(self._config.chunk_target_chars),
                    int(self._config.chunk_hard_max_chars),
                ):
                    active_config = replace(
                        self._config,
                        chunk_target_chars=target,
                        chunk_hard_max_chars=hard_max,
                    )
                    active_chunker = DefaultChunker(active_config)
        text = str(payload.get("text") or "")
        filename = PurePosixPath(relative).name
        version_hash = str(
            payload.get("content_hash")
            or hashlib.sha256(text.encode("utf-8")).hexdigest()
        )
        content_time = str(payload.get("content_time") or event.ts)
        event_id = str(getattr(event, "event_id", "") or "")
        if _is_audio(relative):
            units = self._audio_units(
                text, _media_segments(payload), filename, config=active_config,
            )
        else:
            doc = _file_parser.parse(text.encode("utf-8"), filename)
            units = [(chunk, None, None) for chunk in active_chunker.chunk(doc)]
        if not units:
            return
        ids: list[str] = []
        documents: list[str] = []
        metadatas: list[dict] = []
        for index, (chunk, start, end) in enumerate(units):
            metadata = {
                "source": SOURCE_INGEST,
                "file_id": file_id,
                "version_hash": version_hash,
                "content_time": content_time,
                "event_id": event_id,
                "filename": filename,
                "path": relative,
                "chunk_index": int(index),
                # 音频 location 两端各带独立方括号时间坐标，逐值来自
                # 真实分段边界（不二次估算）。
                "location": (
                    f"第 {index + 1} 段" if start is None
                    else f"[{_format_timestamp(start)}]~[{_format_timestamp(end)}]"
                ),
            }
            if library_id:
                metadata["library_id"] = str(library_id)
            if start is not None:
                metadata["start"] = float(start)
                metadata["end"] = float(end)
            ids.append(f"ingest:{file_id}:{version_hash}:{index}")
            documents.append(chunk)
            metadatas.append(metadata)
        self._collections.add_documents(PERMANENT_COLLECTION, ids, documents, metadatas)

    # ------------------------------------------------------------- 音频切块

    def _audio_units(self, text: str, segments: list[_TimedSegment],
                     filename: str, *,
                     config: KnowledgeConfig | None = None,
                     ) -> list[tuple[str, float | None, float | None]]:
        """音频转写 → [(切片正文, start, end)]。

        - 无可用真实分段或无逐行时间戳：不臆造坐标，回退 `DefaultChunker`
          文本切块（受 target/hard_max 约束），location 由调用方落「第 N 段」、
          不写 start/end。
        - 有真实分段（`segments` 的 start/end 均为秒级原值，wav/mp3/
          m4a 同源）且每行携 `[HH:MM:SS]`：按行装箱，单行超
          `chunk_hard_max_chars` 时按句边界硬切（复用 `split_long`）；片坐标
          = 该片字符区间经 T0 `segments` 段文本拼接映射出的时间（段内线性），
          兼容行数≠段数；段文本对不齐时回退分段区间包含映射。坐标取自真实
          分段边界，不按容器时长估算或截断。
        """
        lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
        if not lines:
            return []
        active_config = config if config is not None else self._config
        if not segments or not all(_TS_RE.match(line) for line in lines):
            doc = _file_parser.parse(str(text or "").encode("utf-8"), filename)
            return [(chunk, None, None)
                    for chunk in DefaultChunker(active_config).chunk(doc)]

        limit = embedding_input_char_budget()
        target, hard_max = effective_chunk_limits(
            int(active_config.chunk_target_chars),
            int(active_config.chunk_hard_max_chars), max_chars=limit)
        pack_limit = min(target, hard_max)  # 装箱不得越过硬上限（防御非常规配置）

        # 行 → 纯文本（去行首时间戳）+ 行时间戳秒；整篇纯文本用于偏移映射。
        plain_lines: list[str] = []
        seconds: list[float] = []
        second = 0.0
        for line in lines:
            second = _line_second(line, second)
            seconds.append(second)
            prefix = _TS_RE.match(line)
            plain_lines.append(
                line[prefix.end():].strip() if prefix is not None else line
            )
        timeline = _SegmentTimeline(segments)
        aligned = bool(timeline.length) and timeline.text == "".join(plain_lines)
        span_indexes: list[int] = [] if aligned else _line_segment_indexes(
            seconds, segments
        )

        # 装箱原子：(渲染文本, 整篇纯文本起止偏移, 分段下标)。
        # 超 hard_max 的行按句边界硬切，每片沿用其字符区间与分段下标。
        atoms: list[tuple[str, int, int, int | None]] = []
        plain_cursor = 0
        for position, line in enumerate(lines):
            plain_line = plain_lines[position]
            line_start = plain_cursor
            plain_cursor += len(plain_line)
            span = span_indexes[position] if span_indexes else None
            if len(line) <= hard_max:
                atoms.append((line, line_start, plain_cursor, span))
                continue
            search_from = 0
            for piece_index, piece in enumerate(split_long(line, hard_max, max_chars=limit)):
                piece_plain = piece
                if piece_index == 0:
                    prefix = _TS_RE.match(piece)
                    if prefix is not None:
                        piece_plain = piece[prefix.end():]
                piece_plain = piece_plain.strip()
                found = plain_line.find(piece_plain, search_from)
                if found < 0:
                    found = search_from
                found = min(found, len(plain_line))
                piece_end = min(found + len(piece_plain), len(plain_line))
                atoms.append((
                    piece, line_start + found, line_start + piece_end, span,
                ))
                search_from = max(search_from, piece_end)

        groups: list[list[tuple[str, int, int, int | None]]] = []
        buffer: list[tuple[str, int, int, int | None]] = []
        length = 0
        for atom in atoms:
            addition = len(atom[0]) + (1 if buffer else 0)
            if buffer and length + addition > pack_limit:
                groups.append(buffer)
                buffer = [atom]
                length = len(atom[0])
            else:
                buffer.append(atom)
                length += addition
        if buffer:
            groups.append(buffer)

        units: list[tuple[str, float | None, float | None]] = []
        for group in groups:
            if aligned:
                # 片坐标 = 字符区间 [起点, 终点) 映射到段文本时间轴
                start = timeline.time_at(group[0][1])
                end = timeline.time_at(group[-1][2], at_end=True)
            else:
                # 片坐标 = 所覆盖分段的并集（离线映射，非启发式）。非对齐路径下
                # 每个原子都带分段下标，覆盖集不会为空。
                covered = {atom[3] for atom in group}
                start = min(segments[index].start for index in covered)
                end = max(segments[index].end for index in covered)
            # 坐标以真实分段边界为权威：不按容器时长截断，避免静默改写上游
            # 坐标（容器时长缺失或小于末段 end 时也保持原值）。
            units.append((
                "\n".join(atom[0] for atom in group), start, end
            ))
        return units

    # ------------------------------------------------------------- metadata 手术

    def _entries_of_file(self, file_id: str) -> list[dict]:
        """该 file_id 的全部 source=ingest 切片（collection_all 只读，零嵌入）。"""
        key = str(file_id or "")
        if not key:
            return []
        return [
            entry for entry in self._collections.collection_all(PERMANENT_COLLECTION)
            if _mapping(entry.get("metadata")).get("source") == SOURCE_INGEST
            and str(_mapping(entry.get("metadata")).get("file_id")) == key
        ]

    def _lookup_file_id_by_path(self, relative: str) -> str:
        """按 path metadata 反查 file_id（state 缺失时的派生状态兜底）。"""
        for entry in self._collections.collection_all(PERMANENT_COLLECTION):
            metadata = _mapping(entry.get("metadata"))
            if (metadata.get("source") == SOURCE_INGEST
                    and _rel_path(metadata.get("path")) == relative):
                return str(metadata.get("file_id") or "")
        return ""

    def _update_path_metadatas(self, entries: list[dict], relative: str) -> None:
        """移动面：只改 path/filename（update_metadatas 不触发嵌入）。

        登记表在场时同步该路径的 library_id（跨库目录移动即时归属；
        同库移动值不变）。
        登记表在场但目标路径不属任何库（无库区域）→ 清空旧
        `library_id`（空串与缺席等价），不保留陈旧归属。无登记表时不改该键。
        """
        filename = PurePosixPath(relative).name
        library_id = self._path_library(relative)
        has_registry = self._library_registry is not None
        ids: list[str] = []
        metadatas: list[dict] = []
        for entry in entries:
            metadata = dict(_mapping(entry.get("metadata")))
            metadata["path"] = relative
            metadata["filename"] = filename
            if has_registry:
                # update_metadatas 为 metadata 合并语义：无库归属写空串（= 清键等价）。
                metadata["library_id"] = library_id or ""
            ids.append(str(entry.get("id")))
            metadatas.append(metadata)
        if ids:
            self._collections.update_metadatas(PERMANENT_COLLECTION, ids, metadatas)

    def _delete_file_id(self, file_id) -> None:
        key = str(file_id or "").strip()
        if key:
            self._collections.delete_documents(PERMANENT_COLLECTION, {"file_id": key})

    def _count_entries(self) -> int:
        return sum(
            1 for entry in self._collections.collection_all(PERMANENT_COLLECTION)
            if _mapping(entry.get("metadata")).get("source") == SOURCE_INGEST
        )

    # ------------------------------------------------------------- 位点状态

    def _load_state(self) -> None:
        """装载位点/派生状态；文件缺席/损坏 → 空位点（全量重放重建）。"""
        self._cursor = 0
        self._files = {}
        self._library_processed = set()
        path = self._state_path
        if not path.is_file():
            return
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("摄取索引 state 不可读，按空位点全量重放：{}", path.name)
            return
        if not isinstance(document, Mapping):
            return
        cursor = document.get("cursor")
        if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0:
            self._cursor = cursor
        library_events = document.get("library_events")
        if isinstance(library_events, (list, tuple, set)):
            self._library_processed = {
                str(event_id) for event_id in library_events if event_id
            }
        rows = document.get("files")
        if not isinstance(rows, Mapping):
            return
        for key, row in rows.items():
            relative = _rel_path(key)
            if not relative or not isinstance(row, Mapping):
                continue
            file_id = str(row.get("file_id") or "")
            if not file_id:
                continue
            self._files[relative] = {
                "file_id": file_id,
                "first_event_id": str(row.get("first_event_id") or ""),
            }

    def _save_state(self) -> None:
        """原子落盘位点/派生状态（临时文件 + os.replace）。"""
        path = self._state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "version": _STATE_VERSION,
            "cursor": int(self._cursor),
            "library_events": sorted(self._library_processed),
            "files": {
                key: {
                    "file_id": str(self._files[key].get("file_id")),
                    "first_event_id": str(self._files[key].get("first_event_id")),
                }
                for key in sorted(self._files)
            },
        }
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, path)


__all__ = [
    "IndexReport",
    "IngestIndexer",
    "LIFECYCLE_TYPES",
    "SOURCE_INGEST",
]
