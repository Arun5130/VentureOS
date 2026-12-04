CREATE TABLE rfqs (
    id uuid PRIMARY KEY,
    kind text NOT NULL DEFAULT 'individual' CHECK (kind = 'individual'),
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    buyer_item_id uuid NOT NULL,
    created_by uuid NOT NULL REFERENCES users(id),
    category_code text NOT NULL REFERENCES categories(code),
    specs jsonb NOT NULL,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0 AND quantity <> 'NaN'::numeric),
    budget_unit_price numeric(14,4) CHECK (budget_unit_price > 0 AND budget_unit_price <> 'NaN'::numeric),
    needed_by timestamptz NOT NULL,
    response_deadline timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','open','accepted','closed_expired','cancelled')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    closed_at timestamptz,
    FOREIGN KEY (tenant_id, buyer_item_id) REFERENCES items(tenant_id, id) ON DELETE RESTRICT
);
CREATE INDEX idx_rfqs_tenant_status ON rfqs(tenant_id, status);
CREATE INDEX idx_rfqs_deadline ON rfqs(response_deadline) WHERE status = 'open';

CREATE TABLE rfq_invitations (
    id uuid PRIMARY KEY,
    rfq_id uuid NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    invited_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (rfq_id, supplier_tenant_id)
);
CREATE INDEX idx_rfq_invitations_supplier ON rfq_invitations(supplier_tenant_id, rfq_id);

CREATE TABLE quotes (
    id uuid PRIMARY KEY,
    rfq_id uuid NOT NULL,
    supplier_tenant_id uuid NOT NULL,
    product_id uuid NOT NULL,
    version int NOT NULL CHECK (version > 0),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','superseded','expired','accepted','rejected')),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0 AND unit_price <> 'NaN'::numeric),
    gst_rate numeric(5,2) NOT NULL CHECK (gst_rate IN (0,5,12,18,28)),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0 AND quantity <> 'NaN'::numeric),
    lead_time_days int NOT NULL CHECK (lead_time_days >= 0),
    delivery_by timestamptz NOT NULL,
    valid_until timestamptz NOT NULL,
    message text,
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    superseded_at timestamptz,
    FOREIGN KEY (rfq_id, supplier_tenant_id) REFERENCES rfq_invitations(rfq_id, supplier_tenant_id) ON DELETE CASCADE,
    FOREIGN KEY (supplier_tenant_id, product_id) REFERENCES catalog_products(supplier_tenant_id, id),
    UNIQUE (rfq_id, supplier_tenant_id, version)
);
CREATE UNIQUE INDEX uq_quotes_active ON quotes(rfq_id, supplier_tenant_id) WHERE status = 'active';

ALTER TABLE rfqs ENABLE ROW LEVEL SECURITY;
ALTER TABLE rfqs FORCE ROW LEVEL SECURITY;
ALTER TABLE rfq_invitations ENABLE ROW LEVEL SECURITY;
ALTER TABLE rfq_invitations FORCE ROW LEVEL SECURITY;
ALTER TABLE quotes ENABLE ROW LEVEL SECURITY;
ALTER TABLE quotes FORCE ROW LEVEL SECURITY;

GRANT SELECT ON rfqs, rfq_invitations, quotes TO app_tenant, app_admin;
GRANT INSERT (id, tenant_id, buyer_item_id, created_by, category_code, specs, base_unit,
              quantity, budget_unit_price, needed_by, response_deadline) ON rfqs TO app_tenant;
GRANT UPDATE (status, response_deadline, updated_at, closed_at) ON rfqs TO app_tenant;
GRANT INSERT (id, rfq_id, supplier_tenant_id) ON rfq_invitations TO app_tenant;
GRANT INSERT (id, rfq_id, supplier_tenant_id, product_id, version, unit_price, gst_rate,
              quantity, lead_time_days, delivery_by, valid_until, message, created_by) ON quotes TO app_tenant;
GRANT UPDATE (status, superseded_at) ON quotes TO app_tenant;

CREATE POLICY rfq_admin_read ON rfqs FOR SELECT TO app_admin USING (true);
CREATE POLICY invitation_admin_read ON rfq_invitations FOR SELECT TO app_admin USING (true);
CREATE POLICY quote_admin_read ON quotes FOR SELECT TO app_admin USING (true);

-- The helper reads only the join table with a separate, non-recursive policy.
CREATE FUNCTION public.app_is_rfq_supplier(rfq uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM public.rfq_invitations
        WHERE rfq_id = rfq AND supplier_tenant_id = public.app_current_tenant()
    )
$$;

CREATE FUNCTION public.app_can_invite_supplier(supplier uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM public.tenants
        WHERE id = supplier AND can_supply AND id <> public.app_current_tenant()
    )
$$;

ALTER FUNCTION public.app_is_rfq_supplier(uuid) OWNER TO app_admin;
ALTER FUNCTION public.app_can_invite_supplier(uuid) OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_is_rfq_supplier(uuid), public.app_can_invite_supplier(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_is_rfq_supplier(uuid), public.app_can_invite_supplier(uuid) TO app_tenant;

CREATE POLICY rfq_tenant_read ON rfqs FOR SELECT TO app_tenant USING (
    tenant_id = app_current_tenant() OR (status <> 'draft' AND app_is_rfq_supplier(id))
);
CREATE POLICY rfq_buyer_insert ON rfqs FOR INSERT TO app_tenant WITH CHECK (
    tenant_id = app_current_tenant() AND created_by = app_current_user_id()
);
CREATE POLICY rfq_buyer_update ON rfqs FOR UPDATE TO app_tenant
    USING (tenant_id = app_current_tenant() AND status IN ('draft','open'))
    WITH CHECK (tenant_id = app_current_tenant() AND status IN ('open','cancelled'));
CREATE POLICY invitation_tenant_read ON rfq_invitations FOR SELECT TO app_tenant USING (
    supplier_tenant_id = app_current_tenant()
    OR EXISTS (SELECT 1 FROM rfqs WHERE id = rfq_id AND tenant_id = app_current_tenant())
);
CREATE POLICY invitation_buyer_insert ON rfq_invitations FOR INSERT TO app_tenant WITH CHECK (
    app_can_invite_supplier(supplier_tenant_id)
    AND EXISTS (
        SELECT 1 FROM rfqs WHERE id = rfq_id AND tenant_id = app_current_tenant()
            AND status IN ('draft','open')
    )
);
CREATE POLICY quote_tenant_read ON quotes FOR SELECT TO app_tenant USING (
    supplier_tenant_id = app_current_tenant()
    OR EXISTS (SELECT 1 FROM rfqs WHERE id = rfq_id AND tenant_id = app_current_tenant())
);
CREATE POLICY quote_supplier_insert ON quotes FOR INSERT TO app_tenant WITH CHECK (
    supplier_tenant_id = app_current_tenant() AND created_by = app_current_user_id()
    AND app_is_rfq_supplier(rfq_id)
    AND EXISTS (
        SELECT 1 FROM rfqs WHERE id = rfq_id AND status = 'open' AND response_deadline > clock_timestamp()
    )
);
CREATE POLICY quote_supplier_revise ON quotes FOR UPDATE TO app_tenant
    USING (supplier_tenant_id = app_current_tenant() AND status = 'active')
    WITH CHECK (supplier_tenant_id = app_current_tenant() AND status = 'superseded');
