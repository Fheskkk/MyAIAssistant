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


def test_auto_rearm_parked_retries_recoverable_errors_after_cooldown(tmp_path):
    import asyncio
    from datetime import datetime, timedelta, timezone

    root = tmp_path / "data"
    root.mkdir()
    source = tmp_path / "diary"
    source.mkdir()
    (source / "2026-10.md").write_text("# 十月\n\n正文。\n", encoding="utf-8")
    transition = asyncio.run(
        diary_source.claim_diary_async(root, source, "2026-10.md", "soul"))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error="review_failed"))
    parked_at = datetime.now(timezone.utc)
    # 冷却期内不自动重试
    assert diary_source.auto_rearm_parked(
        root, error_codes={"review_failed"}, cooldown_seconds=3600,
        now=parked_at + timedelta(minutes=5)) == []
    # 冷却结束后自动解除搁置，恢复为可领取
    assert diary_source.auto_rearm_parked(
        root, error_codes={"review_failed"}, cooldown_seconds=3600,
        now=parked_at + timedelta(hours=2)) == ["2026-10.md"]
    listed = diary_source.list_diary_sources(source, root=root)
    assert diary_source.needs_consumer(listed["sources"][0], "soul") is True
    consumer = diary_source.durable.read_state(
        root, "diary_versions")["sources"]["2026-10.md"]["soul"]
    assert "parked_source_version" not in consumer and consumer["status"] == "pending"


def test_auto_rearm_parked_never_retries_deterministic_content_failures(tmp_path):
    import asyncio
    from datetime import datetime, timedelta, timezone

    root = tmp_path / "data"
    root.mkdir()
    source = tmp_path / "diary"
    source.mkdir()
    (source / "2026-10.md").write_text("# 十月\n\n正文。\n", encoding="utf-8")
    transition = asyncio.run(
        diary_source.claim_diary_async(root, source, "2026-10.md", "soul"))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error="plan_rejected"))

    assert diary_source.auto_rearm_parked(
        root, error_codes={"review_failed", "unknown_lineage"},
        cooldown_seconds=0, now=datetime.now(timezone.utc) + timedelta(days=30)) == []
    listed = diary_source.list_diary_sources(source, root=root)
    assert diary_source.needs_consumer(listed["sources"][0], "soul") is False


def test_auto_rearm_parked_recovers_legacy_parked_entries_without_timestamps(tmp_path):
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
    consumer.pop("parked_error", None)
    consumer.pop("parked_at", None)
    ledger["transitions"][transition["transition_id"]]["last_error"] = "review_failed"
    diary_source.durable.write_state(root, "diary_versions", ledger)

    assert diary_source.auto_rearm_parked(
        root, error_codes={"review_failed"}, cooldown_seconds=86400) == ["2026-10.md"]


def test_auto_rearm_parked_retries_stale_rules_revision_once(tmp_path):
    import asyncio
    from datetime import datetime, timedelta, timezone

    root = tmp_path / "data"
    root.mkdir()
    source = tmp_path / "diary"
    source.mkdir()
    (source / "2026-10.md").write_text("# 十月\n\n正文。\n", encoding="utf-8")
    transition = asyncio.run(
        diary_source.claim_diary_async(root, source, "2026-10.md", "soul"))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error="plan_rejected", rules_revision=1))
    # 确定性内容失败不在可自愈名单里：没有修订号升级时保持搁置
    assert diary_source.auto_rearm_parked(
        root, error_codes={"review_failed"}, cooldown_seconds=0,
        now=datetime.now(timezone.utc) + timedelta(days=30)) == []
    # 规则修订号升级：旧修订号的搁置解除一次（不等待冷却）
    assert diary_source.auto_rearm_parked(
        root, error_codes={"review_failed"}, cooldown_seconds=86400,
        now=datetime.now(timezone.utc), rules_revision=2) == ["2026-10.md"]
    consumer = diary_source.durable.read_state(
        root, "diary_versions")["sources"]["2026-10.md"]["soul"]
    assert "parked_source_version" not in consumer
    assert "parked_rules_revision" not in consumer

    # 按当前修订号重新搁置后，不再因修订号被解除
    transition = asyncio.run(
        diary_source.claim_diary_async(root, source, "2026-10.md", "soul"))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error="plan_rejected", rules_revision=2))
    assert diary_source.auto_rearm_parked(
        root, error_codes={"review_failed"}, cooldown_seconds=0,
        now=datetime.now(timezone.utc) + timedelta(days=3), rules_revision=2) == []


def test_auto_rearm_parked_retries_legacy_parked_entries_once_on_rules_revision(tmp_path):
    import asyncio
    from datetime import datetime

    root = tmp_path / "data"
    root.mkdir()
    source = tmp_path / "diary"
    source.mkdir()
    (source / "2026-10.md").write_text("# 十月\n\n正文。\n", encoding="utf-8")
    transition = asyncio.run(
        diary_source.claim_diary_async(root, source, "2026-10.md", "soul"))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error="plan_rejected"))
    # 旧账本没有修订号字段：按更早的规则处理，修订号升级后解除一次
    assert diary_source.auto_rearm_parked(
        root, error_codes=set(), cooldown_seconds=86400,
        now=datetime.now(), rules_revision=2) == ["2026-10.md"]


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
