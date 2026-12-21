"""PG 知识集合面的纯逻辑单测（不连接数据库）。"""

from __future__ import annotations

import pytest

from src.knowledge.names import PERMANENT_COLLECTION, file_collection
from src.knowledge.pg_collections import (
    PgKnowledgeCollections,
    _doc_id_of,
    _matches,
    _seq_of,
)


def test_where_matcher_supports_equality_and_and_or():
    metadata = {"source": "ingest", "library_id": "alpha", "path": "notes/a.md"}

    assert _matches(metadata, {"source": "ingest"})
    assert _matches(metadata, {"$and": [
        {"source": "ingest"}, {"library_id": "alpha"},
    ]})
    assert _matches(metadata, {"$or": [
        {"library_id": "beta"}, {"path": "notes/a.md"},
    ]})
    assert not _matches(metadata, {"$and": [
        {"source": "ingest"}, {"library_id": "beta"},
    ]})
    assert _matches(metadata, None)


def test_where_matcher_rejects_unknown_operator():
    with pytest.raises(ValueError, match="不支持的 where 算子"):
        _matches({}, {"$in": ["a"]})


@pytest.mark.parametrize(
    ("kind", "target", "metadata", "chunk_id", "expected"),
    [
        ("permanent", None, {"kb_id": "kb_1"}, "kb_1#0", "kb_1"),
        ("permanent", None, {"file_id": "f1"}, "ingest:f1:v:0", "ing:f1"),
        ("file", "kb_2", {}, "kb_2#3", "kb_2"),
        ("permanent", None, {}, "ingest:f2:v:1", "ing:f2"),
        ("permanent", None, {}, "kb_3#0", "kb_3"),
    ],
)
def test_doc_identity_derivation(kind, target, metadata, chunk_id, expected):
    assert _doc_id_of(kind, target, metadata, chunk_id) == expected


def test_doc_identity_requires_provenance():
    with pytest.raises(ValueError, match="无法推导知识文档身份"):
        _doc_id_of("permanent", None, {}, "")


def test_seq_prefers_metadata_then_id_tail():
    assert _seq_of({"chunk_index": 7}, "ingest:f:v:0", 0) == 7
    assert _seq_of({}, "kb_1#3", 0) == 3
    assert _seq_of({}, "ingest:f:v:5", 0) == 5
    assert _seq_of({}, "no-number", 4) == 4


def test_knowledge_base_meta_and_delete_use_persistent_describe():
    from src.knowledge.base import KnowledgeBase

    calls = []

    class _Store:
        def describe(self, kb_id):
            return {
                "kb_id": kb_id,
                "title": "持久资料",
                "filename": "persist.txt",
                "scope": "permanent",
                "mode": "indexed",
                "collection": "knowledge_permanent",
                "scope_collection": "knowledge_permanent",
            }

        def delete_documents(self, name, where):
            calls.append(("delete_documents", name, where))

        def delete_collection(self, name):
            calls.append(("delete_collection", name))

    kb = KnowledgeBase(_Store())
    info = kb.meta("kb_persist")
    assert info["scope"] == "permanent"

    kb.delete("kb_persist")
    assert calls == [
        ("delete_documents", "knowledge_permanent", {"kb_id": "kb_persist"}),
    ]


def test_collection_kinds_and_predicates():
    assert PgKnowledgeCollections._kind(PERMANENT_COLLECTION) == ("permanent", None)
    assert PgKnowledgeCollections._kind(file_collection("kb_1")) == ("file", "kb_1")

    predicate, params = PgKnowledgeCollections._predicate("permanent", None)
    assert "scope = 'permanent'" in predicate and params == []

    predicate, params = PgKnowledgeCollections._predicate("file", "kb_1")
    assert "doc_id = %s" in predicate and params == ["kb_1"]

    with pytest.raises(ValueError, match="未知知识 collection"):
        PgKnowledgeCollections._kind("knowledge_unknown")
    # 会话临时 collection 已随单时间线下线：不再被识别
    with pytest.raises(ValueError, match="未知知识 collection"):
        PgKnowledgeCollections._kind("knowledge_session_s1")


def test_knowledge_base_rejects_session_scope_creation(monkeypatch):
    """单时间线不再创建会话临时资料作用域：add/ingest 明确拒绝 session: scope。"""
    from src.knowledge.base import KnowledgeBase
    from src.knowledge.config import KnowledgeConfig
    from src.storage import extension as extension_unit
    from src.storage.file_parser import parse

    class _Null:
        def add_documents(self, *args, **kwargs):
            pass

        def collection_names(self):
            return []

    # KnowledgeBase 构造会登记进程级 file_search 槽位：用例结束后复原
    monkeypatch.setattr(extension_unit, "_fs_backend", extension_unit._fs_backend)
    kb = KnowledgeBase(_Null(), config=KnowledgeConfig())
    doc = parse("临时资料".encode("utf-8"), "a.txt")
    with pytest.raises(ValueError, match="会话临时作用域已下线"):
        kb.add(doc, "session:s1")
    with pytest.raises(ValueError, match="会话临时作用域已下线"):
        kb.ingest(doc, scope="session:s1")
