"""按类别恢复备份包（v5）与命令行入口。

恢复只替换快照包含的类别；未包含类别保持当前数据不动。恢复硬校验只检查
备份包/文件/表/账本本身是否完整还原，不要求应用层引用完全一致（到点快照允许
半篇文档、瞬时不一致），派生缓存清理后由启动对账重建。删除控制记录按契约保留
当前版本，不随旧备份回退。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

import yaml

from src.backup.categories import (
    ALL_BUSINESS_TABLES,
    AVATAR_CONFIG_KEYS,
    CATEGORY_DERIVED_CLEANUP,
    CATEGORY_DIRS,
    CATEGORY_KEYS,
    CATEGORY_STATE_FILES,
    CATEGORY_TABLES,
    SHARED_VECTOR_TABLES,
)
from src.backup.errors import BackupRestoreError
from src.backup.package import (
    CHECKSUMS_NAME,
    MANIFEST_NAME,
    TREE_NAME,
    _read_json,
    _safe_relative,
    sha256_file,
    verify_package,
)
from src.common.timeutil import SHANGHAI

_CSV_ORDER = {
    "conversation": {
        "delete": (
            "conversation_chunk_vectors", "conversation_vector_rejects",
            "conversation_chunks", "conversation_messages", "conversations",
            "conversation_index_state", "event_outbox", "agent_runs",
            "background_tasks", "projection_offsets", "events",
        ),
        "import": (
            "events", "event_outbox", "projection_offsets", "conversations",
            "conversation_messages", "agent_runs", "background_tasks",
            "conversation_chunks", "conversation_chunk_vectors",
            "conversation_vector_rejects", "conversation_index_state",
        ),
    },
    "knowledge": {
        "delete": (
            "knowledge_gallery_item_tags", "knowledge_gallery_items",
            "knowledge_gallery_albums", "knowledge_gallery_tags",
            "knowledge_trash_files", "knowledge_trash_items",
            "knowledge_chunk_vectors", "knowledge_chunks",
            "knowledge_document_versions", "knowledge_documents",
            "knowledge_index_jobs", "knowledge_libraries",
            "knowledge_document_tombstones", "knowledge_library_tombstones",
            "retrieval_settings",
        ),
        "import": (
            "knowledge_libraries", "knowledge_documents",
            "knowledge_document_versions", "knowledge_chunks",
            "knowledge_chunk_vectors", "knowledge_index_jobs",
            "knowledge_document_tombstones", "knowledge_library_tombstones",
            "knowledge_trash_items", "knowledge_trash_files",
            "knowledge_gallery_tags", "knowledge_gallery_albums",
            "knowledge_gallery_items", "knowledge_gallery_item_tags",
            "retrieval_settings",
        ),
    },
}


# ------------------------------------------------------------------ 数据库


def _connect(dsn: str):
    import psycopg
    return psycopg.connect(dsn)


def _set_schema(conn, schema: str) -> None:
    import re
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        raise BackupRestoreError("backup_restore_failed", "PostgreSQL schema 名非法")
    conn.execute(f'SET search_path TO "{schema}"')


def _import_table(conn, schema: str, table: str, entry: dict, package: Path) -> None:
    columns = [str(col) for col in entry.get("columns") or []]
    if not columns or any(not str(col).replace("_", "a").isalnum() for col in columns):
        raise BackupRestoreError("backup_restore_failed", f"数据表列清单非法：{table}")
    column_sql = " (" + ", ".join(f'"{col}"' for col in columns) + ")"
    path = package / _safe_relative(str(entry.get("file") or ""))
    with conn.cursor() as cursor:
        with cursor.copy(
            f'COPY "{schema}"."{table}"{column_sql} FROM STDIN WITH (FORMAT csv)'
        ) as copy:
            with open(path, "rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    copy.write(block)


def _restore_database(package: Path, manifest: dict, *, dsn: str, schema: str) -> None:
    from src.storage.pg_event_store import apply_migrations

    categories = list(manifest.get("categories") or [])
    tables = manifest.get("tables") or {}
    apply_migrations(dsn, schema)
    with _connect(dsn) as conn:
        with conn.transaction():
            _set_schema(conn, schema)
            for category in ("conversation", "knowledge"):
                if category not in categories:
                    continue
                domain = category
                if category == "conversation":
                    # events 有 append-only 行触发器（拒绝 UPDATE/DELETE）；TRUNCATE 不触发行触发器
                    tables_sql = ", ".join(
                        f'"{schema}"."{table}"'
                        for table in _CSV_ORDER[category]["delete"])
                    conn.execute(
                        f"TRUNCATE TABLE {tables_sql} RESTART IDENTITY CASCADE")
                else:
                    for table in _CSV_ORDER[category]["delete"]:
                        conn.execute(f'DELETE FROM "{schema}"."{table}"')
                conn.execute(
                    f'DELETE FROM "{schema}"."vector_space_jobs" WHERE "space_id" IN '
                    f'(SELECT "space_id" FROM "{schema}"."vector_spaces" WHERE "domain" = %s)',
                    (domain,),
                )
                conn.execute(
                    f'DELETE FROM "{schema}"."vector_space_pauses" WHERE "space_id" IN '
                    f'(SELECT "space_id" FROM "{schema}"."vector_spaces" WHERE "domain" = %s)',
                    (domain,),
                )
                conn.execute(
                    f'DELETE FROM "{schema}"."vector_spaces" WHERE "domain" = %s', (domain,))
                # 共享向量空间/任务/暂停按类别文件导入
                for shared in SHARED_VECTOR_TABLES:
                    key = f"{category}:{shared}"
                    entry = tables.get(key)
                    if entry is None:
                        raise BackupRestoreError(
                            "backup_restore_failed", f"备份包缺共享数据表：{shared}")
                    _import_table(conn, schema, shared, entry, package)
                for table in _CSV_ORDER[category]["import"]:
                    entry = tables.get(table)
                    if entry is None:
                        raise BackupRestoreError(
                            "backup_restore_failed", f"备份包缺数据表：{table}")
                    _import_table(conn, schema, table, entry, package)
                if category == "conversation":
                    conn.execute(
                        f"""
                        SELECT setval(
                            pg_get_serial_sequence('"{schema}".events', 'seq'),
                            COALESCE((SELECT max(seq) FROM "{schema}".events), 1),
                            (SELECT max(seq) IS NOT NULL FROM "{schema}".events)
                        )
                        """
                    )
    if "knowledge" in categories:
        with contextlib.suppress(Exception):
            from src.storage.pg_vector_store import ensure_default_knowledge_space
            ensure_default_knowledge_space(dsn, schema=schema)


# ------------------------------------------------------------------ 文件


def _within(root: Path, path: Path) -> bool:
    from src.common import paths
    return paths.is_within(path, root)


def _remove_target(path: Path, data_root: Path) -> None:
    if not _within(data_root, path):
        raise BackupRestoreError("backup_restore_failed", "恢复目标越出数据根")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _atomic_copy(src: Path, dst: Path, *, mode: int | None = None,
                 mtime_ns: int | None = None,
                 tree: dict | None = None, rel: str | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    temp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(src, "rb") as inp, open(temp, "wb") as out:
            shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        entry = (tree or {}).get(rel) if rel is not None else None
        if entry:
            mode = int(entry.get("mode", 0o600)) & 0o7777
            mtime_ns = int(entry.get("mtime_ns", 0))
        if mode is None:
            mode = 0o600
        os.chmod(temp, mode)
        if mtime_ns:
            os.utime(temp, ns=(mtime_ns, mtime_ns))
        os.replace(temp, dst)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()


def _tree_indexes(tree: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    files = {str(item.get("path")): item for item in tree.get("files") or []}
    dirs = {str(item.get("path")): item for item in tree.get("dirs") or []}
    return files, dirs


def _copy_package_dir(package: Path, data_root: Path, rel_dir: str,
                      tree_files: dict[str, dict], tree_dirs: dict[str, dict]) -> int:
    target = data_root / rel_dir
    _remove_target(target, data_root)
    source = package / "data" / rel_dir
    copied = 0
    if source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        for path in sorted(source.rglob("*")):
            if path.is_symlink():
                continue
            if path.is_dir():
                (target / path.relative_to(source)).mkdir(parents=True, exist_ok=True)
                continue
            if not path.is_file():
                continue
            rel = f"{rel_dir}/{path.relative_to(source).as_posix()}"
            _atomic_copy(path, target / path.relative_to(source),
                         tree=tree_files, rel=rel)
            copied += 1
    # 创建空目录并应用目录元数据
    for dir_rel in sorted(tree_dirs):
        if dir_rel != rel_dir and not dir_rel.startswith(rel_dir + "/"):
            continue
        directory = data_root / dir_rel
        directory.mkdir(parents=True, exist_ok=True)
        info = tree_dirs[dir_rel]
        with contextlib.suppress(OSError):
            os.chmod(directory, int(info.get("mode", 0o755)) & 0o7777)
        with contextlib.suppress(OSError):
            if info.get("mtime_ns"):
                os.utime(directory, ns=(int(info["mtime_ns"]), int(info["mtime_ns"])))
    return copied


def _restore_state_file(package: Path, data_root: Path, rel: str,
                        tree_files: dict[str, dict]) -> int:
    source = package / "data" / rel
    target = data_root / rel
    if source.is_file() and not source.is_symlink():
        _atomic_copy(source, target, tree=tree_files, rel=rel)
        return 1
    _remove_target(target, data_root)
    return 0


def _restore_assets(package: Path, data_root: Path, tree_files: dict[str, dict]) -> int:
    source = package / "data" / "assets"
    if not source.is_dir():
        return 0
    target_root = data_root / "assets"
    copied = 0
    for path in sorted(source.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = f"assets/{path.relative_to(source).as_posix()}"
        _atomic_copy(path, data_root / rel, tree=tree_files, rel=rel)
        copied += 1
    return copied


def _apply_avatar_config(package: Path, configs_dir: Path) -> None:
    meta_path = package / "meta" / "avatar_config.json"
    if not meta_path.is_file():
        return
    meta = _read_json(meta_path)
    keys = meta.get("keys") if isinstance(meta.get("keys"), dict) else {}
    from src.common import config_io

    local_path = Path(configs_dir) / "companion.local.yaml"
    doc: dict = {}
    if local_path.is_file():
        try:
            raw = yaml.safe_load(local_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            raise BackupRestoreError("backup_restore_failed", "虚拟形象本机配置不可读") from None
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise BackupRestoreError("backup_restore_failed", "虚拟形象本机配置形态非法")
        doc = dict(raw)
    for key in AVATAR_CONFIG_KEYS:
        if key in keys:
            value = keys[key]
            if key == "enabled" and not isinstance(value, bool):
                raise BackupRestoreError("backup_restore_failed", "备份内虚拟形象开关非法")
            if key == "active_skin" and not isinstance(value, str):
                raise BackupRestoreError("backup_restore_failed", "备份内当前形象非法")
            if key == "default_avatar" and not isinstance(value, dict):
                raise BackupRestoreError("backup_restore_failed", "备份内默认形象配置非法")
            doc[key] = value
        else:
            doc.pop(key, None)
    try:
        config_io.write_yaml_doc(local_path, doc)
    except OSError as exc:
        raise BackupRestoreError(
            "backup_restore_failed",
            f"写入虚拟形象配置失败：{config_io.write_error_hint(exc)}") from None


def _cleanup_derived(data_root: Path, categories: list[str]) -> None:
    for category in categories:
        for rel in CATEGORY_DERIVED_CLEANUP.get(category, ()):
            _remove_target(data_root / rel, data_root)


def _clamp_soul_cursor(data_root: Path, *, dsn: str, schema: str) -> None:
    path = data_root / "state" / "soul_cursor.json"
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    with _connect(dsn) as conn:
        _set_schema(conn, schema)
        row = conn.execute(
            "SELECT seq, ts FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None:
        with contextlib.suppress(OSError):
            path.unlink()
        return
    max_seq, ts = int(row[0]), row[1]
    line = int(payload.get("line") or 0)
    if line <= max_seq:
        return
    try:
        if isinstance(ts, datetime):
            day = ts.astimezone(SHANGHAI).date()
        else:
            day = datetime.fromisoformat(str(ts)).astimezone(SHANGHAI).date()
    except ValueError:
        day = datetime.now(SHANGHAI).date()
    from src.storage import positions

    new_payload = {
        "version": 2,
        "position_type": positions.current_position_type(),
        "date": day.isoformat(),
        "line": max_seq,
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(new_payload, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_deletion_control(path: Path) -> tuple[bytes | None, dict | None]:
    if not path.is_file():
        return None, None
    raw = path.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BackupRestoreError("backup_restore_failed", "当前删除控制记录损坏，拒绝恢复") from None
    if not isinstance(payload, dict):
        raise BackupRestoreError("backup_restore_failed", "当前删除控制记录形态非法，拒绝恢复")
    return raw, payload


def _control_nonempty(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False
    return bool(payload.get("requests") or (payload.get("barrier") or {}).get("active")
                or int(payload.get("generation") or 0) > 0)


def _handle_deletion_control(package: Path, data_root: Path, *,
                             in_place: bool,
                             allow_restore_deletion_control: bool) -> bytes | None:
    target = data_root / "state" / "deletion_control.json"
    current_raw, current_payload = _read_deletion_control(target)
    protected = package / "protected" / "deletion_control.json"
    backup_payload = None
    if protected.is_file():
        try:
            backup_payload = json.loads(protected.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise BackupRestoreError("backup_restore_failed", "备份内删除控制记录损坏") from None
    if current_payload is not None:
        if backup_payload is not None:
            try:
                if int(current_payload.get("generation") or 0) < int(backup_payload.get("generation") or 0):
                    raise BackupRestoreError(
                        "backup_restore_failed", "当前删除控制记录比备份更旧，拒绝回退")
            except (TypeError, ValueError):
                raise BackupRestoreError("backup_restore_failed", "删除控制记录代际非法") from None
        return current_raw
    # 目标没有当前记录：备份里若也没有有效记录，则保持不存在
    if not _control_nonempty(backup_payload):
        return None
    if not allow_restore_deletion_control:
        raise BackupRestoreError(
            "backup_restore_failed",
            "备份包含删除控制记录但目标缺失；原位恢复拒绝回退，请人工确认后使用命令行参数")
    raw = protected.read_bytes()
    return raw


# ------------------------------------------------------------------ 验证与主入口


def _verify_restored_files(package: Path, data_root: Path, tree: dict,
                           manifest: dict, categories: list[str]) -> dict:
    """逐文件核对选中类别还原后的摘要与表行数。"""
    checked_files = 0
    for entry in tree.get("files") or []:
        rel = str(entry.get("path") or "")
        if rel == "state/soul_cursor.json" and "soul" in categories \
                and "conversation" not in categories:
            continue  # 只恢复灵魂时按规则保留当前游标，不要求等于快照值
        target = data_root / rel
        if not target.is_file() or target.is_symlink():
            raise BackupRestoreError("backup_restore_failed", f"还原后文件缺失：{rel}")
        digest = sha256_file(target)
        expected = entry.get("sha256")
        if expected and digest != expected:
            raise BackupRestoreError("backup_restore_failed", f"还原后文件摘要不符：{rel}")
        checked_files += 1
    accounting_checked = False
    if "accounting" in categories:
        accounting = manifest.get("accounting") or {}
        target_db = data_root / "accounting.db"
        if accounting.get("present"):
            if not target_db.is_file():
                raise BackupRestoreError("backup_restore_failed", "还原后账本缺失")
            try:
                with sqlite3.connect(target_db) as conn:
                    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            except sqlite3.Error:
                integrity = "error"
            if integrity != "ok":
                raise BackupRestoreError("backup_restore_failed", "还原后账本完整性校验失败")
            accounting_checked = True
        else:
            for suffix in ("", "-journal", "-wal", "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    Path(str(target_db) + suffix).unlink()
    return {"files": checked_files, "accounting_checked": accounting_checked}


def _verify_table_counts(package_manifest: dict, *, dsn: str, schema: str) -> int:
    checked = 0
    with _connect(dsn) as conn:
        _set_schema(conn, schema)
        for key, entry in (package_manifest.get("tables") or {}).items():
            table = str(entry.get("table") or "")
            if table not in ALL_BUSINESS_TABLES:
                raise BackupRestoreError("backup_restore_failed", "备份包含未登记的数据表")
            expected = int(entry.get("rows") or 0)
            category = str(entry.get("category") or "")
            if ":" in str(key):
                # 共享向量表按类别/域分别校验
                if table == "vector_spaces":
                    sql = (f'SELECT count(*) FROM "{schema}"."vector_spaces" '
                           'WHERE "domain" = %s')
                    params = (category,)
                elif table in ("vector_space_jobs", "vector_space_pauses"):
                    sql = (f'SELECT count(*) FROM "{schema}"."{table}" WHERE "space_id" IN '
                           f'(SELECT "space_id" FROM "{schema}"."vector_spaces" '
                           'WHERE "domain" = %s)')
                    params = (category,)
                else:
                    sql, params = f'SELECT count(*) FROM "{schema}"."{table}"', ()
            else:
                sql, params = f'SELECT count(*) FROM "{schema}"."{table}"', ()
            actual = int(conn.execute(sql, params).fetchone()[0])
            if actual != expected:
                raise BackupRestoreError(
                    "backup_restore_failed",
                    f"还原后数据表行数不符：{table}（{actual} != {expected}）")
            checked += 1
    return checked


def restore_package(
    package_dir: Path,
    *,
    data_root: Path,
    dsn: str,
    schema: str = "public",
    configs_dir: Path | None = None,
    in_place: bool = True,
    allow_restore_deletion_control: bool = False,
) -> dict:
    """按备份包记录的类别恢复到 data_root + PostgreSQL。"""
    package = Path(package_dir)
    data_root = Path(data_root)
    manifest = verify_package(package)
    categories = [str(item) for item in manifest.get("categories") or []]
    tree = _read_json(package / TREE_NAME)
    tree_files, tree_dirs = _tree_indexes(tree)
    target_configs = Path(configs_dir) if configs_dir is not None else data_root / "configs"

    if not in_place and data_root.exists() and any(data_root.iterdir()):
        raise BackupRestoreError(
            "backup_restore_failed", "干净环境恢复要求目标数据根为空；原地恢复请显式使用 --in-place")

    data_root.mkdir(parents=True, exist_ok=True)
    target_configs.mkdir(parents=True, exist_ok=True)

    control_raw = _handle_deletion_control(
        package, data_root, in_place=in_place,
        allow_restore_deletion_control=allow_restore_deletion_control)

    copied_files = 0
    # 文件：按类别整目录/状态文件/资产合并
    for category in categories:
        for rel_dir in CATEGORY_DIRS.get(category, ()):
            copied_files += _copy_package_dir(
                package, data_root, rel_dir, tree_files, tree_dirs)
        for rel in CATEGORY_STATE_FILES.get(category, ()):
            if category == "soul" and rel == "state/soul_cursor.json" \
                    and "conversation" not in categories:
                continue  # 只恢复灵魂时保留当前游标
            copied_files += _restore_state_file(package, data_root, rel, tree_files)
        if category == "avatar":
            _apply_avatar_config(package, target_configs)
        if category in ("conversation", "knowledge"):
            copied_files += _restore_assets(package, data_root, tree_files)
            _cleanup_derived(data_root, [category])
        elif category == "notes":
            _cleanup_derived(data_root, [category])
    if "conversation" in categories:
        _cleanup_derived(data_root, ["conversation"])

    # 身份文件
    identity_src = package / "identity" / "server_identity.json"
    if identity_src.is_file():
        _atomic_copy(identity_src, data_root / "server_identity.json", mode=0o600)
    else:
        raise BackupRestoreError("backup_restore_failed", "备份包缺服务端身份")

    # 账本
    if "accounting" in categories:
        for suffix in ("-journal", "-wal", "-shm"):
            with contextlib.suppress(FileNotFoundError):
                (data_root / f"accounting.db{suffix}").unlink()
        src_db = package / "accounting" / "accounting.db"
        target_db = data_root / "accounting.db"
        if src_db.is_file():
            _atomic_copy(src_db, target_db, mode=0o600)
        else:
            _remove_target(target_db, data_root)

    # 数据库（放在文件之后；失败由调用方安全备份兜底）
    _restore_database(package, manifest, dsn=dsn, schema=schema)

    # 删除控制记录放回当前版本（避免被文件替换波及）
    if control_raw is not None:
        target = data_root / "state" / "deletion_control.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        temp.write_bytes(control_raw)
        os.chmod(temp, 0o600)
        os.replace(temp, target)
    else:
        with contextlib.suppress(FileNotFoundError):
            (data_root / "state" / "deletion_control.json").unlink()

    if "conversation" in categories and "soul" not in categories:
        _clamp_soul_cursor(data_root, dsn=dsn, schema=schema)

    table_checked = _verify_table_counts(manifest, dsn=dsn, schema=schema)
    file_report = _verify_restored_files(
        package, data_root, tree, manifest, categories)
    return {
        "ok": True,
        "categories": categories,
        "files": {"copied": copied_files, **file_report},
        "tables_checked": table_checked,
        "deletion_control_preserved": control_raw is not None,
        "restored_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
    }


# ------------------------------------------------------------------ 命令行


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从 Git 备份仓库或备份包恢复数据")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--repo", help="备份 Git 仓库目录")
    source.add_argument("--package", help="已导出的备份包目录")
    parser.add_argument("--snapshot", help="--repo 时的快照标签（如 backup-20261222-031700）")
    parser.add_argument("--dsn", default=os.environ.get("ASSISTANT_POSTGRES_DSN"))
    parser.add_argument("--schema", default=os.environ.get("ASSISTANT_POSTGRES_SCHEMA") or "public")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--configs", help="本机配置目录（虚拟形象选择写回处）")
    parser.add_argument("--in-place", action="store_true",
                        help="恢复到已有数据根；缺省要求目标数据根为空")
    parser.add_argument("--allow-restore-deletion-control", action="store_true",
                        help="目标缺少删除控制记录时，允许把备份里的记录作为起点")
    parser.add_argument("--apply", action="store_true", help="实际恢复；缺省只校验")
    parser.add_argument("--list", action="store_true", help="列出仓库快照后退出")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    package_dir: Path | None = None
    temp_dir: Path | None = None
    try:
        if args.repo:
            from src.backup.repository import BackupRepository, _read_marker_file, MARKER_NAME

            repo_path = Path(args.repo)
            marker = _read_marker_file(repo_path / MARKER_NAME)
            if not marker:
                print("备份仓库标记缺失或损坏", file=sys.stderr)
                return 2
            repo = BackupRepository(repo_path, str(marker.get("server_id") or ""))
            repo.verify_managed()
            if args.list:
                print(json.dumps(repo.list_snapshots(limit=100), ensure_ascii=False, indent=2))
                return 0
            if not args.snapshot:
                print("使用 --repo 时必须提供 --snapshot", file=sys.stderr)
                return 2
            temp_dir = Path(tempfile.mkdtemp(prefix="assistant-restore-"))
            package_dir = repo.export_snapshot(args.snapshot, temp_dir / "package")
        else:
            package_dir = Path(args.package)
            if args.list:
                print(json.dumps({"package": str(package_dir)}, ensure_ascii=False))
                return 0
        if package_dir is None:
            return 2
        # v4 旧包：交给现有联合备份恢复工具（只支持干净环境）
        raw_manifest = _read_json(package_dir / MANIFEST_NAME) if (package_dir / MANIFEST_NAME).is_file() else {}
        if raw_manifest.get("format_version") == 4:
            if not args.dsn:
                print("恢复需要显式 --dsn 或 ASSISTANT_POSTGRES_DSN", file=sys.stderr)
                return 2
            if args.apply and args.in_place:
                print("旧版 v4 备份包仅支持干净环境恢复；请先清空目标环境或使用原恢复脚本", file=sys.stderr)
                return 2
            from src.knowledge.backup_check import verify_knowledge
            from src.storage.joint_backup import restore_backup, verify_backup

            manifest = verify_backup(package_dir)
            if not args.apply:
                print(json.dumps({"mode": "verify-only", "format_version": 4,
                                  "server_id": manifest.get("server_id")},
                                 ensure_ascii=False, indent=2))
                return 0
            report = restore_backup(
                backup_dir=package_dir, data_root=Path(args.data_root),
                dsn=args.dsn, schema=args.schema,
                configs_dir=Path(args.configs) if args.configs else None,
                knowledge_check=verify_knowledge,
            )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report.get("ok") else 1
        manifest = verify_package(package_dir)
        plan = {
            "mode": "apply" if args.apply else "verify-only",
            "format_version": manifest.get("format_version"),
            "server_id": manifest.get("server_id"),
            "categories": manifest.get("categories") or [],
            "in_place": bool(args.in_place),
        }
        if not args.apply:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        if not args.dsn:
            print("恢复需要显式 --dsn 或 ASSISTANT_POSTGRES_DSN", file=sys.stderr)
            return 2
        report = restore_package(
            package_dir, data_root=Path(args.data_root), dsn=args.dsn,
            schema=args.schema,
            configs_dir=Path(args.configs) if args.configs else None,
            in_place=bool(args.in_place),
            allow_restore_deletion_control=bool(args.allow_restore_deletion_control),
        )
        print(json.dumps({**plan, **report}, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001 — CLI 统一转非零退出
        code = getattr(exc, "code", type(exc).__name__)
        detail = getattr(exc, "detail", str(exc))
        print(f"恢复失败：{code}: {detail}", file=sys.stderr)
        return 1
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())