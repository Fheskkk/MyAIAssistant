-- 019_event_timeline_index.sql —— 单时间线历史分页索引
--
-- 一个服务端只有一条全局时间线：GET /history 按 (ts_text, event_id) 降序做
-- keyset 分页，只读 type='message' 的事件（含历史 ses_* 与 session_id NULL 的
-- 主动消息）。索引只加速读面，幂等、可重复应用、不改任何事件数据。
--
-- 列序 (type, ts_text, event_id)：等式过滤 type 后，剩余列支持降序键集游标
-- （(ts_text, event_id) < (?, ?)）与 LIMIT 扫描，同时覆盖 timeline 总数统计的
-- 索引扫描。历史事件行的 session_id 语义不在此改动。

CREATE INDEX IF NOT EXISTS events_timeline_ts_id
    ON events (type, ts_text, event_id);
