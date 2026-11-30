-- Read-only views for looking at the store data in Supabase Studio with names instead of ids.
-- Studio: Table Editor, choose schema "reports" at the top left.
--
-- They change nothing and are not used by the app. The schema is not in the Supabase REST API
-- (PGRST_DB_SCHEMAS) and anon/authenticated get no rights on it, so only Studio (role postgres)
-- and the database owner can read it.
--
-- Apply (safe to run again):
--   docker exec -i supabase-db psql -X -v ON_ERROR_STOP=1 -U supabase_admin -d postgres < supabase/reports.sql

BEGIN;

CREATE SCHEMA IF NOT EXISTS reports;
COMMENT ON SCHEMA reports IS 'Read-only views with names instead of ids, for looking at the data in Studio.';

-- Every stock change, newest first.
CREATE OR REPLACE VIEW reports.stock_movements AS
SELECT
  to_char(m.created_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI') AS changed_at_ist,
  p.name                       AS product,
  v.size                       AS size,
  v.sku                        AS sku,
  m.quantity_change            AS quantity_change,
  m.reason                     AS reason,
  c.name                       AS city,
  s.name                       AS school,
  coalesce(nullif(trim(u.first_name || ' ' || u.last_name), ''), u.username) AS changed_by,
  u.role                       AS changed_by_role,
  o.order_number               AS order_number,
  m.created_at                 AS created_at,
  m.id                         AS movement_id,
  m.variant_id                 AS variant_id,
  m.city_id                    AS city_id
FROM public.inventory_stockmovement m
JOIN public.catalog_productvariant v ON v.id = m.variant_id
JOIN public.catalog_product p        ON p.id = v.product_id
LEFT JOIN public.schools_city c      ON c.id = m.city_id
LEFT JOIN public.schools_school s    ON s.id = coalesce(m.school_id, v.school_id, p.school_id)
LEFT JOIN public.accounts_user u     ON u.id = m.created_by_id
LEFT JOIN public.orders_order o      ON o.id = m.reference_order_id
ORDER BY m.created_at DESC;
COMMENT ON VIEW reports.stock_movements IS 'Every stock change with product, size, city, school and who did it. Newest first.';

-- Stock in hand per size and city. "India stock" is the central stock only the Boss changes.
CREATE OR REPLACE VIEW reports.stock_balances AS
SELECT
  p.name                       AS product,
  v.size                       AS size,
  v.sku                        AS sku,
  c.name                       AS city,
  b.stock_quantity             AS in_stock,
  b.low_stock_threshold        AS low_stock_at,
  (b.stock_quantity <= b.low_stock_threshold) AS is_low,
  s.name                       AS school,
  cat.name                     AS category,
  (p.active AND v.active)      AS on_sale,
  to_char(b.updated_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI') AS updated_at_ist,
  b.id                         AS balance_id,
  b.variant_id                 AS variant_id,
  b.city_id                    AS city_id
FROM public.inventory_stockbalance b
JOIN public.catalog_productvariant v ON v.id = b.variant_id
JOIN public.catalog_product p        ON p.id = v.product_id
LEFT JOIN public.catalog_category cat ON cat.id = p.category_id
LEFT JOIN public.schools_city c      ON c.id = b.city_id
LEFT JOIN public.schools_school s    ON s.id = coalesce(v.school_id, p.school_id)
ORDER BY c.name, p.name, v.size;
COMMENT ON VIEW reports.stock_balances IS 'Stock in hand per product size and city, with names.';

-- Only Studio and the owner. Nothing for the API roles or the app.
REVOKE ALL ON SCHEMA reports FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA reports FROM PUBLIC;
DO $$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['anon', 'authenticated', 'service_role', 'store_app'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('REVOKE ALL ON SCHEMA reports FROM %I', r);
      EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA reports FROM %I', r);
    END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'postgres') THEN
    GRANT USAGE ON SCHEMA reports TO postgres;
    GRANT SELECT ON ALL TABLES IN SCHEMA reports TO postgres;
  END IF;
END $$;

COMMIT;
