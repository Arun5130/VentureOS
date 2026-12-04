ALTER TABLE purchase_orders ADD COLUMN received_at timestamptz;
ALTER TABLE purchase_orders ADD CONSTRAINT po_received_at_required CHECK (
    (status = 'received') = (received_at IS NOT NULL)
);

CREATE TABLE goods_receipts (
    id uuid PRIMARY KEY,
    po_id uuid NOT NULL UNIQUE REFERENCES purchase_orders(id) ON DELETE CASCADE,
    movement_id uuid NOT NULL UNIQUE REFERENCES stock_movements(id),
    received_by uuid NOT NULL REFERENCES users(id),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0 AND quantity <> 'NaN'::numeric),
    note text,
    trace_id text,
    received_at timestamptz NOT NULL
);
CREATE TRIGGER trg_goods_receipts_append_only
    BEFORE UPDATE OR DELETE ON goods_receipts
    FOR EACH ROW EXECUTE FUNCTION prevent_append_only_mutation();
CREATE UNIQUE INDEX uq_stock_movements_order_receipt ON stock_movements(reference_id)
    WHERE kind = 'receipt' AND reference_type = 'purchase_order';

ALTER TABLE goods_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE goods_receipts FORCE ROW LEVEL SECURITY;
GRANT SELECT, INSERT ON goods_receipts TO app_tenant;
GRANT SELECT ON goods_receipts TO app_admin;
CREATE POLICY receipt_buyer_read ON goods_receipts FOR SELECT TO app_tenant USING (
    EXISTS (SELECT 1 FROM purchase_orders WHERE id = po_id AND buyer_tenant_id = app_current_tenant())
);
CREATE POLICY receipt_buyer_insert ON goods_receipts FOR INSERT TO app_tenant WITH CHECK (
    received_by = app_current_user_id() AND EXISTS (
        SELECT 1 FROM purchase_orders WHERE id = po_id AND buyer_tenant_id = app_current_tenant()
          AND status IN ('created','flagged')
    )
);
CREATE POLICY receipt_admin_read ON goods_receipts FOR SELECT TO app_admin USING (true);

GRANT UPDATE (status, received_at, updated_at) ON purchase_orders TO app_tenant;
CREATE POLICY po_buyer_receive ON purchase_orders FOR UPDATE TO app_tenant
    USING (buyer_tenant_id = app_current_tenant() AND status IN ('created','flagged'))
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND status = 'received');

GRANT SELECT (id, buyer_tenant_id, supplier_tenant_id, product_id, status, quantity),
    UPDATE (status) ON purchase_orders TO procurement_reservation_owner;
CREATE POLICY po_receipt_owner_read ON purchase_orders FOR SELECT TO procurement_reservation_owner
    USING (buyer_tenant_id = app_current_tenant());
CREATE POLICY po_receipt_owner_lock ON purchase_orders FOR UPDATE TO procurement_reservation_owner
    USING (buyer_tenant_id = app_current_tenant()) WITH CHECK (false);

GRANT SELECT (id, kind, supplier_tenant_id, product_id, reference_id, status, quantity),
    UPDATE (status, released_at, release_reason) ON stock_holds TO procurement_reservation_owner;
CREATE POLICY hold_receipt_read ON stock_holds FOR SELECT TO procurement_reservation_owner USING (
    kind = 'po' AND EXISTS (
        SELECT 1 FROM purchase_orders WHERE id = reference_id AND status IN ('created','flagged')
    )
);
CREATE POLICY hold_receipt_update ON stock_holds FOR UPDATE TO procurement_reservation_owner
    USING (kind = 'po' AND status = 'active' AND EXISTS (
        SELECT 1 FROM purchase_orders WHERE id = reference_id AND status IN ('created','flagged')
    ))
    WITH CHECK (kind = 'po' AND status = 'consumed');

GRANT UPDATE (on_hand, updated_at) ON catalog_products TO procurement_reservation_owner;
-- An archived catalog row can still fulfill an outstanding order.
CREATE POLICY catalog_receipt_read ON catalog_products FOR SELECT TO procurement_reservation_owner
    USING (EXISTS (
        SELECT 1 FROM purchase_orders p
        WHERE p.product_id = catalog_products.id AND p.status IN ('created','flagged')
    ));
CREATE POLICY catalog_receipt_update ON catalog_products FOR UPDATE TO procurement_reservation_owner
    USING (EXISTS (
        SELECT 1 FROM purchase_orders p
        WHERE p.product_id = catalog_products.id AND p.status IN ('created','flagged')
    ))
    WITH CHECK (EXISTS (
        SELECT 1 FROM purchase_orders p
        WHERE p.product_id = catalog_products.id AND p.status IN ('created','flagged')
    ));

CREATE FUNCTION public.app_consume_order_hold(order_id uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    supplier uuid;
    product uuid;
    amount numeric;
    hold_id uuid;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.memberships m JOIN public.tenants t ON t.id = m.tenant_id
        WHERE m.user_id = public.app_current_user_id() AND m.tenant_id = public.app_current_tenant()
          AND m.role IN ('owner', 'buyer') AND t.can_buy
    ) THEN
        RETURN false;
    END IF;

    SELECT p.supplier_tenant_id, p.product_id, p.quantity INTO supplier, product, amount
    FROM public.purchase_orders p WHERE p.id = order_id AND p.status IN ('created','flagged') FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    SELECT h.id INTO hold_id FROM public.stock_holds h
    WHERE h.kind = 'po' AND h.reference_id = order_id AND h.status = 'active'
      AND (h.supplier_tenant_id, h.product_id, h.quantity) = (supplier, product, amount)
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    UPDATE public.catalog_products
    SET on_hand = on_hand - amount, reserved_qty = reserved_qty - amount, updated_at = clock_timestamp()
    WHERE id = product AND supplier_tenant_id = supplier AND reserved_qty >= amount AND on_hand >= amount;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    UPDATE public.stock_holds SET status = 'consumed', released_at = clock_timestamp(), release_reason = 'received'
    WHERE id = hold_id;
    RETURN true;
END;
$$;
ALTER FUNCTION public.app_consume_order_hold(uuid) OWNER TO procurement_reservation_owner;
REVOKE ALL ON FUNCTION public.app_consume_order_hold(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_consume_order_hold(uuid) TO app_tenant;

CREATE FUNCTION public.app_check_order_receipt() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    order_id uuid;
BEGIN
    IF TG_TABLE_NAME = 'goods_receipts' THEN
        order_id := NEW.po_id;
    ELSIF TG_TABLE_NAME = 'stock_holds' THEN
        order_id := NEW.reference_id;
    ELSE
        order_id := NEW.id;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.purchase_orders p
        JOIN public.goods_receipts r ON r.po_id = p.id AND r.quantity = p.quantity AND r.received_at = p.received_at
        JOIN public.stock_movements m ON m.id = r.movement_id AND m.tenant_id = p.buyer_tenant_id
          AND m.item_id = p.buyer_item_id AND m.quantity = p.quantity AND m.kind = 'receipt'
          AND m.reference_type = 'purchase_order' AND m.reference_id = p.id
          AND m.created_by = r.received_by AND m.occurred_at = r.received_at
        JOIN public.stock_holds h ON h.kind = 'po' AND h.reference_id = p.id AND h.status = 'consumed'
          AND (h.supplier_tenant_id, h.product_id, h.quantity) = (p.supplier_tenant_id, p.product_id, p.quantity)
        WHERE p.id = order_id AND p.status = 'received'
    ) THEN
        RAISE EXCEPTION 'Purchase order receipt, ledger, and stock hold are inconsistent' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
ALTER FUNCTION public.app_check_order_receipt() OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_check_order_receipt() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_po_requires_receipt AFTER UPDATE OF status ON purchase_orders
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status = 'received')
    EXECUTE FUNCTION public.app_check_order_receipt();
CREATE CONSTRAINT TRIGGER trg_consumed_hold_requires_receipt AFTER UPDATE OF status ON stock_holds
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.kind = 'po' AND NEW.status = 'consumed')
    EXECUTE FUNCTION public.app_check_order_receipt();
CREATE CONSTRAINT TRIGGER trg_receipt_requires_po AFTER INSERT ON goods_receipts
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.app_check_order_receipt();

GRANT SELECT (id, po_id, received_at) ON goods_receipts TO app_worker;
CREATE POLICY receipt_worker_read ON goods_receipts FOR SELECT TO app_worker USING (true);
GRANT SELECT (id, buyer_tenant_id, supplier_tenant_id, status, delivery_deadline, created_at)
    ON purchase_orders TO app_worker;
CREATE POLICY po_receipt_worker_read ON purchase_orders FOR SELECT TO app_worker USING (status = 'received');
GRANT SELECT (supplier_tenant_id, terminal_outcomes, on_time_full_receipts, lead_time_sum_days, lead_time_count),
    INSERT (supplier_tenant_id, terminal_outcomes, on_time_full_receipts, lead_time_sum_days, lead_time_count),
    UPDATE (terminal_outcomes, on_time_full_receipts, lead_time_sum_days, lead_time_count, updated_at)
    ON supplier_metrics TO app_worker;
CREATE POLICY metrics_receipt_worker ON supplier_metrics TO app_worker USING (true) WITH CHECK (true);
