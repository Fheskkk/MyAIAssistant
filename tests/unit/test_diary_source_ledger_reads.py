"""日记源盘点必须复用一次性读取的 diary_versions 账本。"""

from __future__ import annotations

from src.storage import diary_source


def _ledger() -> dict:
    return {
        "schema_version": 1,
        "sources": {},
        "transitions": {},
        "assets": {},
    }


def test_list_diary_sources_reads_ledger_once(monkeypatch, tmp_path):
    diary = tmp_path / "diary"
    diary.mkdir()
    for name in ("2026-01.md", "2026-02.md", "2026-03.md"):
        (diary / name).write_text(f"# {name}\n", encoding="utf-8")

    ledger = _ledger()
    calls: list[str] = []

    def _read_state(_root, name):
        calls.append(name)
        return ledger

    monkeypatch.setattr(diary_source.durable, "read_state", _read_state)

    report = diary_source.list_diary_sources(diary, root=tmp_path)

    assert len(report["sources"]) == 3
    assert calls == ["diary_versions"]


def test_needs_consumer_skips_committed_sources():
    committed = {
        "source_version": "a" * 64,
        "consumers": {"soul": {"committed_source_version": "a" * 64,
                               "pending_transition_id": None}},
    }
    pending = {
        "source_version": "a" * 64,
        "consumers": {"soul": {"committed_source_version": "b" * 64,
                               "pending_transition_id": "t1"}},
    }
    changed = {
        "source_version": "b" * 64,
        "consumers": {"soul": {"committed_source_version": "a" * 64,
                               "pending_transition_id": None}},
    }

    assert diary_source.needs_consumer(committed, "soul") is False
    assert diary_source.needs_consumer(pending, "soul") is True
    assert diary_source.needs_consumer(changed, "soul") is True


def test_park_diary_transition_clears_pending_and_blocks_same_version(tmp_path):
    import asyncio

    root = tmp_path / "data"
    root.mkdir()
    source = tmp_path / "diary"
    source.mkdir()
    (source / "2026-10.md").write_text("# 十月\n\n正文。\n", encoding="utf-8")

    transition = asyncio.run(
        diary_source.claim_diary_async(root, source, "2026-10.md", "soul"))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error="plan_rejected"))

    ledger = diary_source.durable.read_state(root, "diary_versions")
    consumer = ledger["sources"]["2026-10.md"]["soul"]
    assert consumer["pending_transition_id"] is None
    assert consumer["parked_source_version"] == transition["source_version"]
    assert consumer["status"] == "parked"
    assert ledger["transitions"][transition["transition_id"]]["error"] == "plan_rejected"

    listed = diary_source.list_diary_sources(source, root=root)
    assert diary_source.needs_consumer(listed["sources"][0], "soul") is False

    # 日记内容一变，搁置自动解除（版本不再与 parked_source_version 相同）。
    (source / "2026-10.md").write_text("# 十月\n\n正文改了。\n", encoding="utf-8")
    listed = diary_source.list_diary_sources(source, root=root)
    assert diary_source.needs_consumer(listed["sources"][0], "soul") is True


def test_list_diary_assets_reads_ledger_once(monkeypatch, tmp_path):
    version = "a" * 64
    relative = f"diary_versions/{'b' * 64}/{version}.bin"
    ledger = _ledger()
    ledger["assets"][relative] = {
        "asset_id": "asset_1",
        "kind": "diary_snapshot",
        "source_path": "2026-01.md",
        "source_version": version,
        "sha256": version,
        "byte_length": 3,
        "state": "available",
        "references": [],
    }
    calls: list[str] = []

    def _read_state(_root, name):
        calls.append(name)
        return ledger

    monkeypatch.setattr(diary_source.durable, "read_state", _read_state)

    report = diary_source.list_diary_assets(tmp_path)

    assert len(report["items"]) == 1
    assert calls == ["diary_versions"]
