CREATE SCHEMA IF NOT EXISTS mem;

CREATE TABLE IF NOT EXISTS mem.ask_runs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL CHECK (kind IN ('ask', 'resume')),
    thread_id text NOT NULL,
    scope text NOT NULL,
    session_id text NOT NULL,
    principal_type text NOT NULL CHECK (principal_type IN ('member', 'service')),
    member_id uuid,
    tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
    reader_role text NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'interrupted', 'failed', 'cancelled')),
    terminal_event jsonb,
    cancel_requested boolean NOT NULL DEFAULT false,
    worker_id text,
    heartbeat_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ask_runs_active_thread
    ON mem.ask_runs (thread_id)
    WHERE status IN ('queued', 'running');

CREATE INDEX IF NOT EXISTS idx_ask_runs_heartbeat
    ON mem.ask_runs (heartbeat_at)
    WHERE status = 'running';

CREATE INDEX IF NOT EXISTS idx_ask_runs_scope_session_created
    ON mem.ask_runs (scope, session_id, created_at DESC);
