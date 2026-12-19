-- 016_embedding_space_pause.sql ——向量空间构建：暂停状态、取消状态与失败分类
--
-- 背景：构建作业在上游卡死/鉴权失败/限流时原来只落 failed（error 只有异常类名），
-- 既不说明原因，也没有「停止自动重试」的持久状态；批大小默认 64 让单批代价过大。
--
-- 本迁移只做加法与一处约束放宽：
-- 1) vector_space_jobs 追加 error_code（失败分类码，旧行为下为 NULL）；
-- 2) vector_space_jobs.batch_size 的列默认值改为 1（默认值只影响未显式给值的
--    INSERT；既有行原样保留，写作业的代码一直显式传 batch_size）；
-- 3) 作业状态 CHECK 追加 'canceled'（被新构建取代的旧作业落这个状态，而不是
--    伪装成 failed 误导用户去点「重试」）；
-- 4) 新表 vector_space_pauses：暂停状态持久化（空间 + 模型 + 原因码 + 中文标签 +
--    HTTP 状态 + 时间），重启不丢。只有手动「检测」成功才会删除该行。
--
-- 数据影响：既有作业/空间不受影响；不新增外键（暂停行可能先于空间行存在：
-- 维度探测阶段就失败时还没有空间身份，用 vsp_model_<hash> 占位标识模型）。
--
-- 回滚：回退代码后 'canceled' 状态行与 error_code 列可原样保留（旧代码不会读到
-- canceled 作业以外的路径，状态 CHECK 更宽不会拒绝旧写入）；如需彻底清理，
-- 确认没有暂停中的空间后手动 DROP TABLE vector_space_pauses，
-- 并把 batch_size 默认改回 64。

ALTER TABLE vector_space_jobs
    ADD COLUMN IF NOT EXISTS error_code TEXT;

ALTER TABLE vector_space_jobs
    ALTER COLUMN batch_size SET DEFAULT 1;

ALTER TABLE vector_space_jobs
    DROP CONSTRAINT IF EXISTS vector_space_jobs_status_check;

ALTER TABLE vector_space_jobs
    ADD CONSTRAINT vector_space_jobs_status_check
    CHECK (status IN ('queued', 'running', 'ready', 'failed', 'canceled'));

CREATE TABLE IF NOT EXISTS vector_space_pauses (
    space_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reason_label TEXT NOT NULL DEFAULT '',
    http_status INTEGER,
    detail TEXT NOT NULL DEFAULT '',
    paused_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_probe_at TIMESTAMPTZ,
    last_probe_ok BOOLEAN
);

CREATE INDEX IF NOT EXISTS vector_space_pauses_model
    ON vector_space_pauses(provider, model);
