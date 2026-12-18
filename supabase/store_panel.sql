-- School Store admin panel reads on Supabase (phase 4b).
--
-- Read-only copies of panel/views.py on the same tables (the Worker sends only plain YYYY-MM-DD dates and
-- lower-case UUIDs; anything else, and an ended sign-in, goes to Django):
--   store_pay.panel_dashboard   = DashboardView          GET /api/panel/dashboard/
--   store_pay.panel_commission  = CommissionView         GET /api/panel/commission/
--   store_pay.panel_filters     = PanelFilterOptionsView GET /api/panel/filters/
--   store_pay.panel_schools     = PanelSchoolsView       GET /api/panel/schools/
--   store_pay.panel_orders      = PanelOrdersView.list   GET /api/panel/orders/          (cursor pages of 50)
--   store_pay.panel_payments_to_check = PaymentsToCheckView GET /api/panel/payments/needs-reconciliation/
--   store_pay.panel_students    = PanelStudentViewSet.list    GET /api/panel/students/   (cursor pages of 50)
--   store_pay.panel_students_pending = .pending          GET /api/panel/students/pending/
--   store_pay.panel_student_orders   = .orders           GET /api/panel/students/<id>/orders/
--   store_pay.panel_teachers    = PanelTeacherViewSet.list    GET /api/panel/teachers/   (pages of 25)
-- Paging links are built as Django REST framework builds them, from the URL the Worker passes.
--   store_pay.panel_city_daily_sales = CityDailySalesView  GET /api/panel/city-daily-sales/
--   store_pay.panel_teacher_summary  = TeacherSummaryView  GET /api/panel/teacher-summary/
-- Django keeps the writes (children, teacher sign-ins), the size-advice report, and the export, tailor-sheet
-- and import jobs (Celery builds those files on the store server).
-- with panel/services.py (resolve_school, resolve_range, summary_totals, category_breakdown, daily_trend,
-- commission_payload) and the panel serializers. Each returns {"status", "body"} (status 0 = let Django answer).
-- Needs store_checkout.sql and store_boss.sql (caller, formatting, _q_half_even, _today).
--
-- Apply:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_panel.sql

BEGIN;
SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

-- RoleScopedPermission with read_roles BOSS, ADMIN, SCHOOL_ADMIN. NULL = go on.
CREATE OR REPLACE FUNCTION store_pay._panel_gate(u store_pay.caller) RETURNS json LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u IS NULL THEN store_pay._to_django()
    WHEN u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN')
      THEN store_pay._ret(403, jsonb_build_object('detail', 'You do not have permission to perform this action.'))
  END
$$;

-- schools_for_user: active schools in scope, by name.
CREATE OR REPLACE FUNCTION store_pay._panel_schools(u store_pay.caller) RETURNS SETOF public.schools_school
LANGUAGE sql STABLE AS $$
  SELECT s.* FROM public.schools_school s
  WHERE s.active AND CASE
    WHEN u.role = 'BOSS' THEN true
    WHEN u.role = 'ADMIN' THEN s.city_id IS NOT DISTINCT FROM u.city_id
    WHEN u.role IN ('SCHOOL_ADMIN', 'TEACHER') THEN s.id IS NOT DISTINCT FROM u.school_id
    ELSE false END
  ORDER BY s.name
$$;

-- SchoolScopedMixin.get_school / resolve_school. p_school '' = none chosen. Sets `bad` to the 404.
CREATE OR REPLACE FUNCTION store_pay._panel_school(u store_pay.caller, p_school text,
                                                   OUT school public.schools_school, OUT bad json)
LANGUAGE plpgsql STABLE AS $$
BEGIN
  IF u.role IN ('SCHOOL_ADMIN', 'TEACHER') AND u.school_id IS NOT NULL THEN
    IF p_school <> '' AND u.school_id::text <> p_school THEN
      school := NULL;
    ELSE
      SELECT * INTO school FROM public.schools_school WHERE id = u.school_id;
    END IF;
  ELSIF p_school <> '' THEN
    SELECT * INTO school FROM store_pay._panel_schools(u) s WHERE s.id = p_school::uuid LIMIT 1;
  ELSE
    SELECT * INTO school FROM store_pay._panel_schools(u) s ORDER BY s.name LIMIT 1;
  END IF;
  IF school.id IS NULL THEN
    bad := store_pay._ret(404, jsonb_build_object('detail', CASE WHEN p_school = ''
      THEN 'No school is available for this account.' ELSE 'That school is not in your scope.' END));
  END IF;
END $$;

-- resolve_range: both dates or the last 30 days; swapped when reversed; at most 366 days.
CREATE OR REPLACE FUNCTION store_pay._panel_range(p_from text, p_to text, OUT d_from date, OUT d_to date, OUT bad json)
LANGUAGE plpgsql STABLE AS $$
DECLARE
  t date;
BEGIN
  d_from := nullif(p_from, '')::date;
  d_to := nullif(p_to, '')::date;
  IF d_from IS NULL OR d_to IS NULL THEN
    d_to := store_pay._today();
    d_from := d_to - 29;
  END IF;
  IF d_to < d_from THEN t := d_from; d_from := d_to; d_to := t; END IF;
  IF d_to - d_from > 366 THEN
    bad := store_pay._ret(400, '{"date_range": "Pick a range of 366 days or fewer."}');
  END IF;
END $$;

-- A DRF DecimalField(decimal_places=2) value: quantized half-even, two places.
CREATE OR REPLACE FUNCTION store_pay._d2(v numeric) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN v IS NULL THEN NULL ELSE store_pay._q_half_even(v, 2) END
$$;

-- SchoolBriefSerializer
CREATE OR REPLACE FUNCTION store_pay._school_brief(s public.schools_school) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object('id', s.id, 'name', s.name, 'code', s.code,
                            'commission_rate', store_pay._d2(s.commission_rate))
         || CASE WHEN s.city_id IS NULL THEN '{}'::jsonb  -- DRF skips the field when there is no city
                 ELSE jsonb_build_object('city_name', (SELECT c.name FROM public.schools_city c WHERE c.id = s.city_id)) END
$$;

-- summary_totals (DailySchoolTotal), as DashboardTotalsSerializer writes it; cost and margin for the Boss only.
CREATE OR REPLACE FUNCTION store_pay._panel_totals(p_school uuid, d_from date, d_to date, boss boolean,
                                                   OUT body jsonb, OUT gross numeric, OUT n_orders bigint,
                                                   OUT n_units bigint, OUT cost numeric)
LANGUAGE plpgsql STABLE AS $$
BEGIN
  SELECT coalesce(sum(t.orders), 0), coalesce(sum(t.units), 0), coalesce(sum(t.revenue), 0.00), coalesce(sum(t.cost), 0.00)
    INTO n_orders, n_units, gross, cost
  FROM public.analytics_dailyschooltotal t WHERE t.school_id = p_school AND t.date BETWEEN d_from AND d_to;
  body := jsonb_build_object('orders', n_orders, 'units', n_units, 'gross_sales', store_pay._d2(gross),
            'average_order_value', CASE WHEN n_orders > 0 THEN store_pay._q_half_even(gross / n_orders, 2) ELSE '0.00' END);
  IF boss THEN
    body := body || jsonb_build_object('cost', store_pay._d2(cost), 'margin', store_pay._d2(gross - cost));
  END IF;
END $$;

-- commission_payload + CommissionSectionSerializer.
-- The partner commission ledger is the one official figure (decided 2026-12-18): the period's net
-- commission and the amount waiting to be paid. schools_school.commission_rate is no longer used.
DROP FUNCTION IF EXISTS store_pay._commission(public.schools_school, numeric);
CREATE OR REPLACE FUNCTION store_pay._commission(s public.schools_school, gross numeric, d_from date, d_to date)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
  r record;
  has_ledger boolean;
  net bigint;
  earned bigint;
  paid bigint;
  pct text;
  label text;
BEGIN
  -- partners.commission.resolve_rule_for_date(school, d_to)
  SELECT * INTO r FROM public.partners_schoolcommissionrule x
  WHERE x.school_id = s.id AND x.active AND x.effective_from <= d_to
    AND (x.effective_to IS NULL OR x.effective_to >= d_to)
  ORDER BY x.effective_from DESC, x.created_at DESC LIMIT 1;
  SELECT EXISTS (SELECT 1 FROM public.partners_schoolcommissionledger l WHERE l.school_id = s.id) INTO has_ledger;

  IF r.id IS NULL AND NOT has_ledger THEN
    RETURN jsonb_build_object(
      'rate_set', false, 'rate', NULL, 'rate_display', 'Not set', 'basis', 'partner_ledger',
      'gross_sales', store_pay._d2(gross), 'commission_amount', NULL, 'pending_amount', NULL, 'currency', 'INR',
      'note', 'Commission is not set for this school, so no commission is shown. The Boss sets it in Commission settings.');
  END IF;

  SELECT coalesce(sum(l.commission_paise), 0) INTO net FROM public.partners_schoolcommissionledger l
  WHERE l.school_id = s.id AND l.transaction_date BETWEEN d_from AND d_to;
  -- get_school_commission_balances: earned (net of reversals) minus completed and reversed payments
  SELECT coalesce(sum(l.commission_paise), 0) INTO earned FROM public.partners_schoolcommissionledger l
  WHERE l.school_id = s.id;
  SELECT coalesce(sum(t.amount_paise), 0) INTO paid FROM public.partners_schoolsettlement t
  WHERE t.school_id = s.id AND t.status IN ('COMPLETED', 'REVERSED');

  IF r.id IS NULL THEN
    label := 'Earlier arrangement';
  ELSE
    -- f"{rate.normalize():f}%": trailing zeros (and a bare point) dropped
    pct := rtrim(rtrim(r.default_rate_percent::text, '0'), '.') || '%';
    label := CASE r.method
      WHEN 'PERCENTAGE' THEN pct
      WHEN 'FIXED_PER_UNIT' THEN 'Rs. ' || to_char(r.fixed_amount_paise / 100.0, 'FM999,999,999,990.00') || ' per unit'
      WHEN 'PRODUCT_SPECIFIC' THEN 'Set per product'
      ELSE pct || ', with product rates' END;
  END IF;

  RETURN jsonb_build_object(
    'rate_set', true,
    'rate', CASE WHEN r.method IN ('PERCENTAGE', 'DEFAULT_WITH_OVERRIDES') THEN store_pay._d2(r.default_rate_percent) END,
    'rate_display', label, 'basis', 'partner_ledger', 'gross_sales', store_pay._d2(gross),
    'commission_amount', store_pay._d2(net / 100.0), 'pending_amount', store_pay._d2((earned - paid) / 100.0),
    'currency', 'INR',
    'note', 'Counts delivered, paid orders after refunds, returns and exchanges, by the date the commission was recorded.');
END $$;

-- GET /api/panel/dashboard/
CREATE OR REPLACE FUNCTION store_pay.panel_dashboard(p_school text DEFAULT '', p_from text DEFAULT '', p_to text DEFAULT '')
RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  d record;
  t record;
  bucket text;
  cats jsonb;
  daily jsonb;
  total numeric;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  SELECT * INTO d FROM store_pay._panel_range(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT * INTO t FROM store_pay._panel_totals((sc.school).id, d.d_from, d.d_to, u.role = 'BOSS');

  -- category_breakdown (DailySalesSummary), biggest sales first
  SELECT coalesce(sum(x.gross), 0) INTO total FROM (
    SELECT sum(s.revenue) AS gross FROM public.analytics_dailysalessummary s
    WHERE s.school_id = (sc.school).id AND s.date BETWEEN d.d_from AND d.d_to GROUP BY s.category_id) x;
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'category_id', x.category_id, 'category', x.name, 'orders', x.orders, 'units', x.units,
           'gross_sales', store_pay._d2(coalesce(x.gross, 0.00)),
           'share_pct', CASE WHEN total <> 0 THEN store_pay._q_half_even(coalesce(x.gross, 0.00) / total * 100, 1) ELSE '0.0' END)
         ORDER BY x.gross DESC NULLS LAST), '[]'::jsonb)
    INTO cats
  FROM (SELECT s.category_id, c.name, coalesce(sum(s.orders), 0) AS orders, coalesce(sum(s.units), 0) AS units,
               sum(s.revenue) AS gross
        FROM public.analytics_dailysalessummary s LEFT JOIN public.catalog_category c ON c.id = s.category_id
        WHERE s.school_id = (sc.school).id AND s.date BETWEEN d.d_from AND d.d_to
        GROUP BY s.category_id, c.name) x;

  -- daily_trend through fill_series (ranges are at most 367 days: day or week buckets)
  bucket := CASE WHEN d.d_to - d.d_from + 1 <= 92 THEN 'day' WHEN d.d_to - d.d_from + 1 <= 400 THEN 'week' ELSE 'month' END;
  WITH sums AS (
    SELECT CASE bucket WHEN 'week' THEN date_trunc('week', r.date)::date
                       WHEN 'month' THEN date_trunc('month', r.date)::date ELSE r.date END AS b,
           sum(r.orders) AS orders, sum(r.units) AS units, sum(r.revenue) AS gross
    FROM public.analytics_dailyschooltotal r
    WHERE r.school_id = (sc.school).id AND r.date BETWEEN d.d_from AND d.d_to GROUP BY 1
  ), buckets AS (
    SELECT g::date AS b FROM generate_series(
      CASE bucket WHEN 'week' THEN date_trunc('week', d.d_from)::date
                  WHEN 'month' THEN date_trunc('month', d.d_from)::date ELSE d.d_from END,
      d.d_to,
      CASE bucket WHEN 'week' THEN interval '7 days' WHEN 'month' THEN interval '1 month' ELSE interval '1 day' END) g
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'date', greatest(k.b, d.d_from)::text, 'bucket', bucket,
           'orders', coalesce(s.orders, 0), 'units', coalesce(s.units, 0),
           'gross_sales', store_pay._d2(coalesce(s.gross, 0.00))) ORDER BY k.b), '[]'::jsonb)
    INTO daily
  FROM buckets k LEFT JOIN sums s ON s.b = k.b;

  RETURN store_pay._ret(200, jsonb_build_object(
    'school', store_pay._school_brief(sc.school),
    'date_from', d.d_from::text, 'date_to', d.d_to::text, 'days', d.d_to - d.d_from + 1,
    'totals', t.body, 'categories', cats, 'daily', daily,
    'commission', store_pay._commission(sc.school, t.gross, d.d_from, d.d_to),
    'pending_students', (SELECT count(*) FROM public.schools_student st
                         WHERE st.school_id = (sc.school).id AND st.approval_status = 'PENDING'),
    'notes', jsonb_build_array(
      'Totals come from the daily sales rollup, not from scanning orders.',
      'Category orders do not add up to the total: an order with items in two categories is counted once in each.')));
END $$;

-- GET /api/panel/commission/
CREATE OR REPLACE FUNCTION store_pay.panel_commission(p_school text DEFAULT '', p_from text DEFAULT '', p_to text DEFAULT '')
RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  d record;
  t record;
  body jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  SELECT * INTO d FROM store_pay._panel_range(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT * INTO t FROM store_pay._panel_totals((sc.school).id, d.d_from, d.d_to, u.role = 'BOSS');
  body := jsonb_build_object(
    'school', store_pay._school_brief(sc.school), 'date_from', d.d_from::text, 'date_to', d.d_to::text,
    'orders', t.n_orders, 'units', t.n_units, 'gross_sales', store_pay._d2(t.gross),
    'commission', store_pay._commission(sc.school, t.gross, d.d_from, d.d_to));
  IF u.role = 'BOSS' THEN
    body := body || jsonb_build_object('cost', store_pay._d2(t.cost), 'margin', store_pay._d2(t.gross - t.cost));
  END IF;
  RETURN store_pay._ret(200, body);
END $$;

-- GET /api/panel/filters/
CREATE OR REPLACE FUNCTION store_pay.panel_filters(p_school text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  today date := store_pay._today();
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  RETURN store_pay._ret(200, jsonb_build_object(
    'school', jsonb_build_object('id', (sc.school).id, 'name', (sc.school).name, 'code', (sc.school).code),
    'classes', coalesce((SELECT jsonb_agg(x.class_name ORDER BY x.class_name) FROM (
                 SELECT DISTINCT st.class AS class_name FROM public.schools_student st WHERE st.school_id = (sc.school).id) x), '[]'),
    'sections', coalesce((SELECT jsonb_agg(x.section ORDER BY x.section) FROM (
                 SELECT DISTINCT st.section FROM public.schools_student st WHERE st.school_id = (sc.school).id) x), '[]'),
    'categories', coalesce((SELECT jsonb_agg(jsonb_build_object('id', c.id::text, 'name', c.name)
                                             ORDER BY c.display_order, c.name)
                            FROM public.catalog_category c WHERE c.active), '[]'),
    'statuses', '[{"value": "PLACED", "label": "Placed"}, {"value": "PENDING", "label": "Pending"},
                  {"value": "CONFIRMED", "label": "Confirmed"}, {"value": "PROCESSING", "label": "Processing"},
                  {"value": "PACKED", "label": "Packed"}, {"value": "DISPATCHED", "label": "Dispatched"},
                  {"value": "SHIPPED", "label": "Shipped"}, {"value": "DELIVERED", "label": "Delivered"},
                  {"value": "CANCELLED", "label": "Cancelled"}, {"value": "RETURNED", "label": "Returned"},
                  {"value": "REFUNDED", "label": "Refunded"}]'::jsonb,
    'placed_by_roles', '[{"value": "PARENT", "label": "Parent"}, {"value": "TEACHER", "label": "Teacher"},
                         {"value": "SCHOOL_ADMIN", "label": "School admin"}]'::jsonb,
    'default_date_from', (today - 29)::text, 'default_date_to', today::text));
END $$;

-- GET /api/panel/schools/
CREATE OR REPLACE FUNCTION store_pay.panel_schools() RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  RETURN store_pay._ret(200, jsonb_build_object('results', coalesce((
    SELECT jsonb_agg(jsonb_build_object('id', s.id, 'name', s.name, 'code', s.code,
                                        'city_name', coalesce((SELECT c.name FROM public.schools_city c WHERE c.id = s.city_id), ''))
                     ORDER BY s.name)
    FROM store_pay._panel_schools(u) s), '[]')));
END $$;

-- ======================================================================================================
-- Lists: panel orders, payments to check, students (+ pending, + one child's orders), teachers.
-- ======================================================================================================

-- ---- Django REST framework paging (rest_framework/pagination.py, urllib.parse) ----

-- urllib.parse.unquote_plus for the ASCII text our own links carry.
CREATE OR REPLACE FUNCTION store_pay._unquote_plus(t text) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  s text := replace(coalesce(t, ''), '+', ' ');
  out bytea := ''::bytea;
  i int := 1;
  n int := length(s);
BEGIN
  WHILE i <= n LOOP
    IF substr(s, i, 1) = '%' AND substr(s, i + 1, 2) ~ '^[0-9A-Fa-f]{2}$' THEN
      out := out || decode(substr(s, i + 1, 2), 'hex');
      i := i + 3;
    ELSE
      out := out || convert_to(substr(s, i, 1), 'UTF8');
      i := i + 1;
    END IF;
  END LOOP;
  RETURN convert_from(out, 'UTF8');
END $$;

-- parse_qs(keep_blank_values=True) of a URL's query, then urlencode(sorted(...), doseq=True) with `key` set
-- (or removed when p_val is NULL): replace_query_param / remove_query_param.
CREATE OR REPLACE FUNCTION store_pay._set_query_param(p_url text, p_key text, p_val text) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  base text := split_part(p_url, '?', 1);
  q text := CASE WHEN strpos(p_url, '?') > 0 THEN substr(p_url, strpos(p_url, '?') + 1) ELSE '' END;
  pairs jsonb := '[]';
  part text;
  k text;
  v text;
  result text;
BEGIN
  FOREACH part IN ARRAY CASE WHEN q = '' THEN ARRAY[]::text[] ELSE string_to_array(q, '&') END LOOP
    CONTINUE WHEN part = '';
    k := store_pay._unquote_plus(split_part(part, '=', 1));
    v := CASE WHEN strpos(part, '=') > 0 THEN store_pay._unquote_plus(substr(part, strpos(part, '=') + 1)) ELSE '' END;
    CONTINUE WHEN k = p_key;
    pairs := pairs || jsonb_build_array(jsonb_build_array(k, v));
  END LOOP;
  IF p_val IS NOT NULL THEN pairs := pairs || jsonb_build_array(jsonb_build_array(p_key, p_val)); END IF;
  -- sorted() by key (stable, so a key's values keep their order)
  SELECT string_agg(store_pay._quote_plus(e ->> 0) || '=' || store_pay._quote_plus(e ->> 1), '&'
                    ORDER BY (e ->> 0) COLLATE "C", n)
    INTO result FROM jsonb_array_elements(pairs) WITH ORDINALITY t(e, n);
  RETURN base || CASE WHEN coalesce(result, '') = '' THEN '' ELSE '?' || result END;
END $$;

-- get_page_size: a whole number above 0, at most p_max; anything else is the default.
CREATE OR REPLACE FUNCTION store_pay._page_size(p text, p_default int, p_max int) RETURNS int LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN coalesce(p, '') ~ '^[0-9]{1,9}$' AND p::int > 0 THEN least(p::int, p_max) ELSE p_default END
$$;

-- str() of an aware datetime from the database (UTC): the cursor position of a created_at ordering.
CREATE OR REPLACE FUNCTION store_pay._py_dt(ts timestamptz) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
         || CASE WHEN extract(microseconds FROM ts)::bigint % 1000000 = 0 THEN ''
                 ELSE '.' || lpad((extract(microseconds FROM ts)::bigint % 1000000)::text, 6, '0') END
         || '+00:00'
$$;

-- CursorPagination.decode_cursor for the cursors we (and Django) write. NULL position + ok = no cursor.
-- ok = false: an odd cursor, Django answers it ("Invalid cursor", or its own reading).
CREATE OR REPLACE FUNCTION store_pay._cursor_decode(c text, OUT ok boolean, OUT c_offset int, OUT c_reverse boolean,
                                                    OUT c_position text, OUT present boolean)
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  qs text;
  m text[];
BEGIN
  ok := true; c_offset := 0; c_reverse := false; c_position := NULL; present := c IS NOT NULL;
  IF c IS NULL THEN RETURN; END IF;
  IF c !~ '^[A-Za-z0-9+/]*={0,2}$' OR length(c) % 4 <> 0 THEN ok := false; RETURN; END IF;
  BEGIN
    qs := convert_from(decode(c, 'base64'), 'SQL_ASCII');
  EXCEPTION WHEN OTHERS THEN ok := false; RETURN;
  END;
  m := regexp_match(qs, '^(?:o=([1-9][0-9]{0,2}|1000))?(?:(?:^|&)r=(1))?(?:(?:^|&)p=([A-Za-z0-9%+._~-]*))?$');
  IF m IS NULL OR (qs <> '' AND left(qs, 1) = '&') THEN ok := false; RETURN; END IF;
  c_offset := coalesce(m[1]::int, 0);
  c_reverse := m[2] IS NOT NULL;
  c_position := CASE WHEN m[3] IS NOT NULL THEN store_pay._unquote_plus(m[3]) END;
END $$;

-- encode_cursor
CREATE OR REPLACE FUNCTION store_pay._cursor_encode(p_base text, p_offset int, p_reverse boolean, p_position text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
  -- base64.b64encode writes one line; Postgres wraps at 76 characters
  SELECT store_pay._set_query_param(p_base, 'cursor', replace(encode(convert_to(
    concat_ws('&', CASE WHEN p_offset <> 0 THEN 'o=' || p_offset END,
                   CASE WHEN p_reverse THEN 'r=1' END,
                   CASE WHEN p_position IS NOT NULL THEN 'p=' || store_pay._quote_plus(p_position) END), 'UTF8'), 'base64'), chr(10), ''))
$$;

-- paginate_queryset + get_next_link + get_previous_link, given the rows the query returned
-- (offset .. offset + size + 1, in query order) and each row's position. Returns the page ids in display
-- order and the two links.
CREATE OR REPLACE FUNCTION store_pay._cursor_page(p_base text, p_size int, cur_present boolean, cur_offset int,
                                                  cur_reverse boolean, cur_position text, ids uuid[], pos text[],
                                                  OUT page uuid[], OUT next_link text, OUT previous_link text)
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  n int := cardinality(ids);
  page_pos text[];
  has_following boolean := n > p_size;
  following text := CASE WHEN n > p_size THEN pos[n] END;
  has_next boolean; has_previous boolean;
  next_position text; previous_position text;
  compare text; position text; off int; uniq boolean; i int;
BEGIN
  page := ids[1:least(n, p_size)];
  page_pos := pos[1:least(n, p_size)];
  IF cur_reverse THEN
    page := ARRAY(SELECT x FROM unnest(page) WITH ORDINALITY t(x, k) ORDER BY k DESC);
    page_pos := ARRAY(SELECT x FROM unnest(page_pos) WITH ORDINALITY t(x, k) ORDER BY k DESC);
    has_next := cur_position IS NOT NULL OR cur_offset > 0;
    has_previous := has_following;
    IF has_next THEN next_position := cur_position; END IF;
    IF has_previous THEN previous_position := following; END IF;
  ELSE
    has_next := has_following;
    has_previous := cur_position IS NOT NULL OR cur_offset > 0;
    IF has_next THEN next_position := following; END IF;
    IF has_previous THEN previous_position := cur_position; END IF;
  END IF;
  n := coalesce(cardinality(page), 0);

  IF has_next THEN
    compare := CASE WHEN n > 0 AND cur_present AND cur_reverse AND cur_offset <> 0 THEN page_pos[n] ELSE next_position END;
    off := 0; uniq := false; position := NULL;
    FOR i IN REVERSE n .. 1 LOOP
      position := page_pos[i];
      IF position IS DISTINCT FROM compare THEN uniq := true; EXIT; END IF;
      compare := position; off := off + 1;
    END LOOP;
    IF n > 0 AND NOT uniq THEN
      IF NOT has_previous THEN off := p_size; position := NULL;
      ELSIF cur_reverse THEN off := 0; position := previous_position;
      ELSE off := cur_offset + p_size; position := previous_position;
      END IF;
    END IF;
    IF n = 0 THEN position := next_position; END IF;
    next_link := store_pay._cursor_encode(p_base, off, false, position);
  END IF;

  IF has_previous THEN
    compare := CASE WHEN n > 0 AND cur_present AND NOT cur_reverse AND cur_offset <> 0 THEN page_pos[1] ELSE previous_position END;
    off := 0; uniq := false; position := NULL;
    FOR i IN 1 .. n LOOP
      position := page_pos[i];
      IF position IS DISTINCT FROM compare THEN uniq := true; EXIT; END IF;
      compare := position; off := off + 1;
    END LOOP;
    IF n > 0 AND NOT uniq THEN
      IF NOT has_next THEN off := p_size; position := NULL;
      ELSIF cur_reverse THEN off := cur_offset + p_size; position := next_position;
      ELSE off := 0; position := next_position;
      END IF;
    END IF;
    IF n = 0 THEN position := previous_position; END IF;
    previous_link := store_pay._cursor_encode(p_base, off, true, position);
  END IF;
END $$;

-- ---- rows ----

-- str(value) as an f-string writes it, for the JSON kinds customisation holds; NULL = not written here.
CREATE OR REPLACE FUNCTION store_pay._py_fstr(v jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE jsonb_typeof(v)
    WHEN 'string' THEN v #>> '{}'
    WHEN 'null' THEN 'None'
    WHEN 'boolean' THEN CASE WHEN v = 'true'::jsonb THEN 'True' ELSE 'False' END
    WHEN 'number' THEN CASE WHEN v::text ~ '^-?[0-9]+$' THEN v::text END
  END
$$;

-- True when every order row of this list can be written here (customisation values Python writes oddly).
CREATE OR REPLACE FUNCTION store_pay._rows_writable(p_ids uuid[]) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT NOT EXISTS (
    SELECT 1 FROM public.orders_orderitem i,
         jsonb_each(CASE WHEN jsonb_typeof(i.customisation_data) = 'object' THEN i.customisation_data ELSE '{}'::jsonb END) e
    WHERE i.order_id = ANY (p_ids) AND store_pay._py_fstr(e.value) IS NULL)
    AND NOT EXISTS (SELECT 1 FROM public.orders_orderitem i
                    WHERE i.order_id = ANY (p_ids) AND jsonb_typeof(i.customisation_data) NOT IN ('object'))
$$;

-- panel/payments.py reconciliation_reasons, sorted
CREATE OR REPLACE FUNCTION store_pay._recon_reasons(o public.orders_order, pv jsonb, p_now timestamptz) RETURNS jsonb
LANGUAGE sql STABLE AS $$
  SELECT coalesce(jsonb_agg(r ORDER BY r COLLATE "C"), '[]'::jsonb) FROM (
    SELECT DISTINCT r.reason AS r FROM public.orders_paymentreview r WHERE r.order_id = o.id AND r.resolved_at IS NULL
    UNION
    SELECT 'HOLD_EXPIRED' WHERE pv ->> 'state' = 'CHECKING'
      AND coalesce(o.hold_expires_at, o.created_at + interval '15 minutes') <= p_now
    UNION
    SELECT 'PROVIDER_UNREACHABLE' WHERE o.payment_check_ok IS FALSE
      AND coalesce(o.payment_check_failed_since, o.payment_checked_at) <= p_now - interval '10 minutes'
    UNION
    SELECT 'EVENT_RETRY' WHERE o.razorpay_order_id <> '' AND EXISTS (
      SELECT 1 FROM public.orders_paymentevent e WHERE e.razorpay_order_id = o.razorpay_order_id AND e.state = 'RETRY')
  ) x
$$;

-- PanelOrderSerializer
CREATE OR REPLACE FUNCTION store_pay._panel_order(p_order uuid, p_now timestamptz) RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
  o public.orders_order;
  st public.schools_student;
  pb public.accounts_user;
  pv jsonb;
  reasons jsonb;
  lines jsonb;
BEGIN
  SELECT * INTO o FROM public.orders_order WHERE id = p_order;
  SELECT * INTO st FROM public.schools_student WHERE id = o.student_id;
  SELECT * INTO pb FROM public.accounts_user WHERE id = o.placed_by_id;
  pv := store_pay.payment_view(o.id, p_now);
  reasons := store_pay._recon_reasons(o, pv, p_now);
  SELECT coalesce(jsonb_agg(x.line ORDER BY x.quantity DESC, x.product COLLATE "C", x.k) FILTER (WHERE x.rn <= 4), '[]'::jsonb)
    INTO lines
  FROM (
    SELECT y.*, row_number() OVER (ORDER BY y.quantity DESC, y.product COLLATE "C", y.k) AS rn FROM (
      SELECT i.ctid AS k, i.quantity, coalesce(p.name, '') AS product,
             jsonb_build_object(
               'product', coalesce(p.name, ''), 'variant', coalesce(v.size, ''), 'quantity', i.quantity,
               'category', CASE WHEN i.category_id IS NOT NULL THEN coalesce(c.name, '') ELSE '' END,
               'has_customisation', EXISTS (SELECT 1 FROM jsonb_object_keys(i.customisation_data) ck
                                            WHERE ck !~ '(_print|_thumb|_status|_error|_width|_height)$'),
               'customisation_summary', coalesce((
                 SELECT string_agg(z.part, ', ' ORDER BY z.n) FROM (
                   SELECT replace(e.key, '_', ' ') || ': ' || store_pay._py_fstr(e.value) AS part, e.n
                   FROM jsonb_each(i.customisation_data) WITH ORDINALITY e(key, value, n)
                   WHERE e.key !~ '(_print|_thumb|_status|_error|_width|_height)$'
                     AND store_pay._py_fstr(e.value) NOT LIKE 'customisations/%'
                   UNION ALL
                   SELECT 'Photo attached', 1000000 WHERE EXISTS (
                     SELECT 1 FROM jsonb_each(i.customisation_data) e2 WHERE store_pay._py_fstr(e2.value) LIKE 'customisations/%')
                 ) z), '')) AS line
      FROM public.orders_orderitem i
      LEFT JOIN public.catalog_productvariant v ON v.id = i.variant_id
      LEFT JOIN public.catalog_product p ON p.id = v.product_id
      LEFT JOIN public.catalog_category c ON c.id = i.category_id
      WHERE i.order_id = o.id) y) x;
  RETURN jsonb_build_object(
    'id', o.id, 'order_number', o.order_number, 'student', o.student_id,
    'student_name', st.name, 'student_gr', st.gr_number, 'student_class', st.class, 'student_section', st.section,
    'items', lines,
    'item_count', (SELECT count(*) FROM public.orders_orderitem i WHERE i.order_id = o.id),
    'units', (SELECT coalesce(sum(i.quantity), 0) FROM public.orders_orderitem i WHERE i.order_id = o.id),
    'amount', store_pay._d2(o.total), 'status', o.status, 'payment_status', o.payment_status,
    'payment_method', o.payment_method, 'payment_view', pv,
    'needs_reconciliation', jsonb_array_length(reasons) > 0, 'reconciliation_reasons', reasons,
    'fulfillment_type', o.fulfillment_type, 'created_at', store_pay._iso_local(o.created_at),
    'placed_by', o.placed_by_id,
    'placed_by_name', CASE WHEN pb.id IS NULL THEN ''
                           ELSE coalesce(nullif(btrim(pb.first_name || ' ' || pb.last_name), ''), pb.username) END,
    'placed_by_role', o.placed_by_role,
    'placed_by_role_label', CASE o.placed_by_role WHEN 'PARENT' THEN 'Parent' WHEN 'TEACHER' THEN 'Teacher'
                              WHEN 'SCHOOL_ADMIN' THEN 'School admin' WHEN 'ADMIN' THEN 'City admin' WHEN 'BOSS' THEN 'Boss'
                              ELSE initcap(replace(o.placed_by_role, '_', ' ')) END);
END $$;

-- schools.serializers.StudentSerializer (read side). A missing parent / grade leaves its fields out, as DRF does.
CREATE OR REPLACE FUNCTION store_pay._student_row(s public.schools_student) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', s.id, 'name', s.name, 'gr_number', s.gr_number, 'grade', s.grade_id, 'class_name', s.class,
    'section', s.section, 'gender', s.gender, 'date_of_birth', s.date_of_birth::text, 'school', s.school_id,
    'school_name', sc.name, 'school_code', sc.code, 'branch', s.branch_id,
    'branch_name', CASE WHEN b.id IS NULL THEN NULL ELSE coalesce(nullif(b.name, ''), bs.name) END,
    'city', s.city_id, 'city_name', ci.name, 'parent', s.parent_id, 'roster_phone', s.roster_phone,
    'photo_url', CASE WHEN coalesce(s.photo, '') = '' THEN NULL
                      ELSE '/api/students/' || s.id || '/photo/?v=' || floor(extract(epoch FROM s.updated_at))::bigint END,
    'photo_consent_at', store_pay._iso_local(s.photo_consent_at), 'blood_group', s.blood_group,
    'father_or_guardian_name', s.father_or_guardian_name, 'address', s.address,
    'approval_status', s.approval_status, 'source', s.source, 'active', s.active,
    'id_card_sent_at', store_pay._iso_local(s.id_card_sent_at),
    'id_card_status', CASE WHEN s.id_card_sent_at IS NULL THEN 'NOT_SENT' ELSE 'SENT' END,
    'created_at', store_pay._iso_local(s.created_at))
    || CASE WHEN pa.id IS NULL THEN '{}'::jsonb ELSE jsonb_build_object(
         'parent_name', btrim(pa.first_name || ' ' || pa.last_name), 'parent_phone', pa.phone) END
    || CASE WHEN g.id IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('grade_name', g.name) END
  FROM (SELECT 1) one
  LEFT JOIN public.schools_school sc ON sc.id = s.school_id
  LEFT JOIN public.schools_schoolbranch b ON b.id = s.branch_id
  LEFT JOIN public.schools_school bs ON bs.id = b.school_id
  LEFT JOIN public.schools_city ci ON ci.id = s.city_id
  LEFT JOIN public.accounts_user pa ON pa.id = s.parent_id
  LEFT JOIN public.schools_grade g ON g.id = s.grade_id
$$;

-- OrderFilters.apply on a school's (or a child's) orders. NULL = no filter.
CREATE OR REPLACE FUNCTION store_pay._order_filter_ok(o public.orders_order, f jsonb) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT (coalesce(f ->> 'student', '') = '' OR o.student_id = (f ->> 'student')::uuid)
     AND (coalesce(f ->> 'class', '') = '' OR o.student_class = f ->> 'class')
     AND (coalesce(f ->> 'section', '') = '' OR EXISTS (
            SELECT 1 FROM public.schools_student st WHERE st.id = o.student_id AND st.section = f ->> 'section'))
     AND (coalesce(f ->> 'placed_by_role', '') = '' OR o.placed_by_role = f ->> 'placed_by_role')
     AND (coalesce(f ->> 'status', '') = '' OR o.status = f ->> 'status')
     AND (coalesce(f ->> 'date_from', '') = '' OR o.created_at >= ((f ->> 'date_from')::date::timestamp AT TIME ZONE 'Asia/Kolkata'))
     AND (coalesce(f ->> 'date_to', '') = '' OR o.created_at < (((f ->> 'date_to')::date + 1)::timestamp AT TIME ZONE 'Asia/Kolkata'))
     AND (coalesce(f ->> 'category', '') = '' OR EXISTS (
            SELECT 1 FROM public.orders_orderitem i WHERE i.order_id = o.id AND i.category_id = (f ->> 'category')::uuid))
$$;

-- One page of orders by (-created_at, -id) with PanelOrderPagination (50). NULL = hand to Django.
CREATE OR REPLACE FUNCTION store_pay._orders_page(p_scope text, p_scope_id uuid, f jsonb, p_base text, p_cursor text,
                                                  p_page_size text) RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
  cur record;
  size int := store_pay._page_size(p_page_size, 50, 50);
  ids uuid[];
  pos text[];
  pg record;
  now_ts timestamptz := clock_timestamp();
BEGIN
  SELECT * INTO cur FROM store_pay._cursor_decode(nullif(p_cursor, ''));
  IF NOT cur.ok THEN RETURN NULL; END IF;
  SELECT array_agg(x.id ORDER BY x.k), array_agg(store_pay._py_dt(x.created_at) ORDER BY x.k) INTO ids, pos FROM (
    SELECT o.id, o.created_at, row_number() OVER (ORDER BY
             CASE WHEN cur.c_reverse THEN o.created_at END ASC, CASE WHEN cur.c_reverse THEN o.id END ASC,
             CASE WHEN NOT cur.c_reverse THEN o.created_at END DESC, CASE WHEN NOT cur.c_reverse THEN o.id END DESC) AS k
    FROM public.orders_order o
    WHERE CASE p_scope WHEN 'school' THEN o.school_id = p_scope_id ELSE o.student_id = p_scope_id END
      AND store_pay._order_filter_ok(o, f)
      AND (cur.c_position IS NULL OR CASE WHEN cur.c_reverse THEN o.created_at > cur.c_position::timestamptz
                                          ELSE o.created_at < cur.c_position::timestamptz END)
    ORDER BY k OFFSET cur.c_offset LIMIT size + 1) x;
  ids := coalesce(ids, ARRAY[]::uuid[]);
  pos := coalesce(pos, ARRAY[]::text[]);
  IF NOT store_pay._rows_writable(ids) THEN RETURN NULL; END IF;
  SELECT * INTO pg FROM store_pay._cursor_page(p_base, size, cur.present, cur.c_offset, cur.c_reverse, cur.c_position, ids, pos);
  RETURN jsonb_build_object('next', pg.next_link, 'previous', pg.previous_link,
    'results', coalesce((SELECT jsonb_agg(store_pay._panel_order(x, now_ts) ORDER BY k)
                         FROM unnest(pg.page) WITH ORDINALITY t(x, k)), '[]'::jsonb));
END $$;

-- GET /api/panel/orders/   f: {class, section, category, date_from, date_to, placed_by_role, status, student}
CREATE OR REPLACE FUNCTION store_pay.panel_orders(p_school text DEFAULT '', p_filters jsonb DEFAULT '{}',
                                                 p_base text DEFAULT '', p_cursor text DEFAULT '',
                                                 p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  body jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  body := store_pay._orders_page('school', (sc.school).id, coalesce(p_filters, '{}'), p_base, p_cursor, p_page_size);
  IF body IS NULL THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, body);
END $$;

-- GET /api/panel/payments/needs-reconciliation/
CREATE OR REPLACE FUNCTION store_pay.panel_payments_to_check(p_school text DEFAULT '') RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  now_ts timestamptz := clock_timestamp();
  ids uuid[];
  events jsonb := '[]';
  picked uuid;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF p_school <> '' THEN
    SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
    IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
    picked := (sc.school).id;
  END IF;
  -- reconciliation_candidates, newest first (Order.Meta.ordering), kept when they have a reason
  SELECT coalesce(array_agg(o.id ORDER BY o.created_at DESC, o.id), ARRAY[]::uuid[]) INTO ids
  FROM public.orders_order o
  WHERE o.school_id IN (SELECT s.id FROM store_pay._panel_schools(u) s
                        WHERE picked IS NULL OR s.id = picked)
    AND (EXISTS (SELECT 1 FROM public.orders_paymentreview r WHERE r.order_id = o.id AND r.resolved_at IS NULL)
         OR (o.razorpay_order_id <> '' AND EXISTS (SELECT 1 FROM public.orders_paymentevent e
                                                   WHERE e.razorpay_order_id = o.razorpay_order_id AND e.state = 'RETRY'))
         OR (o.payment_check_ok IS FALSE AND o.payment_check_failed_since <= now_ts - interval '10 minutes')
         OR (o.payment_method = 'ONLINE' AND o.status <> 'CANCELLED'
             AND (o.hold_expires_at <= now_ts OR (o.hold_expires_at IS NULL AND o.created_at <= now_ts - interval '15 minutes'))
             AND NOT EXISTS (SELECT 1 FROM public.orders_paymentattempt a
                             WHERE a.order_id = o.id AND a.status = 'CAPTURED' AND a.razorpay_payment_id <> ''
                               AND a.razorpay_payment_id = o.razorpay_payment_id AND a.amount_paise = o.total * 100
                               AND a.currency = 'INR')))
    AND jsonb_array_length(store_pay._recon_reasons(o, store_pay.payment_view(o.id, now_ts), now_ts)) > 0;
  IF NOT store_pay._rows_writable(ids) THEN RETURN store_pay._to_django(); END IF;
  IF u.role = 'BOSS' THEN
    SELECT coalesce(jsonb_agg(jsonb_build_object('event_id', e.event_id, 'event_type', e.event_type, 'state', e.state,
                                                 'tries', e.tries) ORDER BY e.received_at DESC), '[]'::jsonb)
      INTO events FROM public.orders_paymentevent e WHERE e.state = 'UNMATCHED';
  END IF;
  RETURN store_pay._ret(200, jsonb_build_object(
    'count', cardinality(ids) + jsonb_array_length(events),
    'results', coalesce((SELECT jsonb_agg(store_pay._panel_order(x, now_ts) ORDER BY k)
                         FROM unnest(ids) WITH ORDINALITY t(x, k)), '[]'::jsonb),
    'unmatched_events', events));
END $$;

-- PanelStudentViewSet.get_queryset filters. f: {search, class, section, approval_status, pending}
CREATE OR REPLACE FUNCTION store_pay._student_filter_ok(s public.schools_student, f jsonb) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT (coalesce(f ->> 'class', '') = '' OR s.class = f ->> 'class')
     AND (coalesce(f ->> 'section', '') = '' OR s.section = f ->> 'section')
     AND (coalesce(f ->> 'search', '') = ''
          OR upper(s.name) LIKE upper(replace(replace(replace(f ->> 'search', '\', '\\'), '%', '\%'), '_', '\_')) || '%'
          OR upper(s.gr_number) LIKE upper(replace(replace(replace(f ->> 'search', '\', '\\'), '%', '\%'), '_', '\_')) || '%')
     AND (coalesce(f ->> 'approval_status', '') = '' OR s.approval_status = f ->> 'approval_status')
     AND (coalesce(f ->> 'pending', '') NOT IN ('1', 'true', 'True') OR s.approval_status = 'PENDING')
$$;

-- GET /api/panel/students/  (PanelStudentPagination: by class, section, name, id; 50 a page)
CREATE OR REPLACE FUNCTION store_pay.panel_students(p_school text DEFAULT '', p_filters jsonb DEFAULT '{}',
                                                   p_base text DEFAULT '', p_cursor text DEFAULT '',
                                                   p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  cur record;
  size int := store_pay._page_size(p_page_size, 50, 50);
  ids uuid[];
  pos text[];
  pg record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  SELECT * INTO cur FROM store_pay._cursor_decode(nullif(p_cursor, ''));
  IF NOT cur.ok THEN RETURN store_pay._to_django(); END IF;
  SELECT array_agg(x.id ORDER BY x.k), array_agg(x.class ORDER BY x.k) INTO ids, pos FROM (
    SELECT s.id, s.class, row_number() OVER (ORDER BY
             CASE WHEN cur.c_reverse THEN s.class END DESC, CASE WHEN cur.c_reverse THEN s.section END DESC,
             CASE WHEN cur.c_reverse THEN s.name END DESC, CASE WHEN cur.c_reverse THEN s.id END DESC,
             CASE WHEN NOT cur.c_reverse THEN s.class END ASC, CASE WHEN NOT cur.c_reverse THEN s.section END ASC,
             CASE WHEN NOT cur.c_reverse THEN s.name END ASC, CASE WHEN NOT cur.c_reverse THEN s.id END ASC) AS k
    FROM public.schools_student s
    WHERE s.school_id = (sc.school).id AND store_pay._student_filter_ok(s, coalesce(p_filters, '{}'))
      AND (cur.c_position IS NULL OR CASE WHEN cur.c_reverse THEN s.class < cur.c_position ELSE s.class > cur.c_position END)
    ORDER BY k OFFSET cur.c_offset LIMIT size + 1) x;
  SELECT * INTO pg FROM store_pay._cursor_page(p_base, size, cur.present, cur.c_offset, cur.c_reverse, cur.c_position,
                                               coalesce(ids, ARRAY[]::uuid[]), coalesce(pos, ARRAY[]::text[]));
  RETURN store_pay._ret(200, jsonb_build_object('next', pg.next_link, 'previous', pg.previous_link,
    'results', coalesce((SELECT jsonb_agg(store_pay._student_row(s) ORDER BY t.k)
                         FROM unnest(pg.page) WITH ORDINALITY t(x, k) JOIN public.schools_student s ON s.id = t.x), '[]'::jsonb)));
END $$;

-- GET /api/panel/students/pending/
CREATE OR REPLACE FUNCTION store_pay.panel_students_pending(p_school text DEFAULT '') RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  RETURN store_pay._ret(200, jsonb_build_object(
    'count', (SELECT count(*) FROM public.schools_student s WHERE s.school_id = (sc.school).id AND s.approval_status = 'PENDING'),
    'results', coalesce((SELECT jsonb_agg(store_pay._student_row(x) ORDER BY x.name, x.id) FROM (
                 SELECT * FROM public.schools_student s WHERE s.school_id = (sc.school).id AND s.approval_status = 'PENDING'
                 ORDER BY s.name, s.id LIMIT 200) x), '[]'::jsonb)));
END $$;

-- GET /api/panel/students/<id>/orders/   p_year '' or digits; dates '' or YYYY-MM-DD
CREATE OR REPLACE FUNCTION store_pay.panel_student_orders(p_student text, p_school text DEFAULT '',
                                                         p_filters jsonb DEFAULT '{}', p_year text DEFAULT '',
                                                         p_from text DEFAULT '', p_to text DEFAULT '',
                                                         p_category text DEFAULT '', p_base text DEFAULT '',
                                                         p_cursor text DEFAULT '', p_page_size text DEFAULT '')
RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  s public.schools_student;
  d_from date; d_to date; yr int; today date := store_pay._today(); t date;
  f jsonb;
  page jsonb;
  n_orders bigint; n_units bigint; gross numeric;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  -- get_object: the roster's filters still apply; not found or another city/school goes to Django
  SELECT * INTO s FROM public.schools_student x
  WHERE x.id = p_student::uuid AND x.school_id = (sc.school).id AND store_pay._student_filter_ok(x, coalesce(p_filters, '{}'));
  IF s.id IS NULL THEN RETURN store_pay._to_django(); END IF;
  IF (u.role = 'ADMIN' AND u.city_id IS NOT NULL AND s.city_id IS DISTINCT FROM u.city_id)
     OR (u.role = 'SCHOOL_ADMIN' AND s.school_id IS DISTINCT FROM u.school_id) THEN
    RETURN store_pay._to_django();
  END IF;

  IF p_from <> '' OR p_to <> '' THEN
    d_from := nullif(p_from, '')::date; d_to := nullif(p_to, '')::date;
    IF d_from IS NULL OR d_to IS NULL THEN d_to := today; d_from := today - 29; END IF;
    IF d_to < d_from THEN t := d_from; d_from := d_to; d_to := t; END IF;
    IF d_to - d_from > 366 THEN RETURN store_pay._to_django(); END IF;  -- Django lets that ValueError out
  ELSE
    yr := CASE WHEN p_year ~ '^[0-9]{1,4}$' AND p_year::int BETWEEN 1 AND 9998 THEN p_year::int
               WHEN extract(month FROM today) >= 4 THEN extract(year FROM today)::int
               ELSE extract(year FROM today)::int - 1 END;
    d_from := make_date(yr, 4, 1); d_to := make_date(yr + 1, 3, 31);
  END IF;
  f := jsonb_build_object('date_from', d_from::text, 'date_to', d_to::text, 'category', p_category);

  SELECT count(DISTINCT o.id), coalesce(sum(i.quantity), 0), coalesce(sum(i.quantity * i.unit_price_snapshot), 0)
    INTO n_orders, n_units, gross
  FROM public.orders_order o LEFT JOIN public.orders_orderitem i ON i.order_id = o.id
  WHERE o.student_id = s.id AND store_pay._order_filter_ok(o, f);

  page := store_pay._orders_page('student', s.id, f, p_base, p_cursor, p_page_size);
  IF page IS NULL THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, jsonb_build_object(
    'student', jsonb_build_object('id', s.id, 'name', s.name, 'gr_number', s.gr_number, 'class_name', s.class,
                                  'section', s.section),
    'date_from', d_from::text, 'date_to', d_to::text,
    'totals', jsonb_build_object('orders', n_orders, 'units', n_units, 'gross_sales', store_pay._d2(gross)),
    'item_preview_limit', 4) || page);
END $$;

-- GET /api/panel/teachers/  (BoundedPageNumberPagination: 25 a page, ?page_size= up to 50)
CREATE OR REPLACE FUNCTION store_pay.panel_teachers(p_school text DEFAULT '', p_base text DEFAULT '',
                                                   p_page text DEFAULT '', p_page_size text DEFAULT '')
RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._panel_gate(u);
  sc record;
  size int := store_pay._page_size(p_page_size, 25, 50);
  total bigint;
  pages int;
  pg int;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  SELECT count(*) INTO total FROM public.accounts_user x WHERE x.school_id = (sc.school).id AND x.role = 'TEACHER';
  pages := greatest(1, ceil(total::numeric / size)::int);
  pg := CASE WHEN coalesce(p_page, '') = '' THEN 1 ELSE p_page::int END;
  IF pg > pages THEN RETURN store_pay._ret(404, '{"detail": "Invalid page."}'); END IF;
  RETURN store_pay._ret(200, jsonb_build_object(
    'count', total,
    'next', CASE WHEN pg < pages THEN store_pay._set_query_param(p_base, 'page', (pg + 1)::text) END,
    'previous', CASE WHEN pg = 2 THEN store_pay._set_query_param(p_base, 'page', NULL)
                     WHEN pg > 2 THEN store_pay._set_query_param(p_base, 'page', (pg - 1)::text) END,
    'results', coalesce((SELECT jsonb_agg(jsonb_build_object(
                 'id', x.id, 'username', x.username, 'email', x.email, 'first_name', x.first_name,
                 'last_name', x.last_name, 'phone', x.phone, 'role', x.role, 'school', x.school_id,
                 'school_name', (sc.school).name, 'is_active', x.is_active,
                 'must_change_password', x.must_change_password, 'created_at', store_pay._iso_local(x.created_at))
               ORDER BY x.first_name, x.last_name, x.username) FROM (
                 SELECT * FROM public.accounts_user y WHERE y.school_id = (sc.school).id AND y.role = 'TEACHER'
                 ORDER BY y.first_name, y.last_name, y.username OFFSET (pg - 1) * size LIMIT size) x), '[]'::jsonb)));
END $$;

-- ======================================================================================================
-- City daily sales and the teacher's summary (rollup reads).
-- ======================================================================================================

-- One point a day over [d_from, d_to] from DailySchoolTotal rows of a city or a school (fill_series, "day").
CREATE OR REPLACE FUNCTION store_pay._day_trend(p_city uuid, p_school uuid, d_from date, d_to date, with_units boolean,
                                                money_key text) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT coalesce(jsonb_agg(jsonb_build_object('date', g.d::date::text, 'orders', coalesce(s.orders, 0),
                                               money_key, store_pay._dec(coalesce(s.revenue, 0.00)))
                            || CASE WHEN with_units THEN jsonb_build_object('units', coalesce(s.units, 0)) ELSE '{}'::jsonb END
                            ORDER BY g.d), '[]'::jsonb)
  FROM generate_series(d_from, d_to, interval '1 day') g(d)
  LEFT JOIN (SELECT t.date, sum(t.orders) AS orders, sum(t.units) AS units, sum(t.revenue) AS revenue
             FROM public.analytics_dailyschooltotal t
             WHERE t.date BETWEEN d_from AND d_to
               AND (p_city IS NULL OR t.city_id = p_city) AND (p_school IS NULL OR t.school_id = p_school)
             GROUP BY t.date) s ON s.date = g.d::date
$$;

-- GET /api/panel/city-daily-sales/   p_city '' or a UUID; p_date '' or YYYY-MM-DD
CREATE OR REPLACE FUNCTION store_pay.panel_city_daily_sales(p_city text DEFAULT '', p_date text DEFAULT '') RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  v_city uuid;
  c public.schools_city;
  d date;
  t_orders bigint; t_units bigint; t_rev numeric;
BEGIN
  IF u IS NULL THEN RETURN store_pay._to_django(); END IF;
  IF u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._ret(403, '{"detail": "You do not have permission to perform this action."}');
  END IF;
  IF u.role NOT IN ('BOSS', 'ADMIN') THEN
    RETURN store_pay._ret(403, '{"detail": "Only Boss or Admin can access city daily sales."}');
  END IF;
  IF u.role = 'ADMIN' THEN
    IF u.city_id IS NULL THEN RETURN store_pay._ret(403, '{"detail": "Admin has no assigned city."}'); END IF;
    v_city := u.city_id;
  ELSIF p_city <> '' THEN
    v_city := p_city::uuid;
  ELSE
    SELECT x.id INTO v_city FROM public.schools_city x WHERE x.active ORDER BY x.name LIMIT 1;
  END IF;
  IF v_city IS NULL THEN RETURN store_pay._ret(400, '{"detail": "City is required."}'); END IF;
  d := coalesce(nullif(p_date, '')::date, store_pay._today());
  SELECT * INTO c FROM public.schools_city x WHERE x.id = v_city;
  IF c.id IS NULL THEN RETURN store_pay._ret(404, '{"detail": "City not found."}'); END IF;

  SELECT coalesce(sum(orders), 0), coalesce(sum(units), 0), coalesce(sum(revenue), 0.00) INTO t_orders, t_units, t_rev
  FROM public.analytics_dailyschooltotal WHERE date = d AND analytics_dailyschooltotal.city_id = c.id;

  RETURN store_pay._ret(200, jsonb_build_object(
    'date', d::text,
    'trend', store_pay._day_trend(c.id, NULL, d - 29, d, true, 'revenue'),
    'city', jsonb_build_object('id', c.id::text, 'name', c.name, 'code', c.code),
    'totals', jsonb_build_object('orders', t_orders, 'units', t_units, 'revenue', store_pay._dec(t_rev)),
    'categories', coalesce((SELECT jsonb_agg(jsonb_build_object(
                     'category_id', coalesce(x.category_id::text, 'None'), 'category_name', x.name,
                     'orders', coalesce(x.orders, 0), 'units', coalesce(x.units, 0),
                     'revenue', store_pay._dec(coalesce(x.revenue, 0.00))) ORDER BY x.revenue DESC NULLS LAST)
                   FROM (SELECT s.category_id, k.name, sum(s.orders) AS orders, sum(s.units) AS units, sum(s.revenue) AS revenue
                         FROM public.analytics_dailysalessummary s LEFT JOIN public.catalog_category k ON k.id = s.category_id
                         WHERE s.date = d AND s.city_id = c.id GROUP BY s.category_id, k.name) x), '[]'::jsonb),
    'schools', coalesce((SELECT jsonb_agg(jsonb_build_object(
                  'school_id', t.school_id::text, 'school_name', sc.name, 'school_code', sc.code,
                  'orders', t.orders, 'units', t.units, 'revenue', store_pay._dec(t.revenue)) ORDER BY t.revenue DESC)
                FROM public.analytics_dailyschooltotal t JOIN public.schools_school sc ON sc.id = t.school_id
                WHERE t.date = d AND t.city_id = c.id), '[]'::jsonb)));
END $$;

-- GET /api/panel/teacher-summary/
CREATE OR REPLACE FUNCTION store_pay.panel_teacher_summary(p_school text DEFAULT '') RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  sc record;
  today date := store_pay._today();
  m_orders bigint; m_units bigint; m_gross numeric;
  t_orders bigint; t_gross numeric;
BEGIN
  IF u IS NULL THEN RETURN store_pay._to_django(); END IF;
  IF u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER') THEN
    RETURN store_pay._ret(403, '{"detail": "You do not have permission to perform this action."}');
  END IF;
  SELECT * INTO sc FROM store_pay._panel_school(u, p_school);
  IF sc.bad IS NOT NULL THEN RETURN sc.bad; END IF;
  SELECT coalesce(sum(orders), 0), coalesce(sum(units), 0), coalesce(sum(revenue), 0.00) INTO m_orders, m_units, m_gross
  FROM public.analytics_dailyschooltotal WHERE school_id = (sc.school).id AND date BETWEEN date_trunc('month', today)::date AND today;
  SELECT coalesce(sum(orders), 0), coalesce(sum(revenue), 0.00) INTO t_orders, t_gross
  FROM public.analytics_dailyschooltotal WHERE school_id = (sc.school).id AND date = today;
  RETURN store_pay._ret(200, jsonb_build_object(
    'school', jsonb_build_object('id', (sc.school).id::text, 'name', (sc.school).name, 'code', (sc.school).code),
    'students', (SELECT jsonb_build_object('total', count(*), 'pending', count(*) FILTER (WHERE s.approval_status = 'PENDING'))
                 FROM public.schools_student s WHERE s.school_id = (sc.school).id),
    'month', jsonb_build_object('date_from', date_trunc('month', today)::date::text, 'date_to', today::text,
                                'orders', m_orders, 'units', m_units, 'gross_sales', store_pay._dec(m_gross)),
    'today', jsonb_build_object('orders', t_orders, 'gross_sales', store_pay._dec(t_gross)),
    'trend', store_pay._day_trend(NULL, (sc.school).id, today - 29, today, false, 'gross_sales')));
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
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_dashboard(school text DEFAULT '', date_from text DEFAULT '',
             date_to text DEFAULT '') RETURNS json LANGUAGE sql STABLE SECURITY DEFINER
             SET search_path = store_pay, public, pg_temp AS 'SELECT store_pay.panel_dashboard(school, date_from, date_to)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_commission(school text DEFAULT '', date_from text DEFAULT '',
             date_to text DEFAULT '') RETURNS json LANGUAGE sql STABLE SECURITY DEFINER
             SET search_path = store_pay, public, pg_temp AS 'SELECT store_pay.panel_commission(school, date_from, date_to)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_filters(school text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_filters(school)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_schools() RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_schools()'$f$;
  -- the lists take a JSON body (POST): filters, the URL their links are built from, the cursor or page
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_orders(school text DEFAULT '', filters jsonb DEFAULT '{}',
             base text DEFAULT '', cursor text DEFAULT '', page_size text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_orders(school, filters, base, cursor, page_size)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_payments_to_check(school text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_payments_to_check(school)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_students(school text DEFAULT '', filters jsonb DEFAULT '{}',
             base text DEFAULT '', cursor text DEFAULT '', page_size text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_students(school, filters, base, cursor, page_size)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_students_pending(school text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_students_pending(school)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_student_orders(student text, school text DEFAULT '',
             filters jsonb DEFAULT '{}', year text DEFAULT '', date_from text DEFAULT '', date_to text DEFAULT '',
             category text DEFAULT '', base text DEFAULT '', cursor text DEFAULT '', page_size text DEFAULT '')
             RETURNS json LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_student_orders(student, school, filters, year, date_from, date_to, category,
                                                       base, cursor, page_size)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_teachers(school text DEFAULT '', base text DEFAULT '',
             page text DEFAULT '', page_size text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_teachers(school, base, page, page_size)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_city_daily_sales(city text DEFAULT '', date text DEFAULT '')
             RETURNS json LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_city_daily_sales(city, date)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.panel_teacher_summary(school text DEFAULT '') RETURNS json
             LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.panel_teacher_summary(school)'$f$;
  FOREACH fn IN ARRAY ARRAY['panel_city_daily_sales(text, text)', 'panel_teacher_summary(text)',
                            'panel_dashboard(text, text, text)', 'panel_commission(text, text, text)',
                            'panel_filters(text)', 'panel_schools()',
                            'panel_orders(text, jsonb, text, text, text)', 'panel_payments_to_check(text)',
                            'panel_students(text, jsonb, text, text, text)', 'panel_students_pending(text)',
                            'panel_student_orders(text, text, jsonb, text, text, text, text, text, text, text)',
                            'panel_teachers(text, text, text, text)'] LOOP
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
