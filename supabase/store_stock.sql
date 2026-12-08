-- School Store stock reads (T2) and writes (T3) on Supabase.
--
-- Mirrors backend/inventory/views.py, serializers.py, and services.py:
--   Reads (STABLE, KV sb_stock):
--     store_pay.stock_balance_list  = StockBalanceViewSet list          GET /api/stock-balances/
--     store_pay.stock_balance_get   = StockBalanceViewSet retrieve      GET /api/stock-balances/<id>/
--     store_pay.stock_balance_low   = StockBalanceViewSet low           GET /api/stock-balances/low/
--     store_pay.stock_movement_list = StockMovementViewSet list         GET /api/stock-movements/
--   Writes (VOLATILE, KV sb_stock_writes):
--     store_pay.stock_movement_create       = StockMovementViewSet create       POST /api/stock-movements/
--     store_pay.stock_movement_bulk_receipt = StockMovementViewSet bulk_receipt POST /api/stock-movements/bulk-receipt/
--
-- Each returns {"status": <http>, "body": <json>}; status 0 hands over to Django.
-- Needs store_checkout.sql, store_panel.sql (cursor paging helpers), store_orders.sql (_uuid_ok, _int_ok),
-- and store_admin.sql (_roles_gate).
--
-- Apply:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_stock.sql

BEGIN;
SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

-- ---- serializers ----

CREATE OR REPLACE FUNCTION store_pay._stock_balance_row(b public.inventory_stockbalance) RETURNS jsonb
LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', b.id,
    'city', b.city_id,
    'variant', b.variant_id,
    'variant_sku', v.sku,
    'product_name', p.name,
    'product_category', c.name,
    'product_type', p.product_type,
    'variant_size', v.size,
    'stock_quantity', b.stock_quantity,
    'low_stock_threshold', b.low_stock_threshold,
    'is_low_stock', b.is_low_stock,
    'updated_at', store_pay._iso_local(b.updated_at)
  )
  FROM public.catalog_productvariant v
  JOIN public.catalog_product p ON p.id = v.product_id
  LEFT JOIN public.catalog_category c ON c.id = p.category_id
  WHERE v.id = b.variant_id
$$;

CREATE OR REPLACE FUNCTION store_pay._stock_movement_row(m public.inventory_stockmovement) RETURNS jsonb
LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', m.id,
    'city', m.city_id,
    'school', m.school_id,
    'variant', m.variant_id,
    'variant_sku', v.sku,
    'quantity_change', m.quantity_change,
    'reason', m.reason,
    'reference_order', m.reference_order_id,
    'created_by', m.created_by_id,
    'created_at', store_pay._iso_local(m.created_at)
  )
  FROM public.catalog_productvariant v
  WHERE v.id = m.variant_id
$$;

-- ---- stock balance reads ----

CREATE OR REPLACE FUNCTION store_pay._stock_balance_page(
  p_filters jsonb, p_base text, p_cursor text, p_page_size text, p_low boolean
) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  f jsonb := coalesce(p_filters, '{}');
  is_india boolean := (f ->> 'scope') = 'india';
  cur record;
  cur_ts timestamptz;
  page_n int;
  ids uuid[];
  pos text[];
  pg record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF is_india AND u.role <> 'BOSS' THEN
    RETURN store_pay._ret(403, jsonb_build_object('detail', 'Only the Boss can view India stock.'));
  END IF;
  SELECT * INTO cur FROM store_pay._cursor_decode(nullif(p_cursor, ''));
  IF NOT cur.ok THEN RETURN store_pay._to_django(); END IF;
  IF cur.c_position IS NOT NULL THEN
    BEGIN
      cur_ts := cur.c_position::timestamptz;
    EXCEPTION WHEN OTHERS THEN
      RETURN store_pay._to_django();
    END;
  END IF;
  IF coalesce(f ->> 'city', '') <> '' OR is_india THEN
    page_n := 2000;
  ELSE
    page_n := store_pay._page_size(p_page_size, 25, 50);
  END IF;

  SELECT array_agg(x.id ORDER BY x.k), array_agg(store_pay._py_dt(x.updated_at) ORDER BY x.k) INTO ids, pos FROM (
    SELECT b.id, b.updated_at,
           row_number() OVER (ORDER BY
             CASE WHEN cur.c_reverse THEN b.updated_at END ASC,
             CASE WHEN cur.c_reverse THEN b.id END ASC,
             CASE WHEN NOT cur.c_reverse THEN b.updated_at END DESC,
             CASE WHEN NOT cur.c_reverse THEN b.id END DESC) AS k
    FROM public.inventory_stockbalance b
    JOIN public.catalog_productvariant v ON v.id = b.variant_id
    JOIN public.catalog_product p ON p.id = v.product_id
    WHERE (NOT p_low OR b.is_low_stock = true)
      AND CASE WHEN is_india THEN b.city_id = 'd50ed060-432d-4ef9-b4fb-0231b6de8d16'::uuid
               ELSE b.city_id <> 'd50ed060-432d-4ef9-b4fb-0231b6de8d16'::uuid
                    AND (coalesce(f ->> 'city', '') = '' OR b.city_id = (f ->> 'city')::uuid)
          END
      AND (u.role = 'BOSS' OR u.city_id IS NULL OR b.city_id = u.city_id)
      AND (coalesce(f ->> 'variant', '') = '' OR b.variant_id = (f ->> 'variant')::uuid)
      AND (coalesce(f ->> 'school', '') = '' OR p.school_id = (f ->> 'school')::uuid)
      AND (coalesce(f ->> 'product', '') = '' OR v.product_id = (f ->> 'product')::uuid)
      AND (cur_ts IS NULL OR CASE WHEN cur.c_reverse THEN b.updated_at > cur_ts ELSE b.updated_at < cur_ts END)
    ORDER BY k OFFSET cur.c_offset LIMIT page_n + 1
  ) x;

  SELECT * INTO pg FROM store_pay._cursor_page(
    p_base, page_n, cur.present, cur.c_offset, cur.c_reverse, cur.c_position,
    coalesce(ids, ARRAY[]::uuid[]), coalesce(pos, ARRAY[]::text[])
  );
  RETURN store_pay._ret(200, jsonb_build_object(
    'next', pg.next_link,
    'previous', pg.previous_link,
    'results', coalesce((
      SELECT jsonb_agg(store_pay._stock_balance_row(b) ORDER BY t.k)
      FROM unnest(pg.page) WITH ORDINALITY t(x, k)
      JOIN public.inventory_stockbalance b ON b.id = t.x
    ), '[]'::jsonb)
  ));
END $$;

CREATE OR REPLACE FUNCTION store_pay.stock_balance_list(
  p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_cursor text DEFAULT '', p_page_size text DEFAULT ''
) RETURNS json LANGUAGE sql STABLE AS $$
  SELECT store_pay._stock_balance_page(p_filters, p_base, p_cursor, p_page_size, false)
$$;

CREATE OR REPLACE FUNCTION store_pay.stock_balance_low(
  p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_cursor text DEFAULT '', p_page_size text DEFAULT ''
) RETURNS json LANGUAGE sql STABLE AS $$
  SELECT store_pay._stock_balance_page(p_filters, p_base, p_cursor, p_page_size, true)
$$;

CREATE OR REPLACE FUNCTION store_pay.stock_balance_get(p_id text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  b public.inventory_stockbalance;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF coalesce(p_id, '') !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
    RETURN store_pay._to_django();
  END IF;
  SELECT * INTO b FROM public.inventory_stockbalance WHERE id = p_id::uuid;
  IF b.id IS NULL
     OR b.city_id = 'd50ed060-432d-4ef9-b4fb-0231b6de8d16'::uuid
     OR (u.role = 'ADMIN' AND u.city_id IS NOT NULL AND b.city_id <> u.city_id) THEN
    RETURN store_pay._to_django();
  END IF;
  RETURN store_pay._ret(200, store_pay._stock_balance_row(b));
END $$;

-- ---- stock movement reads ----

CREATE OR REPLACE FUNCTION store_pay.stock_movement_list(
  p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_cursor text DEFAULT '', p_page_size text DEFAULT ''
) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  f jsonb := coalesce(p_filters, '{}');
  cur record;
  cur_ts timestamptz;
  page_n int := store_pay._page_size(p_page_size, 25, 50);
  ids uuid[];
  pos text[];
  pg record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO cur FROM store_pay._cursor_decode(nullif(p_cursor, ''));
  IF NOT cur.ok THEN RETURN store_pay._to_django(); END IF;
  IF cur.c_position IS NOT NULL THEN
    BEGIN
      cur_ts := cur.c_position::timestamptz;
    EXCEPTION WHEN OTHERS THEN
      RETURN store_pay._to_django();
    END;
  END IF;

  SELECT array_agg(x.id ORDER BY x.k), array_agg(store_pay._py_dt(x.created_at) ORDER BY x.k) INTO ids, pos FROM (
    SELECT m.id, m.created_at,
           row_number() OVER (ORDER BY
             CASE WHEN cur.c_reverse THEN m.created_at END ASC,
             CASE WHEN cur.c_reverse THEN m.id END ASC,
             CASE WHEN NOT cur.c_reverse THEN m.created_at END DESC,
             CASE WHEN NOT cur.c_reverse THEN m.id END DESC) AS k
    FROM public.inventory_stockmovement m
    WHERE (u.role = 'BOSS' OR u.city_id IS NULL OR m.city_id = u.city_id)
      AND (coalesce(f ->> 'variant', '') = '' OR m.variant_id = (f ->> 'variant')::uuid)
      AND (cur_ts IS NULL OR CASE WHEN cur.c_reverse THEN m.created_at > cur_ts ELSE m.created_at < cur_ts END)
    ORDER BY k OFFSET cur.c_offset LIMIT page_n + 1
  ) x;

  SELECT * INTO pg FROM store_pay._cursor_page(
    p_base, page_n, cur.present, cur.c_offset, cur.c_reverse, cur.c_position,
    coalesce(ids, ARRAY[]::uuid[]), coalesce(pos, ARRAY[]::text[])
  );
  RETURN store_pay._ret(200, jsonb_build_object(
    'next', pg.next_link,
    'previous', pg.previous_link,
    'results', coalesce((
      SELECT jsonb_agg(store_pay._stock_movement_row(m) ORDER BY t.k)
      FROM unnest(pg.page) WITH ORDINALITY t(x, k)
      JOIN public.inventory_stockmovement m ON m.id = t.x
    ), '[]'::jsonb)
  ));
END $$;

-- ---- stock writes ----

CREATE OR REPLACE FUNCTION store_pay._ensure_india_stock_city() RETURNS uuid LANGUAGE plpgsql AS $$
DECLARE
  v_id uuid := 'd50ed060-432d-4ef9-b4fb-0231b6de8d16'::uuid;
  v_now timestamptz := clock_timestamp();
BEGIN
  INSERT INTO public.schools_city (id, code, name, state, active, created_at, updated_at)
  VALUES (v_id, 'INDIA-STOCK', 'India stock', '', false, v_now, v_now)
  ON CONFLICT (id) DO NOTHING;
  RETURN v_id;
END $$;

CREATE OR REPLACE FUNCTION store_pay._apply_stock_movement(
  p_variant public.catalog_productvariant,
  p_city_id uuid,
  p_qty int,
  p_reason text,
  p_order_id uuid,
  p_school_id uuid,
  p_actor store_pay.caller,
  OUT ok boolean,
  OUT movement public.inventory_stockmovement
) LANGUAGE plpgsql AS $$
DECLARE
  v_now timestamptz := clock_timestamp();
BEGIN
  IF p_qty > 0 THEN
    INSERT INTO public.inventory_stockbalance (id, city_id, variant_id, stock_quantity, low_stock_threshold, updated_at)
    VALUES (gen_random_uuid(), p_city_id, p_variant.id, 0, 10, v_now)
    ON CONFLICT (city_id, variant_id) DO NOTHING;

    UPDATE public.inventory_stockbalance
    SET stock_quantity = stock_quantity + p_qty, updated_at = v_now
    WHERE city_id = p_city_id AND variant_id = p_variant.id;
  ELSE
    UPDATE public.inventory_stockbalance
    SET stock_quantity = stock_quantity + p_qty, updated_at = v_now
    WHERE city_id = p_city_id AND variant_id = p_variant.id AND stock_quantity >= -p_qty;
    IF NOT FOUND THEN
      ok := false;
      RETURN;
    END IF;
  END IF;

  INSERT INTO public.inventory_stockmovement (
    id, variant_id, city_id, school_id, quantity_change, reason, reference_order_id, created_by_id, created_at
  ) VALUES (
    gen_random_uuid(), p_variant.id, p_city_id, coalesce(p_variant.school_id, p_school_id),
    p_qty, p_reason, p_order_id, p_actor.id, v_now
  )
  RETURNING * INTO movement;

  INSERT INTO public.common_auditlog (
    id, action, actor_id, actor_username, target_type, target_id, details, created_at
  ) VALUES (
    gen_random_uuid(), 'STOCK_CHANGED', p_actor.id, p_actor.username, 'ProductVariant', p_variant.id::text,
    jsonb_build_object(
      'quantity_change', p_qty,
      'reason', p_reason,
      'city_id', p_city_id::text,
      'movement_id', movement.id::text,
      'sku', coalesce(p_variant.sku, '')
    ),
    v_now
  );

  ok := true;
END $$;

CREATE OR REPLACE FUNCTION store_pay.stock_movement_create(p_data jsonb DEFAULT '{}') RETURNS json
LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  v public.catalog_productvariant;
  p public.catalog_product;
  v_scope text := 'city';
  v_city_id uuid;
  v_target_city_id uuid;
  v_order_id uuid;
  v_order_city_id uuid;
  v_order_school_id uuid;
  v_qty int;
  v_reason text;
  v_variant_city_id uuid;
  v_home text;
  v_school_name text;
  v_msg text;
  res record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF p_data IS NULL OR jsonb_typeof(p_data) <> 'object' THEN RETURN store_pay._to_django(); END IF;

  -- Structural / field-type checks: hand off anything DRF would parse or reject differently.
  IF NOT store_pay._uuid_ok(p_data -> 'variant') THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO v FROM public.catalog_productvariant WHERE id = (p_data ->> 'variant')::uuid;
  IF v.id IS NULL THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO p FROM public.catalog_product WHERE id = v.product_id;

  IF p_data ? 'scope' THEN
    IF jsonb_typeof(p_data -> 'scope') <> 'string' OR (p_data ->> 'scope') NOT IN ('india', 'city') THEN
      RETURN store_pay._to_django();
    END IF;
    v_scope := p_data ->> 'scope';
  END IF;

  IF p_data ? 'city' THEN
    IF jsonb_typeof(p_data -> 'city') = 'null' OR NOT store_pay._uuid_ok(p_data -> 'city') THEN
      RETURN store_pay._to_django();
    END IF;
    v_city_id := (p_data ->> 'city')::uuid;
    IF v_city_id = 'd50ed060-432d-4ef9-b4fb-0231b6de8d16'::uuid
       OR NOT EXISTS (SELECT 1 FROM public.schools_city WHERE id = v_city_id) THEN
      RETURN store_pay._to_django();
    END IF;
  END IF;

  IF p_data ? 'reference_order' AND jsonb_typeof(p_data -> 'reference_order') <> 'null' THEN
    IF NOT store_pay._uuid_ok(p_data -> 'reference_order') THEN RETURN store_pay._to_django(); END IF;
    v_order_id := (p_data ->> 'reference_order')::uuid;
    SELECT o.city_id, o.school_id INTO v_order_city_id, v_order_school_id
    FROM public.orders_order o WHERE o.id = v_order_id;
    IF NOT FOUND THEN RETURN store_pay._to_django(); END IF;
  END IF;

  IF NOT store_pay._int_ok(p_data -> 'quantity_change', -2147483648, 2147483647) THEN
    RETURN store_pay._to_django();
  END IF;
  v_qty := (p_data ->> 'quantity_change')::int;

  IF NOT (p_data ? 'reason') OR jsonb_typeof(p_data -> 'reason') <> 'string' THEN
    RETURN store_pay._to_django();
  END IF;
  v_reason := p_data ->> 'reason';

  -- Field-level validation runs before serializer.validate() in DRF.
  IF v_qty = 0 THEN
    RETURN store_pay._ret(400, jsonb_build_object(
      'quantity_change', jsonb_build_array('Stock movement must change quantity.'),
      'detail', 'Stock movement must change quantity.'
    ));
  END IF;
  IF v_reason NOT IN ('INITIAL_STOCK', 'RESTOCK', 'RETURN', 'ADJUSTMENT', 'DAMAGE') THEN
    v_msg := format('"%s" is not a valid choice.', v_reason);
    RETURN store_pay._ret(400, jsonb_build_object(
      'reason', jsonb_build_array(v_msg),
      'detail', v_msg
    ));
  END IF;

  -- Serializer validate(attrs)
  IF v_scope = 'india' THEN
    IF u.role <> 'BOSS' THEN
      RETURN store_pay._ret(403, jsonb_build_object('detail', 'Only the Boss can change India stock.'));
    END IF;
    IF v_city_id IS NOT NULL OR v_order_id IS NOT NULL THEN
      RETURN store_pay._ret(400, jsonb_build_object(
        'scope', jsonb_build_array('India stock does not take a city or order.'),
        'detail', 'India stock does not take a city or order.'
      ));
    END IF;
    v_target_city_id := store_pay._ensure_india_stock_city();
  ELSIF u.role = 'ADMIN' THEN
    IF u.city_id IS NOT NULL THEN
      IF v_city_id IS NOT NULL AND v_city_id <> u.city_id THEN
        RETURN store_pay._ret(403, jsonb_build_object('detail', 'Admins can only adjust stock in their own city.'));
      END IF;
      IF NOT EXISTS (SELECT 1 FROM public.schools_city WHERE id = u.city_id) THEN
        RETURN store_pay._to_django();
      END IF;
      v_target_city_id := u.city_id;
    ELSIF v_city_id IS NULL THEN
      RETURN store_pay._ret(400, jsonb_build_object(
        'city', jsonb_build_array('City is required for this stock movement.'),
        'detail', 'City is required for this stock movement.'
      ));
    ELSE
      v_target_city_id := v_city_id;
    END IF;
  ELSIF v_city_id IS NULL THEN
    RETURN store_pay._ret(400, jsonb_build_object(
      'city', jsonb_build_array('City is required for this stock movement.'),
      'detail', 'City is required for this stock movement.'
    ));
  ELSE
    v_target_city_id := v_city_id;
  END IF;

  IF v_reason = 'INITIAL_STOCK' AND v_qty < 1 THEN
    RETURN store_pay._ret(400, jsonb_build_object(
      'quantity_change', jsonb_build_array('Initial stock must be at least one unit.'),
      'detail', 'Initial stock must be at least one unit.'
    ));
  END IF;

  v_variant_city_id := coalesce(v.city_id, p.city_id);
  IF v_scope = 'city' AND v_variant_city_id IS NOT NULL AND v_variant_city_id <> v_target_city_id THEN
    SELECT name INTO v_home FROM public.schools_city WHERE id = v_variant_city_id;
    v_home := coalesce(v_home, 'another city');
    IF p.school_id IS NOT NULL THEN
      SELECT name INTO v_school_name FROM public.schools_school WHERE id = p.school_id;
    END IF;
    v_school_name := coalesce(v_school_name, p.name);
    v_msg := format('%s is sold only by %s in %s. Choose %s at the top to add its stock.',
                    p.name, v_school_name, v_home, v_home);
    RETURN store_pay._ret(400, jsonb_build_object('city', jsonb_build_array(v_msg), 'detail', v_msg));
  END IF;

  IF v_order_id IS NOT NULL AND v_order_city_id <> v_target_city_id THEN
    RETURN store_pay._ret(400, jsonb_build_object(
      'reference_order', jsonb_build_array('The order must belong to the selected stock city.'),
      'detail', 'The order must belong to the selected stock city.'
    ));
  END IF;

  SELECT * INTO res FROM store_pay._apply_stock_movement(
    v, v_target_city_id, v_qty, v_reason, v_order_id, v_order_school_id, u
  );
  IF NOT res.ok THEN
    RETURN store_pay._ret(400, jsonb_build_object(
      'quantity_change', 'This movement would make city stock negative.',
      'detail', 'This movement would make city stock negative.'
    ));
  END IF;

  RETURN store_pay._ret(201, jsonb_build_object(
    'variant', v.id,
    'city', v_target_city_id,
    'scope', 'city',
    'quantity_change', v_qty,
    'reason', v_reason,
    'reference_order', v_order_id
  ));
END $$;

-- Delegate each line to the same scoped stock-in operation as the single-size form,
-- claiming receipt_id atomically before any movement so concurrent/replayed retries never double-add.
CREATE OR REPLACE FUNCTION store_pay.stock_product_receipt(p_data jsonb DEFAULT '{}') RETURNS json
LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  line jsonb;
  result json;
  ids uuid[] := ARRAY[]::uuid[];
  variant_id uuid;
  v_receipt_id text := NULLIF(btrim(COALESCE(p_data ->> 'receipt_id', '')), '');
  v_scope text;
  v_city uuid := NULL;
  v_canon_lines text;
  v_hash text;
  v_claimed_id uuid;
  v_existing record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF p_data IS NULL OR jsonb_typeof(p_data) <> 'object' THEN RETURN store_pay._to_django(); END IF;
  IF jsonb_typeof(p_data -> 'lines') IS DISTINCT FROM 'array' THEN RETURN store_pay._to_django(); END IF;
  IF jsonb_array_length(p_data -> 'lines') NOT BETWEEN 1 AND 100 THEN RETURN store_pay._to_django(); END IF;

  IF p_data ? 'scope' AND jsonb_typeof(p_data -> 'scope') <> 'null' THEN
    IF jsonb_typeof(p_data -> 'scope') <> 'string' THEN RETURN store_pay._to_django(); END IF;
    v_scope := p_data ->> 'scope';
  ELSE
    v_scope := 'city';
  END IF;
  IF v_scope NOT IN ('india', 'city') THEN
    RETURN store_pay._ret(400, jsonb_build_object('detail', format('"%s" is not a valid choice.', v_scope)));
  END IF;

  IF p_data ? 'city' AND jsonb_typeof(p_data -> 'city') <> 'null' THEN
    IF NOT store_pay._uuid_ok(p_data -> 'city') THEN RETURN store_pay._to_django(); END IF;
    v_city := (p_data ->> 'city')::uuid;
  END IF;

  -- Validate caller's scope before resolving/claiming receipt_id.
  IF v_scope = 'india' THEN
    IF u.role <> 'BOSS' THEN
      RETURN store_pay._ret(403, jsonb_build_object('detail', 'Only the Boss can change India stock.'));
    END IF;
    IF v_city IS NOT NULL THEN
      RETURN store_pay._ret(400, jsonb_build_object('detail', 'India stock does not take a city or order.'));
    END IF;
  ELSIF u.role = 'ADMIN' AND u.city_id IS NOT NULL THEN
    IF v_city IS NOT NULL AND v_city <> u.city_id THEN
      RETURN store_pay._ret(403, jsonb_build_object('detail', 'Admins can only adjust stock in their own city.'));
    END IF;
  ELSIF v_city IS NULL THEN
    RETURN store_pay._ret(400, jsonb_build_object('detail', 'City is required for this stock movement.'));
  END IF;

  -- Validate line shapes and uniqueness before hashing or resolving receipt_id (no mutable availability check yet).
  FOR line IN SELECT value FROM jsonb_array_elements(p_data -> 'lines') ORDER BY lower(value ->> 'variant') LOOP
    IF jsonb_typeof(line) <> 'object'
       OR NOT store_pay._uuid_ok(line -> 'variant')
       OR NOT store_pay._int_ok(line -> 'quantity', 1, 2147483647) THEN
      RETURN store_pay._to_django();
    END IF;
    variant_id := (line ->> 'variant')::uuid;
    IF variant_id = ANY(ids) THEN
      RETURN store_pay._ret(400, jsonb_build_object('detail', 'Enter each size only once.'));
    END IF;
    ids := array_append(ids, variant_id);
  END LOOP;

  -- Shared canonical format with Django ProductReceiptSerializer._canonical_hash:
  -- "{scope}|{city_lower}|{variant_lower}:{qty},{variant_lower}:{qty}"
  SELECT string_agg(
    lower(value ->> 'variant') || ':' || ((value ->> 'quantity')::int)::text,
    ',' ORDER BY lower(value ->> 'variant')
  )
  INTO v_canon_lines
  FROM jsonb_array_elements(p_data -> 'lines');

  -- pgcrypto lives in "extensions" on Supabase; the store_api wrapper's search_path does not include it.
  v_hash := encode(extensions.digest(
    convert_to(v_scope || '|' || lower(COALESCE(v_city::text, '')) || '|' || COALESCE(v_canon_lines, ''), 'UTF8'),
    'sha256'
  ), 'hex');

  IF v_receipt_id IS NOT NULL THEN
    INSERT INTO public.inventory_stockreceipt (id, receipt_id, request_hash, scope, city_id, movement_count, created_by_id, created_at)
    VALUES (gen_random_uuid(), v_receipt_id, v_hash, v_scope, v_city, cardinality(ids), u.id, now())
    ON CONFLICT (receipt_id) DO NOTHING
    RETURNING id INTO v_claimed_id;

    IF v_claimed_id IS NULL THEN
      SELECT receipt_id, request_hash, movement_count INTO v_existing
      FROM public.inventory_stockreceipt
      WHERE receipt_id = v_receipt_id
      FOR UPDATE;
      IF FOUND THEN
        IF v_existing.request_hash <> v_hash THEN
          RETURN store_pay._ret(409, jsonb_build_object('detail', 'This receipt ID was already used for different stock lines.'));
        END IF;
        RETURN store_pay._ret(200, jsonb_build_object('count', v_existing.movement_count, 'receipt_id', v_existing.receipt_id, 'replayed', true));
      END IF;
      -- Winner rolled back before committing; retry claim once.
      INSERT INTO public.inventory_stockreceipt (id, receipt_id, request_hash, scope, city_id, movement_count, created_by_id, created_at)
      VALUES (gen_random_uuid(), v_receipt_id, v_hash, v_scope, v_city, cardinality(ids), u.id, now());
    END IF;
  END IF;

  -- For a new receipt, validate that every product and size is active before committing stock.
  FOR line IN SELECT value FROM jsonb_array_elements(p_data -> 'lines') ORDER BY lower(value ->> 'variant') LOOP
    variant_id := (line ->> 'variant')::uuid;
    IF NOT EXISTS (
      SELECT 1 FROM public.catalog_productvariant v JOIN public.catalog_product p ON p.id = v.product_id
      WHERE v.id = variant_id AND v.active AND p.active
    ) THEN
      result := store_pay._ret(400, jsonb_build_object('detail', 'Choose active products and sizes.'));
      RAISE EXCEPTION USING ERRCODE = 'P5101';
    END IF;
  END LOOP;

  FOR line IN SELECT value FROM jsonb_array_elements(p_data -> 'lines') ORDER BY lower(value ->> 'variant') LOOP
    variant_id := (line ->> 'variant')::uuid;
    result := store_pay.stock_movement_create(
      jsonb_strip_nulls(jsonb_build_object('scope', p_data -> 'scope', 'city', p_data -> 'city',
        'variant', variant_id, 'quantity_change', line -> 'quantity', 'reason', 'RESTOCK'))
    );
    IF (result ->> 'status')::int <> 201 THEN RAISE EXCEPTION USING ERRCODE = 'P5101'; END IF;
  END LOOP;

  RETURN store_pay._ret(201, jsonb_build_object('count', cardinality(ids), 'receipt_id', COALESCE(v_receipt_id, ''), 'replayed', false));
EXCEPTION WHEN SQLSTATE 'P5101' THEN
  -- A refused line rolls back both the receipt claim and earlier balance updates/movements in this block.
  RETURN result;
END $$;

CREATE OR REPLACE FUNCTION store_pay.stock_movement_bulk_receipt(p_data jsonb DEFAULT '{}') RETURNS json
LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._roles_gate(u, ARRAY['BOSS', 'ADMIN']);
  v_arr jsonb;
  v_elem jsonb;
  v_ids uuid[] := ARRAY[]::uuid[];
  v_uniq_count int;
  v_qty int;
  v_india uuid;
  v_prod_count int;
  v_row_count int;
  v public.catalog_productvariant;
  res record;
  out_rows jsonb := '[]'::jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF u.role <> 'BOSS' THEN
    RETURN store_pay._ret(403, jsonb_build_object('detail', 'Only the Boss can change India stock.'));
  END IF;
  IF p_data IS NULL OR jsonb_typeof(p_data) <> 'object' THEN RETURN store_pay._to_django(); END IF;

  v_arr := p_data -> 'variants';
  IF v_arr IS NULL OR jsonb_typeof(v_arr) <> 'array'
     OR jsonb_array_length(v_arr) < 1 OR jsonb_array_length(v_arr) > 100 THEN
    RETURN store_pay._to_django();
  END IF;
  FOR v_elem IN SELECT * FROM jsonb_array_elements(v_arr) LOOP
    IF NOT store_pay._uuid_ok(v_elem) THEN RETURN store_pay._to_django(); END IF;
    v_ids := array_append(v_ids, (v_elem #>> '{}')::uuid);
  END LOOP;

  IF NOT store_pay._int_ok(p_data -> 'quantity_per_size', 1, 2147483647) THEN
    RETURN store_pay._to_django();
  END IF;
  v_qty := (p_data ->> 'quantity_per_size')::int;

  SELECT count(DISTINCT x) INTO v_uniq_count FROM unnest(v_ids) x;
  IF v_uniq_count <> array_length(v_ids, 1) THEN
    RETURN store_pay._ret(400, jsonb_build_object(
      'variants', 'Select each size once.',
      'detail', 'Select each size once.'
    ));
  END IF;

  SELECT count(*), count(DISTINCT product_id) INTO v_row_count, v_prod_count
  FROM public.catalog_productvariant
  WHERE id = ANY (v_ids) AND active = true;

  IF v_row_count <> v_uniq_count OR v_prod_count <> 1 THEN
    RETURN store_pay._ret(400, jsonb_build_object(
      'variants', 'Select active sizes from one product.',
      'detail', 'Select active sizes from one product.'
    ));
  END IF;

  v_india := store_pay._ensure_india_stock_city();

  FOR v IN
    SELECT * FROM public.catalog_productvariant
    WHERE id = ANY (v_ids) AND active = true
    ORDER BY id
  LOOP
    SELECT * INTO res FROM store_pay._apply_stock_movement(
      v, v_india, v_qty, 'RESTOCK', NULL, NULL, u
    );
    out_rows := out_rows || jsonb_build_array(store_pay._stock_movement_row(res.movement));
  END LOOP;

  RETURN store_pay._ret(201, out_rows);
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
      ['stock_balance_list', 'filters jsonb DEFAULT ''{}'', base text DEFAULT '''', cursor text DEFAULT '''', page_size text DEFAULT ''''', 'filters, base, cursor, page_size', 'jsonb, text, text, text', 'STABLE'],
      ['stock_balance_low', 'filters jsonb DEFAULT ''{}'', base text DEFAULT '''', cursor text DEFAULT '''', page_size text DEFAULT ''''', 'filters, base, cursor, page_size', 'jsonb, text, text, text', 'STABLE'],
      ['stock_balance_get', 'id text DEFAULT ''''', 'id', 'text', 'STABLE'],
      ['stock_movement_list', 'filters jsonb DEFAULT ''{}'', base text DEFAULT '''', cursor text DEFAULT '''', page_size text DEFAULT ''''', 'filters, base, cursor, page_size', 'jsonb, text, text, text', 'STABLE'],
      ['stock_movement_create', 'data jsonb DEFAULT ''{}''', 'data', 'jsonb', 'VOLATILE'],
      ['stock_product_receipt', 'data jsonb DEFAULT ''{}''', 'data', 'jsonb', 'VOLATILE'],
      ['stock_movement_bulk_receipt', 'data jsonb DEFAULT ''{}''', 'data', 'jsonb', 'VOLATILE']] LOOP
    EXECUTE format('CREATE OR REPLACE FUNCTION store_api.%1$s(%2$s) RETURNS json LANGUAGE sql %5$s SECURITY DEFINER '
                   'SET search_path = store_pay, public, pg_temp AS %3$L',
                   spec[1], spec[2], format('SELECT store_pay.%s(%s)', spec[1], spec[3]), spec[4], spec[5]);
    fn := format('%s(%s)', spec[1], spec[4]);
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
