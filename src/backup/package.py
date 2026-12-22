"""按数据类别生成备份包与备份包自检（格式 v5）。

包布局（提交树根即包内容）::

    manifest.json                格式、类别、表清单/行数/列、文件计数、摘要入口
    checksums.json               除 manifest.json/checksums.json 外全部文件 SHA-256
    tree.json                    选中数据的目录（含空目录）/文件权限/mtime 清单
    data/...                     按数据根相对路径保存的选中文件（含引用的 assets）
    postgres/tables/...          PostgreSQL 逻辑 CSV（按类别/域过滤）
    accounting/accounting.db     账本 SQLite 一致快照（选中账本且存在时）
    identity/server_identity.json
    protected/deletion_control.json（存在时；恢复时单独保护）
    configs/...                  tracked 非密钥配置参考（恢复不覆盖当前配置）
    meta/avatar_config.json      虚拟形象白名单外观键（选中虚拟形象时）

备份只读正式数据：身份只读复制、不调用 get_or_create；SQLite 只读连接；
数据库在单个 REPEATABLE READ READ ONLY 事务中导出。正在写入的半篇文档按当时
内容保存，不记警告、不重试整份备份。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import yaml

from src.backup.categories import (
    ALL_BUSINESS_TABLES,
    AVATAR_CONFIG_KEYS,
    CATEGORY_DIRS,
    CATEGORY_KEYS,
    CATEGORY_STATE_FILES,
    CATEGORY_TABLES,
    CORE_FILES,
    DATA_ROOT_ALLOWED_ENTRIES,
    SHARED_VECTOR_TABLES,
    VECTOR_DOMAIN_BY_CATEGORY,
)
from src.backup.errors import BackupPackageError
from src.common.timeutil import SHANGHAI

FORMAT = "assistant-git-backup"
FORMAT_VERSION = 5
SUPPORTED_FORMAT_VERSIONS = {5}
MANIFEST_NAME = "manifest.json"
CHECKSUMS_NAME = "checksums.json"
TREE_NAME = "tree.json"
_ASSET_ID_RE = re.compile(r"^ast_[0-9a-f]{32}$")
_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ------------------------------------------------------------------ 基础工具


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _read_json(path: Path) -> dict:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise BackupPackageError("backup_package_invalid", f"备份包缺文件：{Path(path).name}") from None
    except OSError as exc:
        raise BackupPackageError("backup_package_invalid", f"备份包文件不可读：{type(exc).__name__}") from None
    try:
        payload = json.loads(text)
    except ValueError:
        raise BackupPackageError("backup_package_invalid", f"备份包 JSON 损坏：{Path(path).name}") from None
    if not isinstance(payload, dict):
        raise BackupPackageError("backup_package_invalid", f"备份包 JSON 形态非法：{Path(path).name}")
    return payload


def _safe_relative(value: str) -> Path:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise BackupPackageError("backup_package_invalid", "备份包包含非法路径")
    path = Path(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise BackupPackageError("backup_package_invalid", f"备份包包含非法路径：{value}")
    return path


def _is_secret_name(name: str) -> bool:
    lowered = name.lower()
    if lowered == ".env" or lowered.startswith(".env."):
        return True
    if lowered.endswith(".local.yaml") or lowered.endswith(".local.yml"):
        return True
    if any(token in lowered for token in ("secret", "credential", "api_key", "apikey")):
        return True
    return False


# ------------------------------------------------------------------ 文件复制


def _open_regular_readonly(path: Path) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise BackupPackageError(
            "backup_incomplete", f"无法读取文件：{type(exc).__name__}") from None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise BackupPackageError("backup_incomplete", "无法读取文件状态") from None
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise BackupPackageError("backup_incomplete", "仅支持普通文件")
    return fd, info


def _copy_file(target: Path, source: Path, *, tree_files: dict, rel: str) -> int:
    """从正式数据只读复制一个普通文件并记录树元数据；消失视为不存在。"""
    try:
        fd, info = _open_regular_readonly(source)
    except FileNotFoundError:
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "rb") as src, open(temp, "wb") as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        mode = stat.S_IMODE(info.st_mode)
        os.chmod(temp, mode)
        os.utime(temp, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(temp, target)
        tree_files[rel] = {
            "path": rel,
            "mode": mode,
            "mtime_ns": int(info.st_mtime_ns),
            "size": int(size),
            "sha256": digest.hexdigest(),
        }
        return size
    except OSError as exc:
        raise BackupPackageError(
            "backup_incomplete", f"复制文件失败：{type(exc).__name__}") from None
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)


def _record_dir(tree_dirs: dict, rel: str, info: os.stat_result | None = None) -> None:
    if not rel:
        return
    entry = tree_dirs.setdefault(rel, {
        "path": rel,
        "mode": stat.S_IMODE(info.st_mode) if info is not None else 0o755,
        "mtime_ns": int(info.st_mtime_ns) if info is not None else 0,
    })
    if info is not None:
        entry["mode"] = stat.S_IMODE(info.st_mode)
        entry["mtime_ns"] = int(info.st_mtime_ns)


def _copy_tree_dir(data_root: Path, staging: Path, rel_dir: str, *,
                   tree_dirs: dict, tree_files: dict) -> tuple[int, int]:
    """复制一个数据根子目录（跳过隐藏/软链/特殊文件；权限/读取错误失败）。"""
    root = data_root / rel_dir
    try:
        root_info = os.lstat(root)
    except FileNotFoundError:
        return 0, 0
    except OSError as exc:
        raise BackupPackageError("backup_incomplete", f"无法读取目录：{type(exc).__name__}") from None
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise BackupPackageError("backup_incomplete", f"数据目录形态异常：{rel_dir}")
    total_files = 0
    total_bytes = 0
    stack: list[tuple[Path, str, os.stat_result]] = [(root, rel_dir, root_info)]
    while stack:
        directory, rel, info = stack.pop()
        _record_dir(tree_dirs, rel, info)
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as exc:
            raise BackupPackageError(
                "backup_incomplete", f"目录不可读：{rel}（{type(exc).__name__}）") from None
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            entry_rel = f"{rel}/{name}"
            try:
                entry_info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise BackupPackageError(
                    "backup_incomplete", f"无法读取文件信息：{entry_rel}（{type(exc).__name__}）") from None
            if stat.S_ISLNK(entry_info.st_mode):
                continue
            if stat.S_ISDIR(entry_info.st_mode):
                stack.append((Path(entry.path), entry_rel, entry_info))
            elif stat.S_ISREG(entry_info.st_mode):
                size = _copy_file(staging / "data" / entry_rel, Path(entry.path),
                                  tree_files=tree_files, rel=entry_rel)
                if size or entry_rel in tree_files:
                    total_files += 1
                    total_bytes += size
            # FIFO/设备等特殊文件跳过
    return total_files, total_bytes


def _copy_owned_state_files(data_root: Path, staging: Path, files: tuple[str, ...], *,
                             tree_files: dict) -> tuple[int, int]:
    total_files = 0
    total_bytes = 0
    for rel in files:
        source = data_root / rel
        try:
            info = os.lstat(source)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise BackupPackageError("backup_incomplete", f"无法读取状态文件：{type(exc).__name__}") from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        size = _copy_file(staging / "data" / rel, source, tree_files=tree_files, rel=rel)
        if rel in tree_files:
            total_files += 1
            total_bytes += size
    return total_files, total_bytes


# ------------------------------------------------------------------ 资产引用


def _walk_event_assets(value, out: set[str], *, key: str | None = None) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            _walk_event_assets(v, out, key=str(k))
    elif isinstance(value, list):
        for item in value:
            _walk_event_assets(item, out, key=key)
    elif isinstance(value, str) and _ASSET_ID_RE.fullmatch(value):
        if key in ("asset_id", "asset", "scaled_asset"):
            out.add(value)
        elif key in ("assets", "media_assets"):
            out.add(value)


def _collect_event_asset_ids(conn) -> set[str]:
    rows = conn.execute(
        "SELECT payload FROM events WHERE payload ? 'assets' OR payload ? 'media_assets' "
        "OR payload ? 'asset_id' OR payload ? 'scaled_asset'"
    ).fetchall()
    out: set[str] = set()
    for (payload,) in rows:
        _walk_event_assets(payload, out)
    return out


def _collect_knowledge_asset_ids(conn) -> tuple[set[str], set[str]]:
    """→ (所有引用的资产 ID, 必须存在的活动资产 ID)。"""
    all_ids: set[str] = set()
    required: set[str] = set()
    for (asset_id,) in conn.execute(
        "SELECT DISTINCT asset_id FROM knowledge_documents "
        "WHERE asset_id IS NOT NULL AND btrim(asset_id) <> ''"
    ).fetchall():
        text = str(asset_id)
        all_ids.add(text)
    for (asset_id,) in conn.execute(
        "SELECT DISTINCT asset_id FROM knowledge_gallery_items WHERE asset_id IS NOT NULL"
    ).fetchall():
        all_ids.add(str(asset_id))
    for (asset_id,) in conn.execute(
        "SELECT DISTINCT asset_id FROM knowledge_trash_files WHERE asset_id IS NOT NULL"
    ).fetchall():
        all_ids.add(str(asset_id))
    for (asset_id,) in conn.execute(
        "SELECT DISTINCT asset_id FROM knowledge_trash_items WHERE asset_id IS NOT NULL"
    ).fetchall():
        all_ids.add(str(asset_id))
    for (asset_id,) in conn.execute(
        "SELECT DISTINCT asset_id FROM knowledge_documents "
        "WHERE status = 'ready' AND asset_id IS NOT NULL AND btrim(asset_id) <> ''"
    ).fetchall():
        required.add(str(asset_id))
    for (asset_id,) in conn.execute(
        "SELECT DISTINCT asset_id FROM knowledge_gallery_items "
        "WHERE deleted_at IS NULL AND asset_id IS NOT NULL"
    ).fetchall():
        required.add(str(asset_id))
    return {item for item in all_ids if _ASSET_ID_RE.fullmatch(item)}, {
        item for item in required if _ASSET_ID_RE.fullmatch(item)}


def _scan_asset_files(data_root: Path) -> dict[str, list[str]]:
    """扫描 assets 目录（活动 + trash），返回 asset_id → 相对 data_root/assets 路径。"""
    assets_root = data_root / "assets"
    mapping: dict[str, list[str]] = {}
    if not assets_root.is_dir():
        return mapping
    for category in ("image", "audio", "document", "other", "trash"):
        root = assets_root / category
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            rel_parts = path.relative_to(assets_root).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            asset_id = path.name.split(".", 1)[0]
            if not _ASSET_ID_RE.fullmatch(asset_id):
                continue
            mapping.setdefault(asset_id, []).append(
                path.relative_to(assets_root).as_posix())
    return mapping


def _copy_assets(data_root: Path, staging: Path, asset_ids: set[str], *,
                 required: set[str], tree_dirs: dict, tree_files: dict) -> tuple[int, int]:
    mapping = _scan_asset_files(data_root)
    missing_required = sorted(asset_id for asset_id in required
                              if asset_id not in mapping)
    if missing_required:
        raise BackupPackageError(
            "backup_incomplete",
            f"资料引用的 {len(missing_required)} 个附件文件缺失，无法生成完整备份")
    copied = 0
    total = 0
    for asset_id in sorted(asset_ids):
        rels = mapping.get(asset_id) or []
        for rel_asset in rels:
            rel = f"assets/{rel_asset}"
            parts = rel.split("/")[:-1]
            for index in range(1, len(parts) + 1):
                dir_rel = "/".join(parts[:index])
                tree_dirs.setdefault(dir_rel, {"path": dir_rel, "mode": 0o755, "mtime_ns": 0})
            source = data_root / rel
            size = _copy_file(staging / "data" / rel, source, tree_files=tree_files, rel=rel)
            if rel in tree_files:
                copied += 1
                total += size
    return copied, total


# ------------------------------------------------------------------ 数据库导出


def _connect(dsn: str):
    import psycopg
    return psycopg.connect(dsn)


def _schema_tables(conn, schema: str) -> set[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = %s AND table_type = 'BASE TABLE'",
        (schema,),
    ).fetchall()
    return {str(row[0]) for row in rows}


def _table_filter(table: str, category: str, schema: str) -> tuple[str, list]:
    if table == "vector_spaces":
        domain = VECTOR_DOMAIN_BY_CATEGORY[category]
        return 'WHERE "domain" = %s', [domain]
    if table in ("vector_space_jobs", "vector_space_pauses"):
        domain = VECTOR_DOMAIN_BY_CATEGORY[category]
        return (
            f'WHERE "space_id" IN (SELECT "space_id" FROM "{schema}"."vector_spaces" '
            'WHERE "domain" = %s)', [domain],
        )
    return "", []


def _check_event_chain(conn) -> dict:
    rows = conn.execute(
        "SELECT seq, content_hash, prev_hash FROM events ORDER BY seq"
    ).fetchall()
    prev = None
    breaks: list[int] = []
    for seq, content_hash, row_prev in rows:
        if row_prev != prev:
            breaks.append(int(seq))
        prev = content_hash
    if breaks:
        raise BackupPackageError(
            "backup_incomplete", "事件记录链不完整，当前数据可能已损坏，本次不生成备份")
    return {
        "count": len(rows),
        "head_hash": rows[-1][1] if rows else None,
    }


def _export_tables(conn, schema: str, categories: tuple[str, ...],
                   out_dir: Path, manifest_entries: dict) -> dict:
    tables_dir = out_dir / "postgres" / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)
    selected_domains = [VECTOR_DOMAIN_BY_CATEGORY[c] for c in categories
                        if c in VECTOR_DOMAIN_BY_CATEGORY]
    exported_columns: dict[str, list[str]] = {}
    for category in categories:
        if category not in VECTOR_DOMAIN_BY_CATEGORY:
            continue
        # 共享向量表按类别/域单独导出
        for table in SHARED_VECTOR_TABLES:
            where, params = _table_filter(table, category, schema)
            _export_one_table(conn, schema, table, where, params, tables_dir,
                              out_dir, manifest_entries,
                              key=f"{category}:{table}", category=category,
                              columns_cache=exported_columns)
        for table in CATEGORY_TABLES[category]:
            if table in SHARED_VECTOR_TABLES:
                continue
            _export_one_table(conn, schema, table, "", [], tables_dir, out_dir,
                              manifest_entries, key=table, category=category,
                              columns_cache=exported_columns)
    return {"tables": list(manifest_entries), "domains": selected_domains}


def _columns_of(conn, schema: str, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        (schema, table),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _export_one_table(conn, schema: str, table: str, where: str, params: list,
                      tables_dir: Path, out_dir: Path, manifest_entries: dict, *,
                      key: str, category: str,
                      columns_cache: dict[str, list[str]]) -> None:
    if table not in columns_cache:
        columns_cache[table] = _columns_of(conn, schema, table)
    columns = columns_cache[table]
    if not columns:
        raise BackupPackageError("backup_incomplete", f"数据表不存在：{table}")
    filename = f"{table}.csv" if key == table else f"{category}.{table}.csv"
    path = tables_dir / filename
    query = f'SELECT * FROM "{schema}"."{table}" {where} ORDER BY 1'
    with conn.cursor() as cursor:
        with cursor.copy(f"COPY ({query}) TO STDOUT WITH (FORMAT csv)",
                         params=params or None) as copy:
            with open(path, "wb") as handle:
                for block in copy:
                    handle.write(bytes(block))
    count_sql = f'SELECT count(*) FROM "{schema}"."{table}" {where}'
    rows = int(conn.execute(count_sql, params).fetchone()[0])
    manifest_entries[key] = {
        "category": category,
        "table": table,
        "rows": rows,
        "columns": columns,
        "file": f"postgres/tables/{filename}",
        "sha256": sha256_file(path),
    }


# ------------------------------------------------------------------ 其它来源


def _snapshot_accounting(data_root: Path, out_dir: Path) -> dict:
    source = data_root / "accounting.db"
    if not source.is_file() or source.is_symlink():
        return {"present": False, "bytes": 0}
    target = out_dir / "accounting" / "accounting.db"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    if temp.exists():
        temp.unlink()
    # 只读打开正式账本，用 SQLite online backup API 取一致快照；不触碰正式库。
    uri = f"file:{quote(str(source.resolve()))}?mode=ro"
    try:
        src = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            src.execute("PRAGMA query_only = ON")
            dst = sqlite3.connect(temp)
            try:
                src.backup(dst)
                integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                dst.close()
        finally:
            src.close()
        if integrity != "ok":
            raise BackupPackageError("backup_incomplete", "账本快照完整性校验失败")
        os.chmod(temp, 0o600)
        os.replace(temp, target)
        return {"present": True, "bytes": target.stat().st_size,
                "sha256": sha256_file(target)}
    except BackupPackageError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise BackupPackageError("backup_incomplete", f"账本快照失败：{type(exc).__name__}") from None
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()


def _read_identity(data_root: Path) -> tuple[dict, str]:
    path = data_root / "server_identity.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BackupPackageError("backup_incomplete", "服务端身份文件缺失或不可读") from None
    if not isinstance(payload, dict) or not str(payload.get("server_id") or "").strip():
        raise BackupPackageError("backup_incomplete", "服务端身份文件格式非法")
    return payload, str(payload["server_id"]).strip()


def _read_avatar_config(local_configs_dir: Path) -> dict:
    from src.common import config_sources

    src = config_sources.companion(default_dir=local_configs_dir)
    local_path = src.local
    keys: dict = {}
    if local_path and local_path.is_file():
        try:
            raw = yaml.safe_load(local_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            raise BackupPackageError("backup_incomplete", "虚拟形象本机配置不可读") from None
        if isinstance(raw, dict):
            for key in AVATAR_CONFIG_KEYS:
                if key in raw:
                    value = raw[key]
                    if key == "enabled" and not isinstance(value, bool):
                        raise BackupPackageError("backup_incomplete", "虚拟形象开关配置非法")
                    if key == "active_skin" and not isinstance(value, str):
                        raise BackupPackageError("backup_incomplete", "当前形象配置非法")
                    if key == "default_avatar" and not isinstance(value, dict):
                        raise BackupPackageError("backup_incomplete", "默认形象配置非法")
                    keys[key] = value
    return {"version": 1, "keys": keys}


def _data_root_unknown_entries(data_root: Path) -> list[str]:
    unknown: list[str] = []
    for entry in sorted(data_root.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name.startswith("."):
            continue
        if name in DATA_ROOT_ALLOWED_ENTRIES:
            continue
        unknown.append(name)
    return unknown


# ------------------------------------------------------------------ 主流程


def build_package(
    *,
    data_root: Path,
    dsn: str,
    schema: str = "public",
    local_configs_dir: Path,
    tracked_configs_dir: Path,
    categories: tuple[str, ...],
    out_dir: Path,
    mode: str = "normal",
) -> dict:
    """生成备份包到 out_dir（必须不存在或为空），返回 manifest。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise BackupPackageError("backup_incomplete", "PostgreSQL schema 名非法")
    chosen = tuple(key for key in CATEGORY_KEYS if key in set(categories))
    if not chosen:
        raise BackupPackageError("invalid_parameter", "至少选择一个要备份的数据类别")
    data_root = Path(data_root)
    if not data_root.is_dir():
        raise BackupPackageError("backup_incomplete", "数据根目录不存在")
    output = Path(out_dir)
    if output.exists() and any(output.iterdir()):
        raise BackupPackageError("backup_incomplete", "备份临时目录非空")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)

    unknown = _data_root_unknown_entries(data_root)
    if unknown and mode != "safety":
        raise BackupPackageError(
            "backup_incomplete",
            "发现未纳入备份登记的数据入口：" + "、".join(unknown[:8]),)

    identity, server_id = _read_identity(data_root)
    (output / "identity").mkdir(parents=True, exist_ok=True)
    shutil.copy2(data_root / "server_identity.json",
                 output / "identity" / "server_identity.json")

    deletion_present = False
    deletion_source = data_root / "state" / "deletion_control.json"
    if deletion_source.is_file() and not deletion_source.is_symlink():
        (output / "protected").mkdir(parents=True, exist_ok=True)
        fd, info = _open_regular_readonly(deletion_source)
        with os.fdopen(fd, "rb") as src, open(output / "protected" / "deletion_control.json", "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.chmod(output / "protected" / "deletion_control.json", 0o600)
        deletion_present = True

    tree_dirs: dict[str, dict] = {}
    tree_files: dict[str, dict] = {}
    file_count = 0
    file_bytes = 0

    # data 目录：按类别登记目录/状态文件
    for category in chosen:
        for rel_dir in CATEGORY_DIRS.get(category, ()):
            count, byte_count = _copy_tree_dir(
                data_root, output, rel_dir, tree_dirs=tree_dirs, tree_files=tree_files)
            file_count += count
            file_bytes += byte_count
        count, byte_count = _copy_owned_state_files(
            data_root, output, CATEGORY_STATE_FILES.get(category, ()),
            tree_files=tree_files)
        file_count += count
        file_bytes += byte_count

    # 数据库导出与资产引用收集
    manifest_tables: dict[str, dict] = {}
    schema_versions: list[str] = []
    event_baseline: dict | None = None
    event_asset_ids: set[str] = set()
    knowledge_assets: set[str] = set()
    knowledge_required: set[str] = set()
    with _connect(dsn) as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conn.execute(f'SET search_path TO "{schema}"')
            all_tables = _schema_tables(conn, schema)
            known = set(ALL_BUSINESS_TABLES) | {"schema_migrations"}
            unknown_tables = sorted(all_tables - known)
            if unknown_tables and mode != "safety":
                raise BackupPackageError(
                    "backup_incomplete",
                    "数据库存在未登记的数据表：" + "、".join(unknown_tables[:8]),)
            schema_versions = [str(row[0]) for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version").fetchall()]
            if "conversation" in chosen:
                if mode != "safety":
                    event_baseline = _check_event_chain(conn)
                event_asset_ids = _collect_event_asset_ids(conn)
            if "knowledge" in chosen:
                knowledge_assets, knowledge_required = _collect_knowledge_asset_ids(conn)
            _export_tables(conn, schema, chosen, output, manifest_tables)

    asset_ids = set(event_asset_ids) | set(knowledge_assets)
    asset_count, asset_bytes = _copy_assets(
        data_root, output, asset_ids,
        required=(knowledge_required if mode != "safety" else set()),
        tree_dirs=tree_dirs, tree_files=tree_files)
    file_count += asset_count
    file_bytes += asset_bytes

    accounting = {"present": False, "bytes": 0}
    if "accounting" in chosen:
        accounting = _snapshot_accounting(data_root, output)

    avatar_meta = None
    if "avatar" in chosen:
        avatar_meta = _read_avatar_config(local_configs_dir)
        _write_json(output / "meta" / "avatar_config.json", avatar_meta)

    # tracked 非密钥配置参考（恢复不覆盖当前配置）
    config_files: list[str] = []
    try:
        from src.storage.joint_backup import select_config_files
    except Exception:  # pragma: no cover - 导入失败时跳过参考配置
        select_config_files = None
    if select_config_files is not None:
        tracked = Path(tracked_configs_dir)
        if tracked.is_dir():
            for source in select_config_files(tracked):
                rel = source.relative_to(tracked)
                target = output / "configs" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                config_files.append(rel.as_posix())

    tree = {
        "version": 1,
        "dirs": [tree_dirs[key] for key in sorted(tree_dirs)],
        "files": [tree_files[key] for key in sorted(tree_files)],
    }
    _write_json(output / TREE_NAME, tree)

    # 校验：正式包内不能混入密钥文件
    for path in output.rglob("*"):
        if path.is_file() and _is_secret_name(path.name):
            raise BackupPackageError("backup_incomplete", "备份包内出现密钥类文件，已中止")

    # checksums（tree.json 已写入；manifest/checksums 自身除外）
    checksums: dict[str, str] = {}
    for path in sorted(output.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(output).as_posix()
        if rel in (MANIFEST_NAME, CHECKSUMS_NAME):
            continue
        checksums[rel] = sha256_file(path)
    _write_json(output / CHECKSUMS_NAME, checksums)

    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "mode": mode,
        "created_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "server_id": server_id,
        "app_version": _app_version(),
        "schema_versions": schema_versions,
        "categories": list(chosen),
        "files": {"count": file_count, "bytes": file_bytes},
        "tables": manifest_tables,
        "event_baseline": event_baseline,
        "accounting": accounting,
        "identity": {"server_id": server_id},
        "deletion_control": {"present": deletion_present},
        "configs": {"files": config_files},
        "avatar_config": bool(avatar_meta is not None),
        "tree": TREE_NAME,
        "checksums": CHECKSUMS_NAME,
    }
    _write_json(output / MANIFEST_NAME, manifest)
    verify_package(output)
    return manifest


def _app_version() -> str:
    try:
        from src.version import SERVER_VERSION
        return SERVER_VERSION
    except Exception:  # pragma: no cover
        return ""


# ------------------------------------------------------------------ 校验


def verify_package(package_dir: Path) -> dict:
    root = Path(package_dir)
    if not root.is_dir():
        raise BackupPackageError("backup_package_invalid", "备份包目录不存在")
    manifest = _read_json(root / MANIFEST_NAME)
    if manifest.get("format") != FORMAT:
        raise BackupPackageError("backup_package_invalid", "备份包格式不匹配")
    if manifest.get("format_version") not in SUPPORTED_FORMAT_VERSIONS:
        raise BackupPackageError("backup_package_invalid", "备份包格式版本不兼容")
    categories = manifest.get("categories")
    if not isinstance(categories, list) or not categories \
            or any(item not in CATEGORY_KEYS for item in categories) \
            or len(set(categories)) != len(categories):
        raise BackupPackageError("backup_package_invalid", "备份包类别清单非法")
    checksum_name = str(manifest.get("checksums") or CHECKSUMS_NAME)
    checksums = _read_json(root / checksum_name)
    if not isinstance(checksums, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in checksums.items()):
        raise BackupPackageError("backup_package_invalid", "备份包摘要清单非法")
    actual_files = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*") if path.is_file() and not path.is_symlink()
        if path.relative_to(root).as_posix() not in (MANIFEST_NAME, checksum_name)
    )
    expected_files = sorted(checksums)
    if actual_files != expected_files:
        missing = sorted(set(expected_files) - set(actual_files))
        extra = sorted(set(actual_files) - set(expected_files))
        raise BackupPackageError(
            "backup_package_invalid",
            f"备份包文件集合不一致（缺失 {missing[:3]} / 多余 {extra[:3]}）")
    for relative, expected in checksums.items():
        path = root / _safe_relative(relative)
        if not path.is_file() or path.is_symlink():
            raise BackupPackageError("backup_package_invalid", f"备份文件缺失：{relative}")
        if sha256_file(path) != expected:
            raise BackupPackageError("backup_package_invalid", f"备份文件摘要不匹配：{relative}")
        if _is_secret_name(path.name):
            raise BackupPackageError("backup_package_invalid", "备份包内含密钥类文件")
    tree_name = str(manifest.get("tree") or TREE_NAME)
    tree = _read_json(root / tree_name)
    _verify_tree(root, tree, actual_files)
    tables = manifest.get("tables")
    if not isinstance(tables, dict):
        raise BackupPackageError("backup_package_invalid", "备份包缺数据表清单")
    if any(category in ("conversation", "knowledge") for category in categories) and not tables:
        raise BackupPackageError("backup_package_invalid", "备份包缺数据表清单")
    allowed_tables = set(ALL_BUSINESS_TABLES)
    selected_categories = set(str(item) for item in categories)
    for key, entry in tables.items():
        if not isinstance(entry, dict):
            raise BackupPackageError("backup_package_invalid", "数据表清单项非法")
        table = str(entry.get("table") or "")
        if table not in allowed_tables:
            raise BackupPackageError("backup_package_invalid", "数据表清单含未登记表")
        category = str(entry.get("category") or "")
        if category not in CATEGORY_KEYS or category not in selected_categories:
            raise BackupPackageError("backup_package_invalid", "数据表类别非法")
        if ":" in str(key):
            if table not in SHARED_VECTOR_TABLES or str(key) != f"{category}:{table}":
                raise BackupPackageError("backup_package_invalid", "共享数据表键非法")
        else:
            if table in SHARED_VECTOR_TABLES or str(key) != table:
                raise BackupPackageError("backup_package_invalid", "数据表键非法")
        relative = str(entry.get("file") or "")
        _safe_relative(relative)
        if relative not in checksums:
            raise BackupPackageError("backup_package_invalid", f"数据表文件缺失：{relative}")
        if not isinstance(entry.get("rows"), int) or entry["rows"] < 0                 or isinstance(entry.get("rows"), bool):
            raise BackupPackageError("backup_package_invalid", "数据表行数非法")
        columns = entry.get("columns")
        if not isinstance(columns, list) or any(
                not isinstance(col, str) or not _COLUMN_RE.fullmatch(col) for col in columns):
            raise BackupPackageError("backup_package_invalid", "数据表列清单非法")
    for category in categories:
        if category not in ("conversation", "knowledge"):
            continue
        required = set(CATEGORY_TABLES[category]) | {
            f"{category}:{table}" for table in SHARED_VECTOR_TABLES}
        missing = sorted(required - set(tables))
        if missing:
            raise BackupPackageError(
                "backup_package_invalid",
                f"备份包缺该类别必需的数据表：{missing[:3]}")
    return manifest


def _verify_tree(root: Path, tree: dict, actual_files: list[str]) -> None:
    dirs = tree.get("dirs")
    files = tree.get("files")
    if not isinstance(dirs, list) or not isinstance(files, list):
        raise BackupPackageError("backup_package_invalid", "备份树清单形态非法")
    data_files = {
        item[len("data/"):] for item in actual_files if item.startswith("data/")
    }
    tree_paths: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise BackupPackageError("backup_package_invalid", "备份树文件项非法")
        rel = str(entry.get("path") or "")
        _safe_relative(rel)
        if rel in tree_paths:
            raise BackupPackageError("backup_package_invalid", f"备份树路径重复：{rel}")
        tree_paths.add(rel)
        if rel not in data_files:
            raise BackupPackageError("backup_package_invalid", f"备份树文件不存在：{rel}")
        expected = str(entry.get("sha256") or "")
        digest = hashlib.sha256((root / "data" / rel).read_bytes()).hexdigest()
        if expected and expected != digest:
            raise BackupPackageError("backup_package_invalid", f"备份树摘要不匹配：{rel}")
    if tree_paths != data_files:
        missing = sorted(data_files - tree_paths)
        raise BackupPackageError("backup_package_invalid", f"备份树缺文件：{missing[:3]}")
    for entry in dirs:
        if not isinstance(entry, dict):
            raise BackupPackageError("backup_package_invalid", "备份树目录项非法")
        _safe_relative(str(entry.get("path") or ""))