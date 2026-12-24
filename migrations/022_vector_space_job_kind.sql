-- 022_vector_space_job_kind.sql ——向量空间作业区分「构建」与「切换默认空间」
--
-- 背景：切换默认空间也要补齐全部知识片段，耗时可能很长；从同步请求改为后台
-- 作业后需要与构建作业共用 vector_space_jobs 表（进度、错误分类、暂停、重试
-- 与重启恢复口径一致），用 kind 区分两类作业。
--
-- 语义：
-- 1) kind = 'build'：原有构建/重试作业（既有行全部按 build 处理）；
-- 2) kind = 'switch'：切换默认空间作业（space_id = 目标空间，processed/total
--    为补齐进度），成功后由作业收尾把目标空间设为默认空间。
--
-- 幂等：ADD COLUMN IF NOT EXISTS + DROP/ADD CONSTRAINT；重复执行不报错。
-- 回滚：回退代码后 kind 列可原样保留（旧代码不读该列）；如需彻底清理，
-- 先确认没有 queued/running 的切换作业，再 ALTER TABLE vector_space_jobs
-- DROP COLUMN kind。

ALTER TABLE vector_space_jobs
    ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'build';

ALTER TABLE vector_space_jobs
    DROP CONSTRAINT IF EXISTS vector_space_jobs_kind_check;

ALTER TABLE vector_space_jobs
    ADD CONSTRAINT vector_space_jobs_kind_check
    CHECK (kind IN ('build', 'switch'));