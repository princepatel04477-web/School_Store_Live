-- School Store everyday reads on Supabase (phase 5a): what the phone asks for most.
--
-- Copies of the Django views on the same tables:
--   store_pay.order_get       = OrderViewSet.retrieve   GET /api/orders/<id>/   (OrderDetailSerializer)
--   store_pay.order_list      = OrderViewSet.list       GET /api/orders/        (OrderListSerializer, cursor 25)
--   store_pay.student_list    = StudentViewSet.list     GET /api/students/      (StudentSerializer, pages of 50;
--                                                       a parent's roster children are linked first, by phone)
--   store_pay.me              = MeView.get              GET /api/auth/me/       (UserSerializer)
-- Each returns {"status", "body"} (status 0 = let Django answer). Needs store_checkout.sql and store_panel.sql.
--
-- Apply:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_parent.sql

BEGIN;
SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

-- RoleScopedPermission.has_object_permission on an order the caller can already see (apply_user_scope).
CREATE OR REPLACE FUNCTION store_pay._order_object_ok(o public.orders_order, u store_pay.caller) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u.role = 'BOSS' THEN true
    WHEN u.role = 'ADMIN' THEN u.city_id IS NULL OR o.city_id = u.city_id
    WHEN u.role = 'TEACHER' AND u.all_schools THEN true
    WHEN u.role IN ('SCHOOL_ADMIN', 'TEACHER') THEN u.school_id IS NOT NULL AND o.school_id = u.school_id
    WHEN u.role = 'PARENT' THEN o.parent_id = u.id
    ELSE false END
$$;

-- GET /api/orders/<id>/  (the Worker sends it only without a query string)
CREATE OR REPLACE FUNCTION store_pay.order_get(p_order text) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  o public.orders_order;
BEGIN
  IF u IS NULL OR u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._to_django();
  END IF;
  IF p_order !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order::uuid;
  -- not found, out of scope, or refused by the object check: Django writes those answers
  IF o.id IS NULL OR NOT store_pay._can_see(o, u) OR NOT store_pay._order_object_ok(o, u) THEN
    RETURN store_pay._to_django();
  END IF;
  IF store_pay._has_private_upload(o.id) THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, store_pay.order_detail(o.id));
END $$;

-- OrderListSerializer
CREATE OR REPLACE FUNCTION store_pay._order_list_row(p_order uuid, p_now timestamptz) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', o.id, 'order_number', o.order_number, 'student_name', st.name, 'student_gr', st.gr_number,
    'school_code', sc.code, 'school_name', sc.name, 'placed_by_role', o.placed_by_role, 'status', o.status,
    'payment_view', store_pay.payment_view(o.id, p_now), 'payment_status', o.payment_status,
    'fulfillment_type', o.fulfillment_type, 'payment_method', o.payment_method,
    'subtotal', store_pay._d2(o.subtotal), 'total', store_pay._d2(o.total),
    'created_at', store_pay._iso_local(o.created_at))
    || CASE WHEN ci.id IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('city_name', ci.name) END
  FROM public.orders_order o
  LEFT JOIN public.schools_student st ON st.id = o.student_id
  LEFT JOIN public.schools_school sc ON sc.id = o.school_id
  LEFT JOIN public.schools_city ci ON ci.id = o.city_id
  WHERE o.id = p_order
$$;

-- GET /api/orders/   f: {payment_attention, status, school, branch, city, student, date_from, date_to, updated_since}
CREATE OR REPLACE FUNCTION store_pay.order_list(p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_cursor text DEFAULT '',
                                               p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  f jsonb := coalesce(p_filters, '{}');
  cur record;
  size int := store_pay._page_size(p_page_size, 25, 50);
  ids uuid[];
  pos text[];
  pg record;
  now_ts timestamptz := clock_timestamp();
BEGIN
  IF u IS NULL OR u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._to_django();
  END IF;
  SELECT * INTO cur FROM store_pay._cursor_decode(nullif(p_cursor, ''));
  IF NOT cur.ok THEN RETURN store_pay._to_django(); END IF;
  SELECT array_agg(x.id ORDER BY x.k), array_agg(store_pay._py_dt(x.created_at) ORDER BY x.k) INTO ids, pos FROM (
    SELECT o.id, o.created_at, row_number() OVER (ORDER BY
             CASE WHEN cur.c_reverse THEN o.created_at END ASC, CASE WHEN cur.c_reverse THEN o.id END ASC,
             CASE WHEN NOT cur.c_reverse THEN o.created_at END DESC, CASE WHEN NOT cur.c_reverse THEN o.id END DESC) AS k
    FROM public.orders_order o
    WHERE store_pay._can_see(o, u)
      AND (f ->> 'payment_attention' IS DISTINCT FROM '1' OR (
            o.parent_id = u.id AND o.payment_method = 'ONLINE' AND o.status <> 'CANCELLED'
            AND NOT EXISTS (SELECT 1 FROM public.orders_paymentattempt a
                            WHERE a.order_id = o.id AND a.status = 'CAPTURED' AND a.razorpay_payment_id <> ''
                              AND a.razorpay_payment_id = o.razorpay_payment_id AND a.amount_paise = o.total * 100
                              AND a.currency = 'INR')))
      AND (coalesce(f ->> 'status', '') = '' OR o.status = f ->> 'status')
      AND (coalesce(f ->> 'school', '') = '' OR o.school_id = (f ->> 'school')::uuid)
      AND (coalesce(f ->> 'branch', '') = '' OR o.branch_id = (f ->> 'branch')::uuid)
      AND (coalesce(f ->> 'city', '') = '' OR o.city_id = (f ->> 'city')::uuid)
      AND (coalesce(f ->> 'student', '') = '' OR o.student_id = (f ->> 'student')::uuid)
      AND (coalesce(f ->> 'date_from', '') = '' OR (o.created_at AT TIME ZONE 'Asia/Kolkata')::date >= (f ->> 'date_from')::date)
      AND (coalesce(f ->> 'date_to', '') = '' OR (o.created_at AT TIME ZONE 'Asia/Kolkata')::date <= (f ->> 'date_to')::date)
      AND (coalesce(f ->> 'updated_since', '') = '' OR o.updated_at > (f ->> 'updated_since')::timestamptz)
      AND (cur.c_position IS NULL OR CASE WHEN cur.c_reverse THEN o.created_at > cur.c_position::timestamptz
                                          ELSE o.created_at < cur.c_position::timestamptz END)
    ORDER BY k OFFSET cur.c_offset LIMIT size + 1) x;
  SELECT * INTO pg FROM store_pay._cursor_page(p_base, size, cur.present, cur.c_offset, cur.c_reverse, cur.c_position,
                                               coalesce(ids, ARRAY[]::uuid[]), coalesce(pos, ARRAY[]::text[]));
  RETURN store_pay._ret(200, jsonb_build_object('next', pg.next_link, 'previous', pg.previous_link,
    'results', coalesce((SELECT jsonb_agg(store_pay._order_list_row(x, now_ts) ORDER BY k)
                         FROM unnest(pg.page) WITH ORDINALITY t(x, k)), '[]'::jsonb)));
END $$;

-- schools.linking.link_children_by_phone: an OTP-verified parent's roster children (unclaimed, active).
CREATE OR REPLACE FUNCTION store_pay._link_children(u store_pay.caller) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
  ph text;
  ok boolean;
BEGIN
  IF u.role <> 'PARENT' THEN RETURN; END IF;
  SELECT regexp_replace(coalesce(x.phone, ''), '[^0-9]', '', 'g'), x.phone_verified INTO ph, ok
  FROM public.accounts_user x WHERE x.id = u.id AND x.is_active;
  IF NOT coalesce(ok, false) THEN RETURN; END IF;
  IF length(ph) > 10 THEN ph := right(ph, 10); END IF;
  IF length(ph) <> 10 OR left(ph, 1) NOT IN ('6', '7', '8', '9') THEN RETURN; END IF;
  UPDATE public.schools_student SET parent_id = u.id WHERE roster_phone = ph AND parent_id IS NULL AND active;
END $$;

-- StudentViewSet.get_queryset scope (apply_user_scope with the branch field) + filters.
-- f: {school, class, section, search, approval_status, pending, active}
CREATE OR REPLACE FUNCTION store_pay._student_list_ok(s public.schools_student, u store_pay.caller, f jsonb) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT CASE
      WHEN u.role = 'BOSS' THEN true
      WHEN u.role = 'ADMIN' THEN u.city_id IS NULL OR s.city_id = u.city_id
      WHEN u.role = 'TEACHER' AND u.all_schools THEN true
      WHEN u.role = 'TEACHER' AND u.branch_id IS NOT NULL THEN s.branch_id = u.branch_id
      WHEN u.role IN ('SCHOOL_ADMIN', 'TEACHER') THEN u.school_id IS NOT NULL AND s.school_id = u.school_id
      WHEN u.role = 'PARENT' THEN s.parent_id = u.id
      ELSE false END
    AND CASE WHEN f ? 'active' THEN
          CASE lower(f ->> 'active') WHEN 'true' THEN s.active WHEN '1' THEN s.active
                                     WHEN 'false' THEN NOT s.active WHEN '0' THEN NOT s.active ELSE true END
        ELSE u.role <> 'TEACHER' OR s.active END
    AND (coalesce(f ->> 'school', '') = '' OR s.school_id = (f ->> 'school')::uuid)
    AND (coalesce(f ->> 'class', '') = '' OR (
          WITH c AS (SELECT btrim(f ->> 'class') AS raw)
          SELECT upper(s.class) = upper(c.raw)
              OR upper(s.class) = upper(btrim(regexp_replace(regexp_replace(c.raw, '^Class ', ''), '^class ', '')))
              OR upper(s.class) = upper('Class ' || btrim(regexp_replace(regexp_replace(c.raw, '^Class ', ''), '^class ', '')))
              OR EXISTS (SELECT 1 FROM public.schools_grade g WHERE g.id = s.grade_id AND (
                   upper(g.name) = upper(c.raw)
                   OR upper(g.name) = upper('Class ' || btrim(regexp_replace(regexp_replace(c.raw, '^Class ', ''), '^class ', '')))))
          FROM c))
    AND (coalesce(f ->> 'section', '') = '' OR s.section = f ->> 'section')
    AND (coalesce(f ->> 'search', '') = ''
         OR upper(s.name) LIKE upper(replace(replace(replace(f ->> 'search', '\', '\\'), '%', '\%'), '_', '\_')) || '%'
         OR upper(s.gr_number) LIKE upper(replace(replace(replace(f ->> 'search', '\', '\\'), '%', '\%'), '_', '\_')) || '%')
    AND (coalesce(f ->> 'approval_status', '') = '' OR s.approval_status = f ->> 'approval_status')
    AND (coalesce(f ->> 'pending', '') NOT IN ('1', 'true', 'True') OR s.approval_status = 'PENDING')
    -- the ID card marker (the Worker passes all / sent / not_sent only)
    AND (coalesce(f ->> 'id_card', '') <> 'sent' OR s.id_card_sent_at IS NOT NULL)
    AND (coalesce(f ->> 'id_card', '') <> 'not_sent' OR s.id_card_sent_at IS NULL)
$$;

-- GET /api/students/   (StudentPagination: pages of 50 by school, class, section, name)
CREATE OR REPLACE FUNCTION store_pay.student_list(p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_page text DEFAULT '',
                                                 p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  f jsonb := coalesce(p_filters, '{}');
  size int := store_pay._page_size(p_page_size, 50, 50);
  total bigint;
  pages int;
  pg int;
BEGIN
  IF u IS NULL OR u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._to_django();
  END IF;
  PERFORM store_pay._link_children(u);
  SELECT count(*) INTO total FROM public.schools_student s WHERE store_pay._student_list_ok(s, u, f);
  pages := greatest(1, ceil(total::numeric / size)::int);
  pg := CASE WHEN coalesce(p_page, '') = '' THEN 1 ELSE p_page::int END;
  IF pg > pages THEN RETURN store_pay._ret(404, '{"detail": "Invalid page."}'); END IF;
  RETURN store_pay._ret(200, jsonb_build_object(
    'count', total,
    'next', CASE WHEN pg < pages THEN store_pay._set_query_param(p_base, 'page', (pg + 1)::text) END,
    'previous', CASE WHEN pg = 2 THEN store_pay._set_query_param(p_base, 'page', NULL)
                     WHEN pg > 2 THEN store_pay._set_query_param(p_base, 'page', (pg - 1)::text) END,
    'results', coalesce((SELECT jsonb_agg(store_pay._student_row(x) ORDER BY x.school_id, x.class, x.section, x.name, x.id)
                         FROM (SELECT * FROM public.schools_student s WHERE store_pay._student_list_ok(s, u, f)
                               ORDER BY s.school_id, s.class, s.section, s.name, s.id
                               OFFSET (pg - 1) * size LIMIT size) x), '[]'::jsonb)));
END $$;

-- GET /api/auth/me/  (UserSerializer without a request: issued_password is null)
CREATE OR REPLACE FUNCTION store_pay.me() RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  x public.accounts_user;
BEGIN
  IF u IS NULL THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO x FROM public.accounts_user WHERE id = u.id;
  IF x.id IS NULL THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, (
    SELECT jsonb_build_object(
      'id', x.id, 'username', x.username, 'email', x.email, 'first_name', x.first_name, 'last_name', x.last_name,
      'role', x.role, 'phone', x.phone, 'phone_verified', x.phone_verified,
      'must_change_password', x.must_change_password, 'all_schools_access', x.all_schools_access,
      'notify_order_updates', x.notify_order_updates, 'city', x.city_id, 'city_name', ci.name, 'city_state', ci.state,
      'school', x.school_id, 'school_name', sc.name, 'school_code', sc.code, 'branch', x.branch_id,
      'branch_name', CASE WHEN b.id IS NULL THEN NULL ELSE coalesce(nullif(b.name, ''), bs.name) END,
      'issued_password', NULL, 'is_active', x.is_active, 'created_at', store_pay._iso_local(x.created_at))
    FROM (SELECT 1) one
    LEFT JOIN public.schools_city ci ON ci.id = x.city_id
    LEFT JOIN public.schools_school sc ON sc.id = x.school_id
    LEFT JOIN public.schools_schoolbranch b ON b.id = x.branch_id
    LEFT JOIN public.schools_school bs ON bs.id = b.school_id));
END $$;

RESET ROLE;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA store_pay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_pay.razorpay_webhook(text, text, text) TO store_web;

DO $do$
DECLARE
  owner text := current_setting('store_pay.app_role');
  fn text;
BEGIN
  IF to_regnamespace('store_api') IS NULL THEN RETURN; END IF;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_get(order_id text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_get(order_id)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_list(filters jsonb DEFAULT '{}', base text DEFAULT '',
             cursor text DEFAULT '', page_size text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_list(filters, base, cursor, page_size)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.student_list(filters jsonb DEFAULT '{}', base text DEFAULT '',
             page text DEFAULT '', page_size text DEFAULT '') RETURNS json
             LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.student_list(filters, base, page, page_size)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.me() RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.me()'$f$;
  FOREACH fn IN ARRAY ARRAY['order_get(text)', 'order_list(jsonb, text, text, text)',
                            'student_list(jsonb, text, text, text)', 'me()'] LOOP
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
