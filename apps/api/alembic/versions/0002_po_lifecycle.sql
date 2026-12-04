ALTER TABLE purchase_orders
    ADD COLUMN reminder_sent_at timestamptz,
    ADD COLUMN flagged_at timestamptz,
    ADD COLUMN flag_reason varchar(500),
    ADD COLUMN admin_sla_deadline timestamptz,
    ADD COLUMN resolved_by uuid REFERENCES users(id),
    ADD COLUMN resolved_at timestamptz,
    ADD COLUMN resolution_reason varchar(500),
    ADD COLUMN expired_at timestamptz,
    ADD COLUMN lifecycle_event_id uuid UNIQUE,
    ADD CONSTRAINT po_flag_fields CHECK (
        (flagged_at IS NULL) = (flag_reason IS NULL)
        AND (flagged_at IS NULL) = (admin_sla_deadline IS NULL)
        AND (status NOT IN ('flagged','closed_unresolved') OR flagged_at IS NOT NULL)
        AND (admin_sla_deadline IS NULL OR admin_sla_deadline = flagged_at + interval '168 hours')
    ),
    ADD CONSTRAINT po_lifecycle_close_fields CHECK (
        (status = 'expired_non_delivery') = (expired_at IS NOT NULL)
        AND (status = 'closed_unresolved') = (resolved_at IS NOT NULL)
        AND (resolved_at IS NULL) = (resolution_reason IS NULL)
        AND (resolved_at IS NOT NULL OR resolved_by IS NULL)
        AND (status IN ('expired_non_delivery','closed_unresolved')) = (lifecycle_event_id IS NOT NULL)
        AND (expired_at IS NULL OR flagged_at IS NULL)
    );
CREATE INDEX idx_pos_open_delivery ON purchase_orders(delivery_deadline, id) WHERE status = 'created';
CREATE INDEX idx_pos_flagged_sla ON purchase_orders(admin_sla_deadline, id) WHERE status = 'flagged';

GRANT UPDATE (flagged_at, flag_reason, admin_sla_deadline) ON purchase_orders TO app_tenant;
CREATE POLICY po_buyer_flag ON purchase_orders FOR UPDATE TO app_tenant
    USING (buyer_tenant_id = app_current_tenant() AND status = 'created' AND delivery_deadline + interval '168 hours' > statement_timestamp())
    WITH CHECK (buyer_tenant_id = app_current_tenant() AND status = 'flagged'
        AND delivery_deadline + interval '168 hours' > statement_timestamp()
        AND flagged_at = statement_timestamp());

GRANT SELECT (reminder_sent_at, admin_sla_deadline, lifecycle_event_id) ON purchase_orders TO app_worker;
CREATE POLICY po_lifecycle_worker_read ON purchase_orders FOR SELECT TO app_worker
    USING (status IN ('created','flagged','expired_non_delivery'));
GRANT SELECT (non_delivery), INSERT (non_delivery), UPDATE (non_delivery) ON supplier_metrics TO app_worker;

-- Worker and admin may advance the lifecycle only through this function. The owner already releases PO holds.
GRANT SELECT (delivery_deadline, reminder_sent_at, admin_sla_deadline),
    UPDATE (reminder_sent_at, resolved_by, resolved_at, resolution_reason, expired_at, lifecycle_event_id, updated_at)
    ON purchase_orders TO procurement_cancellation_owner;
CREATE POLICY po_lifecycle_owner_read ON purchase_orders FOR SELECT TO procurement_cancellation_owner
    USING (session_user IN ('app_worker','app_admin')
        AND status IN ('created','flagged','expired_non_delivery','closed_unresolved'));
CREATE POLICY po_lifecycle_owner_update ON purchase_orders FOR UPDATE TO procurement_cancellation_owner
    USING (session_user IN ('app_worker','app_admin') AND status IN ('created','flagged'))
    WITH CHECK (session_user IN ('app_worker','app_admin') AND status IN ('created','expired_non_delivery','closed_unresolved'));
CREATE POLICY membership_po_reminder_read ON memberships FOR SELECT TO procurement_cancellation_owner
    USING (session_user = 'app_worker' AND role IN ('owner','buyer'));
GRANT INSERT (id, tenant_id, user_id, kind, payload, created_at) ON notifications TO procurement_cancellation_owner;
CREATE POLICY notification_po_reminder_insert ON notifications FOR INSERT TO procurement_cancellation_owner
    WITH CHECK (session_user = 'app_worker' AND kind = 'po.delivery_reminder');

GRANT INSERT (id, aggregate_type, aggregate_id, event_type, tenant_id, payload, headers)
    ON outbox_events TO procurement_cancellation_owner;
CREATE POLICY outbox_po_lifecycle_insert ON outbox_events FOR INSERT TO procurement_cancellation_owner
    WITH CHECK (session_user IN ('app_worker','app_admin') AND aggregate_type = 'po'
                AND event_type IN ('po.expired','po.closed_unresolved'));

CREATE FUNCTION public.app_advance_po_lifecycle(
    order_id uuid, event_id uuid, admin_reason text, trace text
) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    po record;
    hold_id uuid;
    advanced_at timestamptz;
    next_status text;
    reason text;
    event_name text;
    reviewer uuid;
BEGIN
    IF session_user = 'app_admin' THEN
        reviewer := public.app_current_user_id();
        IF reviewer IS NULL OR public.app_current_tenant() IS NOT NULL OR nullif(btrim(admin_reason), '') IS NULL THEN
            RETURN NULL;
        END IF;
    ELSIF session_user <> 'app_worker' OR admin_reason IS NOT NULL THEN
        RETURN NULL;
    END IF;

    SELECT p.status, p.buyer_tenant_id, p.supplier_tenant_id, p.product_id, p.quantity,
           p.delivery_deadline, p.admin_sla_deadline, p.reminder_sent_at INTO po
    FROM public.purchase_orders p WHERE p.id = order_id AND p.status IN ('created','flagged')
    FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    advanced_at := clock_timestamp();
    IF session_user = 'app_admin' THEN
        IF po.status <> 'flagged' THEN
            RETURN NULL;
        END IF;
        next_status := 'closed_unresolved';
        reason := admin_reason;
    ELSIF po.status = 'flagged' AND po.admin_sla_deadline <= advanced_at THEN
        next_status := 'closed_unresolved';
        reason := 'Administrator review deadline elapsed';
    ELSIF po.status = 'created' AND po.delivery_deadline + interval '168 hours' <= advanced_at THEN
        next_status := 'expired_non_delivery';
    ELSIF po.status = 'created' AND po.reminder_sent_at IS NULL
        AND po.delivery_deadline + interval '120 hours' <= advanced_at THEN
        INSERT INTO public.notifications (id, tenant_id, user_id, kind, payload, created_at)
        SELECT gen_random_uuid(), m.tenant_id, m.user_id, 'po.delivery_reminder',
               jsonb_build_object('po_id', order_id, 'delivery_deadline', po.delivery_deadline), advanced_at
        FROM public.memberships m WHERE m.tenant_id = po.buyer_tenant_id AND m.role IN ('owner','buyer');
        UPDATE public.purchase_orders SET reminder_sent_at = advanced_at, updated_at = advanced_at WHERE id = order_id;
        RETURN 'reminded';
    ELSE
        RETURN NULL;
    END IF;

    SELECT h.id INTO hold_id FROM public.stock_holds h
    WHERE h.kind = 'po' AND h.reference_id = order_id AND h.status = 'active'
      AND (h.supplier_tenant_id, h.product_id, h.quantity) = (po.supplier_tenant_id, po.product_id, po.quantity)
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Missing active hold on purchase order' USING ERRCODE = '23514';
    END IF;
    UPDATE public.catalog_products SET reserved_qty = reserved_qty - po.quantity, updated_at = advanced_at
    WHERE id = po.product_id AND supplier_tenant_id = po.supplier_tenant_id AND reserved_qty >= po.quantity;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Missing reserved stock on purchase order' USING ERRCODE = '23514';
    END IF;
    UPDATE public.stock_holds SET status = 'released', released_at = advanced_at, release_reason = next_status
    WHERE id = hold_id;
    UPDATE public.purchase_orders SET status = next_status, updated_at = advanced_at, lifecycle_event_id = event_id,
        expired_at = CASE WHEN next_status = 'expired_non_delivery' THEN advanced_at END,
        resolved_at = CASE WHEN next_status = 'closed_unresolved' THEN advanced_at END,
        resolved_by = reviewer, resolution_reason = reason
    WHERE id = order_id;

    event_name := CASE WHEN next_status = 'expired_non_delivery' THEN 'po.expired' ELSE 'po.closed_unresolved' END;
    INSERT INTO public.outbox_events (id, aggregate_type, aggregate_id, event_type, tenant_id, payload, headers)
    VALUES (event_id, 'po', order_id, event_name, po.buyer_tenant_id,
            jsonb_build_object('po_id', order_id, 'status', next_status),
            jsonb_strip_nulls(jsonb_build_object('trace_id', trace)));
    RETURN next_status;
END;
$$;
ALTER FUNCTION public.app_advance_po_lifecycle(uuid, uuid, text, text) OWNER TO procurement_cancellation_owner;
REVOKE ALL ON FUNCTION public.app_advance_po_lifecycle(uuid, uuid, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.app_advance_po_lifecycle(uuid, uuid, text, text) TO app_admin, app_worker;

CREATE FUNCTION public.app_check_po_lifecycle_close() RETURNS trigger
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
          AND h.released_at = coalesce(p.expired_at, p.resolved_at) AND h.release_reason = p.status
        JOIN public.outbox_events e ON e.id = p.lifecycle_event_id AND e.aggregate_id = p.id
          AND e.aggregate_type = 'po' AND e.event_version = 1 AND e.tenant_id = p.buyer_tenant_id
          AND e.event_type = CASE WHEN p.status = 'expired_non_delivery' THEN 'po.expired' ELSE 'po.closed_unresolved' END
        WHERE p.id = order_id AND p.status IN ('expired_non_delivery','closed_unresolved')
    ) THEN
        RAISE EXCEPTION 'Purchase order closure, stock release, and event are inconsistent' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
ALTER FUNCTION public.app_check_po_lifecycle_close() OWNER TO app_admin;
REVOKE ALL ON FUNCTION public.app_check_po_lifecycle_close() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_po_requires_lifecycle_release AFTER UPDATE OF status ON purchase_orders
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status IN ('expired_non_delivery','closed_unresolved'))
    EXECUTE FUNCTION public.app_check_po_lifecycle_close();
CREATE CONSTRAINT TRIGGER trg_hold_requires_lifecycle_close AFTER UPDATE OF status ON stock_holds
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (
        NEW.kind = 'po' AND NEW.status = 'released' AND NEW.release_reason IN ('expired_non_delivery','closed_unresolved')
    ) EXECUTE FUNCTION public.app_check_po_lifecycle_close();
