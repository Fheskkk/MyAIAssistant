-- 对话原文库
--
-- 消息事件（events 表）是权威原文，本文件的表只是派生检索索引：任何时候都可以
-- 清空（DELETE，同一事务内连位点一起归零）后由 events 按 seq 重新追平，不保存摘要、
-- 事件提取或改写内容。不要用 TRUNCATE：它不受 MVCC 保护，与在线联合备份的单快照
-- 并发时，备份会读到空的 chunk 表和旧位点，恢复后旧历史永远不会重新索引。
--
-- 1. conversation_chunks：一条可见消息切成一到多个原文片段；chunk_index = 0 的行
--    就是可见消息时间线（每条入库消息必有第 0 段），时间线顺序只按 events.seq。
-- 2. conversation_chunk_vectors：按向量空间（vector_spaces.domain = 'conversation'）
--    保存片段向量；片段被删除时向量随之级联删除。embedding 不带维度，维度由空间声明。
-- 3. conversation_index_state：索引位点，name = 'cursor' 行的 seq 是已切块的最后
--    一条消息事件的 seq（被摄取范围排除的消息同样推进位点）。
-- 4. conversation_vector_rejects：embedding 服务对某个片段的确定性拒收（如内容审核
--    400）。按向量空间记录，只存错误码或类别，不存原文；有拒收记录的片段不再列入
--    缺向量，也不再向服务重试。片段删除、空间退役或索引重建时一并清除。

CREATE TABLE IF NOT EXISTS conversation_chunks (
    event_id TEXT NOT NULL REFERENCES events(event_id),
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    seq BIGINT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    ts TIMESTAMPTZ NOT NULL,
    ts_text TEXT NOT NULL,
    text TEXT NOT NULL,
    indexed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, chunk_index)
);

-- 关键词语料增量读取与按位点追平：(seq, chunk_index) 升序。
CREATE INDEX IF NOT EXISTS conversation_chunks_seq
    ON conversation_chunks(seq, chunk_index);

-- 可见消息时间线：前后相邻消息、区间计数只看第 0 段。
CREATE INDEX IF NOT EXISTS conversation_chunks_timeline
    ON conversation_chunks(seq)
    WHERE chunk_index = 0;

CREATE TABLE IF NOT EXISTS conversation_chunk_vectors (
    space_id TEXT NOT NULL REFERENCES vector_spaces(space_id),
    event_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    embedding vector NOT NULL,
    PRIMARY KEY (space_id, event_id, chunk_index),
    FOREIGN KEY (event_id, chunk_index)
        REFERENCES conversation_chunks(event_id, chunk_index) ON DELETE CASCADE
);

-- 片段删除时级联清理向量用：主键以 space_id 开头，按 (event_id, chunk_index) 反查需要独立索引。
CREATE INDEX IF NOT EXISTS conversation_chunk_vectors_chunk
    ON conversation_chunk_vectors(event_id, chunk_index);

CREATE TABLE IF NOT EXISTS conversation_index_state (
    name TEXT PRIMARY KEY,
    seq BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS conversation_vector_rejects (
    space_id TEXT NOT NULL REFERENCES vector_spaces(space_id),
    event_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    reason TEXT NOT NULL,
    rejected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (space_id, event_id, chunk_index),
    FOREIGN KEY (event_id, chunk_index)
        REFERENCES conversation_chunks(event_id, chunk_index) ON DELETE CASCADE
);

-- 片段删除时级联清理拒收记录用：主键以 space_id 开头，按 (event_id, chunk_index) 反查需要独立索引。
CREATE INDEX IF NOT EXISTS conversation_vector_rejects_chunk
    ON conversation_vector_rejects(event_id, chunk_index);
