"""knowledge/gallery/store.py ——图库条目/相册/标签/最近删除的 PostgreSQL 读写面。

我是：``knowledge_gallery_items`` / ``_albums`` / ``_tags`` / ``_item_tags`` 四张表
与图库相关 ``knowledge_documents`` 状态位的唯一 SQL 落点。
我不是：看图转写、切块与向量（``knowledge.writes``）、库类型判决（``catalog.service``）。

图库条目 = ``knowledge_documents`` 行（``modality='image'``，正文是备注 ``note``）
+ 本模块的 1:1 侧表；原件只存 ``asset_id`` 引用，不复制字节。
"""

from __future__ import annotations

import re
import secrets

from src.common.library import GALLERY_LIBRARY_ID

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def new_id(prefix: str) -> str:
    """图库条目/相册/标签的业务 ID（``alb_``/``tag_``/``kjob_`` 同风格）。"""
    return f"{prefix}_{secrets.token_hex(6)}"


def normalize_names(values) -> list[str]:
    """标签名归一：字符串（逗号/顿号分隔）或列表 → 去空白、去重、保序。"""
    if values is None:
        return []
    if isinstance(values, str):
        parts = re.split(r"[,，、;；]", values)
    else:
        try:
            parts = [str(item) for item in values]
        except TypeError:
            return []
    out: list[str] = []
    for part in parts:
        text = str(part or "").strip()
        if text and text not in out:
            out.append(text)
    return out

# 图库条目的检索正文即备注（i.note）；画面描述（caption）链路已下线（2026-12-27）。
_ITEM_COLUMNS = """
    i.doc_id, i.library_id, i.asset_id, i.album_id, a.name AS album_name,
    i.title, i.note, i.width, i.height, i.source, i.deleted_at,
    i.created_at, i.updated_at,
    d.filename, d.size, d.sha256, d.status
"""

_ITEM_FROM = """
    knowledge_gallery_items i
    JOIN knowledge_documents d ON d.doc_id = i.doc_id
    LEFT JOIN knowledge_gallery_albums a ON a.album_id = i.album_id
"""

_ITEM_SELECT = f"SELECT {_ITEM_COLUMNS} FROM {_ITEM_FROM}"

# 搜索相关度：命中字段优先级 标题 > 标签 > 备注 > 文件名（数字越小越靠前）。
# 与 match_rank() 保持同一顺序；改优先级时两处一起改。
MATCH_FIELD_BY_RANK = {
    1: "title", 2: "tag", 3: "note", 4: "file",
}
MATCH_RANK_BY_FIELD = {
    "title": 1, "tag": 2, "note": 3, "file": 4,
}

# LIKE/ILIKE 字面量转义：用字符 ``!`` 作 ESCAPE，用户输入里的 % _ \ 都按字面匹配
# （反斜杠在 ESCAPE '!' 下不具特殊含义，无需单独处理）。
_LIKE_ESCAPE = "!"
_MAX_FETCH_LIMIT = 201  # service 取 size+1 作下一页哨兵；上限 200 页时也不能截掉它


def _like_pattern(text: str) -> str:
    escaped = (str(text or "")
               .replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
               .replace("%", f"{_LIKE_ESCAPE}%")
               .replace("_", f"{_LIKE_ESCAPE}_"))
    return f"%{escaped}%"


_SEARCH_RANK_SQL = f"""CASE
        WHEN i.title ILIKE %(like)s ESCAPE '{_LIKE_ESCAPE}' THEN 1
        WHEN EXISTS (SELECT 1 FROM knowledge_gallery_item_tags it
                     JOIN knowledge_gallery_tags t ON t.tag_id = it.tag_id
                     WHERE it.doc_id = i.doc_id
                       AND t.name ILIKE %(like)s ESCAPE '{_LIKE_ESCAPE}') THEN 2
        WHEN i.note ILIKE %(like)s ESCAPE '{_LIKE_ESCAPE}' THEN 3
        WHEN d.filename ILIKE %(like)s ESCAPE '{_LIKE_ESCAPE}' THEN 4
        ELSE 5
    END"""

_ITEM_KEYS = (
    "doc_id", "library_id", "asset_id", "album_id", "album_name", "title", "note",
    "width", "height", "source", "deleted_at", "created_at", "updated_at",
    "filename", "size", "sha256", "status",
)


def _match_text(value) -> str:
    # SQL ILIKE 是逐字符大小写不敏感（不做 casefold 膨胀）；测试替身同口径用 lower()。
    return str(value or "").lower()


def match_rank(item: dict, needle: str) -> int | None:
    """命中字段优先级（1..4）；无命中返回 ``None``。与 SQL ``_SEARCH_RANK_SQL`` 同序。

    供测试替身使用（生产排序在 SQL 里完成）：标题 > 标签 > 备注 > 文件名。
    """
    text = _match_text(needle)
    if not text:
        return None
    if text in _match_text(item.get("title")):
        return 1
    for tag in item.get("tags") or []:
        name = tag.get("name") if isinstance(tag, dict) else tag
        if text in _match_text(name):
            return 2
    if text in _match_text(item.get("note")):
        return 3
    if text in _match_text(item.get("filename")):
        return 4
    return None


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _item(row, tags=None) -> dict:
    item = dict(zip(_ITEM_KEYS, row))
    for key in ("deleted_at", "created_at", "updated_at"):
        item[key] = _iso(item.get(key))
    item["modality"] = "image"
    item["url"] = f"/assets/{item['asset_id']}" if item.get("asset_id") else None
    item["tags"] = list(tags or [])
    item["size"] = int(item.get("size") or 0)
    return item


def _album(row) -> dict:
    return {
        "album_id": str(row[0]),
        "library_id": str(row[1] or GALLERY_LIBRARY_ID),
        "name": str(row[2]),
        "sort_order": int(row[3] or 0),
        "item_count": int(row[4] or 0),
        "created_at": _iso(row[5]),
        "updated_at": _iso(row[6]),
    }


def _tag(row) -> dict:
    return {
        "tag_id": str(row[0]),
        "library_id": str(row[1] or GALLERY_LIBRARY_ID),
        "name": str(row[2]),
        "item_count": int(row[3] or 0),
        "created_at": _iso(row[4]),
    }


class GalleryStore:
    """图库四表的 PG 读写（无业务判决、无 caption）。"""

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        self.dsn = dsn
        self.schema = schema

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(f'SET search_path TO "{self.schema}"')
        return conn

    # ------------------------------------------------------------- 相册

    def list_albums(self, library_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.album_id, a.library_id, a.name, a.sort_order,
                       (SELECT count(*) FROM knowledge_gallery_items i
                        JOIN knowledge_documents d ON d.doc_id = i.doc_id
                        WHERE i.album_id = a.album_id AND i.deleted_at IS NULL
                          AND d.status <> 'deleted'),
                       a.created_at, a.updated_at
                FROM knowledge_gallery_albums a
                WHERE a.library_id = %s
                ORDER BY a.sort_order, a.name
                """,
                (str(library_id),),
            ).fetchall()
        return [_album(row) for row in rows]

    def get_album(self, library_id: str, album_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT a.album_id, a.library_id, a.name, a.sort_order,
                       (SELECT count(*) FROM knowledge_gallery_items i
                        JOIN knowledge_documents d ON d.doc_id = i.doc_id
                        WHERE i.album_id = a.album_id AND i.deleted_at IS NULL
                          AND d.status <> 'deleted'),
                       a.created_at, a.updated_at
                FROM knowledge_gallery_albums a
                WHERE a.library_id = %s AND a.album_id = %s
                """,
                (str(library_id), str(album_id)),
            ).fetchone()
        return _album(row) if row is not None else None

    def create_album(self, library_id: str, album_id: str, name: str,
                     sort_order: int = 0) -> dict:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO knowledge_gallery_albums(
                    album_id, library_id, name, sort_order
                ) VALUES (%s, %s, %s, %s)
                """,
                (album_id, str(library_id), name, int(sort_order)),
            )
        return self.get_album(library_id, album_id) or {}

    def update_album(self, library_id: str, album_id: str, fields: dict) -> dict | None:
        assignments = [f"{key} = %s" for key in fields]
        params = list(fields.values()) + [str(library_id), str(album_id)]
        assignments.append("updated_at = now()")
        with self._connect() as conn:
            conn.execute(
                f"UPDATE knowledge_gallery_albums SET {', '.join(assignments)} "
                "WHERE library_id = %s AND album_id = %s",
                tuple(params),
            )
        return self.get_album(library_id, album_id)

    def delete_album(self, library_id: str, album_id: str) -> int:
        """删相册：条目回到「未整理」（``album_id = NULL``），不删图。"""
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT album_id FROM knowledge_gallery_albums "
                    "WHERE library_id = %s AND album_id = %s",
                    (str(library_id), str(album_id)),
                ).fetchone()
                if row is None:
                    return -1
                unfiled = conn.execute(
                    "UPDATE knowledge_gallery_items SET album_id = NULL, updated_at = now() "
                    "WHERE library_id = %s AND album_id = %s RETURNING doc_id",
                    (str(library_id), str(album_id)),
                ).fetchall()
                conn.execute(
                    "DELETE FROM knowledge_gallery_albums "
                    "WHERE library_id = %s AND album_id = %s",
                    (str(library_id), str(album_id)),
                )
        return len(unfiled)

    # ------------------------------------------------------------- 标签

    def list_tags(self, library_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.tag_id, t.library_id, t.name,
                       (SELECT count(*) FROM knowledge_gallery_item_tags it
                        JOIN knowledge_gallery_items i ON i.doc_id = it.doc_id
                        JOIN knowledge_documents d ON d.doc_id = i.doc_id
                        WHERE it.tag_id = t.tag_id AND i.deleted_at IS NULL
                          AND d.status <> 'deleted'),
                       t.created_at
                FROM knowledge_gallery_tags t
                WHERE t.library_id = %s
                ORDER BY t.name
                """,
                (str(library_id),),
            ).fetchall()
        return [_tag(row) for row in rows]

    def get_tag(self, library_id: str, tag_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT t.tag_id, t.library_id, t.name,
                       (SELECT count(*) FROM knowledge_gallery_item_tags it
                        JOIN knowledge_gallery_items i ON i.doc_id = it.doc_id
                        JOIN knowledge_documents d ON d.doc_id = i.doc_id
                        WHERE it.tag_id = t.tag_id AND i.deleted_at IS NULL
                          AND d.status <> 'deleted'),
                       t.created_at
                FROM knowledge_gallery_tags t
                WHERE t.library_id = %s AND t.tag_id = %s
                """,
                (str(library_id), str(tag_id)),
            ).fetchone()
        return _tag(row) if row is not None else None

    def create_tag(self, library_id: str, tag_id: str, name: str) -> dict:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO knowledge_gallery_tags(tag_id, library_id, name) "
                "VALUES (%s, %s, %s)",
                (tag_id, str(library_id), name),
            )
        return self.get_tag(library_id, tag_id) or {}

    def rename_tag(self, library_id: str, tag_id: str, name: str) -> dict | None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE knowledge_gallery_tags SET name = %s "
                "WHERE library_id = %s AND tag_id = %s",
                (name, str(library_id), str(tag_id)),
            )
        return self.get_tag(library_id, tag_id)

    def delete_tag(self, library_id: str, tag_id: str) -> int:
        with self._connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT tag_id FROM knowledge_gallery_tags "
                    "WHERE library_id = %s AND tag_id = %s",
                    (str(library_id), str(tag_id)),
                ).fetchone()
                if row is None:
                    return -1
                unbound = conn.execute(
                    "SELECT doc_id FROM knowledge_gallery_item_tags WHERE tag_id = %s",
                    (str(tag_id),),
                ).fetchall()
                conn.execute(
                    "DELETE FROM knowledge_gallery_tags "
                    "WHERE library_id = %s AND tag_id = %s",
                    (str(library_id), str(tag_id)),
                )
        return len(unbound)

    def resolve_tags(self, library_id: str, names: list[str]) -> list[dict]:
        """按名称取标签；不存在的就地创建（图库条目的标签是自由文本）。"""
        wanted = normalize_names(names)
        if not wanted:
            return []
        existing = {row["name"]: row for row in self.list_tags(library_id)}
        out = []
        for name in wanted:
            found = existing.get(name)
            if found is None:
                found = self.create_tag(library_id, new_id("tag"), name)
            out.append(found)
        return out

    # ------------------------------------------------------------- 条目

    def insert_item(self, conn, *, doc_id: str, library_id: str, asset_id: str,
                    title: str, note: str, width: int | None, height: int | None,
                    source: str, album_id: str | None) -> None:
        conn.execute(
            """
            INSERT INTO knowledge_gallery_items(
                doc_id, library_id, asset_id, album_id, title, note,
                width, height, source
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (doc_id, str(library_id), asset_id, album_id, title, note,
             width, height, source),
        )

    def set_item_tags(self, conn, doc_id: str, tag_ids: list[str]) -> None:
        conn.execute(
            "DELETE FROM knowledge_gallery_item_tags WHERE doc_id = %s", (doc_id,))
        for tag_id in dict.fromkeys(str(item) for item in tag_ids):
            conn.execute(
                "INSERT INTO knowledge_gallery_item_tags(doc_id, tag_id) "
                "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (doc_id, tag_id),
            )

    def find_doc_by_sha(self, library_id: str, sha256: str) -> dict | None:
        """按库 + 内容 sha256 查文档行（含 deleted 状态），供重传恢复判定。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT doc_id, library_id, status FROM knowledge_documents "
                "WHERE library_id = %s AND sha256 = %s",
                (str(library_id), str(sha256)),
            ).fetchone()
        if row is None:
            return None
        return {"doc_id": row[0], "library_id": row[1], "status": row[2]}

    def get_item(self, library_id: str, doc_id: str, *,
                 include_deleted: bool = False) -> dict | None:
        sql = _ITEM_SELECT + " WHERE i.library_id = %s AND i.doc_id = %s"
        if not include_deleted:
            sql += " AND d.status <> 'deleted'"
        with self._connect() as conn:
            row = conn.execute(sql, (str(library_id), str(doc_id))).fetchone()
            if row is None:
                return None
            tags = self._tags_for(conn, [str(doc_id)]).get(str(doc_id), [])
        return _item(row, tags)

    def item_by_doc(self, doc_id: str, *,
                    include_deleted: bool = False) -> dict | None:
        """按全局唯一的 ``doc_id`` 定位图库条目（默认只在架条目；调用方负责库授权判定）。"""
        sql = _ITEM_SELECT + " WHERE i.doc_id = %s"
        if not include_deleted:
            sql += " AND i.deleted_at IS NULL AND d.status <> 'deleted'"
        with self._connect() as conn:
            row = conn.execute(sql, (str(doc_id),)).fetchone()
            if row is None:
                return None
            tags = self._tags_for(conn, [str(doc_id)]).get(str(doc_id), [])
        return _item(row, tags)

    def items_by_asset(self, asset_id: str, *,
                       include_deleted: bool = False) -> list[dict]:
        """按原图 ``asset_id`` 查图库条目（默认只在架条目，按入库时间倒序）。"""
        sql = _ITEM_SELECT + " WHERE i.asset_id = %s"
        if not include_deleted:
            sql += " AND i.deleted_at IS NULL AND d.status <> 'deleted'"
        sql += " ORDER BY i.created_at DESC, i.doc_id DESC"
        with self._connect() as conn:
            rows = conn.execute(sql, (str(asset_id),)).fetchall()
            tag_map = self._tags_for(conn, [str(r[0]) for r in rows]) if rows else {}
        return [_item(row, tag_map.get(str(row[0]), [])) for row in rows]

    @staticmethod
    def _library_items_filter(*, library_ids, album_id=None, tag=None,
                              query=None, has_note=None) -> tuple[list[str], dict]:
        ids = sorted({str(item) for item in library_ids or [] if str(item or "").strip()})
        clauses = ["i.library_id = ANY(%(libs)s)", "i.deleted_at IS NULL",
                   "d.status <> 'deleted'"]
        params: dict = {"libs": ids}
        if album_id:
            clauses.append("i.album_id = %(album)s")
            params["album"] = str(album_id)
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM knowledge_gallery_item_tags it "
                "JOIN knowledge_gallery_tags t ON t.tag_id = it.tag_id "
                "WHERE it.doc_id = i.doc_id AND t.name = %(tag)s)")
            params["tag"] = str(tag)
        if has_note is True:
            clauses.append("btrim(i.note) <> ''")
        elif has_note is False:
            clauses.append("btrim(i.note) = ''")
        text = str(query or "").strip()
        if text:
            esc = _LIKE_ESCAPE
            clauses.append(
                f"(i.note ILIKE %(like)s ESCAPE '{esc}' "
                f"OR i.title ILIKE %(like)s ESCAPE '{esc}' "
                f"OR d.filename ILIKE %(like)s ESCAPE '{esc}' "
                "OR EXISTS (SELECT 1 FROM knowledge_gallery_item_tags it "
                "           JOIN knowledge_gallery_tags t ON t.tag_id = it.tag_id "
                "           WHERE it.doc_id = i.doc_id "
                f"             AND t.name ILIKE %(like)s ESCAPE '{esc}'))")
            params["like"] = _like_pattern(text)
        return clauses, params

    def list_items_in_libraries(self, library_ids, *,
                                album_id: str | None = None, tag: str | None = None,
                                query: str | None = None,
                                has_note: bool | None = None,
                                limit: int = 50, before=None) -> list[dict]:
        """在指定库集合内列出在架图库条目（供 AI 列表工具；排序/游标同 ``list_items``）。"""
        clauses, params = self._library_items_filter(
            library_ids=library_ids, album_id=album_id, tag=tag,
            query=query, has_note=has_note)
        if not params["libs"]:
            return []
        if before:
            clauses.append("(i.created_at, i.doc_id) < (%(bts)s, %(bid)s)")
            params["bts"], params["bid"] = before
        params["limit"] = max(1, min(int(limit), _MAX_FETCH_LIMIT))
        with self._connect() as conn:
            rows = conn.execute(
                _ITEM_SELECT + " WHERE " + " AND ".join(clauses)
                + " ORDER BY i.created_at DESC, i.doc_id DESC LIMIT %(limit)s",
                params,
            ).fetchall()
            tag_map = self._tags_for(conn, [str(row[0]) for row in rows]) if rows else {}
        return [_item(row, tag_map.get(str(row[0]), [])) for row in rows]

    def count_items_in_libraries(self, library_ids, *,
                                 album_id: str | None = None, tag: str | None = None,
                                 query: str | None = None,
                                 has_note: bool | None = None) -> int:
        """与 ``list_items_in_libraries`` 同过滤条件的在架条目总数（供 AI 列表汇报命中总数）。"""
        clauses, params = self._library_items_filter(
            library_ids=library_ids, album_id=album_id, tag=tag,
            query=query, has_note=has_note)
        if not params["libs"]:
            return 0
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT count(*) FROM {_ITEM_FROM} WHERE " + " AND ".join(clauses),
                params,
            ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def list_note_index_mismatches(self, chunk_profile: str) -> list[dict]:
        """在架图库中「最新版本正文 != 当前备注」「非空备注缺当前口径切片」的条目
        （启动对齐用；切片口径变化或超长限制收紧后自动按新口径重建）。"""
        sql = """
            SELECT i.doc_id, i.library_id, i.note, i.title, i.asset_id, d.filename
            FROM knowledge_gallery_items i
            JOIN knowledge_documents d ON d.doc_id = i.doc_id
            LEFT JOIN LATERAL (
                SELECT v.version, v.text
                FROM knowledge_document_versions v
                WHERE v.doc_id = i.doc_id
                ORDER BY v.version DESC LIMIT 1
            ) v ON true
            WHERE i.deleted_at IS NULL AND d.status = 'ready'
              AND NOT EXISTS (
                  SELECT 1 FROM knowledge_trash_items t WHERE t.doc_id = i.doc_id
              )
              AND (
                  v.version IS NULL
                  OR v.text IS DISTINCT FROM i.note
                  OR (
                      btrim(i.note) <> '' AND NOT EXISTS (
                          SELECT 1 FROM knowledge_chunks c
                          WHERE c.doc_id = i.doc_id AND c.version = v.version
                            AND c.metadata->>'chunk_profile' = %s
                      )
                  )
              )
            ORDER BY i.library_id, i.doc_id
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (str(chunk_profile),)).fetchall()
        return [
            {
                "doc_id": str(row[0]), "library_id": str(row[1]),
                "note": str(row[2] or ""), "title": str(row[3] or ""),
                "asset_id": str(row[4] or ""), "filename": str(row[5] or ""),
            }
            for row in rows
        ]

    @staticmethod
    def _filters(library_id: str, *, album_id: str | None = None,
                 unfiled: bool = False, tag: str | None = None,
                 query: str | None = None, deleted: bool = False
                 ) -> tuple[list[str], dict]:
        """列表/搜索共用的 WHERE 子句与参数（``unfiled`` = 不属于任何相册）。

        live 面同时排除旧软删除标记（历史数据兜底）与统一回收站里的文档
        （``status='deleted'`` + 墓碑）；``deleted=True`` 只按统一回收站条目判断。
        """
        clauses = ["i.library_id = %(lib)s"]
        params: dict = {"lib": str(library_id)}
        if deleted:
            clauses.append(
                "EXISTS (SELECT 1 FROM knowledge_trash_items t "
                "WHERE t.doc_id = i.doc_id "
                "AND t.item_type IN ('document', 'gallery'))")
        else:
            clauses.append("i.deleted_at IS NULL")
            clauses.append("d.status <> 'deleted'")
        if unfiled:
            clauses.append("i.album_id IS NULL")
        elif album_id:
            clauses.append("i.album_id = %(album)s")
            params["album"] = str(album_id)
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM knowledge_gallery_item_tags it "
                "JOIN knowledge_gallery_tags t ON t.tag_id = it.tag_id "
                "WHERE it.doc_id = i.doc_id AND t.name = %(tag)s)")
            params["tag"] = str(tag)
        text = str(query or "").strip()
        if text:
            esc = _LIKE_ESCAPE
            clauses.append(
                f"(i.note ILIKE %(like)s ESCAPE '{esc}' "
                f"OR i.title ILIKE %(like)s ESCAPE '{esc}' "
                f"OR d.filename ILIKE %(like)s ESCAPE '{esc}' "
                "OR EXISTS (SELECT 1 FROM knowledge_gallery_item_tags it "
                "           JOIN knowledge_gallery_tags t ON t.tag_id = it.tag_id "
                "           WHERE it.doc_id = i.doc_id "
                f"             AND t.name ILIKE %(like)s ESCAPE '{esc}'))")
            params["like"] = _like_pattern(text)
        return clauses, params

    def list_items(self, library_id: str, *, album_id: str | None = None,
                   unfiled: bool = False, tag: str | None = None,
                   query: str | None = None, limit: int = 50, before=None,
                   deleted: bool = False) -> list[dict]:
        """条目列表（``deleted=True`` = 最近删除；否则只在架上的图）。"""
        clauses, params = self._filters(
            library_id, album_id=album_id, unfiled=unfiled, tag=tag,
            query=query, deleted=deleted)
        if before:
            clauses.append("(i.created_at, i.doc_id) < (%(bts)s, %(bid)s)")
            params["bts"], params["bid"] = before
        order = (
            "ORDER BY (SELECT t.deleted_at FROM knowledge_trash_items t "
            "WHERE t.doc_id = i.doc_id) DESC, i.doc_id DESC" if deleted
            else "ORDER BY i.created_at DESC, i.doc_id DESC"
        )
        params["limit"] = max(1, min(int(limit), _MAX_FETCH_LIMIT))
        with self._connect() as conn:
            rows = conn.execute(
                _ITEM_SELECT + " WHERE " + " AND ".join(clauses)
                + f" {order} LIMIT %(limit)s",
                params,
            ).fetchall()
            tag_map = self._tags_for(conn, [str(row[0]) for row in rows])
        return [_item(row, tag_map.get(str(row[0]), [])) for row in rows]

    def search_items(self, library_id: str, query: str, *, album_id: str | None = None,
                     unfiled: bool = False, tag: str | None = None,
                     limit: int = 50, before=None) -> tuple[list[dict], int]:
        """按相关度排序的搜索页：``(当前页条目, 命中总数)``。

        相关度 = 命中字段优先级（1 标题 / 2 标签 / 3 备注 / 4 文件名），
        同分按 ``created_at DESC, doc_id DESC``；``before=(rank, ts, doc_id)`` 是上一页
        末尾的完整排序键，翻页不重不漏。每条结果带 ``match`` 字段（实际命中字段）。
        """
        text = str(query or "").strip()
        if not text:
            return [], 0
        clauses, base_params = self._filters(
            library_id, album_id=album_id, unfiled=unfiled, tag=tag, query=text)
        base = f"FROM {_ITEM_FROM} WHERE " + " AND ".join(clauses)
        page_clauses: list[str] = []
        page_params = dict(base_params)
        if before is not None:
            rank, ts, doc_id = before
            page_clauses.append(
                "(match_rank > %(rank)s OR (match_rank = %(rank)s "
                "AND (created_at, doc_id) < (%(bts)s, %(bid)s)))")
            page_params["rank"] = int(rank)
            page_params["bts"], page_params["bid"] = ts, doc_id
        page_where = (" WHERE " + " AND ".join(page_clauses)) if page_clauses else ""
        page_params["limit"] = max(1, min(int(limit), _MAX_FETCH_LIMIT))
        sql = (
            f"WITH matched AS (SELECT {_ITEM_COLUMNS}, {_SEARCH_RANK_SQL} AS match_rank "
            f"{base}) "
            f"SELECT * FROM matched{page_where} "
            "ORDER BY match_rank ASC, created_at DESC, doc_id DESC LIMIT %(limit)s"
        )
        with self._connect() as conn:
            total_row = conn.execute(f"SELECT count(*) {base}", base_params).fetchone()
            rows = conn.execute(sql, page_params).fetchall()
            tag_map = self._tags_for(conn, [str(row[0]) for row in rows])
        total = int(total_row[0] or 0) if total_row is not None else 0
        items = []
        for row in rows:
            item = _item(row, tag_map.get(str(row[0]), []))
            rank = int(row[len(_ITEM_KEYS)]) if len(row) > len(_ITEM_KEYS) else 5
            # rank 1..4 一一对应命中字段；5 仅是不可达的兜底（WHERE 至少命中一项）
            item["match"] = MATCH_FIELD_BY_RANK.get(rank, "file")
            items.append(item)
        return items, total

    def _tags_for(self, conn, doc_ids: list[str]) -> dict[str, list[dict]]:
        if not doc_ids:
            return {}
        rows = conn.execute(
            """
            SELECT it.doc_id, t.tag_id, t.name
            FROM knowledge_gallery_item_tags it
            JOIN knowledge_gallery_tags t ON t.tag_id = it.tag_id
            WHERE it.doc_id = ANY(%s)
            ORDER BY t.name
            """,
            (list(doc_ids),),
        ).fetchall()
        out: dict[str, list[dict]] = {}
        for doc_id, tag_id, name in rows:
            out.setdefault(str(doc_id), []).append(
                {"tag_id": str(tag_id), "name": str(name)})
        return out

    def update_item(self, library_id: str, doc_id: str, fields: dict, *,
                    conn=None) -> None:
        """更新条目侧表字段；传入 ``conn`` 时加入调用方事务，不另开连接提交。"""
        if not fields:
            return
        if conn is not None:
            self._update_item_on_conn(conn, library_id, doc_id, fields)
            return
        with self._connect() as own_conn:
            with own_conn.transaction():
                self._update_item_on_conn(own_conn, library_id, doc_id, fields)

    @staticmethod
    def _update_item_on_conn(conn, library_id: str, doc_id: str, fields: dict) -> None:
        assignments = [f"{key} = %s" for key in fields]
        assignments.append("updated_at = now()")
        params = list(fields.values()) + [str(library_id), str(doc_id)]
        conn.execute(
            f"UPDATE knowledge_gallery_items SET {', '.join(assignments)} "
            "WHERE library_id = %s AND doc_id = %s",
            tuple(params),
        )
        if "title" in fields:
            conn.execute(
                "UPDATE knowledge_documents SET filename = %s WHERE doc_id = %s",
                (fields["title"] or "未命名图片", str(doc_id)),
            )

    # ------------------------------------------------------------- 统计

    def storage(self, library_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE((
                        SELECT count(*) FROM knowledge_gallery_items i
                        JOIN knowledge_documents d ON d.doc_id = i.doc_id
                        WHERE i.library_id = %(lib)s AND i.deleted_at IS NULL
                          AND d.status <> 'deleted'
                    ), 0),
                    COALESCE((
                        SELECT sum(d.size) FROM knowledge_gallery_items i
                        JOIN knowledge_documents d ON d.doc_id = i.doc_id
                        WHERE i.library_id = %(lib)s AND i.deleted_at IS NULL
                          AND d.status <> 'deleted'
                    ), 0),
                    COALESCE((
                        SELECT count(*) FROM knowledge_trash_items t
                        JOIN knowledge_documents d ON d.doc_id = t.doc_id
                        WHERE t.library_id = %(lib)s
                          AND t.item_type IN ('document', 'gallery')
                    ), 0),
                    COALESCE((
                        SELECT sum(d.size) FROM knowledge_trash_items t
                        JOIN knowledge_documents d ON d.doc_id = t.doc_id
                        WHERE t.library_id = %(lib)s
                          AND t.item_type IN ('document', 'gallery')
                    ), 0)
                """,
                {"lib": str(library_id)},
            ).fetchone()
            albums = conn.execute(
                """
                SELECT a.album_id, a.name,
                       (SELECT count(*) FROM knowledge_gallery_items i
                        JOIN knowledge_documents d ON d.doc_id = i.doc_id
                        WHERE i.album_id = a.album_id AND i.deleted_at IS NULL
                          AND d.status <> 'deleted'),
                       COALESCE((SELECT sum(d.size) FROM knowledge_gallery_items i
                                 JOIN knowledge_documents d ON d.doc_id = i.doc_id
                                 WHERE i.album_id = a.album_id
                                   AND i.deleted_at IS NULL
                                   AND d.status <> 'deleted'), 0)
                FROM knowledge_gallery_albums a
                WHERE a.library_id = %s
                ORDER BY a.sort_order, a.name
                """,
                (str(library_id),),
            ).fetchall()
            unfiled = conn.execute(
                """
                SELECT count(*), COALESCE(sum(d.size), 0)
                FROM knowledge_gallery_items i
                JOIN knowledge_documents d ON d.doc_id = i.doc_id
                WHERE i.library_id = %s AND i.album_id IS NULL
                  AND i.deleted_at IS NULL AND d.status <> 'deleted'
                """,
                (str(library_id),),
            ).fetchone()
        return {
            "items": int(row[0] or 0),
            "bytes": int(row[1] or 0),
            "trash_items": int(row[2] or 0),
            "trash_bytes": int(row[3] or 0),
            "albums": [
                {"album_id": str(a[0]), "name": str(a[1]),
                 "items": int(a[2] or 0), "bytes": int(a[3] or 0)}
                for a in albums
            ],
            "unfiled": {
                "items": int(unfiled[0] or 0) if unfiled else 0,
                "bytes": int(unfiled[1] or 0) if unfiled else 0,
            },
        }

    def count_live(self, library_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT count(*) FROM knowledge_gallery_items i
                JOIN knowledge_documents d ON d.doc_id = i.doc_id
                WHERE i.library_id = %s AND i.deleted_at IS NULL
                  AND d.status <> 'deleted'
                """,
                (str(library_id),),
            ).fetchone()
        return int(row[0] or 0) if row is not None else 0


def library_of(row: dict | None) -> str:
    return str((row or {}).get("library_id") or "")


__all__ = ["GalleryStore", "library_of"]
