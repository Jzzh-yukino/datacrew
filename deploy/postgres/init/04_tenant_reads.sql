-- Apply once as the schema owner. Existing ecommerce rows belong to the demo company.
BEGIN;

CREATE SCHEMA iam;
CREATE TABLE iam.tenants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    reader_role name UNIQUE NOT NULL
);
INSERT INTO iam.tenants(name, reader_role) VALUES ('演示公司', 'datacrew_ro');
ALTER TABLE iam.tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_company ON iam.tenants FOR SELECT USING (reader_role = SESSION_USER);
GRANT USAGE ON SCHEMA iam TO datacrew_ro;
GRANT SELECT (id) ON iam.tenants TO datacrew_ro;

-- SESSION_USER is the authenticated database login, including after SET ROLE.
-- A new reader inherits datacrew_ro's grants and sees rows only after enrollment.
DO $$
DECLARE
    demo uuid := (SELECT id FROM iam.tenants WHERE reader_role = 'datacrew_ro');
    tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['users','products','orders','order_items','traffic_logs'] LOOP
        EXECUTE format(
            'ALTER TABLE biz.%I ADD COLUMN tenant_id uuid NOT NULL DEFAULT %L
             REFERENCES iam.tenants(id)', tbl, demo);
        EXECUTE format('ALTER TABLE biz.%I ENABLE ROW LEVEL SECURITY', tbl);
        EXECUTE format(
            'CREATE POLICY own_company ON biz.%I FOR SELECT
             USING (tenant_id = (SELECT id FROM iam.tenants))', tbl);
    END LOOP;
END $$;

-- Composite references prevent rows written by an importer from joining across companies.
ALTER TABLE biz.users ADD UNIQUE (id, tenant_id);
ALTER TABLE biz.products ADD UNIQUE (id, tenant_id);
ALTER TABLE biz.orders ADD UNIQUE (id, tenant_id),
    DROP CONSTRAINT orders_user_id_fkey,
    ADD FOREIGN KEY (user_id, tenant_id) REFERENCES biz.users(id, tenant_id);
ALTER TABLE biz.order_items
    DROP CONSTRAINT order_items_order_id_fkey,
    ADD FOREIGN KEY (order_id, tenant_id) REFERENCES biz.orders(id, tenant_id),
    DROP CONSTRAINT order_items_product_id_fkey,
    ADD FOREIGN KEY (product_id, tenant_id) REFERENCES biz.products(id, tenant_id);
ALTER TABLE biz.traffic_logs
    DROP CONSTRAINT traffic_logs_user_id_fkey,
    ADD FOREIGN KEY (user_id, tenant_id) REFERENCES biz.users(id, tenant_id);

CREATE INDEX idx_orders_tenant_created ON biz.orders(tenant_id, created_at);
COMMIT;
