ALTER TABLE quotes ADD CONSTRAINT uq_quotes_rfq_supplier_id UNIQUE (rfq_id, supplier_tenant_id, id);

CREATE TABLE counter_recommendations (
    id uuid PRIMARY KEY,
    rfq_id uuid NOT NULL,
    supplier_tenant_id uuid NOT NULL,
    quote_id uuid NOT NULL,
    recommended_unit_price numeric(14,4) NOT NULL CHECK (
        recommended_unit_price > 0 AND recommended_unit_price <> 'NaN'::numeric
    ),
    rationale jsonb NOT NULL CHECK (jsonb_typeof(rationale) = 'object'),
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    sent_by uuid REFERENCES users(id),
    sent_at timestamptz,
    FOREIGN KEY (rfq_id, supplier_tenant_id, quote_id) REFERENCES quotes(rfq_id, supplier_tenant_id, id) ON DELETE CASCADE,
    CHECK ((sent_by IS NULL) = (sent_at IS NULL)),
    CHECK (sent_at IS NULL OR sent_at >= created_at)
);
CREATE INDEX idx_counter_recommendations_rfq ON counter_recommendations(rfq_id, created_at, id);
CREATE INDEX idx_sent_counter_offers ON counter_recommendations(supplier_tenant_id, rfq_id, sent_at, id)
    WHERE sent_at IS NOT NULL;
ALTER TABLE counter_recommendations ENABLE ROW LEVEL SECURITY;
ALTER TABLE counter_recommendations FORCE ROW LEVEL SECURITY;
GRANT SELECT ON counter_recommendations TO app_tenant, app_admin;
GRANT INSERT (id, rfq_id, supplier_tenant_id, quote_id, recommended_unit_price, rationale, created_by)
    ON counter_recommendations TO app_tenant;
GRANT UPDATE (sent_at, sent_by) ON counter_recommendations TO app_tenant;
CREATE POLICY counter_admin_read ON counter_recommendations FOR SELECT TO app_admin USING (true);
CREATE POLICY counter_buyer_read ON counter_recommendations FOR SELECT TO app_tenant
    USING (EXISTS (SELECT 1 FROM rfqs WHERE id = rfq_id AND tenant_id = app_current_tenant()));
CREATE POLICY counter_buyer_insert ON counter_recommendations FOR INSERT TO app_tenant WITH CHECK (
    created_by = app_current_user_id() AND EXISTS (
        SELECT 1 FROM rfqs r JOIN quotes q ON q.rfq_id = r.id
        WHERE r.id = counter_recommendations.rfq_id AND r.tenant_id = app_current_tenant()
          AND q.id = counter_recommendations.quote_id AND q.unit_price > recommended_unit_price
    )
);
CREATE POLICY counter_buyer_send ON counter_recommendations FOR UPDATE TO app_tenant
    USING (
        sent_at IS NULL AND EXISTS (
            SELECT 1 FROM rfqs WHERE id = rfq_id AND tenant_id = app_current_tenant()
        )
    )
    WITH CHECK (
        sent_by = app_current_user_id() AND sent_at = statement_timestamp() AND EXISTS (
            SELECT 1 FROM rfqs r JOIN quotes q ON q.rfq_id = r.id
            WHERE r.id = counter_recommendations.rfq_id AND r.tenant_id = app_current_tenant()
              AND r.status = 'open' AND r.response_deadline > statement_timestamp()
              AND q.id = counter_recommendations.quote_id AND q.status = 'active'
              AND q.valid_until > statement_timestamp()
        )
    );

-- Suppliers receive only the sent price and quote reference. The buyer's pricing inputs stay private.
CREATE FUNCTION public.app_sent_counter_offers(rfq_ids uuid[])
RETURNS TABLE (id uuid, rfq_id uuid, quote_id uuid, recommended_unit_price numeric, sent_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT c.id, c.rfq_id, c.quote_id, c.recommended_unit_price, c.sent_at
    FROM public.counter_recommendations c
    WHERE c.rfq_id = ANY(rfq_ids) AND c.supplier_tenant_id = public.app_current_tenant() AND c.sent_at IS NOT NULL
      AND EXISTS (
          SELECT 1 FROM public.memberships m JOIN public.tenants t ON t.id = m.tenant_id
          WHERE t.id = public.app_current_tenant() AND t.can_supply
            AND m.user_id = public.app_current_user_id() AND m.role IN ('owner','supplier')
      )
$$;
ALTER FUNCTION public.app_sent_counter_offers(uuid[]) OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_sent_counter_offers(uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_sent_counter_offers(uuid[]) TO app_tenant;
