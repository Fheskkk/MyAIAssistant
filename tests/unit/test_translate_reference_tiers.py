"""注入资料的分级信任标记（translate 冻结映射表）。

契约：
- 日记资料（知识库 diary 库）经检索器返回的形态（source 为 knowledge，原值留在
  ingest_source）渲染为【参考资料·上传资料】；
- 待交付任务结果 / 个人资料 / 上传资料 / 网页各有固定档位，未知来源落最低信任的
  网页档。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.diary.chunking import DIARY_CHUNK_PROFILE
from src.knowledge.retrieve_pg import _knowledge_metadata
from src.llm.translate import translate

UPLOAD = "【参考资料·上传资料】"
PROFILE = "【参考资料·个人资料】"
WEB = "【参考资料·网页】"
TASK = "【待交付任务结果】"

# src/diary/index.py 写入 knowledge_chunks.metadata 的形态
DIARY_INDEXED = {
    "chunk_index": 0, "filename": "diary_2026-12-12.md", "title": "2026-12-12",
    "source": "diary", "library_id": "diary", "date": "2026-12-12",
    "chunk_profile": DIARY_CHUNK_PROFILE,
}


def _render(metadata: dict, text: str = "正文") -> str:
    ctx = SimpleNamespace(
        system="灵魂",
        history=[],
        injected=[SimpleNamespace(content=text, metadata=metadata)],
        current=None,
    )
    return translate(ctx)[1]["content"]


def test_diary_chunk_from_the_knowledge_retriever_keeps_the_upload_tier():
    row = {"doc_id": "diary_2026-12-12", "library_id": "diary",
           "filename": "diary_2026-12-12.md", "seq": 0, "version": 1,
           "metadata": dict(DIARY_INDEXED)}
    metadata = _knowledge_metadata(row)
    assert metadata["source"] == "knowledge" and metadata["ingest_source"] == "diary"

    assert _render(metadata) == f"{UPLOAD}（diary_2026-12-12.md｜第 1 段）正文"


@pytest.mark.parametrize(("metadata", "mark"), [
    ({"source": "task_result"}, TASK),
    ({"source": "ingest", "filename": "a.md"}, PROFILE),
    ({"source": "knowledge", "scope": "permanent"}, UPLOAD),
    ({"scope": "session:abc"}, UPLOAD),
    ({"source": "web"}, WEB),
    ({}, WEB),
])
def test_each_source_renders_its_own_tier(metadata, mark):
    assert _render(metadata).startswith(mark)
