# School Store — Pilot Reliability & Readiness Report

- **Branch:** `pilot/reliability-hardening` (branched from `pilot/one-school` at `970f1d4`)
- **Tested Code Commit:** `f1f3f55` (`fix(inventory,worker,supabase): atomic receipt claim, shared canonical hash, and 200/409 forwarding`, building on `239c2e9`)
- **Local Environment:** Windows 11, Python `.venv-pilot` (from `requirements.txt`, `pip check` clean, `razorpay` installed), `USE_SQLITE=1` (Docker Desktop and local PostgreSQL service stopped; Cloudflare MCP unreachable).

---

## 1. Release Candidate & Production Architecture Trace

### CodeGraph & Worktree Check
- `.codegraph/` is indexed in the neighbouring `School_Store` checkout (`perf/read-baseline`), not inside `School_Store-pilot`. All symbols were cross-checked directly against `School_Store-pilot`.

### Production Request Path (Browser → Cloudflare Worker → Tailscale/Supabase vs. Django)
- **Worker (`frontend/worker/index.js`, `school-store`):** The Cloudflare Worker is **not** a Tailscale peer. It forwards `/api/*` over HTTPS to either `origin` (Django server) or `sb_origin` (the Linux PC's self-hosted Supabase `store-api` PostgREST gateway exposed via tunnel/Tailscale).
- **KV Feature Switches (`env.CONFIG`, `cacheTtl: 60`):**
  - `sb_catalogue` → `GET /api/public/*` (`supabase/store_api.sql`)
  - `sb_orders` → `POST /api/orders/quote/`, `POST /api/orders/` (`supabase/store_orders.sql`)
  - `sb_checkout` → `GET /api/orders/`, `GET /api/orders/<id>/`, `GET /api/students/` (`supabase/store_checkout.sql`)
  - `sb_payments` → `GET/POST /api/orders/<id>/{payment,reconcile-payment,switch-to-cod}/` (`supabase/store_pay.sql`)
  - `sb_status` → `PUT|PATCH /api/orders/<id>/`, `POST /api/orders/bulk-status/` (`supabase/store_status.sql`)
  - `sb_stock` → `GET /api/stock-balances/*`, `GET /api/stock-movements/` (`supabase/store_stock.sql`)
  - `sb_stock_writes` → `POST /api/stock-movements/`, `product-receipt/`, `bulk-receipt/` (`supabase/store_stock.sql`)
  - `sb_reads`, `sb_panel`, `sb_admin`, `sb_boss`, `sb_writes` → respective `supabase/store_*.sql` RPCs.
- **Routes That Always Run in Django (no Supabase RPC):**
  - `/api/fulfilment/*` (Day 3 claim, pack, India Post `article_number` handover, deliver)
  - `/api/orders/<id>/exchange/*`, `/api/orders/exchange-queue/*` (Day 4 size exchanges)
  - `/api/payments/razorpay/webhook/`, `/api/auth/*`
- **Live / Staging Routing Verification:** **UNVERIFIED remotely** (`mcp.cloudflare.com` DNS unreachable from this sandbox; live `live/live` branch points to `2f1e421`).

---

## 2. Test Baseline (`.venv-pilot`, `USE_SQLITE=1`)

- **Environment:** `.venv-pilot` created from `requirements.txt`; `pip check` → `No broken requirements found.`; `razorpay` imports cleanly.
- `manage.py check` & `manage.py makemigrations --check --dry-run` → `0` issues, `No changes detected`.

| Suite | Environment | Ran | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|---|
| `inventory` | Local SQLite | 21 | 20 | 0 | 1 | `ProductReceiptIdempotencyTests` (including reordered-lines replay) + `ProductReceiptConcurrencyTests` (skipped on SQLite; requires PostgreSQL) (`f1f3f55`) |
| `accounts` | Local SQLite | 40 | 40 | 0 | 0 | Verified in `.venv` |
| `catalog` | Local SQLite | 165 | 165 | 0 | 0 | Fixed `test_mismatched_cart_item_is_rejected` (`payment_method="COD"`) |
| `schools` | Local SQLite | 117 | 114 | 0 | 3 | 3 PostgreSQL-only tests skipped on SQLite |
| `orders` | Local SQLite | 136 | 126 | 0 | 10 | Fixed `test_customisation` (`COD`), `test_30` (`/api/fulfilment/`), and `payment-contract.json` |
| `common` | Local SQLite | 8 | 5 | 0 | 3 | 3 PostgreSQL-only tests skipped on SQLite |
| `analytics` | Local SQLite | 0 | 0 | 0 | 0 | — |
| **Frontend Vitest** | Local Node | 218 | 218 | 0 | 0 | 34/34 files passed (`f1f3f55`) |
| **Worker (`routes.test.mjs`)** | Local Node | 1 | 1 | 0 | 0 | `worker route checks: all passed` (includes `200` replay & `409` conflict forwarding for `product-receipt`) |
| **PostgreSQL Upgrade & Race Suite** | Disposable PG | — | — | — | — | **NOT RUN** (Docker Desktop & local PostgreSQL stopped) |

---

## 3. Concurrency, Idempotency & Receipt Replay Hardening

1. **Product-Receipt Idempotency (`239c2e9` & `f1f3f55`):**
   - **Defect (`239c2e9`):** `POST /api/stock-movements/product-receipt/` had no `receipt_id` / `Idempotency-Key` ledger in Django, `supabase/store_stock.sql`, or `CityAvailabilityView.tsx`.
   - **Follow-up Hardening (`f1f3f55`):**
     - **Worker (`frontend/worker/index.js`):** Forwarded `200` (replay) and `409` (conflict) from `sb_origin` instead of falling back to `503`, and propagated `Idempotency-Key` into `data.receipt_id` when omitted.
     - **Atomic Claim Before Movements (`backend/inventory/serializers.py`, `supabase/store_stock.sql`):** Both Django (`with transaction.atomic():`) and PostgreSQL (`store_pay.stock_product_receipt` via `INSERT ... ON CONFLICT (receipt_id) DO NOTHING RETURNING id`) now claim `receipt_id` **before** writing any `StockMovement`, inside one transaction so an invalid later line (`400` / `SQLSTATE 'P5101'`) rolls back both earlier movements and the claim.
     - **Shared Canonical Hash:** Both Django and `supabase/store_stock.sql` hash the exact same sorted pipe-delimited string `"{scope}|{city_lower}|{variant_lower}:{qty},..."` with SHA-256 (`digest(..., 'sha256')`), so line reordering and Django↔Supabase cross-backend retries match cleanly.
     - **Missing `receipt_id` Policy:** Both Django and `supabase/store_stock.sql` treat `receipt_id` as optional for backwards compatibility with direct API callers (running non-idempotently when omitted), while the portal UI (`CityAvailabilityView.tsx`) always generates and sends `receipt_id`.
   - **Verified Locally (`inventory.tests.ProductReceiptIdempotencyTests`, `routes.test.mjs`):**
     - Line-2 inactive variant fails (`400`) and rolls back line-1 stock (`b1_before` unchanged).
     - Identical replay returns `200` (`replayed=True`) with zero extra stock.
     - Reordered lines (`[v2, v1]` vs `[v1, v2]`) with the same `receipt_id` produce the identical canonical hash and return `200` (`replayed=True`) with zero extra stock.
     - Same `receipt_id` with different quantities returns `409 Conflict`.
     - Distinct `receipt_id` with identical quantities returns `201` and adds stock again.
     - Worker offline suite verifies `/api/stock-movements/product-receipt/` forwards `200` and `409` with `x-served-by: supabase`.
2. **Checkout, Exchange & Packing Contention:**
   - Checkout and `SizeExchangeRequest` share `apply_stock_movement` conditional `UPDATE`; `OrderPacking` enforces `OneToOneField(Order)`.
   - **PostgreSQL multi-connection transaction race tests (including `ProductReceiptConcurrencyTests`):** **NOT RUN** locally (17 PostgreSQL-only tests skipped on SQLite, plus cross-backend Django↔Supabase RPC parity test requires disposable PostgreSQL/staging).

---

## 4. Roles, Audit Trail & COD Cash Closeout

- **5-Role Permission Matrix (Verified on Local SQLite):**

| Role | Order Read | Stock Balances | Receipt (`SUR`) | Cross-City Receipt (`AMD`) | Exchange Queue | Schools Visible |
|---|---|---|---|---|---|---|
| `PARENT` | `200` | `403` | `403` | `403` | `403` | 1 (own) |
| `TEACHER` | `200` | `403` | `403` | `403` | `403` | 1 (own) |
| `SCHOOL_ADMIN` | `200` | `403` | `403` | `403` | `200` (read-only) | 1 (own) |
| `ADMIN` (`SUR`) | `200` | `200` | `201` | `403` | `200` | 2 (Surat) |
| `BOSS` | `200` | `200` | `201` | `400` (not in AMD) | `200` | 3 (all) |

- **Product Deactivation:** Setting `Product.active = False` preserved `OrderItem` (`1`), `StockMovement` (`5`), and `OrderStatusEvent` (`1`).
- **COD Cash Closeout:** Clicking `Mark delivered` sets `Order.Status.DELIVERED` without changing `payment_status` (`PENDING`). `PaymentStatus.PAID` is only set by `apply_provider_payment` (Razorpay). There is **no in-app COD cash collection / remittance endpoint**.
  - **Manual Closeout Process (Owner Decision Needed):** Until an in-app COD settlement action is added, the store's accounts/operations owner must reconcile COD orders offline using `order_number`, expected `total` (`₹450.00`), courier/India Post COD remittance reference, settlement date, and discrepancy escalation.

---

## 5. Mobile E2E Rehearsal (`390×844`)

- **Local Route:** Browser → Vite proxy → local Django (`127.0.0.1:8019`, `STOCK_SCOPE=city`).
- **Order Number:** `ORD-203ED5AE0AE64FD6` (`KV Pilot School`, `₹450.00`, Home Delivery, COD).
- **Observed Result:**
  - Stock receipt (`KVP-SHIRT-28 +4`, `KVP-SHORTS-28 +6`) persisted across reload (`10→14`, `8→14`).
  - COD checkout deducted `KVP-SHIRT-28` (`14→13`).
  - Staff claimed, packed, and recorded synthetic India Post `EP123456789IN` (`DISPATCHED`); parent verified `EP123456789IN`; staff marked `DELIVERED`.
  - Parent submitted size exchange `28 → 30` (`TOO_SMALL`); staff executed `Set Handover` (`SCHOOL_COUNTER`) → `Approve` → `Receive & Inspect` (`RESTOCKABLE`) → `Complete` (`CONSUMED`).
  - Final stock: `KVP-SHIRT-28 = 14`, `KVP-SHIRT-30 = 4`, `KVP-SHORTS-28 = 14`.
- **Staging Rehearsal:** **NOT RUN** (Cloudflare/Tailscale staging unreachable from this sandbox).

---

## 6. Failure Recovery, Backup/Restore & Observability

1. **Redis Outage Defect Found & Fixed (`239c2e9`):**
   - **Defect:** `PublicCatalogThrottle` (`AnonRateThrottle`) crashed with `500 redis.exceptions.ConnectionError` when Redis (`127.0.0.1:6399`) was unreachable, before `PublicProductListView.get()`'s cache fallback could run.
   - **Fix:** Wrapped `PublicCatalogThrottle.allow_request()` in `try/except` to fail open on cache outage (`backend/catalog/public.py`); verified `/api/public/products/` returns `200 OK` (`13` products) with Redis down.
2. **Provider Timeout During Reconciliation:** Mocked `requests.Timeout` on `RazorpayGateway.fetch_order_payments`; `POST /api/orders/<id>/reconcile-payment/` returned `200` (`payment_view.state = NOT_PAID`, `can_pay_now = True`, `can_switch_to_cod = True`) with order & stock intact.
3. **Backup & Restore:** Local SQLite `sqlite3.Connection.backup()` restored in **`20.44 ms`**, verifying order `ORD-16A7A79A96E44C45` and its `StockMovement` by ID.
4. **Structured Logging:** `product_receipt` now logs `receipt_id`, `actor`, `count`, and `replayed` without PII/tokens.
5. **Not Run Locally (Requires Linux/Staging Host):** PostgreSQL `pg_dump`/`pg_restore`, Celery worker restart, Linux host restart, Supabase service recovery, and Tailscale interruption/reconnection.

---

## 7. Stepped Capacity Measurement (Local Django `runserver` + SQLite, `127.0.0.1:8019`)

| Workload | Concurrency | Requests | Throughput | p50 | p95 | p99 | Errors | Bottleneck |
|---|---|---|---|---|---|---|---|---|
| `catalog_read` | 10 | 40 | 84.7 req/s | 106.9 ms | 175.3 ms | 175.9 ms | 0 | — |
| `parent_orders_read` | 10 | 20 | 55.2 req/s | 154.0 ms | 262.5 ms | 262.5 ms | 0 | — |
| `catalog_read` | 25 | 100 | 85.1 req/s | 254.1 ms | 856.5 ms | 950.2 ms | 21 | DRF `120/min` anon throttle (`429`) |
| `parent_orders_read` | 25 | 50 | 51.2 req/s | 346.7 ms | 889.9 ms | 916.9 ms | 0 | Single-process Django + SQLite |
| `catalog_read` | 50 | 200 | 232.4 req/s | 65.8 ms | 551.1 ms | 557.9 ms | 200 | Throttled (`429`) |
| `parent_orders_read` | 50 | 100 | 51.6 req/s | 482.1 ms | 1790.1 ms | 1815.3 ms | 0 | Flatlined at ~51 req/s |
| `checkout_contention` | 25 | 25 | 21.0 req/s | 498.9 ms | 1152.9 ms | 1185.8 ms | 23 | SQLite write-lock contention (`2` orders placed, `0` oversell) |
| `recovery_catalog` | 5 | 20 | 253.6 req/s | 17.1 ms | 25.2 ms | 25.2 ms | 20 | Still inside 1-min throttle window |

- **Highest sustained load without errors:** `10` concurrent workers (`84.7 req/s` catalogue reads at `p95=175.3 ms`, `55.2 req/s` order reads at `p95=262.5 ms`, `0` errors).
- **Note:** Local single-process `runserver` + SQLite does **not** measure Gunicorn + PostgreSQL + Cloudflare Worker + self-hosted Supabase capacity.

---

## 8. Final Verdicts

- **Ready for a one-school COD pilot:** **BLOCKED** — All local Django/Vitest/Worker checks and the mobile COD+exchange E2E journey pass at `f1f3f55`, **but** production-equivalent staging verification is still required before inviting a school:
  1. Run disposable PostgreSQL migrations (`0017_fulfilment`, `0018_size_exchange`, `0004_exchange_stock_reasons`, `0005_stockreceipt`) and the 17 skipped PostgreSQL concurrency/lock tests (including `ProductReceiptConcurrencyTests` simultaneous two-connection race and Django↔Supabase `store_pay.stock_product_receipt` cross-backend replay/409 verification).
  2. Verify the deployed Cloudflare Worker revision + KV switches (`sb_stock_writes`, `sb_catalogue`, `sb_orders`) against self-hosted Supabase (`supabase/store_stock.sql` `stock_product_receipt`) and run the Linux/Tailscale/backup-restore rehearsal on staging.
  3. Confirm owner decisions `O2`, `O4–O7` and manual COD cash-settlement ownership.
- **Ready for an online-payment pilot:** **BLOCKED** — Verified locally only with mocked/simulated Razorpay (`override_settings`); live Razorpay test-mode checkout, webhook delivery on staging, and live keys remain **unverified**.
- **Demonstrated capacity:** **`84.7 req/s` catalogue reads (`p95=175.3 ms`) and `55.2 req/s` order reads (`p95=262.5 ms`) at `10` concurrent workers (`0` errors)** on local Django `runserver` + SQLite; first observed limits were DRF `120/min` anon throttle at `25` concurrent callers on `127.0.0.1` and SQLite write locks under `25`-way checkout contention (`0` oversell). Production-equivalent staging capacity remains **unmeasured**.
