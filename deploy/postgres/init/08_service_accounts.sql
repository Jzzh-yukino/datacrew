BEGIN;

CREATE TABLE iam.service_accounts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
    name text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    UNIQUE (tenant_id, name)
);
CREATE TABLE iam.service_api_keys (
    key_digest bytea PRIMARY KEY CHECK (octet_length(key_digest) = 32),
    account_id uuid NOT NULL REFERENCES iam.service_accounts(id) ON DELETE CASCADE,
    development_only boolean NOT NULL DEFAULT false,
    revoked_at timestamptz
);
CREATE INDEX service_api_keys_account_idx ON iam.service_api_keys(account_id);

-- A fixture for the local demo. The API also checks the environment and opt-in.
WITH demo AS (
    INSERT INTO iam.service_accounts(tenant_id, name)
    SELECT id, 'local-demo' FROM iam.tenants WHERE reader_role = 'datacrew_ro'
    RETURNING id
)
INSERT INTO iam.service_api_keys(key_digest, account_id, development_only)
SELECT sha256(convert_to('dev-key-001', 'UTF8')), id, true FROM demo;

COMMIT;
