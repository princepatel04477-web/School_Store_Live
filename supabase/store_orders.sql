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
--   * customisation with an uploaded photo (Django signs its links and processes the image), and
--     customisation Django would read in an unusual way (several bad keys at once, a JSON-schema
--     style schema, odd max_length or options);
--   * a measurement (`fit`) whose values DRF would read in an unusual way (not a plain number,
--     too long, an unknown source), or a sure camera shoulder reading before Django has copied
--     FIT_USE_SHOULDER into store_pay.config;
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

-- ---- the child's measurement (orders.serializers OrderFitInputSerializer + catalog/sizing.py) ----

-- A CharField(max_length) value DRF reads as a plain number: the trimmed text, or NULL (Django reads it).
-- JSON numbers come from the phone's JSON.stringify: shortest form, so Python's str(float) is the same text.
CREATE OR REPLACE FUNCTION store_pay._fit_text(v jsonb, maxlen int) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN v IS NULL THEN NULL
    WHEN jsonb_typeof(v) = 'string' THEN
      CASE WHEN (v #>> '{}') ~ '^[ \t\r\n]*[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)[ \t\r\n]*$'
                AND length(btrim(v #>> '{}', E' \t\r\n')) <= maxlen
           THEN btrim(v #>> '{}', E' \t\r\n') END
    WHEN jsonb_typeof(v) = 'number' THEN
      CASE WHEN v::text ~ '^-?([1-9][0-9]*|0)(\.[0-9]*[1-9])?$'
                AND v::text !~ '^-?0\.0000'
                AND length(ltrim(regexp_replace(v::text, '[-.]', '', 'g'), '0')) <= 15
                AND length(v::text) <= maxlen
           THEN v::text END
  END
$$;

-- True when the `fit` object is one DRF reads without a word (or is null / absent).
CREATE OR REPLACE FUNCTION store_pay._fit_shape_ok(f jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN f IS NULL OR jsonb_typeof(f) = 'null' THEN true
    WHEN jsonb_typeof(f) <> 'object' THEN false
    ELSE store_pay._fit_text(f -> 'height_cm', 10) IS NOT NULL
     AND store_pay._fit_text(f -> 'weight_kg', 10) IS NOT NULL
     AND (NOT f ? 'shoulder_cm' OR jsonb_typeof(f -> 'shoulder_cm') = 'null'
          OR store_pay._fit_text(f -> 'shoulder_cm', 10) IS NOT NULL)
     AND (NOT f ? 'shoulder_confidence' OR jsonb_typeof(f -> 'shoulder_confidence') = 'null'
          OR store_pay._fit_text(f -> 'shoulder_confidence', 10) IS NOT NULL)
     AND (NOT f ? 'source' OR f -> 'source' IN ('""', '"CAMERA"', '"MANUAL"', '"ESTIMATE"'))
     AND (NOT f ? 'shoulder_edited' OR jsonb_typeof(f -> 'shoulder_edited') = 'boolean')
     AND (NOT f ? 'model_version' OR (jsonb_typeof(f -> 'model_version') = 'string'
          AND (f ->> 'model_version') ~ '^[ -~]*$' AND length(btrim(f ->> 'model_version')) <= 40))
  END
$$;

CREATE OR REPLACE FUNCTION store_pay._has_fit(f jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT f IS NOT NULL AND jsonb_typeof(f) = 'object'
$$;

-- validate_fit (orders pass no class, so there are no warnings) + _checked_fit.
-- {"errors": {...}} or {"h", "w", "s", "c", "source", "edited", "mv"} rounded as Django rounds them.
CREATE OR REPLACE FUNCTION store_pay._fit_check(f jsonb) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  errors jsonb := '{}';
  sh_raw text := CASE WHEN jsonb_typeof(f -> 'shoulder_cm') IN ('string', 'number')
                      THEN store_pay._fit_text(f -> 'shoulder_cm', 10) END;
  cf_raw text := CASE WHEN jsonb_typeof(f -> 'shoulder_confidence') IN ('string', 'number')
                      THEN store_pay._fit_text(f -> 'shoulder_confidence', 10) END;
  h numeric := store_pay._fit_text(f -> 'height_cm', 10)::numeric;
  w numeric := store_pay._fit_text(f -> 'weight_kg', 10)::numeric;
  shoulder numeric;
  sure numeric;
  s_q numeric;
  c_q numeric;
  src text;
BEGIN
  -- _check_shoulder runs first
  IF sh_raw IS NOT NULL OR cf_raw IS NOT NULL THEN
    IF sh_raw IS NULL THEN
      errors := errors || '{"shoulder_cm": ["REQUIRED"]}';
    ELSE
      shoulder := sh_raw::numeric;
      IF NOT shoulder BETWEEN 15 AND 70 THEN errors := errors || '{"shoulder_cm": ["OUT_OF_RANGE"]}'; END IF;
    END IF;
    IF cf_raw IS NOT NULL THEN
      sure := cf_raw::numeric;
      IF NOT sure BETWEEN 0 AND 1 THEN errors := errors || '{"shoulder_confidence": ["OUT_OF_RANGE"]}'; END IF;
    END IF;
    IF NOT errors ? 'shoulder_cm' AND NOT errors ? 'shoulder_confidence' THEN
      s_q := round(shoulder, 1);
      c_q := round(sure, 3);
    END IF;
  END IF;
  IF NOT h BETWEEN 70 AND 200 THEN errors := errors || '{"height_cm": ["OUT_OF_RANGE"]}'; END IF;
  IF NOT w BETWEEN 10 AND 120 THEN errors := errors || '{"weight_kg": ["OUT_OF_RANGE"]}'; END IF;
  IF errors <> '{}' THEN RETURN jsonb_build_object('errors', errors); END IF;

  src := coalesce(f ->> 'source', '');
  IF src = '' AND s_q IS NOT NULL THEN
    src := CASE WHEN c_q IS NOT NULL THEN 'CAMERA' ELSE 'MANUAL' END;
  END IF;
  RETURN jsonb_build_object(
    'h', round(h, 1), 'w', round(w, 1), 's', s_q, 'c', c_q, 'source', src,
    'edited', coalesce((f -> 'shoulder_edited') = 'true'::jsonb, false) AND src = 'CAMERA',
    'mv', btrim(coalesce(f ->> 'model_version', '')));
END $$;

DO $t$ BEGIN
  IF to_regtype('store_pay.chart_row') IS NULL THEN
    CREATE TYPE store_pay.chart_row AS (
      size text, hmin numeric, hmax numeric, wmin numeric, wmax numeric, smin numeric, smax numeric);
  END IF;
END $t$;

-- _charts: one product's size chart (active variants), sorted as recommend_size sorts it. Empty = no chart.
CREATE OR REPLACE FUNCTION store_pay._chart(p_product uuid) RETURNS store_pay.chart_row[] LANGUAGE sql STABLE AS $$
  SELECT coalesce(array_agg(ROW(v.size, r.height_cm_min, r.height_cm_max, r.weight_kg_min, r.weight_kg_max,
                                r.shoulder_cm_min, r.shoulder_cm_max)::store_pay.chart_row
                            ORDER BY r.height_cm_min, r.height_cm_max, v.size COLLATE "C", r.id),
                  ARRAY[]::store_pay.chart_row[])
  FROM public.catalog_sizechartrow r JOIN public.catalog_productvariant v ON v.id = r.variant_id
  WHERE v.product_id = p_product AND v.active
$$;

CREATE OR REPLACE FUNCTION store_pay._rec(p_status text, p_size text DEFAULT '', p_alt text DEFAULT '')
RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_build_object('status', p_status, 'size', p_size, 'alt', p_alt)
$$;

-- _bigger_first: positions i and j in the sorted chart, bigger first.
CREATE OR REPLACE FUNCTION store_pay._bigger_first(rs store_pay.chart_row[], i int, j int) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
  SELECT store_pay._rec('BETWEEN', rs[greatest(i, j)].size, rs[least(i, j)].size)
$$;

-- recommend_size
CREATE OR REPLACE FUNCTION store_pay._recommend(rs store_pay.chart_row[], h numeric, w numeric) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  n int := cardinality(rs);
  by_height int[];
  fits int[];
  below int;
  above int;
  biggest int;
  first_i int;
  second_i int;
BEGIN
  IF n = 0 THEN RETURN store_pay._rec('NO_CHART'); END IF;
  by_height := ARRAY(SELECT i FROM generate_subscripts(rs, 1) i WHERE rs[i].hmin <= h AND h <= rs[i].hmax ORDER BY i);
  IF cardinality(by_height) = 0 THEN
    IF h < rs[1].hmin THEN RETURN store_pay._rec('BELOW_CHART', rs[1].size); END IF;
    IF h > (SELECT max(x.hmax) FROM unnest(rs) x) THEN RETURN store_pay._rec('ABOVE_CHART', rs[n].size); END IF;
    SELECT max(i) INTO below FROM generate_subscripts(rs, 1) i WHERE rs[i].hmax < h;
    SELECT min(i) INTO above FROM generate_subscripts(rs, 1) i WHERE rs[i].hmin > h;
    IF w IS NOT NULL AND rs[above].wmax IS NOT NULL AND w > rs[above].wmax THEN
      IF above + 1 <= n THEN RETURN store_pay._bigger_first(rs, above, above + 1); END IF;
      RETURN store_pay._rec('ABOVE_CHART', rs[above].size);
    END IF;
    RETURN store_pay._bigger_first(rs, below, above);
  END IF;

  fits := ARRAY(SELECT i FROM unnest(by_height) i
                WHERE NOT (w IS NOT NULL AND rs[i].wmax IS NOT NULL AND w > rs[i].wmax) ORDER BY i);
  IF cardinality(fits) = 0 THEN
    biggest := (SELECT max(i) FROM unnest(by_height) i);
    IF biggest + 1 <= n THEN RETURN store_pay._bigger_first(rs, biggest, biggest + 1); END IF;
    RETURN store_pay._rec('ABOVE_CHART', rs[biggest].size);
  END IF;
  IF cardinality(fits) = 1 THEN RETURN store_pay._rec('FIT', rs[fits[1]].size); END IF;

  SELECT i INTO first_i FROM unnest(fits) i ORDER BY abs((rs[i].hmin + rs[i].hmax) / 2 - h), i LIMIT 1;
  SELECT i INTO second_i FROM unnest(fits) i ORDER BY abs((rs[i].hmin + rs[i].hmax) / 2 - h), i OFFSET 1 LIMIT 1;
  RETURN store_pay._bigger_first(rs, first_i, second_i);
END $$;

-- refine_with_shoulder
CREATE OR REPLACE FUNCTION store_pay._refine_shoulder(rs store_pay.chart_row[], res jsonb, s numeric) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  n int := cardinality(rs);
  bi int;   -- by_size: the last row with that size, as the dict keeps it
  si int;
  big_fits boolean;
  small_fits boolean;
BEGIN
  IF res ->> 'status' NOT IN ('FIT', 'BETWEEN') THEN RETURN res; END IF;
  SELECT max(i) INTO bi FROM generate_subscripts(rs, 1) i WHERE rs[i].size = res ->> 'size';
  IF res ->> 'status' = 'BETWEEN' THEN
    SELECT max(i) INTO si FROM generate_subscripts(rs, 1) i WHERE rs[i].size = res ->> 'alt';
    IF bi IS NULL OR si IS NULL THEN RETURN res; END IF;
    big_fits := CASE WHEN rs[bi].smin IS NULL OR rs[bi].smax IS NULL THEN NULL
                     ELSE rs[bi].smin <= s AND s <= rs[bi].smax END;
    small_fits := CASE WHEN rs[si].smin IS NULL OR rs[si].smax IS NULL THEN NULL
                       ELSE rs[si].smin <= s AND s <= rs[si].smax END;
    IF big_fits IS TRUE AND small_fits IS FALSE THEN RETURN store_pay._rec('FIT', rs[bi].size); END IF;
    IF small_fits IS TRUE AND big_fits IS FALSE THEN RETURN store_pay._rec('FIT', rs[si].size); END IF;
    RETURN res;
  END IF;
  IF bi IS NULL OR rs[bi].smax IS NULL OR s <= rs[bi].smax THEN RETURN res; END IF;
  -- rows.index(row): the first row equal to it
  SELECT min(i) INTO bi FROM generate_subscripts(rs, 1) i WHERE rs[i] IS NOT DISTINCT FROM rs[bi];
  IF bi + 1 <= n THEN RETURN store_pay._rec('BETWEEN', rs[bi + 1].size, rs[bi].size); END IF;
  RETURN res;
END $$;

-- suggest: the shoulder counts only when FIT_USE_SHOULDER is on and the phone was sure enough.
CREATE OR REPLACE FUNCTION store_pay._suggest(rs store_pay.chart_row[], f jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
  res jsonb := store_pay._recommend(rs, (f ->> 'h')::numeric, (f ->> 'w')::numeric);
BEGIN
  IF store_pay._cfg('fit_use_shoulder') = '1' AND f ->> 's' IS NOT NULL AND f ->> 'c' IS NOT NULL
     AND (f ->> 'c')::numeric >= nullif(store_pay._cfg('fit_shoulder_min_confidence'), '')::numeric THEN
    RETURN store_pay._refine_shoulder(rs, res, (f ->> 's')::numeric);
  END IF;
  RETURN res;
END $$;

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
  IF NOT store_pay._fit_shape_ok(d -> 'fit') THEN RETURN false; END IF;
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
    IF it ? 'customisation_data' AND (jsonb_typeof(it -> 'customisation_data') <> 'object'
                                      OR store_pay._has_upload_value(it -> 'customisation_data')) THEN
      RETURN false;
    END IF;
    IF NOT store_pay._fit_shape_ok(it -> 'fit') THEN RETURN false; END IF;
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

-- ---- OrderCreateSerializer._validate_customisation (no uploaded photos: those stay on Django) ----

-- A top-level value that is an uploaded photo key: Django signs its links and processes the image.
CREATE OR REPLACE FUNCTION store_pay._has_upload_value(data jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_typeof(data) = 'object' AND EXISTS (
    SELECT 1 FROM jsonb_each(data) e WHERE jsonb_typeof(e.value) = 'string' AND e.value #>> '{}' LIKE 'customisations/%')
$$;

-- Python's repr() of a list of options, when it is simple enough to write here (else NULL).
CREATE OR REPLACE FUNCTION store_pay._py_list_repr(v jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN bool_and(
           (jsonb_typeof(o) = 'string' AND (o #>> '{}') ~ '^[ -~]*$' AND (o #>> '{}') !~ '[''\\]')
           OR (jsonb_typeof(o) = 'number' AND o::text ~ '^-?[0-9]+$'))
         THEN '[' || coalesce(string_agg(CASE WHEN jsonb_typeof(o) = 'string' THEN '''' || (o #>> '{}') || ''''
                                              ELSE o::text END, ', ' ORDER BY n), '') || ']' END
  FROM jsonb_array_elements(v) WITH ORDINALITY t(o, n)
$$;

-- str(value) for a select value or option: text as it is, a whole number as digits; NULL otherwise.
CREATE OR REPLACE FUNCTION store_pay._py_str(v jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN jsonb_typeof(v) = 'string' THEN v #>> '{}'
              WHEN jsonb_typeof(v) = 'number' AND v::text ~ '^-?[0-9]+$' THEN v::text END
$$;

-- NULL when the data passes, {"msg": ...} for Django's 400 text, {"django": true} to let Django answer.
-- `data` is an object with no uploaded photo (checked by _order_input_ok).
CREATE OR REPLACE FUNCTION store_pay._custom_check(schema jsonb, data jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  fields jsonb;
  bad text[];
  msg text;
  e record;
  rule jsonb;
  ftype jsonb;
  maxlen jsonb;
  opts jsonb;
BEGIN
  IF data = '{}'::jsonb THEN
    IF store_pay._customisation_required(schema) THEN
      RETURN '{"msg": "Required customisation is missing."}';
    END IF;
    RETURN NULL;
  END IF;

  -- keys and short text only (one bad key: Django's order of keys is not kept in jsonb)
  bad := ARRAY(SELECT key FROM jsonb_each(data)
               WHERE jsonb_typeof(value) = 'string'
                 AND ((value #>> '{}') LIKE 'data:image%' OR length(value #>> '{}') > 2000));
  IF cardinality(bad) > 1 THEN RETURN '{"django": true}'; END IF;
  IF cardinality(bad) = 1 THEN
    RETURN jsonb_build_object('msg', format(
      'Field ''%s'' is too large or contains base64 image data. Upload image via object storage URL.', bad[1]));
  END IF;

  IF NOT store_pay._py_true(schema) THEN RETURN NULL; END IF;
  IF jsonb_typeof(schema) = 'array' THEN
    fields := schema;
  ELSIF jsonb_typeof(schema) = 'object' AND jsonb_typeof(schema -> 'fields') = 'array' THEN
    fields := schema -> 'fields';
    IF NOT store_pay._py_true(fields) THEN RETURN NULL; END IF;  -- the wrapped list is empty
  ELSE
    RETURN '{"django": true}';  -- JSON-schema format: not used by the shop
  END IF;

  -- a field without a text key would crash or be read oddly in Django
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(fields) f
             WHERE jsonb_typeof(f) = 'object' AND (f ? 'key' OR store_pay._py_true(f -> 'required'))
               AND jsonb_typeof(f -> 'key') IS DISTINCT FROM 'string') THEN
    RETURN '{"django": true}';
  END IF;

  SELECT string_agg(f ->> 'key', ', ' ORDER BY n) INTO msg
  FROM jsonb_array_elements(fields) WITH ORDINALITY t(f, n)
  WHERE jsonb_typeof(f) = 'object' AND store_pay._py_true(f -> 'required')
    AND (NOT data ? (f ->> 'key') OR data -> (f ->> 'key') IN ('null', '""'));
  IF msg IS NOT NULL THEN RETURN jsonb_build_object('msg', 'Missing required fields: ' || msg); END IF;

  -- each value against its field (fields_by_key: the last field with that key)
  bad := ARRAY[]::text[];
  msg := NULL;
  FOR e IN SELECT key, value FROM jsonb_each(data) LOOP
    SELECT f INTO rule FROM jsonb_array_elements(fields) WITH ORDINALITY t(f, n)
    WHERE jsonb_typeof(f) = 'object' AND f ->> 'key' = e.key ORDER BY n DESC LIMIT 1;
    CONTINUE WHEN rule IS NULL;
    ftype := coalesce(rule -> 'type', '"text"');
    IF ftype = '"text"' THEN
      IF jsonb_typeof(e.value) <> 'string' THEN
        bad := bad || e.key; msg := format('Field ''%s'' must be text.', e.key);
      ELSE
        maxlen := coalesce(rule -> 'max_length', '200');
        IF jsonb_typeof(maxlen) <> 'number' OR maxlen::text !~ '^-?[0-9]+$' THEN RETURN '{"django": true}'; END IF;
        IF length(e.value #>> '{}') > maxlen::text::bigint THEN
          bad := bad || e.key; msg := format('Field ''%s'' exceeds max length %s.', e.key, maxlen::text);
        END IF;
      END IF;
    ELSIF ftype = '"select"' THEN
      opts := coalesce(rule -> 'options', '[]');
      IF store_pay._py_true(opts) THEN
        IF jsonb_typeof(opts) <> 'array' OR store_pay._py_str(e.value) IS NULL
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(opts) o WHERE store_pay._py_str(o) IS NULL) THEN
          RETURN '{"django": true}';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(opts) o WHERE store_pay._py_str(o) = store_pay._py_str(e.value)) THEN
          IF store_pay._py_list_repr(opts) IS NULL THEN RETURN '{"django": true}'; END IF;
          bad := bad || e.key;
          msg := format('Invalid option ''%s'' for ''%s''. Valid options: %s',
                        store_pay._py_str(e.value), e.key, store_pay._py_list_repr(opts));
        END IF;
      END IF;
    ELSIF ftype IN ('"image"', '"image_url"') THEN
      IF jsonb_typeof(e.value) <> 'string' OR store_pay._strip(e.value #>> '{}') = '' THEN
        bad := bad || e.key; msg := format('Field ''%s'' must be a valid image file key.', e.key);
      ELSIF (e.value #>> '{}') NOT LIKE 'customisations/%' THEN
        bad := bad || e.key; msg := format('Field ''%s'' must be an uploaded object storage key.', e.key);
      END IF;
    END IF;
  END LOOP;
  IF cardinality(bad) > 1 THEN RETURN '{"django": true}'; END IF;
  IF cardinality(bad) = 1 THEN RETURN jsonb_build_object('msg', msg); END IF;
  RETURN NULL;
END $$;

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
  fc jsonb;
  ofit jsonb;              -- the order's own measurement (older phones), checked
  ifits jsonb := '[]';     -- each line's own measurement, checked (JSON null when none)
  lfits jsonb := '[]';     -- per line: {"fit": ..., "rec": ...} as copied onto the line
  lfit jsonb;
  rec jsonb;
  rs store_pay.chart_row[];
  mfit jsonb;
  latest public.schools_studentmeasurement;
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
  -- _checked_fit: the order's measurement, then each line's
  IF store_pay._has_fit(d -> 'fit') THEN
    ofit := store_pay._fit_check(d -> 'fit');
    IF ofit ? 'errors' THEN RETURN store_pay._ret(400, jsonb_build_object('fit', ofit -> 'errors')); END IF;
  END IF;
  FOR it IN SELECT value FROM jsonb_array_elements(d -> 'items') LOOP
    fc := NULL;
    IF store_pay._has_fit(it -> 'fit') THEN
      fc := store_pay._fit_check(it -> 'fit');
      IF fc ? 'errors' THEN RETURN store_pay._ret(400, jsonb_build_object('items', fc -> 'errors')); END IF;
    END IF;
    ifits := ifits || jsonb_build_array(coalesce(fc, 'null'::jsonb));
  END LOOP;
  -- A sure camera shoulder reading needs Django's FIT_USE_SHOULDER, copied by sync_store_api.
  IF p_create AND store_pay._cfg('fit_use_shoulder') = ''
     AND EXISTS (SELECT 1 FROM jsonb_array_elements(ifits || jsonb_build_array(coalesce(ofit, 'null'::jsonb))) x
                 WHERE x ->> 's' IS NOT NULL AND x ->> 'c' IS NOT NULL) THEN
    RETURN store_pay._to_django();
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
    fc := store_pay._custom_check((SELECT p.customisation_schema FROM public.catalog_productvariant v
                                   JOIN public.catalog_product p ON p.id = v.product_id
                                   WHERE v.id = (it ->> 'variant')::uuid),
                                  coalesce(it -> 'customisation_data', '{}'::jsonb));
    IF fc ? 'django' THEN RETURN store_pay._to_django(); END IF;
    IF fc ? 'msg' THEN RETURN store_pay._ret(400, jsonb_build_object('customisation_data', fc ->> 'msg')); END IF;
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

  -- _copy_fit: a line's own measurement, else the order's when the product has a size chart
  FOR r IN SELECT e.value AS it, e.n, v.product_id FROM jsonb_array_elements(d -> 'items') WITH ORDINALITY e(value, n)
           JOIN public.catalog_productvariant v ON v.id = (e.value ->> 'variant')::uuid ORDER BY e.n LOOP
    lfit := ifits -> (r.n::int - 1);
    rec := NULL;
    rs := ARRAY[]::store_pay.chart_row[];
    IF jsonb_typeof(lfit) = 'object' OR ofit IS NOT NULL THEN rs := store_pay._chart(r.product_id); END IF;
    IF jsonb_typeof(lfit) <> 'object' THEN
      lfit := CASE WHEN ofit IS NOT NULL AND cardinality(rs) > 0 THEN ofit END;
    END IF;
    IF lfit IS NOT NULL AND cardinality(rs) > 0 THEN rec := store_pay._suggest(rs, lfit); END IF;
    lfits := lfits || jsonb_build_array(jsonb_build_object('fit', lfit, 'rec', rec));
  END LOOP;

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
           p.cost_price, coalesce(e.value -> 'customisation_data', '{}'::jsonb),
           (lf.x #>> '{fit,h}')::numeric, (lf.x #>> '{fit,w}')::numeric, (lf.x #>> '{fit,s}')::numeric,
           (lf.x #>> '{fit,c}')::numeric, coalesce(lf.x #>> '{fit,source}', ''), coalesce(lf.x #>> '{fit,mv}', ''),
           coalesce((lf.x #>> '{fit,edited}')::boolean, false),
           coalesce(lf.x #>> '{rec,size}', ''), coalesce(lf.x #>> '{rec,alt}', ''),
           coalesce(lf.x #>> '{rec,status}', ''), v.size, '', NULL
    FROM jsonb_array_elements(d -> 'items') WITH ORDINALITY e(value, n)
    CROSS JOIN LATERAL (SELECT lfits -> (e.n::int - 1) AS x) lf
    JOIN public.catalog_productvariant v ON v.id = (e.value ->> 'variant')::uuid
    JOIN public.catalog_product p ON p.id = v.product_id
    ORDER BY e.n;

    INSERT INTO public.inventory_stockmovement (
      id, variant_id, city_id, school_id, quantity_change, reason, reference_order_id, created_by_id, created_at)
    SELECT gen_random_uuid(), (e.value ->> 'variant')::uuid, stock_city, st.school_id, -(e.value ->> 'quantity')::int,
           'ORDER_PLACED', new_id, u.id, now_ts
    FROM jsonb_array_elements(d -> 'items') WITH ORDINALITY e(value, n) ORDER BY e.n;

    -- _remember_measurement: the first line's own measurement, else the order's, unless it is the
    -- child's newest one already
    SELECT x INTO mfit FROM jsonb_array_elements(ifits) WITH ORDINALITY t(x, n)
    WHERE jsonb_typeof(x) = 'object' ORDER BY n LIMIT 1;
    mfit := coalesce(mfit, ofit);
    IF mfit IS NOT NULL THEN
      SELECT * INTO latest FROM public.schools_studentmeasurement WHERE student_id = st.id
      ORDER BY measured_at DESC LIMIT 1;
      IF NOT FOUND
         OR latest.height_cm IS DISTINCT FROM (mfit ->> 'h')::numeric
         OR latest.weight_kg IS DISTINCT FROM (mfit ->> 'w')::numeric
         OR latest.shoulder_cm IS DISTINCT FROM (mfit ->> 's')::numeric
         OR latest.shoulder_confidence IS DISTINCT FROM (mfit ->> 'c')::numeric
         OR latest.source IS DISTINCT FROM coalesce(nullif(mfit ->> 'source', ''), 'MANUAL')
         OR latest.shoulder_edited IS DISTINCT FROM (mfit ->> 'edited')::boolean THEN
        INSERT INTO public.schools_studentmeasurement (
          id, student_id, school_id, city_id, parent_id, height_cm, weight_kg, shoulder_cm, shoulder_confidence,
          source, shoulder_edited, measured_by_id, measured_by_role, measured_at)
        VALUES (gen_random_uuid(), st.id, st.school_id, coalesce(st.city_id, sc.city_id), st.parent_id,
                (mfit ->> 'h')::numeric, (mfit ->> 'w')::numeric, (mfit ->> 's')::numeric, (mfit ->> 'c')::numeric,
                coalesce(nullif(mfit ->> 'source', ''), 'MANUAL'), (mfit ->> 'edited')::boolean, u.id, u.role,
                clock_timestamp());
      END IF;
    END IF;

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
