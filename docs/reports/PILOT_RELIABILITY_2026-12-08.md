# Pilot reliability run, 2026-12-08

**Tested:** `pilot/reliability-hardening` at HEAD `c51bdaa` (the last reviewed commit) plus the uncommitted changes listed below. Nothing was committed, pushed or deployed. No SMS was sent and no money moved.

**Where it ran:** a throwaway Supabase Postgres 17.6 container (`public.ecr.aws/supabase/postgres:17.6.1.155`, 127.0.0.1:45433) with the repo's `store_*.sql` applied, and a throwaway Redis (127.0.0.1:46379). The live barboox host was only read: `docker ps` and non-secret environment values over SSH.

## Changed files

| File | Change |
|---|---|
| `supabase/store_status.sql` | `order_set_status` and `order_bulk_status` refuse PROCESSING, PACKED, DISPATCHED and DELIVERED with Django's message. A bulk request that includes one of these is refused whole. `PACKED→DELIVERED` is allowed only for school pickup. A refunded order cannot enter fulfilment. These match Django's `MANAGED_STATUSES` and `can_transition_order`. |
| `supabase/store_checkout.sql` | New `parent_order_detail` and `order_detail_for(order, role)`. Parents get exactly the keys of `ParentOrderDetailSerializer`: `status_events` as `{status, timestamp}` and `tracking {article_number, booked_at}`, with home delivery only and a UTC `Z` timestamp. Staff-only keys are left out. |
| `supabase/store_parent.sql`, `supabase/store_orders.sql` | `order_get` and the three order-create 201 answers use `order_detail_for`. The parent order list row now includes `student`. |
| `supabase/store_stock.sql` | **Bug fix:** `stock_product_receipt` called `digest()` without a schema, but the `store_api` wrapper's search_path doesn't include `extensions`. Every Supabase product receipt carrying a `receipt_id` failed with SQL 42883, and the Worker returned 503. It now calls `extensions.digest`. |
| `backend/orders/exchange.py` | **Bug fix:** exchanges reserved and returned stock in `order.city_id`, but checkout sells from `sales_stock_city()` (India stock by default). Every exchange answered 409 SIZE_SOLD_OUT while the size was in stock, and returns went to a pool nothing sells from. Exchanges now use the pool the order was debited from (`order_stock_cities`), the same rule cancellation and expiry use. |
| `backend/orders/test_fulfilment.py`, `backend/orders/test_size_exchange.py` | New tests: generic status updates cannot skip fulfilment (single, bulk, mixed; nothing written); staff claim→pack→dispatch→deliver with the parent tracking view; exchange in the India pool. The last one fails on the old `exchange.py`. |
| `frontend/worker/routes.test.mjs` | Mocked check: a 400 managed refusal from SQL is forwarded as 400 by Supabase in one call. |
| `supabase/parity_status.py`, `supabase/parity_parent.py` | 18 new status cases with an unchanged-row check. Parent-detail stages read the same order rows from both engines. |
| New: `supabase/receipt_proof.py`, `worker_real_sql.py/.mjs`, `cod_journey.py`, `reservation_drill.py`, `reservation_drill_app.py` | Proof scripts (described below). All of them commit rows, so run them only on a throwaway database. |

## Results

Each command was run from `backend/` with the throwaway env (`DATABASE_URL`, `REDIS_URL`), one at a time.

| Command | Result |
|---|---|
| `manage.py shell -c "exec(open('../supabase/parity_status.py').read())"` | before: 44/50 same. after: **68/68 same, 20 refusals left status, history, stock and audit unchanged on both engines**, 13/13 handed to Django |
| `… parity_parent.py` | before: 36/56. after: **56/56**, order stages **8/8 identical** |
| `… parity_orders.py` | **130/130 same**, 40/40 handed to Django |
| `… parity_checkout.py` | **32/32 same** |
| `… receipt_proof.py` | **19/19** (details below) |
| `… worker_real_sql.py` (real `frontend/worker/index.js` → local PostgREST stand-in → real SQL) | receipt **201, 200 replay, 409** on changed quantity; `PATCH status PACKED` **400**; bulk PROCESSING **400**; parent GET **200, `x-served-by: supabase`**, parent shape. After the run: 1 receipt row, 1 restock movement, balance 13, order still CONFIRMED with 0 events |
| `node frontend/worker/routes.test.mjs` (mocked upstream) | all passed |
| `… cod_journey.py` | **24/24**, order `ORD-03E1A71D88254102` (details below) |
| `… reservation_drill.py` | **11/11** (details below) |
| `manage.py test <app> --parallel 1` with `USE_POSTGRES_FOR_TESTS=1` | orders **142 OK**, catalog **165 OK**, schools **117 OK**, panel **54 OK**, accounts **40 OK**, inventory **23 OK** (includes `ProductReceiptConcurrencyTests`), retail **22 OK**, common **8 OK** |
| `npx vitest run` (frontend) | **218/218**, 34 files |
| `manage.py check`, `makemigrations --check --dry-run` | no issues, no changes |

accounts first failed 1/40 because my env file set `OTP_DEMO_MODE=1`. Without it, 40/40 pass. This was an environment issue, not a code failure.

### Receipt proof (same database, both engines)

| Case | Codes | Receipt rows | Movements | Balance |
|---|---|---|---|---|
| A: Django new, Supabase retry (lines reordered) | 201 → 200 | 1 | +2 then +0 | +3/+2 once |
| B: Supabase new, Django retry | 201 → 200 | 1 | +1 then +0 | +4 once |
| C: replay after the size is deactivated | Supabase 200, Django 200; new key on the inactive size 400/400 | 1; 0 for the new keys | +0 | unchanged |
| D: same key, changed quantity | Supabase 409, Django 409 (both directions) | 1 | +0 | unchanged |
| F: second line overflows after the first is written | Django 500 DataError, Supabase SQL 22003 (the Worker answers 503) | 0 | +0, line 1 rolled back | unchanged |
| F: same key after the fix, then replay | 201 → 200 | 1 | +2 then +0 | once |
| G: Django and Supabase at the same moment, one key | 201 + 200 | 1 | +2 | V1 +9 once |

### COD journey (one order number throughout)

These steps went through Django's URL routing and middleware. At five parent-visible stages, the same order was also read through `store_api.order_get` with the parent's claims, and the two engines returned identical JSON each time.

1. Stock was 30: 10 and 32: 10. The order was placed, COD, home delivery, size 30: **201**, and stock became 30: 9.
2. Parent refresh: PLACED, no tracking.
3. Staff claim, confirm and pack: each **200**.
4. A generic `PATCH status=DELIVERED`: **400**, and nothing was written.
5. Handover with India Post article `EG796712779IN`: **200**, DISPATCHED. The parent sees `tracking.article_number` and `booked_at`, with no staff-only fields. Another parent gets **404**.
6. Deliver: **200**. Tracking is kept.
7. Size exchange 30→32: parent request **201**, then staff set-handover, approve, receive and complete, each **200**. Movements were `30 −1 ORDER_PLACED`, `32 −1 EXCHANGE_RESERVE`, `30 +1 RETURN`. Final stock: 30: 10, 32: 9.
8. Events: PLACED, PROCESSING, PACKED, DISPATCHED, DELIVERED. `payment_status` is still PENDING after delivery, because nothing records the cash.

Before the `exchange.py` fix, step 7 returned **409 SIZE_SOLD_OUT**.

### Online-payment recovery drill (real Celery workers, Windows solo pool as `deploy/run.ps1` runs them)

Setup: stock 20, then three online orders:
- A: unpaid, its hold has expired. 2 units.
- B: PAID and CONFIRMED. 3 units.
- C: unpaid, its hold expires during the drill. 4 units.

Stock after checkout: 11.

1. Worker 1 received the three delayed release tasks (checkout's `apply_async(countdown)`) and was killed with `taskkill /F` before they were due. Nothing ran: stock 11, 3 messages unacknowledged in Redis.
2. The beat sweep was published while no worker ran. Worker 2 ran it and released A once: stock 13.
3. **Worker 2 idled for 60 s, three times the 20 s visibility timeout, and never got the killed worker's 3 messages back.** Cause: on Windows Celery runs without its event loop. In kombu's sync path an idle BRPOP raises `Empty` before `maybe_restore_messages()` is reached.
4. After C's hold passed, the next sweep released C once: stock 17.
5. The 3 stuck messages were put back by hand, as an event-loop worker would after the visibility timeout. They ran late and all three returned False.
6. A third sweep and duplicate deliveries changed nothing.

End state:
- A: CANCELLED, one `+2 ORDER_CANCELLED` movement, one expiry event.
- C: CANCELLED, one `+4` movement, one expiry event.
- B: CONFIRMED and PAID, with no release.
- Stock 17, which is the start minus B. Redis empty.

The drill used orders without a `razorpay_order_id`, so `check_provider` made no call to Razorpay.

## Staging

Coolify test copy `school-store-test`, at `http://schoolstore-test.100.120.239.58.sslip.io`, reachable over Tailscale. `/api/health/` returns 200 with the database and Redis connected.

- **Deployed revision:** `SOURCE_COMMIT=efd5fe6` (branch `live`, built 2026-11-29). That is **36 commits behind c51bdaa** and has none of the changes above.
- **What serves each request:** Django only (gunicorn). There is no staging Worker, and no staging PostgREST or Supabase RPC. The only `store-api` on barboox is the live one.
- **Jobs:** `CELERY_TASK_ALWAYS_EAGER=1`. There is no Celery worker or beat container, and no Celery process on the host. Checkout's 15-minute release runs inline at once and does nothing, so unpaid orders on staging never expire.
- **Not run on staging:** the synthetic COD order, and the payment recovery drill. Running either would test code that will not ship.

**What staging needs:**
1. Your authorization to push the candidate to the branch Coolify builds, and to redeploy the test copy.
2. A staging Worker plus a PostgREST pointed at `store_staging`, so the Supabase route can be exercised there at all.
3. A worker and a beat service in `deploy/coolify/docker-compose.yml`, with `CELERY_TASK_ALWAYS_EAGER` removed.

## Evidence

| Check | Django (PostgreSQL) | Supabase RPC (real SQL) | Worker | Staging |
|---|---|---|---|---|
| Generic status cannot enter fulfilment; mixed bulk all-or-nothing; refusal writes nothing | test_fulfilment + parity 68/68 | parity 68/68, 20 refusals unchanged | **real SQL** 400/400, 0 events; **mocked** forwarding test | not run (efd5fe6) |
| Staff claim, pack, dispatch with article, deliver | tests + COD journey | n/a (Django-only workflow) | n/a | not run |
| Parent order detail: before dispatch, after dispatch, pickup, role and ownership | parity 56/56, stages 8/8, journey | same rows, identical | **real SQL** parent GET 200 from supabase | not run |
| Receipt retries across engines, deactivated size, changed quantity, mid-receipt failure, race | receipt_proof 19/19 | receipt_proof 19/19 | **real SQL** 201/200/409; **mocked** 200/409 forwarding | not run |
| Order create and checkout parity | 130/130, 32/32 | 130/130, 32/32 | n/a | not run |
| One COD order end to end with an exchange | 24/24 | parent reads identical at 5 stages | not run (the Worker has no fulfilment or exchange route) | not run |
| Unpaid expiry after a worker restart; paid order kept | drill 11/11 | n/a (Celery job) | n/a | impossible as deployed (no worker or beat) |

The Worker's "real SQL" column used the real Worker code against a local stand-in for PostgREST. The stand-in doesn't check token signatures and doesn't run `store_api.check_request`.

## Remaining blockers

**One-school COD pilot**
1. Today's changes are uncommitted. Live keeps the old behaviour until they are reviewed, committed and deployed (SQL to self-hosted Supabase, Django to the store server). If live KV has `sb_stock_writes` on, Supabase product receipts with a key fail (503). If `sb_status` is on, generic updates can skip fulfilment. I haven't checked live KV.
2. The repo never grants `USAGE ON SCHEMA store_api TO authenticated`, and I granted it on the throwaway database by hand. Live presumably has it from a manual step. A rebuild from the repo would break every route that uses a Supabase token.
3. The exchange stock fix (Django) must ship. If live runs the default India stock scope, every exchange currently answers "sold out".
4. Staging at the candidate revision, including a staging Worker and PostgREST, plus a phone pass on that build. Today's journey was API-level only.
5. No way to record COD cash: `payment_status` stays PENDING after delivery.
6. Known, not changed: Django's `verify-payment` returns the staff `OrderDetailSerializer` to parents, and the SQL matches Django there.

**Online payments**
1. Celery beat must be confirmed running on the live store server. On the Windows solo worker, a hard-killed worker's delayed release tasks are never handed back, and `run.ps1` restarts with `Stop-Process -Force` on every deploy. So releasing unpaid stock depends entirely on the 5-minute beat sweep. Stranded messages stay in Redis's `unacked` hash.
2. Staging has no worker or beat and runs tasks inline, so expiry can't be rehearsed there.
3. Razorpay test mode is still not exercised end to end: provider fetch during expiry, webhooks, and a late capture after release. All Razorpay checks so far were mocked.
4. Option to decide: run the worker in event-loop mode (Linux or WSL), or keep accepting stranded messages and rely on the sweep.

## Staging run (added after deployment, 2026-12-08 12:40 IST)

With your authorization, `pilot/reliability-hardening` was pushed and deployed to the Coolify test copy with `/opt/supabase-setup/staging/coolify-deploy.sh pilot/reliability-hardening` (deployment `niixewaeer6fukxhed2wf5xj`, finished in about 210 s).

- **Revision:** `SOURCE_COMMIT=eca18bd`, `COOLIFY_BRANCH=pilot/reliability-hardening`. Startup migrated `store_staging` (inventory 0004 and 0005, orders 0017 and 0018) and printed "No store_api schema here", so staging has no Supabase RPC layer.
- **What served each request:** Django (gunicorn) for every request. There is no Worker and no PostgREST.
- **Synthetic COD journey over HTTP** from this PC over Tailscale, with an Android phone user agent: **18/18** for order `ORD-321AA6953A2F4E3C`.
  1. Stock recorded: 30: 10, 32: 10 in INDIA-STOCK.
  2. COD order placed: **201**.
  3. Refresh: **200**.
  4. Claim, confirm and pack: **200** each.
  5. Generic `PATCH DELIVERED`: **400**.
  6. Handover with `EG796713789IN`: **200**.
  7. Parent tracking view: **200**, showing the article number and `booked_at`, with no staff fields.
  8. Another parent: **404**.
  9. Deliver: **200**.
  10. Exchange 30→32: request **201**, then set-handover, approve, receive and complete, **200** each.
- **Database afterwards:**
  - Events: PLACED, PROCESSING, PACKED, DISPATCHED, DELIVERED.
  - Shipment `EG796713789IN`. Exchange COMPLETED.
  - Movements, all in INDIA-STOCK: `30 −1 ORDER_PLACED`, `32 −1 EXCHANGE_RESERVE`, `30 +1 RETURN`.
  - Stock 30: 10, 32: 9. `payment_status` is still PENDING, because nothing records COD cash.
- **Still not covered on staging:** the Supabase RPC route and the Worker. The online-payment expiry drill can't run either, because there is still no worker or beat and `CELERY_TASK_ALWAYS_EAGER=1`.
