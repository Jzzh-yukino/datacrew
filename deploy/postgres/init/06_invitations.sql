CREATE TABLE iam.invitations (
    token_digest bytea PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
    email text NOT NULL CHECK (email = lower(email)),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours')
);
