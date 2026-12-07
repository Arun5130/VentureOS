CREATE TABLE demand_pools (
    id uuid PRIMARY KEY,
    category_code text NOT NULL REFERENCES categories(code),
    specs jsonb NOT NULL,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    region_center_lat double precision NOT NULL CHECK (region_center_lat BETWEEN -90 AND 90),
    region_center_lng double precision NOT NULL CHECK (region_center_lng BETWEEN -180 AND 180),
    radius_km numeric(6,2) NOT NULL DEFAULT 25 CHECK (radius_km > 0),
    target_qty numeric(14,3) NOT NULL CHECK (target_qty > 0),
    needed_by timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'open' CHECK (
        status IN ('open','locked','quoted','allocated_pending','committed','fulfilled','expired')),
    pool_rfq_id uuid UNIQUE REFERENCES rfqs(id),
    selected_quote_id uuid REFERENCES quotes(id),
    hold_id uuid REFERENCES stock_holds(id),
    acceptance_deadline timestamptz,
    locked_at timestamptz,
    expired_at timestamptz,
    expiry_reason text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX idx_pool_sweep ON demand_pools(status, updated_at, id);

CREATE TABLE pool_commitments (
    id uuid PRIMARY KEY,
    pool_id uuid REFERENCES demand_pools(id),
    buyer_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    buyer_item_id uuid NOT NULL,
    item_name text NOT NULL,
    category_code text NOT NULL REFERENCES categories(code),
    specs jsonb NOT NULL,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    desired_qty numeric(14,3) NOT NULL CHECK (desired_qty > 0 AND desired_qty <> 'NaN'::numeric),
    min_qty numeric(14,3) NOT NULL CHECK (min_qty > 0 AND min_qty <= desired_qty),
    latitude double precision NOT NULL CHECK (latitude BETWEEN -90 AND 90),
    longitude double precision NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    needed_by timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending','assigned','withdrawn','approved','declined','converted','expired')),
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    assigned_at timestamptz,
    fallback_rfq_id uuid UNIQUE REFERENCES rfqs(id),
    FOREIGN KEY (buyer_tenant_id, buyer_item_id) REFERENCES items(tenant_id, id),
    UNIQUE (id, pool_id, buyer_tenant_id)
);
CREATE INDEX idx_pool_commitments_own ON pool_commitments(buyer_tenant_id, created_at DESC, id);
CREATE INDEX idx_pool_commitments_queue ON pool_commitments(created_at, id) WHERE status = 'pending';
CREATE UNIQUE INDEX idx_pool_commitments_member ON pool_commitments(pool_id, buyer_tenant_id)
    WHERE pool_id IS NOT NULL AND status <> 'withdrawn';

CREATE TABLE pool_allocations (
    id uuid PRIMARY KEY,
    pool_id uuid NOT NULL REFERENCES demand_pools(id),
    commitment_id uuid NOT NULL UNIQUE,
    buyer_tenant_id uuid NOT NULL,
    allocated_qty numeric(14,3) NOT NULL CHECK (allocated_qty > 0),
    allocation_step numeric(14,3) NOT NULL CHECK (allocation_step > 0 AND mod(allocated_qty, allocation_step) = 0),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0),
    gst_rate numeric(5,2) NOT NULL CHECK (gst_rate IN (0,5,12,18,28)),
    status text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','approved','declined','converted','expired')),
    rule_version text NOT NULL,
    rationale jsonb NOT NULL,
    review_payload jsonb NOT NULL,
    decision_approval_id uuid UNIQUE REFERENCES action_approvals(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (id, pool_id, buyer_tenant_id),
    FOREIGN KEY (commitment_id, pool_id, buyer_tenant_id) REFERENCES pool_commitments(id, pool_id, buyer_tenant_id)
);
CREATE INDEX idx_pool_allocations_pool ON pool_allocations(pool_id);

DO $$
DECLARE tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['demand_pools','pool_commitments','pool_allocations'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', tbl);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', tbl);
        EXECUTE format('CREATE POLICY pool_admin_read ON %I FOR SELECT TO app_admin USING (true)', tbl);
        EXECUTE format('CREATE POLICY pool_worker ON %I FOR ALL TO app_worker USING (true) WITH CHECK (true)', tbl);
        EXECUTE format('GRANT SELECT ON %I TO app_tenant, app_admin', tbl);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE ON %I TO app_worker', tbl);
    END LOOP;
END;
$$;

CREATE FUNCTION public.app_is_pool_buyer(target_pool uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM public.pool_commitments c
        WHERE c.pool_id = target_pool AND c.buyer_tenant_id = public.app_current_tenant()
          AND c.status <> 'withdrawn'
    )
$$;
ALTER FUNCTION public.app_is_pool_buyer(uuid) OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_is_pool_buyer(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_is_pool_buyer(uuid) TO app_tenant;

CREATE POLICY pools_buyer_read ON demand_pools FOR SELECT TO app_tenant USING (app_is_pool_buyer(id));
CREATE POLICY commitments_buyer_read ON pool_commitments FOR SELECT TO app_tenant
    USING (buyer_tenant_id = app_current_tenant());
CREATE POLICY allocations_buyer_read ON pool_allocations FOR SELECT TO app_tenant
    USING (buyer_tenant_id = app_current_tenant());
GRANT INSERT (id, buyer_tenant_id, buyer_item_id, item_name, category_code, specs, base_unit, desired_qty,
              min_qty, latitude, longitude, needed_by, created_by) ON pool_commitments TO app_tenant;
CREATE POLICY commitments_buyer_insert ON pool_commitments FOR INSERT TO app_tenant
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND created_by = app_current_user_id()
        AND needed_by > clock_timestamp()
        AND EXISTS (SELECT 1 FROM memberships m JOIN tenants t ON t.id = m.tenant_id
            WHERE m.tenant_id = buyer_tenant_id AND m.user_id = created_by AND m.role IN ('owner','buyer') AND t.can_buy)
        AND EXISTS (SELECT 1 FROM items i WHERE (i.tenant_id,i.id,i.name,i.category_code,i.specs,i.base_unit) =
            (buyer_tenant_id,buyer_item_id,item_name,pool_commitments.category_code,pool_commitments.specs,
                pool_commitments.base_unit) AND i.archived_at IS NULL));

GRANT UPDATE (status) ON pool_commitments, pool_allocations TO app_admin;
GRANT UPDATE (decision_approval_id) ON pool_allocations TO app_admin;
CREATE POLICY pool_admin_withdraw ON pool_commitments FOR UPDATE TO app_admin
    USING (buyer_tenant_id = app_current_tenant() AND status IN ('pending','assigned'))
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND status = 'withdrawn');
CREATE POLICY pool_admin_allocate ON pool_allocations FOR UPDATE TO app_admin
    USING (buyer_tenant_id = app_current_tenant() AND status = 'proposed')
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND status IN ('approved','declined'));

CREATE FUNCTION public.app_withdraw_pool_commitment(commitment uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE pool uuid;
BEGIN
    -- This lock also serializes assignment and RFQ creation in the worker.
    PERFORM pg_advisory_xact_lock(hashtextextended('fairmatch:grouping', 0));
    IF NOT EXISTS (
        SELECT 1 FROM public.memberships m JOIN public.tenants t ON t.id = m.tenant_id
        WHERE m.tenant_id = public.app_current_tenant() AND m.user_id = public.app_current_user_id()
          AND m.role IN ('owner','buyer') AND t.can_buy
    ) THEN RETURN 'missing'; END IF;
    SELECT pool_id INTO pool FROM public.pool_commitments
        WHERE id = commitment AND buyer_tenant_id = public.app_current_tenant();
    IF NOT FOUND THEN RETURN 'missing'; END IF;
    UPDATE public.pool_commitments SET status = 'withdrawn'
        WHERE id = commitment AND (pool IS NULL OR EXISTS (
            SELECT 1 FROM public.demand_pools p WHERE p.id = pool AND p.status = 'open'));
    IF NOT FOUND THEN RETURN 'closed'; END IF;
    RETURN 'withdrawn';
END;
$$;

GRANT UPDATE (status, approved_at, executed_at, idempotency_key) ON action_approvals TO app_admin;
CREATE POLICY pool_admin_decision ON action_approvals FOR UPDATE TO app_admin
    USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id()
        AND action = 'pool.decide_allocation' AND status = 'pending')
    WITH CHECK (tenant_id = app_current_tenant() AND user_id = app_current_user_id()
        AND action = 'pool.decide_allocation' AND status IN ('executed','rejected'));

CREATE FUNCTION public.app_decide_pool_allocation(approval uuid, expected_hash text, accepted boolean, request_key text) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE a record;
DECLARE proposal record;
DECLARE decided_at timestamptz;
BEGIN
    SELECT * INTO a FROM public.action_approvals
    WHERE id = approval AND tenant_id = public.app_current_tenant() AND user_id = public.app_current_user_id()
      AND action = 'pool.decide_allocation' AND status = 'pending' AND payload_hash = expected_hash FOR UPDATE;
    IF NOT FOUND THEN RETURN 'missing'; END IF;
    SELECT x.pool_id, x.id, x.status, c.buyer_item_id, c.category_code, c.base_unit, c.specs INTO proposal
    FROM public.pool_allocations x JOIN public.pool_commitments c ON c.id = x.commitment_id
    WHERE x.buyer_tenant_id = a.tenant_id AND x.review_payload = a.payload
      AND x.id::text = a.payload->>'allocation_id';
    IF NOT FOUND THEN RETURN 'stale'; END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended('pool:' || proposal.pool_id::text, 0));
    IF NOT EXISTS (
        SELECT 1 FROM public.memberships m JOIN public.tenants t ON t.id = m.tenant_id
        WHERE m.tenant_id = a.tenant_id AND m.user_id = a.user_id AND m.role IN ('owner','buyer') AND t.can_buy
    ) THEN RETURN 'forbidden'; END IF;
    decided_at := clock_timestamp();
    IF a.expires_at <= decided_at THEN RETURN 'expired'; END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.demand_pools WHERE id = proposal.pool_id AND status = 'allocated_pending'
            AND acceptance_deadline > decided_at
    ) THEN RETURN 'stale'; END IF;
    IF EXISTS (
        SELECT 1 FROM public.pool_allocations
        WHERE pool_id = proposal.pool_id AND id <> proposal.id AND status = 'declined'
    ) THEN RETURN 'stale'; END IF;
    IF accepted AND NOT EXISTS (
        SELECT 1 FROM public.items i WHERE i.id = proposal.buyer_item_id AND i.tenant_id = a.tenant_id
            AND (i.category_code, i.base_unit, i.specs) = (proposal.category_code, proposal.base_unit, proposal.specs)
            AND i.archived_at IS NULL
    ) THEN RETURN 'stale'; END IF;
    UPDATE public.pool_allocations
    SET status = CASE WHEN accepted THEN 'approved' ELSE 'declined' END, decision_approval_id = approval
    WHERE id = proposal.id;
    IF NOT FOUND THEN RETURN 'used'; END IF;
    UPDATE public.action_approvals SET status = CASE WHEN accepted THEN 'executed' ELSE 'rejected' END,
        approved_at = CASE WHEN accepted THEN decided_at END,
        executed_at = CASE WHEN accepted THEN decided_at END, idempotency_key = request_key
    WHERE id = approval;
    RETURN 'recorded';
END;
$$;

ALTER FUNCTION public.app_withdraw_pool_commitment(uuid) OWNER TO app_admin;
ALTER FUNCTION public.app_decide_pool_allocation(uuid, text, boolean, text) OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_withdraw_pool_commitment(uuid),
    public.app_decide_pool_allocation(uuid, text, boolean, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_withdraw_pool_commitment(uuid),
    public.app_decide_pool_allocation(uuid, text, boolean, text) TO app_tenant;

ALTER TABLE rfqs
    ALTER COLUMN tenant_id DROP NOT NULL,
    ALTER COLUMN buyer_item_id DROP NOT NULL,
    ALTER COLUMN created_by DROP NOT NULL,
    DROP CONSTRAINT rfqs_kind_check,
    ADD COLUMN pool_id uuid UNIQUE REFERENCES demand_pools(id) DEFERRABLE INITIALLY DEFERRED,
    ADD COLUMN region_lat numeric(4,1),
    ADD COLUMN region_lng numeric(4,1),
    ADD COLUMN region_radius_km numeric(6,2),
    ADD CONSTRAINT rfqs_pool_mapping UNIQUE (id, pool_id),
    ADD CONSTRAINT rfqs_kind_check CHECK (
        (kind = 'individual' AND tenant_id IS NOT NULL AND buyer_item_id IS NOT NULL AND created_by IS NOT NULL AND pool_id IS NULL)
        OR (kind = 'pool' AND tenant_id IS NULL AND buyer_item_id IS NULL AND created_by IS NULL AND pool_id IS NOT NULL
            AND region_lat BETWEEN -90 AND 90 AND region_lng BETWEEN -180 AND 180
            AND region_radius_km > 0 AND region_lat IS NOT NULL AND region_lng IS NOT NULL AND region_radius_km IS NOT NULL));
ALTER POLICY rfq_tenant_read ON rfqs USING (
    tenant_id = app_current_tenant()
    OR (kind = 'pool' AND app_is_pool_buyer(pool_id))
    OR (status <> 'draft' AND app_is_rfq_supplier(id)));
ALTER POLICY rfq_worker_expire ON rfqs
    USING (kind = 'individual' AND status = 'open' AND response_deadline <= clock_timestamp())
    WITH CHECK (kind = 'individual' AND status = 'closed_expired' AND response_deadline <= clock_timestamp());
GRANT SELECT ON rfqs, quotes, supplier_profiles, catalog_products, categories, category_spec_keys, supplier_metrics TO app_worker;
GRANT INSERT ON rfqs, rfq_invitations, purchase_orders TO app_worker;
GRANT UPDATE (accepted_quote_id) ON rfqs TO app_worker;
GRANT UPDATE (status, superseded_at) ON quotes TO app_worker;
CREATE POLICY pool_rfq_worker_read ON rfqs FOR SELECT TO app_worker USING (kind = 'pool' OR status = 'draft');
CREATE POLICY pool_rfq_worker_insert ON rfqs FOR INSERT TO app_worker WITH CHECK (
    (kind = 'pool' AND status = 'open') OR (kind = 'individual' AND status = 'draft'));
CREATE POLICY pool_rfq_worker_update ON rfqs FOR UPDATE TO app_worker USING (kind = 'pool' AND status = 'open')
    WITH CHECK (kind = 'pool' AND status IN ('accepted','closed_expired'));
CREATE POLICY pool_invitation_worker ON rfq_invitations FOR INSERT TO app_worker WITH CHECK (
    EXISTS (SELECT 1 FROM rfqs r WHERE r.id = rfq_id AND r.kind = 'pool' AND r.status = 'open'));
CREATE POLICY pool_quote_worker_read ON quotes FOR SELECT TO app_worker USING (
    EXISTS (SELECT 1 FROM rfqs r WHERE r.id = rfq_id AND r.kind = 'pool'));
CREATE POLICY pool_quote_worker_update ON quotes FOR UPDATE TO app_worker USING (
    status = 'active' AND EXISTS (SELECT 1 FROM rfqs r WHERE r.id = rfq_id AND r.kind = 'pool'))
    WITH CHECK (status IN ('accepted','superseded','expired') AND
        EXISTS (SELECT 1 FROM rfqs r WHERE r.id = rfq_id AND r.kind = 'pool'));
CREATE POLICY pool_catalog_worker_read ON catalog_products FOR SELECT TO app_worker USING (true);
CREATE POLICY pool_profile_worker_read ON supplier_profiles FOR SELECT TO app_worker USING (true);
CREATE POLICY pool_metrics_worker_read ON supplier_metrics FOR SELECT TO app_worker USING (true);
GRANT SELECT (id, tenant_id, category_code, base_unit, specs, archived_at) ON items TO app_worker;
GRANT SELECT (tenant_id, user_id, role) ON memberships TO app_worker;
GRANT SELECT (id, can_supply) ON tenants TO app_worker;
GRANT SELECT (id, is_platform_admin) ON users TO app_worker;
GRANT UPDATE (id) ON items TO app_worker;
CREATE POLICY pool_worker_items ON items FOR SELECT TO app_worker USING (true);
CREATE POLICY pool_worker_item_lock ON items FOR UPDATE TO app_worker USING (true) WITH CHECK (false);
CREATE POLICY pool_worker_members ON memberships FOR SELECT TO app_worker USING (role IN ('owner','buyer','supplier'));
CREATE POLICY pool_worker_tenants ON tenants FOR SELECT TO app_worker USING (true);
CREATE POLICY pool_worker_admins ON users FOR SELECT TO app_worker USING (is_platform_admin);

ALTER TABLE purchase_orders
    DROP CONSTRAINT purchase_orders_rfq_id_key,
    ADD COLUMN pool_id uuid REFERENCES demand_pools(id),
    ADD COLUMN pool_allocation_id uuid UNIQUE,
    ADD CONSTRAINT po_pool_rfq FOREIGN KEY (rfq_id, pool_id) REFERENCES rfqs(id, pool_id),
    ADD CONSTRAINT po_pool_share FOREIGN KEY (pool_allocation_id, pool_id, buyer_tenant_id)
        REFERENCES pool_allocations(id, pool_id, buyer_tenant_id),
    ADD CONSTRAINT po_pool_mapping CHECK ((pool_id IS NULL) = (pool_allocation_id IS NULL));
CREATE UNIQUE INDEX uq_po_individual_rfq ON purchase_orders(rfq_id) WHERE pool_id IS NULL;
GRANT SELECT (pool_id, pool_allocation_id) ON purchase_orders TO app_worker;
CREATE POLICY pool_po_worker_read ON purchase_orders FOR SELECT TO app_worker USING (pool_id IS NOT NULL);
CREATE POLICY pool_po_worker_insert ON purchase_orders FOR INSERT TO app_worker WITH CHECK (pool_id IS NOT NULL);
ALTER POLICY po_buyer_insert ON purchase_orders WITH CHECK (buyer_tenant_id = app_current_tenant() AND pool_id IS NULL);
ALTER POLICY po_buyer_cancel ON purchase_orders
    USING (buyer_tenant_id = app_current_tenant() AND status = 'created' AND pool_id IS NULL)
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND status = 'cancelled_buyer' AND pool_id IS NULL);

GRANT SELECT (pool_id) ON purchase_orders TO procurement_cancellation_owner;
ALTER POLICY po_cancellation_owner_read ON purchase_orders USING (
    app_current_tenant() IN (buyer_tenant_id, supplier_tenant_id) AND status IN ('created','flagged')
        AND (pool_id IS NULL OR supplier_tenant_id = app_current_tenant()));

GRANT SELECT, INSERT ON stock_holds TO app_worker;
GRANT UPDATE (status, released_at, release_reason) ON stock_holds TO app_worker;
GRANT UPDATE (reserved_qty) ON catalog_products TO app_worker;
CREATE POLICY pool_product_worker_reserve ON catalog_products FOR UPDATE TO app_worker
    USING (true) WITH CHECK (true);
CREATE POLICY pool_hold_worker_read ON stock_holds FOR SELECT TO app_worker USING (kind = 'pool_acceptance');
CREATE POLICY pool_hold_worker_update ON stock_holds FOR UPDATE TO app_worker USING (kind = 'pool_acceptance' AND status = 'active')
    WITH CHECK (kind = 'pool_acceptance' AND status = 'released');
CREATE POLICY pool_hold_worker_insert ON stock_holds FOR INSERT TO app_worker
    WITH CHECK (status = 'active' AND (kind = 'pool_acceptance' OR EXISTS (
        SELECT 1 FROM purchase_orders p WHERE p.id = reference_id AND p.pool_id IS NOT NULL)));
CREATE POLICY pool_categories_worker ON categories FOR SELECT TO app_worker USING (true);
CREATE POLICY pool_specs_worker ON category_spec_keys FOR SELECT TO app_worker USING (true);

CREATE FUNCTION public.app_check_pool_orders(target_rfq uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.rfqs r
        JOIN public.demand_pools d ON d.id = r.pool_id AND d.pool_rfq_id = r.id
        JOIN public.quotes q ON q.id = r.accepted_quote_id AND q.id = d.selected_quote_id AND q.rfq_id = r.id
        JOIN public.stock_holds original ON original.id = d.hold_id AND original.kind = 'pool_acceptance'
            AND original.reference_id = d.id AND original.status = 'released'
            AND original.release_reason = 'converted'
            AND (original.supplier_tenant_id, original.product_id, original.quantity) =
                (q.supplier_tenant_id, q.product_id, q.quantity)
        WHERE r.id = target_rfq AND r.status = 'accepted' AND q.status = 'accepted'
          AND d.status IN ('committed','fulfilled')
          AND (SELECT count(*) FROM public.pool_allocations WHERE pool_id = d.id) >= 2
          AND (SELECT count(*) FROM public.purchase_orders WHERE pool_id = d.id) =
              (SELECT count(*) FROM public.pool_allocations WHERE pool_id = d.id)
          AND (SELECT sum(allocated_qty) FROM public.pool_allocations WHERE pool_id = d.id) = q.quantity
          AND NOT EXISTS (
              SELECT 1 FROM public.pool_commitments c
              LEFT JOIN public.pool_allocations x ON x.commitment_id = c.id
              LEFT JOIN public.action_approvals a ON a.id = x.decision_approval_id
              LEFT JOIN public.purchase_orders p ON p.pool_allocation_id = x.id
              LEFT JOIN public.stock_holds h ON h.kind = 'po' AND h.status = 'active' AND h.reference_id = p.id
              WHERE c.pool_id = d.id AND c.status <> 'withdrawn' AND NOT coalesce(
                  c.status = 'converted' AND x.status = 'converted'
                  AND a.tenant_id = c.buyer_tenant_id AND a.action = 'pool.decide_allocation' AND a.status = 'executed'
                  AND a.payload = x.review_payload AND a.approved_at < least(a.expires_at, d.acceptance_deadline)
                  AND x.allocated_qty BETWEEN c.min_qty AND c.desired_qty
                  AND (p.pool_id, p.rfq_id, p.quote_id, p.buyer_tenant_id, p.buyer_item_id, p.quantity, p.unit_price, p.gst_rate) =
                      (d.id, r.id, q.id, c.buyer_tenant_id, c.buyer_item_id, x.allocated_qty, q.unit_price, q.gst_rate)
                  AND (p.supplier_tenant_id, p.product_id, p.delivery_deadline) =
                      (q.supplier_tenant_id, q.product_id, q.delivery_by)
                  AND (h.supplier_tenant_id, h.product_id, h.quantity) = (p.supplier_tenant_id, p.product_id, p.quantity),
                  false))
    ) THEN
        RAISE EXCEPTION 'Pooled orders, approvals and stock reservations are inconsistent' USING ERRCODE = '23514';
    END IF;
END;
$$;
ALTER FUNCTION public.app_check_pool_orders(uuid) OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_check_pool_orders(uuid) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.app_check_individual_hold() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    order_id uuid;
    pool_rfq uuid;
BEGIN
    IF TG_TABLE_NAME = 'stock_holds' THEN
        order_id := NEW.reference_id;
    ELSIF TG_TABLE_NAME = 'rfqs' THEN
        SELECT p.id INTO order_id FROM public.purchase_orders p WHERE p.rfq_id = NEW.id;
    ELSIF TG_TABLE_NAME = 'quotes' THEN
        SELECT p.id INTO order_id FROM public.purchase_orders p WHERE p.quote_id = NEW.id;
    ELSE
        order_id := NEW.id;
    END IF;

    IF TG_TABLE_NAME = 'rfqs' THEN
        SELECT id INTO pool_rfq FROM public.rfqs WHERE id = NEW.id AND kind = 'pool';
    ELSIF TG_TABLE_NAME = 'quotes' THEN
        SELECT id INTO pool_rfq FROM public.rfqs WHERE id = NEW.rfq_id AND kind = 'pool';
    ELSE
        SELECT rfq_id INTO pool_rfq FROM public.purchase_orders WHERE id = order_id AND pool_id IS NOT NULL;
    END IF;
    IF pool_rfq IS NOT NULL THEN
        PERFORM public.app_check_pool_orders(pool_rfq);
        RETURN NULL;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.purchase_orders p
        JOIN public.stock_holds h ON h.kind = 'po' AND h.status = 'active' AND h.reference_id = p.id
          AND (h.supplier_tenant_id, h.product_id, h.quantity) = (p.supplier_tenant_id, p.product_id, p.quantity)
        JOIN public.rfqs r ON r.id = p.rfq_id AND r.status = 'accepted' AND r.accepted_quote_id = p.quote_id
          AND (r.tenant_id, r.buyer_item_id, r.quantity) = (p.buyer_tenant_id, p.buyer_item_id, p.quantity)
          AND p.delivery_deadline <= r.needed_by
          AND (r.budget_unit_price IS NULL OR p.unit_price <= r.budget_unit_price)
        JOIN public.quotes q ON q.id = p.quote_id AND q.rfq_id = r.id AND q.status = 'accepted'
          AND (q.supplier_tenant_id, q.product_id, q.quantity, q.unit_price, q.gst_rate, q.delivery_by) =
              (p.supplier_tenant_id, p.product_id, p.quantity, p.unit_price, p.gst_rate, p.delivery_deadline)
        WHERE p.id = order_id
    ) THEN
        RAISE EXCEPTION 'Purchase order and stock reservation are inconsistent' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION public.app_check_pool_hold() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.demand_pools d JOIN public.quotes q ON q.id = d.selected_quote_id
        WHERE d.id = NEW.reference_id AND d.hold_id = NEW.id AND d.pool_rfq_id = q.rfq_id
          AND d.status = 'allocated_pending' AND d.acceptance_deadline = NEW.expires_at
          AND (q.supplier_tenant_id, q.product_id, q.quantity) =
              (NEW.supplier_tenant_id, NEW.product_id, NEW.quantity)
    ) THEN
        RAISE EXCEPTION 'Pool acceptance hold must match the selected quote' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
ALTER FUNCTION public.app_check_pool_hold() OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_check_pool_hold() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_pool_hold_requires_quote AFTER INSERT ON stock_holds
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.kind = 'pool_acceptance' AND NEW.status = 'active' AND session_user = 'app_worker')
    EXECUTE FUNCTION public.app_check_pool_hold();
