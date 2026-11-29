-- School Store admin catalogue reads on Supabase (phase 5b).
--
-- Read-only copies of catalog/views.py on the same tables:
--   store_pay.category_list / category_get   = CategoryViewSet          GET /api/categories/[<id>/]   (pages of 25)
--   store_pay.product_list  / product_get    = ProductViewSet           GET /api/products/[<id>/]     (cursor by id)
--   store_pay.variant_list  / variant_get    = ProductVariantViewSet    GET /api/variants/[<id>/]     (cursor by sku)
--   store_pay.city_price_list / city_price_get = ProductCityPriceViewSet GET /api/city-prices/[<id>/] (pages of 25)
-- with the serializers in catalog/serializers.py. Each returns {"status", "body"} (status 0 = let Django answer:
-- not found, an odd parameter, an ended sign-in). Writes stay on Django: they clear its caches and log prices.
-- Needs store_checkout.sql and store_panel.sql (paging helpers); uses store_api.photo_meta when present.
--
-- Apply:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_admin.sql

BEGIN;
SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

CREATE OR REPLACE FUNCTION store_pay._roles_gate(u store_pay.caller, roles text[]) RETURNS json LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u IS NULL THEN store_pay._to_django()
    WHEN NOT (u.role = ANY (roles))
      THEN store_pay._ret(403, jsonb_build_object('detail', 'You do not have permission to perform this action.'))
  END
$$;

-- PageNumberPagination: {"count", "next", "previous"} for page p of `total` rows; NULL page = Invalid page.
CREATE OR REPLACE FUNCTION store_pay._page_links(p_base text, p_page text, size int, total bigint,
                                                 OUT pg int, OUT body jsonb)
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  pages int := greatest(1, ceil(total::numeric / size)::int);
BEGIN
  pg := CASE WHEN coalesce(p_page, '') = '' THEN 1 ELSE p_page::int END;
  IF pg > pages THEN pg := NULL; RETURN; END IF;
  body := jsonb_build_object('count', total,
    'next', CASE WHEN pg < pages THEN store_pay._set_query_param(p_base, 'page', (pg + 1)::text) END,
    'previous', CASE WHEN pg = 2 THEN store_pay._set_query_param(p_base, 'page', NULL)
                     WHEN pg > 2 THEN store_pay._set_query_param(p_base, 'page', (pg - 1)::text) END);
END $$;

-- thumbnail_for_url(url) or cdn_thumbnail_url(url): store_api.photo_meta holds Python's answer where the
-- catalogue API is installed (phase 1); otherwise only the CDN rule applies.
CREATE OR REPLACE FUNCTION store_pay._thumb(u text) RETURNS text LANGUAGE plpgsql STABLE AS $$
DECLARE
  hit boolean := false;
  t text;
BEGIN
  IF to_regclass('store_api.photo_meta') IS NOT NULL THEN
    EXECUTE 'SELECT true, thumbnail FROM store_api.photo_meta WHERE url = $1' INTO hit, t USING u;
    IF hit THEN RETURN t; END IF;
  END IF;
  RETURN CASE WHEN coalesce(u ~* '^https?://[^/?#]+', false)
    THEN u || CASE WHEN position('?' IN u) > 0 THEN '&' ELSE '?' END || 'width=320&quality=70' END;
END $$;

-- ---- categories ----

CREATE OR REPLACE FUNCTION store_pay._category_row(c public.catalog_category) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object('id', c.id, 'name', c.name, 'slug', c.slug, 'description', c.description,
                            'display_order', c.display_order, 'active', c.active, 'created_at', store_pay._iso_local(c.created_at))
$$;

CREATE OR REPLACE FUNCTION store_pay.category_list(p_base text DEFAULT '', p_page text DEFAULT '', p_page_size text DEFAULT '')
RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT']);
  page_n int := store_pay._page_size(p_page_size, 25, 50);
  pl record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO pl FROM store_pay._page_links(p_base, p_page, page_n, (SELECT count(*) FROM public.catalog_category));
  IF pl.pg IS NULL THEN RETURN store_pay._ret(404, '{"detail": "Invalid page."}'); END IF;
  RETURN store_pay._ret(200, pl.body || jsonb_build_object('results', coalesce((
    SELECT jsonb_agg(store_pay._category_row(c) ORDER BY c.display_order, c.name) FROM (
      SELECT * FROM public.catalog_category ORDER BY display_order, name OFFSET (pl.pg - 1) * page_n LIMIT page_n) c), '[]')));
END $$;

CREATE OR REPLACE FUNCTION store_pay.category_get(p_id text) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT']);
  c public.catalog_category;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO c FROM public.catalog_category WHERE id = p_id::uuid;
  IF c.id IS NULL THEN RETURN store_pay._to_django(); END IF;
  -- has_object_permission looks for a city / school / parent a category does not have: only the Boss
  -- (and an Admin without a city) pass it
  IF NOT (u.role = 'BOSS' OR (u.role = 'ADMIN' AND u.city_id IS NULL)) THEN
    RETURN store_pay._ret(403, jsonb_build_object('detail', 'You do not have permission to perform this action.'));
  END IF;
  RETURN store_pay._ret(200, store_pay._category_row(c));
END $$;

-- ---- products ----

-- apply_user_scope with include_null_scope_for_catalog (city, school; no parent field)
CREATE OR REPLACE FUNCTION store_pay._product_scope(p public.catalog_product, u store_pay.caller) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u.role = 'BOSS' THEN true
    WHEN u.role = 'ADMIN' THEN u.city_id IS NULL OR p.city_id = u.city_id OR p.city_id IS NULL
    WHEN u.role = 'TEACHER' AND u.all_schools THEN true
    WHEN u.role IN ('SCHOOL_ADMIN', 'TEACHER') THEN u.school_id IS NOT NULL AND (p.school_id = u.school_id OR p.school_id IS NULL)
    WHEN u.role = 'PARENT' THEN CASE WHEN u.school_id IS NOT NULL THEN p.school_id = u.school_id OR p.school_id IS NULL
                                     ELSE p.school_id IS NULL END
    ELSE false END
$$;

CREATE OR REPLACE FUNCTION store_pay._variant_row(v public.catalog_productvariant) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object('id', v.id, 'product', v.product_id, 'product_name', p.name, 'category_name', c.name,
                            'school', v.school_id, 'city', v.city_id, 'size', v.size, 'sku', v.sku, 'active', v.active,
                            'created_at', store_pay._iso_local(v.created_at))
  FROM public.catalog_product p LEFT JOIN public.catalog_category c ON c.id = p.category_id
  WHERE p.id = v.product_id
$$;

-- ProductSerializer; cost price for the Boss only.
CREATE OR REPLACE FUNCTION store_pay._product_row(p public.catalog_product, boss boolean) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', p.id, 'category', p.category_id, 'category_name', c.name, 'school', p.school_id,
    'school_name', s.name, 'city', p.city_id, 'name', p.name, 'description', p.description, 'images', p.images,
    'thumbnail', CASE WHEN jsonb_typeof(p.images) = 'array' AND jsonb_array_length(p.images) > 0
                      THEN store_pay._thumb(p.images ->> 0) END,
    'selling_price', store_pay._d2(p.selling_price), 'gender', p.gender, 'product_type', p.product_type,
    'needs_review', p.needs_review,
    'grades', coalesce((SELECT jsonb_agg(g.id ORDER BY g.sort_order, g.id) FROM public.catalog_product_grades pg
                        JOIN public.schools_grade g ON g.id = pg.grade_id WHERE pg.product_id = p.id), '[]'),
    'class_from', p.class_from, 'class_to', p.class_to, 'customisation_schema', p.customisation_schema,
    'active', p.active,
    'variants', coalesce((SELECT jsonb_agg(store_pay._variant_row(v) ORDER BY v.product_id, v.size, v.id)
                          FROM public.catalog_productvariant v WHERE v.product_id = p.id), '[]'),
    'created_at', store_pay._iso_local(p.created_at))
    || CASE WHEN boss THEN jsonb_build_object('cost_price', store_pay._d2(p.cost_price)) ELSE '{}'::jsonb END
  FROM (SELECT 1) one
  LEFT JOIN public.catalog_category c ON c.id = p.category_id
  LEFT JOIN public.schools_school s ON s.id = p.school_id
$$;

-- f: {category, school, gender, active (present = key), search, class}
CREATE OR REPLACE FUNCTION store_pay._product_filter_ok(p public.catalog_product, f jsonb) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT (coalesce(f ->> 'category', '') = '' OR p.category_id = (f ->> 'category')::uuid)
     AND (coalesce(f ->> 'school', '') = '' OR p.school_id = (f ->> 'school')::uuid)
     AND (coalesce(f ->> 'gender', '') = '' OR p.gender = f ->> 'gender')
     AND CASE WHEN f ? 'active' THEN CASE lower(f ->> 'active') WHEN 'true' THEN p.active WHEN '1' THEN p.active
                                          WHEN 'false' THEN NOT p.active WHEN '0' THEN NOT p.active ELSE true END
              ELSE true END
     AND (coalesce(f ->> 'search', '') = '' OR upper(p.name) LIKE '%' || upper(replace(replace(replace(
            btrim(f ->> 'search'), '\', '\\'), '%', '\%'), '_', '\_')) || '%')
     AND (coalesce(substring(f ->> 'class' FROM '[0-9]+'), '') = '' OR
          EXISTS (SELECT 1 FROM public.catalog_product_grades pg JOIN public.schools_grade g ON g.id = pg.grade_id
                  WHERE pg.product_id = p.id AND upper(g.name) LIKE '%' || upper(replace(replace(replace(
                    f ->> 'class', '\', '\\'), '%', '\%'), '_', '\_')) || '%')
          OR (p.class_from <= substring(f ->> 'class' FROM '[0-9]+')::int
              AND p.class_to >= substring(f ->> 'class' FROM '[0-9]+')::int))
$$;

CREATE OR REPLACE FUNCTION store_pay.product_list(p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_cursor text DEFAULT '',
                                                 p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT']);
  f jsonb := coalesce(p_filters, '{}');
  cur record;
  page_n int := store_pay._page_size(p_page_size, 25, 200);
  ids uuid[];
  pos text[];
  pg record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO cur FROM store_pay._cursor_decode(nullif(p_cursor, ''));
  IF NOT cur.ok THEN RETURN store_pay._to_django(); END IF;
  SELECT array_agg(x.id ORDER BY x.k), array_agg(x.id::text ORDER BY x.k) INTO ids, pos FROM (
    SELECT p.id, row_number() OVER (ORDER BY CASE WHEN cur.c_reverse THEN p.id END DESC,
                                             CASE WHEN NOT cur.c_reverse THEN p.id END ASC) AS k
    FROM public.catalog_product p
    WHERE store_pay._product_scope(p, u) AND store_pay._product_filter_ok(p, f)
      AND (cur.c_position IS NULL OR CASE WHEN cur.c_reverse THEN p.id < cur.c_position::uuid ELSE p.id > cur.c_position::uuid END)
    ORDER BY k OFFSET cur.c_offset LIMIT page_n + 1) x;
  SELECT * INTO pg FROM store_pay._cursor_page(p_base, page_n, cur.present, cur.c_offset, cur.c_reverse, cur.c_position,
                                               coalesce(ids, ARRAY[]::uuid[]), coalesce(pos, ARRAY[]::text[]));
  RETURN store_pay._ret(200, jsonb_build_object('next', pg.next_link, 'previous', pg.previous_link,
    'results', coalesce((SELECT jsonb_agg(store_pay._product_row(p, u.role = 'BOSS') ORDER BY t.k)
                         FROM unnest(pg.page) WITH ORDINALITY t(x, k) JOIN public.catalog_product p ON p.id = t.x), '[]')));
END $$;

CREATE OR REPLACE FUNCTION store_pay.product_get(p_id text) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT']);
  p public.catalog_product;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO p FROM public.catalog_product WHERE id = p_id::uuid;
  IF p.id IS NULL OR NOT store_pay._product_scope(p, u) THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, store_pay._product_row(p, u.role = 'BOSS'));
END $$;

-- ---- variants (apply_user_scope without include_null; no parent field: parents see none) ----

CREATE OR REPLACE FUNCTION store_pay._variant_scope(v public.catalog_productvariant, u store_pay.caller) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u.role = 'BOSS' THEN true
    WHEN u.role = 'ADMIN' THEN u.city_id IS NULL OR v.city_id = u.city_id
    WHEN u.role = 'TEACHER' AND u.all_schools THEN true
    WHEN u.role IN ('SCHOOL_ADMIN', 'TEACHER') THEN u.school_id IS NOT NULL AND v.school_id = u.school_id
    ELSE false END
$$;

CREATE OR REPLACE FUNCTION store_pay.variant_list(p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_cursor text DEFAULT '',
                                                 p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT']);
  f jsonb := coalesce(p_filters, '{}');
  cur record;
  page_n int := store_pay._page_size(p_page_size, 25, 50);
  ids uuid[];
  pos text[];
  pg record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO cur FROM store_pay._cursor_decode(nullif(p_cursor, ''));
  IF NOT cur.ok THEN RETURN store_pay._to_django(); END IF;
  SELECT array_agg(x.id ORDER BY x.k), array_agg(x.sku ORDER BY x.k) INTO ids, pos FROM (
    SELECT v.id, v.sku, row_number() OVER (ORDER BY CASE WHEN cur.c_reverse THEN v.sku END DESC,
                                                    CASE WHEN NOT cur.c_reverse THEN v.sku END ASC) AS k
    FROM public.catalog_productvariant v
    WHERE store_pay._variant_scope(v, u)
      AND (coalesce(f ->> 'product', '') = '' OR v.product_id = (f ->> 'product')::uuid)
      AND (coalesce(f ->> 'school', '') = '' OR v.school_id = (f ->> 'school')::uuid)
      AND (cur.c_position IS NULL OR CASE WHEN cur.c_reverse THEN v.sku < cur.c_position ELSE v.sku > cur.c_position END)
    ORDER BY k OFFSET cur.c_offset LIMIT page_n + 1) x;
  SELECT * INTO pg FROM store_pay._cursor_page(p_base, page_n, cur.present, cur.c_offset, cur.c_reverse, cur.c_position,
                                               coalesce(ids, ARRAY[]::uuid[]), coalesce(pos, ARRAY[]::text[]));
  RETURN store_pay._ret(200, jsonb_build_object('next', pg.next_link, 'previous', pg.previous_link,
    'results', coalesce((SELECT jsonb_agg(store_pay._variant_row(v) ORDER BY t.k)
                         FROM unnest(pg.page) WITH ORDINALITY t(x, k) JOIN public.catalog_productvariant v ON v.id = t.x), '[]')));
END $$;

CREATE OR REPLACE FUNCTION store_pay.variant_get(p_id text) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT']);
  v public.catalog_productvariant;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO v FROM public.catalog_productvariant WHERE id = p_id::uuid;
  IF v.id IS NULL OR NOT store_pay._variant_scope(v, u) THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, store_pay._variant_row(v));
END $$;

-- ---- city prices (Boss and Admin; an Admin sees their own city) ----

CREATE OR REPLACE FUNCTION store_pay._city_price_row(cp public.catalog_productcityprice) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', cp.id, 'product', cp.product_id, 'product_name', p.name, 'product_images', p.images,
    'school_name', coalesce(s.name, 'Universal / All Schools'),
    'universal_selling_price', store_pay._d2(p.selling_price), 'universal_cost_price', store_pay._d2(p.cost_price),
    'city', cp.city_id, 'city_name', c.name, 'selling_price', store_pay._d2(cp.selling_price),
    'cost_price', store_pay._d2(cp.cost_price), 'active', cp.active,
    'created_at', store_pay._iso_local(cp.created_at), 'updated_at', store_pay._iso_local(cp.updated_at))
  FROM public.catalog_product p
  LEFT JOIN public.schools_school s ON s.id = p.school_id
  LEFT JOIN public.schools_city c ON c.id = cp.city_id
  WHERE p.id = cp.product_id
$$;

CREATE OR REPLACE FUNCTION store_pay._city_price_ok(cp public.catalog_productcityprice, u store_pay.caller, f jsonb)
RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT (u.role = 'BOSS' OR u.city_id IS NULL OR cp.city_id = u.city_id)
     AND (coalesce(f ->> 'city', '') = '' OR cp.city_id = (f ->> 'city')::uuid)
     AND (coalesce(f ->> 'product', '') = '' OR cp.product_id = (f ->> 'product')::uuid)
     AND (coalesce(f ->> 'school', '') = '' OR EXISTS (SELECT 1 FROM public.catalog_product p
                                                       WHERE p.id = cp.product_id AND p.school_id = (f ->> 'school')::uuid))
$$;

CREATE OR REPLACE FUNCTION store_pay.city_price_list(p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_page text DEFAULT '',
                                                    p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  f jsonb := coalesce(p_filters, '{}');
  page_n int := store_pay._page_size(p_page_size, 25, 50);
  pl record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO pl FROM store_pay._page_links(p_base, p_page, page_n,
    (SELECT count(*) FROM public.catalog_productcityprice cp WHERE store_pay._city_price_ok(cp, u, f)));
  IF pl.pg IS NULL THEN RETURN store_pay._ret(404, '{"detail": "Invalid page."}'); END IF;
  RETURN store_pay._ret(200, pl.body || jsonb_build_object('results', coalesce((
    SELECT jsonb_agg(store_pay._city_price_row(x.r) ORDER BY x.k) FROM (
      SELECT cp AS r, row_number() OVER (ORDER BY c.name, p.name, cp.id) AS k
      FROM public.catalog_productcityprice cp
      JOIN public.schools_city c ON c.id = cp.city_id JOIN public.catalog_product p ON p.id = cp.product_id
      WHERE store_pay._city_price_ok(cp, u, f)
      ORDER BY k OFFSET (pl.pg - 1) * page_n LIMIT page_n) x), '[]')));
END $$;

CREATE OR REPLACE FUNCTION store_pay.city_price_get(p_id text) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  cp public.catalog_productcityprice;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO cp FROM public.catalog_productcityprice WHERE id = p_id::uuid;
  -- the queryset scope plus has_object_permission (an Admin's own city)
  IF cp.id IS NULL OR NOT store_pay._city_price_ok(cp, u, '{}') THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, store_pay._city_price_row(cp));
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
      ['category_list', 'base text DEFAULT '''', page text DEFAULT '''', page_size text DEFAULT ''''', 'base, page, page_size', 'text, text, text'],
      ['category_get', 'id text DEFAULT ''''', 'id', 'text'],
      ['product_list', 'filters jsonb DEFAULT ''{}'', base text DEFAULT '''', cursor text DEFAULT '''', page_size text DEFAULT ''''', 'filters, base, cursor, page_size', 'jsonb, text, text, text'],
      ['product_get', 'id text DEFAULT ''''', 'id', 'text'],
      ['variant_list', 'filters jsonb DEFAULT ''{}'', base text DEFAULT '''', cursor text DEFAULT '''', page_size text DEFAULT ''''', 'filters, base, cursor, page_size', 'jsonb, text, text, text'],
      ['variant_get', 'id text DEFAULT ''''', 'id', 'text'],
      ['city_price_list', 'filters jsonb DEFAULT ''{}'', base text DEFAULT '''', page text DEFAULT '''', page_size text DEFAULT ''''', 'filters, base, page, page_size', 'jsonb, text, text, text'],
      ['city_price_get', 'id text DEFAULT ''''', 'id', 'text']] LOOP
    EXECUTE format('CREATE OR REPLACE FUNCTION store_api.%1$s(%2$s) RETURNS json LANGUAGE sql STABLE SECURITY DEFINER '
                   'SET search_path = store_pay, public, pg_temp AS %3$L',
                   spec[1], spec[2], format('SELECT store_pay.%s(%s)', spec[1], spec[3]));
    fn := format('%s(%s)', spec[1], spec[4]);
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
