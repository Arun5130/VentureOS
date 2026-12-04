DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'procurement_reservation_owner') THEN
        CREATE ROLE procurement_reservation_owner NOLOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END;
$$;
GRANT USAGE ON SCHEMA public TO procurement_reservation_owner;

ALTER TABLE rfqs ADD COLUMN scoring_weights jsonb NOT NULL
    DEFAULT '{"price":"0.40","lead_time":"0.25","reliability":"0.20","moq_fit":"0.15"}'::jsonb;
ALTER TABLE rfqs ADD COLUMN accepted_quote_id uuid REFERENCES quotes(id);
ALTER TABLE rfqs ADD CONSTRAINT rfqs_accepted_quote_required CHECK (
    (status = 'accepted') = (accepted_quote_id IS NOT NULL)
);
GRANT INSERT (scoring_weights) ON rfqs TO app_tenant;
GRANT UPDATE (accepted_quote_id) ON rfqs TO app_tenant;
ALTER POLICY rfq_buyer_update ON rfqs WITH CHECK (
    tenant_id = app_current_tenant()
    AND (status IN ('open','cancelled','accepted') OR
         (status = 'closed_expired' AND response_deadline <= clock_timestamp()))
);

CREATE POLICY quote_buyer_finalize ON quotes FOR UPDATE TO app_tenant
    USING (status = 'active' AND EXISTS (SELECT 1 FROM rfqs WHERE id = rfq_id AND tenant_id = app_current_tenant()))
    WITH CHECK (status IN ('accepted','superseded') AND EXISTS (
        SELECT 1 FROM rfqs WHERE id = rfq_id AND tenant_id = app_current_tenant()
    ));
CREATE UNIQUE INDEX uq_quotes_accepted ON quotes(rfq_id) WHERE status = 'accepted';

GRANT SELECT (id, tenant_id, status, response_deadline), UPDATE (status, closed_at, updated_at) ON rfqs TO app_worker;
CREATE POLICY rfq_worker_read ON rfqs FOR SELECT TO app_worker
    USING (status IN ('open', 'closed_expired') AND response_deadline <= clock_timestamp());
CREATE POLICY rfq_worker_expire ON rfqs FOR UPDATE TO app_worker
    USING (status = 'open' AND response_deadline <= clock_timestamp())
    WITH CHECK (status = 'closed_expired' AND response_deadline <= clock_timestamp());

CREATE TABLE purchase_orders (
    id uuid PRIMARY KEY,
    quote_id uuid NOT NULL REFERENCES quotes(id),
    rfq_id uuid NOT NULL UNIQUE REFERENCES rfqs(id),
    buyer_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    buyer_item_id uuid NOT NULL,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    product_id uuid NOT NULL,
    status text NOT NULL DEFAULT 'created' CHECK (
        status IN ('created','received','cancelled_buyer','cancelled_supplier','expired_non_delivery','flagged','closed_unresolved')
    ),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0 AND quantity <> 'NaN'::numeric),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0 AND unit_price <> 'NaN'::numeric),
    gst_rate numeric(5,2) NOT NULL CHECK (gst_rate IN (0,5,12,18,28)),
    line_net numeric(14,2) NOT NULL,
    line_tax numeric(14,2) NOT NULL,
    line_total numeric(14,2) NOT NULL,
    currency text NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    delivery_deadline timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (buyer_tenant_id, buyer_item_id) REFERENCES items(tenant_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (supplier_tenant_id, product_id) REFERENCES catalog_products(supplier_tenant_id, id),
    CHECK (line_net = round(quantity * unit_price, 2)
        AND line_tax = round(line_net * gst_rate / 100, 2)
        AND line_total = line_net + line_tax)
);
CREATE INDEX idx_pos_buyer ON purchase_orders(buyer_tenant_id, status);
CREATE INDEX idx_pos_supplier ON purchase_orders(supplier_tenant_id, status);

CREATE TABLE supplier_metrics (
    supplier_tenant_id uuid PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    terminal_outcomes int NOT NULL DEFAULT 0 CHECK (terminal_outcomes >= 0),
    on_time_full_receipts int NOT NULL DEFAULT 0 CHECK (on_time_full_receipts BETWEEN 0 AND terminal_outcomes),
    supplier_cancels int NOT NULL DEFAULT 0,
    non_delivery int NOT NULL DEFAULT 0,
    lead_time_sum_days numeric(14,3) NOT NULL DEFAULT 0,
    lead_time_count int NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

ALTER TABLE purchase_orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE purchase_orders FORCE ROW LEVEL SECURITY;
ALTER TABLE supplier_metrics ENABLE ROW LEVEL SECURITY;
ALTER TABLE supplier_metrics FORCE ROW LEVEL SECURITY;
GRANT SELECT ON purchase_orders TO app_tenant, app_admin;
GRANT INSERT (id, quote_id, rfq_id, buyer_tenant_id, buyer_item_id, supplier_tenant_id, product_id,
              quantity, unit_price, gst_rate, line_net, line_tax, line_total, delivery_deadline)
    ON purchase_orders TO app_tenant;
GRANT SELECT (supplier_tenant_id, terminal_outcomes, on_time_full_receipts) ON supplier_metrics TO app_tenant;
GRANT SELECT ON supplier_metrics TO app_admin;

CREATE POLICY po_party_read ON purchase_orders FOR SELECT TO app_tenant
    USING (app_current_tenant() IN (buyer_tenant_id, supplier_tenant_id));
CREATE POLICY po_buyer_insert ON purchase_orders FOR INSERT TO app_tenant
    WITH CHECK (buyer_tenant_id = app_current_tenant());
CREATE POLICY po_admin_read ON purchase_orders FOR SELECT TO app_admin USING (true);
CREATE POLICY metrics_marketplace_read ON supplier_metrics FOR SELECT TO app_tenant USING (true);
CREATE POLICY metrics_admin_read ON supplier_metrics FOR SELECT TO app_admin USING (true);

GRANT SELECT (id, can_buy) ON tenants TO procurement_reservation_owner;
GRANT SELECT (tenant_id, user_id, role) ON memberships TO procurement_reservation_owner;
GRANT SELECT (id, kind, tenant_id, status, response_deadline),
    UPDATE (status) ON rfqs TO procurement_reservation_owner;
GRANT SELECT (id, rfq_id, supplier_tenant_id, product_id, status, quantity, valid_until),
    UPDATE (status) ON quotes TO procurement_reservation_owner;
GRANT SELECT (id, supplier_tenant_id, archived_at, on_hand, reserved_qty),
    UPDATE (reserved_qty) ON catalog_products TO procurement_reservation_owner;
GRANT INSERT (id, kind, supplier_tenant_id, product_id, reference_id, quantity)
    ON stock_holds TO procurement_reservation_owner;
CREATE POLICY tenant_reservation_read ON tenants FOR SELECT TO procurement_reservation_owner
    USING (id = app_current_tenant());
CREATE POLICY membership_reservation_read ON memberships FOR SELECT TO procurement_reservation_owner
    USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id());
CREATE POLICY rfq_reservation_read ON rfqs FOR SELECT TO procurement_reservation_owner
    USING (tenant_id = app_current_tenant());
CREATE POLICY rfq_reservation_lock ON rfqs FOR UPDATE TO procurement_reservation_owner
    USING (tenant_id = app_current_tenant()) WITH CHECK (false);
CREATE POLICY quote_reservation_read ON quotes FOR SELECT TO procurement_reservation_owner
    USING (EXISTS (SELECT 1 FROM rfqs WHERE id = rfq_id));
CREATE POLICY quote_reservation_lock ON quotes FOR UPDATE TO procurement_reservation_owner
    USING (EXISTS (SELECT 1 FROM rfqs WHERE id = rfq_id)) WITH CHECK (false);
CREATE POLICY catalog_reservation_read ON catalog_products FOR SELECT TO procurement_reservation_owner
    USING (archived_at IS NULL);
CREATE POLICY catalog_reservation_write ON catalog_products FOR UPDATE TO procurement_reservation_owner
    USING (archived_at IS NULL) WITH CHECK (archived_at IS NULL);
CREATE POLICY hold_reservation_insert ON stock_holds FOR INSERT TO procurement_reservation_owner
    WITH CHECK (kind = 'po' AND status = 'active' AND expires_at IS NULL);

CREATE FUNCTION public.app_reserve_individual_quote(quote_id uuid, planned_po_id uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    target_rfq uuid;
    request_status text;
    request_deadline timestamptz;
    quote_status text;
    quote_deadline timestamptz;
    supplier uuid;
    product uuid;
    amount numeric;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.memberships m JOIN public.tenants t ON t.id = m.tenant_id
        WHERE m.user_id = public.app_current_user_id() AND m.tenant_id = public.app_current_tenant()
          AND m.role IN ('owner', 'buyer') AND t.can_buy
    ) THEN
        RETURN 'missing';
    END IF;

    SELECT q.rfq_id INTO target_rfq FROM public.quotes q WHERE q.id = quote_id;
    IF NOT FOUND THEN
        RETURN 'missing';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('rfq:' || target_rfq::text, 0));

    SELECT r.status, r.response_deadline INTO request_status, request_deadline
    FROM public.rfqs r WHERE r.id = target_rfq AND r.kind = 'individual' FOR UPDATE;
    IF request_status IS DISTINCT FROM 'open' OR request_deadline <= clock_timestamp() THEN
        RETURN 'closed';
    END IF;

    SELECT q.status, q.valid_until, q.supplier_tenant_id, q.product_id, q.quantity
    INTO quote_status, quote_deadline, supplier, product, amount
    FROM public.quotes q WHERE q.id = quote_id FOR UPDATE;
    IF quote_status IS DISTINCT FROM 'active' OR quote_deadline <= clock_timestamp() THEN
        RETURN 'stale';
    END IF;

    UPDATE public.catalog_products
    SET reserved_qty = reserved_qty + amount
    WHERE id = product AND supplier_tenant_id = supplier AND archived_at IS NULL
      AND on_hand - reserved_qty >= amount;
    IF NOT FOUND THEN
        RETURN 'unavailable';
    END IF;
    -- If waiting for stock crossed a deadline, abort the update before returning control.
    IF least(request_deadline, quote_deadline) <= clock_timestamp() THEN
        UPDATE public.catalog_products SET reserved_qty = reserved_qty - amount
        WHERE id = product AND supplier_tenant_id = supplier;
        RETURN CASE WHEN request_deadline <= clock_timestamp() THEN 'closed' ELSE 'stale' END;
    END IF;

    INSERT INTO public.stock_holds (id, kind, supplier_tenant_id, product_id, reference_id, quantity)
    VALUES (planned_po_id, 'po', supplier, product, planned_po_id, amount);
    RETURN 'reserved';
END;
$$;
ALTER FUNCTION public.app_reserve_individual_quote(uuid, uuid) OWNER TO procurement_reservation_owner;
REVOKE ALL ON FUNCTION public.app_reserve_individual_quote(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_reserve_individual_quote(uuid, uuid) TO app_tenant;

-- Both insert paths must commit with one matching order, hold, quote and RFQ.
CREATE FUNCTION public.app_check_individual_hold() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    order_id uuid;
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
ALTER FUNCTION public.app_check_individual_hold() OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_check_individual_hold() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_hold_requires_order AFTER INSERT ON stock_holds
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.kind = 'po' AND NEW.status = 'active')
    EXECUTE FUNCTION public.app_check_individual_hold();
CREATE CONSTRAINT TRIGGER trg_order_requires_hold AFTER INSERT ON purchase_orders
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.app_check_individual_hold();
CREATE CONSTRAINT TRIGGER trg_rfq_accept_requires_order AFTER UPDATE OF status ON rfqs
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status = 'accepted')
    EXECUTE FUNCTION public.app_check_individual_hold();
CREATE CONSTRAINT TRIGGER trg_quote_accept_requires_order AFTER UPDATE OF status ON quotes
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status = 'accepted')
    EXECUTE FUNCTION public.app_check_individual_hold();
