-- School Store checkout payment steps on Supabase (phase 3b).
--
-- Line-for-line copies of the Django order actions, on the same tables:
--   store_pay.order_payment          = OrderViewSet.payment           POST /api/orders/<id>/payment/
--   store_pay.order_verify_payment   = OrderViewSet.verify_payment    POST /api/orders/<id>/verify-payment/
--   store_pay.order_reconcile        = OrderViewSet.reconcile_payment POST /api/orders/<id>/reconcile-payment/
--   store_pay.order_switch_to_cod    = OrderViewSet.switch_to_cod     POST /api/orders/<id>/switch-to-cod/
-- with payment_view (orders/payment_view.py), check_provider, and OrderDetailSerializer.
--
-- Each returns {"status": <http status>, "body": <the same JSON Django returns>}. Status 0 means
-- "let Django answer" (an ended sign-in, an order with photos it cannot sign links for, ...): the Worker sends
-- the request to Django unchanged.
--
-- The caller comes from the Supabase access token PostgREST has verified (request.jwt.claims).
-- Razorpay is reached through store_pay._rzp (pgsql-http) with keys Django copies into store_pay.config.
--
-- Apply after store_pay.sql:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_checkout.sql

BEGIN;

CREATE EXTENSION IF NOT EXISTS http WITH SCHEMA extensions;
SELECT set_config('store_pay.app_role', :'app_role', true);

SET LOCAL ROLE :"app_role";

-- Django's revoke_sessions() also records its cut-off here (accounts/revocation.py).
CREATE TABLE IF NOT EXISTS store_pay.revoked (
  user_id uuid PRIMARY KEY,
  cutoff  timestamptz NOT NULL
);
-- reconcile_order's cache.add(f"rate_limit_reconcile_{order.id}", timeout=5)
CREATE TABLE IF NOT EXISTS store_pay.reconcile_rate (
  order_id uuid PRIMARY KEY,
  until    timestamptz NOT NULL
);
REVOKE ALL ON store_pay.revoked, store_pay.reconcile_rate FROM PUBLIC;

-- ---- formatting like Django REST framework ----

-- A datetime from a SerializerMethodField (payment_view): UTC isoformat, "+00:00" written "Z".
CREATE OR REPLACE FUNCTION store_pay._iso_utc(ts timestamptz) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN ts IS NULL THEN NULL ELSE
    to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS')
    || CASE WHEN extract(microseconds FROM ts)::bigint % 1000000 = 0 THEN ''
            ELSE '.' || lpad((extract(microseconds FROM ts)::bigint % 1000000)::text, 6, '0') END
    || 'Z' END
$$;
-- A model DateTimeField: converted to TIME_ZONE (Asia/Kolkata) first.
CREATE OR REPLACE FUNCTION store_pay._iso_local(ts timestamptz) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN ts IS NULL THEN NULL ELSE
    to_char(ts AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD"T"HH24:MI:SS')
    || CASE WHEN extract(microseconds FROM ts)::bigint % 1000000 = 0 THEN ''
            ELSE '.' || lpad((extract(microseconds FROM ts)::bigint % 1000000)::text, 6, '0') END
    || '+05:30' END
$$;
-- DecimalField(decimal_places=2) as DRF writes it: "450.00"
CREATE OR REPLACE FUNCTION store_pay._money(v numeric) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN v IS NULL THEN NULL ELSE to_char(round(v, 2), 'FM9999999999990.00') END
$$;

CREATE OR REPLACE FUNCTION store_pay._ret(status int, body jsonb) RETURNS json LANGUAGE sql IMMUTABLE AS $$
  SELECT json_build_object('status', status, 'body', body)
$$;
CREATE OR REPLACE FUNCTION store_pay._to_django() RETURNS json LANGUAGE sql IMMUTABLE AS $$
  SELECT json_build_object('status', 0, 'body', '{}'::json)
$$;

-- ---- the caller (Supabase access token claims, already verified by PostgREST) ----

DO $t$ BEGIN
  IF to_regtype('store_pay.caller') IS NULL THEN
    CREATE TYPE store_pay.caller AS (
      id uuid, username text, role text, city_id uuid, school_id uuid, branch_id uuid, all_schools boolean, iat bigint
    );
  END IF;
END $t$;
-- NULL when there is no usable School Store claim set or the sign-in was ended in Django.
CREATE OR REPLACE FUNCTION store_pay._caller() RETURNS store_pay.caller LANGUAGE plpgsql STABLE AS $$
DECLARE
  c jsonb := nullif(current_setting('request.jwt.claims', true), '')::jsonb;
  m jsonb;
  r store_pay.caller;
BEGIN
  IF c IS NULL OR NOT c ? 'sub' THEN RETURN NULL; END IF;
  m := coalesce(c -> 'app_metadata', '{}');
  IF coalesce(m ->> 'store_role', '') = '' THEN RETURN NULL; END IF;
  r.id := (c ->> 'sub')::uuid;
  r.username := coalesce(m ->> 'username', '');
  r.role := m ->> 'store_role';
  r.city_id := nullif(m ->> 'city_id', '')::uuid;
  r.school_id := nullif(m ->> 'school_id', '')::uuid;
  r.branch_id := nullif(m ->> 'branch_id', '')::uuid;
  r.all_schools := coalesce((m ->> 'all_schools_access')::boolean, false);
  r.iat := (c ->> 'iat')::bigint;
  IF EXISTS (SELECT 1 FROM store_pay.revoked v WHERE v.user_id = r.id AND r.iat < extract(epoch FROM v.cutoff)) THEN
    RETURN NULL;
  END IF;
  RETURN r;
END $$;

-- common/scoping.py apply_user_scope for orders (city_id, school_id, branch_id, parent_id)
CREATE OR REPLACE FUNCTION store_pay._can_see(o public.orders_order, u store_pay.caller) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u.role = 'BOSS' THEN true
    WHEN u.role = 'ADMIN' THEN u.city_id IS NULL OR o.city_id = u.city_id
    WHEN u.role IN ('SCHOOL_ADMIN', 'TEACHER') THEN
      CASE WHEN u.role = 'TEACHER' AND u.all_schools THEN true
           WHEN u.role = 'TEACHER' AND u.branch_id IS NOT NULL THEN o.branch_id IS NOT DISTINCT FROM u.branch_id
           WHEN u.school_id IS NULL THEN false
           ELSE o.school_id = u.school_id END
    WHEN u.role = 'PARENT' THEN o.parent_id IS NOT DISTINCT FROM u.id
    ELSE false END
$$;

-- ---- Razorpay (orders/payment.py RazorpayGateway), 5 second timeout ----

CREATE OR REPLACE FUNCTION store_pay._cfg(k text) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT coalesce((SELECT value FROM store_pay.config WHERE key = k), '')
$$;

-- Raises on any failure (no keys, network, HTTP status >= 400, non-JSON), like requests.raise_for_status().
CREATE OR REPLACE FUNCTION store_pay._rzp(p_method text, p_path text, p_body jsonb DEFAULT NULL) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
  key_id text := store_pay._cfg('razorpay_key_id');
  secret text := store_pay._cfg('razorpay_key_secret');
  res extensions.http_response;
BEGIN
  IF key_id = '' OR secret = '' THEN RAISE EXCEPTION 'Payment provider is unavailable'; END IF;
  PERFORM set_config('http.timeout_msec', '5000', true);
  SELECT * INTO res FROM extensions.http((
    p_method, 'https://api.razorpay.com' || p_path,
    ARRAY[extensions.http_header('Authorization',
          'Basic ' || replace(encode(convert_to(key_id || ':' || secret, 'UTF8'), 'base64'), E'\n', ''))],
    CASE WHEN p_body IS NULL THEN NULL ELSE 'application/json' END,
    CASE WHEN p_body IS NULL THEN NULL ELSE p_body::text END
  )::extensions.http_request);
  IF res.status >= 400 THEN RAISE EXCEPTION 'Razorpay % % answered %', p_method, p_path, res.status; END IF;
  RETURN res.content::jsonb;
END $$;

-- ---- orders/payment_view.py ----

CREATE OR REPLACE FUNCTION store_pay.payment_view(p_order uuid, p_now timestamptz DEFAULT clock_timestamp(),
                                                  p_check_deferred boolean DEFAULT false) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
  o public.orders_order;
  online boolean; cancelled boolean; amount bigint; hold timestamptz;
  cap public.orders_paymentattempt; failed public.orders_paymentattempt;
  in_progress boolean; unsettled boolean; stale boolean;
  state text; can_pay boolean; settled boolean; receipt jsonb := NULL;
BEGIN
  SELECT * INTO o FROM public.orders_order WHERE id = p_order;
  online := o.payment_method = 'ONLINE';
  cancelled := o.status = 'CANCELLED';
  amount := trunc(o.total * 100)::bigint;
  hold := CASE WHEN online THEN coalesce(o.hold_expires_at, o.created_at + interval '15 minutes') END;
  SELECT * INTO cap FROM public.orders_paymentattempt a
   WHERE a.order_id = o.id AND o.razorpay_payment_id <> '' AND a.razorpay_payment_id = o.razorpay_payment_id
     AND a.status = 'CAPTURED' AND a.amount_paise = amount AND a.currency = 'INR'
   ORDER BY a.first_seen_at DESC LIMIT 1;
  SELECT * INTO failed FROM public.orders_paymentattempt a
   WHERE a.order_id = o.id AND a.status = 'FAILED' ORDER BY a.first_seen_at DESC LIMIT 1;
  in_progress := EXISTS (SELECT 1 FROM public.orders_paymentattempt a WHERE a.order_id = o.id
                         AND (a.status = 'AUTHORIZED' OR (a.status = 'CREATED' AND a.first_seen_at > p_now - interval '15 minutes')));
  unsettled := EXISTS (SELECT 1 FROM public.orders_paymentattempt a WHERE a.order_id = o.id AND a.status IN ('CAPTURED', 'REFUNDED'));
  stale := o.payment_checked_at IS NULL OR o.payment_checked_at < p_now - interval '60 seconds';
  IF cap.id IS NOT NULL THEN
    receipt := jsonb_build_object('order_number', o.order_number, 'amount_paise', cap.amount_paise,
      'paid_at', store_pay._iso_utc(cap.updated_at), 'method', cap.method,
      'payment_ref_last4', right(cap.razorpay_payment_id, 4));
    state := CASE WHEN cancelled THEN 'REFUND_DUE' WHEN online THEN 'PAID' ELSE 'PAID_DO_NOT_COLLECT' END;
  ELSIF NOT online THEN
    state := 'COD_DUE';
  ELSIF cancelled THEN
    state := CASE WHEN o.cancel_reason = 'PAYMENT_EXPIRED' THEN 'RELEASED' ELSE 'NOT_PAID' END;
  ELSIF in_progress OR unsettled OR p_check_deferred OR o.payment_check_ok IS FALSE
        OR (o.razorpay_order_id <> '' AND (stale OR o.payment_check_ok IS NOT TRUE))
        OR o.payment_status = 'PAID' OR hold <= p_now THEN
    state := 'CHECKING';
  ELSE
    state := 'NOT_PAID';
  END IF;
  can_pay := state = 'NOT_PAID' AND NOT cancelled AND hold >= p_now + interval '2 minutes';
  settled := cancelled OR (state = 'COD_DUE' AND o.status = 'DELIVERED');
  RETURN jsonb_build_object(
    'state', state,
    'amount_due_paise', CASE WHEN state IN ('COD_DUE', 'CHECKING', 'NOT_PAID') AND NOT settled THEN amount ELSE 0 END,
    'amount_paid_paise', coalesce(cap.amount_paise, 0),
    'currency', 'INR',
    'hold_expires_at', CASE WHEN cap.id IS NULL AND NOT cancelled THEN store_pay._iso_utc(hold) END,
    'last_checked_at', store_pay._iso_utc(o.payment_checked_at),
    'last_check_ok', o.payment_check_ok,
    'in_progress', in_progress,
    'last_failure_reason', CASE WHEN failed.id IS NOT NULL
                                THEN coalesce(nullif(failed.error_reason, ''), nullif(failed.error_code, '')) END,
    'can_pay_now', coalesce(can_pay, false),
    'can_switch_to_cod', coalesce(can_pay, false),
    'can_refresh', state = 'CHECKING',
    'receipt', receipt);
END $$;

-- payment_view.py check_provider: reconcile under the caller's row lock. Only gateway failures are recoverable.
CREATE OR REPLACE FUNCTION store_pay.check_provider(p_order uuid, p_source text, p_user uuid) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE
  o public.orders_order;
  data jsonb; pay jsonb; ok boolean;
BEGIN
  SELECT * INTO o FROM public.orders_order WHERE id = p_order;
  IF o.razorpay_order_id = '' THEN
    IF o.payment_check_ok IS FALSE THEN
      UPDATE public.orders_order SET payment_check_ok = NULL, payment_checked_at = NULL,
        payment_check_failed_since = NULL, updated_at = now() WHERE id = o.id;
    END IF;
    RETURN true;
  END IF;
  BEGIN
    data := store_pay._rzp('GET', '/v1/orders/' || o.razorpay_order_id || '/payments');
    IF jsonb_typeof(data) <> 'object' OR jsonb_typeof(data -> 'items') <> 'array' THEN
      RAISE EXCEPTION 'Invalid payment provider response';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(data -> 'items') p
               WHERE jsonb_typeof(p) <> 'object' OR store_pay._s(p, 'id') = '') THEN
      RAISE EXCEPTION 'Invalid payment provider response';
    END IF;
    ok := true;
  EXCEPTION WHEN others THEN
    ok := false;
  END;
  IF ok THEN
    FOR pay IN SELECT p FROM jsonb_array_elements(data -> 'items') p LOOP
      PERFORM store_pay.apply_provider_payment(o.id, pay, p_source, p_user);
    END LOOP;
  END IF;
  UPDATE public.orders_order SET payment_check_ok = ok, payment_checked_at = now(),
    payment_check_failed_since = CASE WHEN ok THEN NULL ELSE coalesce(payment_check_failed_since, now()) END,
    updated_at = now()
  WHERE id = o.id;
  IF ok AND EXISTS (SELECT 1 FROM public.orders_paymentattempt a WHERE a.order_id = o.id AND a.status = 'CREATED'
                    AND a.first_seen_at <= now() - interval '15 minutes') THEN
    PERFORM store_pay._review(o.id, 'RECONCILE_STUCK', '');
  END IF;
  RETURN ok;
END $$;

-- ---- OrderDetailSerializer ----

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

-- ---- photo download links (orders/storage.py generate_presigned_download, local storage) ----

-- urllib.parse.quote_plus as urlencode uses it: letters, digits and _.-~ kept, space as +, the rest %XX (UTF-8).
CREATE OR REPLACE FUNCTION store_pay._quote_plus(t text) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  b bytea := convert_to(coalesce(t, ''), 'UTF8');
  res text := '';
  c int;
BEGIN
  FOR i IN 0 .. length(b) - 1 LOOP
    c := get_byte(b, i);
    IF c BETWEEN 48 AND 57 OR c BETWEEN 65 AND 90 OR c BETWEEN 97 AND 122 OR c IN (45, 46, 95, 126) THEN
      res := res || chr(c);
    ELSIF c = 32 THEN
      res := res || '+';
    ELSE
      res := res || '%' || upper(lpad(to_hex(c), 2, '0'));
    END IF;
  END LOOP;
  RETURN res;
END $$;

-- Django copies its photo link key (never SECRET_KEY) and the download path (sync_store_api).
CREATE OR REPLACE FUNCTION store_pay._links_ready() RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT store_pay._cfg('photo_link_key') <> '' AND store_pay._cfg('photo_link_path') <> ''
$$;

-- The same signed link Django makes: valid 15 minutes, HMAC-SHA256 of "get:<key>:<expires>".
CREATE OR REPLACE FUNCTION store_pay._photo_link(p_key text) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN coalesce(p_key, '') = '' THEN '' ELSE
    store_pay._cfg('photo_link_path') || '?key=' || store_pay._quote_plus(p_key) || '&expires=' || x.exp
    || '&signature=' || encode(extensions.hmac(convert_to('get:' || p_key || ':' || x.exp, 'UTF8'),
                                               convert_to(store_pay._cfg('photo_link_key'), 'UTF8'), 'sha256'), 'hex')
  END
  FROM (SELECT (floor(extract(epoch FROM clock_timestamp()))::bigint + 900)::text AS exp) x
$$;

-- A top-level value that is an uploaded photo key.
CREATE OR REPLACE FUNCTION store_pay._has_upload_value(data jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_typeof(data) = 'object' AND EXISTS (
    SELECT 1 FROM jsonb_each(data) e WHERE jsonb_typeof(e.value) = 'string' AND e.value #>> '{}' LIKE 'customisations/%')
$$;

-- True when this customisation has a photo whose links only Django can make: no link key here, or a
-- _thumb / _print value that is not text (Django would sign str() of it).
CREATE OR REPLACE FUNCTION store_pay._upload_needs_django(data jsonb) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT store_pay._has_upload_value(data) AND (NOT store_pay._links_ready() OR EXISTS (
    SELECT 1 FROM jsonb_each(data) e, unnest(ARRAY['_thumb', '_print']) sfx
    WHERE jsonb_typeof(e.value) = 'string' AND e.value #>> '{}' LIKE 'customisations/%'
      AND store_pay._py_true(data -> (e.key || sfx)) AND jsonb_typeof(data -> (e.key || sfx)) <> 'string'))
$$;

-- ---- OrderDetailSerializer ----

-- get_customisation_display: photos get signed links, everything else its type and value.
CREATE OR REPLACE FUNCTION store_pay._customisation_display(data jsonb, schema jsonb) RETURNS jsonb
LANGUAGE sql STABLE AS $$
  WITH fields AS (
    SELECT f ->> 'key' AS key, coalesce(f ->> 'type', 'text') AS type, n
    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(schema) = 'array' THEN schema
                                   WHEN jsonb_typeof(schema) = 'object' AND jsonb_typeof(schema -> 'fields') = 'array'
                                     THEN schema -> 'fields'
                                   ELSE '[]'::jsonb END) WITH ORDINALITY t(f, n)
    WHERE jsonb_typeof(f) = 'object' AND f ? 'key'
  )
  SELECT coalesce(jsonb_object_agg(e.key, CASE
           WHEN x.type IN ('image', 'image_url') AND jsonb_typeof(e.value) = 'string'
                AND e.value #>> '{}' LIKE 'customisations/%' THEN jsonb_build_object(
             'type', 'image', 'file_key', e.value,
             'url', store_pay._photo_link(CASE WHEN store_pay._py_true(data -> (e.key || '_thumb'))
                                               THEN data ->> (e.key || '_thumb') ELSE e.value #>> '{}' END),
             'full_url', store_pay._photo_link(CASE WHEN store_pay._py_true(data -> (e.key || '_print'))
                                                    THEN data ->> (e.key || '_print') ELSE e.value #>> '{}' END),
             'original_url', store_pay._photo_link(e.value #>> '{}'),
             'status', CASE WHEN data ? (e.key || '_status') THEN data -> (e.key || '_status') ELSE '"PENDING"' END)
           ELSE jsonb_build_object('type', x.type, 'value', e.value) END), '{}'::jsonb)
  FROM jsonb_each(CASE WHEN jsonb_typeof(data) = 'object' THEN data ELSE '{}'::jsonb END) e
  CROSS JOIN LATERAL (SELECT coalesce((SELECT type FROM fields WHERE fields.key = e.key ORDER BY n DESC LIMIT 1),  -- last wins
                                      CASE WHEN e.key ~ '(photo|image|cover)' THEN 'image' ELSE 'text' END) AS type) x
  WHERE e.key !~ '(_print|_thumb|_status|_error|_width|_height)$'
$$;

-- True when an item's photo needs links only Django can make (see _upload_needs_django): hand to Django.
CREATE OR REPLACE FUNCTION store_pay._has_private_upload(p_order uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (SELECT 1 FROM public.orders_orderitem i
                 WHERE i.order_id = p_order AND store_pay._upload_needs_django(i.customisation_data))
$$;

CREATE OR REPLACE FUNCTION store_pay.order_detail(p_order uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', o.id, 'order_number', o.order_number, 'placed_by', o.placed_by_id, 'placed_by_role', o.placed_by_role,
    'payer', o.payer_id, 'student', o.student_id, 'student_name', st.name, 'student_gr', st.gr_number,
    'parent', o.parent_id, 'school', o.school_id, 'school_name', sc.name, 'school_code', sc.code,
    'city', o.city_id, 'city_name', ci.name, 'status', o.status,
    'payment_view', store_pay.payment_view(o.id),
    'payment_status', o.payment_status, 'fulfillment_type', o.fulfillment_type, 'payment_method', o.payment_method,
    'subtotal', store_pay._money(o.subtotal), 'total', store_pay._money(o.total),
    'delivery_details', o.delivery_details, 'razorpay_order_id', o.razorpay_order_id,
    'razorpay_payment_id', o.razorpay_payment_id,
    'items', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'id', i.id, 'variant', i.variant_id, 'variant_sku', v.sku, 'variant_size', v.size, 'product_name', p.name,
        'category', i.category_id, 'quantity', i.quantity, 'unit_price_snapshot', store_pay._money(i.unit_price_snapshot),
        'customisation_data', i.customisation_data,
        'customisation_display', store_pay._customisation_display(i.customisation_data, p.customisation_schema),
        'measurement', CASE WHEN i.fit_height_cm IS NULL THEN NULL ELSE jsonb_build_object(
          'height_cm', i.fit_height_cm::float8, 'weight_kg', i.fit_weight_kg::float8,
          'shoulder_cm', i.fit_shoulder_cm::float8, 'source', i.fit_source, 'shoulder_edited', i.fit_shoulder_edited,
          'recommended_size', i.recommended_size, 'recommendation_status', i.recommendation_status,
          'chosen_size', i.chosen_size) END,
        'chosen_size', i.chosen_size, 'recommended_size', i.recommended_size,
        'fit_feedback', i.fit_feedback, 'fit_feedback_answered_at', store_pay._iso_local(i.fit_feedback_answered_at)))
      FROM public.orders_orderitem i
      JOIN public.catalog_productvariant v ON v.id = i.variant_id
      JOIN public.catalog_product p ON p.id = v.product_id
      WHERE i.order_id = o.id), '[]'::jsonb),
    'status_events', coalesce((
      SELECT jsonb_agg(jsonb_build_object('id', e.id, 'status', e.status, 'timestamp', store_pay._iso_local(e."timestamp"),
                                          'changed_by', e.changed_by_id, 'note', e.note) ORDER BY e."timestamp")
      FROM public.orders_orderstatusevent e WHERE e.order_id = o.id), '[]'::jsonb),
    'payment_attempts', coalesce((
      SELECT jsonb_agg(jsonb_build_object('id', a.id, 'razorpay_payment_id', a.razorpay_payment_id, 'status', a.status,
        'method', a.method, 'amount_paise', a.amount_paise, 'currency', a.currency, 'error_code', a.error_code,
        'error_reason', a.error_reason, 'first_seen_at', store_pay._iso_local(a.first_seen_at),
        'updated_at', store_pay._iso_local(a.updated_at), 'last_source', a.last_source) ORDER BY a.first_seen_at DESC)
      FROM public.orders_paymentattempt a WHERE a.order_id = o.id), '[]'::jsonb),
    'payment_reviews', coalesce((
      SELECT jsonb_agg(jsonb_build_object('id', r.id, 'order', r.order_id, 'payment_id', r.payment_id, 'reason', r.reason,
        'created_at', store_pay._iso_local(r.created_at), 'resolved_at', store_pay._iso_local(r.resolved_at),
        'notes', r.notes) ORDER BY r.created_at DESC)
      FROM public.orders_paymentreview r WHERE r.order_id = o.id), '[]'::jsonb),
    'last_attempt_failed', (
      SELECT CASE WHEN a.status = 'FAILED' THEN coalesce(nullif(a.error_reason, ''), nullif(a.error_code, ''),
                                                          'Payment attempt failed') END
      FROM public.orders_paymentattempt a WHERE a.order_id = o.id ORDER BY a.first_seen_at DESC LIMIT 1),
    'created_at', store_pay._iso_local(o.created_at), 'updated_at', store_pay._iso_local(o.updated_at))
  FROM public.orders_order o
  JOIN public.schools_student st ON st.id = o.student_id
  JOIN public.schools_school sc ON sc.id = o.school_id
  JOIN public.schools_city ci ON ci.id = o.city_id
  WHERE o.id = p_order
$$;

-- How DRF's JSON encoder writes a datetime a SerializerMethodField returns: isoformat() of the UTC value,
-- with "+00:00" written as "Z" (ParentOrderDetailSerializer.get_tracking booked_at).
CREATE OR REPLACE FUNCTION store_pay._iso_utc_z(ts timestamptz) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN ts IS NULL THEN NULL ELSE
    to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS')
    || CASE WHEN extract(microseconds FROM ts)::bigint % 1000000 = 0 THEN ''
            ELSE '.' || lpad((extract(microseconds FROM ts)::bigint % 1000000)::text, 6, '0') END
    || 'Z' END
$$;

-- ParentOrderDetailSerializer: what a parent sees of one order. No payer/placed_by/parent ids, delivery
-- details, payment ids, attempts or reviews; status events carry only status and time (no note, no staff
-- id); tracking is the India Post booking for a home delivery once it is handed over.
CREATE OR REPLACE FUNCTION store_pay.parent_order_detail(p_order uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', d -> 'id', 'order_number', d -> 'order_number', 'student', d -> 'student',
    'student_name', d -> 'student_name', 'school_name', d -> 'school_name', 'status', d -> 'status',
    'payment_view', d -> 'payment_view', 'payment_status', d -> 'payment_status',
    'fulfillment_type', d -> 'fulfillment_type', 'payment_method', d -> 'payment_method',
    'subtotal', d -> 'subtotal', 'total', d -> 'total', 'items', d -> 'items',
    'status_events', coalesce((
      SELECT jsonb_agg(jsonb_build_object('status', e -> 'status', 'timestamp', e -> 'timestamp') ORDER BY n)
      FROM jsonb_array_elements(d -> 'status_events') WITH ORDINALITY AS x(e, n)), '[]'::jsonb),
    'tracking', CASE WHEN o.fulfillment_type <> 'HOME_DELIVERY' OR s.id IS NULL THEN 'null'::jsonb
                     ELSE jsonb_build_object('article_number', s.article_number,
                                             'booked_at', store_pay._iso_utc_z(s.booked_at)) END,
    'created_at', d -> 'created_at', 'updated_at', d -> 'updated_at')
  FROM public.orders_order o
  CROSS JOIN LATERAL (SELECT store_pay.order_detail(o.id) AS d) dd
  LEFT JOIN public.orders_shipment s ON s.order_id = o.id
  WHERE o.id = p_order
$$;

-- OrderViewSet.detail_serializer: parents get ParentOrderDetailSerializer, everyone else OrderDetailSerializer.
CREATE OR REPLACE FUNCTION store_pay.order_detail_for(p_order uuid, p_role text) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN p_role = 'PARENT' THEN store_pay.parent_order_detail(p_order)
              ELSE store_pay.order_detail(p_order) END
$$;

-- ---- the actions ----

-- get_object() + RoleScopedPermission for a write action, and the payer rule.
-- Returns NULL when the caller may go on; otherwise the answer to send.
CREATE OR REPLACE FUNCTION store_pay._gate(p_order uuid, u store_pay.caller, payer_message text) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  o public.orders_order;
BEGIN
  IF u IS NULL THEN RETURN store_pay._to_django(); END IF;
  IF u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._ret(403, jsonb_build_object('detail', 'You do not have permission to perform this action.'));
  END IF;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order;
  IF NOT FOUND OR NOT store_pay._can_see(o, u) THEN
    RETURN store_pay._ret(404, jsonb_build_object('detail', 'No Order matches the given query.'));
  END IF;
  IF u.role <> 'BOSS' AND o.payer_id IS DISTINCT FROM u.id THEN
    RETURN store_pay._ret(403, jsonb_build_object('detail', payer_message));
  END IF;
  RETURN NULL;
END $$;

-- OrderViewSet.payment
CREATE OR REPLACE FUNCTION store_pay.order_payment(p_order uuid) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._gate(p_order, u, 'Only the assigned payer may start payment.');
  o public.orders_order; payer public.accounts_user; v jsonb; code text; t timestamptz; hold timestamptz;
  rzp jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order FOR UPDATE;
  SELECT * INTO payer FROM public.accounts_user WHERE id = o.payer_id;
  IF o.payment_method = 'ONLINE' AND o.razorpay_order_id <> '' THEN
    IF NOT store_pay.check_provider(o.id, 'RECONCILE', u.id) THEN
      RETURN store_pay._ret(503, jsonb_build_object('code', 'payment_check_failed', 'payment_view', store_pay.payment_view(o.id)));
    END IF;
    SELECT * INTO o FROM public.orders_order WHERE id = p_order;
  END IF;
  t := clock_timestamp();
  v := store_pay.payment_view(o.id, t);
  hold := (v ->> 'hold_expires_at')::timestamptz;
  IF v -> 'receipt' <> 'null'::jsonb OR o.payment_status = 'PAID' THEN code := 'already_paid';
  ELSIF (v ->> 'in_progress')::boolean THEN code := 'payment_in_progress';
  ELSIF hold IS NULL THEN code := 'payment_unavailable';
  ELSIF hold < t + interval '2 minutes' THEN code := 'hold_too_short';
  ELSIF NOT (v ->> 'can_pay_now')::boolean THEN code := 'payment_unavailable';
  ELSE
    IF o.razorpay_order_id = '' THEN
      BEGIN
        rzp := store_pay._rzp('POST', '/v1/orders', jsonb_build_object(
          'amount', trunc(o.total * 100)::bigint, 'currency', 'INR', 'receipt', o.order_number,
          'notes', jsonb_build_object('store_order_id', o.id)));
        IF coalesce(rzp ->> 'id', '') = '' THEN RAISE EXCEPTION 'no order id from Razorpay'; END IF;
      EXCEPTION WHEN others THEN
        UPDATE public.orders_order SET payment_checked_at = t, payment_check_ok = false,
          payment_check_failed_since = coalesce(payment_check_failed_since, t), updated_at = now()
        WHERE id = o.id;
        RETURN store_pay._ret(503, jsonb_build_object('code', 'payment_check_failed', 'payment_view', store_pay.payment_view(o.id)));
      END;
      UPDATE public.orders_order SET razorpay_order_id = rzp ->> 'id', updated_at = now() WHERE id = o.id
      RETURNING * INTO o;
    END IF;
    RETURN store_pay._ret(200, jsonb_build_object(
      'key_id', store_pay._cfg('razorpay_key_id'),
      'razorpay_order_id', o.razorpay_order_id,
      'amount_paise', (v ->> 'amount_due_paise')::bigint,
      'currency', 'INR',
      'store_order_number', o.order_number,
      'hold_expires_at', v ->> 'hold_expires_at',
      'prefill', jsonb_build_object(
        'name', CASE WHEN payer.id IS NULL THEN '' ELSE btrim(coalesce(payer.first_name, '') || ' ' || coalesce(payer.last_name, '')) END,
        'contact', CASE WHEN payer.id IS NULL THEN '' ELSE payer.phone END)));
  END IF;
  RETURN store_pay._ret(409, jsonb_build_object('code', code, 'payment_view', v));
END $$;

-- OrderViewSet.verify_payment
CREATE OR REPLACE FUNCTION store_pay.order_verify_payment(p_order uuid, p_data jsonb) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._gate(p_order, u, 'Only the assigned payer may verify payment.');
  o public.orders_order; d jsonb := coalesce(p_data, '{}'); rzp_order text; pid text; sig text; secret text;
  entity jsonb; attempt_id uuid; a public.orders_paymentattempt; body jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF store_pay._has_private_upload(p_order) THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order;
  rzp_order := o.razorpay_order_id;
  pid := coalesce(d ->> 'razorpay_payment_id', '');
  sig := coalesce(d ->> 'razorpay_signature', '');
  secret := store_pay._cfg('razorpay_key_secret');
  -- The signature must be for THIS order's Razorpay order id, never one the client sends.
  IF rzp_order = '' OR (d ? 'razorpay_order_id' AND d ->> 'razorpay_order_id' IS DISTINCT FROM rzp_order)
     OR secret = ''
     OR encode(extensions.hmac(convert_to(rzp_order || '|' || pid, 'UTF8'), convert_to(secret, 'UTF8'), 'sha256'), 'hex') <> sig THEN
    RETURN store_pay._ret(400, jsonb_build_object('detail', 'Invalid payment signature.'));
  END IF;
  IF sig <> '' THEN
    UPDATE public.orders_order SET razorpay_signature = sig, updated_at = now() WHERE id = o.id;
  END IF;
  BEGIN
    entity := store_pay._rzp('GET', '/v1/payments/' || pid);
  EXCEPTION WHEN others THEN
    entity := NULL;
  END;
  IF entity IS NULL OR entity = '{}'::jsonb OR jsonb_typeof(entity) = 'null' THEN
    RETURN store_pay._ret(503, jsonb_build_object('detail', 'Unable to contact payment provider. Please try again.'));
  END IF;
  attempt_id := store_pay.apply_provider_payment(o.id, entity, 'VERIFY', u.id);
  SELECT * INTO a FROM public.orders_paymentattempt WHERE id = attempt_id;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order;
  body := store_pay.order_detail(o.id);
  IF o.payment_status = 'PAID' THEN body := body || '{"status": "paid"}';
  ELSIF a.status = 'AUTHORIZED' THEN body := body || '{"status": "confirming"}';
  ELSIF a.status = 'FAILED' THEN
    body := body || jsonb_build_object('status', 'failed', 'reason', coalesce(nullif(a.error_reason, ''), a.error_code));
  ELSE body := body || '{"status": "confirming"}';
  END IF;
  RETURN store_pay._ret(200, body);
END $$;

-- OrderViewSet.reconcile_payment / payment_view.reconcile_order
CREATE OR REPLACE FUNCTION store_pay.order_reconcile(p_order uuid) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._gate(p_order, u, 'Only the assigned payer may reconcile payment.');
  o public.orders_order; checked boolean;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order FOR UPDATE;
  DELETE FROM store_pay.reconcile_rate WHERE until < now();
  INSERT INTO store_pay.reconcile_rate (order_id, until) VALUES (o.id, now() + interval '5 seconds')
  ON CONFLICT (order_id) DO NOTHING;
  checked := FOUND;
  IF checked AND (o.payment_method = 'ONLINE' OR o.razorpay_order_id <> '') THEN
    checked := store_pay.check_provider(o.id, 'RECONCILE', u.id);
  END IF;
  RETURN store_pay._ret(200, jsonb_build_object('checked', checked, 'retry_after_seconds', 5,
    'payment_view', store_pay.payment_view(o.id, clock_timestamp(), NOT checked)));
END $$;

-- OrderViewSet.switch_to_cod
CREATE OR REPLACE FUNCTION store_pay.order_switch_to_cod(p_order uuid) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._gate(p_order, u, 'Only the assigned payer may switch payment method.');
  o public.orders_order; v jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order FOR UPDATE;
  IF o.payment_method = 'COD' THEN
    RETURN store_pay._ret(200, jsonb_build_object('payment_method', 'COD', 'payment_view', store_pay.payment_view(o.id)));
  END IF;
  IF NOT store_pay.check_provider(o.id, 'RECONCILE', u.id) THEN
    RETURN store_pay._ret(503, jsonb_build_object('code', 'payment_check_failed', 'payment_view', store_pay.payment_view(o.id)));
  END IF;
  v := store_pay.payment_view(o.id);
  IF NOT (v ->> 'can_switch_to_cod')::boolean THEN
    RETURN store_pay._ret(409, jsonb_build_object('code', 'cod_unavailable', 'payment_view', v));
  END IF;
  UPDATE public.orders_order SET payment_method = 'COD', hold_expires_at = NULL, updated_at = now()
  WHERE id = o.id RETURNING * INTO o;
  PERFORM store_pay._status_event(o.id, o.status, u.id, 'Payment method changed to Cash on Delivery.');
  RETURN store_pay._ret(200, jsonb_build_object('payment_method', 'COD', 'payment_view', store_pay.payment_view(o.id)));
END $$;

RESET ROLE;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA store_pay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_pay.razorpay_webhook(text, text, text) TO store_web;

-- Expose the actions to signed-in users through the catalogue API (role "authenticated" from the token).
DO $do$
DECLARE
  owner text := current_setting('store_pay.app_role');
  fn text;
BEGIN
  IF to_regnamespace('store_api') IS NULL THEN RETURN; END IF;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_payment(order_id uuid) RETURNS json
             LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_payment(order_id)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_verify_payment(order_id uuid, data jsonb DEFAULT '{}') RETURNS json
             LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_verify_payment(order_id, data)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_reconcile_payment(order_id uuid) RETURNS json
             LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_reconcile(order_id)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_switch_to_cod(order_id uuid) RETURNS json
             LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_switch_to_cod(order_id)'$f$;
  FOREACH fn IN ARRAY ARRAY['order_payment(uuid)', 'order_verify_payment(uuid, jsonb)',
                            'order_reconcile_payment(uuid)', 'order_switch_to_cod(uuid)'] LOOP
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
