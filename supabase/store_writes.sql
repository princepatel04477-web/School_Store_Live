-- School Store catalogue writes on Supabase (phase 5c): the edits the staff screens make most.
--
-- Copies of catalog/views.py write paths, with the model save() rules they trigger:
--   store_pay.variant_patch      = ProductVariantViewSet.partial_update  PATCH  /api/variants/<id>/   {"active": bool}
--   store_pay.variant_delete     = ProductVariantViewSet.destroy         DELETE /api/variants/<id>/   (switches off)
--   store_pay.product_patch      = ProductViewSet.partial_update         PATCH  /api/products/<id>/   {"active": bool}
--   store_pay.city_price_upsert  = ProductCityPriceViewSet.create        POST   /api/city-prices/     (upsert)
--   store_pay.city_price_delete  = ProductCityPriceViewSet.destroy       DELETE /api/city-prices/<id>/
-- Any other body shape, an unknown id, or a value DRF would read oddly goes to Django (status 0).
-- Django's catalogue cache is cleared by an `invalidate_catalog_cache` job in store_pay.outbox (Celery, every minute).
-- Needs store_checkout.sql, store_panel.sql and store_admin.sql.
--
-- Apply:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_writes.sql

BEGIN;
SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

CREATE OR REPLACE FUNCTION store_pay._catalog_changed(p_id uuid) RETURNS void LANGUAGE sql AS $$
  SELECT store_pay._outbox('invalidate_catalog_cache', p_id)
$$;

-- write_roles ("BOSS", "ADMIN"): NULL = go on
CREATE OR REPLACE FUNCTION store_pay._writer_gate(u store_pay.caller) RETURNS json LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u IS NULL THEN store_pay._to_django()
    WHEN u.role NOT IN ('BOSS', 'ADMIN')
      THEN store_pay._ret(403, jsonb_build_object('detail', 'You do not have permission to perform this action.'))
  END
$$;

-- {"active": true|false} and nothing else
CREATE OR REPLACE FUNCTION store_pay._active_only(d jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_typeof(d) = 'object' AND (SELECT array_agg(k) FROM jsonb_object_keys(d) k) = ARRAY['active']
     AND jsonb_typeof(d -> 'active') = 'boolean'
$$;

-- A DecimalField(max_digits=10, decimal_places=2) value DRF reads as written (a plain non-negative number).
CREATE OR REPLACE FUNCTION store_pay._price_ok(v jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_typeof(v) IN ('string', 'number') AND (v #>> '{}') ~ '^[0-9]{1,8}(\.[0-9]{1,2})?$'
$$;

-- PATCH /api/variants/<id>/
CREATE OR REPLACE FUNCTION store_pay.variant_patch(p_id text, p_data jsonb) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._writer_gate(u);
  v public.catalog_productvariant;
  p public.catalog_product;
  school_city uuid;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF NOT store_pay._active_only(p_data) THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO v FROM public.catalog_productvariant WHERE id = p_id::uuid FOR UPDATE;
  IF v.id IS NULL OR NOT store_pay._variant_scope(v, u) THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO p FROM public.catalog_product WHERE id = v.product_id;
  SELECT city_id INTO school_city FROM public.schools_school WHERE id = p.school_id;
  IF u.role = 'ADMIN' AND p.school_id IS NOT NULL AND school_city IS NOT NULL AND school_city IS DISTINCT FROM u.city_id THEN
    RETURN store_pay._ret(403, '{"detail": "Admins can only manage variants for schools in their own city."}');
  END IF;
  -- serializer.save(active=..., paused_by_school=False), then ProductVariant.save copies the product's scope
  UPDATE public.catalog_productvariant
  SET active = (p_data -> 'active')::text::boolean, paused_by_school = false,
      school_id = p.school_id, city_id = coalesce(p.city_id, school_city), updated_at = now()
  WHERE id = v.id RETURNING * INTO v;
  PERFORM store_pay._catalog_changed(v.id);
  RETURN store_pay._ret(200, store_pay._variant_row(v));
END $$;

-- DELETE /api/variants/<id>/  (perform_destroy switches the size off)
CREATE OR REPLACE FUNCTION store_pay.variant_delete(p_id text) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._writer_gate(u);
  v public.catalog_productvariant;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO v FROM public.catalog_productvariant WHERE id = p_id::uuid FOR UPDATE;
  IF v.id IS NULL OR NOT store_pay._variant_scope(v, u) THEN RETURN store_pay._to_django(); END IF;
  IF u.role = 'ADMIN' AND u.city_id IS NOT NULL AND v.city_id IS NOT NULL AND v.city_id <> u.city_id THEN
    RETURN store_pay._ret(403, '{"detail": "Admins can only delete variants for their own city."}');
  END IF;
  UPDATE public.catalog_productvariant SET active = false, paused_by_school = false, updated_at = now() WHERE id = v.id;
  PERFORM store_pay._catalog_changed(v.id);
  RETURN store_pay._ret(204, NULL);
END $$;

-- PATCH /api/products/<id>/  {"active": bool}
CREATE OR REPLACE FUNCTION store_pay.product_patch(p_id text, p_data jsonb) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._writer_gate(u);
  p public.catalog_product;
  school_city uuid;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF NOT store_pay._active_only(p_data) THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO p FROM public.catalog_product WHERE id = p_id::uuid FOR UPDATE;
  IF p.id IS NULL OR NOT store_pay._product_scope(p, u) THEN RETURN store_pay._to_django(); END IF;
  SELECT city_id INTO school_city FROM public.schools_school WHERE id = p.school_id;
  -- ProductSerializer.validate
  IF u.role = 'ADMIN' AND p.school_id IS NOT NULL AND school_city IS DISTINCT FROM u.city_id THEN
    RETURN store_pay._ret(403, '{"detail": "Admins can only manage products for schools in their own city."}');
  END IF;
  IF (p.class_from IS NOT NULL OR p.class_to IS NOT NULL) AND p.school_id IS NULL THEN
    RETURN store_pay._ret(400, '{"class_from": ["A class range is only valid on school-specific items (uniforms). Shared items apply to every class."]}');
  END IF;
  IF p.class_from IS NOT NULL AND p.class_to IS NOT NULL AND p.class_from > p.class_to THEN
    RETURN store_pay._ret(400, '{"class_to": ["class_to must be greater than or equal to class_from."]}');
  END IF;
  -- perform_update(paused_by_school=False) + Product.save: the city follows the school
  UPDATE public.catalog_product
  SET active = (p_data -> 'active')::text::boolean, paused_by_school = false,
      city_id = CASE WHEN p.school_id IS NOT NULL THEN school_city END, updated_at = now()
  WHERE id = p.id RETURNING * INTO p;
  PERFORM store_pay._catalog_changed(p.id);
  RETURN store_pay._ret(200, CASE WHEN p.school_id IS NULL THEN store_pay._product_row(p, u.role = 'BOSS') - 'school_name'
                                  ELSE store_pay._product_row(p, u.role = 'BOSS') END);
END $$;

-- POST /api/city-prices/  {product, city, selling_price, cost_price?, active?}
CREATE OR REPLACE FUNCTION store_pay.city_price_upsert(p_data jsonb) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._writer_gate(u);
  d jsonb := p_data;
  prod uuid;
  cty uuid;
  cp public.catalog_productcityprice;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF jsonb_typeof(d) IS DISTINCT FROM 'object'
     OR EXISTS (SELECT 1 FROM jsonb_object_keys(d) k WHERE k NOT IN ('product', 'city', 'selling_price', 'cost_price', 'active'))
     OR NOT coalesce(store_pay._uuid_ok(d -> 'product'), false)
     OR NOT coalesce(store_pay._uuid_ok(d -> 'city'), false)
     OR NOT coalesce(store_pay._price_ok(d -> 'selling_price'), false)
     OR (d ? 'cost_price' AND jsonb_typeof(d -> 'cost_price') <> 'null' AND NOT coalesce(store_pay._price_ok(d -> 'cost_price'), false))
     OR (d ? 'active' AND jsonb_typeof(d -> 'active') <> 'boolean') THEN
    RETURN store_pay._to_django();
  END IF;
  prod := (d ->> 'product')::uuid;
  cty := (d ->> 'city')::uuid;
  IF NOT EXISTS (SELECT 1 FROM public.catalog_product WHERE id = prod)
     OR NOT EXISTS (SELECT 1 FROM public.schools_city WHERE id = cty) THEN
    RETURN store_pay._to_django();
  END IF;
  IF u.role = 'ADMIN' AND u.city_id IS NOT NULL AND cty <> u.city_id THEN
    RETURN store_pay._ret(403, '{"detail": "Admins can only set prices for their own city."}');
  END IF;
  SELECT * INTO cp FROM public.catalog_productcityprice WHERE product_id = prod AND city_id = cty FOR UPDATE;
  IF cp.id IS NOT NULL THEN
    UPDATE public.catalog_productcityprice
    SET selling_price = (d ->> 'selling_price')::numeric,
        cost_price = CASE WHEN d ? 'cost_price' THEN (d ->> 'cost_price')::numeric ELSE cost_price END,
        active = CASE WHEN d ? 'active' THEN (d -> 'active')::text::boolean ELSE active END,
        updated_at = now()
    WHERE id = cp.id RETURNING * INTO cp;
  ELSE
    INSERT INTO public.catalog_productcityprice (id, product_id, city_id, selling_price, cost_price, active, created_at, updated_at)
    VALUES (gen_random_uuid(), prod, cty, (d ->> 'selling_price')::numeric, (d ->> 'cost_price')::numeric,
            coalesce((d -> 'active')::text::boolean, true), now(), now())
    RETURNING * INTO cp;
  END IF;
  PERFORM store_pay._catalog_changed(cp.id);
  RETURN store_pay._ret(201, store_pay._city_price_row(cp));
END $$;

-- DELETE /api/city-prices/<id>/
CREATE OR REPLACE FUNCTION store_pay.city_price_delete(p_id text) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._writer_gate(u);
  cp public.catalog_productcityprice;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO cp FROM public.catalog_productcityprice WHERE id = p_id::uuid FOR UPDATE;
  IF cp.id IS NULL OR NOT store_pay._city_price_ok(cp, u, '{}') THEN RETURN store_pay._to_django(); END IF;
  DELETE FROM public.catalog_productcityprice WHERE id = cp.id;
  PERFORM store_pay._catalog_changed(cp.id);
  RETURN store_pay._ret(204, NULL);
END $$;

RESET ROLE;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA store_pay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_pay.razorpay_webhook(text, text, text) TO store_web;

DO $do$
DECLARE
  owner text := current_setting('store_pay.app_role');
  fn text;
  spec text[];
BEGIN
  IF to_regnamespace('store_api') IS NULL THEN RETURN; END IF;
  FOREACH spec SLICE 1 IN ARRAY ARRAY[
      ['variant_patch', 'id text DEFAULT '''', data jsonb DEFAULT ''{}''', 'id, data', 'text, jsonb'],
      ['variant_delete', 'id text DEFAULT ''''', 'id', 'text'],
      ['product_patch', 'id text DEFAULT '''', data jsonb DEFAULT ''{}''', 'id, data', 'text, jsonb'],
      ['city_price_upsert', 'data jsonb DEFAULT ''{}''', 'data', 'jsonb'],
      ['city_price_delete', 'id text DEFAULT ''''', 'id', 'text']] LOOP
    EXECUTE format('CREATE OR REPLACE FUNCTION store_api.%1$s(%2$s) RETURNS json LANGUAGE sql VOLATILE SECURITY DEFINER '
                   'SET search_path = store_pay, public, pg_temp AS %3$L',
                   spec[1], spec[2], format('SELECT store_pay.%s(%s)', spec[1], spec[3]));
    fn := format('%s(%s)', spec[1], spec[4]);
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
