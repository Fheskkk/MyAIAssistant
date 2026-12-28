"""知识四表写入管线（knowledge.writes）的表结构与事务语义回归。

用记录型假连接断言 SQL 形状与参数顺序：管线是四表唯一 DML 落点，任何语义
漂移（冲突目标、剪枝顺序、向量 metadata 键）都会在这里暴露，不依赖真实 PG。
"""

from __future__ import annotations

import pytest

from src.knowledge.writes import (
    ChunkRow,
    DocumentHeader,
    KnowledgeWrites,
    VectorRow,
)


class RecordingConn:
    """记录 (sql, params) 的假连接；fetchone 返回预置行。"""

    def __init__(self, rows: list | None = None) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self._rows = list(rows or [])

    def execute(self, sql: str, params=()):
        self.calls.append((" ".join(str(sql).split()), tuple(params)))
        return self

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None


def _writes() -> KnowledgeWrites:
    return KnowledgeWrites("postgresql://u:p@127.0.0.1:1/db", schema="public")


def test_schema_name_is_validated():
    with pytest.raises(ValueError):
        KnowledgeWrites("postgresql://u:p@127.0.0.1:1/db", schema="bad-name;")


def test_upload_document_uses_partial_unique_conflict_target():
    conn = RecordingConn(rows=[("kdoc_1",)])
    header = DocumentHeader(
        doc_id="kdoc_1", filename="a.md", size=3, sha256="abc",
        library_id="lib_a", content_type="text/markdown", ext="md",
        asset_id="ast_1",
    )
    assert _writes().insert_upload_document(conn, header) is True
    sql, params = conn.calls[0]
    assert "ON CONFLICT (library_id, sha256) WHERE library_id <> 'diary' DO NOTHING" in sql
    assert "RETURNING doc_id" in sql
    assert params == (
        "kdoc_1", "a.md", "text/markdown", "md", 3, "abc", "ast_1", "lib_a")


def test_upload_document_dedupe_returns_false():
    conn = RecordingConn(rows=[None])
    header = DocumentHeader(
        doc_id="kdoc_1", filename="a.md", size=1, sha256="x", library_id="lib_a")
    assert _writes().insert_upload_document(conn, header) is False


def test_failed_document_never_overwrites_ready_row():
    conn = RecordingConn()
    header = DocumentHeader(
        doc_id="kdoc_1", filename="a.pdf", size=9, sha256="x",
        library_id="lib_a", content_type="application/pdf", ext="pdf",
    )
    _writes().register_failed_document(conn, header, "解析失败")
    sql, params = conn.calls[0]
    assert "status = 'failed'" in sql
    assert "WHERE knowledge_documents.status <> 'ready'" in sql
    assert params[-2:] == ("解析失败", "lib_a")


def test_append_version_reads_max_then_inserts():
    conn = RecordingConn(rows=[(4,)])
    version = _writes().append_version(conn, "diary_2026-01-01", "正文", 2)
    assert version == 4
    assert "COALESCE(MAX(version), 0) + 1" in conn.calls[0][0]
    assert conn.calls[0][1] == ("diary_2026-01-01",)
    assert "INSERT INTO knowledge_document_versions" in conn.calls[1][0]
    assert conn.calls[1][1] == ("diary_2026-01-01", 4, "正文", 2)


def test_chunk_write_modes_differ_only_by_conflict_clause():
    plain = RecordingConn()
    _writes().write_chunks(
        plain, "doc", 2, [ChunkRow(seq=0, text="t", metadata={"k": 1})])
    upsert = RecordingConn()
    _writes().write_chunks(
        upsert, "doc", 2,
        [ChunkRow(seq=0, text="t", metadata={"k": 1}, chunk_id="c0")],
        upsert=True)

    assert "ON CONFLICT" not in plain.calls[0][0]
    assert "INSERT INTO knowledge_chunks(doc_id, version, seq, text, metadata)" \
        in plain.calls[0][0]
    assert "ON CONFLICT (doc_id, version, seq) DO UPDATE" in upsert.calls[0][0]
    assert "chunk_id" in upsert.calls[0][0]
    assert upsert.calls[0][1][5] == "c0"


def test_prune_deletes_vectors_before_chunks():
    conn = RecordingConn()
    _writes().prune_chunks(conn, "doc", 1, 3)
    assert "DELETE FROM knowledge_chunk_vectors" in conn.calls[0][0]
    assert "DELETE FROM knowledge_chunks" in conn.calls[1][0]
    assert conn.calls[0][1] == ("doc", 1, 3)


def test_delete_documents_is_noop_on_empty_and_vectors_first():
    quiet = RecordingConn()
    _writes().delete_documents(quiet, [])
    assert quiet.calls == []

    conn = RecordingConn()
    _writes().delete_documents(conn, ["a", "b"])
    assert "knowledge_chunk_vectors" in conn.calls[0][0]
    assert "knowledge_documents" in conn.calls[1][0]
    assert conn.calls[0][1] == (["a", "b"],)


def test_update_chunk_metadata_syncs_three_tables():
    conn = RecordingConn()
    _writes().update_chunk_metadata(
        conn, doc_id="doc", version=1, seq=2,
        metadata={"library_id": "notes"}, library_id="", filename="b.md",
    )
    assert len(conn.calls) == 3
    assert "UPDATE knowledge_chunks" in conn.calls[0][0]
    assert "UPDATE knowledge_documents SET library_id" in conn.calls[1][0]
    # 空库标识不再回落 default（无归属就是空串）；向量 metadata 仍带完整定位键
    assert conn.calls[1][1][0] == ""
    vector_meta = conn.calls[2][1][0]
    vector_meta = getattr(vector_meta, "obj", vector_meta)
    assert vector_meta["doc_id"] == "doc"
    assert vector_meta["version"] == 1
    assert vector_meta["seq"] == 2
    assert vector_meta["chunk_index"] == 2
    assert vector_meta["library_id"] == ""
    assert vector_meta["filename"] == "b.md"


def test_vectors_are_written_with_chunk_key_and_literal():
    conn = RecordingConn()
    _writes().write_vectors(conn, "vsp_1", "doc", 2, [
        VectorRow(seq=0, text="t", metadata={"m": 1}, embedding=[0.5, -1.0]),
    ])
    sql, params = conn.calls[0]
    assert "%s::vector" in sql
    assert params[0] == "vsp_1"
    assert params[1] == "doc"
    assert params[2] == 2
    assert params[3] == 0
    assert params[4] == "doc#2:0"
    assert params[7] == "[0.5, -1.0]"


def test_delete_vectors_all_versions_or_single_version():
    conn = RecordingConn()
    _writes().delete_vectors(conn, "doc")
    assert "version = %s" not in conn.calls[0][0]
    conn = RecordingConn()
    _writes().delete_vectors(conn, "doc", version=3)
    assert "version = %s" in conn.calls[0][0]
    assert conn.calls[0][1] == ("doc", 3)


def test_indexed_sha_shape_and_miss():
    conn = RecordingConn(rows=[("sha-1",)])
    assert _writes().indexed_sha(conn, "diary_x", "vsp_1", "profile") == "sha-1"
    sql, params = conn.calls[0]
    assert "metadata->>'chunk_profile'" in sql
    assert "v.vector_count = c.chunk_count" in sql
    assert params == ("profile", "vsp_1", "diary_x")

    assert _writes().indexed_sha(RecordingConn(rows=[None]), "d", "s", "p") is None
