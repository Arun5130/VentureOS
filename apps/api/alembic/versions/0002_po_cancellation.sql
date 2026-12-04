ALTER TABLE purchase_orders
    ADD COLUMN cancelled_at timestamptz,
    ADD COLUMN cancel_reason varchar(500),
    ADD COLUMN cancellation_event_id uuid UNIQUE,
    ADD CONSTRAINT po_cancellation_fields CHECK (
        (status IN ('cancelled_buyer','cancelled_supplier')) = (cancelled_at IS NOT NULL)
        AND (cancelled_at IS NULL) = (cancellation_event_id IS NULL)
        AND (cancelled_at IS NOT NULL OR cancel_reason IS NULL)
    );

GRANT UPDATE (cancelled_at, cancel_reason, cancellation_event_id) ON purchase_orders TO app_tenant;
CREATE POLICY po_buyer_cancel ON purchase_orders FOR UPDATE TO app_tenant
    USING (buyer_tenant_id = app_current_tenant() AND status = 'created')
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND status = 'cancelled_buyer');
CREATE POLICY po_supplier_cancel ON purchase_orders FOR UPDATE TO app_tenant
    USING (supplier_tenant_id = app_current_tenant() AND status IN ('created','flagged'))
    WITH CHECK (supplier_tenant_id = app_current_tenant() AND status = 'cancelled_supplier');

-- Release has its own grants so receipt and reservation retain their existing tenant boundaries.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'procurement_cancellation_owner') THEN
        CREATE ROLE procurement_cancellation_owner NOLOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END;
$$;
GRANT USAGE ON SCHEMA public TO procurement_cancellation_owner;
GRANT SELECT (id, can_buy, can_supply) ON tenants TO procurement_cancellation_owner;
GRANT SELECT (tenant_id, user_id, role) ON memberships TO procurement_cancellation_owner;
GRANT SELECT (id, buyer_tenant_id, supplier_tenant_id, product_id, status, quantity), UPDATE (status)
    ON purchase_orders TO procurement_cancellation_owner;
GRANT SELECT (id, kind, supplier_tenant_id, product_id, reference_id, status, quantity),
    UPDATE (status, released_at, release_reason) ON stock_holds TO procurement_cancellation_owner;
GRANT SELECT (id, supplier_tenant_id, reserved_qty), UPDATE (reserved_qty, updated_at)
    ON catalog_products TO procurement_cancellation_owner;

CREATE POLICY tenant_cancellation_read ON tenants FOR SELECT TO procurement_cancellation_owner
    USING (id = app_current_tenant());
CREATE POLICY membership_cancellation_read ON memberships FOR SELECT TO procurement_cancellation_owner
    USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id());
CREATE POLICY po_cancellation_owner_read ON purchase_orders FOR SELECT TO procurement_cancellation_owner
    USING (app_current_tenant() IN (buyer_tenant_id, supplier_tenant_id) AND status IN ('created','flagged'));
CREATE POLICY po_cancellation_owner_lock ON purchase_orders FOR UPDATE TO procurement_cancellation_owner
    USING (app_current_tenant() IN (buyer_tenant_id, supplier_tenant_id)) WITH CHECK (false);
CREATE POLICY hold_cancellation_read ON stock_holds FOR SELECT TO procurement_cancellation_owner
    USING (kind = 'po' AND EXISTS (SELECT 1 FROM purchase_orders WHERE id = reference_id));
CREATE POLICY hold_cancellation_release ON stock_holds FOR UPDATE TO procurement_cancellation_owner
    USING (kind = 'po' AND status = 'active' AND EXISTS (SELECT 1 FROM purchase_orders WHERE id = reference_id))
    WITH CHECK (kind = 'po' AND status = 'released');
CREATE POLICY product_cancellation_read ON catalog_products FOR SELECT TO procurement_cancellation_owner
    USING (EXISTS (SELECT 1 FROM purchase_orders WHERE product_id = catalog_products.id));
CREATE POLICY product_cancellation_release ON catalog_products FOR UPDATE TO procurement_cancellation_owner
    USING (EXISTS (SELECT 1 FROM purchase_orders WHERE product_id = catalog_products.id))
    WITH CHECK (EXISTS (SELECT 1 FROM purchase_orders WHERE product_id = catalog_products.id));

CREATE FUNCTION public.app_release_order_hold(order_id uuid, supplier_cancels boolean) RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    supplier uuid;
    product uuid;
    amount numeric;
    hold_id uuid;
    release_time timestamptz;
BEGIN
    IF supplier_cancels IS NULL OR NOT EXISTS (
        SELECT 1 FROM public.memberships m JOIN public.tenants t ON t.id = m.tenant_id
        WHERE m.user_id = public.app_current_user_id() AND m.tenant_id = public.app_current_tenant()
          AND CASE WHEN supplier_cancels THEN m.role IN ('owner','supplier') AND t.can_supply
                   ELSE m.role IN ('owner','buyer') AND t.can_buy END
    ) THEN
        RETURN NULL;
    END IF;

    SELECT p.supplier_tenant_id, p.product_id, p.quantity INTO supplier, product, amount
    FROM public.purchase_orders p
    WHERE p.id = order_id AND (
        (supplier_cancels AND p.supplier_tenant_id = public.app_current_tenant() AND p.status IN ('created','flagged'))
        OR (NOT supplier_cancels AND p.buyer_tenant_id = public.app_current_tenant() AND p.status = 'created')
    )
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    SELECT h.id INTO hold_id FROM public.stock_holds h
    WHERE h.kind = 'po' AND h.reference_id = order_id AND h.status = 'active'
      AND (h.supplier_tenant_id, h.product_id, h.quantity) = (supplier, product, amount)
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    release_time := clock_timestamp();
    UPDATE public.catalog_products SET reserved_qty = reserved_qty - amount, updated_at = release_time
    WHERE id = product AND supplier_tenant_id = supplier AND reserved_qty >= amount;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    UPDATE public.stock_holds SET status = 'released', released_at = release_time,
        release_reason = CASE WHEN supplier_cancels THEN 'cancelled_supplier' ELSE 'cancelled_buyer' END
    WHERE id = hold_id;
    RETURN release_time;
END;
$$;
ALTER FUNCTION public.app_release_order_hold(uuid, boolean) OWNER TO procurement_cancellation_owner;
REVOKE ALL ON FUNCTION public.app_release_order_hold(uuid, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_release_order_hold(uuid, boolean) TO app_tenant;

CREATE FUNCTION public.app_check_order_cancellation() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    order_id uuid;
BEGIN
    IF TG_TABLE_NAME = 'stock_holds' THEN
        order_id := NEW.reference_id;
    ELSE
        order_id := NEW.id;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.purchase_orders p
        JOIN public.stock_holds h ON h.kind = 'po' AND h.reference_id = p.id AND h.status = 'released'
          AND (h.supplier_tenant_id, h.product_id, h.quantity) = (p.supplier_tenant_id, p.product_id, p.quantity)
          AND h.released_at = p.cancelled_at AND h.release_reason = p.status
        JOIN public.outbox_events e ON e.id = p.cancellation_event_id AND e.aggregate_id = p.id
          AND e.aggregate_type = 'po' AND e.event_type = 'po.cancelled' AND e.event_version = 1
          AND e.tenant_id = CASE WHEN p.status = 'cancelled_buyer' THEN p.buyer_tenant_id ELSE p.supplier_tenant_id END
        WHERE p.id = order_id AND p.status IN ('cancelled_buyer','cancelled_supplier')
    ) THEN
        RAISE EXCEPTION 'Purchase order cancellation, stock release, and event are inconsistent' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
ALTER FUNCTION public.app_check_order_cancellation() OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_check_order_cancellation() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_cancelled_po_requires_release AFTER UPDATE OF status ON purchase_orders
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status IN ('cancelled_buyer','cancelled_supplier'))
    EXECUTE FUNCTION public.app_check_order_cancellation();
CREATE CONSTRAINT TRIGGER trg_released_po_hold_requires_cancellation AFTER UPDATE OF status ON stock_holds
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.kind = 'po' AND NEW.status = 'released' AND NEW.release_reason IN ('cancelled_buyer','cancelled_supplier'))
    EXECUTE FUNCTION public.app_check_order_cancellation();

GRANT SELECT (cancellation_event_id) ON purchase_orders TO app_worker;
CREATE POLICY po_cancellation_worker_read ON purchase_orders FOR SELECT TO app_worker
    USING (status = 'cancelled_supplier');
GRANT SELECT (supplier_cancels), INSERT (supplier_cancels), UPDATE (supplier_cancels)
    ON supplier_metrics TO app_worker;
