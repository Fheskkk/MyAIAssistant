"""日记原文层服务单元测试（合成 tmp_path，零网络/零真实 data/）。"""

from __future__ import annotations

import hashlib

import pytest

from src.diary.service import DiaryError, DiaryService, date_from_filename
from src.storage import governance as durable


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_save_read_roundtrip(tmp_path):
    svc = DiaryService(tmp_path)
    result = svc.save("2026-12-03", "# 今天\n\n写了日记。")
    assert result["version"] == _sha("# 今天\n\n写了日记。")
    assert result["exists"] is True
    loaded = svc.read("2026-12-03")
    assert loaded["markdown"] == "# 今天\n\n写了日记。"
    assert loaded["version"] == result["version"]
    assert loaded["ai_status"] == "unread"


def test_read_absent(tmp_path):
    svc = DiaryService(tmp_path)
    loaded = svc.read("2026-01-01")
    assert loaded["exists"] is False
    assert loaded["markdown"] == ""
    assert loaded["ai_status"] == "absent"


def test_invalid_date(tmp_path):
    svc = DiaryService(tmp_path)
    for bad in ("2026-13-01", "20261203", "../etc", "2026-12-3", ""):
        with pytest.raises(DiaryError):
            svc.read(bad)


def test_calendar_range_and_order(tmp_path):
    svc = DiaryService(tmp_path)
    svc.save("2026-12-03", "c")
    svc.save("2026-12-01", "a")
    svc.save("2026-12-02", "b")
    svc.save("2027-01-01", "out")
    cal = svc.calendar("2026-12-01", "2026-12-31")
    assert [e["date"] for e in cal["entries"]] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert cal["count"] == 3


def test_import_requires_daily_filename(tmp_path):
    svc = DiaryService(tmp_path)
    assert svc.import_entry("2026-12-03.md", "x")["date"] == "2026-12-03"
    assert svc.import_entry("2026-12-04.txt", "x")["date"] == "2026-12-04"
    assert svc.import_entry("2026-12-03.md", "x", day="2026-12-03")["date"] == "2026-12-03"

    # frontmatter、显式 date 参数或正文都不能挽救不合规的文件名。
    for filename in ("note.md", "2026-09.md", "2026-13-01.md", "20261203.md",
                     "2026-12-03.csv"):
        with pytest.raises(DiaryError, match="YYYY-MM-DD"):
            svc.import_entry(
                filename, "---\ndate: 2026-12-05\n---\nx", day="2026-12-05")

    with pytest.raises(DiaryError, match="一致"):
        svc.import_entry("2026-12-03.md", "x", day="2026-12-05")


def test_ai_status_from_ledger(tmp_path):
    svc = DiaryService(tmp_path)
    text = "内容"
    svc.save("2026-12-03", text)
    version = _sha(text)
    assert svc.ai_status("2026-12-03", version) == "unread"
    ledger = {"schema_version": 1, "sources": {"2026-12-03.md": {
        "soul": {"committed_source_version": version, "status": "committed"}}}}
    durable.write_state(tmp_path, "diary_versions", ledger)
    assert svc.ai_status("2026-12-03", version) == "read"
    assert svc.ai_status("2026-12-03", _sha("改了")) == "pending_reread"


def test_ai_status_shows_failed_for_a_parked_transition(tmp_path):
    # 连续失败 3 次后的「搁置」在日记的已读状态上与普通失败展示为同一个值。
    svc = DiaryService(tmp_path)
    text = "内容"
    svc.save("2026-12-03", text)
    version = _sha(text)
    ledger = {"schema_version": 1, "sources": {"2026-12-03.md": {
        "soul": {"committed_source_version": None, "status": "parked",
                 "parked_source_version": version}}}}
    durable.write_state(tmp_path, "diary_versions", ledger)
    assert svc.ai_status("2026-12-03", version) == "failed"
    # 日记改了（版本变化）：搁置状态不再匹配新版本，视为未读。
    assert svc.ai_status("2026-12-03", _sha("改了")) == "unread"


def test_ai_status_ignores_records_left_by_the_retired_memory_consumer(tmp_path):
    # 旧账本里 memory 消费者的提交记录原样保留，但「已读」只看灵魂演化这一个消费者。
    svc = DiaryService(tmp_path)
    svc.save("2026-12-03", "内容")
    version = _sha("内容")
    durable.write_state(tmp_path, "diary_versions", {"schema_version": 1, "sources": {
        "2026-12-03.md": {"memory": {"committed_source_version": version,
                                       "status": "committed"}}}})

    assert svc.ai_status("2026-12-03", version) == "unread"
    assert svc.read("2026-12-03")["ai_status"] == "unread"


def test_save_defers_index_and_failure_does_not_affect_original(tmp_path):
    calls = []

    def indexer(day, text, version):
        calls.append((day, version))
        raise RuntimeError("pg down")

    queued = []
    svc = DiaryService(
        tmp_path, indexer=indexer,
        index_queue=lambda day, version: queued.append((day, version)))
    result = svc.save("2026-12-03", "x")
    assert calls == []  # HTTP 保存路径绝不同步等待 Embedding/PG。
    assert result["index"]["status"] == "queued"
    assert queued == [("2026-12-03", _sha("x"))]

    # worker 自己调用索引器；失败只影响索引结果，原文仍可读取。
    assert svc.index_now("2026-12-03")["status"] == "failed"
    assert calls == [("2026-12-03", _sha("x"))]
    assert svc.read("2026-12-03")["markdown"] == "x"


def test_save_identical_content_skips_rewrite_and_queue(tmp_path):
    queued = []
    svc = DiaryService(
        tmp_path, index_queue=lambda day, version: queued.append((day, version)))
    first = svc.save("2026-12-03", "同一正文")
    assert first["changed"] is True
    assert len(queued) == 1
    path = tmp_path / "diary" / "2026-12-03.md"
    before = path.stat().st_mtime_ns
    second = svc.save("2026-12-03", "同一正文")
    assert second["changed"] is False
    assert second["version"] == first["version"]
    assert path.stat().st_mtime_ns == before
    assert second["index"]["status"] == "unchanged"
    assert len(queued) == 1


def test_list_all_reads_ledger_once(tmp_path, monkeypatch):
    svc = DiaryService(tmp_path)
    for day, text in (("2026-12-01", "a"), ("2026-12-02", "b"), ("2026-12-03", "c")):
        svc.save(day, text)
    ledger = {"schema_version": 1, "sources": {}}
    reads = []

    def fake_read_state(root, name):
        reads.append(name)
        return ledger

    monkeypatch.setattr(durable, "read_state", fake_read_state)
    items = svc.list_all()
    assert len(items) == 3
    assert reads == ["diary_versions"]


def test_date_helpers():
    assert date_from_filename("2026-12-03.md") == "2026-12-03"
    assert date_from_filename("2026-12.md") is None
    assert date_from_filename("notes.md") is None