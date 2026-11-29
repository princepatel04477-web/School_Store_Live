-- School Store quote and place-order on Supabase (phase 3c).
--
-- Line-for-line copies of the Django order actions, on the same tables:
--   store_pay.order_quote   = OrderViewSet.quote   POST /api/orders/quote/  (OrderQuoteSerializer)
--   store_pay.order_create  = OrderViewSet.create  POST /api/orders/        (OrderCreateSerializer)
-- with calculate_order_pricing_and_validate, catalog.catalogue.validate_product_match and the
-- "required customisation" rule of OrderCreateSerializer._validate_customisation.
--
-- Each returns {"status": <http status>, "body": <the same JSON Django returns>}. Status 0 means
-- "let Django answer". Django keeps everything that is not the plain path:
--   * any request DRF would reject while reading fields (missing / wrong type / unknown choice /
--     no such student or variant / odd idempotency key): Django writes those error texts;
--   * a child measurement (`fit`) on the order or a line, and any non-empty customisation_data
--     (size suggestions, uploaded photos);
--   * a child with a typed class but no linked class record;
--   * an ended sign-in (store_pay._caller() is NULL) or a role Django does not know.
--
-- Side effects Django sends after commit go through store_pay.outbox (Celery beat runs them):
--   send_order_confirmation, refresh_order_summary, release_expired_reservation (ONLINE, at the hold end).
--
-- Apply after store_pay.sql and store_checkout.sql:
--   psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_orders.sql

BEGIN;

SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

-- ---- small Python look-alikes ----

-- Python truthiness of a JSON value: null, false, 0, "", [] and {} are false.
CREATE OR REPLACE FUNCTION store_pay._py_true(v jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN v IS NULL THEN false
    WHEN jsonb_typeof(v) = 'null' THEN false
    WHEN jsonb_typeof(v) = 'boolean' THEN v::text::boolean
    WHEN jsonb_typeof(v) = 'number' THEN v::text::numeric <> 0
    WHEN jsonb_typeof(v) = 'string' THEN v #>> '{}' <> ''
    WHEN jsonb_typeof(v) = 'array' THEN jsonb_array_length(v) > 0
    ELSE v <> '{}'::jsonb END
$$;

-- str.strip(): whitespace off both ends.
CREATE OR REPLACE FUNCTION store_pay._strip(t text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT regexp_replace(coalesce(t, ''), '^\s+|\s+$', '', 'g')
$$;

-- A lower-case dashed UUID string, as the phone sends it. Anything else goes to Django.
CREATE OR REPLACE FUNCTION store_pay._uuid_ok(v jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT v IS NOT NULL AND jsonb_typeof(v) = 'string'
     AND (v #>> '{}') ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
$$;

-- A whole JSON number in a range (DRF IntegerField also takes "5" and 5.0: those go to Django).
CREATE OR REPLACE FUNCTION store_pay._int_ok(v jsonb, lo bigint, hi bigint) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT v IS NOT NULL AND jsonb_typeof(v) = 'number' AND v::text ~ '^-?[0-9]{1,15}$'
     AND v::text::bigint BETWEEN lo AND hi
$$;

-- catalog.catalogue.parse_class_number
CREATE OR REPLACE FUNCTION store_pay._class_number(name text) RETURNS int LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN name IS NULL THEN NULL
    WHEN lower(store_pay._strip(name)) IN ('nursery', 'pre-k', 'prek', 'kg', 'lkg', 'ukg', 'jr kg', 'junior kg',
                                           'sr kg', 'senior kg') THEN 0
    ELSE substring(lower(store_pay._strip(name)) FROM '[0-9]+')::int END
$$;

-- ---- request shape: true when every field is one DRF would accept without a word ----

CREATE OR REPLACE FUNCTION store_pay._order_input_ok(d jsonb, p_key text, p_create boolean) RETURNS boolean
LANGUAGE plpgsql STABLE AS $$
DECLARE
  it jsonb;
  k text;
BEGIN
  IF d IS NULL OR jsonb_typeof(d) <> 'object' THEN RETURN false; END IF;
  IF NOT store_pay._uuid_ok(d -> 'student') THEN RETURN false; END IF;
  IF NOT EXISTS (SELECT 1 FROM public.schools_student WHERE id = (d ->> 'student')::uuid) THEN RETURN false; END IF;
  IF d ? 'fulfillment_type' AND coalesce(d -> 'fulfillment_type' NOT IN ('"HOME_DELIVERY"', '"SCHOOL_PICKUP"'), true) THEN
    RETURN false;
  END IF;
  IF d ? 'payment_method' AND coalesce(d -> 'payment_method' NOT IN ('"ONLINE"', '"COD"'), true) THEN
    RETURN false;
  END IF;
  IF d ? 'delivery_details' AND jsonb_typeof(d -> 'delivery_details') <> 'object' THEN RETURN false; END IF;
  -- a measurement on the order: Django (size suggestions)
  IF d ? 'fit' AND jsonb_typeof(d -> 'fit') <> 'null' THEN RETURN false; END IF;
  IF jsonb_typeof(d -> 'items') IS DISTINCT FROM 'array' OR jsonb_array_length(d -> 'items') = 0 THEN
    RETURN false;
  END IF;
  FOR it IN SELECT value FROM jsonb_array_elements(d -> 'items') LOOP
    IF jsonb_typeof(it) <> 'object' THEN RETURN false; END IF;
    IF NOT store_pay._uuid_ok(it -> 'variant') THEN RETURN false; END IF;
    IF NOT EXISTS (SELECT 1 FROM public.catalog_productvariant WHERE id = (it ->> 'variant')::uuid) THEN
      RETURN false;
    END IF;
    IF NOT store_pay._int_ok(it -> 'quantity', 1, 100) THEN RETURN false; END IF;
    IF it ? 'customisation_data' AND it -> 'customisation_data' <> '{}'::jsonb THEN RETURN false; END IF;
    IF it ? 'fit' AND jsonb_typeof(it -> 'fit') <> 'null' THEN RETURN false; END IF;
  END LOOP;
  IF p_create THEN
    -- payload.setdefault("idempotency_key", request.headers.get("Idempotency-Key", ""))
    IF d ? 'idempotency_key' THEN
      IF jsonb_typeof(d -> 'idempotency_key') <> 'string' THEN RETURN false; END IF;
      k := d ->> 'idempotency_key';
    ELSE
      k := coalesce(p_key, '');
    END IF;
    IF k !~ '^[A-Za-z0-9._:-]{1,128}$' THEN RETURN false; END IF;
    IF d ? 'expected_total_paise' AND jsonb_typeof(d -> 'expected_total_paise') <> 'null'
       AND NOT store_pay._int_ok(d -> 'expected_total_paise', -999999999999999, 999999999999999) THEN
      RETURN false;
    END IF;
  END IF;
  RETURN true;
END $$;

-- ---- catalog.catalogue.validate_product_match: the message, or NULL when the product fits ----

CREATE OR REPLACE FUNCTION store_pay._product_mismatch(
  p public.catalog_product, st public.schools_student, grade_name text
) RETURNS text LANGUAGE plpgsql STABLE AS $$
DECLARE
  g text := lower(store_pay._strip(st.gender));
  target text;
  class_str text := coalesce(grade_name, st.class);
  class_num int := store_pay._class_number(coalesce(grade_name, st.class));
BEGIN
  IF p.needs_review OR coalesce(p.gender, '') = '' THEN
    RETURN format('Product ''%s'' is under review or missing gender designation.', p.name);
  END IF;
  IF p.school_id IS NOT NULL AND st.school_id IS NOT NULL AND p.school_id <> st.school_id THEN
    RETURN format('Product ''%s'' is not available for this school.', p.name);
  END IF;
  IF g IN ('boy', 'male', 'm') THEN target := 'boy';
  ELSIF g IN ('girl', 'female', 'f') THEN target := 'girl';
  ELSE RETURN format('Invalid gender ''%s''. Must be ''boy'' or ''girl''.', coalesce(st.gender, 'None'));
  END IF;
  IF p.gender <> 'unisex' AND p.gender <> target THEN
    RETURN format('Product ''%s'' (gender: %s) does not match selected gender ''%s''.', p.name, p.gender, target);
  END IF;
  IF EXISTS (SELECT 1 FROM public.catalog_product_grades pg WHERE pg.product_id = p.id) THEN
    IF st.grade_id IS NOT NULL THEN
      IF NOT EXISTS (SELECT 1 FROM public.catalog_product_grades pg
                     WHERE pg.product_id = p.id AND pg.grade_id = st.grade_id) THEN
        RETURN format('Product ''%s'' is not assigned to class ''%s''.', p.name, grade_name);
      END IF;
    ELSE
      RETURN format('Product ''%s'' is not assigned to class ''%s''.', p.name, st.class);
    END IF;
  END IF;
  IF p.class_from IS NOT NULL AND class_num IS NOT NULL AND class_num < p.class_from THEN
    RETURN format('Product ''%s'' is for classes %s+, does not match class ''%s''.', p.name, p.class_from, class_str);
  END IF;
  IF p.class_to IS NOT NULL AND class_num IS NOT NULL AND class_num > p.class_to THEN
    RETURN format('Product ''%s'' is for classes up to %s, does not match class ''%s''.', p.name, p.class_to, class_str);
  END IF;
  RETURN NULL;
END $$;

-- _validate_customisation with no customisation sent: is one required?
CREATE OR REPLACE FUNCTION store_pay._customisation_required(schema jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN NOT store_pay._py_true(schema) THEN false
    WHEN jsonb_typeof(schema) = 'array' THEN EXISTS (
      SELECT 1 FROM jsonb_array_elements(schema) f
      WHERE jsonb_typeof(f) = 'object' AND store_pay._py_true(f -> 'required'))
    WHEN jsonb_typeof(schema) = 'object' THEN store_pay._py_true(schema -> 'required')
    ELSE false END
$$;

-- RazorpayGateway().is_usable(): keys, secret and webhook secret all present (DEBUG is off in production).
CREATE OR REPLACE FUNCTION store_pay._razorpay_usable() RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT store_pay._cfg('razorpay_key_id') <> '' AND store_pay._cfg('razorpay_key_secret') <> ''
     AND store_pay._cfg('razorpay_webhook_secret') <> ''
$$;

-- ---- quote and create ----

CREATE OR REPLACE FUNCTION store_pay._order_run(d jsonb, p_key text, p_create boolean) RETURNS json
LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  st public.schools_student;
  sc public.schools_school;
  grade_name text;
  msg text;
  ft text;
  pm text;
  idem text;
  existing public.orders_order;
  city uuid;
  stock_city uuid;
  v_ids uuid[];
  r record;
  it jsonb;
  missing text;
  lines jsonb := '[]';
  subtotal numeric := 0.00;
  unit numeric;
  quote jsonb;
  total_paise bigint;
  new_id uuid;
  hold timestamptz;
  now_ts timestamptz := clock_timestamp();
BEGIN
  IF u IS NULL OR u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._to_django();
  END IF;
  IF NOT store_pay._order_input_ok(d, p_key, p_create) THEN RETURN store_pay._to_django(); END IF;

  SELECT * INTO st FROM public.schools_student WHERE id = (d ->> 'student')::uuid;
  IF st.grade_id IS NULL AND coalesce(st.class, '') <> '' THEN RETURN store_pay._to_django(); END IF;
  SELECT name INTO grade_name FROM public.schools_grade WHERE id = st.grade_id;

  -- validate_student
  msg := CASE
    WHEN u.role = 'BOSS' THEN NULL
    WHEN u.role = 'ADMIN' THEN
      CASE WHEN st.city_id IS DISTINCT FROM u.city_id
           THEN 'Admins can only place orders for students in their city.' END
    WHEN u.role = 'TEACHER' AND u.all_schools THEN NULL
    WHEN u.role = 'TEACHER' AND u.branch_id IS NOT NULL THEN
      CASE WHEN st.branch_id IS DISTINCT FROM u.branch_id
           THEN 'You can only place orders for students in your assigned branch.' END
    WHEN u.role IN ('SCHOOL_ADMIN', 'TEACHER') THEN
      CASE WHEN st.school_id IS DISTINCT FROM u.school_id
           THEN 'You can only place orders for students in your own school.' END
    WHEN u.role = 'PARENT' THEN
      CASE WHEN st.parent_id IS DISTINCT FROM u.id THEN 'Parents can only place orders for their own children.' END
  END;
  IF msg IS NOT NULL THEN RETURN store_pay._ret(403, jsonb_build_object('detail', msg)); END IF;

  SELECT * INTO sc FROM public.schools_school WHERE id = st.school_id;
  ft := coalesce(d ->> 'fulfillment_type', 'HOME_DELIVERY');
  pm := coalesce(d ->> 'payment_method', 'ONLINE');

  -- validate(): online payment must be usable (create only), then the school's delivery options
  IF p_create AND pm = 'ONLINE' AND NOT store_pay._razorpay_usable() THEN
    RETURN store_pay._ret(400, '{"payment_method": ["Online payment is currently unavailable."]}');
  END IF;
  IF ft = 'HOME_DELIVERY' AND NOT sc.home_delivery_enabled THEN
    RETURN store_pay._ret(400, '{"fulfillment_type": ["This school does not offer home delivery."]}');
  END IF;
  IF ft = 'SCHOOL_PICKUP' AND NOT sc.school_pickup_enabled THEN
    RETURN store_pay._ret(400, '{"fulfillment_type": ["This school does not offer school pickup."]}');
  END IF;

  IF p_create THEN
    idem := CASE WHEN d ? 'idempotency_key' THEN d ->> 'idempotency_key' ELSE p_key END;
    SELECT * INTO existing FROM public.orders_order WHERE idempotency_key = idem;
    IF FOUND THEN
      IF existing.placed_by_id <> u.id THEN
        RETURN store_pay._ret(403, '{"detail": "That idempotency key belongs to another account."}');
      END IF;
      RETURN store_pay._ret(201, store_pay.order_detail(existing.id));
    END IF;
  END IF;

  -- calculate_order_pricing_and_validate
  city := coalesce(st.city_id, sc.city_id);
  stock_city := CASE WHEN store_pay._cfg('stock_scope') = 'city' THEN city
                     ELSE 'd50ed060-432d-4ef9-b4fb-0231b6de8d16'::uuid END;
  v_ids := ARRAY(SELECT x FROM (SELECT DISTINCT (e ->> 'variant')::uuid AS x
                                FROM jsonb_array_elements(d -> 'items') e) s ORDER BY x::text);

  FOR r IN SELECT v.sku, v.active, p AS prod FROM public.catalog_productvariant v
           JOIN public.catalog_product p ON p.id = v.product_id
           WHERE v.id = ANY (v_ids) ORDER BY v.id LOOP
    IF NOT r.active THEN
      RETURN store_pay._ret(400, jsonb_build_object('items', format('SKU %s is not available.', r.sku)));
    END IF;
    msg := store_pay._product_mismatch(r.prod, st, grade_name);
    IF msg IS NOT NULL THEN RETURN store_pay._ret(400, jsonb_build_object('items', msg)); END IF;
  END LOOP;

  FOR it IN SELECT value FROM jsonb_array_elements(d -> 'items') LOOP
    IF store_pay._customisation_required((SELECT p.customisation_schema FROM public.catalog_productvariant v
                                          JOIN public.catalog_product p ON p.id = v.product_id
                                          WHERE v.id = (it ->> 'variant')::uuid)) THEN
      RETURN store_pay._ret(400, '{"customisation_data": "Required customisation is missing."}');
    END IF;
  END LOOP;

  SELECT string_agg(x::text, ', ' ORDER BY x::text) INTO missing FROM unnest(v_ids) x
  WHERE NOT EXISTS (SELECT 1 FROM public.inventory_stockbalance b WHERE b.city_id = stock_city AND b.variant_id = x);
  IF missing IS NOT NULL THEN
    RETURN store_pay._ret(400, jsonb_build_object('items',
      format('No stock balance is configured for this city''s variant(s): %s.', missing)));
  END IF;

  FOR r IN SELECT v.sku, b.stock_quantity, q.qty FROM unnest(v_ids) WITH ORDINALITY x(id, n)
           JOIN public.catalog_productvariant v ON v.id = x.id
           JOIN public.inventory_stockbalance b ON b.city_id = stock_city AND b.variant_id = x.id
           JOIN LATERAL (SELECT sum((e ->> 'quantity')::int) AS qty FROM jsonb_array_elements(d -> 'items') e
                         WHERE (e ->> 'variant')::uuid = x.id) q ON true
           ORDER BY x.n LOOP
    IF r.stock_quantity < r.qty THEN
      RETURN store_pay._ret(400, jsonb_build_object('items', format('Insufficient stock for SKU %s in this city.', r.sku)));
    END IF;
  END LOOP;

  FOR it IN SELECT value FROM jsonb_array_elements(d -> 'items') LOOP
    SELECT v.id, v.sku, v.size, p.name, coalesce(
             (SELECT cp.selling_price FROM public.catalog_productcityprice cp
              WHERE cp.city_id = city AND cp.active AND cp.product_id = p.id ORDER BY cp.id LIMIT 1),
             p.selling_price) AS price
      INTO r FROM public.catalog_productvariant v JOIN public.catalog_product p ON p.id = v.product_id
      WHERE v.id = (it ->> 'variant')::uuid;
    unit := r.price;
    subtotal := subtotal + unit * (it ->> 'quantity')::int;
    lines := lines || jsonb_build_array(jsonb_build_object(
      'variant', r.id::text, 'sku', r.sku, 'name', r.name, 'size', r.size,
      'quantity', (it ->> 'quantity')::int,
      'unit_price', store_pay._money(unit), 'line_total', store_pay._money(unit * (it ->> 'quantity')::int)));
  END LOOP;
  total_paise := trunc(subtotal * 100)::bigint;
  quote := jsonb_build_object(
    'lines', lines, 'subtotal', store_pay._money(subtotal), 'total', store_pay._money(subtotal),
    'total_paise', total_paise, 'currency', 'INR',
    'payment_methods', CASE WHEN store_pay._razorpay_usable() THEN '["ONLINE", "COD"]'::jsonb ELSE '["COD"]'::jsonb END,
    'reservation_minutes', 15);

  IF NOT p_create THEN RETURN store_pay._ret(200, quote); END IF;

  IF jsonb_typeof(d -> 'expected_total_paise') = 'number' AND (d ->> 'expected_total_paise')::bigint <> total_paise THEN
    RETURN store_pay._ret(409, jsonb_build_object('code', 'price_changed', 'quote', quote));
  END IF;

  hold := CASE WHEN pm = 'ONLINE' THEN now_ts + interval '15 minutes' END;
  BEGIN
    INSERT INTO public.orders_order (
      id, order_number, idempotency_key, placed_by_id, payer_id, placed_by_role, student_id, student_class,
      parent_id, school_id, branch_id, city_id, status, subtotal, total, payment_status, fulfillment_type,
      payment_method, hold_expires_at, payment_checked_at, payment_check_ok, payment_check_failed_since,
      cancel_reason, razorpay_order_id, razorpay_payment_id, razorpay_signature, delivery_details,
      created_at, updated_at)
    VALUES (
      gen_random_uuid(), 'ORD-' || upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 16)), idem, u.id, u.id,
      u.role, st.id, coalesce(grade_name, st.class), coalesce(st.parent_id, CASE WHEN u.role = 'PARENT' THEN u.id END),
      st.school_id, st.branch_id, city, 'PLACED', subtotal, subtotal, 'PENDING', ft, pm, hold, NULL, NULL, NULL,
      '', '', '', '', coalesce(d -> 'delivery_details', '{}'::jsonb), now_ts, now_ts)
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING id INTO new_id;
    IF new_id IS NULL THEN  -- another request with this key won the race
      SELECT * INTO existing FROM public.orders_order WHERE idempotency_key = idem;
      IF existing.placed_by_id <> u.id THEN
        RETURN store_pay._ret(403, '{"detail": "That idempotency key belongs to another account."}');
      END IF;
      RETURN store_pay._ret(201, store_pay.order_detail(existing.id));
    END IF;

    -- conditional debit, never read-modify-write; a lost race rolls this block back
    FOR r IN SELECT x.id, v.sku, (SELECT sum((e ->> 'quantity')::int) FROM jsonb_array_elements(d -> 'items') e
                                  WHERE (e ->> 'variant')::uuid = x.id) AS qty
             FROM unnest(v_ids) WITH ORDINALITY x(id, n) JOIN public.catalog_productvariant v ON v.id = x.id
             ORDER BY x.n LOOP
      UPDATE public.inventory_stockbalance SET stock_quantity = stock_quantity - r.qty, updated_at = now_ts
      WHERE city_id = stock_city AND variant_id = r.id AND stock_quantity >= r.qty;
      IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'SS409', MESSAGE = format('Insufficient stock for SKU %s.', r.sku);
      END IF;
    END LOOP;

    INSERT INTO public.orders_orderitem (
      id, order_id, variant_id, category_id, quantity, unit_price_snapshot, unit_cost_snapshot, customisation_data,
      fit_height_cm, fit_weight_kg, fit_shoulder_cm, fit_shoulder_confidence, fit_source, fit_model_version,
      fit_shoulder_edited, recommended_size, recommended_alt_size, recommendation_status, chosen_size,
      fit_feedback, fit_feedback_answered_at)
    SELECT gen_random_uuid(), new_id, v.id, p.category_id, (e.value ->> 'quantity')::int,
           coalesce((SELECT cp.selling_price FROM public.catalog_productcityprice cp
                     WHERE cp.city_id = city AND cp.active AND cp.product_id = p.id ORDER BY cp.id LIMIT 1),
                    p.selling_price),
           p.cost_price, '{}'::jsonb, NULL, NULL, NULL, NULL, '', '', false, '', '', '', v.size, '', NULL
    FROM jsonb_array_elements(d -> 'items') WITH ORDINALITY e(value, n)
    JOIN public.catalog_productvariant v ON v.id = (e.value ->> 'variant')::uuid
    JOIN public.catalog_product p ON p.id = v.product_id
    ORDER BY e.n;

    INSERT INTO public.inventory_stockmovement (
      id, variant_id, city_id, school_id, quantity_change, reason, reference_order_id, created_by_id, created_at)
    SELECT gen_random_uuid(), (e.value ->> 'variant')::uuid, stock_city, st.school_id, -(e.value ->> 'quantity')::int,
           'ORDER_PLACED', new_id, u.id, now_ts
    FROM jsonb_array_elements(d -> 'items') WITH ORDINALITY e(value, n) ORDER BY e.n;

    INSERT INTO public.orders_orderstatusevent (id, order_id, status, timestamp, changed_by_id, note)
    VALUES (gen_random_uuid(), new_id, 'PLACED', now_ts, u.id, 'Order placed.');

    PERFORM store_pay._outbox('send_order_confirmation', new_id);
    PERFORM store_pay._outbox('refresh_order_summary', new_id);
    IF pm = 'ONLINE' THEN
      PERFORM store_pay._outbox('release_expired_reservation', new_id,
                                jsonb_build_object('run_at', store_pay._iso_utc(now_ts + interval '15 minutes')));
    END IF;
  EXCEPTION WHEN SQLSTATE 'SS409' THEN
    RETURN store_pay._ret(400, jsonb_build_object('items', SQLERRM));
  END;

  RETURN store_pay._ret(201, store_pay.order_detail(new_id));
END $$;

CREATE OR REPLACE FUNCTION store_pay.order_quote(p_data jsonb) RETURNS json LANGUAGE sql AS $$
  SELECT store_pay._order_run(p_data, NULL, false)
$$;
CREATE OR REPLACE FUNCTION store_pay.order_create(p_data jsonb, p_key text DEFAULT '') RETURNS json LANGUAGE sql AS $$
  SELECT store_pay._order_run(p_data, p_key, true)
$$;

RESET ROLE;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA store_pay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_pay.razorpay_webhook(text, text, text) TO store_web;

DO $do$
DECLARE
  owner text := current_setting('store_pay.app_role');
  fn text;
BEGIN
  IF to_regnamespace('store_api') IS NULL THEN RETURN; END IF;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_quote(data jsonb DEFAULT '{}') RETURNS json
             LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_quote(data)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_create(data jsonb DEFAULT '{}', idempotency_key text DEFAULT '')
             RETURNS json LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_create(data, idempotency_key)'$f$;
  FOREACH fn IN ARRAY ARRAY['order_quote(jsonb)', 'order_create(jsonb, text)'] LOOP
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
