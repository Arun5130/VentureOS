CREATE TABLE forecasts (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    item_id uuid NOT NULL,
    horizon_weeks int NOT NULL DEFAULT 4 CHECK (horizon_weeks = 4),
    model_kind text NOT NULL CHECK (model_kind IN ('xgboost','moving_average','seasonal_naive')),
    model_version text NOT NULL,
    low_confidence boolean NOT NULL,
    history_weeks int NOT NULL CHECK (history_weeks >= 0),
    predictions jsonb NOT NULL CHECK (jsonb_typeof(predictions) = 'array' AND jsonb_array_length(predictions) = horizon_weeks),
    baseline_metrics jsonb NOT NULL,
    input_hash text NOT NULL CHECK (input_hash ~ '^[0-9a-f]{64}$'),
    data_cutoff timestamptz NOT NULL,
    refreshed_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (tenant_id, item_id) REFERENCES items(tenant_id, id),
    UNIQUE (tenant_id, item_id, data_cutoff),
    UNIQUE (tenant_id, item_id, id)
);

CREATE TABLE reorder_recommendations (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    item_id uuid NOT NULL,
    forecast_id uuid NOT NULL,
    recommended_qty numeric(14,3) NOT NULL CHECK (recommended_qty > 0 AND recommended_qty <> 'NaN'::numeric),
    reorder_point numeric(14,3) NOT NULL CHECK (reorder_point >= 0 AND reorder_point <> 'NaN'::numeric),
    safety_stock numeric(14,3) NOT NULL CHECK (safety_stock >= 0 AND safety_stock <> 'NaN'::numeric),
    lead_time_days int NOT NULL CHECK (lead_time_days >= 1),
    moq numeric(14,3) NOT NULL CHECK (moq > 0 AND moq <> 'NaN'::numeric),
    evidence jsonb NOT NULL,
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','dismissed','superseded')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decided_at timestamptz,
    FOREIGN KEY (tenant_id, item_id, forecast_id) REFERENCES forecasts(tenant_id, item_id, id),
    CHECK ((status = 'pending') = (decided_at IS NULL))
);
CREATE UNIQUE INDEX uq_current_reorder_item ON reorder_recommendations(tenant_id, item_id) WHERE status = 'pending';
CREATE INDEX idx_reorders_item ON reorder_recommendations(tenant_id, item_id, created_at DESC, id DESC);
CREATE INDEX idx_reorders_inbox ON reorder_recommendations(tenant_id, created_at DESC, id DESC) WHERE status = 'pending';

DO $$
DECLARE tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['forecasts','reorder_recommendations'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', tbl);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', tbl);
        EXECUTE format('CREATE POLICY intelligence_tenant_read ON %I FOR SELECT TO app_tenant
            USING (tenant_id = app_current_tenant())', tbl);
        EXECUTE format('CREATE POLICY intelligence_admin_read ON %I FOR SELECT TO app_admin USING (true)', tbl);
        EXECUTE format('CREATE POLICY intelligence_worker ON %I FOR ALL TO app_worker USING (true) WITH CHECK (true)', tbl);
        EXECUTE format('GRANT SELECT ON %I TO app_tenant, app_admin', tbl);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE ON %I TO app_worker', tbl);
    END LOOP;
END;
$$;
GRANT UPDATE (status, decided_at) ON reorder_recommendations TO app_tenant;
CREATE POLICY intelligence_tenant_dismiss ON reorder_recommendations FOR UPDATE TO app_tenant
    USING (tenant_id = app_current_tenant() AND status = 'pending' AND EXISTS (
        SELECT 1 FROM memberships m JOIN tenants t ON t.id = m.tenant_id
        WHERE m.tenant_id = reorder_recommendations.tenant_id AND m.user_id = app_current_user_id()
            AND m.role IN ('owner','buyer') AND t.can_buy
    ))
    WITH CHECK (tenant_id = app_current_tenant() AND status = 'dismissed' AND decided_at = statement_timestamp());

GRANT SELECT (name) ON items TO app_worker;
GRANT SELECT (timezone, can_buy) ON tenants TO app_worker;
GRANT SELECT (tenant_id, item_id, quantity) ON inventory_levels TO app_worker;
GRANT SELECT (id, tenant_id, item_id, kind, quantity, occurred_at, created_at) ON stock_movements TO app_worker;
GRANT SELECT (buyer_item_id, quantity) ON purchase_orders TO app_worker;
GRANT SELECT ON price_tiers TO app_worker;
CREATE POLICY intelligence_levels_worker ON inventory_levels FOR SELECT TO app_worker USING (true);
CREATE POLICY intelligence_movements_worker ON stock_movements FOR SELECT TO app_worker USING (true);
CREATE POLICY intelligence_orders_worker ON purchase_orders FOR SELECT TO app_worker USING (status IN ('created','flagged'));
CREATE POLICY intelligence_budgets_worker ON rfqs FOR SELECT TO app_worker
    USING (kind = 'individual' AND status IN ('draft','open','accepted'));
CREATE POLICY intelligence_tiers_worker ON price_tiers FOR SELECT TO app_worker USING (
    EXISTS (SELECT 1 FROM catalog_products p WHERE p.id = product_id AND p.archived_at IS NULL));

CREATE INDEX idx_planning_consumption ON stock_movements(tenant_id, item_id, occurred_at)
    WHERE kind = 'consumption';
CREATE INDEX idx_planning_open_orders ON purchase_orders(buyer_tenant_id, buyer_item_id)
    WHERE status IN ('created','flagged');
CREATE INDEX idx_planning_budget ON rfqs(tenant_id, buyer_item_id, created_at DESC, id DESC)
    WHERE kind = 'individual' AND status IN ('draft','open','accepted');
