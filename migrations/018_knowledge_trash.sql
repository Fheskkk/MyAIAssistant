-- 018_knowledge_trash.sql ——统一「最近删除」回收站（资料 / 图库 / 自建知识库）
--
-- 背景：资料删除、图库照片删除与自建知识库删除统一进入「最近删除」，保留
-- N 天（configs/knowledge.yaml 的 knowledge.trash.retention_days，默认 30）。
-- 删除时把原件挪到数据目录 data/knowledge_trash/<library_id>/（保留原文件名），
-- 恢复时挪回可读位置；到期或手动清空才真正删除原件并释放空间。删除进回收站时
-- 写墓碑，恢复时清墓碑，清空/到期后保留墓碑（重建索引/目录同步/旧备份对账都
-- 不得把已删内容复活）。
--
-- 本迁移只做加法 + 一次幂等搬迁：
-- 1) 新增 knowledge_trash_items（回收站条目：文档 / 图库 / 库）与
--    knowledge_trash_files（回收目录里的原件位置、资产引用与移动方式）；
-- 2) 库名唯一索引改为只约束未删除（status <> 'archived'）的非内置库：删库进
--    回收站后允许新建同名库，恢复时重名冲突由服务端返回 409 library_name_conflict；
-- 3) 旧图库最近删除（knowledge_gallery_items.deleted_at IS NOT NULL）搬迁进
--    knowledge_trash_items，补写删除墓碑，随后把 deleted_at 清空——统一回收站
--    表成为唯一的回收状态来源（不再有两套相互竞争的软删除来源）。
--    旧数据原件从未离开 assets，迁移条目的 trash_path 为 NULL；恢复/清空按
--    资产仍存在处理，不丢数据。
--
-- 幂等：所有建表/建索引均 IF NOT EXISTS；搬迁只对 deleted_at 非空的旧行执行，
-- 执行后这些行 deleted_at 已为 NULL，重复应用零变更。
--
-- 回滚：回退代码后新表可原样保留（旧代码不读它们）；新唯一索引定义与旧索引不同，
-- 回退旧代码时若需彻底还原，要先把 knowledge_trash_items 中 item_type='gallery' 的
-- deleted_at 写回 knowledge_gallery_items，再重建旧索引（builtin IS NULL）；已清空/
-- 到期的数据无法通过回退代码恢复。

CREATE TABLE IF NOT EXISTS knowledge_trash_items (
    trash_id TEXT PRIMARY KEY,
    item_type TEXT NOT NULL CHECK (item_type IN ('document', 'gallery', 'library')),
    library_id TEXT NOT NULL,
    -- document / gallery：被删文档的 doc_id；library：NULL（整库一条记录）
    doc_id TEXT,
    -- 原始文件名（library 条目为库名）
    filename TEXT NOT NULL DEFAULT '',
    size BIGINT NOT NULL DEFAULT 0,
    -- document / gallery：原件资产 ID；library：NULL（逐个文件见 knowledge_trash_files）
    asset_id TEXT,
    -- 回收目录 data/knowledge_trash/<library_id>/ 内的相对文件名（library：NULL）
    trash_path TEXT,
    deleted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    -- 附加快照：library_name、previous_status（文档条目）；doc_statuses、ai_access、
    -- description、type、source_kind、document_count（库条目）等
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS knowledge_trash_items_library
    ON knowledge_trash_items(library_id, deleted_at DESC);
CREATE INDEX IF NOT EXISTS knowledge_trash_items_deleted_at
    ON knowledge_trash_items(deleted_at DESC);
CREATE INDEX IF NOT EXISTS knowledge_trash_items_expires_at
    ON knowledge_trash_items(expires_at);
-- 同一个文档只能有一条回收记录（文档条目与图库条目共用 doc_id 命名空间）。
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_trash_items_doc_unique
    ON knowledge_trash_items(doc_id) WHERE doc_id IS NOT NULL;
-- 同一个库在回收站里最多一条整库记录。
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_trash_items_library_unique
    ON knowledge_trash_items(library_id) WHERE item_type = 'library';

CREATE TABLE IF NOT EXISTS knowledge_trash_files (
    file_id TEXT PRIMARY KEY,
    trash_id TEXT NOT NULL
        REFERENCES knowledge_trash_items(trash_id) ON DELETE CASCADE,
    doc_id TEXT,
    library_id TEXT NOT NULL,
    asset_id TEXT,
    ext TEXT NOT NULL DEFAULT '',
    original_filename TEXT NOT NULL DEFAULT '',
    -- 相对 data/knowledge_trash/<library_id>/ 的文件名（不含路径分隔符）
    trash_path TEXT NOT NULL,
    size BIGINT NOT NULL DEFAULT 0,
    -- moved = 原件已从 assets 挪进回收目录；copied = 仍被别处引用，只复制一份
    storage TEXT NOT NULL DEFAULT 'moved' CHECK (storage IN ('moved', 'copied')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS knowledge_trash_files_trash
    ON knowledge_trash_files(trash_id);
CREATE INDEX IF NOT EXISTS knowledge_trash_files_asset
    ON knowledge_trash_files(asset_id) WHERE asset_id IS NOT NULL;

-- ---------------------------------------------------------------- 库名唯一约束
-- 已删除（进回收站 = status 'archived'）的库不再占用名字：用户可以先建同名新库；
-- 恢复整库时若与在用库重名，服务端返回 409 library_name_conflict 且不丢数据。
DROP INDEX IF EXISTS knowledge_libraries_name_unique;
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_libraries_name_unique
    ON knowledge_libraries(name)
    WHERE builtin IS NULL AND status <> 'archived';

-- ---------------------------------------------------------------- 旧图库最近删除搬迁
-- 1) 生成统一回收站条目（保留原 deleted_at；到期时刻按旧默认 30 天换算）。
INSERT INTO knowledge_trash_items(
    trash_id, item_type, library_id, doc_id, filename, size, asset_id,
    trash_path, deleted_at, expires_at, metadata
)
SELECT
    'tr_mig_' || md5(i.doc_id),
    'gallery',
    i.library_id,
    i.doc_id,
    COALESCE(NULLIF(d.filename, ''), i.doc_id),
    COALESCE(d.size, 0),
    i.asset_id,
    NULL,
    i.deleted_at,
    i.deleted_at + interval '30 days',
    jsonb_build_object(
        'migrated_from_gallery_soft_delete', true,
        'previous_status', 'ready',
        'library_name', COALESCE((
            SELECT l.name FROM knowledge_libraries l
            WHERE l.library_id = i.library_id
        ), '')
    )
FROM knowledge_gallery_items i
JOIN knowledge_documents d ON d.doc_id = i.doc_id
WHERE i.deleted_at IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM knowledge_trash_items t WHERE t.doc_id = i.doc_id
  );

-- 2) 补写文档墓碑（旧图库软删除没有写墓碑；防止重建索引/对账复活）。
INSERT INTO knowledge_document_tombstones(
    doc_id, library_id, sha256, scope, reason, deleted_at
)
SELECT
    d.doc_id, d.library_id, d.sha256, d.scope, 'gallery_trashed', i.deleted_at
FROM knowledge_gallery_items i
JOIN knowledge_documents d ON d.doc_id = i.doc_id
WHERE i.deleted_at IS NOT NULL
ON CONFLICT (doc_id) DO NOTHING;

-- 3) 文档状态位统一为 deleted（读面/检索只见 ready，双保险）。
UPDATE knowledge_documents d
SET status = 'deleted'
FROM knowledge_gallery_items i
WHERE i.doc_id = d.doc_id
  AND i.deleted_at IS NOT NULL
  AND d.status <> 'deleted';

-- 4) 清空旧的软删除标记：knowledge_trash_items 成为唯一回收状态来源。
UPDATE knowledge_gallery_items
SET deleted_at = NULL
WHERE deleted_at IS NOT NULL;
