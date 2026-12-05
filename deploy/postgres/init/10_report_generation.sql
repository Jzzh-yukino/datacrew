BEGIN;

ALTER TABLE mem.report_exports ADD COLUMN generation integer NOT NULL DEFAULT 1;

-- 每份未完成的旧报告重新入队。旧消息没有 generation，由新 Worker 忽略。
UPDATE mem.report_exports
SET status = 'queued', dispatched_at = NULL
WHERE status IN ('queued', 'running', 'retrying');

COMMIT;
