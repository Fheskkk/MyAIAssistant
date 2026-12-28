-- 024_remove_default_library.sql —— 退役并移除 default 知识库
--
-- 1) 去掉列级 DEFAULT 'default'（保留 NOT NULL），杜绝漏传 library_id 悄悄落 default；
-- 2) 仅当 knowledge_documents 无任何 library_id='default' 行（不限 status，保护资料与
--    回收条目）时删库行；有残留文档的环境保留库行，由代码层彻底屏蔽。
-- 不改 knowledge_libraries.builtin 的 CHECK 约束（旧备份 CSV 含 builtin='default'，
-- 收紧会让恢复 COPY 失败），回滚旧代码时旧 ensure_builtins 也能把行种回来。
-- 幂等：DROP DEFAULT 重复执行无错；DELETE 无匹配即 0 行变更。
-- 本文件同时登记在 _DATA_MIGRATIONS，供恢复不含 024 的旧备份时重放一次；
-- 分类备份恢复（不重放 _DATA_MIGRATIONS）由 LibraryService.ensure_ready 的
-- delete_empty_default_library 补齐同样的空行删除。

ALTER TABLE knowledge_documents
    ALTER COLUMN library_id DROP DEFAULT;

ALTER TABLE knowledge_document_tombstones
    ALTER COLUMN library_id DROP DEFAULT;

DELETE FROM knowledge_libraries
WHERE library_id = 'default'
  AND NOT EXISTS (
      SELECT 1 FROM knowledge_documents
      WHERE library_id = 'default'
  );
