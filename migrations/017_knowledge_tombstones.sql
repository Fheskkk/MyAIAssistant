-- 017_knowledge_tombstones.sql ——知识删除墓碑：删除后重建索引/同步/恢复对账不复活
--
-- 背景：资料/知识库删除后，后台重建、目录同步、日记/摄取对账与备份恢复对账都可能
-- 再次看到旧文档身份。仅靠“行已删除”不足以证明“用户明确删过它”，因此把删除事实
-- 独立记成墓碑（tombstone），让自动写入路径先查墓碑再决定是否落库。
--
-- 语义：
-- 1) 删除资料：同事务写 knowledge_document_tombstones，再硬删文档/版本/切片/向量；
-- 2) 删除知识库：同事务写 knowledge_library_tombstones 与该库全部文档墓碑，再硬删
--    文档与库行；库删除不可恢复（产品决定），不保留“软删可恢复”路径；
-- 3) 自动写入（集合 upsert、目录摄取、重建/同步）遇到墓碑即跳过；用户显式重新上传
--    同一份内容时清除该 doc_id 墓碑（显式动作 ≠ 自动复活）；
-- 4) 读面（列表/详情/检索切片）额外排除墓碑身份，作为坏数据/旧备份恢复后的兜底；
-- 5) 备份恢复：墓碑随 PostgreSQL 一起备份/恢复，恢复对账校验“墓碑中的 doc_id 不得
--    作为 ready 文档出现”。备份包本身是时间点快照，恢复到更早快照会回到那个时刻
--    的数据状态；本迁移保证的是恢复后不会被重建/同步再次索引已删内容。
--
-- 数据影响：只新增两张表，不改既有列/索引；旧数据零回填。回滚：回退代码后两张表
-- 可原样保留（旧代码不读它们），确认不再需要后可手动 DROP。

CREATE TABLE IF NOT EXISTS knowledge_document_tombstones (
    doc_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL DEFAULT 'default',
    sha256 TEXT,
    scope TEXT,
    reason TEXT NOT NULL DEFAULT 'deleted',
    deleted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS knowledge_document_tombstones_library
    ON knowledge_document_tombstones(library_id, deleted_at DESC);
CREATE INDEX IF NOT EXISTS knowledge_document_tombstones_deleted_at
    ON knowledge_document_tombstones(deleted_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_library_tombstones (
    library_id TEXT PRIMARY KEY,
    name TEXT,
    reason TEXT NOT NULL DEFAULT 'deleted',
    deleted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS knowledge_library_tombstones_deleted_at
    ON knowledge_library_tombstones(deleted_at DESC);
