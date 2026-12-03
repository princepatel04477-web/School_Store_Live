# Stock races and catalogue performance (`perf/stock-races-catalogue`)

**Verdict: READY TO MERGE AFTER SSL-suite.** Merge `test/trustworthy-suite` (SSL-suite) first, then rebase this branch onto it. With both sets of changes together, the full suite passes on PostgreSQL (543, 0 skipped) and SQLite (543, 27 PostgreSQL-only skipped); see section 7. On its own, this branch shares a base with SSL-suite and does not have its test-fixture fixes. Its existing two-buyer race test therefore fails here (section 2). Two of the three race cases asked for cannot be written on this base, because the features do not exist in `live` (section 5).

Executed on 2026-12-03 in this worktree. Nothing committed, pushed, merged or deployed. No real payment or SMS: checkout tests use cash on delivery, Celery runs in process, the database and Redis are throwaway local containers.

## 1. Revision and local changes

| Item | Value |
|---|---|
| Working directory | `C:\Users\rebel\OneDrive\Documents\GitHub\SSL-perf` |
| Branch | `perf/stock-races-catalogue` |
| HEAD | `2f1e421a1791c217d11e4dc5cc90e1fe6e352ece` (= `live`, PR #17) |
| Worktree state before this work | clean |

Local changes (uncommitted):

- Modified: `backend/common/cache_utils.py` (new `request_cache_key`), `backend/catalog/public.py` and `backend/common/cache_mixin.py` (use it).
- New: `backend/catalog/test_public_products_cache.py` (7 tests), `backend/orders/test_stock_races.py` (3 PostgreSQL tests), `perf/measure_public_catalogue.py`, `perf/benchmark_runner.py` (ported from `perf/read-baseline` dae3587, with fixes), `perf/results/*.json`, this report.

## 2. Base compared with SSL-suite

`git merge-base HEAD <SSL-suite HEAD>` = `2f1e421`: both branches have the same commit. SSL-suite's fixes are **uncommitted** in its own worktree, so they are not here. The one that matters for this branch:

- `common.testing.seed_sellable_stock` and `orders.test_production.ConcurrentStockCheckoutTests` seed the shared India stock row that checkout actually debits. Here, on the unchanged base, that test seeds the city row. Run on PostgreSQL it fails: both buyers get `400 "No stock balance is configured for this city's variant(s)"`, so the race is never exercised. It passes in SSL-suite in both stock modes.
- `seed_perf_orders` still has its `COPY` NOT NULL bug here (fixed in SSL-suite).

So any failure in this branch's full-suite run has to be read against that list (section 7).

## 3. CodeGraph

The index is of `C:\Users\rebel\OneDrive\Documents\GitHub\School_Store` on `perf/read-baseline` (dae3587, with uncommitted work), not of this worktree. Every finding below was checked against this worktree's own files.

| Query | Finding | Checked here |
|---|---|---|
| `public catalogue endpoint view cache key lookup get_cache_version CATALOG_CACHE_VERSION_KEY stock availability query storefront` | `versioned_cache_key` hashes the version numbers plus a caller-supplied request key, and `get_cache_version` uses `cache.add` so a concurrent bump is never overwritten. | `common/cache_utils.py` here matches the indexed one apart from line endings. `PublicProductList` (`catalog/public.py:397`) passes `request.build_absolute_uri()` as the request key, then calls `with_availability`, which runs `stock_flags(sales_stock_city(city))` on every request, hit or miss. |
| `OrderCreateSerializer.create calculate_order_pricing_and_validate stock_quantity__gte conditional update ORDER_PLACED StockMovement` | Checkout debits with a conditional `UPDATE … WHERE stock_quantity >= qty` and writes one `ORDER_PLACED` movement per line. | The indexed version debits `city_id` directly. **This branch differs**: `orders/serializers.py:536` debits `sales_stock_city(city_id)` (the India row by default), `:596-610` runs the conditional update (guard at `:600`), `:638-648` builds the `ORDER_PLACED` movement (`:645`). The race tests target this branch's code. |
| `size exchange stock reservation, packing job claim by staff, benchmark_runner database connection count` | No size-exchange reservation or packing-claim code in the index. The only connection measurement is `parent-review-2026-11-21/perf-baseline/driver.py` (`pg_connections()`). | Confirmed with `git ls-tree` over all branches: see section 5 and section 6. |

## 4. Public catalogue: `GET /api/public/products/`

**Path:** `PublicProductList.get` → School lookup (active, public) → Grade lookup → SchoolBranch check when a city is given → `versioned_cache_key("catalog:public:filtered-metadata", <request key>, catalog version, school-list version)` → on a hit, `with_availability` (one `StockBalance` query); on a miss, the product query with variants prefetched, the cursor page, `ProductCityPrice` for the page, then `cache.set(timeout=300)` and `with_availability`.

**Avoidable work found:** the request key was the full URL. The same filters in another order (`?gender=boy&school=…` versus `?school=…&gender=boy`) were a full miss.

**Change:** `common.cache_utils.request_cache_key(request)` = scheme, host and path plus the query parameters sorted by name. It is used by this view and by `VersionedListCacheMixin`, which built its key the same way. Host and every parameter are still in the key, so a cached `next` link never carries another host. Nothing else changed: stock is still read fresh, and the School, Grade and SchoolBranch checks still run before the cache, so a closed school or wrong city is refused even when the page is cached.

**Measurement** (`perf/measure_public_catalogue.py`, in-process Django test client, so view + ORM + cache + database round trips, no web server or network hop):

- Environment: Windows 11, AMD Ryzen 7 260 (8 cores, 16 threads), 23 GB. Python 3.11.9, Django 5.2.20. PostgreSQL 16.16 in Docker Desktop 29.9.2, `127.0.0.1:55433`. Cache **Redis 7** through `django_redis.cache.RedisCache` (`redis://127.0.0.1:56379/1`), as in production. `STOCK_SCOPE=india`. `DEBUG=0`.
- Fixture: `seed_data` + migrations + 180 extra products (school one 90, shared 30, school two 60) with 6 sizes each: **208 products, 1,180 variants** in total. 40 city-B price overrides; India stock rows for every fixture variant. The measured request (school one, city B, Class 5, boy) matches **112 products in 5 pages** of 25.
- 40 samples per row. "Cold" clears the cache before each request. "Reordered" clears it, warms the canonical order, then requests one of the 23 other orders of the same 4 parameters.

| Request | Before: queries | Before: p50 / p95 ms | After: queries | After: p50 / p95 ms |
|---|---|---|---|---|
| Cold | 7 | 93.2 / 107.4 | 7 | 79.9 / 90.2 |
| Warm, same URL | 4 | 43.8 / 53.4 | 4 | 38.9 / 44.2 |
| **Same filters, other order** | **7 (miss)** | **91.4 / 118.1** | **4 (hit)** | **35.9 / 44.3** |
| Page 2 via `next`, warm | 4 | 38.5 / 48.2 | 4 | 27.7 / 30.9 |

Only the reordered row is caused by the change; the code for the other rows did not change, so their differences show the noise between runs on this laptop (about 10 to 25%). The 4 queries on a warm request are School, Grade, SchoolBranch and stock. All four are deliberate: stock must be fresh, and the other three are primary-key lookups that keep a deactivated school or a wrong city refused on a cache hit. Raw output: `perf/results/catalogue-before-redis.json`, `catalogue-after-redis.json` (includes the warm SQL).

**Checks** (`catalog/test_public_products_cache.py`, 7 tests, pass on SQLite and PostgreSQL):

| Behaviour | Test |
|---|---|
| Same filters in another order: same query count as a warm hit, same body | `test_same_filters_in_another_order_reuse_the_cached_page` (fails with `7 != 4` when the old key is put back) |
| City price only in its city, and a city-B page never leaks into city A (with and without `city=`) | `test_city_price_applies_only_in_its_city` |
| Stock read fresh on a cache hit (sold out after warming shows `OUT_OF_STOCK`) | `test_stock_is_read_fresh_on_a_cache_hit` |
| Only this school's and shared products; a school closed or taken off the public store after warming gets 400 | `test_only_this_schools_products_and_closed_schools_are_refused_when_cached` |
| A city the school doesn't serve is refused even when the page is cached | `test_wrong_city_is_refused_even_when_the_page_is_cached` |
| `next` links walk all 30 products once, from either parameter order; `previous` is set on page 2 | `test_next_links_walk_every_product_once_from_any_parameter_order` |
| Price change, city-price change, new size and product switched off all reach a cached page | `test_catalogue_changes_reach_a_cached_page` |

Not changed but worth knowing: the view caches for a fixed 300 s and ignores `CATALOG_CACHE_TTL` (60 s in settings). Invalidation is by version bump on save, so this only matters for writes that skip `save()` (bulk `update()`), which the code paths checked here do not use.

## 5. Stock races

**Existing PostgreSQL race tests, run first on this base:**

| Test | Result |
|---|---|
| `orders.test_production.ConcurrentStockCheckoutTests.test_atomic_stock_decrement_preventing_oversell` | **FAIL**: both buyers refused with "No stock balance is configured" (fixture seeds the wrong row; fixed in SSL-suite, section 2) |
| `orders.test_razorpay_checkout.ExpiryAndRaceTests` 23 to 27 | 5 pass |

The existing two-buyer test (even as fixed in SSL-suite) starts two threads with no synchronisation. If buyer A commits before buyer B starts, it passes without any contention, and it does not check who won, what the loser was told, or that the loser left no order.

**New: `orders/test_stock_races.py` (PostgreSQL only, `TransactionTestCase`).** Each buyer is a real `POST /api/orders/` in its own thread, so each has its own database connection. Buyer A is paused inside its transaction after the stock `UPDATE` (a hook on `StockMovement.objects.bulk_create`, which runs straight after the debit), so it holds the row lock. Buyer B is started only then. The test waits until `pg_stat_activity` shows B blocked on a lock in `UPDATE "inventory_stockbalance"` before letting A continue. The interleaving is fixed, not timing-dependent.

| Test | Asserts | Result |
|---|---|---|
| `test_second_buyer_waits_then_is_refused_shared_india_stock` | A 201, B 400 "Insufficient stock for SKU RACE-SHIRT-28"; India row 0; B has no order; exactly one `ORDER_PLACED` movement, `-1`, on A's order and the India row; ledger sums to the balance | Pass |
| `test_second_buyer_waits_then_is_refused_city_stock` | Same with `INDIA_STOCK=False` against the city row | Pass |
| `test_waiting_buyer_gets_the_shirt_when_the_first_checkout_fails` | A fails after taking the stock (500), its transaction rolls back, B's waiting `UPDATE` then succeeds: B 201, stock 0, A has no order, one movement on B's order | Pass |

Ran 3 times in a row: 3/3 each time. Mutation check: removing `stock_quantity__gte=quantity` from checkout makes both refusal tests fail (`500 != 400`: the database's non-negative check catches the oversell, but not cleanly). `serializers.py` was restored.

**Not covered: blocked because the features are not on this base.**

| Case | Where the code is | State |
|---|---|---|
| Checkout against a size exchange for the last shirt | `backend/orders/exchange.py` (with `select_for_update` reservations) on `feat/day4-size-exchange` and `integration/day3-day4-live` 76b3de0, old repo only | Not in `live`. No test possible here. |
| Two staff claiming one packing job | `OrderPacking` (migration `0017_shipment_shipmentcorrection_orderpacking_and_more`) on `origin/day3-on-latest` c280b25. Its `orders/test_fulfilment.py:879` already has a two-thread claim test. | Not in `live`. Not run. |

`OrderItemExchange` on this base is only a staff record of a past exchange; it reserves no stock.

## 6. `perf/benchmark_runner.py`

Not on this branch. The only copy is `perf/read-baseline` (dae3587). Problems found there:

1. **Database connections hard-coded** (line 290): `1 if "sqlite" in DJANGO_SETTINGS_MODULE else 2`. Never measured.
2. School and city UUIDs hard-coded (lines 125 to 133). They only exist in one seeded database; anywhere else every product request is a 400 and counted as an error.
3. "Server" CPU and memory tracked `os.getpid()`, the generator itself.
4. `--embedded-server` was `store_true` with `default=True`, so it could not be turned off, and generator and server shared one Python process.
5. "catalog-cold" clears the cache once at the start, so after the first second it is warm. (Not changed; read the cold row as "starts cold".)
6. The k6-style summary takes percentiles of per-step percentiles, which is not a real p95. (Not changed; use the per-step figures.)

Ported here with 1 to 4 fixed: connections sampled once a second from `pg_stat_activity` (client backends on the benchmark database, excluding the sampler; "unavailable" when not PostgreSQL); targets read from the database at start; `--no-embedded-server` and `--server-pid`; `--out`.

**Measured run.** Server: waitress 3.0.2, 16 threads, one process (PID tracked separately), `DEBUG=0`, DB pool on (max 10), HTTPS redirect off as behind a TLS proxy, public catalogue rate limit raised. Same machine, database and Redis as section 4, with the section 4 change in place. Workload: the runner's catalogue mix (25% schools, 15% states, 15% cities, 15% branches, 10% grades, 20% products for 5 schools × 5 classes × 2 genders), each virtual user pausing 10 to 50 ms between requests. 5 s warm-up, 20 s measured per step. Generator on the same machine.

| Scenario | VUs | Requests | Throughput (req/s) | p50 ms | p95 ms | p99 ms | Errors | DB connections peak / mean |
|---|---|---|---|---|---|---|---|---|
| warm | 1 | 285 | 14.2 | 24.1 | 83.2 | 96.7 | 0% | 3 / 2.9 |
| warm | 10 | 818 | **40.7** | 157.6 | 484.7 | 692.7 | 0% | 5 / 4.7 |
| warm | 25 | 738 | 35.9 | 492.3 | 1,555.3 | 2,396.9 | 0% | 7 / 7.0 |
| warm | 50 | 692 | 32.7 | 1,059.3 | 3,679.6 | 5,533.1 | 0% | 8 / 8.0 |
| cold start | 1 | 276 | 13.8 | 25.0 | 89.1 | 100.2 | 0% | 8 / 8.0 |
| cold start | 10 | 820 | **40.6** | 159.8 | 478.2 | 631.0 | 0% | 8 / 8.0 |
| cold start | 25 | 685 | 33.1 | 535.4 | 1,662.3 | 2,406.2 | 0% | 8 / 8.0 |
| cold start | 50 | 578 | 27.0 | 1,277.1 | 4,548.2 | 6,896.8 | 0% | 9 / 9.0 |

Both runs stopped at 50 VUs on the runner's own rule (p95 > 2,000 ms). Throughput peaks near 40 req/s at 10 VUs and falls after that, while server CPU stays around 2% of 16 threads (about one third of one core) and connections stay below the pool's 10. So this setup is not CPU-bound and not short of connections. The cause was not isolated. Likely suspects are database round trips through Docker Desktop's port forwarding and waitress's single process on Windows. **These numbers describe this laptop, not production**: Linux, gunicorn workers, and the real database are different. The parent-orders scenario was not run, because `seed_perf_parents` (which makes its sign-in tokens) is not on this branch. Raw output: `perf/results/load-catalog-warm.json`, `load-catalog-cold.json`.

## 7. Tests run

| Run | Ran | Result |
|---|---|---|
| `catalog.test_public_products_cache` (SQLite) | 7 | OK |
| same, with the old cache key put back | 7 | 1 failure (expected) |
| `orders.test_stock_races` (PostgreSQL) × 3 | 3 | OK each time |
| same, with the stock guard removed | 3 | 2 failures (expected) |
| Existing race tests (PostgreSQL) | 6 | 1 failure (base fixture bug, section 2) |
| Full suite, SQLite | - | **Not completed.** Stopped part-way by Claude Code because the machine ran critically low on memory (both full runs were in parallel). Before it stopped: about 140 tests done, failures only in files SSL-suite already fixes (`catalog.test_kv_photos`, `catalog.tests` checkout fixtures, `orders.test_fit_logging`, `orders.test_fit_retention`, `orders.test_customisation`) |
| Full suite, PostgreSQL | - | **Not completed**, same reason, about 90 tests done, same pattern |
| `catalog.tests.StudentCatalogueTests.test_stock_flags_are_fresh_even_when_catalogue_is_cached` (the one partial-run failure that touches caching), this branch and untouched `2f1e421` | 1 + 1 | Fails identically in both (`'OUT_OF_STOCK' != 'IN_STOCK'`: the base fixture seeds the city row, checkout reads the India row). Not caused by this branch; passes in SSL-suite |

**Rerun, as after a rebase (2026-12-03, on request).** SSL-suite's changes are uncommitted, so a real rebase was not possible. A temporary detached checkout of `2f1e421` got SSL-suite's working-tree diff and new test files, then this branch's diff and new test files. Both applied cleanly with no overlapping files, and every changed file was compared with its source. The suites were run one at a time (clean environment with `kombu<5.7`, fresh PostgreSQL 16.16 container on `127.0.0.1:55433`):

| Full suite, SSL-suite + this branch | Ran | Result | Skipped |
|---|---|---|---|
| PostgreSQL 16 | 543 | **OK**, 0 failures, 0 errors | 0 |
| SQLite | 543 | **OK**, 0 failures, 0 errors | 27 (SSL-suite's 24 + the 3 new race tests, all PostgreSQL-only) |

543 = SSL-suite's 533 + 7 catalogue tests + 3 race tests.

Commands (Git Bash, from `backend/`, `$V` = a clean environment from `requirements.txt` plus `kombu<5.7` as in SSL-suite, and `httpx` for the runner):

```bash
# PostgreSQL tests
export USE_POSTGRES_FOR_TESTS=1 POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=55433 POSTGRES_USER=postgres POSTGRES_PASSWORD=localtest POSTGRES_DB=perfsuite
$V/python manage.py test orders.test_stock_races orders.test_production.ConcurrentStockCheckoutTests orders.test_razorpay_checkout.ExpiryAndRaceTests --noinput -v 2
# Catalogue measurement (database perf_measure, Redis cache)
export POSTGRES_DB=perf_measure REDIS_URL=redis://127.0.0.1:56379 CELERY_TASK_ALWAYS_EAGER=1 DJANGO_DEBUG=0; unset USE_POSTGRES_FOR_TESTS
$V/python manage.py migrate --noinput
$V/python ../perf/measure_public_catalogue.py --setup
$V/python ../perf/measure_public_catalogue.py --label after-redis --out ../perf/results/catalogue-after-redis.json
# Load run
SECURE_SSL_REDIRECT=0 PUBLIC_CATALOG_RATE=1000000/min USE_DB_POOL=1 $V/waitress-serve --listen=127.0.0.1:8765 --threads=16 config.wsgi:application &
USE_DB_POOL=0 $V/python ../perf/benchmark_runner.py --no-embedded-server --base-url http://127.0.0.1:8765/api --server-pid <python PID> --scenario catalog-warm --steps 1,10,25,50 --step-duration 20 --warmup-duration 5 --out ../perf/results/load-catalog-warm.json
```

## 8. Not verified for a one-million-user rollout

- **Load on production-like hosting.** All numbers above come from one Windows laptop with the database in Docker Desktop. Nothing here measures the store server, Supabase/Neon, Cloudflare Workers or the network between them. The Supabase catalogue path (live since 2026-11-28 behind the Worker) was not measured at all.
- **Checkout under load.** Only two-buyer races were run. Many buyers on one hot shirt row (lock queue length, timeouts, pool exhaustion while waiting) were not.
- **Connection limits.** The default pool is 10 per process and the settings comment budgets 48 connections. A rush needs a measured ceiling against the real database's `max_connections` and its pooler.
- **Size exchange and packing claims**: not in `live` (section 5).
- **Parent order reads** under load: not run (section 6).
- **Cache under eviction and Redis failure.** The view falls back to the database when Redis errors, but that fallback was not load-tested.
- **Throttling.** The public catalogue limit (`120/min` per IP) was raised for the load test. Many parents behind one school or carrier NAT address could hit it in a real rush.
- **Payments and SMS** were not exercised (simulated or cash only, by instruction).
