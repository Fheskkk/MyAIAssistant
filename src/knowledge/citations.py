"""knowledge/citations.py ——本轮知识命中 → 结构化引用 DTO。

 我是：对话引用数据链的知识域落点——从本轮**实际**检索命中（Chunk）读取
metadata 生成显式引用（来源档 / 文件名 / 定位 / 事件版本），供回答关联与
Web 引用条展示。我不是：模型输出解析器（引用只由系统生成，模型正文里的
自称引用一律不进 DTO）、也不是检索入口（hits 来自知识检索器
`PgKnowledgeRetriever`，本模块只读不检索）。

 关键口径：
- 只有知识库命中生成引用：`source=ingest`（个人资料）与 `source=knowledge`
  （对话上传 / 图片）；其他来源（对话原文 `conversation`、日记等）**永不**
  生成知识引用条。
- 双来源同内容（对话上传 + 摄取目录）按规范化正文哈希合并为一条，`sources`
  保留全部来源标记；底层 collection 条目零改动（本模块只读）。
- 畸形命中（缺文件名与定位）不产空引用条、不阻断回答；降级原因走日志留痕。
- event_id / version_hash 只进 DTO，不进模型上下文（translate 侧只渲染
  来源档 + 文件名 + 定位）。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from loguru import logger

_CITED_SOURCES = ("ingest", "knowledge")
_SOURCE_LABELS = {
    "ingest": "知识库-个人资料",
    "knowledge": "知识库-对话上传",
}
# 规范化正文：剥标题前缀（`[节标题] `，≤60 字）后去全部空白（与展示去重同口径）
_TITLE_PREFIX_RE = re.compile(r"^\[[^\]]{1,60}\]\s*")
_FILENAME_KEYS = ("filename", "file_name", "file", "name")
_HASH_KEYS = ("version_hash", "content_hash", "hash", "version")
_EXCERPT_MAX_CHARS = 120


@dataclass(frozen=True)
class Citation:
    """引用 DTO（与助手正文分离；mapping/dataclass 双形态消费）。

    `source` = 主来源（ingest/knowledge）；`sources` = 合并后的全部来源标记；
    `source_type` = 展示档（知识库-个人资料 / 知识库-对话上传，合并用「 + 」）。
    """

    source: str
    source_type: str
    filename: str
    location: str
    event_id: str = ""
    version_hash: str = ""
    path: str = ""
    start: float | None = None
    end: float | None = None
    excerpt: str = ""
    dedup_key: str = ""
    sources: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict:
        """Web/事件面序列化形态（不含任何模型自报内容）。"""
        payload = {
            "source": self.source,
            "source_type": self.source_type,
            "sources": list(self.sources),
            "filename": self.filename,
            "location": self.location,
            "event_id": self.event_id,
            "version_hash": self.version_hash,
            "path": self.path,
        }
        if self.start is not None:
            payload["start"] = self.start
        if self.end is not None:
            payload["end"] = self.end
        if self.excerpt:
            payload["excerpt"] = self.excerpt
        return payload

    to_dict = as_dict


def _field(obj, name, default=None):
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _meta(chunk) -> Mapping:
    value = _field(chunk, "metadata", None)
    if value is None:
        value = _field(chunk, "meta", None)
    return value if isinstance(value, Mapping) else {}


def _text(chunk) -> str:
    for name in ("content", "text", "document", "body"):
        value = _field(chunk, name, None)
        if isinstance(value, str):
            return value
    return ""


def _first(meta: Mapping, keys) -> str:
    for key in keys:
        value = meta.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _strip_title_prefix(text: str) -> str:
    return _TITLE_PREFIX_RE.sub("", str(text))


def _normalized_body(text: str) -> str:
    return "".join(_strip_title_prefix(text).split())


def _dedup_key(text: str, fallback: int) -> str:
    body = _normalized_body(text)
    if not body:
        return f"hit:{fallback}"
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _location(meta: Mapping) -> str:
    location = meta.get("location")
    if location is not None and str(location).strip():
        return str(location).strip()
    # 对话上传切片不带 location；按已冻结的段落口径回退 chunk_index
    index = meta.get("chunk_index")
    if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
        return f"第 {index + 1} 段"
    return ""


def _filename(meta: Mapping) -> str:
    name = _first(meta, _FILENAME_KEYS)
    if name:
        return name
    # 对话上传切片 metadata.filename 常为空，文件名在 title
    title = _first(meta, ("title",))
    if title:
        return title
    relative = str(meta.get("path") or "").strip()
    if relative:
        return PurePosixPath(relative).name
    return ""


def _excerpt(text: str) -> str:
    body = _strip_title_prefix(text).strip()
    return body[:_EXCERPT_MAX_CHARS]


def _sources_for(source: str, existing: tuple[str, ...]) -> tuple[str, ...]:
    merged = set(existing) | {source}
    return tuple(item for item in _CITED_SOURCES if item in merged)


def _source_type(sources: tuple[str, ...]) -> str:
    return " + ".join(_SOURCE_LABELS[item] for item in sources)


def _is_non_knowledge_echo(meta: Mapping) -> bool:
    """非知识引用源：待注入的小档全文/摘要片。

    `injected` 非空 = knowledge base 待注入小档全文/摘要（非检索切片），应静默
    跳过，不得落「引用降级」告警（真实畸形知识切片仍告警）。
    """
    return bool(str(meta.get("injected") or "").strip())


def _record(chunk, index: int) -> dict | None:
    """单个命中 → 引用原料；不可引用（非知识源 / 缺文件名与定位）返回 None。"""
    meta = _meta(chunk)
    source = str(meta.get("source") or "").strip().lower()
    if source not in _CITED_SOURCES:
        return None
    if _is_non_knowledge_echo(meta):
        return None
    filename = _filename(meta)
    location = _location(meta)
    if not filename or not location:
        logger.warning(
            "引用降级：命中文档缺少文件名/定位，跳过该条不产空引用（source={}，event_id={}）",
            source, str(meta.get("event_id") or ""),
        )
        return None
    text = _text(chunk)
    return {
        "source": source,
        "filename": filename,
        "location": location,
        "event_id": str(meta.get("event_id") or ""),
        "version_hash": _first(meta, _HASH_KEYS),
        "path": str(meta.get("path") or ""),
        "start": _number(meta.get("start")),
        "end": _number(meta.get("end")),
        "excerpt": _excerpt(text),
        "dedup_key": _dedup_key(text, index),
        "sources": (source,),
    }


def _merge(primary: dict, extra: dict) -> dict:
    """同规范化正文的第二个命中合并进主条目（保留全部来源标记）。"""
    sources = _sources_for(extra["source"], primary["sources"])
    merged = dict(primary)
    merged["sources"] = sources
    if extra["source"] == "ingest" and primary["source"] != "ingest":
        # 个人资料档优先作为展示主条目（同为一份正文）
        for key in ("source", "filename", "location", "event_id",
                    "version_hash", "path", "start", "end", "excerpt"):
            merged[key] = extra[key]
    return merged


def build_citations(hits) -> list[Citation]:
    """本轮命中 → 引用列表（同内容合并；零知识命中 → 空列表）。

    只读：不写 collection、不改 Hit、不调用嵌入。合并只影响引用展示，底层
    双来源条目各自保留。
    """
    grouped: dict[str, dict] = {}
    order: list[str] = []
    for index, chunk in enumerate(list(hits or [])):
        record = _record(chunk, index)
        if record is None:
            continue
        key = record["dedup_key"]
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = record
            order.append(key)
        else:
            grouped[key] = _merge(existing, record)
    citations: list[Citation] = []
    for key in order:
        record = grouped[key]
        sources = record["sources"]
        citations.append(
            Citation(
                source=record["source"],
                source_type=_source_type(sources),
                filename=record["filename"],
                location=record["location"],
                event_id=record["event_id"],
                version_hash=record["version_hash"],
                path=record["path"],
                start=record["start"],
                end=record["end"],
                excerpt=record["excerpt"],
                dedup_key=key,
                sources=sources,
            )
        )
    return citations


def attach_citations(answer, citations) -> dict:
    """把引用 DTO 作为独立字段挂到本轮回答（正文逐字不改、不拼接）。"""
    items = list(citations or [])
    if isinstance(answer, Mapping):
        payload = dict(answer)
        payload["citations"] = items
        return payload
    text = ""
    for name in ("text", "content", "answer", "reply"):
        value = _field(answer, name, None)
        if isinstance(value, str):
            text = value
            break
    else:
        text = "" if answer is None else str(answer)
    return {"text": text, "citations": items}


__all__ = ["Citation", "build_citations", "attach_citations"]
