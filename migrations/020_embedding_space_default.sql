-- 020_embedding_space_default.sql ——向量空间默认标记（逐库 embedding 模型选择）
--
-- 背景：逐库绑定向量空间后，知识域可以同时存在多个 active 空间（被知识库
-- 绑定的空间必须可写、可查），旧实现「最新 active 即当前空间」的隐式推断不再
-- 唯一。本迁移给 vector_spaces 增加显式默认标记，并用部分唯一索引保证知识域
-- 至多一个默认空间。
--
-- 语义：
-- 1) is_default = true 且 status = 'active' 的知识域空间即「默认空间」：未显式
--    绑定 embedding_space_id 的知识库继承它（读取仍保留「最近 active」旧回退）；
-- 2) 部分唯一索引保证知识域只有一个默认空间；其他域（conversation 等）不受影响；
-- 3) 回填：升级已有库时，把当前最新的 active 知识空间标为默认（与旧版
--    load_active_space 的取法一致）；没有 active 空间或已有默认时不改动。
--
-- 可重复应用（幂等）：ADD COLUMN IF NOT EXISTS / CREATE UNIQUE INDEX IF NOT EXISTS /
-- 带 NOT EXISTS 的 UPDATE；重复执行不报错、不改变已是默认的空间。
--
-- 回滚：回退代码后 is_default 列与索引可原样保留（旧代码不读该列）。若回退后
-- 要恢复「单 active」旧语义，先把非默认 active 空间改回 ready（见设计文档 §5.4）。

ALTER TABLE vector_spaces
    ADD COLUMN IF NOT EXISTS is_default BOOLEAN NOT NULL DEFAULT false;

CREATE UNIQUE INDEX IF NOT EXISTS vector_spaces_default_knowledge
    ON vector_spaces ((domain)) WHERE is_default AND domain = 'knowledge';

UPDATE vector_spaces SET is_default = true
WHERE space_id = (
    SELECT space_id FROM vector_spaces
    WHERE domain = 'knowledge' AND status = 'active'
    ORDER BY created_at DESC, space_id DESC LIMIT 1
)
AND NOT EXISTS (
    SELECT 1 FROM vector_spaces WHERE domain = 'knowledge' AND is_default
);
