-- 015_knowledge_libraries.sql ——知识库实体化与图库（A9a）
--
-- 只增不改：新表（库实体 / 逐库索引作业 / 图库条目·相册·标签）、新列
-- （knowledge_documents.modality）、内置库种子与旧数据回填。
-- 既有列语义、既有部分唯一索引与既有端点行为均不改动；契约见
-- .agent/docs/notes/design/knowledge-gallery.md 与 .agent/docs/notes/design/knowledge-libraries-architecture.md §4.9。
--
-- 回滚：本迁移只做加法。回退代码后新表与新列可原样保留（旧代码不读它们）；
-- 如需彻底清理，先确认没有图库数据，再手动 DROP 五张新表并 DROP COLUMN modality。

CREATE TABLE IF NOT EXISTS knowledge_libraries (
    library_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'text' CHECK (type IN ('text','image','mixed')),
    builtin TEXT CHECK (builtin IN ('default','diary','gallery')),
    source_kind TEXT NOT NULL DEFAULT 'upload'
        CHECK (source_kind IN ('upload','diary','gallery','directory','chat_upload')),
    embedding_space_id TEXT REFERENCES vector_spaces(space_id),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active','indexing','error','archived')),
    settings JSONB NOT NULL DEFAULT '{}'::jsonb,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    -- A9a 增量：软删除时刻（设计文档 DDL 未列；删库先软删除，原件与索引保留）
    archived_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS knowledge_libraries_status
    ON knowledge_libraries(status, library_id);
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_libraries_name_unique
    ON knowledge_libraries(name)
    WHERE builtin IS NULL;

CREATE TABLE IF NOT EXISTS knowledge_index_jobs (
    job_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL REFERENCES knowledge_libraries(library_id) ON DELETE CASCADE,
    space_id TEXT NOT NULL REFERENCES vector_spaces(space_id),
    mode TEXT NOT NULL CHECK (mode IN ('missing','full')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','ready','failed')),
    processed INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS knowledge_index_jobs_library
    ON knowledge_index_jobs(library_id, created_at DESC);

-- 图库条目是 knowledge_documents 的 1:1 侧表：正文（caption）仍在文档/切片表里，
-- 图库只补「资产引用 + 备注 + 相册 + 标签 + 来源 + 最近删除」。
ALTER TABLE knowledge_documents
    ADD COLUMN IF NOT EXISTS modality TEXT NOT NULL DEFAULT 'text';

CREATE TABLE IF NOT EXISTS knowledge_gallery_albums (
    album_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL DEFAULT 'gallery'
        REFERENCES knowledge_libraries(library_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (library_id, name)
);

CREATE TABLE IF NOT EXISTS knowledge_gallery_tags (
    tag_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL DEFAULT 'gallery'
        REFERENCES knowledge_libraries(library_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (library_id, name)
);

CREATE TABLE IF NOT EXISTS knowledge_gallery_items (
    doc_id TEXT PRIMARY KEY REFERENCES knowledge_documents(doc_id) ON DELETE CASCADE,
    library_id TEXT NOT NULL DEFAULT 'gallery',
    asset_id TEXT NOT NULL,
    album_id TEXT REFERENCES knowledge_gallery_albums(album_id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    source TEXT NOT NULL DEFAULT 'upload',
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (library_id, asset_id)
);

CREATE INDEX IF NOT EXISTS knowledge_gallery_items_live
    ON knowledge_gallery_items(library_id, created_at DESC)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS knowledge_gallery_items_trash
    ON knowledge_gallery_items(library_id, deleted_at DESC)
    WHERE deleted_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS knowledge_gallery_items_album
    ON knowledge_gallery_items(album_id);

CREATE TABLE IF NOT EXISTS knowledge_gallery_item_tags (
    doc_id TEXT NOT NULL
        REFERENCES knowledge_gallery_items(doc_id) ON DELETE CASCADE,
    tag_id TEXT NOT NULL
        REFERENCES knowledge_gallery_tags(tag_id) ON DELETE CASCADE,
    PRIMARY KEY (doc_id, tag_id)
);

CREATE INDEX IF NOT EXISTS knowledge_gallery_item_tags_tag
    ON knowledge_gallery_item_tags(tag_id);

-- ---------------------------------------------------------------- 内置库种子
-- 三行内置库：default（文本/上传）、diary（文本/日记）、gallery（图片/图库）。
-- ON CONFLICT DO NOTHING：重复启动不覆盖用户改过的名称/说明/状态。
INSERT INTO knowledge_libraries(library_id, name, description, type, builtin, source_kind)
VALUES
    ('default', '默认知识库', '聊天上传与未指定库的资料落点', 'text', 'default', 'upload'),
    ('diary', '日记', '日记原文与索引，只能从日记页操作', 'text', 'diary', 'diary'),
    ('gallery', '图库', '收藏、相册导入与上传的图片', 'image', 'gallery', 'gallery')
ON CONFLICT (library_id) DO NOTHING;

-- ---------------------------------------------------------------- 旧数据回填
-- 既有文档里出现过的 library_id 一律补库行（目录库、历史自建库、聊天上传），
-- 名称暂取库标识，来源按 upload；diary 已在种子行里，跳过。
-- 不补授权：新库默认未授权（LibraryAccess.NEW_LIBRARY_AI_ACCESS = false）。
INSERT INTO knowledge_libraries(library_id, name, description, type, builtin, source_kind)
SELECT DISTINCT
    d.library_id,
    d.library_id,
    '由既有资料自动登记',
    'text',
    NULL,
    'upload'
FROM knowledge_documents d
WHERE d.library_id <> 'diary'
  AND d.library_id <> 'default'
ON CONFLICT (library_id) DO NOTHING;
