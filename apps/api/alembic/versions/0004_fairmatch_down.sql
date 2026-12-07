DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pool_commitments) OR EXISTS (SELECT 1 FROM demand_pools) THEN
        RAISE EXCEPTION 'Cannot remove FairMatch while commitments or pools exist';
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION public.app_check_individual_hold() RETURNS trigger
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

DROP FUNCTION app_check_pool_orders(uuid);
DROP TRIGGER trg_pool_hold_requires_quote ON stock_holds;
DROP FUNCTION app_check_pool_hold();
DROP POLICY pool_hold_worker_insert ON stock_holds;
DROP POLICY pool_po_worker_read ON purchase_orders;
DROP POLICY pool_po_worker_insert ON purchase_orders;
REVOKE INSERT ON purchase_orders FROM app_worker;
ALTER POLICY po_buyer_insert ON purchase_orders WITH CHECK (buyer_tenant_id = app_current_tenant());
ALTER POLICY po_buyer_cancel ON purchase_orders
    USING (buyer_tenant_id = app_current_tenant() AND status = 'created')
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND status = 'cancelled_buyer');
ALTER POLICY po_cancellation_owner_read ON purchase_orders USING (
    app_current_tenant() IN (buyer_tenant_id, supplier_tenant_id) AND status IN ('created','flagged'));
REVOKE SELECT (pool_id) ON purchase_orders FROM procurement_cancellation_owner;
DROP INDEX uq_po_individual_rfq;
ALTER TABLE purchase_orders DROP COLUMN pool_allocation_id, DROP COLUMN pool_id,
    ADD CONSTRAINT purchase_orders_rfq_id_key UNIQUE (rfq_id);
DROP POLICY pool_rfq_worker_read ON rfqs;
DROP POLICY pool_rfq_worker_insert ON rfqs;
DROP POLICY pool_rfq_worker_update ON rfqs;
DROP POLICY pool_invitation_worker ON rfq_invitations;
DROP POLICY pool_quote_worker_read ON quotes;
DROP POLICY pool_quote_worker_update ON quotes;
DROP POLICY pool_catalog_worker_read ON catalog_products;
DROP POLICY pool_profile_worker_read ON supplier_profiles;
DROP POLICY pool_metrics_worker_read ON supplier_metrics;
DROP POLICY pool_categories_worker ON categories;
DROP POLICY pool_specs_worker ON category_spec_keys;
DROP POLICY pool_worker_items ON items;
DROP POLICY pool_worker_item_lock ON items;
DROP POLICY pool_worker_members ON memberships;
DROP POLICY pool_worker_tenants ON tenants;
DROP POLICY pool_worker_admins ON users;
DROP POLICY pool_product_worker_reserve ON catalog_products;
DROP POLICY pool_hold_worker_read ON stock_holds;
DROP POLICY pool_hold_worker_update ON stock_holds;
REVOKE SELECT ON rfqs, quotes, supplier_profiles, catalog_products, categories, category_spec_keys,
    supplier_metrics, stock_holds FROM app_worker;
REVOKE SELECT (id, tenant_id, category_code, base_unit, specs, archived_at) ON items FROM app_worker;
REVOKE SELECT (tenant_id, user_id, role) ON memberships FROM app_worker;
REVOKE SELECT (id, can_supply) ON tenants FROM app_worker;
REVOKE SELECT (id, is_platform_admin) ON users FROM app_worker;
REVOKE INSERT ON rfqs, rfq_invitations, stock_holds FROM app_worker;
REVOKE UPDATE (accepted_quote_id) ON rfqs FROM app_worker;
REVOKE UPDATE (status, superseded_at) ON quotes FROM app_worker;
REVOKE UPDATE (id) ON items FROM app_worker;
REVOKE UPDATE (reserved_qty) ON catalog_products FROM app_worker;
REVOKE UPDATE (status, released_at, release_reason) ON stock_holds FROM app_worker;
ALTER POLICY rfq_tenant_read ON rfqs USING (
    tenant_id = app_current_tenant() OR (status <> 'draft' AND app_is_rfq_supplier(id)));
ALTER POLICY rfq_worker_expire ON rfqs
    USING (status = 'open' AND response_deadline <= clock_timestamp())
    WITH CHECK (status = 'closed_expired' AND response_deadline <= clock_timestamp());
ALTER TABLE rfqs DROP CONSTRAINT rfqs_kind_check, DROP CONSTRAINT rfqs_pool_mapping;
ALTER TABLE rfqs DROP COLUMN pool_id, DROP COLUMN region_lat,
    DROP COLUMN region_lng, DROP COLUMN region_radius_km,
    ALTER COLUMN tenant_id SET NOT NULL, ALTER COLUMN buyer_item_id SET NOT NULL, ALTER COLUMN created_by SET NOT NULL,
    ADD CONSTRAINT rfqs_kind_check CHECK (kind = 'individual');
DROP FUNCTION app_withdraw_pool_commitment(uuid), app_decide_pool_allocation(uuid, text, boolean, text);
DROP POLICY pool_admin_decision ON action_approvals;
REVOKE UPDATE (status, approved_at, executed_at, idempotency_key) ON action_approvals FROM app_admin;
DROP TABLE pool_allocations, pool_commitments, demand_pools;
DROP FUNCTION app_is_pool_buyer(uuid);
