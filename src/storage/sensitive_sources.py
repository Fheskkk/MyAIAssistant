"""storage/sensitive_sources.py —— 敏感来源治理控制面。

用户指定要停止使用的来源（对话消息事件、日记与知识文件路径、知识文档），本模块回答三件事：
这些来源在系统里留下了哪些副本（定位）、哪些副本不可改写（只读 T0）、哪些需要人工复核
（灵魂段落）。它是**控制面**：登记请求与删除代际屏障、逐资产列出状态；**不执行任何破坏性
动作**——不删库、不改写灵魂。硬删除入口恒为
``hard_delete_available=False``：受控物理擦除需要独立设计与全闭环验证后才能启用，不以免禁用
按钮冒充已交付。

范围（scope）：``source_event_ids``、``source_paths``（日记 ``YYYY-MM-DD.md`` 或知识文件路径）、
可选 ``doc_ids`` 与 ``source_versions``（64 位十六进制，只收窄按版本寻址的资产：日记快照与
灵魂里的日记引用）。至少要有事件、路径、文档三类之一，其他键一律忽略。日记路径与
``diary_YYYY-MM-DD`` 文档 id 互相映射，选哪一种都会定位到同一组日记资产。

资产条目只含标识与计数，**不含任何正文**：``kind``/``id``/``state`` 加 ``count``、``space_id`` 等。
状态：``located``（找到的派生副本）、``immutable``（append-only 事件里的原文副本，无法改写）、
``needs_review``（灵魂段落按来源标识定位，改写需人工复核）。任何一路定位失败都不当作「没有」：
记入 ``uncertain``（只写异常类名，不写异常消息），整体状态是 ``needs_review``。整体状态
``no_match`` = 全部定位成功且没有任何命中；不存在 ``completed``：本模块什么都没有执行。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from loguru import logger

from src.common.source_paths import normalize_path
from src.storage import deletion_control
from src.storage.diary_source import list_diary_assets

_HARD_DELETE_UNAVAILABLE = "hard_delete_unavailable"

STATE_LOCATED = "located"
STATE_IMMUTABLE = "immutable"
STATE_NEEDS_REVIEW = "needs_review"
STATUS_NO_MATCH = "no_match"

_DIARY_PATH = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_DIARY_DOC = re.compile(r"^diary_(\d{4}-\d{2}-\d{2})$")
_VERSION = re.compile(r"^[0-9a-f]{64}$")
_MAX_SCOPE_ENTRIES = 1000
_MAX_TEXT_CHARS = 512
_MAX_REASON_CHARS = 500

_KIND_ORDER = (
    "event", "conversation_message", "conversation_chunk", "conversation_vector",
    "conversation_reject", "ingest_event", "knowledge_document",
    "knowledge_version", "knowledge_chunk", "knowledge_vector", "diary_snapshot",
    "soul_paragraph",
)
_KIND_RANK = {kind: index for index, kind in enumerate(_KIND_ORDER)}

# 受管理资产盘点里的数据库表：按 (名称, 状态) 列出；events 是 append-only，其余是派生副本。
_MANAGED_TABLES = (
    ("events", "immutable"),
    ("conversation_messages", "managed"),
    ("conversation_chunks", "managed"),
    ("conversation_chunk_vectors", "managed"),
    ("conversation_vector_rejects", "managed"),
    ("knowledge_documents", "managed"),
    ("knowledge_document_versions", "managed"),
    ("knowledge_chunks", "managed"),
    ("knowledge_chunk_vectors", "managed"),
)


def _mapping(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


# --------------------------------------------------------------------- 范围归一


def _clean_text(value: str) -> str:
    """标识文本：去首尾空白；空串返回空（调用方丢弃），控制字符或过长 = 非法范围。"""
    text = value.strip()
    if not text:
        return ""
    if len(text) > _MAX_TEXT_CHARS or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("invalid_scope")
    return text


def _clean_path(value: str) -> str:
    text = _clean_text(value)
    path = normalize_path(text) if text else ""
    if path and ".." in path.split("/"):
        raise ValueError("invalid_scope")
    return path


def _clean_version(value: str) -> str:
    text = _clean_text(value)
    if text and not _VERSION.fullmatch(text):
        raise ValueError("invalid_source_version")
    return text


def _entries(value, clean: Callable[[str], str]) -> list[str]:
    """范围键 → 去重排序的字符串列表；None = 缺省，单个字符串按一项处理，其他类型非法。"""
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple, set, frozenset)):
        raise ValueError("invalid_scope")
    out: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("invalid_scope")
        cleaned = clean(item)
        if cleaned:
            out.add(cleaned)
    if len(out) > _MAX_SCOPE_ENTRIES:
        raise ValueError("invalid_scope")
    return sorted(out)


def normalize_scope(scope) -> dict:
    """范围归一：四个键都给出（排序去重）；非法形态抛 ValueError 短码。

    ``invalid_scope``（形态非法、含 ``..`` 路径、过长/带控制字符的标识、条目过多或三类
    来源全空）与 ``invalid_source_version``（版本不是 64 位十六进制）。
    """
    if not isinstance(scope, Mapping):
        raise ValueError("invalid_scope")
    normalized = {
        "source_event_ids": _entries(scope.get("source_event_ids"), _clean_text),
        "source_paths": _entries(scope.get("source_paths"), _clean_path),
        "doc_ids": _entries(scope.get("doc_ids"), _clean_text),
        "source_versions": _entries(scope.get("source_versions"), _clean_version),
    }
    if not (normalized["source_event_ids"] or normalized["source_paths"]
            or normalized["doc_ids"]):
        raise ValueError("invalid_scope")
    return normalized


def _diary_doc_id(path: str) -> str | None:
    match = _DIARY_PATH.fullmatch(path)
    return f"diary_{match.group(1)}" if match else None


def _diary_path(doc_id: str) -> str | None:
    match = _DIARY_DOC.fullmatch(doc_id)
    return f"{match.group(1)}.md" if match else None


def _lookup_keys(scope: Mapping) -> tuple[list[str], list[str]]:
    """定位用的路径集与文档 id 集：日记路径与 diary_ 文档 id 互相补全。"""
    paths = set(scope["source_paths"])
    doc_ids = set(scope["doc_ids"])
    for path in scope["source_paths"]:
        derived = _diary_doc_id(path)
        if derived:
            doc_ids.add(derived)
    for doc_id in scope["doc_ids"]:
        derived = _diary_path(doc_id)
        if derived:
            paths.add(derived)
    return sorted(paths), sorted(doc_ids)


def _found(assets=None, uncertain=None, *, source_event_ids=(), source_paths=(),
           doc_ids=()) -> dict:
    return {
        "assets": list(assets or []),
        "uncertain": list(uncertain or []),
        "matched": {
            "source_event_ids": set(source_event_ids),
            "source_paths": set(source_paths),
            "doc_ids": set(doc_ids),
        },
    }


def _request_id(value) -> str:
    text = str(value or "").strip()
    if (not text or len(text) > 200
            or any(ord(char) < 32 or ord(char) == 127 for char in text)):
        raise ValueError("invalid_request_id")
    return text


# --------------------------------------------------------------------- 服务


class SensitiveGovernance:
    """敏感来源治理控制面。

    ``locator``：PostgreSQL 只读定位器（``conversation``/``event_copies``/``documents``，见
    ``pg_source_locator.PgSourceLocator``），测试可注入替身；缺席时对应的定位记为不确定。
    ``soul_paragraphs``：返回灵魂段落的可调用对象，逐项给出 ``file``、``target``
    （``start``/``end``/``text_hash``）、``lineage``、``added_refs``、``inherited_refs``，
    不含段落正文；由装配根注入，本模块不依赖灵魂包。

    全部方法同步且阻塞（PG、文件、flock），异步调用方用 ``asyncio.to_thread`` 包裹。
    """

    def __init__(self, root, *, locator=None, soul_paragraphs=None) -> None:
        self._root = Path(root)
        self._locator = locator
        self._soul = soul_paragraphs

    # ------------------------------------------------------------- 定位

    def _diary_assets(self, paths: list[str], versions: set[str]) -> dict:
        assets: list[dict] = []
        matched: set[str] = set()
        for path in paths:
            for item in list_diary_assets(self._root, source_path=path)["items"]:
                version = item.get("source_version")
                if versions and version not in versions:
                    continue
                assets.append({
                    "kind": "diary_snapshot", "id": item.get("asset_id") or item.get("relative_path"),
                    "source_path": path, "source_version": version, "state": STATE_LOCATED,
                    "snapshot_state": item.get("state"), "byte_length": item.get("byte_length"),
                })
                matched.add(path)
        return _found(assets, source_paths=matched)

    @staticmethod
    def _paragraph_identity(paragraph: Mapping) -> tuple[str, int, int] | None:
        target = _mapping(paragraph.get("target"))
        start, end = target.get("start"), target.get("end")
        text_hash, file = target.get("text_hash"), paragraph.get("file")
        if (not isinstance(file, str) or not isinstance(text_hash, str)
                or type(start) is not int or type(end) is not int):
            return None
        return f"{file}:{start}:{end}:{text_hash}", start, end

    def _soul_assets(self, event_ids: list[str], paths: list[str], versions: set[str]) -> dict:
        """灵魂段落按来源标识定位：事件引用按 event_id，日记引用按路径（可按版本收窄）。"""
        wanted_events, wanted_paths = set(event_ids), set(paths)
        assets: list[dict] = []
        uncertain: list[dict] = []
        matched_events: set[str] = set()
        matched_paths: set[str] = set()
        for paragraph in self._soul():
            paragraph = _mapping(paragraph)
            identity = self._paragraph_identity(paragraph)
            if identity is None:
                uncertain.append({"kind": "soul_paragraph", "reason": "malformed_paragraph"})
                continue
            paragraph_id, start, end = identity
            if start == end:
                continue  # 空段落没有内容，不可能引用来源
            refs = list(paragraph.get("added_refs") or [])
            for group in paragraph.get("inherited_refs") or []:
                refs.extend(_mapping(group).get("source_refs") or [])
            hits = 0
            for ref in refs:
                ref = _mapping(ref)
                if ref.get("kind") == "event" and ref.get("event_id") in wanted_events:
                    matched_events.add(ref["event_id"])
                    hits += 1
                elif (ref.get("kind") == "diary" and ref.get("source_path") in wanted_paths
                      and (not versions or ref.get("source_version") in versions)):
                    matched_paths.add(ref["source_path"])
                    hits += 1
            lineage = paragraph.get("lineage")
            if hits:
                assets.append({"kind": "soul_paragraph", "id": paragraph_id,
                               "file": paragraph.get("file"), "lineage": lineage,
                               "state": STATE_NEEDS_REVIEW, "matched_refs": hits})
            elif lineage != "known":
                # 血缘不足（unknown/mixed/user）= 无法证明与选定来源无关，交人工复核
                uncertain.append({"kind": "soul_paragraph", "id": paragraph_id,
                                  "file": paragraph.get("file"), "lineage": lineage,
                                  "reason": "lineage_unproven"})
        return _found(assets, uncertain, source_event_ids=matched_events,
                      source_paths=matched_paths)

    # ------------------------------------------------------------- 计划（只读）

    def plan(self, scope: Mapping) -> dict:
        """定位范围内的全部副本（只读，不产生任何写）。

        返回 ``scope``（归一后）、``assets``、``uncertain``、``unmatched``（定位全部成功时，
        没有任何命中的范围项）、整体 ``status`` 与恒为 False 的 ``hard_delete_available``。
        """
        normalized = normalize_scope(scope)
        event_ids = normalized["source_event_ids"]
        versions = set(normalized["source_versions"])
        paths, doc_ids = _lookup_keys(normalized)
        assets: list[dict] = []
        uncertain: list[dict] = []
        matched = {"source_event_ids": set(), "source_paths": set(), "doc_ids": set()}
        failed = False

        def collect(label: str, lookup: Callable[[], dict]) -> None:
            nonlocal failed
            try:
                found = lookup()
            except Exception as exc:  # noqa: BLE001 — 任何定位失败都是「不确定」，不是「没有」
                logger.warning("敏感治理定位失败（范围不确定）：{} {}", label, type(exc).__name__)
                uncertain.append({"kind": label, "reason": type(exc).__name__})
                failed = True
                return
            assets.extend(found["assets"])
            uncertain.extend(found.get("uncertain") or [])
            for key, values in found["matched"].items():
                matched[key].update(values)

        def need_locator(label: str, method: str, *args) -> None:
            nonlocal failed
            if self._locator is None:
                uncertain.append({"kind": label, "reason": "locator_unavailable"})
                failed = True
                return
            collect(label, lambda: getattr(self._locator, method)(*args))

        if event_ids:
            need_locator("conversation", "conversation", event_ids)
        if event_ids or paths:
            need_locator("event_copies", "event_copies", event_ids, paths)
        if paths or doc_ids:
            need_locator("knowledge", "documents", paths, doc_ids)
        if paths:
            collect("diary_versions", lambda: self._diary_assets(paths, versions))
        if event_ids or paths:
            if self._soul is None:
                uncertain.append({"kind": "soul", "reason": "soul_unavailable"})
                failed = True
            else:
                collect("soul", lambda: self._soul_assets(event_ids, paths, versions))

        assets.sort(key=lambda a: (_KIND_RANK.get(a["kind"], len(_KIND_ORDER)), str(a["id"]),
                                   str(a.get("space_id") or "")))
        unmatched: list[dict] = []
        if not failed:
            for event_id in event_ids:
                if event_id not in matched["source_event_ids"]:
                    unmatched.append({"kind": "source_event_id", "id": event_id})
            for path in normalized["source_paths"]:
                derived = _diary_doc_id(path)
                if path not in matched["source_paths"] and (
                        derived is None or derived not in matched["doc_ids"]):
                    unmatched.append({"kind": "source_path", "id": path})
            for doc_id in normalized["doc_ids"]:
                derived = _diary_path(doc_id)
                if doc_id not in matched["doc_ids"] and (
                        derived is None or derived not in matched["source_paths"]):
                    unmatched.append({"kind": "doc_id", "id": doc_id})
        if uncertain or any(a["state"] == STATE_NEEDS_REVIEW for a in assets):
            status = STATE_NEEDS_REVIEW
        else:
            status = STATE_LOCATED if assets else STATUS_NO_MATCH
        return {
            "scope": normalized,
            "assets": assets,
            "uncertain": uncertain,
            "unmatched": unmatched,
            "status": status,
            "hard_delete_available": False,
            "hard_delete_reason": _HARD_DELETE_UNAVAILABLE,
        }

    def preview(self, scope: Mapping) -> dict:
        plan = self.plan(scope)
        counts: dict[str, int] = {}
        for asset in plan["assets"]:
            counts[asset["kind"]] = counts.get(asset["kind"], 0) + int(asset.get("count") or 1)
        return {**plan, "counts": counts}

    # ------------------------------------------------------------- 请求账本

    def _evaluate(self, request_id: str, plan: Mapping) -> dict:
        """把计划结果写进请求账本；``destructive_actions`` 恒为 0（本模块不执行任何破坏动作）。

        只写未撤销的请求：定位期间并发的撤销不会被这次迟到的评估覆盖回未撤销（``request_revoked``）。
        """
        return deletion_control.update_request(
            self._root, request_id, live_only=True, status=plan["status"],
            assets=list(plan["assets"]), uncertain=plan["uncertain"],
            unmatched=plan["unmatched"], destructive_actions=0, evaluated_ts=time.time())

    def submit(self, payload: Mapping) -> dict:
        """登记请求：先落屏障代际与范围，再把定位结果写回账本。不执行任何破坏性动作。

        同一 ``request_id`` 重放：范围相同 = 返回既有结果（幂等，不再递增代际）；范围不同 =
        ``request_id_reused``；已撤销 = ``request_revoked``。
        """
        payload = dict(payload or {})
        if not payload.get("confirm"):
            raise ValueError("confirm_required")
        request_id = _request_id(payload.get("request_id"))
        mode = str(payload.get("mode") or "retire")
        if mode != "retire":
            # 物理擦除/硬删除未启用：如实拒绝，不伪造完成
            raise ValueError(_HARD_DELETE_UNAVAILABLE)
        plan = self.plan(_mapping(payload.get("scope")))
        record = deletion_control.record_barrier(self._root, {
            "request_id": request_id, "actor": "user", "trigger": "admin", "mode": mode,
            "reason": str(payload.get("reason") or "")[:_MAX_REASON_CHARS],
            "scope": plan["scope"], "created_ts": time.time(), "assets": plan["assets"],
        })
        if record.get("scope") != plan["scope"]:
            raise ValueError("request_id_reused")
        if record.get("status") == "revoked":
            raise ValueError("request_revoked")
        if record.get("status") != "barrier_active":
            return record  # 已评估过的请求重放：原样返回，结果不变
        record = self._evaluate(request_id, plan)
        logger.info("敏感治理请求已登记：request_id={} status={} assets={} uncertain={}",
                    request_id, record["status"], len(plan["assets"]), len(plan["uncertain"]))
        return record

    def status(self, request_id: str) -> dict | None:
        return deletion_control.read_request(self._root, request_id)

    def retry(self, request_id: str) -> dict:
        """按账本里记录的范围重新定位，刷新资产与状态。"""
        record = deletion_control.read_request(self._root, request_id)
        if record is None:
            raise KeyError(request_id)
        if record.get("mode") != "retire":
            raise ValueError(_HARD_DELETE_UNAVAILABLE)
        if record.get("status") == "revoked":
            raise ValueError("request_revoked")
        return self._evaluate(request_id, self.plan(_mapping(record.get("scope"))))

    def undo(self, request_id: str) -> dict:
        """撤销请求：只解除屏障并标记 revoked。请求没有任何破坏性动作，撤销总是安全的。"""
        record = deletion_control.read_request(self._root, request_id)
        if record is None:
            raise KeyError(request_id)
        if record.get("status") == "revoked":
            return record
        return deletion_control.clear_barrier(self._root, request_id)


# --------------------------------------------------------------------- 受管理资产盘点


def managed_assets(root) -> list[dict]:
    """受管理资产盘点（只列位置与状态，不含正文，也不打开任何内容）。

    数据根下的文件与目录按存在与否标注；数据库表是静态清单（``events`` 是 append-only 的
    不可变副本，其余是派生副本）。物理处置未启用，``disposal`` 如实为 ``pending``。
    """
    root = Path(root)
    out: list[dict] = []

    def _add(kind, relative, state):
        out.append({"kind": kind, "relative_path": relative, "state": state,
                    "disposal": "pending", "idempotency": "request_id"})

    for relative in ("state/session_snapshot.json", "state/deletion_control.json",
                     "state/diary_versions.json"):
        _add("store", relative, "available" if (root / relative).exists() else "missing")
    for kind, relative in (("diary_snapshots", "diary_versions"), ("asset_store", "assets")):
        _add(kind, relative, "available" if (root / relative).is_dir() else "missing")
    spool = root / "spool"
    if spool.is_dir():
        for path in sorted(spool.glob("*.jsonl")):
            _add("spool", f"spool/{path.name}", "available")
    if (root / "logs").is_dir():
        _add("managed_logs", "logs", "available")
    temp = [p for p in root.glob("state/.*pending*")] + [p for p in root.glob("state/*.tmp")]
    for path in temp:
        _add("temp", f"state/{path.name}", "available")
    for table, state in _MANAGED_TABLES:
        out.append({"kind": "database_table", "table": table, "state": state,
                    "disposal": "pending", "idempotency": "request_id"})
    return out


__all__ = [
    "SensitiveGovernance", "managed_assets", "normalize_scope",
    "STATE_LOCATED", "STATE_IMMUTABLE", "STATE_NEEDS_REVIEW", "STATUS_NO_MATCH",
]
