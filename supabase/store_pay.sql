-- School Store payments on Supabase (phase 3a).
--
-- Line-for-line copies of Django's payment rules, working on the same tables, so Django and
-- Supabase can each process a Razorpay payment and neither doubles it:
--   store_pay.apply_provider_payment  = orders/status.py apply_provider_payment
--   store_pay.razorpay_webhook        = orders/webhooks.py razorpay_webhook
--
-- Follow-up jobs Django runs after commit (dashboard totals, status push) are written to
-- store_pay.outbox instead; Django's `manage.py run_store_outbox` runs them with the Python code.
--
-- Apply as a superuser, naming the role that owns the store tables:
--   psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_pay.sql
-- Safe to run again.

BEGIN;

CREATE SCHEMA IF NOT EXISTS store_pay AUTHORIZATION :"app_role";
REVOKE ALL ON SCHEMA store_pay FROM PUBLIC;
GRANT USAGE ON SCHEMA store_pay TO store_web;
-- Supabase keeps pgcrypto in "extensions"; a plain database (the test copy's) gets the same layout.
CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions;
GRANT USAGE ON SCHEMA extensions TO :"app_role";

SET LOCAL ROLE :"app_role";

CREATE TABLE IF NOT EXISTS store_pay.config (
  key   text PRIMARY KEY,   -- razorpay_webhook_secret, ...
  value text NOT NULL
);
CREATE TABLE IF NOT EXISTS store_pay.outbox (
  id         bigserial PRIMARY KEY,
  kind       text NOT NULL,          -- refresh_order_summary | send_order_status_push
  order_id   uuid NOT NULL,
  data       jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  done_at    timestamptz,
  tries      int NOT NULL DEFAULT 0,
  last_error text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS store_pay_outbox_pending ON store_pay.outbox (id) WHERE done_at IS NULL;
REVOKE ALL ON store_pay.config, store_pay.outbox FROM PUBLIC;

-- PaymentReview.objects.get_or_create(order=..., reason=..., payment_id=..., defaults={"notes": ...})
CREATE OR REPLACE FUNCTION store_pay._review(p_order uuid, p_reason text, p_payment_id text, p_notes text DEFAULT '')
RETURNS void LANGUAGE sql AS $$
  INSERT INTO public.orders_paymentreview (id, order_id, reason, payment_id, notes, created_at)
  VALUES (gen_random_uuid(), p_order, p_reason, p_payment_id, coalesce(p_notes, ''), now())
  ON CONFLICT (order_id, reason, payment_id) WHERE order_id IS NOT NULL DO NOTHING
$$;

CREATE OR REPLACE FUNCTION store_pay._status_event(p_order uuid, p_status text, p_changed_by uuid, p_note text)
RETURNS void LANGUAGE sql AS $$
  INSERT INTO public.orders_orderstatusevent (id, order_id, status, changed_by_id, note, "timestamp")
  VALUES (gen_random_uuid(), p_order, p_status, p_changed_by, p_note, now())
$$;

-- common/audit.py log_audit_event (no request, so no IP address)
CREATE OR REPLACE FUNCTION store_pay._audit(p_action text, p_target_type text, p_target_id text, p_actor uuid, p_details jsonb)
RETURNS void LANGUAGE sql AS $$
  INSERT INTO public.common_auditlog (id, action, actor_id, actor_username, target_type, target_id, details, created_at)
  VALUES (gen_random_uuid(), p_action, p_actor,
          coalesce((SELECT username FROM public.accounts_user WHERE id = p_actor), 'system'),
          p_target_type, p_target_id, coalesce(p_details, '{}'::jsonb), now())
$$;

CREATE OR REPLACE FUNCTION store_pay._outbox(p_kind text, p_order uuid, p_data jsonb DEFAULT '{}')
RETURNS void LANGUAGE sql AS $$
  INSERT INTO store_pay.outbox (kind, order_id, data) VALUES (p_kind, p_order, p_data)
$$;

-- Python's `value or ""` for a JSON field: null, missing, "" (and false/0) all become ''.
CREATE OR REPLACE FUNCTION store_pay._s(e jsonb, k text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN e -> k IS NULL OR jsonb_typeof(e -> k) = 'null' OR e -> k IN ('false', '0', '""') THEN ''
              ELSE e ->> k END
$$;

-- orders/status.py apply_provider_payment. Returns the PaymentAttempt id, or NULL.
CREATE OR REPLACE FUNCTION store_pay.apply_provider_payment(
  p_order uuid, p_entity jsonb, p_source text DEFAULT 'WEBHOOK', p_changed_by uuid DEFAULT NULL
) RETURNS uuid LANGUAGE plpgsql AS $$
DECLARE
  e jsonb := CASE WHEN jsonb_typeof(p_entity) = 'object' THEN p_entity
                  WHEN p_entity IS NULL OR jsonb_typeof(p_entity) = 'null' THEN '{}'::jsonb
                  ELSE jsonb_build_object('id', p_entity #>> '{}') END;
  payment_id text := store_pay._s(e, 'id');
  p_order_id text := store_pay._s(e, 'order_id');
  p_status_raw text := lower(store_pay._s(e, 'status'));
  p_amount bigint := coalesce(nullif(store_pay._s(e, 'amount'), '')::numeric, 0)::bigint;
  p_currency text := coalesce(nullif(store_pay._s(e, 'currency'), ''), 'INR');
  p_method text := store_pay._s(e, 'method');
  err_code text := store_pay._s(e, 'error_code');
  err_reason text := coalesce(nullif(store_pay._s(e, 'error_description'), ''), store_pay._s(e, 'error_reason'));
  new_status text;
  o public.orders_order;
  a public.orders_paymentattempt;
  total_paise bigint;
  matching boolean;
  first_seen timestamptz := now();
BEGIN
  new_status := CASE p_status_raw WHEN 'captured' THEN 'CAPTURED' WHEN 'authorized' THEN 'AUTHORIZED'
                                  WHEN 'failed' THEN 'FAILED' WHEN 'refunded' THEN 'REFUNDED' ELSE 'CREATED' END;

  SELECT * INTO o FROM public.orders_order WHERE id = p_order FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Order matching query does not exist.'; END IF;
  IF payment_id = '' THEN RETURN NULL; END IF;
  IF p_order_id <> '' AND p_order_id <> o.razorpay_order_id THEN
    PERFORM store_pay._review(o.id, 'AMOUNT_MISMATCH', payment_id);
    RETURN NULL;
  END IF;
  IF p_order_id = '' THEN p_order_id := coalesce(o.razorpay_order_id, ''); END IF;

  -- 1. Upsert the attempt by payment id
  SELECT * INTO a FROM public.orders_paymentattempt WHERE razorpay_payment_id = payment_id FOR UPDATE;
  IF FOUND THEN
    IF a.order_id <> o.id THEN
      PERFORM store_pay._review(o.id, 'AMOUNT_MISMATCH', payment_id,
        format('Payment ID %s already attached to order %s', payment_id, a.order_id));
      RETURN a.id;
    END IF;
    -- A captured attempt never goes back. CAPTURED can change only to REFUNDED.
    IF NOT (a.status = 'CAPTURED' AND new_status <> 'REFUNDED') THEN
      UPDATE public.orders_paymentattempt SET
        status = new_status, method = coalesce(nullif(p_method, ''), method), amount_paise = p_amount,
        currency = p_currency, error_code = err_code, error_reason = err_reason, last_source = p_source,
        updated_at = now()
      WHERE id = a.id RETURNING * INTO a;
    END IF;
  ELSE
    IF jsonb_typeof(e -> 'created_at') = 'number' THEN
      BEGIN
        first_seen := least(first_seen, to_timestamp((e ->> 'created_at')::double precision));
      EXCEPTION WHEN others THEN NULL;
      END;
    END IF;
    INSERT INTO public.orders_paymentattempt (id, order_id, razorpay_payment_id, status, method, amount_paise,
      currency, error_code, error_reason, last_source, first_seen_at, updated_at)
    VALUES (gen_random_uuid(), o.id, payment_id, new_status, p_method, p_amount, p_currency, err_code, err_reason,
      p_source, first_seen, now())
    RETURNING * INTO a;
  END IF;

  -- 2. Matching criteria
  total_paise := trunc(o.total * 100)::bigint;
  matching := p_order_id = o.razorpay_order_id AND p_amount = total_paise AND p_currency = 'INR';
  IF NOT matching AND (p_amount <> total_paise OR p_currency <> 'INR'
                       OR (p_order_id <> '' AND p_order_id <> o.razorpay_order_id)) THEN
    PERFORM store_pay._review(o.id, 'AMOUNT_MISMATCH', payment_id);
  END IF;

  -- 3. State update. Nothing ever moves an order from PAID to a lower state.
  IF o.payment_status = 'PAID' THEN
    IF matching AND a.status = 'CAPTURED' AND o.razorpay_payment_id <> '' AND o.razorpay_payment_id <> payment_id THEN
      PERFORM store_pay._review(o.id, 'DUPLICATE_PAYMENT', payment_id);
    END IF;
  ELSIF matching AND a.status = 'CAPTURED' THEN
    IF o.status = 'CANCELLED' THEN
      UPDATE public.orders_order SET payment_status = 'PAID', razorpay_payment_id = payment_id, updated_at = now()
      WHERE id = o.id;
      PERFORM store_pay._review(o.id, 'REFUND_AFTER_RELEASE', payment_id);
      PERFORM store_pay._status_event(o.id, 'CANCELLED', p_changed_by,
        'Payment received after the order was cancelled. Refund needed.');
      PERFORM store_pay._audit('ORDER_STATUS_CHANGED', 'Order', o.id::text, p_changed_by,
        jsonb_build_object('refund_needed', true, 'razorpay_payment_id', payment_id));
    ELSIF o.payment_method = 'COD' THEN
      UPDATE public.orders_order SET payment_status = 'PAID', razorpay_payment_id = payment_id, updated_at = now()
      WHERE id = o.id;
      PERFORM store_pay._review(o.id, 'PAID_AFTER_COD_SWITCH', payment_id, 'paid online, do not collect cash');
      PERFORM store_pay._status_event(o.id, o.status, p_changed_by,
        'Online payment received for COD order. Do not collect cash.');
    ELSIF o.status IN ('PLACED', 'PENDING') THEN
      UPDATE public.orders_order SET payment_status = 'PAID', razorpay_payment_id = payment_id,
        status = 'CONFIRMED', updated_at = now()
      WHERE id = o.id;
      PERFORM store_pay._status_event(o.id, 'CONFIRMED', p_changed_by, 'Payment received.');
      PERFORM store_pay._outbox('refresh_order_summary', o.id);
      PERFORM store_pay._outbox('send_order_status_push', o.id, jsonb_build_object('status', 'CONFIRMED'));
    ELSE
      UPDATE public.orders_order SET payment_status = 'PAID', razorpay_payment_id = payment_id, updated_at = now()
      WHERE id = o.id;
      PERFORM store_pay._status_event(o.id, o.status, p_changed_by, 'Payment received.');
      PERFORM store_pay._outbox('refresh_order_summary', o.id);
    END IF;
  ELSE
    UPDATE public.orders_order SET
      payment_status = CASE WHEN EXISTS (SELECT 1 FROM public.orders_paymentattempt
                                         WHERE order_id = o.id AND status = 'AUTHORIZED')
                            THEN 'AUTHORIZED' ELSE 'PENDING' END,
      updated_at = now()
    WHERE id = o.id;
  END IF;
  RETURN a.id;
END $$;

-- orders/webhooks.py razorpay_webhook. Returns {"status": <http status>, "body": {...}}.
-- Django records the event in one transaction and processes it in a second; here the processing
-- runs in a sub-transaction, so a failure still leaves the event recorded as RETRY.
CREATE OR REPLACE FUNCTION store_pay.razorpay_webhook(raw_body text, signature text DEFAULT '', event_id text DEFAULT '')
RETURNS json LANGUAGE plpgsql SECURITY DEFINER SET search_path = store_pay, public, extensions, pg_temp AS $$
DECLARE
  secret text := (SELECT value FROM store_pay.config WHERE key = 'razorpay_webhook_secret');
  data jsonb;
  ev public.orders_paymentevent;
  ev_id text;
  ev_type text;
  pay jsonb; ordr jsonb; notes jsonb; p_entity jsonb;
  p_id text; o_id text; amt bigint; cur text;
  store_order uuid;
BEGIN
  -- 1. Signature with RAZORPAY_WEBHOOK_SECRET
  IF coalesce(secret, '') = '' OR coalesce(signature, '') = ''
     OR encode(extensions.hmac(convert_to(raw_body, 'UTF8'), convert_to(secret, 'UTF8'), 'sha256'), 'hex') <> signature THEN
    RETURN json_build_object('status', 400, 'body', json_build_object('detail', 'Invalid signature'));
  END IF;
  BEGIN
    data := raw_body::jsonb;
  EXCEPTION WHEN others THEN
    RETURN json_build_object('status', 400, 'body', json_build_object('detail', 'Invalid JSON payload'));
  END;
  IF jsonb_typeof(data) <> 'object' THEN
    RETURN json_build_object('status', 400, 'body', json_build_object('detail', 'Invalid JSON payload'));
  END IF;

  ev_id := coalesce(nullif(event_id, ''), nullif(store_pay._s(data, 'event_id'), ''), store_pay._s(data, 'id'));
  IF ev_id = '' THEN
    RETURN json_build_object('status', 400, 'body', json_build_object('detail', 'Missing event id'));
  END IF;

  ev_type := store_pay._s(data, 'event');
  pay := CASE WHEN jsonb_typeof(data #> '{payload,payment}') = 'object' THEN coalesce(data #> '{payload,payment,entity}', '{}') ELSE '{}' END;
  ordr := CASE WHEN jsonb_typeof(data #> '{payload,order}') = 'object' THEN coalesce(data #> '{payload,order,entity}', '{}') ELSE '{}' END;
  p_id := store_pay._s(pay, 'id');
  o_id := coalesce(nullif(store_pay._s(pay, 'order_id'), ''), store_pay._s(ordr, 'id'));
  amt := coalesce(nullif(store_pay._s(pay, 'amount'), ''), nullif(store_pay._s(ordr, 'amount'), ''))::numeric::bigint;
  cur := coalesce(nullif(store_pay._s(pay, 'currency'), ''), nullif(ordr ->> 'currency', ''), 'INR');

  -- 2. Record durably first
  SELECT * INTO ev FROM public.orders_paymentevent WHERE orders_paymentevent.event_id = ev_id FOR UPDATE;
  IF NOT FOUND THEN
    INSERT INTO public.orders_paymentevent (id, event_id, event_type, razorpay_order_id, razorpay_payment_id, amount,
      currency, payload, received_at, state, tries, last_error)
    VALUES (gen_random_uuid(), ev_id, ev_type, o_id, p_id, amt, cur, data, now(), 'RECEIVED', 0, '')
    RETURNING * INTO ev;
  ELSIF ev.state IN ('PROCESSED', 'IGNORED', 'RETRY', 'UNMATCHED') THEN
    -- 3. Duplicates
    RETURN json_build_object('status', 200, 'body', json_build_object('ok', true));
  END IF;

  -- 4. Process
  BEGIN
    store_order := NULL;
    IF o_id <> '' THEN
      SELECT id INTO store_order FROM public.orders_order WHERE razorpay_order_id = o_id LIMIT 1;
    END IF;
    IF store_order IS NULL THEN
      notes := CASE WHEN pay ? 'notes' AND pay -> 'notes' NOT IN ('null', '""', '[]', '{}') THEN pay -> 'notes' ELSE ordr -> 'notes' END;
      IF jsonb_typeof(notes) = 'object' AND store_pay._s(notes, 'store_order_id') <> '' THEN
        SELECT id INTO store_order FROM public.orders_order WHERE id = (notes ->> 'store_order_id')::uuid;
      END IF;
    END IF;

    IF store_order IS NULL THEN
      UPDATE public.orders_paymentevent SET state = 'UNMATCHED', next_try_at = now() + interval '1 minute' WHERE id = ev.id;
      RETURN json_build_object('status', 200, 'body', json_build_object('ok', true));
    END IF;

    IF ev_type IN ('payment.captured', 'order.paid', 'payment.authorized', 'payment.failed') THEN
      p_entity := pay;
      IF p_entity = '{}'::jsonb THEN
        p_entity := jsonb_build_object('id', coalesce(nullif(p_id, ''), 'pay_for_' || o_id), 'order_id', o_id,
                                       'amount', amt, 'currency', cur, 'status', 'captured');
      ELSIF NOT p_entity ? 'status' THEN
        p_entity := p_entity || jsonb_build_object('status', CASE
          WHEN ev_type IN ('payment.captured', 'order.paid') THEN 'captured'
          WHEN ev_type = 'payment.authorized' THEN 'authorized'
          ELSE 'failed' END);
      END IF;
      PERFORM store_pay.apply_provider_payment(store_order, p_entity, 'WEBHOOK', NULL);
      UPDATE public.orders_paymentevent SET state = 'PROCESSED' WHERE id = ev.id;
    ELSE
      UPDATE public.orders_paymentevent SET state = 'IGNORED' WHERE id = ev.id;
    END IF;
  EXCEPTION WHEN others THEN
    UPDATE public.orders_paymentevent SET state = 'RETRY', tries = tries + 1, last_error = SQLERRM,
      next_try_at = now() + interval '1 minute'
    WHERE id = ev.id;
  END;
  -- 5. Return 200
  RETURN json_build_object('status', 200, 'body', json_build_object('ok', true));
END $$;

RESET ROLE;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA store_pay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_pay.razorpay_webhook(text, text, text) TO store_web;

-- Where the catalogue API (store_api, served by the store-api PostgREST) exists, expose the webhook
-- there too: POST /rpc/razorpay_webhook {"raw_body", "signature", "event_id"} with the Worker's secret.
-- psql does not fill :variables inside a DO block, so the owner travels in a setting.
SELECT set_config('store_pay.app_role', :'app_role', true);
DO $do$
BEGIN
  IF to_regnamespace('store_api') IS NOT NULL THEN
    EXECUTE $f$
      CREATE OR REPLACE FUNCTION store_api.razorpay_webhook(raw_body text, signature text DEFAULT '', event_id text DEFAULT '')
      RETURNS json LANGUAGE sql VOLATILE AS 'SELECT store_pay.razorpay_webhook(raw_body, signature, event_id)'
    $f$;
    EXECUTE format('ALTER FUNCTION store_api.razorpay_webhook(text, text, text) OWNER TO %I',
                   current_setting('store_pay.app_role'));
    REVOKE ALL ON FUNCTION store_api.razorpay_webhook(text, text, text) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION store_api.razorpay_webhook(text, text, text) TO store_web;
  END IF;
END $do$;

COMMIT;
