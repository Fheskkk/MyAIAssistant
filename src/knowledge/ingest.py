"""knowledge/ingest.py —— 个人资料摄取基座。

我是：一轮「扫描 → 指纹 → 提取 → T0 落账」管道（`Ingestor.run_once` 同步可
调用面，供调度/手动触发互斥包裹）。我不是：索引投影、提炼、
调度/backfill，也不做实时 watcher。

默认提取器注册表在 md/txt 之外挂 mp3/m4a/wav → ASR 提取器
（`AsrExtractor`）——音频字节经 ASR 客户端的批量分段面
`transcribe_segments(audio, *, format)` 转写，产物为带 `[HH:MM:SS]` 时间戳
分段的 `NormalizedDoc`（metadata 携带 `media_duration` 与 `segments`）。
ASR 客户端由构造 kw `asr_client`
注入（None = 声明式缺席）；knowledge 层不构造真实客户端、不 import speech
（真实装配归调度/装配面）。缺席时音频扩展名仍被
识别并每轮计 `skipped_reasons["asr_absent"]`（零 INGEST_FAILED、零事件、
零指纹）；转写异常/空产物落 INGEST_FAILED 并复用 `_failed` 下轮重试。

`run_once` 的 `content_time_from` / `content_time_before`
只收窄**候选选取**区间（下界闭、上界开，日期粒度）；`content_times(paths)`
提供只读 content_time 提示，供调度器逐轮派生近窗段/其余段，不落第二游标。

边界与纪律：
- **权威副本唯一**：不复制原始字节进项目数据根；只落指纹表（派生数据）与
  整篇提取产物（T0 事件 payload）。指纹表可由「目录 + T0 重放」重建
  （`rebuild_fingerprints`），是派生数据而非第二权威。成功摄取后**逐文件**
  原子落盘指纹；构造时以 T0 最新生命周期事件对账补/删指纹行
  （DELETED 最新不复活），调度器每轮锁内可经 `reconcile_from_t0()` 原地重复
  对账（保留稳定窗基线）。首次 backfill 完成时由
  调度器经 `mark_backfill_done()` 在表顶层写 `backfill_done: true`（行结构
  不变；未完成时不写该键）——该事实随派生表持久化，state 删除后仍能派生
  mode；若连指纹表一并删除并由 T0 重建，完成事实回退为按 T0 触发面保守
  判定。
- **已尝试口径**：`attempted_paths()` = 成功 ∪ 失败重试位 ∪ ASR 声明缺席，
  供调度器判断 backfill 是否已覆盖全部存量（consumed 仍只计成功）。
- **只读防线**：摄取目录的一切读取经 `knowledge.reader`（唯一读单元；open
  强制 r/rb），本模块只读指纹表/Raw 事件（data_root）与写 T0 事件/指纹表。
- **稳定窗**：文件内容 hash 与 mtime 连续两轮扫描未变才触发摄取；首轮仅建
  基线。内容变化/仅改 mtime 重新计稳；失败文件每轮重试（持续 INGEST_FAILED
  直到成功），不阻塞其它文件。
- **移动识别**：新路径 hash 命中「本轮消失路径」的旧指纹 → 移动候选；该轮
  不发 DELETED、不提取；稳定两轮后发一条 UPDATED（path=新路径，hash/text 取
  T0 旧版本产物），指纹行换到新路径。批量同型。
- **删除**：未命中移动的消失路径 → DELETED（历史事件不删），指纹行移除；
  重复扫描不重复 DELETED。整根不可达**或扫描不完整**（目录不可列出/stat
  失败）→ 本轮 unreachable 跳过，零事件、不得推断删除。
- **指纹重建**：目录可读且扫描完整才执行；同哈希不视为移动，只有 UPDATED
  `moved_from` 才迁移旧行（重复内容文件不丢行）。
- **content_time**：frontmatter `date` > 文件名 `YYYY-MM-DD` > mtime。
- **事件 schema**：四类事件（ingested/updated/deleted/ingest_failed）在
  `src/events.py` 与 `configs/event_registry.yaml` 五列契约登记；INGESTED/
  UPDATED 必携 path/content_hash/text/content_time/trigger。

依赖方向：knowledge → common/storage/events 合法；本模块不 import
memory/tools/adapters/speech。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import struct
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path, PurePosixPath

import yaml

from src import events
from src.knowledge import reader
from src.storage.reader import iter_events

# 事件类型常量（冻结值；注册表与 src.events.EVENT_TYPES 同源登记）
EVENT_INGESTED = "ingested"
EVENT_UPDATED = "updated"
EVENT_DELETED = "deleted"
EVENT_INGEST_FAILED = "ingest_failed"

# 本轮摘要的 skipped_reasons 固定键（契约：至少含这三键）
SKIP_STABLE_WINDOW = "stable_window"
SKIP_UNREACHABLE = "unreachable"
SKIP_NOT_CONFIGURED = "not_configured"
# 同哈希幂等（已摄取、内容未变）也属于「本轮未动作」，计入 skipped。
SKIP_UNCHANGED = "unchanged"
# ASR 角色缺席（asr_client=None）= 声明式不可用：音频本轮跳过、零 INGEST_FAILED。
SKIP_ASR_ABSENT = "asr_absent"

# 默认提取器扩展名（md/txt；音频挂同一注册表缝）
DEFAULT_EXTENSIONS = ("md", "txt")
# ASR 提取器扩展名（format 透传不带点的扩展名）
AUDIO_EXTENSIONS = ("mp3", "m4a", "wav")

_FILENAME_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


@dataclass
class NormalizedDoc:
    """提取器统一产物：规范化文本 + 元数据（来源路径/哈希/content_time 由
    Ingestor 补齐；提取器只负责文本规范化与自身可见的元数据）。"""

    text: str
    metadata: dict = field(default_factory=dict)


@dataclass
class IngestReport:
    """一轮扫描摘要（成功/跳过/失败计数 + 逐文件明细 + 轮级错误）。

    - `details`：逐文件明细，每项含 `path`（相对摄取根 POSIX）/`action`
      （ingested/updated/deleted/failed/skipped）/`reason`，并按需附带
      `event_id` / `moved_from` / `error`；本轮无任何文件动作时为空列表。
    - `errors`：轮级错误原因（扫描不完整/根不可达）；本轮照常跳过、不得
      据此推断删除。
    """

    ingested: int = 0
    updated: int = 0
    deleted: int = 0
    failed: int = 0
    skipped: int = 0
    extracted: int = 0
    skipped_reasons: dict = field(
        default_factory=lambda: {
            SKIP_STABLE_WINDOW: 0,
            SKIP_UNREACHABLE: 0,
            SKIP_NOT_CONFIGURED: 0,
            SKIP_UNCHANGED: 0,
            SKIP_ASR_ABSENT: 0,
        }
    )
    details: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def finalize(self) -> "IngestReport":
        self.skipped = sum(int(v) for v in self.skipped_reasons.values())
        return self

    def record_detail(self, path: str, action: str, reason: str, **extra) -> None:
        """登记一条逐文件明细（path 相对摄取根；action 为动作分型）。"""
        entry = {"path": str(path), "action": str(action), "reason": str(reason)}
        entry.update(extra)
        self.details.append(entry)


# --------------------------------------------------------------------- 提取器


def _decode_bytes(raw: bytes) -> str:
    """编码探测：UTF-8（含 BOM，utf-8-sig 剥离）优先，GBK 回退。

    两者都失败 → 上抛 UnicodeDecodeError（由 ingest 归一为 INGEST_FAILED，
    绝不静默产出替换符文本）。"""
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8")  # 触发明确异常（不吞）


def _split_frontmatter(text: str) -> tuple[dict, str]:
    """拆分 YAML frontmatter（首行 `---` … 闭合 `---`）。

    无 frontmatter → ({}, 原文)。frontmatter YAML 非法 → 原样上抛 YAMLError
    （调用方落 INGEST_FAILED）。闭合行缺失 → 视为无 frontmatter（不猜测半截
    文档结构）。
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    for index in range(1, len(lines)):
        if lines[index].strip() != "---":
            continue
        raw_yaml = "".join(lines[1:index])
        parsed = yaml.safe_load(raw_yaml) if raw_yaml.strip() else {}
        if parsed is None:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
        return parsed, "".join(lines[index + 1:])
    return {}, text


def _stringify(value) -> str:
    """元数据值 → 字符串（date/datetime 取 isoformat，其余 str）。"""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return "" if value is None else str(value)


def _normalize_tags(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [_stringify(item) for item in value if _stringify(item)]
    text = _stringify(value).strip()
    return [text] if text else []


def extract_text_document(raw, filename) -> NormalizedDoc:
    """默认 md/txt 提取器：解码 → frontmatter 拆分 → NormalizedDoc。

    wikilink（`[[…]]`）保留原文不解析；frontmatter 从规范化文本剥离，其
    date/tags 进元数据（date 会参与 content_time 优先级判定）。"""
    if isinstance(raw, str):
        text = raw
    else:
        text = _decode_bytes(bytes(raw))
    metadata: dict = {"filename": str(filename)}
    try:
        frontmatter, body = _split_frontmatter(text)
    except yaml.YAMLError:
        raise  # 解析失败型样本：交由 Ingestor 落 INGEST_FAILED
    if frontmatter:
        metadata["frontmatter"] = frontmatter
        if "date" in frontmatter:
            metadata["date"] = _stringify(frontmatter["date"])
        tags = _normalize_tags(frontmatter.get("tags"))
        if tags:
            metadata["tags"] = tags
    return NormalizedDoc(text=body, metadata=metadata)


# ---------------------------------------------------------------- 音频提取


def _format_timestamp(seconds) -> str:
    """秒 → `[HH:MM:SS]` 时间戳文本（秒向下取整；小时可两位以上）。"""
    total = int(float(seconds))
    if total < 0:
        total = 0
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _wav_duration_seconds(raw) -> float | None:
    """WAV RIFF 头 → 媒体时长秒（纯字节解析：零 open、零外部依赖）。

    只认 `RIFF....WAVE`；扫描 chunk 取 `fmt ` 的 byte_rate（缺失时用
    sample_rate×channels×bits/8 兜底）与 `data` 的实际字节数。非 WAV/
    头不完整/时长非正 → None（调用方退化为「时长未知」单段产物）。
    `data` 声明长度超出实际字节（截断/流式哨兵）时按实际字节计。
    """
    try:
        data = raw if isinstance(raw, bytes) else bytes(raw)
    except (TypeError, ValueError):
        return None
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    byte_rate = 0
    data_size = None
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = data[offset:offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        body = offset + 8
        if chunk_id == b"fmt ":
            if chunk_size < 16 or body + 16 > len(data):
                return None
            (_audio_format, channels, sample_rate, header_byte_rate,
             _block_align, bits) = struct.unpack_from("<HHIIHH", data, body)
            candidate = int(header_byte_rate)
            if candidate <= 0 and sample_rate and channels and bits >= 8:
                candidate = int(sample_rate) * int(channels) * int(bits // 8)
            if candidate > 0:
                byte_rate = candidate
        elif chunk_id == b"data":
            available = max(0, len(data) - body)
            data_size = int(chunk_size) if chunk_size <= available else available
        if byte_rate > 0 and data_size is not None:
            break
        offset = body + int(chunk_size) + (int(chunk_size) & 1)
    if byte_rate <= 0 or data_size is None or data_size <= 0:
        return None
    return data_size / byte_rate


def _render_timestamped_text(segments: list[dict]) -> str:
    """分段 → 每段一行 `[HH:MM:SS] 文本`（整篇产物的规范形态）。"""
    return "\n".join(
        f"[{_format_timestamp(segment['start'])}] {segment['text']}"
        for segment in segments
    )


def _validate_batch_segments(raw) -> list[dict]:
    """批量分段面返回值（秒级 `{start,end,text}`）→ 归一化分段列表。

    模块级校验（客户端遮蔽时也生效，注入缝不依赖供应商实现）：非空列表、
    逐段映射、start/end 均在场且为有限数值、0 <= start < end、text 非空、
    句序坐标单调非降（允许句间空白间隔，不重排、不补句）。任一不满足 →
    ValueError（Ingestor 归一为 INGEST_FAILED，零伪造时间段，不做均分
    估算）。
    """
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValueError(
            f"批量分段返回值应为列表，实得 {type(raw).__name__}（禁止估算坐标）")
    segments: list[dict] = []
    previous: tuple[float, float] | None = None
    for index, item in enumerate(raw):
        where = f"第 {index + 1} 段"
        if not isinstance(item, Mapping):
            raise ValueError(f"{where}不是映射（实得 {type(item).__name__}）")
        for key in ("start", "end"):
            value = item.get(key)
            if value is None:
                raise ValueError(f"{where}缺 {key} 坐标（禁止估算）")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"{where}.{key} 必须为数值（秒），实得 {value!r}")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"{where}.{key} 必须为有限数值，实得 {value!r}")
            if key == "start":
                start = number
            else:
                end = number
        if start < 0.0:
            raise ValueError(f"{where} start 不得为负：{start!r}")
        if end <= start:
            raise ValueError(f"{where} 坐标非法：start={start!r} end={end!r}")
        if previous is not None and (start < previous[0] or end < previous[1]):
            raise ValueError(
                f"{where}坐标倒序：start={start!r} end={end!r}"
                f"（前一段 {previous!r}；不得重排）")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{where}缺 text（分段文本不得丢失）")
        segments.append({"start": start, "end": end, "text": text})
        previous = (start, end)
    if not segments:
        raise ValueError("批量分段产物为空（零段），按失败处理")
    return segments


class AsrExtractor:
    """音频提取器：raw bytes → ASR → 时间戳 NormalizedDoc。

    只调客户端的批量分段面 `transcribe_segments(audio, *, format)`，消费
    归一化秒级 `[{start,end,text}]`（毫秒→秒与供应商报文归一在 speech
    provider；本层不解析供应商 JSON），并按同一组真实分段渲染整篇文本与
    metadata.segments；缺坐标/非法坐标 → 明确失败（ValueError，经 Ingestor
    落 INGEST_FAILED），不做均分估算。客户端没有可调用的
    `transcribe_segments` → RuntimeError（同样落 INGEST_FAILED）。

    knowledge 层不 import speech、不构造真实客户端。format 为不带点的扩展名；
    wav 媒体时长由 RIFF 头解析（字节面），mp3/m4a 未知。

    客户端缺席（None）时本提取器仍注册——音频扩展名保持「可识别」，
    `Ingestor` 在提取闸前按 `asr_absent` 跳过；若被直接调用则抛
    RuntimeError（不静默产出空文档）。

    失败分型：客户端异常原样上抛；分段产物为空/坐标非法 → ValueError；
    客户端缺少分段面 → RuntimeError（均落入 Ingestor 的 INGEST_FAILED +
    下轮重试）。
    """

    #: 注册表标记：本提取器由 ASR 客户端驱动（Ingestor 缺席跳过判定用）
    asr_backed = True

    def __init__(self, asr_client=None) -> None:
        self.asr_client = asr_client

    def __call__(self, raw, filename) -> NormalizedDoc:
        if self.asr_client is None:
            raise RuntimeError("ASR 客户端缺席（asr_absent）")
        extension = _normalize_extension(PurePosixPath(str(filename)).suffix)
        audio = raw if isinstance(raw, bytes) else bytes(raw)
        segment_fn = getattr(self.asr_client, "transcribe_segments", None)
        if not callable(segment_fn):
            raise RuntimeError(
                "ASR 客户端缺少批量分段面 transcribe_segments（无法取得真实时间坐标）")
        # 只调批量分段面（零二次计费、零估算回退）。同步阻塞面：异常
        # 原样上抛（Ingestor 归一为 INGEST_FAILED）。供应商毫秒→秒归一在
        # speech provider；本层只消费秒级结果并复核。
        segments = _validate_batch_segments(segment_fn(audio, format=extension))
        duration = _wav_duration_seconds(audio) if extension == "wav" else None
        return NormalizedDoc(
            text=_render_timestamped_text(segments),
            metadata={
                "filename": PurePosixPath(str(filename)).name,
                "media_duration": duration,
                "segments": segments,
                "asr_format": extension,
            },
        )


def _default_extractors(asr_client=None) -> dict:
    extractors = {
        extension: extract_text_document for extension in DEFAULT_EXTENSIONS
    }
    for extension in AUDIO_EXTENSIONS:
        extractors[extension] = AsrExtractor(asr_client)
    return extractors


def _normalize_extension(extension) -> str:
    return str(extension or "").strip().lower().lstrip(".")


def _jsonable(value):
    """元数据 → JSON 可序列化形态（date/datetime → iso 字符串）。"""
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _content_time(metadata: Mapping, relative_path: str, mtime: float) -> str:
    """content_time 三优先级：frontmatter date > 文件名日期 > mtime。"""
    for key in ("date", "content_time"):
        value = metadata.get(key) if isinstance(metadata, Mapping) else None
        if value not in (None, ""):
            text = _stringify(value).strip()
            if text:
                return text
    match = _FILENAME_DATE.search(PurePosixPath(relative_path).name)
    if match:
        return match.group(1)
    return datetime.fromtimestamp(mtime).date().isoformat()


def content_time_date(value) -> date | None:
    """content_time / 窗口边界 ISO 字符串 → 日期（取前 10 字符，日期粒度）。

    近窗判定与 `run_once` 区间缝共用本解析。content_time 的
    消费粒度是日期（frontmatter date / 文件名日期 / mtime 日期；只比较
    前 10 字符），故日期时间串取日期部分。不可解析 = None——由调用方决定
    归属：窗口下界不收录（无法证明在近窗），上界收录（归其余段，保证存量
    最终都会被处理）。
    """
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _content_time_within(value, *, lower: str | None,
                         upper: str | None) -> bool:
    """content_time 是否落在 `[lower, upper)`（日期粒度；None 边界 = 不限）。

    候选区间：下界闭（content_time == 窗口起点归近窗），
    上界开（content_time == 窗口起点不得落入其余段）。
    """
    when = content_time_date(value)
    if lower is not None:
        floor = content_time_date(lower)
        if floor is not None and (when is None or when < floor):
            return False
    if upper is not None:
        ceiling = content_time_date(upper)
        if ceiling is not None and when is not None and when >= ceiling:
            return False
    return True


def _content_time_bound(value) -> str | None:
    """区间边界归一：None/空白 = 不限；否则去空白字符串。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# --------------------------------------------------------------------- 主单元


class Ingestor:
    """摄取基座：指纹表 + 稳定窗 + 移动/删除识别 + 四类事件落账。"""

    def __init__(self, data_root, ingest_root="", *, whitelist=(), blacklist=(),
                 extractors=None, clock=None, asr_client=None, writer=None) -> None:
        self.data_root = Path(data_root)
        root_text = "" if ingest_root is None else str(ingest_root)
        # 相对路径按**进程 cwd** 解析（本类不做配置装载）；装配时须
        # 统一归一为绝对路径（如仓库根 base），避免随启动 cwd 漂移。
        self.ingest_root = Path(root_text) if root_text else None
        self.whitelist = tuple(str(item) for item in whitelist)
        self.blacklist = tuple(str(item) for item in blacklist)
        # ASR 客户端只经构造注入（鸭子面，None = 声明式缺席）；
        # knowledge 层绝不构造真实客户端（真实装配归调度/装配面）。
        self.asr_client = asr_client
        self.extractors: dict = _default_extractors(asr_client)
        if extractors:
            for extension, extractor in dict(extractors).items():
                self.register_extractor(extension, extractor)
        self.clock = clock
        self.fingerprints_path = self.data_root / "knowledge" / "fingerprints.json"
        # 首次 backfill 完成事实（随指纹派生表落盘；state 删除后仍可
        # 由「目录 + 指纹 + T0」区分「backfill 中途」与「完成后的新文件」）。
        self.backfill_done = False
        self.fingerprints: dict[str, dict] = self._load_fingerprints()
        # 稳定窗基线（path -> {hash, mtime, kind, old_path?}）：进程内状态，
        # 连续两轮扫描相同才触发；指纹表只承载「已摄取」的派生事实。
        self._pending: dict[str, dict] = {}
        # 失败重试位（path -> {hash, mtime, kind}）：每轮重试直到成功。
        self._failed: dict[str, dict] = {}
        # 事件写入口由装配根注入（PG writer）；None = 装配错误，写时失败关闭。
        self._writer: object | None = writer
        self._dirty = False
        # 启动对账——事件已逐文件落 T0、指纹因崩溃未落时，
        # 用 T0 最新生命周期事件补/删指纹行（不复活已删除文件）。
        self._reconcile_fingerprints_from_events()

    # ------------------------------------------------------------ 注册表缝

    def register_extractor(self, extension, extractor) -> None:
        """登记扩展名 → 提取器（签名 `(raw_bytes_or_str, filename) -> NormalizedDoc`）。"""
        if not callable(extractor):
            raise TypeError("提取器必须可调用：extractor(raw, filename) -> NormalizedDoc")
        self.extractors[_normalize_extension(extension)] = extractor

    def _asr_client_absent_for(self, relative_path: str) -> bool:
        """该路径是否由「ASR 客户端缺席」的音频提取器承载（跳过判定）。"""
        extension = _normalize_extension(PurePosixPath(relative_path).suffix)
        extractor = self.extractors.get(extension)
        return isinstance(extractor, AsrExtractor) and extractor.asr_client is None

    def attempted_paths(self, paths) -> set[str]:
        """「已尝试/已处理」口径（退出判定；与 consumed 分离）。

        = 成功（指纹表）∪ 失败重试位 ∪ ASR 声明缺席，与给定路径集合求交。
        `consumed` 仍只计成功（指纹行）；失败/asr_absent 只用于判断 backfill
        是否已覆盖全部存量，退出后失败文件仍按既有纪律在常规轮重试。
        """
        candidates = {str(path) for path in paths}
        attempted = candidates & set(self.fingerprints)
        attempted |= candidates & set(self._failed)
        attempted |= {
            relative for relative in candidates
            if self._asr_client_absent_for(relative)
        }
        return attempted

    def content_times(self, paths) -> dict[str, str]:
        """只读 content_time 提示（给定相对路径集合 → 提示串；缺失路径省略）。

        调度器据此把「支持文件 − attempted」分为近窗/其余
        两段，**不落任何状态、不产生事件**。读取经 `knowledge.reader`（唯一
        只读单元）：md/txt 仅读有界头部（frontmatter date 优先），其余走
        文件名日期/mtime 兜底（与事件侧 `_content_time` 同优先级）。目录
        不可达/扫描不完整 → 空映射（调用方按「无近窗候选」退化）。
        """
        wanted = {str(path) for path in paths or ()}
        if not wanted or self.ingest_root is None:
            return {}
        root = self.ingest_root
        if not root.is_dir():
            return {}
        try:
            entries = reader.scan(
                root, whitelist=self.whitelist, blacklist=self.blacklist)
        except OSError:
            return {}
        out: dict[str, str] = {}
        for entry in entries:
            if entry.relative_path not in wanted:
                continue
            out[entry.relative_path] = self._content_time_hint(entry)
        return out

    # ------------------------------------------------------------ 指纹表

    def _load_fingerprints(self) -> dict[str, dict]:
        path = self.fingerprints_path
        if not path.is_file():
            return {}
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}  # 派生表损坏 = 按缺席处理（可由 rebuild_fingerprints 重建）
        if not isinstance(document, Mapping):
            return {}
        # 首次 backfill 完成事实（缺省/非 True = 未完成）。
        self.backfill_done = document.get("backfill_done") is True
        rows = document.get("fingerprints")
        out: dict[str, dict] = {}
        if not isinstance(rows, Mapping):
            return out
        for key, row in rows.items():
            if not isinstance(row, Mapping):
                continue
            relative = self._relative_of(row.get("path", key))
            if not relative:
                continue
            out[relative] = {
                "path": relative,
                "content_hash": row.get("content_hash"),
                "mtime": row.get("mtime", 0.0),
                "last_ingest_event_id": row.get("last_ingest_event_id"),
            }
        return out

    def _reconcile_fingerprints_from_events(self) -> bool:
        """T0 最新生命周期事实 → 指纹表原地合并。

        轮内崩溃窗口：INGESTED/UPDATED/DELETED 事件**逐文件**先落 T0，指纹
        表若只在轮末保存，重启/常驻实例已落事件的路径会被重复摄取或重复
        删除。本方法按事件顺序重放四类生命周期，取每个路径的最新事实合并
        进磁盘表：

        - 最新为 INGESTED/UPDATED → 补行（缺行即崩溃窗口）或覆盖更旧行；
          磁盘行与 T0 行指向同一事件时保留磁盘行（mtime 是最近观测值）；
        - 最新为 DELETED（或 UPDATED.moved_from 迁走的旧路径）→ 移除该行，
          **不得**把已删除文件从磁盘表复活。

        T0 读取失败/损坏时保守返回 False：保持磁盘表原样（不落空表）。合并
        有变化才原子落盘一次；不产生任何摄取事件。锁内原地对账复用时不整体
        清空 `_pending` / `_failed`（稳定窗基线保留），仅对 T0 已删除/迁走的
        路径清理对应基线。返回是否有行变化。
        """
        latest: dict[str, dict] = {}
        removed: set[str] = set()
        try:
            for event in iter_events(self.data_root):
                payload = event.payload if isinstance(event.payload, Mapping) else {}
                relative = self._relative_of(payload.get("path"))
                if not relative:
                    continue
                if event.type == EVENT_DELETED:
                    latest.pop(relative, None)
                    removed.add(relative)
                    continue
                if event.type not in (EVENT_INGESTED, EVENT_UPDATED):
                    continue
                if event.type == EVENT_UPDATED:
                    moved_from = self._relative_of(payload.get("moved_from"))
                    if moved_from and moved_from != relative:
                        latest.pop(moved_from, None)
                        removed.add(moved_from)
                removed.discard(relative)
                try:
                    mtime = float(payload.get("mtime") or 0.0)
                except (TypeError, ValueError):
                    mtime = 0.0
                latest[relative] = {
                    "path": relative,
                    "content_hash": payload.get("content_hash"),
                    "mtime": mtime,
                    "last_ingest_event_id": event.event_id,
                }
        except Exception:  # noqa: BLE001 — 对账只读：T0 不可读时保持磁盘表
            return False

        merged = {path: dict(row) for path, row in self.fingerprints.items()}
        changed = False
        for path in removed:
            if merged.pop(path, None) is not None:
                changed = True
            # 已删除/已迁走路径的进程内基线随 T0 事实失效（若文件重新出现，
            # 应重新走稳定窗，而不是沿用删除前的 pending/失败位）。
            self._pending.pop(path, None)
            self._failed.pop(path, None)
        for path, row in latest.items():
            existing = merged.get(path)
            if (existing is not None
                    and existing.get("last_ingest_event_id")
                    == row["last_ingest_event_id"]
                    and existing.get("content_hash") == row["content_hash"]):
                continue
            merged[path] = row
            changed = True
        # T0 已确认成功的路径不再保留失败重试位：`run_once` 的失败重试分支
        # 先于指纹闸，残留同内容失败位会绕过指纹再落一条 INGESTED/ASR。
        # 清理**不依赖指纹行是否变化**：另一进程已落盘成功时 merged 行与 T0
        # 行相同（changed=False），本进程 `_failed` 仍必须失效——
        # 否则该分支会重复 ASR 并落第二条 INGESTED。
        for path, row in merged.items():
            failure = self._failed.get(path)
            if failure is not None and row.get("content_hash") == failure.get("hash"):
                del self._failed[path]
        if not changed:
            return False
        self.fingerprints = merged
        try:
            self._save_fingerprints()
        except OSError:
            pass  # 派生表落盘失败不阻断构造；内存行仍用于本轮去重
        return True

    def reconcile_from_t0(self) -> bool:
        """锁内原地对账：T0 生命周期事实并入指纹表。

        与构造期对账同一语义（`_reconcile_fingerprints_from_events`），可在
        常驻实例上每轮重复调用；覆盖「事件已落 T0、指纹未落/未移除」的跨
        进程崩溃窗口，且**不整体清空**稳定窗 `_pending` / 失败位 `_failed`
        （重建 Ingestor 会丢基线；仅 T0 已删除/迁走的路径清理对应基线）。
        返回指纹行是否有变化。
        """
        return self._reconcile_fingerprints_from_events()

    def reload_fingerprints(self) -> bool:
        """从磁盘重读指纹行与完成事实（锁内刷新；保留稳定窗/失败位）。

        另一进程可能已完成摄取并原子落盘（T0 事件 + 指纹行 + 完成键）；
        常驻实例轮内观测到签名变化时用本方法吸收磁盘事实。同名磁盘行覆盖
        内存行（已落盘事实优先），内存中磁盘尚未包含的行保留，随后由
        `reconcile_from_t0()` 按 T0 事实补齐/移除。返回是否有变化。
        """
        previous_done = self.backfill_done
        try:
            rows = self._load_fingerprints()
        except Exception:  # noqa: BLE001 — 派生表不可读：保持内存表
            return False
        if previous_done:
            # 完成事实单调：本进程已观测到完成，不因磁盘旧快照回退。
            self.backfill_done = True
        if not isinstance(rows, Mapping):
            return False
        merged = {path: dict(row) for path, row in self.fingerprints.items()}
        for path, row in rows.items():
            merged[path] = dict(row)
        changed = (
            merged != self.fingerprints or self.backfill_done != previous_done
        )
        self.fingerprints = merged
        return changed

    def mark_backfill_done(self) -> None:
        """记录「首次 backfill 已完成」派生事实。

        随指纹表原子落盘（顶层键 `backfill_done: true`，不改指纹行结构）；
        state 删除后 `_derive_mode` 仅凭该事实 + 目录 + T0 即可区分「backfill
        中途」与「完成后的新文件」。幂等：已置真时不重复写盘。
        """
        if self.backfill_done:
            return
        self.backfill_done = True
        self._write_fingerprints(self._fingerprints_document())

    def _fingerprints_document(self) -> dict:
        """指纹表 JSON 文档（行结构 + 完成键）。"""
        document = {
            "version": 1,
            "fingerprints": {
                key: dict(self.fingerprints[key]) for key in sorted(self.fingerprints)
            },
        }
        if self.backfill_done:
            # 只在完成时写该键。
            document["backfill_done"] = True
        return document

    def _write_fingerprints(self, document: dict) -> None:
        """原子落盘给定文档（临时文件 + os.replace）。"""
        path = self.fingerprints_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, path)

    def _save_fingerprints(self) -> None:
        self._write_fingerprints(self._fingerprints_document())

    def _relative_of(self, value) -> str | None:
        """路径归一为摄取根相对 POSIX（绝对路径容忍；空值 None）。"""
        if value is None:
            return None
        text = str(value)
        if not text:
            return None
        path = Path(text)
        if path.is_absolute():
            root = self.ingest_root
            if root is not None:
                try:
                    return path.relative_to(root).as_posix()
                except ValueError:
                    pass
            return path.as_posix()
        return PurePosixPath(text).as_posix()

    # ------------------------------------------------------------ 事件写面

    def _append(self, event) -> None:
        if self._writer is None:
            raise RuntimeError(
                "Ingestor 未注入事件 writer：运行时事件必须经装配后的 PG writer"
            )
        asyncio.run(self._writer.append(event))

    def _emit(self, event_type: str, payload: dict):
        event = events.new_event(event_type, None, **payload)
        # 事件版本判新的血缘闭环——摄取事件 payload 记录产出该版本的
        # event_id（与 KB 条目 `event_id` 同口径）。envelope 已有该键，
        # payload 面重复一份供派生消费方直接读取；
        # 未知 payload 键按 schema 演进「只加不改」容忍。
        event.payload.setdefault("event_id", event.event_id)
        self._append(event)
        return event

    # ------------------------------------------------------------ 提取

    def _extract(self, entry, raw: bytes, content_hash: str) -> tuple[NormalizedDoc, str]:
        extractor = self.extractors.get(_normalize_extension(PurePosixPath(
            entry.relative_path).suffix))
        if extractor is None:
            raise LookupError(f"无注册提取器：{PurePosixPath(entry.relative_path).suffix!r}")
        document = extractor(raw, PurePosixPath(entry.relative_path).name)
        if not isinstance(document, NormalizedDoc):
            raise TypeError(
                "提取器返回值必须是 NormalizedDoc："
                f"{type(document).__name__}"
            )
        metadata = dict(document.metadata or {})
        metadata.setdefault("source_path", entry.relative_path)
        metadata.setdefault("content_hash", content_hash)
        content_time = _content_time(metadata, entry.relative_path, entry.mtime)
        metadata["content_time"] = content_time
        return NormalizedDoc(text=str(document.text), metadata=metadata), content_time

    def _success_payload(self, entry, content_hash: str, document: NormalizedDoc,
                         content_time: str, trigger: str,
                         batch_id: str | None = None) -> dict:
        metadata = _jsonable(document.metadata)
        tags = metadata.get("tags") if isinstance(metadata, Mapping) else None
        payload = {
            "path": entry.relative_path,
            "content_hash": content_hash,
            "text": document.text,
            "content_time": content_time,
            "trigger": str(trigger),
            "mtime": float(entry.mtime),
            "size": int(entry.size),
            "tags": list(tags) if isinstance(tags, list) else [],
            "metadata": metadata,
        }
        if batch_id:
            # backfill 批次标识（批内一致、批间不同）；非 backfill
            # 轮次不写该键。
            payload["batch_id"] = str(batch_id)
        return payload

    def _record_success(self, entry, content_hash: str, event,
                        report: IngestReport, *, extracted: bool) -> None:
        self.fingerprints[entry.relative_path] = {
            "path": entry.relative_path,
            "content_hash": content_hash,
            "mtime": float(entry.mtime),
            "last_ingest_event_id": event.event_id,
        }
        self._pending.pop(entry.relative_path, None)
        self._failed.pop(entry.relative_path, None)
        self._dirty = True
        # 成功摄取后**逐文件**原子落盘指纹（事件已落 T0 与
        # 指纹可见性对齐；轮内崩溃后重启不再依赖 T0 对账才去重）。
        self._save_fingerprints()
        self._dirty = False
        if extracted:
            report.extracted += 1

    def _record_failure(self, entry, content_hash: str | None, error: str,
                        trigger: str, report: IngestReport, kind: str,
                        batch_id: str | None = None) -> None:
        payload = {
            "path": entry.relative_path,
            "trigger": str(trigger),
            "error": error,
            "mtime": float(entry.mtime),
        }
        if content_hash:
            payload["content_hash"] = content_hash
        if batch_id:
            payload["batch_id"] = str(batch_id)
        self._emit(EVENT_INGEST_FAILED, payload)
        self._failed[entry.relative_path] = {
            "hash": content_hash,
            "mtime": float(entry.mtime),
            "kind": kind,
        }
        self._pending.pop(entry.relative_path, None)
        report.failed += 1
        report.record_detail(
            entry.relative_path, "failed", "error", error=error
        )

    # ------------------------------------------------------------ 主流程

    def _content_time_hint(self, entry, raw: bytes | None = None) -> str:
        """轻量 content_time 排序提示（backfill 旧→新；不整篇读取）。

        优先级与事件侧 `_content_time` 同源：frontmatter `date`（其次
        `content_time`）> 文件名 `YYYY-MM-DD` > mtime 日期。md/txt 只读头部
        有界字节（调用方通常已持本轮哈希用的字节，直接复用）；音频等二进制
        不读头部，直接文件名/mtime。解析失败静默回落——排序提示不是权威值，
        真正落事件的 content_time 仍由 `_content_time` 在提取后计算。
        """
        extension = _normalize_extension(PurePosixPath(entry.relative_path).suffix)
        if extension in DEFAULT_EXTENSIONS:
            if raw is None:
                try:
                    raw = reader.read_head(entry.absolute_path)
                except OSError:
                    raw = b""
            try:
                text = _decode_bytes(raw)
            except UnicodeDecodeError:
                text = bytes(raw).decode("utf-8", errors="ignore")
            try:
                frontmatter, _ = _split_frontmatter(text)
            except yaml.YAMLError:
                frontmatter = {}
            for key in ("date", "content_time"):
                value = frontmatter.get(key)
                if value in (None, ""):
                    continue
                hint = _stringify(value).strip()
                if hint:
                    return hint
        match = _FILENAME_DATE.search(
            PurePosixPath(entry.relative_path).name)
        if match:
            return match.group(1)
        return datetime.fromtimestamp(entry.mtime).date().isoformat()

    def _hold_candidate(self, entry, content_hash: str,
                        report: IngestReport) -> None:
        """限额未选中的候选：只维护稳定窗基线，不落任何事件。

        已稳定（pending 与本轮观测一致）→ 原样保持 pending；本轮是首次观测
        或内容/mtime 变化 → 重计基线（与 `_stable_then` 的跳过计数同口径）。
        """
        relative = entry.relative_path
        pending = self._pending.get(relative)
        if (pending is not None and pending.get("hash") == content_hash
                and pending.get("mtime") == float(entry.mtime)
                and pending.get("kind") == "new"):
            return
        self._pending[relative] = {
            "hash": content_hash,
            "mtime": float(entry.mtime),
            "kind": "new",
        }
        report.skipped_reasons[SKIP_STABLE_WINDOW] += 1
        report.record_detail(relative, "skipped", SKIP_STABLE_WINDOW)

    def run_once(self, trigger: str = "manual", limit: int | None = None,
                 order_by_content_time: bool = False,
                 batch_id: str | None = None,
                 content_time_from: str | None = None,
                 content_time_before: str | None = None) -> IngestReport:
        """同步执行一轮摄取，返回本轮摘要（IngestReport）。

        可选参数（均可选；全不传 = 不限额、不排序、不设区间）：
        - `limit`：只对「尚未摄取且已过稳定窗」的候选最多提取 N 个；其余
          候选保持 pending（零事件、零失败、零删除），下轮继续。
        - `order_by_content_time`：候选按 content_time 旧→新处理/选取（轻量
          头部读取 + 文件名/mtime 兜底，经 `knowledge.reader` 只读）。
        - `batch_id`：非空时透传进本轮所有摄取事件 payload（backfill 批次
          标识；普通轮次保持缺席）。
        - `content_time_from` / `content_time_before`：ISO
          日期/时间字符串，**仅影响 backfill 候选选取**——下界闭、上界开；
          未传 = 不设区间（现行为）。区间外的候选只维护稳定窗基线，零事件，
          仍由后续轮次处理（指纹表闸保证每文件只摄取一次）。
        """
        report = IngestReport()
        if self.ingest_root is None:
            report.skipped_reasons[SKIP_NOT_CONFIGURED] += 1
            return report.finalize()
        root = self.ingest_root
        if not root.is_dir():
            return self._skip_round(report, f"摄取根不可达：{root}")
        try:
            entries = reader.scan(root, whitelist=self.whitelist,
                                  blacklist=self.blacklist)
        except OSError as exc:
            # 目录不可读 / 子目录 scandir 失败 / stat 失败：本清单不完整，
            # 不得据此推断删除，本轮零事件。
            return self._skip_round(report, f"{type(exc).__name__}: {exc}")
        if not root.is_dir():
            # 扫描期间整根消失/卸载：不得把「读不到」推断成文件删除
            return self._skip_round(report, f"扫描期间摄取根消失：{root}")

        current: dict[str, reader.ScannedFile] = {}
        for entry in entries:
            extension = _normalize_extension(
                PurePosixPath(entry.relative_path).suffix)
            if extension in self.extractors:
                current[entry.relative_path] = entry

        # 消失的稳定窗/失败位清理（未跨轮保留幽灵状态）
        for relative in list(self._pending):
            if relative not in current:
                del self._pending[relative]
        for relative in list(self._failed):
            if relative not in current:
                del self._failed[relative]

        # ASR 客户端缺席 = 音频声明式不可用。音频扩展名仍保留在
        # current（不当未知扩展名静默过滤，也不触发删除推断），但本轮零读取、
        # 零事件、零指纹，只计数 skipped_reasons["asr_absent"]；恢复注入后
        # 按稳定窗正常摄取。
        absent_audio = {
            relative for relative in current
            if self._asr_client_absent_for(relative)
        }
        for relative in absent_audio:
            self._pending.pop(relative, None)
            self._failed.pop(relative, None)

        # 哈希轮：本轮读到的字节即提取轮要用的字节（同轮缓存，消 TOCTOU）。
        # 已摄取且同哈希（幂等）的文件不会提取，字节不驻留以控内存。
        hashes: dict[str, str] = {}
        pending_raw: dict[str, bytes] = {}
        read_errors: dict[str, str] = {}
        for relative in sorted(current):
            if relative in absent_audio:
                continue  # ASR 缺席：声明式不可用，零读取
            entry = current[relative]
            try:
                raw = reader.read_bytes(entry.absolute_path)
                content_hash = hashlib.sha256(raw).hexdigest()
            except Exception as exc:  # 单文件读失败不阻塞其它文件
                read_errors[relative] = f"{type(exc).__name__}: {exc}"
                continue
            hashes[relative] = content_hash
            previous = self.fingerprints.get(relative)
            if (previous is None
                    or previous.get("content_hash") != content_hash
                    or relative in self._failed):
                pending_raw[relative] = raw

        move_map = self._detect_moves(current, hashes)

        # 限额/旧→新排序/区间选取只关心「尚未摄取」的候选（新路径 +
        # 失败重试）。候选提示从本轮已读字节取（零额外 I/O），缺失时才读头部。
        lower = _content_time_bound(content_time_from)
        upper = _content_time_bound(content_time_before)
        need_hints = (
            bool(order_by_content_time) or limit is not None
            or lower is not None or upper is not None
        )
        hints: dict[str, str] = {}
        candidate_paths: set[str] = set()
        if need_hints:
            for relative, entry in current.items():
                if relative in absent_audio:
                    continue
                if (self.fingerprints.get(relative) is None
                        or relative in self._failed):
                    candidate_paths.add(relative)
                    hints[relative] = self._content_time_hint(
                        entry, pending_raw.get(relative))
            if lower is not None or upper is not None:
                # 区间外候选不参与本轮限额选取（仍走稳定窗基线维护）；
                # 下界闭/上界开，未知 content_time 归其余段（上界收录）。
                candidate_paths = {
                    relative for relative in candidate_paths
                    if _content_time_within(
                        hints.get(relative, ""), lower=lower, upper=upper)
                }

        selected: set[str] | None = None
        if limit is not None:
            fresh_ready: list[str] = []
            retry_ready: list[str] = []
            for relative in candidate_paths:
                if relative in read_errors or relative in move_map:
                    continue
                content_hash = hashes.get(relative)
                if not content_hash:
                    continue
                failure = self._failed.get(relative)
                pending = self._pending.get(relative)
                if failure is not None and failure.get("hash") == content_hash:
                    retry_ready.append(relative)
                elif (pending is not None
                      and pending.get("hash") == content_hash
                      and pending.get("mtime") == float(current[relative].mtime)
                      and pending.get("kind") == "new"):
                    fresh_ready.append(relative)
            # 限额优先「从未尝试过的新候选」（旧→新），失败重试
            # 只用剩余额度补位——足够多的旧失败文件不得饿死健康新文件。
            def order_key(relative: str):
                return (hints.get(relative, ""), current[relative].mtime,
                        relative)

            fresh_ready.sort(key=order_key)
            retry_ready.sort(key=order_key)
            budget = max(0, int(limit))
            selected = set(fresh_ready[:budget])
            remaining = budget - len(selected)
            if remaining > 0:
                selected.update(retry_ready[:remaining])

        if order_by_content_time:
            # 已摄取/未入选文件不参与事件序断言；候选按 content_time 升序
            # （同时间以 mtime/路径确定性兜底）。
            process_order = sorted(current, key=lambda rel: (
                hints.get(rel, ""), current[rel].mtime, rel))
        else:
            process_order = sorted(current)

        for relative in sorted(read_errors):
            self._record_failure(
                current[relative], None, read_errors[relative], trigger,
                report, "new" if relative not in self.fingerprints else "update",
                batch_id=batch_id,
            )

        for relative in process_order:
            if relative in absent_audio:
                report.skipped_reasons[SKIP_ASR_ABSENT] += 1
                report.record_detail(relative, "skipped", SKIP_ASR_ABSENT)
                continue
            if relative in read_errors:
                continue
            entry = current[relative]
            content_hash = hashes[relative]
            raw = pending_raw.pop(relative, None)
            previous = self.fingerprints.get(relative)

            if relative in move_map:
                self._handle_move(entry, content_hash, move_map[relative],
                                  trigger, report, raw=raw, batch_id=batch_id)
                continue

            failure = self._failed.get(relative)
            if failure is not None and failure.get("hash") not in (None, content_hash):
                del self._failed[relative]  # 失败后文件又变了：重新走稳定窗
                failure = None
            if failure is not None and failure.get("hash") == content_hash:
                if selected is not None and relative not in selected:
                    continue  # 限额未选中：保留失败位，下轮重试
                self._attempt(entry, content_hash, trigger, report,
                              kind=failure.get("kind", "update"), raw=raw,
                              batch_id=batch_id)
                continue

            if previous is not None:
                if previous.get("content_hash") == content_hash:
                    # 同哈希幂等：零事件；mtime 刷新为最新观测（派生表与目录一致）
                    if previous.get("mtime") != float(entry.mtime):
                        previous["mtime"] = float(entry.mtime)
                        self._dirty = True
                    self._pending.pop(relative, None)
                    report.skipped_reasons[SKIP_UNCHANGED] += 1
                    report.record_detail(relative, "skipped", SKIP_UNCHANGED)
                    continue
                self._stable_then(entry, content_hash, "update", trigger,
                                  report, raw=raw, batch_id=batch_id)
            else:
                if selected is not None and relative not in selected:
                    # 限额未入选：只维护稳定窗基线，不落事件/失败/删除。
                    self._hold_candidate(entry, content_hash, report)
                    continue
                self._stable_then(entry, content_hash, "new", trigger,
                                  report, raw=raw, batch_id=batch_id)
        pending_raw.clear()

        self._emit_deletions(current, move_map, trigger, report,
                             batch_id=batch_id)
        if self._dirty:
            self._save_fingerprints()
            self._dirty = False
        return report.finalize()

    def _skip_round(self, report: IngestReport, reason: str) -> IngestReport:
        """整轮不可达：记 unreachable + 原因；零事件、不得推断删除。"""
        report.skipped_reasons[SKIP_UNREACHABLE] += 1
        report.errors.append(str(reason))
        return report.finalize()

    # ------------------------------------------------------------ 稳定窗

    def _stable_then(self, entry, content_hash: str, kind: str, trigger: str,
                     report: IngestReport, *, raw: bytes | None = None,
                     batch_id: str | None = None) -> None:
        """稳定窗闸：本轮观测与上轮相同 → 触发；否则只更新基线。"""
        relative = entry.relative_path
        pending = self._pending.get(relative)
        if (pending is not None and pending.get("hash") == content_hash
                and pending.get("mtime") == float(entry.mtime)
                and pending.get("kind") == kind):
            self._attempt(entry, content_hash, trigger, report, kind=kind,
                          raw=raw, batch_id=batch_id)
            return
        self._pending[relative] = {
            "hash": content_hash,
            "mtime": float(entry.mtime),
            "kind": kind,
        }
        report.skipped_reasons[SKIP_STABLE_WINDOW] += 1
        report.record_detail(relative, "skipped", SKIP_STABLE_WINDOW)

    def _attempt(self, entry, content_hash: str, trigger: str,
                 report: IngestReport, *, kind: str, raw: bytes | None = None,
                 batch_id: str | None = None) -> None:
        """提取并落 INGESTED/UPDATED；失败落 INGEST_FAILED 并登记重试。

        `raw` 是本轮哈希所用的同一份字节（消除「哈希轮/提取轮」二次读取的
        TOCTOU）。仅在无缓存（如移动回退路径）时重读，且重读后必须复核
        哈希——不一致即按失败处理并重计稳，绝不落「哈希对应旧字节、text
        对应新字节」的事件。
        """
        try:
            if raw is None:
                raw = reader.read_bytes(entry.absolute_path)
                actual_hash = hashlib.sha256(raw).hexdigest()
                if actual_hash != content_hash:
                    raise RuntimeError(
                        "提取前重读的字节哈希与本轮扫描哈希不一致（文件在轮内被改写）"
                    )
            document, content_time = self._extract(entry, raw, content_hash)
        except Exception as exc:
            self._record_failure(entry, content_hash,
                                 f"{type(exc).__name__}: {exc}", trigger,
                                 report, kind, batch_id=batch_id)
            return
        event_type = EVENT_INGESTED if kind == "new" else EVENT_UPDATED
        event = self._emit(
            event_type,
            self._success_payload(entry, content_hash, document, content_time,
                                  trigger, batch_id=batch_id),
        )
        if kind == "new":
            report.ingested += 1
        else:
            report.updated += 1
        report.record_detail(
            entry.relative_path, event_type,
            "new" if kind == "new" else "content_changed",
            event_id=event.event_id,
        )
        self._record_success(entry, content_hash, event, report, extracted=True)

    # ------------------------------------------------------------ 移动识别

    def _detect_moves(self, current: Mapping, hashes: Mapping) -> dict[str, str]:
        """同哈希换路径 → {新路径: 旧路径}；旧路径本轮不判删除。"""
        missing = sorted(set(self.fingerprints) - set(current))
        new_paths = sorted(set(current) - set(self.fingerprints))
        if not missing or not new_paths:
            return {}
        missing_by_hash: dict[str, list[str]] = {}
        for old_path in missing:
            row = self.fingerprints.get(old_path) or {}
            content_hash = row.get("content_hash")
            if content_hash:
                missing_by_hash.setdefault(str(content_hash), []).append(old_path)
        claimed: set[str] = set()
        moves: dict[str, str] = {}
        for new_path in new_paths:
            content_hash = hashes.get(new_path)
            if not content_hash:
                continue
            for old_path in missing_by_hash.get(content_hash, []):
                if old_path in claimed:
                    continue
                moves[new_path] = old_path
                claimed.add(old_path)
                break
        return moves

    def _handle_move(self, entry, content_hash: str, old_path: str, trigger: str,
                     report: IngestReport, *, raw: bytes | None = None,
                     batch_id: str | None = None) -> None:
        """移动候选：稳定两轮后发 1 条 UPDATED（取 T0 旧版本产物，不重提取）。"""
        relative = entry.relative_path
        pending = self._pending.get(relative)
        stable = (
            pending is not None
            and pending.get("hash") == content_hash
            and pending.get("mtime") == float(entry.mtime)
            and pending.get("kind") == "move"
            and pending.get("old_path") == old_path
        )
        if not stable:
            self._pending[relative] = {
                "hash": content_hash,
                "mtime": float(entry.mtime),
                "kind": "move",
                "old_path": old_path,
            }
            report.skipped_reasons[SKIP_STABLE_WINDOW] += 1
            report.record_detail(relative, "skipped", SKIP_STABLE_WINDOW)
            return

        old_payload = self._latest_payload(old_path, content_hash)
        text = old_payload.get("text") if isinstance(old_payload, Mapping) else None
        if text is None:
            # T0 无旧产物（异常路径）——退回提取新位置文件，保持事件完整。
            self._attempt(entry, content_hash, trigger, report, kind="update",
                          raw=raw, batch_id=batch_id)
            self.fingerprints.pop(old_path, None)
            return
        content_time = old_payload.get("content_time")
        if not content_time:
            content_time = _content_time({}, relative, entry.mtime)
        # 来源路径随移动更新；text/content_time/tags 沿用 T0 旧版本产物。
        metadata: dict = {}
        old_metadata = old_payload.get("metadata")
        if isinstance(old_metadata, Mapping):
            metadata = {str(key): value for key, value in old_metadata.items()}
        metadata["source_path"] = relative
        metadata["filename"] = PurePosixPath(relative).name
        payload = {
            "path": relative,
            "content_hash": content_hash,
            "text": str(text),
            "content_time": str(content_time),
            "trigger": str(trigger),
            "mtime": float(entry.mtime),
            "size": int(entry.size),
            "tags": list(old_payload.get("tags") or []),
            "metadata": _jsonable(metadata),
            "moved_from": old_path,
        }
        if batch_id:
            payload["batch_id"] = str(batch_id)
        event = self._emit(EVENT_UPDATED, payload)
        self.fingerprints.pop(old_path, None)
        report.updated += 1
        report.record_detail(relative, "updated", "moved",
                             moved_from=old_path, event_id=event.event_id)
        self._record_success(entry, content_hash, event, report, extracted=False)

    def _latest_payload(self, old_path: str, content_hash: str):
        """T0 中该旧路径 + 同哈希的最近一条 INGESTED/UPDATED payload。"""
        found = None
        try:
            for event in iter_events(self.data_root):
                if event.type not in (EVENT_INGESTED, EVENT_UPDATED):
                    continue
                payload = event.payload if isinstance(event.payload, Mapping) else {}
                if self._relative_of(payload.get("path")) != old_path:
                    continue
                if payload.get("content_hash") != content_hash:
                    continue
                found = payload
        except Exception:
            return None
        return found

    # ------------------------------------------------------------ 删除

    def _emit_deletions(self, current: Mapping, move_map: Mapping, trigger: str,
                        report: IngestReport,
                        batch_id: str | None = None) -> None:
        moved_from = set(move_map.values())
        for old_path in sorted(set(self.fingerprints) - set(current)):
            if old_path in moved_from:
                continue  # 移动候选：旧路径本轮不发 DELETED
            row = self.fingerprints.pop(old_path)
            payload = {
                "path": old_path,
                "content_hash": row.get("content_hash"),
                "last_ingest_event_id": row.get("last_ingest_event_id"),
                "trigger": str(trigger),
            }
            if batch_id:
                payload["batch_id"] = str(batch_id)
            event = self._emit(EVENT_DELETED, payload)
            report.deleted += 1
            report.record_detail(old_path, "deleted", "missing",
                                 event_id=event.event_id)
            self._dirty = True

    # ------------------------------------------------------------ 指纹重建

    def rebuild_fingerprints(self):
        """由「目录 + T0 重放」重建指纹表（派生数据），返回 path -> 行映射。

        T0 是权威：按事件顺序重放 INGESTED/UPDATED/DELETED；DELETED 移除行。
        **只有** UPDATED 且 payload 携带 `moved_from`（不等于新路径、且与待
        迁移行哈希一致）时才迁移旧行——`moved_from` 事件本身即权威，重放
        顺序决定迁移；同哈希绝不删其它行，重复内容文件（a.md/b.md 内容相同）
        不会被「当移动」吞掉。INGESTED 永不因同哈希删除任何已有行。

        目录侧只用于最终行过滤（事件路径仍存在才保留）并提供 mtime，以及
        完整性校验；**不参与**是否迁移的判定——移动落账后旧路径即使被重新
        创建（尚未摄取），重建仍按事件迁移，与线上指纹一致。扫描不完整/
        不可读（root 缺失、scandir/stat 失败）时**拒绝重建**：返回 None，
        并保持旧指纹表（内存 + 磁盘）原样，绝不落空表。
        """
        if self.ingest_root is None:
            return None
        root = self.ingest_root
        if not root.is_dir():
            return None
        try:
            entries = reader.scan(root, whitelist=self.whitelist,
                                  blacklist=self.blacklist)
        except OSError:
            return None
        if not root.is_dir():
            return None
        existing: dict[str, reader.ScannedFile] = {
            entry.relative_path: entry for entry in entries
        }

        table: dict[str, dict] = {}
        for event in iter_events(self.data_root):
            payload = event.payload if isinstance(event.payload, Mapping) else {}
            relative = self._relative_of(payload.get("path"))
            if not relative:
                continue
            if event.type in (EVENT_INGESTED, EVENT_UPDATED):
                content_hash = payload.get("content_hash")
                if event.type == EVENT_UPDATED:
                    moved_from = self._relative_of(payload.get("moved_from"))
                    # moved_from 事件即权威：旧路径是否仍在目录中不参与迁移
                    # 判定（目录现状只用于最终行过滤/完整性）。防呆仅保留
                    # 「不自指」与「同哈希」，避免误删同路径的无关行。
                    if moved_from and moved_from != relative:
                        old_row = table.get(moved_from)
                        if (old_row is not None and content_hash
                                and old_row.get("content_hash") == content_hash):
                            del table[moved_from]  # 仅显式移动事件迁移旧行
                table[relative] = {
                    "path": relative,
                    "content_hash": content_hash,
                    "mtime": float(payload.get("mtime") or 0.0),
                    "last_ingest_event_id": event.event_id,
                }
            elif event.type == EVENT_DELETED:
                table.pop(relative, None)

        rebuilt: dict[str, dict] = {}
        for relative, row in table.items():
            entry = existing.get(relative)
            if entry is None:
                continue  # 目录侧已不存在：不属于当前指纹面
            rebuilt[relative] = {
                "path": relative,
                "content_hash": row.get("content_hash"),
                "mtime": float(entry.mtime),
                "last_ingest_event_id": row.get("last_ingest_event_id"),
            }
        self.fingerprints = rebuilt
        self._pending.clear()
        self._failed.clear()
        self._dirty = False
        self._save_fingerprints()
        return dict(rebuilt)


__all__ = [
    "AUDIO_EXTENSIONS",
    "AsrExtractor",
    "DEFAULT_EXTENSIONS",
    "EVENT_DELETED",
    "EVENT_INGESTED",
    "EVENT_INGEST_FAILED",
    "EVENT_UPDATED",
    "IngestReport",
    "Ingestor",
    "NormalizedDoc",
    "SKIP_ASR_ABSENT",
    "content_time_date",
    "extract_text_document",
]
