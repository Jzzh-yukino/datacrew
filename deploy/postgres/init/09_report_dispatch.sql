BEGIN;

ALTER TABLE mem.report_exports ADD COLUMN dispatched_at timestamptz;
CREATE INDEX report_exports_pending_dispatch_idx
    ON mem.report_exports (created_at, id)
    WHERE status = 'queued' AND dispatched_at IS NULL;

COMMIT;
