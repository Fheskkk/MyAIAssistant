"""联合备份清单、校验与桌面-only 配置入选面。

不连接 PostgreSQL：只验证包格式、摘要、路径与密钥排除规则。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from src.storage.joint_backup import (
    BACKUP_FORMAT,
    FORMAT_VERSION,
    BackupIntegrityError,
    JointBackupError,
    _TABLES,
    _event_chain_breaks,
    restore_accounting_snapshot,
    snapshot_accounting_db,
    restore_backup,
    select_config_files,
    verify_backup,
    write_backup_manifest,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_joint_backup_table_order_respects_foreign_keys():
    order = list(_TABLES)
    assert order.index("vector_spaces") < order.index("knowledge_chunk_vectors")
    assert order.index("vector_spaces") < order.index("vector_space_jobs")
    assert order.index("events") < order.index("conversation_chunks")
    assert order.index("conversation_chunks") < order.index("conversation_chunk_vectors")
    assert order.index("vector_spaces") < order.index("conversation_chunk_vectors")
    assert order.index("conversation_chunks") < order.index("conversation_vector_rejects")
    assert order.index("vector_spaces") < order.index("conversation_vector_rejects")
    assert order.index("knowledge_documents") < order.index("knowledge_document_versions")
    assert order.index("knowledge_document_versions") < order.index("knowledge_chunks")
    assert order.index("knowledge_trash_items") < order.index("knowledge_trash_files")


def test_joint_backup_tables_cover_all_migrations():
    """每张当前迁移表都进入联合备份（schema_migrations 由恢复重建），清单不留旧表。"""
    declared = set()
    for path in sorted((REPO_ROOT / "migrations").glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        declared.update(re.findall(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
            text, flags=re.IGNORECASE,
        ))
    declared.discard("schema_migrations")
    assert declared == set(_TABLES)


def test_data_dirs_include_soul_and_diary_version_history(tmp_path):
    """soul_versions/、diary_versions/ 与其余数据目录同样的复制规则：
    数据根里存在才复制进包，缺席就是空结果，不报错。"""
    from src.storage.joint_backup import _DATA_DIRS, _copy_tree

    assert {"soul_versions", "diary_versions", "knowledge_trash"} <= set(_DATA_DIRS)

    data_root = tmp_path / "data"
    (data_root / "soul_versions").mkdir(parents=True)
    (data_root / "soul_versions" / "soul-abc.txt").write_text("灵魂历史正文", encoding="utf-8")
    (data_root / "diary_versions").mkdir(parents=True)
    (data_root / "diary_versions" / "digest" / "v1.bin").parent.mkdir(parents=True)
    (data_root / "diary_versions" / "digest" / "v1.bin").write_bytes(b"\x00snapshot")

    output = tmp_path / "package" / "data_dirs"
    summary_soul = _copy_tree(data_root / "soul_versions", output / "soul_versions")
    summary_diary = _copy_tree(data_root / "diary_versions", output / "diary_versions")

    assert summary_soul["files"] == 1
    assert summary_diary["files"] == 1
    assert (output / "soul_versions" / "soul-abc.txt").read_text(encoding="utf-8") == "灵魂历史正文"
    assert (output / "diary_versions" / "digest" / "v1.bin").read_bytes() == b"\x00snapshot"

    # 可选目录缺席：复制结果为空，不创建目标目录，不报错。
    missing_summary = _copy_tree(data_root / "no_such_dir", output / "no_such_dir")
    assert missing_summary == {"files": 0, "bytes": 0}
    assert not (output / "no_such_dir").exists()


def test_data_dirs_include_notes_trash_copy_and_restore(tmp_path):
    """AI 笔记回收站 notes_trash/ 随联合备份复制与整棵恢复；notes_tmp/ 不备份。"""
    from src.storage.joint_backup import _DATA_DIRS, _copy_tree, _restore_tree

    assert {"notes", "notes_trash"} <= set(_DATA_DIRS)
    assert "notes_tmp" not in _DATA_DIRS

    data_root = tmp_path / "data"
    record = data_root / "notes_trash" / "20261221T093012Z-1a2b3c4d"
    (record / "payload" / "周报").mkdir(parents=True)
    (record / "meta.json").write_text(json.dumps({
        "schema_version": 1, "kind": "delete", "original_path": "周报",
        "deleted_at": "2026-12-21T09:30:12+00:00", "files": 1, "bytes": 1,
    }, ensure_ascii=False), encoding="utf-8")
    (record / "payload" / "周报" / "a.md").write_text("A", encoding="utf-8")

    output = tmp_path / "package" / "data_dirs"
    summary = _copy_tree(data_root / "notes_trash", output / "notes_trash")

    assert summary["files"] == 2
    assert (output / "notes_trash" / record.name / "meta.json").is_file()
    assert (output / "notes_trash" / record.name / "payload" / "周报" / "a.md").read_text(
        encoding="utf-8") == "A"

    target = tmp_path / "restored" / "notes_trash"
    target.mkdir(parents=True)
    (target / "stale.txt").write_text("old", encoding="utf-8")
    _restore_tree(tmp_path / "package", "data_dirs/notes_trash", target)
    assert (target / record.name / "payload" / "周报" / "a.md").read_text(
        encoding="utf-8") == "A"
    assert not (target / "stale.txt").exists()


def test_restore_tree_round_trips_soul_and_diary_versions(tmp_path):
    """_restore_tree 对这两个目录的恢复行为：存在就整棵换上，缺席保留目标现有内容不动。"""
    from src.storage.joint_backup import _restore_tree

    backup_root = tmp_path / "package"
    (backup_root / "data_dirs" / "soul_versions").mkdir(parents=True)
    (backup_root / "data_dirs" / "soul_versions" / "soul-new.txt").write_bytes(b"new")

    target = tmp_path / "data" / "soul_versions"
    target.mkdir(parents=True)
    (target / "soul-old.txt").write_bytes(b"old")  # 恢复目标现有的旧版本体

    _restore_tree(backup_root, "data_dirs/soul_versions", target)

    assert (target / "soul-new.txt").read_bytes() == b"new"
    assert not (target / "soul-old.txt").exists()  # 整棵替换，不是增量合并

    # 包内没有可选的 data_dirs/diary_versions：目标目录原样保留，不被清空。
    diary_target = tmp_path / "data" / "diary_versions"
    diary_target.mkdir(parents=True)
    (diary_target / "kept.bin").write_bytes(b"kept")

    _restore_tree(backup_root, "data_dirs/diary_versions", diary_target)

    assert (diary_target / "kept.bin").read_bytes() == b"kept"


def _make_backup(root, *, payload=b"hello"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "payload.bin").write_bytes(payload)
    manifest = {
        "format": BACKUP_FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": "2026-11-24T00:00:00+00:00",
        "checksums": "checksums.json",
        "server_id": "11111111-1111-4111-8111-111111111111",
    }
    write_backup_manifest(root, manifest)
    return manifest


def test_verify_backup_accepts_intact_package(tmp_path):
    manifest = _make_backup(tmp_path)

    loaded = verify_backup(tmp_path)

    assert loaded["server_id"] == manifest["server_id"]
    checksums = json.loads((tmp_path / "checksums.json").read_text(encoding="utf-8"))
    assert checksums["payload.bin"] == _sha(b"hello")


@pytest.mark.parametrize("version", [1, 2, 3])
def test_verify_backup_rejects_old_format_versions(tmp_path, version):
    manifest = _make_backup(tmp_path)
    manifest["format_version"] = version
    write_backup_manifest(tmp_path, manifest)

    with pytest.raises(BackupIntegrityError, match="格式版本不兼容"):
        verify_backup(tmp_path)


def test_verify_backup_detects_tampered_file(tmp_path):
    _make_backup(tmp_path)
    (tmp_path / "payload.bin").write_bytes(b"tampered")

    with pytest.raises(BackupIntegrityError):
        verify_backup(tmp_path)


def test_verify_backup_detects_missing_and_extra_files(tmp_path):
    _make_backup(tmp_path)
    (tmp_path / "extra.bin").write_bytes(b"extra")
    with pytest.raises(BackupIntegrityError):
        verify_backup(tmp_path)

    (tmp_path / "extra.bin").unlink()
    (tmp_path / "payload.bin").unlink()
    with pytest.raises(BackupIntegrityError):
        verify_backup(tmp_path)


def test_config_selection_excludes_env_local_overrides_and_caches(tmp_path):
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "models.yaml").write_text("providers: {}\n", encoding="utf-8")
    (configs / "companion.yaml").write_text("enabled: true\n", encoding="utf-8")
    (configs / "models.local.yaml").write_text("providers: {}\n", encoding="utf-8")
    (configs / "speech.local.yaml").write_text("providers: {}\n", encoding="utf-8")
    (configs / "secrets.local.yaml").write_text(
        "providers:\n  custom: runtime-secret\n", encoding="utf-8")
    (configs / ".secrets.local.yaml.lock").write_text("", encoding="utf-8")
    (configs / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (configs / ".env.backup").write_text("SECRET=1\n", encoding="utf-8")
    (configs / "__pycache__").mkdir()
    (configs / "__pycache__" / "x.pyc").write_bytes(b"x")
    (configs / "soul.example").mkdir()
    (configs / "soul.example" / "identity.md").write_text("名字：小桃\n", encoding="utf-8")

    selected = {path.relative_to(configs).as_posix() for path in select_config_files(configs)}

    assert selected == {"models.yaml", "companion.yaml", "soul.example/identity.md"}


def test_accounting_snapshot_and_restore_preserve_ledger(tmp_path):
    from src.accounting.service import AccountingService

    data_root = tmp_path / "data"
    svc = AccountingService(data_root)
    txn = svc.create_transaction({
        "type": "EXPENSE", "amount_minor": 2580,
        "category_id": "cat-expense-food-meal", "date": "2026-12-05", "note": "午饭",
    })
    snapshot = tmp_path / "backup" / "accounting" / "accounting.db"
    result = snapshot_accounting_db(data_root / "accounting.db", snapshot)
    assert result["bytes"] > 0

    restored_root = tmp_path / "restored"
    restore_accounting_snapshot(snapshot, restored_root / "accounting.db")
    restored = AccountingService(restored_root)
    assert restored.get_transaction(txn["id"])["amount_minor"] == 2580
    assert restored.list_transactions("2026-12-01", "2026-12-31")["total"] == 1


def test_event_chain_requires_every_event_to_continue_the_previous_hash():
    assert _event_chain_breaks([
        (1, "h1", None),
        (2, "h2", "h1"),
        (3, "h3", "h2"),
    ]) == []

    assert _event_chain_breaks([
        (1, "h1", None),
        (2, "h2", "h1"),
        (3, "h3", None),
        (4, "h4", "stale"),
    ]) == [3, 4]


def test_missing_accounting_snapshot_is_allowed_when_source_has_no_ledger(tmp_path):
    target = tmp_path / "data" / "accounting.db"
    restore_accounting_snapshot(tmp_path / "accounting" / "accounting.db", target)
    assert not target.exists()


def test_restore_requires_backup_and_never_writes_marker(tmp_path):
    data_root = tmp_path / "data"
    marker = data_root / "restore-complete.json"

    with pytest.raises(JointBackupError):
        restore_backup(
            backup_dir=tmp_path / "missing",
            data_root=data_root,
            dsn="postgresql://unused",
            marker_path=marker,
        )

    assert not marker.exists()


def _tree_state(root: Path) -> dict:
    """数据根里每个文件的 sha256 与每个目录（相对路径）：用来证明什么都没动。"""
    return {
        path.relative_to(root).as_posix(): _sha(path.read_bytes()) if path.is_file() else "<dir>"
        for path in sorted(root.rglob("*"))
    }


def _restore_fixture(tmp_path):
    """一个带 data_dirs/state 文件的最小联合备份包，和一个已有同名状态文件的目标数据根。"""
    package = tmp_path / "package"
    (package / "data_dirs" / "state").mkdir(parents=True)
    (package / "data_dirs" / "state" / "session_snapshot.json").write_bytes(b'{"from": "package"}')
    write_backup_manifest(package, {
        "format": BACKUP_FORMAT, "format_version": FORMAT_VERSION,
        "server_id": "11111111-1111-4111-8111-111111111111"})
    data_root = tmp_path / "data"
    for relative, body in {
        "state/session_snapshot.json": b'{"from": "live"}',
        "state/diary_versions.json": b'{"versions": {}}',
        "soul/identity.md": "名字：小桃\n".encode("utf-8"),
    }.items():
        (data_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (data_root / relative).write_bytes(body)
    return package, data_root


# ------------------------------------------------------------------ 上一次恢复留下的成功标记

EARLIER_MARKER = b'{"ok": true, "server_id": "earlier-restore"}\n'


def _earlier_marker(data_root: Path) -> Path:
    marker = data_root / "restore-complete.json"
    marker.write_bytes(EARLIER_MARKER)
    return marker


def test_a_package_that_fails_verification_leaves_the_marker_of_an_earlier_restore_in_place(tmp_path):
    package, data_root = _restore_fixture(tmp_path)
    marker = _earlier_marker(data_root)
    before = _tree_state(data_root)
    (package / "data_dirs" / "state" / "session_snapshot.json").write_bytes(b'{"from": "tampered"}')

    with pytest.raises(BackupIntegrityError):
        restore_backup(
            backup_dir=package, data_root=data_root, dsn="postgresql://unused", schema="s_1",
            configs_dir=tmp_path / "configs")

    assert marker.read_bytes() == EARLIER_MARKER
    assert _tree_state(data_root) == before


def test_a_restore_that_fails_after_it_started_writing_leaves_no_stale_marker(tmp_path, monkeypatch):
    """开始写数据根之后任何一步失败：数据根是半恢复状态，上一次恢复的成功标记不能留着。"""
    from src.storage import joint_backup

    package, data_root = _restore_fixture(tmp_path)
    marker = _earlier_marker(data_root)
    real_restore_tree = joint_backup._restore_tree
    marker_at_first_write: list[bool] = []

    def spy(*args, **kwargs):
        marker_at_first_write.append(marker.exists())
        return real_restore_tree(*args, **kwargs)

    monkeypatch.setattr(joint_backup, "_restore_tree", spy)

    # 这个最小包没有 identity/server_identity.json：state/ 被包里的目录替换之后，恢复在身份这一步失败。
    with pytest.raises(BackupIntegrityError, match="服务端身份"):
        restore_backup(
            backup_dir=package, data_root=data_root, dsn="postgresql://unused", schema="s_1",
            configs_dir=tmp_path / "configs")

    assert marker_at_first_write and marker_at_first_write[0] is False  # 第一次写数据根之前就已清除
    assert (data_root / "state" / "session_snapshot.json").read_bytes() == b'{"from": "package"}'  # 数据根确实被动过
    assert not marker.exists()
