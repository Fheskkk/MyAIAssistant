-- 020_knowledge_session_scope_merge.sql —— 遗留会话临时资料并入普通资料
--
-- 单时间线下没有「会话结束」，也不再创建 session 作用域的资料：临时资料作用域
-- 与 promote 入口一并下线。历史 knowledge_documents 里 scope='session' 的行按
-- 普通资料处理——归为 permanent 并清空 session_id（不删除任何行、不动已晋升的
-- permanent 文档与原件）；遗留 chunk metadata 里的 session:<sid> 作用域同步归为
-- permanent。幂等：重复执行没有匹配行即为空操作。

UPDATE knowledge_chunks
   SET metadata = (metadata - 'session_id') || '{"scope":"permanent"}'::jsonb
 WHERE metadata->>'scope' LIKE 'session:%';

UPDATE knowledge_chunk_vectors
   SET metadata = (metadata - 'session_id') || '{"scope":"permanent"}'::jsonb
 WHERE metadata->>'scope' LIKE 'session:%';

UPDATE knowledge_documents
   SET scope = 'permanent',
       session_id = NULL
 WHERE scope = 'session';
