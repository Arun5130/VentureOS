CREATE TABLE supplier_profiles (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    display_name text NOT NULL,
    description text,
    address_text text NOT NULL,
    latitude double precision NOT NULL CHECK (latitude BETWEEN -90 AND 90),
    longitude double precision NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    gstin text,
    verification_status text NOT NULL DEFAULT 'unverified' CHECK (verification_status IN ('unverified','pending','verified','rejected')),
    verified_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_supplier_latlng ON supplier_profiles(latitude, longitude);

CREATE TABLE catalog_products (
    id uuid PRIMARY KEY,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    category_code text NOT NULL REFERENCES categories(code),
    name text NOT NULL,
    specs jsonb NOT NULL DEFAULT '{}'::jsonb,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    pack_size numeric(14,3) CHECK (pack_size > 0),
    moq numeric(14,3) NOT NULL CHECK (moq > 0),
    allocation_step numeric(14,3) NOT NULL DEFAULT 0.001 CHECK (allocation_step > 0),
    lead_time_days int NOT NULL CHECK (lead_time_days >= 0),
    on_hand numeric(14,3) NOT NULL DEFAULT 0 CHECK (on_hand >= 0),
    reserved_qty numeric(14,3) NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    gst_rate numeric(5,2) NOT NULL DEFAULT 0 CHECK (gst_rate IN (0,5,12,18,28)),
    embedding vector(1536),
    embedding_status text NOT NULL DEFAULT 'pending' CHECK (embedding_status IN ('pending','ready','failed')),
    search_text text NOT NULL,
    archived_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (reserved_qty <= on_hand),
    CHECK (pack_size <> 'NaN'::numeric AND moq <> 'NaN'::numeric AND allocation_step <> 'NaN'::numeric
           AND on_hand <> 'NaN'::numeric AND reserved_qty <> 'NaN'::numeric),
    UNIQUE (supplier_tenant_id, id)
);
CREATE INDEX idx_catalog_supplier ON catalog_products(supplier_tenant_id);
CREATE INDEX idx_catalog_search_trgm ON catalog_products USING gin (search_text gin_trgm_ops);
CREATE INDEX idx_catalog_category ON catalog_products(category_code);

CREATE TABLE price_tiers (
    id uuid PRIMARY KEY,
    product_id uuid NOT NULL REFERENCES catalog_products(id) ON DELETE CASCADE,
    min_qty numeric(14,3) NOT NULL CHECK (min_qty > 0),
    max_qty numeric(14,3) CHECK (max_qty IS NULL OR max_qty > min_qty),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (min_qty <> 'NaN'::numeric AND max_qty <> 'NaN'::numeric AND unit_price <> 'NaN'::numeric),
    EXCLUDE USING gist (product_id WITH =, numrange(min_qty, max_qty, '[)') WITH &&)
);

CREATE TABLE stock_holds (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('po','pool_acceptance')),
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    product_id uuid NOT NULL,
    reference_id uuid NOT NULL,
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','released','consumed')),
    expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    released_at timestamptz,
    release_reason text,
    FOREIGN KEY (supplier_tenant_id, product_id) REFERENCES catalog_products(supplier_tenant_id, id) ON DELETE CASCADE,
    CHECK (
        (kind = 'pool_acceptance' AND expires_at IS NOT NULL)
        OR (kind = 'po' AND expires_at IS NULL)
    )
);
CREATE UNIQUE INDEX uq_holds_active_ref ON stock_holds(kind, reference_id) WHERE status = 'active';
CREATE INDEX idx_holds_product_active ON stock_holds(product_id) WHERE status = 'active';
CREATE INDEX idx_holds_expiry ON stock_holds(expires_at) WHERE status = 'active' AND expires_at IS NOT NULL;

ALTER TABLE supplier_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE supplier_profiles FORCE ROW LEVEL SECURITY;
ALTER TABLE catalog_products ENABLE ROW LEVEL SECURITY;
ALTER TABLE catalog_products FORCE ROW LEVEL SECURITY;
ALTER TABLE price_tiers ENABLE ROW LEVEL SECURITY;
ALTER TABLE price_tiers FORCE ROW LEVEL SECURITY;
ALTER TABLE stock_holds ENABLE ROW LEVEL SECURITY;
ALTER TABLE stock_holds FORCE ROW LEVEL SECURITY;

GRANT SELECT ON supplier_profiles, catalog_products, price_tiers, stock_holds TO app_tenant, app_admin;
GRANT INSERT (tenant_id, display_name, description, address_text, latitude, longitude, gstin)
    ON supplier_profiles TO app_tenant;
GRANT UPDATE (display_name, description, address_text, latitude, longitude, gstin, updated_at)
    ON supplier_profiles TO app_tenant;
GRANT INSERT (
    id, supplier_tenant_id, category_code, name, specs, base_unit, pack_size, moq,
    allocation_step, lead_time_days, on_hand, gst_rate, search_text
) ON catalog_products TO app_tenant;
GRANT INSERT, DELETE ON price_tiers TO app_tenant;

CREATE POLICY supplier_profiles_marketplace_select ON supplier_profiles FOR SELECT TO app_tenant USING (true);
CREATE POLICY supplier_profiles_tenant_insert ON supplier_profiles FOR INSERT TO app_tenant
    WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY supplier_profiles_tenant_update ON supplier_profiles FOR UPDATE TO app_tenant
    USING (tenant_id = app_current_tenant()) WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY supplier_profiles_admin_read ON supplier_profiles FOR SELECT TO app_admin USING (true);

CREATE POLICY catalog_marketplace_select ON catalog_products FOR SELECT TO app_tenant
    USING (archived_at IS NULL OR supplier_tenant_id = app_current_tenant());
CREATE POLICY catalog_tenant_insert ON catalog_products FOR INSERT TO app_tenant
    WITH CHECK (supplier_tenant_id = app_current_tenant());
CREATE POLICY catalog_tenant_update ON catalog_products FOR UPDATE TO app_tenant
    USING (supplier_tenant_id = app_current_tenant() AND archived_at IS NULL)
    WITH CHECK (supplier_tenant_id = app_current_tenant());
CREATE POLICY catalog_admin_read ON catalog_products FOR SELECT TO app_admin USING (true);

CREATE POLICY price_tiers_marketplace_select ON price_tiers FOR SELECT TO app_tenant
    USING (EXISTS (SELECT 1 FROM catalog_products p WHERE p.id = product_id));
CREATE POLICY price_tiers_tenant_insert ON price_tiers FOR INSERT TO app_tenant
    WITH CHECK (EXISTS (
        SELECT 1 FROM catalog_products p WHERE p.id = product_id AND p.supplier_tenant_id = app_current_tenant()
          AND p.archived_at IS NULL
    ));
CREATE POLICY price_tiers_tenant_delete ON price_tiers FOR DELETE TO app_tenant
    USING (EXISTS (
        SELECT 1 FROM catalog_products p WHERE p.id = product_id AND p.supplier_tenant_id = app_current_tenant()
          AND p.archived_at IS NULL
    ));
CREATE POLICY price_tiers_admin_read ON price_tiers FOR SELECT TO app_admin USING (true);

CREATE POLICY stock_holds_supplier_read ON stock_holds FOR SELECT TO app_tenant
    USING (supplier_tenant_id = app_current_tenant());
CREATE POLICY stock_holds_admin_read ON stock_holds FOR SELECT TO app_admin USING (true);

GRANT UPDATE (
    category_code, name, specs, base_unit, pack_size, moq, allocation_step,
    lead_time_days, on_hand, gst_rate, search_text, archived_at, updated_at
) ON catalog_products TO app_tenant;

CREATE FUNCTION app_reset_catalog_embedding() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    NEW.embedding := NULL;
    NEW.embedding_status := 'pending';
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_reset_catalog_embedding
    BEFORE UPDATE OF search_text ON catalog_products
    FOR EACH ROW WHEN (OLD.search_text IS DISTINCT FROM NEW.search_text)
    EXECUTE FUNCTION app_reset_catalog_embedding();

-- Verification requests are authoritative. Keep the public badge in sync on both review and first profile creation.
GRANT UPDATE (verification_status, verified_at) ON supplier_profiles TO app_admin;
CREATE POLICY supplier_profiles_admin_badge ON supplier_profiles FOR UPDATE TO app_admin
    USING (true) WITH CHECK (true);

CREATE FUNCTION public.app_sync_supplier_badge() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    supplier_id uuid;
    badge text;
    approved_at timestamptz;
BEGIN
    IF TG_TABLE_NAME = 'supplier_profiles' THEN
        supplier_id := NEW.tenant_id;
    ELSE
        supplier_id := NEW.supplier_tenant_id;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended('supplier-verification:' || supplier_id::text, 0));
    SELECT CASE status WHEN 'approved' THEN 'verified' ELSE status END,
           CASE WHEN status = 'approved' THEN reviewed_at END
    INTO badge, approved_at
    FROM public.verification_requests
    WHERE supplier_tenant_id = supplier_id
    ORDER BY created_at DESC, id DESC LIMIT 1;

    IF TG_TABLE_NAME = 'supplier_profiles' THEN
        NEW.verification_status := COALESCE(badge, 'unverified');
        NEW.verified_at := approved_at;
        RETURN NEW;
    END IF;

    UPDATE public.supplier_profiles SET verification_status = COALESCE(badge, 'unverified'),
        verified_at = approved_at WHERE tenant_id = supplier_id;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION public.app_sync_supplier_badge() FROM PUBLIC;
ALTER FUNCTION public.app_sync_supplier_badge() OWNER TO app_admin;

CREATE TRIGGER trg_supplier_badge_on_profile
    BEFORE INSERT ON supplier_profiles FOR EACH ROW EXECUTE FUNCTION public.app_sync_supplier_badge();
CREATE TRIGGER trg_supplier_badge_on_review
    AFTER INSERT OR UPDATE OF status ON verification_requests
    FOR EACH ROW EXECUTE FUNCTION public.app_sync_supplier_badge();
