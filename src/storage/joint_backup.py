"""联合备份与干净环境恢复。

备份包（目录）固定形态：
    manifest.json                 包格式/版本、schema 版本、PG 表摘要、资产数量、
                                  avatars/身份/配置摘要、golden query 与对账基线
    checksums.json                除 manifest/checksums 外全部文件的 SHA-256
    postgres/tables/<table>.csv   PostgreSQL 逻辑数据（COPY CSV，按主键排序）
    filesystem/assets/...         完整本地资产目录
    diary/...                     日记正文
    avatars/...                   形象目录
    brand/...                     聊天头像与品牌名（brand.json + <名字>-头像.png）
    accounting/accounting.db      记账账本快照
    identity/server_identity.json 服务端持久身份
    configs/...                   非密钥配置（.env / *.local.yaml / 缓存不入包）
    data_dirs/...                 数据根下的 soul、state、soul_versions、diary_versions、
                                  notes、notes_trash、knowledge_trash

恢复顺序：校验包完整性 → 本地资产与文件 → PostgreSQL（migrations + COPY）→
avatars/身份/配置 → 对账（事件链、投影、被引用资产、RAG golden query、向量空间、任务读模型、
当前形象）。只有全部通过才写 `restore-complete.json`；任何失败不写成功标记，并保留失败检查项
供人工处理。备份/恢复只使用显式 DSN 与目标数据根，合成测试不读取真实用户数据。

灵魂历史正文 soul_versions/、日记证据快照 diary_versions/ 与 AI 笔记回收站
notes_trash/ 随 data_dirs/ 一并备份；这些可选目录缺席时保留目标现状，其余当前表与
列清单缺失则明确拒绝。AI 笔记临时区 notes_tmp/ 不备份。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger

BACKUP_FORMAT = "assistant-joint-backup"
FORMAT_VERSION = 4
SUPPORTED_FORMAT_VERSIONS = {FORMAT_VERSION}
MANIFEST_NAME = "manifest.json"
CHECKSUMS_NAME = "checksums.json"
RESTORE_MARKER_NAME = "restore-complete.json"

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# 与 migrations/*.sql 对应；恢复按此顺序 COPY，外键父表必须先于子表
# （vector_spaces → knowledge_chunk_vectors/vector_space_jobs，文档 → 版本 → chunk，
# conversation_chunks → conversation_chunk_vectors / conversation_vector_rejects）。
_TABLES = (
    "events",
    "event_outbox",
    "projection_offsets",
    "conversations",
    "conversation_messages",
    # FK 顺序：向量空间必须先于向量/任务表；库实体先于逐库作业与图库表；
    # 文档必须先于版本/chunk 与图库条目（条目引用文档）。
    "vector_spaces",
    "knowledge_libraries",
    # 删除墓碑（migrations/017）：独立事实表，必须随库备份/恢复；恢复对账据此
    # 拒绝把已删除内容重新索引。
    "knowledge_document_tombstones",
    "knowledge_library_tombstones",
    "knowledge_documents",
    "knowledge_document_versions",
    "knowledge_chunks",
    "knowledge_chunk_vectors",
    "knowledge_index_jobs",
    "knowledge_gallery_albums",
    "knowledge_gallery_tags",
    "knowledge_gallery_items",
    "knowledge_gallery_item_tags",
    # 统一「最近删除」回收站（migrations/018）：条目与原件清单；必须随库备份/恢复，
    # 才知道哪些 resource 在回收目录里、到期何时，以及恢复/清空怎么做。
    "knowledge_trash_items",
    "knowledge_trash_files",
    "vector_space_jobs",
    # 构建暂停状态（migrations/016）：纯运行状态，但必须随库一起备份/恢复，
    # 否则恢复到新机后「已暂停」会丢失、后台又去打上游。
    "vector_space_pauses",
    "retrieval_settings",
    "agent_runs",
    "background_tasks",
    # 对话原文库（migrations/014_conversation_recall.sql，派生检索索引）：chunk 依赖 events，
    # 向量和拒收记录依赖 chunk 与 vector_spaces，因此 chunk 必须先于它们。
    "conversation_chunks",
    "conversation_chunk_vectors",
    "conversation_vector_rejects",
    "conversation_index_state",
)

# 随联合备份整棵复制/恢复的数据根子目录，包内路径为 data_dirs/<名字>：灵魂当前正文、各域状态
# JSON、灵魂历史正文 soul_versions/、日记证据快照 diary_versions/、AI 笔记正文 notes/ 与
# 笔记回收站 notes_trash/；knowledge_trash/ 是知识「最近删除」的原件目录——删除时
# 原件已从 assets 挪进去，不备份它会导致恢复后数据库有待恢复记录但文件缺失。
# （都是数据根下的独立目录，不嵌套在 soul/ 或 state/ 下；notes_tmp/ 临时区不备份。）
# 数据根里没有的目录不进包；包里没有的目录恢复时保留目标现状。
_DATA_DIRS = (
    "soul", "state", "soul_versions", "diary_versions", "notes", "notes_trash",
    "knowledge_trash",
)
_DATA_DIRS_PREFIX = "data_dirs"
_DIARY_DIR = "diary"
_CONFIG_SUFFIXES = {".yaml", ".yml", ".json", ".md", ".txt"}


class JointBackupError(RuntimeError):
    """联合备份/恢复的统一错误基类。"""


class BackupIntegrityError(JointBackupError):
    """备份包缺失、被篡改或格式不兼容。"""


class RestoreError(JointBackupError):
    """恢复写入失败或目标环境不兼容。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BackupIntegrityError(f"备份包缺文件：{path.name}") from exc
    except (OSError, ValueError) as exc:
        raise BackupIntegrityError(f"备份包 JSON 不可读：{path.name}") from exc
    if not isinstance(payload, dict):
        raise BackupIntegrityError(f"备份包 JSON 形态非法：{path.name}")
    return payload


def is_secret_config(relative: Path) -> bool:
    """配置文件是否含密钥面（.env / *.local.yaml / 明显 secret 命名）。"""
    parts = relative.parts
    if any(part == "__pycache__" for part in parts):
        return True
    name = relative.name.lower()
    if name == ".env" or name.startswith(".env."):
        return True
    if name.endswith(".local.yaml") or name.endswith(".local.yml"):
        return True
    if any(token in name for token in ("secret", "credential", "api_key", "apikey")):
        return True
    return False


def select_config_files(configs_dir) -> list[Path]:
    """非密钥配置清单（递归，稳定排序；密钥/本机覆盖/缓存排除）。"""
    root = Path(configs_dir)
    if not root.is_dir():
        return []
    out: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if is_secret_config(relative):
            continue
        if path.suffix.lower() not in _CONFIG_SUFFIXES:
            continue
        out.append(path)
    return out


def snapshot_accounting_db(source: Path, target: Path) -> dict:
    """使用 SQLite online backup 生成一致性账本快照。"""
    import sqlite3

    source = Path(source)
    target = Path(target)
    if not source.is_file():
        return {"present": False, "bytes": 0}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        if temporary.exists():
            temporary.unlink()
        src = sqlite3.connect(source, timeout=5)
        dst = sqlite3.connect(temporary)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(temporary, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
    return {"present": True, "bytes": target.stat().st_size}


def restore_accounting_snapshot(source: Path, target: Path) -> None:
    """恢复账本；源环境未建账本时保留目标现状并按缺席处理。"""
    source = Path(source)
    if not source.is_file():
        return
    import sqlite3

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.restore-{os.getpid()}.tmp")
    try:
        if temporary.exists():
            temporary.unlink()
        src = sqlite3.connect(source)
        dst = sqlite3.connect(temporary)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(temporary, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _copy_tree(src: Path, dst: Path, *, exclude_dirs: set[str] | None = None) -> dict:
    """只复制普通文件（跳过符号链接/隐藏目录），返回文件数/字节数。"""
    excluded_dirs = exclude_dirs or set()
    summary = {"files": 0, "bytes": 0}
    if not src.is_dir():
        return summary
    for path in sorted(src.rglob("*")):
        if path.is_dir():
            continue
        relative_to_src = path.relative_to(src)
        if any(part in excluded_dirs for part in relative_to_src.parts):
            continue
        if path.is_symlink() or any(part.startswith(".") for part in relative_to_src.parts):
            continue
        relative = path.relative_to(src)
        target = dst / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        summary["files"] += 1
        summary["bytes"] += path.stat().st_size
    return summary


def _replace_tree(src: Path, dst: Path) -> dict:
    if dst.exists():
        shutil.rmtree(dst)
    return _copy_tree(src, dst)


def _file_list(root: Path, *, exclude: set[str] | None = None) -> list[str]:
    excluded = exclude or set()
    files: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if relative in excluded:
            continue
        files.append(relative)
    return files


def write_backup_manifest(root, manifest: dict) -> None:
    """写 checksums + manifest；checksums 覆盖除自身与 manifest 外全部文件。"""
    root = Path(root)
    checksums = {
        relative: sha256_file(root / relative)
        for relative in _file_list(root, exclude={MANIFEST_NAME, CHECKSUMS_NAME})
    }
    _write_json(root / CHECKSUMS_NAME, checksums)
    manifest = {**manifest, "checksums": CHECKSUMS_NAME}
    _write_json(root / MANIFEST_NAME, manifest)


def verify_backup(root) -> dict:
    """校验当前联合备份的格式、文件摘要与文件集合；失败抛 ``BackupIntegrityError``。"""
    root = Path(root)
    if not root.is_dir():
        raise BackupIntegrityError(f"备份目录不存在：{root}")
    manifest = _read_json(root / MANIFEST_NAME)
    if manifest.get("format") != BACKUP_FORMAT:
        raise BackupIntegrityError("备份包格式不匹配")
    if manifest.get("format_version") not in SUPPORTED_FORMAT_VERSIONS:
        raise BackupIntegrityError("备份包格式版本不兼容")
    checksum_name = str(manifest.get("checksums") or CHECKSUMS_NAME)
    checksums = _read_json(root / checksum_name)
    actual = set(_file_list(root, exclude={MANIFEST_NAME, checksum_name}))
    expected = set(checksums)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise BackupIntegrityError(f"备份文件集合不一致（缺失 {missing[:3]} / 多余 {extra[:3]}）")
    for relative, digest in checksums.items():
        path = (root / relative).resolve()
        if root.resolve() not in path.parents:
            raise BackupIntegrityError(f"备份路径逃逸：{relative}")
        if not path.is_file():
            raise BackupIntegrityError(f"备份文件缺失：{relative}")
        if sha256_file(path) != str(digest):
            raise BackupIntegrityError(f"备份文件摘要不匹配：{relative}")
    return manifest


# ------------------------------------------------------------------ PostgreSQL


def _connect(dsn: str):
    import psycopg

    return psycopg.connect(dsn)


def _set_schema(conn, schema: str) -> None:
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    conn.execute(f'SET search_path TO "{schema}"')


def copy_query_to_csv(conn, query: str, path: Path) -> None:
    """把查询结果以 COPY CSV 写入文件；事务与快照由调用方负责。"""
    with conn.cursor() as cursor:
        with cursor.copy(f"COPY ({query}) TO STDOUT WITH (FORMAT csv)") as copy:
            with open(path, "wb") as handle:
                for block in copy:
                    handle.write(bytes(block))


def dump_postgres(dsn: str, schema: str, output: Path) -> dict:
    """COPY CSV 逐表导出 + schema 版本/行数/文件摘要（单快照）。

    整个导出与对账基线在同一 ``REPEATABLE READ`` 事务内完成：在线备份时
    所有表看到同一数据库快照，不会因备份期间的新写入造成跨表漂移。
    本地资产文件仍在事务外复制，在线备份的文件/数据库跨介质一致性边界
    见 ``deploy/backup-restore.md``；需要严格一致时先停写再备份。
    """
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    tables_dir = output / "postgres" / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, dict] = {}
    with _connect(dsn) as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            _set_schema(conn, schema)
            versions = [row[0] for row in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()]
            server_version = conn.execute("SHOW server_version").fetchone()[0]
            for table in _TABLES:
                path = tables_dir / f"{table}.csv"
                columns = [row[0] for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                    (schema, table),
                ).fetchall()]
                copy_query_to_csv(
                    conn, f'SELECT * FROM "{schema}"."{table}" ORDER BY 1', path)
                rows = int(conn.execute(
                    f'SELECT count(*) FROM "{schema}"."{table}"'
                ).fetchone()[0])
                summary[table] = {
                    "rows": rows,
                    "file": f"postgres/tables/{table}.csv",
                    "sha256": sha256_file(path),
                    "columns": columns,
                }
            baseline = _pg_baseline(conn)
    return {
        "kind": "logical_csv",
        "server_version": str(server_version),
        "schema": schema,
        "schema_versions": versions,
        "tables": summary,
        "baseline": baseline,
    }


def restore_postgres(dsn: str, schema: str, backup_root: Path, manifest: dict) -> None:
    """建 schema → 应用 migrations → 清空业务表 → COPY 回灌。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    from src.storage.pg_event_store import apply_migrations, replay_data_migrations

    expected_versions = set(manifest.get("pg", {}).get("schema_versions") or [])
    if not expected_versions:
        raise BackupIntegrityError("备份缺 schema 版本清单")
    apply_migrations(dsn, schema)
    with _connect(dsn) as conn:
        _set_schema(conn, schema)
        installed = {row[0] for row in conn.execute(
            "SELECT version FROM schema_migrations"
        ).fetchall()}
        missing = sorted(expected_versions - installed)
        if missing:
            raise RestoreError(f"目标环境缺少 schema 迁移：{missing}")
        table_list = ", ".join(f'"{schema}"."{table}"' for table in _TABLES)
        conn.execute(f"TRUNCATE TABLE {table_list} RESTART IDENTITY CASCADE")
        backup_tables = manifest.get("pg", {}).get("tables") or {}
        for table in _TABLES:
            path = backup_root / "postgres" / "tables" / f"{table}.csv"
            if not path.is_file():
                raise BackupIntegrityError(f"备份缺表数据：{table}")
            table_summary = backup_tables.get(table) or {}
            columns = table_summary.get("columns") or []
            if not columns:
                raise BackupIntegrityError(f"备份表缺列清单：{table}")
            safe_columns = [str(column) for column in columns if re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*", str(column))]
            if len(safe_columns) != len(columns):
                raise BackupIntegrityError(f"备份表列名非法：{table}")
            column_sql = " (" + ", ".join(f'"{column}"' for column in safe_columns) + ")"
            with conn.cursor() as cursor:
                with cursor.copy(
                    f'COPY "{schema}"."{table}"{column_sql} FROM STDIN WITH (FORMAT csv)'
                ) as copy:
                    with open(path, "rb") as handle:
                        for block in iter(lambda: handle.read(1024 * 1024), b""):
                            copy.write(block)
        replayed = replay_data_migrations(conn, applied_versions=expected_versions)
        if replayed:
            logger.info("恢复旧备份后重放数据迁移：{}", replayed)
        conn.execute(
            f"""
            SELECT setval(
                pg_get_serial_sequence('"{schema}".events', 'seq'),
                COALESCE((SELECT max(seq) FROM "{schema}".events), 1),
                (SELECT max(seq) IS NOT NULL FROM "{schema}".events)
            )
            """
        )
    # 旧备份没有 vector_spaces.is_default（恢复后全为 false）：恢复完成即自愈补回
    # 默认空间标记（幂等；启动时 EmbeddingSpaceService 还会再兜底一次）。
    from src.storage.pg_vector_store import ensure_default_knowledge_space

    ensure_default_knowledge_space(dsn, schema=schema)


# ------------------------------------------------------------------ 基线/对账


def _pg_baseline(conn) -> dict:
    """对账基线；须与 ``dump_postgres`` 共用同一快照事务。"""
    events_count = int(conn.execute("SELECT count(*) FROM events").fetchone()[0])
    head = conn.execute(
        "SELECT content_hash FROM events ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    knowledge = [
        {
            "doc_id": row[0], "filename": row[1], "version": int(row[2]),
            "chunk_count": int(row[3]),
        }
        for row in conn.execute(
            """
            SELECT d.doc_id, d.filename, COALESCE(v.version, 0),
                   COALESCE(v.chunk_count, 0)
            FROM knowledge_documents d
            LEFT JOIN LATERAL (
                SELECT version, chunk_count FROM knowledge_document_versions
                WHERE doc_id = d.doc_id ORDER BY version DESC LIMIT 1
            ) v ON true
            WHERE d.status = 'ready'
            ORDER BY d.doc_id
            """
        ).fetchall()
    ]
    golden = None
    if knowledge:
        chunk = conn.execute(
            """
            SELECT doc_id, text FROM knowledge_chunks
            WHERE doc_id = %s ORDER BY version DESC, seq ASC LIMIT 1
            """,
            (knowledge[0]["doc_id"],),
        ).fetchone()
        if chunk is not None:
            golden = {
                "query": str(chunk[1])[:32],
                "expected_doc_id": chunk[0],
                "expected_filename": knowledge[0]["filename"],
            }
    spaces = [
        {
            "space_id": row[0], "provider": row[1], "model": row[2],
            "dimensions": int(row[3]), "status": row[4],
        }
        for row in conn.execute(
            """
            SELECT space_id, provider, model, dimensions, status
            FROM vector_spaces ORDER BY space_id
            """
        ).fetchall()
    ]
    # 与 load_active_space 同口径：优先 is_default 默认空间，旧数据/旧备份回退最新 active
    active = conn.execute(
        "SELECT space_id, provider, model, dimensions, status FROM vector_spaces "
        "WHERE status = 'active' AND domain = 'knowledge' "
        "ORDER BY is_default DESC, created_at DESC, space_id DESC LIMIT 1"
    ).fetchone()
    active_space = None
    if active is not None:
        active_space = {
            "space_id": active[0], "provider": active[1], "model": active[2],
            "dimensions": int(active[3]), "status": active[4],
            "vectors": int(conn.execute(
                "SELECT count(*) FROM knowledge_chunk_vectors WHERE space_id = %s",
                (active[0],),
            ).fetchone()[0]),
        }
    tasks = conn.execute(
        "SELECT state, delivery_state, count(*) FROM background_tasks "
        "GROUP BY state, delivery_state ORDER BY state, delivery_state"
    ).fetchall()
    knowledge_tombstones = {
        "documents": int(conn.execute(
            "SELECT count(*) FROM knowledge_document_tombstones").fetchone()[0]),
        "libraries": int(conn.execute(
            "SELECT count(*) FROM knowledge_library_tombstones").fetchone()[0]),
    }
    return {
        "events": {
            "count": events_count,
            "head_hash": head[0] if head is not None else None,
        },
        "knowledge": {
            "documents": knowledge,
            "chunks": int(conn.execute("SELECT count(*) FROM knowledge_chunks").fetchone()[0]),
            "golden_query": golden,
            # 删除墓碑随 PG 一起备份；恢复对账必须确认它们还在，且没有被重建复活。
            "tombstones": knowledge_tombstones,
        },
        "vector_spaces": {
            "items": spaces,
            "active": active_space,
            "vectors": int(conn.execute(
                "SELECT count(*) FROM knowledge_chunk_vectors"
            ).fetchone()[0]),
        },
        "tasks": {
            "count": int(conn.execute("SELECT count(*) FROM background_tasks").fetchone()[0]),
            "states": [
                {"state": row[0], "delivery_state": row[1], "count": int(row[2])}
                for row in tasks
            ],
        },
    }


def _event_chain_breaks(rows) -> list[int]:
    """按事件行判定断链；每条事件都必须与前一条严格续链。"""
    prev_hash = None
    broken: list[int] = []
    for seq, content_hash, row_prev in rows:
        if row_prev != prev_hash:
            broken.append(int(seq))
        prev_hash = content_hash
    return broken


def _verify_event_chain(dsn: str, schema: str) -> dict:
    """事件链续链校验（prev_hash）与尾部哈希。

    JSONB 会归一化 payload 键序，无法从 DB 重算原始六字段 content_hash；
    这里校验链式关系、数量与尾哈希（与备份 baseline 对账），备份包本身的
    字节完整性由 checksums.json 保证。
    """
    with _connect(dsn) as conn:
        _set_schema(conn, schema)
        rows = conn.execute(
            "SELECT seq, content_hash, prev_hash FROM events ORDER BY seq"
        ).fetchall()
    broken = _event_chain_breaks(rows)
    tail_hash = rows[-1][1] if rows else None
    return {
        "status": "ok" if not broken else "failed",
        "events": len(rows),
        "prev_hash_break": broken[:10],
        "tail_hash": tail_hash,
    }


def _verify_projection(dsn: str, schema: str) -> dict:
    with _connect(dsn) as conn:
        _set_schema(conn, schema)
        # 会话投影只收录带 session_id 的 message；系统级 message 不参与
        # conversations/projection_offsets，不能计入滞后。
        max_message = conn.execute(
            "SELECT COALESCE(max(seq), 0) FROM events "
            "WHERE type = 'message' AND session_id IS NOT NULL"
        ).fetchone()[0]
        offset = conn.execute(
            "SELECT seq FROM projection_offsets WHERE name = 'conversations'"
        ).fetchone()
    applied = int(offset[0]) if offset is not None else 0
    lag = max(0, int(max_message) - applied)
    return {"status": "ok" if lag == 0 else "lagging", "lag_events": lag, "applied_seq": applied}


def _verify_assets(dsn: str, schema: str, manifest: dict,
                   data_root=None) -> dict:
    """核对知识文档与事件仍引用的 ast_ 文件；目录本身就是定位权威。"""
    from src.storage.assets import _AST_ID_RE, AssetStore

    if data_root is None:
        return {"status": "error", "error": "data_root_required"}
    store = AssetStore(Path(data_root))
    with _connect(dsn) as conn:
        _set_schema(conn, schema)
        knowledge_ids = {
            str(row[0]) for row in conn.execute(
                "SELECT DISTINCT asset_id FROM knowledge_documents "
                "WHERE asset_id IS NOT NULL AND btrim(asset_id) <> '' "
                "AND status <> 'deleted'"
            ).fetchall()
        }
        # 回收站里的文档（status='deleted'）原件在 data/knowledge_trash/ 随 data_dirs
        # 备份，不要求在 assets/ 里；仍在用的文档/事件引用仍必须能在 assets/ 找到。
        # 事件 payload 的 assets 数组里的 ast_ 引用只做存在性核对，不反写事件。
        event_ids: set[str] = set()
        for (payload,) in conn.execute(
            "SELECT payload FROM events WHERE payload ? 'assets'"
        ).fetchall():
            if isinstance(payload, dict):
                event_ids.update(str(value) for value in payload.get("assets") or [])
    referenced = sorted(
        asset_id for asset_id in (knowledge_ids | event_ids)
        if _AST_ID_RE.fullmatch(asset_id)
    )
    missing: list[str] = []
    for asset_id in referenced:
        if store.find(asset_id) is None and not store.in_trash(asset_id):
            missing.append(asset_id)
    inventory = store.reconcile()
    ok = not missing and not inventory["duplicate_asset_ids"] \
        and not inventory["invalid_names"]
    return {
        "status": "ok" if ok else "missing",
        "referenced": len(referenced),
        "files": inventory["files"],
        "bytes": inventory["bytes"],
        "missing": missing[:20],
        "duplicate_asset_ids": inventory["duplicate_asset_ids"][:20],
        "invalid_names": inventory["invalid_names"][:20],
    }


def _verify_vector_spaces(dsn: str, schema: str, baseline: dict) -> dict:
    from src.storage.pg_vector_store import load_active_space

    active = load_active_space(dsn, schema=schema)
    expected = baseline.get("active")
    if expected is None:
        return {"status": "ok" if active is None else "failed", "active": active}
    if active is None:
        return {"status": "failed", "active": None}
    keys = ("space_id", "provider", "model", "dimensions", "status")
    ok = all(active.get(key) == expected.get(key) for key in keys)
    if ok:
        with _connect(dsn) as conn:
            _set_schema(conn, schema)
            vectors = int(conn.execute(
                "SELECT count(*) FROM knowledge_chunk_vectors WHERE space_id = %s",
                (expected["space_id"],),
            ).fetchone()[0])
        ok = vectors == int(expected.get("vectors") or 0)
        result = {"status": "ok" if ok else "failed", "active": active, "vectors": vectors}
        return result
    return {"status": "failed", "active": active}


def _verify_tasks(dsn: str, schema: str, baseline: dict) -> dict:
    with _connect(dsn) as conn:
        _set_schema(conn, schema)
        rows = conn.execute(
            "SELECT state, delivery_state, count(*) FROM background_tasks "
            "GROUP BY state, delivery_state ORDER BY state, delivery_state"
        ).fetchall()
    actual = [
        {"state": row[0], "delivery_state": row[1], "count": int(row[2])}
        for row in rows
    ]
    expected = baseline.get("states") or []
    ok = actual == expected
    return {"status": "ok" if ok else "failed", "actual": actual, "expected": expected}


def _verify_files(backup_root: Path, target_root: Path, prefix: str,
                  required: bool = False) -> dict:
    source = backup_root / prefix
    target = target_root
    if not source.is_dir():
        if required:
            return {"status": "failed", "files": 0, "missing": [prefix + "/"]}
        return {"status": "ok", "files": 0}
    missing: list[str] = []
    mismatch: list[str] = []
    for path in sorted(source.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(source)
        destination = target / relative
        if not destination.is_file():
            missing.append(relative.as_posix())
            continue
        if sha256_file(path) != sha256_file(destination):
            mismatch.append(relative.as_posix())
    ok = not missing and not mismatch
    return {
        "status": "ok" if ok else "failed",
        "files": len(_file_list(source)),
        "missing": missing[:20],
        "mismatch": mismatch[:20],
    }


def verify_restored(
    *,
    backup_dir,
    data_root,
    dsn: str,
    schema: str,
    configs_dir,
    manifest: dict | None = None,
    knowledge_check=None,
) -> dict:
    """恢复后对账；任一域失败即整体失败（不写成功标记）。

    ``knowledge_check`` 为知识域对账端口（``(dsn, schema, baseline) -> dict``），
    由装配根注入（scripts/restore.py 注入 ``knowledge.backup_check.verify_knowledge``）；
    storage 不导入知识域。端口缺席按**失败**记账（不静默跳过知识域校验）。
    """
    backup_root = Path(backup_dir)
    manifest = manifest or verify_backup(backup_root)
    baseline = manifest.get("pg_baseline") or {}
    checks: dict[str, dict] = {}

    def run_check(name: str, fn) -> None:
        try:
            checks[name] = fn()
        except Exception as exc:  # noqa: BLE001 — 单项失败必须显式记账，不能静默通过
            checks[name] = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }

    def event_chain_check() -> dict:
        chain = _verify_event_chain(dsn, schema)
        expected_events = baseline.get("events") or {}
        if chain.get("status") == "ok" and expected_events:
            if int(chain.get("events") or 0) != int(expected_events.get("count") or 0):
                chain["status"] = "failed"
            if chain.get("tail_hash") != expected_events.get("head_hash"):
                chain["status"] = "failed"
        return chain

    def schema_check() -> dict:
        expected = set(manifest.get("schema_versions") or [])
        with _connect(dsn) as conn:
            _set_schema(conn, schema)
            installed = {row[0] for row in conn.execute(
                "SELECT version FROM schema_migrations"
            ).fetchall()}
        return {
            "status": "ok" if expected <= installed else "failed",
            "expected": sorted(expected),
            "installed": sorted(installed),
            "missing": sorted(expected - installed),
        }

    run_check("schema_versions", schema_check)
    run_check("event_chain", event_chain_check)
    run_check("projection", lambda: _verify_projection(dsn, schema))
    run_check("assets", lambda: _verify_assets(
        dsn, schema, manifest, data_root=data_root))
    run_check("diary", lambda: _verify_files(
        backup_root, Path(data_root) / _DIARY_DIR, _DIARY_DIR, required=True))

    def knowledge_report() -> dict:
        if not callable(knowledge_check):
            return {
                "status": "error",
                "error": "知识域对账未装配（装配根未注入 knowledge_check）",
            }
        return knowledge_check(dsn, schema, baseline.get("knowledge") or {})

    run_check("knowledge", knowledge_report)
    run_check("vector_spaces", lambda: _verify_vector_spaces(
        dsn, schema, baseline.get("vector_spaces") or {}
    ))
    run_check("tasks", lambda: _verify_tasks(dsn, schema, baseline.get("tasks") or {}))
    run_check("configs", lambda: _verify_files(backup_root, Path(configs_dir), "configs"))

    def avatar_check() -> dict:
        result = _verify_files(backup_root, Path(data_root) / "avatars", "avatars")
        from src.companion.avatar_store import AvatarStore

        actual = AvatarStore(Path(data_root) / "avatars", Path(configs_dir)).active_id()
        expected = str(manifest.get("avatars", {}).get("active_id") or "")
        result["active_id"] = actual
        result["expected_active_id"] = expected
        if actual != expected:
            result["status"] = "failed"
        return result

    run_check("avatars", avatar_check)
    run_check("brand", lambda: _verify_files(
        backup_root, Path(data_root) / "brand", "brand"))

    def accounting_check() -> dict:
        source = backup_root / "accounting" / "accounting.db"
        if not source.is_file():
            return {"status": "ok", "present": False}
        import sqlite3

        with sqlite3.connect(data_root / "accounting.db") as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            count = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE is_deleted = 0").fetchone()[0]
        if integrity != "ok":
            return {"status": "failed", "integrity": integrity}
        return {"status": "ok", "present": True, "transactions": int(count)}

    run_check("accounting", accounting_check)

    identity_path = Path(data_root) / "server_identity.json"
    expected_server = str(manifest.get("identity", {}).get("server_id") or "")
    actual_server = ""

    def identity_check() -> dict:
        nonlocal actual_server
        actual_server = str(_read_json(identity_path).get("server_id") or "")
        return {
            "status": "ok" if expected_server and actual_server == expected_server else "failed",
            "server_id": actual_server,
        }

    run_check("identity", identity_check)
    failed = sorted(name for name, result in checks.items() if result.get("status") != "ok")
    return {
        "ok": not failed,
        "failed": failed,
        "checks": checks,
        "verified_at": _utc_now(),
        "server_id": actual_server,
    }


# ------------------------------------------------------------------ 备份/恢复主流程


def create_backup(
    *,
    data_root,
    out_dir,
    dsn: str,
    schema: str = "public",
    configs_dir=None,
) -> dict:
    """生成联合备份包；任何写入失败抛 ``JointBackupError``。"""
    data_root = Path(data_root)
    output = Path(out_dir)
    if output.exists() and any(output.iterdir()):
        raise JointBackupError(f"备份目标非空：{output}")
    output.mkdir(parents=True, exist_ok=True)
    configs_root = Path(configs_dir) if configs_dir is not None else (
        data_root / "configs" if (data_root / "configs").is_dir()
        else Path(__file__).resolve().parents[2] / "configs"
    )
    # 身份：服务端启动后必然存在；备份期缺席则生成（只用于首次自举）。
    from src.storage.server_identity import get_or_create_server_id

    server_id = get_or_create_server_id(data_root)
    identity_path = data_root / "server_identity.json"
    (output / "identity").mkdir(parents=True, exist_ok=True)
    shutil.copy2(identity_path, output / "identity" / identity_path.name)

    avatars_root = data_root / "avatars"
    avatar_files = _copy_tree(avatars_root, output / "avatars")
    brand_files = _copy_tree(data_root / "brand", output / "brand")
    from src.companion.avatar_store import AvatarStore

    try:
        active_avatar = AvatarStore(avatars_root, configs_root).active_id()
    except Exception as exc:  # noqa: BLE001 — 配置坏档不阻断备份，manifest 记录空
        logger.warning("备份读取当前形象失败（{}）", type(exc).__name__)
        active_avatar = ""

    config_files: list[str] = []
    for source in select_config_files(configs_root):
        relative = source.relative_to(configs_root)
        target = output / "configs" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        config_files.append(relative.as_posix())

    data_dirs_root = output / _DATA_DIRS_PREFIX
    for name in _DATA_DIRS:
        _copy_tree(data_root / name, data_dirs_root / name)
    (output / _DIARY_DIR).mkdir(parents=True, exist_ok=True)
    diary_files = _copy_tree(data_root / _DIARY_DIR, output / _DIARY_DIR)
    # 完整保存 assets/（含 trash），排除未完成写入和隔离区；
    # 恢复时目录结构本身就是定位依据。
    filesystem_assets = _copy_tree(
        data_root / "assets", output / "filesystem" / "assets",
        exclude_dirs={"incoming", "quarantine", "__pycache__"})
    accounting = snapshot_accounting_db(
        data_root / "accounting.db", output / "accounting" / "accounting.db")
    pg = dump_postgres(dsn, schema, output)
    # 基线与 CSV 导出共用同一 REPEATABLE READ 快照，避免在线备份跨表漂移。
    baseline = pg.pop("baseline")

    manifest = {
        "format": BACKUP_FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": _utc_now(),
        "server_id": server_id,
        "schema_versions": pg.get("schema_versions") or [],
        "pg": pg,
        "filesystem": {
            "backend": "filesystem",
            "objects": filesystem_assets["files"],
            "bytes": filesystem_assets["bytes"],
        },
        "diary": {"files": diary_files["files"], "bytes": diary_files["bytes"]},
        "avatars": {
            "files": avatar_files["files"],
            "bytes": avatar_files["bytes"],
            "active_id": active_avatar,
        },
        "brand": {"files": brand_files["files"], "bytes": brand_files["bytes"]},
        "identity": {"server_id": server_id},
        "accounting": accounting,
        "configs": {"files": config_files},
        "data_dirs": {"dirs": list(_DATA_DIRS)},
        "pg_baseline": baseline,
    }
    write_backup_manifest(output, manifest)
    logger.info("联合备份完成：{}（{} 个本地资产文件）", output,
                filesystem_assets["files"])
    return manifest


def _restore_tree(backup_root: Path, prefix: str, target: Path) -> None:
    source = backup_root / prefix
    if source.is_dir():
        _replace_tree(source, target)


def restore_backup(
    *,
    backup_dir,
    data_root,
    dsn: str,
    schema: str = "public",
    configs_dir=None,
    marker_path=None,
    knowledge_check=None,
) -> dict:
    """恢复到目标环境并对账；失败不写 ``restore-complete.json``。

    上一次恢复留下的 ``restore-complete.json`` 在包校验通过、即将写数据根时才清除：
    校验不过的恢复什么都不动，旧标记仍描述着没动过的数据根；开始写之后再失败，数据根是
    半恢复状态，不会带着旧标记。
    """
    data_root = Path(data_root)
    backup_root = Path(backup_dir)
    marker = Path(marker_path) if marker_path is not None else data_root / RESTORE_MARKER_NAME
    manifest = verify_backup(backup_root)
    target_configs = Path(configs_dir) if configs_dir is not None else (
        data_root / "configs"
    )
    marker.unlink(missing_ok=True)  # 第一次写数据根之前才清除旧的成功标记（见文档字符串）
    data_root.mkdir(parents=True, exist_ok=True)
    target_configs.mkdir(parents=True, exist_ok=True)

    for name in _DATA_DIRS:
        _restore_tree(backup_root, f"{_DATA_DIRS_PREFIX}/{name}", data_root / name)
    _restore_tree(backup_root, "filesystem/assets", data_root / "assets")
    _restore_tree(backup_root, _DIARY_DIR, data_root / _DIARY_DIR)
    _restore_tree(backup_root, "avatars", data_root / "avatars")
    _restore_tree(backup_root, "brand", data_root / "brand")
    restore_accounting_snapshot(
        backup_root / "accounting" / "accounting.db", data_root / "accounting.db")
    identity_source = backup_root / "identity" / "server_identity.json"
    if not identity_source.is_file():
        raise BackupIntegrityError("备份缺服务端身份")
    shutil.copy2(identity_source, data_root / "server_identity.json")

    config_source = backup_root / "configs"
    if config_source.is_dir():
        for path in sorted(config_source.rglob("*")):
            if path.is_file() and not path.is_symlink():
                target = target_configs / path.relative_to(config_source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)

    restore_postgres(dsn, schema, backup_root, manifest)

    active_avatar = str(manifest.get("avatars", {}).get("active_id") or "")
    if active_avatar:
        try:
            from src.companion.avatar_store import AvatarStore

            AvatarStore(data_root / "avatars", target_configs).set_active(active_avatar)
        except Exception as exc:  # noqa: BLE001 — 对账会明确报告形象域失败
            logger.warning("恢复当前形象失败（{}）", type(exc).__name__)

    report = verify_restored(
        backup_dir=backup_root,
        data_root=data_root,
        dsn=dsn,
        schema=schema,
        configs_dir=target_configs,
        manifest=manifest,
        knowledge_check=knowledge_check,
    )
    report["schema"] = schema
    report["backup_server_id"] = str(manifest.get("server_id") or "")
    if report["ok"]:
        _write_json(marker, {
            "ok": True,
            "verified_at": report["verified_at"],
            "server_id": report["server_id"],
            "backup_server_id": report["backup_server_id"],
            "checks": sorted(report["checks"]),
        })
    return report
