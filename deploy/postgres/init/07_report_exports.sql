CREATE SCHEMA IF NOT EXISTS mem;
CREATE TABLE mem.report_exports (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    member_id uuid NOT NULL REFERENCES iam.members(id) ON DELETE CASCADE,
    tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
    analysis_id uuid NOT NULL,
    question text NOT NULL,
    snapshot jsonb NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'retrying', 'ready', 'revoked', 'failed')),
    html text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, member_id, analysis_id)
);
CREATE INDEX report_exports_member_created_idx
    ON mem.report_exports (tenant_id, member_id, created_at DESC);
