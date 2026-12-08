-- School Store staff order status changes on Supabase (phase 3d).
--
-- Line-for-line copies of the Django order actions, on the same tables:
--   store_pay.order_set_status   = OrderViewSet.update / partial_update  PUT|PATCH /api/orders/<id>/
--   store_pay.order_bulk_status  = OrderViewSet.bulk_status             POST /api/orders/bulk-status/
-- with orders/status.py ALLOWED_TRANSITIONS, can_transition_order, change_order_status and _restock,
-- and common/audit.py log_audit_event.
--
-- Each returns {"status": <http status>, "body": <the same JSON Django returns>}. Status 0 means
-- "let Django answer": an ended sign-in, an order the caller cannot see (Django writes the 404),
-- a teacher whose school does not match the order, an order with uploaded photos (signed links),
-- and any value Django would read in an odd way (a non-text status or note, an id that is not a
-- plain lower-case UUID).
--
-- Side effects Django sends after commit go through store_pay.outbox (Celery beat runs them):
--   refresh_order_summary and send_order_status_push, once per changed order.
--
-- The 15-minute hold release (orders.tasks.release_expired_reservation) stays in Celery: it asks
-- Razorpay first, and Supabase-placed orders already queue it through the outbox.
--
-- Apply after store_pay.sql, store_checkout.sql and store_orders.sql:
--   psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_status.sql

BEGIN;

SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

-- Order.Status.values
CREATE OR REPLACE FUNCTION store_pay._order_statuses() RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
  SELECT ARRAY['PLACED', 'PENDING', 'CONFIRMED', 'PROCESSING', 'PACKED', 'DISPATCHED', 'SHIPPED',
               'DELIVERED', 'CANCELLED', 'RETURNED', 'REFUNDED']
$$;

-- ALLOWED_TRANSITIONS: the statuses an order in p_from may move to. CANCELLED, RETURNED, REFUNDED are final.
CREATE OR REPLACE FUNCTION store_pay._targets(p_from text) RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE p_from
    WHEN 'PLACED'     THEN ARRAY['CONFIRMED', 'PROCESSING', 'PACKED', 'CANCELLED']
    WHEN 'PENDING'    THEN ARRAY['CONFIRMED', 'PROCESSING', 'PACKED', 'CANCELLED']
    WHEN 'CONFIRMED'  THEN ARRAY['PROCESSING', 'PACKED', 'CANCELLED']
    WHEN 'PROCESSING' THEN ARRAY['PACKED', 'CANCELLED']
    WHEN 'PACKED'     THEN ARRAY['DISPATCHED', 'DELIVERED', 'CANCELLED']
    WHEN 'DISPATCHED' THEN ARRAY['DELIVERED', 'RETURNED']
    WHEN 'SHIPPED'    THEN ARRAY['DELIVERED', 'RETURNED']
    WHEN 'DELIVERED'  THEN ARRAY['RETURNED']
    ELSE ARRAY[]::text[] END
$$;

-- orders/fulfilment.py MANAGED_STATUSES: only the fulfilment workflow (/api/fulfilment/, Django) may move
-- an order into these. The generic single and bulk status changes refuse them.
CREATE OR REPLACE FUNCTION store_pay._managed_statuses() RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
  SELECT ARRAY['PROCESSING', 'PACKED', 'DISPATCHED', 'DELIVERED']
$$;

-- can_transition_order with payment_rules.packing_decision: '' when the order may move, otherwise Django's reason.
CREATE OR REPLACE FUNCTION store_pay._move_reason(o public.orders_order, p_new text) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN NOT (p_new = ANY (store_pay._targets(o.status)))
      THEN format('An order that is %s cannot move to %s.', o.status, p_new)
    WHEN o.status = 'PACKED' AND p_new = 'DELIVERED' AND o.fulfillment_type <> 'SCHOOL_PICKUP'
      THEN 'Home delivery orders must be dispatched first.'
    WHEN p_new NOT IN ('CONFIRMED', 'PROCESSING', 'PACKED', 'DISPATCHED', 'DELIVERED')
      THEN ''
    WHEN o.payment_status = 'REFUNDED'
      THEN 'A refunded order cannot move through fulfilment.'
    WHEN o.payment_method = 'ONLINE' AND o.payment_status <> 'PAID'
      THEN format('Online orders must be PAID before moving to %s (currently %s).', p_new, o.payment_status)
    WHEN o.payment_method = 'ONLINE'
         AND EXISTS (SELECT 1 FROM public.orders_paymentreview r WHERE r.order_id = o.id AND r.resolved_at IS NULL)
      THEN format('Order %s has an open review item and cannot move to %s.', o.order_number, p_new)
    ELSE '' END
$$;

-- OrderViewSet._change_status: the 400 Django sends for a fulfilment status, after its one-order check.
CREATE OR REPLACE FUNCTION store_pay._managed_refusal() RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_build_object('status', jsonb_build_array('Use the fulfilment workflow to update this status.'))
$$;

-- The lines _restock puts back: each item, at the city its stock was taken from (ORDER_PLACED movement).
CREATE OR REPLACE FUNCTION store_pay._restock_lines(p_ids uuid[])
RETURNS TABLE (order_id uuid, city_id uuid, school_id uuid, variant_id uuid, quantity int)
LANGUAGE sql STABLE AS $$
  SELECT i.order_id,
         coalesce((SELECT m.city_id FROM public.inventory_stockmovement m
                   WHERE m.reference_order_id = i.order_id AND m.reason = 'ORDER_PLACED'
                   ORDER BY m.created_at LIMIT 1), od.city_id),
         od.school_id, i.variant_id, i.quantity
  FROM public.orders_orderitem i JOIN public.orders_order od ON od.id = i.order_id
  WHERE i.order_id = ANY (p_ids)
$$;

-- change_order_status: move every order in p_ids that may legally reach p_new. Returns the ids moved.
CREATE OR REPLACE FUNCTION store_pay._apply_status(p_ids uuid[], p_new text, u store_pay.caller, p_note text)
RETURNS uuid[] LANGUAGE plpgsql AS $$
DECLARE
  o public.orders_order;
  moved uuid[] := ARRAY[]::uuid[];
  old_status jsonb := '{}';
  r record;
  v_id uuid;
BEGIN
  FOR o IN
    SELECT * FROM public.orders_order
    WHERE id = ANY (p_ids) AND p_new = ANY (store_pay._targets(status))
    ORDER BY id FOR UPDATE
  LOOP
    IF store_pay._move_reason(o, p_new) = '' THEN
      moved := moved || o.id;
      old_status := old_status || jsonb_build_object(o.id::text, o.status);
    END IF;
  END LOOP;
  IF cardinality(moved) = 0 THEN RETURN moved; END IF;

  UPDATE public.orders_order SET status = p_new, updated_at = now() WHERE id = ANY (moved);

  INSERT INTO public.orders_orderstatusevent (id, order_id, status, changed_by_id, note, "timestamp")
  SELECT gen_random_uuid(), m, p_new, u.id,
         CASE WHEN p_note <> '' THEN p_note
              ELSE format('Status updated from %s to %s', old_status ->> m::text, p_new) END,
         clock_timestamp()  -- timezone.now() at the insert, as Django's bulk_create
  FROM unnest(moved) m;

  IF p_new = 'CANCELLED' THEN
    -- _restock: the stock goes back where order_stock_cities says it was taken from.
    FOR r IN
      SELECT city_id, variant_id, sum(quantity)::int AS qty FROM store_pay._restock_lines(moved)
      GROUP BY city_id, variant_id
      ORDER BY city_id::text COLLATE "C", variant_id::text COLLATE "C"
    LOOP
      UPDATE public.inventory_stockbalance
      SET stock_quantity = stock_quantity + r.qty, updated_at = now()
      WHERE city_id = r.city_id AND variant_id = r.variant_id;
    END LOOP;

    INSERT INTO public.inventory_stockmovement (
      id, variant_id, city_id, school_id, quantity_change, reason, reference_order_id, created_by_id, created_at)
    SELECT gen_random_uuid(), l.variant_id, l.city_id, l.school_id, l.quantity, 'ORDER_CANCELLED',
           l.order_id, u.id, now()
    FROM store_pay._restock_lines(moved) l;
  END IF;

  -- log_audit_event: the actor's name is the one in the sign-in, as request.user.username.
  INSERT INTO public.common_auditlog (id, action, actor_id, actor_username, target_type, target_id, details, created_at)
  SELECT gen_random_uuid(), 'ORDER_STATUS_CHANGED', u.id, u.username, 'Order', m::text,
         jsonb_build_object('old_status', old_status ->> m::text, 'new_status', p_new, 'note', p_note),
         clock_timestamp()
  FROM unnest(moved) m;

  FOREACH v_id IN ARRAY moved LOOP
    PERFORM store_pay._outbox('refresh_order_summary', v_id);
    PERFORM store_pay._outbox('send_order_status_push', v_id, jsonb_build_object('status', p_new));
  END LOOP;
  RETURN moved;
END $$;

-- The status and note Django reads in _change_status. NULL = hand the request to Django.
-- Returns {"error": <400 body>} or {"status": ..., "note": ...}.
CREATE OR REPLACE FUNCTION store_pay._status_input(d jsonb) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  s jsonb := d -> 'status';
  n jsonb := d -> 'note';
  st text;
BEGIN
  IF s IS NULL OR jsonb_typeof(s) = 'null' THEN
    RETURN jsonb_build_object('error', jsonb_build_object('status', jsonb_build_array('Invalid status ''None''.')));
  END IF;
  IF jsonb_typeof(s) <> 'string' THEN RETURN NULL; END IF;
  st := s #>> '{}';
  IF NOT (st = ANY (store_pay._order_statuses())) THEN
    RETURN jsonb_build_object('error', jsonb_build_object('status', jsonb_build_array(format('Invalid status ''%s''.', st))));
  END IF;
  IF n IS NOT NULL AND jsonb_typeof(n) NOT IN ('null', 'string') THEN RETURN NULL; END IF;
  RETURN jsonb_build_object('status', st, 'note', store_pay._strip(n #>> '{}'));
END $$;

-- PUT / PATCH /api/orders/<id>/ (the only thing staff edit on a placed order is its status)
CREATE OR REPLACE FUNCTION store_pay.order_set_status(p_order text, p_data jsonb) RETURNS json
LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  o public.orders_order;
  inp jsonb;
  new_status text;
  reason text;
  moved uuid[];
BEGIN
  IF u IS NULL OR u.role IS NULL OR u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._to_django();
  END IF;
  IF jsonb_typeof(p_data) IS DISTINCT FROM 'object' THEN RETURN store_pay._to_django(); END IF;
  IF u.role = 'PARENT' THEN
    RETURN store_pay._ret(403, jsonb_build_object('detail', 'Parents cannot edit or cancel an order after it is placed.'));
  END IF;
  IF p_order IS NULL OR p_order !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
    RETURN store_pay._to_django();
  END IF;
  SELECT * INTO o FROM public.orders_order WHERE id = p_order::uuid;
  IF NOT FOUND OR NOT store_pay._can_see(o, u) THEN RETURN store_pay._to_django(); END IF;  -- Django's 404
  IF u.role = 'TEACHER' THEN
    -- RoleScopedPermission.has_object_permission compares schools even for a branch teacher.
    IF NOT (u.all_schools OR (u.school_id IS NOT NULL AND o.school_id = u.school_id)) THEN
      RETURN store_pay._to_django();
    END IF;
    RETURN store_pay._ret(403, jsonb_build_object('detail', 'Only Boss, Admin, or School Admin may modify order statuses.'));
  END IF;
  IF store_pay._has_private_upload(o.id) THEN RETURN store_pay._to_django(); END IF;

  inp := store_pay._status_input(p_data);
  IF inp IS NULL THEN RETURN store_pay._to_django(); END IF;
  IF inp ? 'error' THEN RETURN store_pay._ret(400, inp -> 'error'); END IF;
  new_status := inp ->> 'status';

  SELECT * INTO o FROM public.orders_order WHERE id = o.id FOR UPDATE;
  reason := store_pay._move_reason(o, new_status);
  IF reason <> '' THEN
    RETURN store_pay._ret(400, jsonb_build_object('status', jsonb_build_array(reason)));
  END IF;
  IF new_status = ANY (store_pay._managed_statuses()) THEN
    RETURN store_pay._ret(400, store_pay._managed_refusal());
  END IF;

  moved := store_pay._apply_status(ARRAY[o.id], new_status, u, inp ->> 'note');
  IF cardinality(moved) = 0 THEN
    RETURN store_pay._ret(400, jsonb_build_object('status', jsonb_build_array(
      format('An order that is %s cannot move to %s.', o.status, new_status))));
  END IF;
  RETURN store_pay._ret(200, store_pay.order_detail(o.id));
END $$;

-- POST /api/orders/bulk-status/  {"order_ids": [...], "status": "...", "note": "..."}
CREATE OR REPLACE FUNCTION store_pay.order_bulk_status(p_data jsonb) RETURNS json
LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  ids jsonb;
  wanted uuid[];
  visible public.orders_order[];
  inp jsonb;
  new_status text;
  reason text;
  moved uuid[];
  skipped text[];
  reasons jsonb := '{}';
  so public.orders_order;
BEGIN
  IF u IS NULL OR u.role IS NULL OR u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'PARENT') THEN
    RETURN store_pay._to_django();
  END IF;
  IF jsonb_typeof(p_data) IS DISTINCT FROM 'object' THEN RETURN store_pay._to_django(); END IF;

  ids := p_data -> 'order_ids';
  IF ids IS NULL OR jsonb_typeof(ids) <> 'array' OR jsonb_array_length(ids) = 0 THEN
    RETURN store_pay._ret(400, jsonb_build_object('order_ids', jsonb_build_array('A non-empty list of order IDs is required.')));
  END IF;
  IF jsonb_array_length(ids) > 500 THEN
    RETURN store_pay._ret(400, jsonb_build_object('order_ids', jsonb_build_array('At most 500 orders per request.')));
  END IF;
  -- filter(id__in=order_ids) reads every id as a UUID before anything else; odd ones go to Django.
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(ids) e WHERE NOT store_pay._uuid_ok(e)) THEN
    RETURN store_pay._to_django();
  END IF;
  SELECT array_agg(DISTINCT (e #>> '{}')::uuid) INTO wanted FROM jsonb_array_elements(ids) e;

  IF u.role IN ('PARENT', 'TEACHER') THEN
    RETURN store_pay._ret(403, jsonb_build_object('detail', 'Only Boss, Admin, or School Admin may modify order statuses.'));
  END IF;

  inp := store_pay._status_input(p_data);
  IF inp IS NULL THEN RETURN store_pay._to_django(); END IF;
  IF inp ? 'error' THEN RETURN store_pay._ret(400, inp -> 'error'); END IF;
  new_status := inp ->> 'status';

  SELECT coalesce(array_agg(o), ARRAY[]::public.orders_order[]) INTO visible
  FROM public.orders_order o WHERE o.id = ANY (wanted) AND store_pay._can_see(o, u);

  IF cardinality(visible) = 1 THEN
    reason := store_pay._move_reason(visible[1], new_status);
    IF reason <> '' THEN
      RETURN store_pay._ret(400, jsonb_build_object('status', jsonb_build_array(reason)));
    END IF;
  END IF;
  -- A fulfilment status refuses the whole request: no order moves, however many could.
  IF new_status = ANY (store_pay._managed_statuses()) THEN
    RETURN store_pay._ret(400, store_pay._managed_refusal());
  END IF;

  moved := store_pay._apply_status(ARRAY(SELECT (v).id FROM unnest(visible) v), new_status, u, inp ->> 'note');

  SELECT coalesce(array_agg(x ORDER BY x COLLATE "C"), ARRAY[]::text[]) INTO skipped
  FROM (SELECT DISTINCT e #>> '{}' AS x FROM jsonb_array_elements(ids) e) t
  WHERE NOT (x::uuid = ANY (moved));

  FOR so IN SELECT * FROM public.orders_order o WHERE o.id::text = ANY (skipped) AND store_pay._can_see(o, u) LOOP
    reason := store_pay._move_reason(so, new_status);
    reasons := reasons || jsonb_build_object(so.id::text,
      CASE WHEN reason <> '' THEN reason ELSE format('Cannot move %s to %s', so.status, new_status) END);
  END LOOP;

  RETURN store_pay._ret(200, jsonb_build_object(
    'updated_count', cardinality(moved),
    'status', new_status,
    'order_ids', to_jsonb(ARRAY(SELECT m::text FROM unnest(moved) m ORDER BY m::text COLLATE "C")),
    'skipped_ids', to_jsonb(skipped),
    'skipped_reasons', reasons));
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
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_set_status(order_id text DEFAULT '', data jsonb DEFAULT '{}')
             RETURNS json LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_set_status(order_id, data)'$f$;
  EXECUTE $f$CREATE OR REPLACE FUNCTION store_api.order_bulk_status(data jsonb DEFAULT '{}') RETURNS json
             LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = store_pay, public, pg_temp
             AS 'SELECT store_pay.order_bulk_status(data)'$f$;
  FOREACH fn IN ARRAY ARRAY['order_set_status(text, jsonb)', 'order_bulk_status(jsonb)'] LOOP
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
