-- School Store boss dashboard on Supabase (phase 4a).
--
-- Read-only copies of panel/boss_views.py, on the same summary tables:
--   store_pay.boss_kpis            = BossKpisView              GET /api/panel/boss/kpis/
--   store_pay.boss_revenue_profit  = BossRevenueProfitTimeView GET /api/panel/boss/charts/revenue-profit/
--   store_pay.boss_categories      = BossCategorySalesView     GET /api/panel/boss/charts/categories/
--   store_pay.boss_cities          = BossCitySalesView         GET /api/panel/boss/charts/cities/
--   store_pay.boss_top_schools     = BossTopSchoolsView        GET /api/panel/boss/charts/top-schools/
--   store_pay.boss_top_products    = BossTopProductsView       GET /api/panel/boss/charts/top-products/
--   store_pay.boss_stock_categories= BossStockCategoryView     GET /api/panel/boss/charts/stock-categories/
--   store_pay.boss_filters         = BossFilterOptionsView     GET /api/panel/boss/filters/
-- Each returns {"status", "body"} like the checkout functions (status 0 = let Django answer).
-- Needs store_checkout.sql (caller, formatting helpers).
--
-- Apply:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_boss.sql

BEGIN;
SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

-- Python's str(Decimal) for these sums: plain digits, the value's own scale (no exponent).
CREATE OR REPLACE FUNCTION store_pay._dec(v numeric) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT v::text
$$;

-- Decimal.quantize with the default ROUND_HALF_EVEN, keeping Python's "-0.0".
CREATE OR REPLACE FUNCTION store_pay._q_half_even(v numeric, places int) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  f numeric := power(10::numeric, places);
  x numeric := v * f;
  fl numeric := floor(x);
  r numeric;
  out_text text;
BEGIN
  IF x - fl > 0.5 THEN r := fl + 1;
  ELSIF x - fl < 0.5 THEN r := fl;
  ELSE r := CASE WHEN mod(fl, 2) = 0 THEN fl ELSE fl + 1 END;
  END IF;
  out_text := round(r / f, places)::text;
  IF r = 0 AND v < 0 THEN out_text := '-' || out_text; END IF;
  RETURN out_text;
END $$;

-- _parse_boss_filters. The Worker only sends YYYY-MM-DD dates and UUIDs; '' means "no filter".
CREATE OR REPLACE FUNCTION store_pay._boss_gate(u store_pay.caller, message text) RETURNS json LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN u IS NULL THEN store_pay._to_django()
    WHEN u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT')
      THEN store_pay._ret(403, jsonb_build_object('detail', 'You do not have permission to perform this action.'))
    WHEN u.role <> 'BOSS' THEN store_pay._ret(403, jsonb_build_object('detail', message))
  END
$$;

CREATE OR REPLACE FUNCTION store_pay._today() RETURNS date LANGUAGE sql STABLE AS $$
  SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date
$$;

-- Rows of the summary table the views read: DailySalesSummary when a category is chosen, else DailySchoolTotal.
CREATE OR REPLACE FUNCTION store_pay._boss_rows(d_from date, d_to date, city uuid, school uuid, category uuid)
RETURNS TABLE (date date, city_id uuid, school_id uuid, orders bigint, units bigint, revenue numeric, cost numeric)
LANGUAGE sql STABLE AS $$
  SELECT s.date, s.city_id, s.school_id, s.orders::bigint, s.units::bigint, s.revenue, s.cost
  FROM public.analytics_dailysalessummary s
  WHERE category IS NOT NULL AND s.category_id = category AND s.date BETWEEN d_from AND d_to
    AND (city IS NULL OR s.city_id = city) AND (school IS NULL OR s.school_id = school)
  UNION ALL
  SELECT t.date, t.city_id, t.school_id, t.orders::bigint, t.units::bigint, t.revenue, t.cost
  FROM public.analytics_dailyschooltotal t
  WHERE category IS NULL AND t.date BETWEEN d_from AND d_to
    AND (city IS NULL OR t.city_id = city) AND (school IS NULL OR t.school_id = school)
$$;

CREATE OR REPLACE FUNCTION store_pay._dates(p_from text, p_to text, OUT d_from date, OUT d_to date, OUT bad json)
LANGUAGE plpgsql STABLE AS $$
BEGIN
  d_from := coalesce(nullif(p_from, '')::date, store_pay._today() - 30);
  d_to := coalesce(nullif(p_to, '')::date, store_pay._today());
  IF d_from > d_to THEN
    bad := store_pay._ret(400, jsonb_build_object('date', jsonb_build_array('date_from cannot be after date_to.')));
  END IF;
END $$;

CREATE OR REPLACE FUNCTION store_pay._stock_value(city uuid, category uuid) RETURNS numeric LANGUAGE sql STABLE AS $$
  SELECT coalesce(sum(b.stock_quantity * p.cost_price), 0.00)
  FROM public.inventory_stockbalance b
  JOIN public.catalog_productvariant v ON v.id = b.variant_id
  JOIN public.catalog_product p ON p.id = v.product_id
  WHERE (city IS NULL OR b.city_id = city) AND (category IS NULL OR p.category_id = category)
$$;

CREATE OR REPLACE FUNCTION store_pay.boss_kpis(p_from text DEFAULT '', p_to text DEFAULT '', city uuid DEFAULT NULL,
                                              school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access to the executive business panel.');
  d record; span int; prev_to date; prev_from date;
  n_orders bigint; n_units bigint; n_rev numeric; n_cost numeric;
  p_orders bigint; p_units bigint; p_rev numeric; p_cost numeric;
  profit numeric;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO d FROM store_pay._dates(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT coalesce(sum(orders), 0), coalesce(sum(units), 0), coalesce(sum(revenue), 0.00), coalesce(sum(cost), 0.00)
    INTO n_orders, n_units, n_rev, n_cost FROM store_pay._boss_rows(d.d_from, d.d_to, city, school, category);
  span := d.d_to - d.d_from;
  prev_to := d.d_from - 1;
  prev_from := prev_to - span;
  SELECT coalesce(sum(orders), 0), coalesce(sum(units), 0), coalesce(sum(revenue), 0.00), coalesce(sum(cost), 0.00)
    INTO p_orders, p_units, p_rev, p_cost FROM store_pay._boss_rows(prev_from, prev_to, city, school, category);
  profit := n_rev - n_cost;
  RETURN store_pay._ret(200, jsonb_build_object(
    'date_from', d.d_from::text, 'date_to', d.d_to::text,
    'revenue', store_pay._dec(n_rev), 'cost', store_pay._dec(n_cost), 'gross_profit', store_pay._dec(profit),
    'gross_margin_pct', CASE WHEN n_rev > 0 THEN store_pay._q_half_even(profit / n_rev * 100, 1) ELSE '0.0' END,
    'orders', n_orders, 'units_sold', n_units,
    'average_order_value', CASE WHEN n_orders > 0 THEN store_pay._q_half_even(n_rev / n_orders, 2) ELSE '0.00' END,
    'current_stock_value', store_pay._dec(store_pay._stock_value(city, category)),
    'previous', jsonb_build_object('date_from', prev_from::text, 'date_to', prev_to::text,
      'revenue', store_pay._dec(p_rev), 'gross_profit', store_pay._dec(p_rev - p_cost),
      'orders', p_orders, 'units', p_units)));
END $$;

-- analytics/series.py fill_series
CREATE OR REPLACE FUNCTION store_pay.boss_revenue_profit(p_from text DEFAULT '', p_to text DEFAULT '', city uuid DEFAULT NULL,
                                                        school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access to the executive business panel.');
  d record; days int; bucket text; result jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO d FROM store_pay._dates(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  days := d.d_to - d.d_from + 1;
  bucket := CASE WHEN days <= 92 THEN 'day' WHEN days <= 400 THEN 'week' ELSE 'month' END;
  WITH rows AS (
    SELECT CASE bucket WHEN 'week' THEN date_trunc('week', r.date)::date
                       WHEN 'month' THEN date_trunc('month', r.date)::date ELSE r.date END AS b,
           r.revenue, r.cost, r.orders, r.units
    FROM store_pay._boss_rows(d.d_from, d.d_to, city, school, category) r
  ), sums AS (
    SELECT b, sum(revenue) AS revenue, sum(cost) AS cost, sum(orders) AS orders, sum(units) AS units FROM rows GROUP BY b
  ), buckets AS (
    SELECT g::date AS b FROM generate_series(
      CASE bucket WHEN 'week' THEN date_trunc('week', d.d_from)::date
                  WHEN 'month' THEN date_trunc('month', d.d_from)::date ELSE d.d_from END,
      d.d_to,
      CASE bucket WHEN 'week' THEN interval '7 days' WHEN 'month' THEN interval '1 month' ELSE interval '1 day' END) g
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'date', greatest(k.b, d.d_from)::text, 'bucket', bucket,
           'revenue', store_pay._dec(coalesce(s.revenue, 0.00)), 'cost', store_pay._dec(coalesce(s.cost, 0.00)),
           'profit', store_pay._dec(coalesce(s.revenue, 0.00) - coalesce(s.cost, 0.00)),
           'orders', coalesce(s.orders, 0), 'units', coalesce(s.units, 0)) ORDER BY k.b), '[]'::jsonb)
  INTO result
  FROM buckets k LEFT JOIN sums s ON s.b = k.b;
  RETURN store_pay._ret(200, result);
END $$;

CREATE OR REPLACE FUNCTION store_pay.boss_categories(p_from text DEFAULT '', p_to text DEFAULT '', city uuid DEFAULT NULL,
                                                    school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access to the executive business panel.');
  d record; result jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO d FROM store_pay._dates(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'category_id', coalesce(x.category_id::text, 'None'), 'name', x.name,
           'revenue', store_pay._dec(coalesce(x.revenue, 0.00)), 'cost', store_pay._dec(coalesce(x.cost, 0.00)),
           'profit', store_pay._dec(coalesce(x.revenue, 0.00) - coalesce(x.cost, 0.00)),
           'units', coalesce(x.units, 0), 'orders', coalesce(x.orders, 0)) ORDER BY x.revenue DESC NULLS FIRST), '[]'::jsonb)
  INTO result FROM (
    SELECT s.category_id, c.name, sum(s.revenue) AS revenue, sum(s.cost) AS cost, sum(s.units) AS units, sum(s.orders) AS orders
    FROM public.analytics_dailysalessummary s LEFT JOIN public.catalog_category c ON c.id = s.category_id
    WHERE s.date BETWEEN d.d_from AND d.d_to AND (city IS NULL OR s.city_id = city)
      AND (school IS NULL OR s.school_id = school) AND (category IS NULL OR s.category_id = category)
    GROUP BY s.category_id, c.name) x;
  RETURN store_pay._ret(200, result);
END $$;

CREATE OR REPLACE FUNCTION store_pay.boss_cities(p_from text DEFAULT '', p_to text DEFAULT '', city uuid DEFAULT NULL,
                                                school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access to the executive business panel.');
  d record; result jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO d FROM store_pay._dates(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'city_id', coalesce(x.city_id::text, 'None'), 'name', x.name, 'code', x.code,
           'revenue', store_pay._dec(coalesce(x.revenue, 0.00)), 'cost', store_pay._dec(coalesce(x.cost, 0.00)),
           'profit', store_pay._dec(coalesce(x.revenue, 0.00) - coalesce(x.cost, 0.00)),
           'units', coalesce(x.units, 0), 'orders', coalesce(x.orders, 0)) ORDER BY x.revenue DESC NULLS FIRST), '[]'::jsonb)
  INTO result FROM (
    SELECT r.city_id, c.name, c.code, sum(r.revenue) AS revenue, sum(r.cost) AS cost, sum(r.units) AS units, sum(r.orders) AS orders
    FROM store_pay._boss_rows(d.d_from, d.d_to, city, school, category) r LEFT JOIN public.schools_city c ON c.id = r.city_id
    GROUP BY r.city_id, c.name, c.code) x;
  RETURN store_pay._ret(200, result);
END $$;

CREATE OR REPLACE FUNCTION store_pay.boss_top_schools(p_from text DEFAULT '', p_to text DEFAULT '', city uuid DEFAULT NULL,
                                                     school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access to the executive business panel.');
  d record; result jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO d FROM store_pay._dates(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'school_id', coalesce(x.school_id::text, 'None'), 'name', x.name, 'code', x.code,
           'revenue', store_pay._dec(coalesce(x.revenue, 0.00)), 'cost', store_pay._dec(coalesce(x.cost, 0.00)),
           'profit', store_pay._dec(coalesce(x.revenue, 0.00) - coalesce(x.cost, 0.00)),
           'units', coalesce(x.units, 0), 'orders', coalesce(x.orders, 0)) ORDER BY x.revenue DESC NULLS FIRST), '[]'::jsonb)
  INTO result FROM (
    SELECT r.school_id, s.name, s.code, sum(r.revenue) AS revenue, sum(r.cost) AS cost, sum(r.units) AS units, sum(r.orders) AS orders
    FROM store_pay._boss_rows(d.d_from, d.d_to, city, school, category) r LEFT JOIN public.schools_school s ON s.id = r.school_id
    GROUP BY r.school_id, s.name, s.code ORDER BY sum(r.revenue) DESC NULLS FIRST LIMIT 15) x;
  RETURN store_pay._ret(200, result);
END $$;

CREATE OR REPLACE FUNCTION store_pay.boss_top_products(p_from text DEFAULT '', p_to text DEFAULT '', city uuid DEFAULT NULL,
                                                      school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access to the executive business panel.');
  d record; result jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO d FROM store_pay._dates(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'product_id', coalesce(x.product_id::text, 'None'), 'name', x.name, 'category', x.category,
           'units', coalesce(x.units, 0), 'revenue', store_pay._dec(coalesce(x.revenue, 0.00)),
           'profit', store_pay._dec(coalesce(x.revenue, 0.00) - coalesce(x.cost, 0.00))) ORDER BY x.units DESC NULLS FIRST), '[]'::jsonb)
  INTO result FROM (
    SELECT t.product_id, p.name, c.name AS category, sum(t.units) AS units, sum(t.revenue) AS revenue, sum(t.cost) AS cost
    FROM public.analytics_dailyproducttotal t
    LEFT JOIN public.catalog_product p ON p.id = t.product_id
    LEFT JOIN public.catalog_category c ON c.id = t.category_id
    WHERE t.date BETWEEN d.d_from AND d.d_to AND (city IS NULL OR t.city_id = city)
      AND (school IS NULL OR t.school_id = school) AND (category IS NULL OR t.category_id = category)
    GROUP BY t.product_id, p.name, c.name ORDER BY sum(t.units) DESC NULLS FIRST LIMIT 15) x;
  RETURN store_pay._ret(200, result);
END $$;

CREATE OR REPLACE FUNCTION store_pay.boss_stock_categories(p_from text DEFAULT '', p_to text DEFAULT '', city uuid DEFAULT NULL,
                                                          school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access to the executive business panel.');
  d record; result jsonb;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO d FROM store_pay._dates(p_from, p_to);
  IF d.bad IS NOT NULL THEN RETURN d.bad; END IF;
  SELECT coalesce(jsonb_agg(jsonb_build_object(
           'category_id', coalesce(x.category_id::text, 'None'), 'name', coalesce(nullif(x.name, ''), 'Uncategorized'),
           'units', coalesce(x.units, 0), 'stock_value', store_pay._dec(coalesce(x.value, 0.00))) ORDER BY x.units DESC NULLS FIRST), '[]'::jsonb)
  INTO result FROM (
    SELECT p.category_id, c.name, sum(b.stock_quantity) AS units, sum(b.stock_quantity * p.cost_price) AS value
    FROM public.inventory_stockbalance b
    JOIN public.catalog_productvariant v ON v.id = b.variant_id
    JOIN public.catalog_product p ON p.id = v.product_id
    LEFT JOIN public.catalog_category c ON c.id = p.category_id
    WHERE (city IS NULL OR b.city_id = city) AND (category IS NULL OR p.category_id = category)
    GROUP BY p.category_id, c.name) x;
  RETURN store_pay._ret(200, result);
END $$;

CREATE OR REPLACE FUNCTION store_pay.boss_filters() RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  gate json := store_pay._boss_gate(store_pay._caller(), 'Only the Boss has access.');
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  RETURN store_pay._ret(200, jsonb_build_object(
    'cities', coalesce((SELECT jsonb_agg(jsonb_build_object('id', id, 'name', name, 'code', code) ORDER BY name)
                        FROM public.schools_city WHERE active), '[]'::jsonb),
    'schools', coalesce((SELECT jsonb_agg(jsonb_build_object('id', id, 'name', name, 'code', code, 'city_id', city_id) ORDER BY name)
                         FROM public.schools_school WHERE active), '[]'::jsonb),
    'categories', coalesce((SELECT jsonb_agg(jsonb_build_object('id', id, 'name', name, 'slug', slug) ORDER BY name)
                            FROM public.catalog_category WHERE active), '[]'::jsonb),
    'default_from', (store_pay._today() - 30)::text,
    'default_to', store_pay._today()::text));
END $$;

RESET ROLE;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA store_pay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_pay.razorpay_webhook(text, text, text) TO store_web;

-- Expose to signed-in users through the catalogue API.
DO $do$
DECLARE
  owner text := current_setting('store_pay.app_role');
  fn text;
BEGIN
  IF to_regnamespace('store_api') IS NULL THEN RETURN; END IF;
  FOREACH fn IN ARRAY ARRAY['boss_kpis', 'boss_revenue_profit', 'boss_categories', 'boss_cities', 'boss_top_schools',
                            'boss_top_products', 'boss_stock_categories'] LOOP
    EXECUTE format($f$CREATE OR REPLACE FUNCTION store_api.%1$s(date_from text DEFAULT '', date_to text DEFAULT '',
               city uuid DEFAULT NULL, school uuid DEFAULT NULL, category uuid DEFAULT NULL) RETURNS json
               LANGUAGE sql STABLE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
               AS 'SELECT store_pay.%1$s(date_from, date_to, city, school, category)'$f$, fn);
    EXECUTE format('ALTER FUNCTION store_api.%s(text, text, uuid, uuid, uuid) OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s(text, text, uuid, uuid, uuid) FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s(text, text, uuid, uuid, uuid) TO authenticated', fn);
  END LOOP;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.boss_filters() RETURNS json LANGUAGE sql STABLE SECURITY DEFINER
             SET search_path = store_pay, public, pg_temp AS 'SELECT store_pay.boss_filters()'$f$;
  EXECUTE format('ALTER FUNCTION store_api.boss_filters() OWNER TO %I', owner);
  REVOKE ALL ON FUNCTION store_api.boss_filters() FROM PUBLIC;
  GRANT EXECUTE ON FUNCTION store_api.boss_filters() TO authenticated;
END $do$;

COMMIT;
