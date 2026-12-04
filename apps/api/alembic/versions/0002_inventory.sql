CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE categories (
    code text PRIMARY KEY,
    name text NOT NULL,
    default_allocation_step numeric(14,3) NOT NULL DEFAULT 0.001 CHECK (default_allocation_step > 0)
);

CREATE TABLE category_spec_keys (
    category_code text NOT NULL REFERENCES categories(code) ON DELETE CASCADE,
    key text NOT NULL,
    critical boolean NOT NULL DEFAULT false,
    allowed_values jsonb,
    PRIMARY KEY (category_code, key),
    CHECK (NOT critical OR (allowed_values IS NOT NULL AND jsonb_typeof(allowed_values) = 'array'))
);

CREATE TABLE items (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    category_code text NOT NULL REFERENCES categories(code),
    name text NOT NULL,
    specs jsonb NOT NULL DEFAULT '{}'::jsonb,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    pack_size numeric(14,3) CHECK (pack_size > 0),
    reorder_threshold numeric(14,3),
    embedding vector(1536),
    search_text text NOT NULL,
    archived_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id)
);
CREATE INDEX idx_items_active ON items(tenant_id) WHERE archived_at IS NULL;
CREATE INDEX idx_items_search_trgm ON items USING gin (search_text gin_trgm_ops);

CREATE TABLE inventory_levels (
    -- Cache may cascade with its item; stock_movements below restricts deletion to preserve the ledger.
    item_id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    quantity numeric(14,3) NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, item_id) REFERENCES items(tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE stock_movements (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    item_id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('receipt','consumption','adjustment')),
    quantity numeric(14,3) NOT NULL,
    reference_type text,
    reference_id uuid,
    note text,
    created_by uuid REFERENCES users(id),
    trace_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, item_id) REFERENCES items(tenant_id, id) ON DELETE RESTRICT,
    CHECK (
        (kind = 'receipt' AND quantity > 0)
        OR (kind = 'consumption' AND quantity < 0)
        OR (kind = 'adjustment' AND quantity <> 0)
    )
);
CREATE INDEX idx_movements_item_time ON stock_movements(item_id, created_at);
CREATE TRIGGER trg_stock_movements_append_only
    BEFORE UPDATE OR DELETE ON stock_movements
    FOR EACH ROW EXECUTE FUNCTION prevent_append_only_mutation();

ALTER TABLE categories ENABLE ROW LEVEL SECURITY;
ALTER TABLE categories FORCE ROW LEVEL SECURITY;
ALTER TABLE category_spec_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE category_spec_keys FORCE ROW LEVEL SECURITY;
ALTER TABLE items ENABLE ROW LEVEL SECURITY;
ALTER TABLE items FORCE ROW LEVEL SECURITY;
ALTER TABLE inventory_levels ENABLE ROW LEVEL SECURITY;
ALTER TABLE inventory_levels FORCE ROW LEVEL SECURITY;
ALTER TABLE stock_movements ENABLE ROW LEVEL SECURITY;
ALTER TABLE stock_movements FORCE ROW LEVEL SECURITY;

GRANT SELECT ON categories, category_spec_keys, items, inventory_levels, stock_movements TO app_tenant, app_admin;
GRANT INSERT ON items, inventory_levels, stock_movements TO app_tenant;
GRANT UPDATE (name, category_code, specs, base_unit, pack_size, reorder_threshold, search_text, archived_at, updated_at)
    ON items TO app_tenant;
GRANT UPDATE (quantity, updated_at) ON inventory_levels TO app_tenant;

CREATE POLICY categories_read ON categories FOR SELECT TO app_tenant, app_admin USING (true);
CREATE POLICY category_spec_keys_read ON category_spec_keys FOR SELECT TO app_tenant, app_admin USING (true);

CREATE POLICY items_tenant ON items TO app_tenant
    USING (tenant_id = app_current_tenant()) WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY inventory_levels_tenant ON inventory_levels TO app_tenant
    USING (tenant_id = app_current_tenant()) WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY stock_movements_tenant_select ON stock_movements FOR SELECT TO app_tenant
    USING (tenant_id = app_current_tenant());
CREATE POLICY stock_movements_tenant_insert ON stock_movements FOR INSERT TO app_tenant
    WITH CHECK (tenant_id = app_current_tenant() AND created_by = app_current_user_id());

CREATE POLICY items_admin_read ON items FOR SELECT TO app_admin USING (true);
CREATE POLICY inventory_levels_admin_read ON inventory_levels FOR SELECT TO app_admin USING (true);
CREATE POLICY stock_movements_admin_read ON stock_movements FOR SELECT TO app_admin USING (true);
