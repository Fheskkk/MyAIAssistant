"""知识引用只来自知识库命中：待注入摘要片与非知识来源不生成引用条。"""

from __future__ import annotations

from loguru import logger

from src.common.chunk import Chunk
from src.knowledge.citations import build_citations


def _chunk(text: str, **metadata) -> Chunk:
    return Chunk(content=text, metadata=metadata)


def test_ingest_and_upload_hits_are_cited_with_filename_and_location():
    citations = build_citations([
        _chunk("季度例会纪要正文", source="ingest", filename="纪要.md", chunk_index=0,
               path="notes/纪要.md", event_id="evt_1", version_hash="h1"),
        _chunk("上传文件正文", source="knowledge", filename="上传.txt", chunk_index=2),
    ])

    assert [(item.source, item.filename, item.location) for item in citations] == [
        ("ingest", "纪要.md", "第 1 段"),
        ("knowledge", "上传.txt", "第 3 段"),
    ]
    assert (citations[0].event_id, citations[0].version_hash) == ("evt_1", "h1")


def test_other_sources_never_produce_citations():
    hits = [
        _chunk("正文", source=source, filename="a.md", chunk_index=0)
        for source in ("conversation", "diary", "task_result", "web")
    ]

    assert build_citations(hits) == []


def test_pending_injected_text_is_skipped_silently_while_malformed_hits_still_warn():
    messages: list[str] = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        pending = [
            _chunk("小档全文", source="knowledge", scope="permanent", title="小档.md",
                   injected="fulltext"),
            _chunk("中档摘要", source="knowledge", scope="permanent", title="中档.md",
                   injected="summary"),
        ]
        assert build_citations(pending) == []
        assert messages == []

        # 真实知识切片缺文件名与定位：不产空引用条，并留下降级告警
        assert build_citations([_chunk("残缺的切片", source="knowledge")]) == []
        assert len(messages) == 1
        assert "引用降级" in messages[0]
    finally:
        logger.remove(sink)
