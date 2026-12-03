# Backend Test Suite Reliability Report (`test/trustworthy-suite`)

**Verdict: READY TO MERGE** (once the changes are committed)

The full Django suite passes on both databases:

- **SQLite:** 533 tests, 0 failures. 24 are skipped because they need PostgreSQL.
- **PostgreSQL 16:** 533 tests, 0 failures, 0 skipped. This includes both simultaneous-buyer tests.

Frontend Vitest (209/209), the worker route test (1/1) and the migration check are clean.

The owner decided two things on 2026-12-03:

- The KV photos stay portrait, and the test was updated to match (section 8).
- The `seed_perf_orders` benchmark tool bug is fixed on this branch (section 9, F1).

The `requirements.txt` dependency gap (F2 in section 9) is fixed by pinning `kombu<5.7`. The earlier `packaging>=23.0` line was not enough: with it, queuing a job on a fresh install still failed, because kombu 5.7 also needs redis-py 6.4 and the file pins `redis<6.0`. The pin was verified in two clean installs, and both full suites were rerun in the second one (section 10).

## 1. What was tested

| Item | Value |
|---|---|
| Working directory | `C:\Users\rebel\OneDrive\Documents\GitHub\SSL-suite` |
| Git root | `C:/Users/rebel/OneDrive/Documents/GitHub/SSL-suite` |
| Branch | `test/trustworthy-suite` |
| Commit (HEAD) | `2f1e421a1791c217d11e4dc5cc90e1fe6e352ece` (same as `live`) |
| Staged changes | none |
| Production files changed | `requirements.txt`: `kombu<5.7` (F2). `backend/common/management/commands/seed_perf_orders.py`: the load-test tool now writes the three NOT NULL columns its PostgreSQL `COPY` left out (F1). `backend/catalog/kv_photos.py`: comment only. No change to checkout, stock, OTP or payment code. |

Uncommitted changes that were tested (everything else is a test, a test helper, or this report):

- Modified: `requirements.txt` (`kombu<5.7`, F2), `backend/common/management/commands/seed_perf_orders.py` (F1 fix), `backend/catalog/kv_photos.py` (comment only), `backend/catalog/test_kv_photos.py`, `backend/catalog/tests.py`, `backend/common/testing.py`, `backend/common/tests.py`, `backend/inventory/tests.py`, `backend/orders/test_customisation.py`, `backend/orders/test_fit_logging.py`, `backend/orders/test_fit_retention.py`, `backend/orders/test_payment_method.py`, `backend/orders/test_production.py`, `backend/orders/test_razorpay_checkout.py`, `frontend/src/services/placeOrder.test.ts`
- New: `backend/accounts/test_otp_verify.py`, `backend/common/test_environment.py`, `backend/orders/test_checkout_guarantees.py`, `docs/reports/SUITE_REPORT.md`

## 2. Environment

- Python 3.11.9 in a new `.venv` built from `requirements.txt` (Django 5.2.20, razorpay installed). `packaging` was added to this local `.venv` only. See finding F2.
- Node v24.18.0, `npm ci` in `frontend/`.
- **SQLite runs:** with `test` in the command, settings use a local SQLite test database, the in-memory `LocMemCache`, placeholder Razorpay test keys and in-process Celery. `DATABASE_URL`, `POSTGRES_*`, `REDIS_URL`, `SMS_PROVIDER` and `RAZORPAY_*` were all unset. OTP tests set `SMS_PROVIDER="console"`. The one MSG91 test mocks `urllib.request.urlopen`, so no SMS is sent and no payment provider is called.
- **PostgreSQL runs:** a throwaway local Docker container, `postgres:16` (PostgreSQL 16.16), bound to `127.0.0.1:55432`. Nothing connected to the store server, Supabase, Coolify or any Worker.
- No deploys, no pushes, no commits.
- CodeGraph only indexes the old `School_Store` checkout, not SSL-suite, so every path in this report was checked by searching SSL-suite directly.

## 3. Commands (PowerShell, from the worktree)

```powershell
Remove-Item Env:DATABASE_URL, Env:POSTGRES_HOST, Env:REDIS_URL, Env:USE_POSTGRES_FOR_TESTS, Env:SMS_PROVIDER, Env:RAZORPAY_KEY_ID, Env:RAZORPAY_KEY_SECRET -ErrorAction SilentlyContinue
cd backend
# Focused suites
..\.venv\Scripts\python manage.py test orders.test_checkout_guarantees orders.test_razorpay_checkout orders.test_fit_logging orders.test_fit_retention orders.test_payment_method orders.test_customisation inventory.tests catalog.tests accounts schools.tests.RosterPhoneLinkingTests common.test_environment --noinput -v 2
# Original OTP tests: temporary copy from 76b3de0, deleted after the run
git -C ..\..\School_Store show 76b3de0:backend/accounts/test_otp_login.py > accounts\test_otp_login_original_tmp.py
..\.venv\Scripts\python manage.py test accounts.test_otp_login_original_tmp --noinput -v 2
Remove-Item accounts\test_otp_login_original_tmp.py
# Full suite, SQLite
..\.venv\Scripts\python manage.py test --noinput -v 2
# Migration drift
..\.venv\Scripts\python manage.py makemigrations --check --dry-run
# Full suite, PostgreSQL (throwaway container)
docker run -d --name ssl-suite-pg -e POSTGRES_PASSWORD=localtest -e POSTGRES_DB=schoolstore_test -p 127.0.0.1:55432:5432 postgres:16
$env:USE_POSTGRES_FOR_TESTS='1'; $env:POSTGRES_HOST='127.0.0.1'; $env:POSTGRES_PORT='55432'; $env:POSTGRES_USER='postgres'; $env:POSTGRES_PASSWORD='localtest'; $env:POSTGRES_DB='schoolstore_test'
..\.venv\Scripts\python manage.py test --noinput -v 2
cd ..\frontend
npx vitest run
node --test worker/routes.test.mjs
```

## 4. Results

Final numbers, after the fixes in section 6:

| Check | Ran | Passed | Failed | Errors | Skipped |
|---|---|---|---|---|---|
| Focused Django suites (SQLite) | 166 | 161 | 0 | 0 | 5 (need PostgreSQL) |
| Original OTP tests from `76b3de0` (SQLite) | 10 | 5 | 1 | 4 | 0 |
| Full Django suite, SQLite | 533 | 509 | 0 | 0 | 24 (need PostgreSQL) |
| Full Django suite, PostgreSQL 16 | 533 | 533 | 0 | 0 | 0 |
| `makemigrations --check --dry-run` | - | "No changes detected" | - | - | - |
| Frontend Vitest | 209 (31 files) | 209 | 0 | 0 | 0 |
| `node --test worker/routes.test.mjs` | 1 | 1 | 0 | 0 | 0 |

For comparison, the earlier baseline of `2f1e421` before these fixes, run in an older environment that had `packaging`: 515 ran, 34 failed, 1 error, 23 skipped.

The first runs in this session, before my fixes, were:

| Run | Ran | Failed | Errors | Skipped | Cause |
|---|---|---|---|---|---|
| Focused | 165 | 1 | 75 | 5 | The defects in section 6 |
| Full SQLite | 532 | 1 | 40 | 23 | Missing `packaging` (F2) |
| Full PostgreSQL | 532 | 4 | 45 | 0 | Missing `packaging` (F2) and the fixture defects in section 6 |

## 5. Outcomes checked

**Order path.** `POST /api/orders/` runs through `OrderViewSet.create` (`orders/views.py:104`), which copies the `Idempotency-Key` header into `idempotency_key`. It then runs `OrderCreateSerializer.validate_student` and `validate`, then `create` (`orders/serializers.py:528`). Inside `create`, in order:

1. Look up an existing order by key. If another account placed it, return 403.
2. `calculate_order_pricing_and_validate`: no stock row gives a 400, insufficient stock gives a 400, then the city price is applied.
3. A changed total gives `PriceChanged` (409).
4. Insert the order in a savepoint.
5. Run the conditional `UPDATE stock_quantity >= qty`.
6. Write one `ORDER_PLACED` stock movement per line.

The stock row comes from `sales_stock_city()` (`inventory/services.py:28`). It is the shared India row (`INDIA_STOCK_ID`) when `STOCK_SCOPE=india`, which is the default, and the city's own row otherwise.

**Fixtures seed the row checkout reads, in both modes.** `common.testing.seed_sellable_stock` writes to `sales_stock_city(city)` and creates the India city row when needed. City mode is covered by `inventory.tests.CityStockTests`, which sets `INDIA_STOCK=False`, and by the new city-mode race test. India mode is covered by every other checkout test. `test_cash_checkout_uses_shared_stock_when_razorpay_is_unavailable` asserts that the India row goes down by exactly the order quantity and that the city row is untouched.

| Required outcome | Test | Result |
|---|---|---|
| Price changes after the quote: 409 with the new quote. No order, line item, stock change or sale movement. | `orders.test_checkout_guarantees` `test_1_…` (checks `code=price_changed`, `quote.total_paise=52000`, and that Order, OrderItem, StockMovement counts and the balance are unchanged) | Pass (SQLite and PostgreSQL) |
| Same key retried in the request body: same order id, one order, one debit. | `test_2a_…` | Pass |
| Same key retried in the `Idempotency-Key` header: same order id, one order, one debit. | `test_2b_…` | Pass |
| Another parent reuses the key: refused, learns nothing. | `test_2a` and `test_2b`. The other parent sends the key for their **own** child, so the request reaches the key check instead of failing the "own children" check first. It gets 403 "That idempotency key belongs to another account." The reply contains no order id, order number or child name. Still one order, and stock still down by exactly 1. | Pass |
| A size sells out: rejected, counts unchanged, phone shows the sold-out message. | `test_3_…`: 400 with `items: ["Insufficient stock for SKU …"]`, Order and StockMovement counts unchanged, balance unchanged. Vitest `placeOrder.test.ts`: that exact DRF shape maps to `err.soldOut` ("One of your items has just run out. Please remove it from your bag and try again."). | Pass |
| Two buyers at once, one unit left (shared India stock) | `orders.test_production.ConcurrentStockCheckoutTests.test_atomic_stock_decrement_preventing_oversell`: two threads, separate database connections. Exactly one 201, one refusal, balance 0, one `ORDER_PLACED` movement. | **Pass on PostgreSQL 16** |
| Two buyers at once, one unit left (city stock) | `…_city_stock` (new, `INDIA_STOCK=False`) | **Pass on PostgreSQL 16** |
| Razorpay expiry and capture races | `orders.test_razorpay_checkout.ExpiryAndRaceTests` 24–27 | Pass on PostgreSQL (skipped on SQLite) |

What this does and does not prove about simultaneous buyers: the PostgreSQL run shows that two simultaneous checkouts for the last unit cannot both succeed, in either stock mode. SQLite results cover single-process behaviour only. Load at the scale of a school-opening rush is not covered here; that is Prompt B's load test.

## 6. Defects fixed in this session (all test-side)

1. **`common/testing.py` `seed_sellable_stock`.** In India mode it wrote stock to `INDIA_STOCK_ID` without creating that City row. The India row only exists once `inventory.services.india_stock_city()` creates it, normally from the Boss stock screen. Every test that used the helper failed Django's foreign-key check (about 70 errors). The helper now calls `india_stock_city()` first.
2. **`orders/test_checkout_guarantees.py`.** It used `Order.PaymentMethod.COD`, which doesn't exist; the real name is `CASH_ON_DELIVERY`. It also used `Student.Gender.BOY`; the real name is `MALE`. And in the other-parent case, the request was refused by the "own children" check before it reached the key check, so it never tested key privacy. That case now uses the other parent's own child, and asserts that nothing from the first order appears in the reply.
3. **`accounts/test_otp_verify.py`.** `override_settings(REST_FRAMEWORK=…)` does not change DRF throttle rates, because DRF copies them onto the throttle class at import. So `test_b` (seven requests) was cut off with a 429. The ineffective override is removed. Only `test_b` now raises the OTP rate, by patching `OTPRateThrottle.THROTTLE_RATES`, because it tests the code-burn limit, not the rate limit. A new `test_h` checks that the real limit is `5/min` and that the 6th request gets a 429. Nothing else in the branch tested the OTP rate limit.
4. **`orders/test_production.py` `ConcurrentStockCheckoutTests`.** It seeded the city row while checkout debits the India row. Both buyers got "No stock balance is configured", so the race was never exercised. This only shows on PostgreSQL, because the test is skipped on SQLite. It now seeds with `seed_sellable_stock`, checks the seeded row reaches 0 with exactly one `ORDER_PLACED` movement, and runs in both stock modes.
5. **`common/tests.py` `test_all_models_use_uuid_v4_primary_keys`** (PostgreSQL only). It expected `seed_data` to leave a `DailySalesSummary` row. Sales rollups deliberately skip sample orders (`analytics.services.SAMPLE_ORDER_PREFIXES`: `ORD-SEED-`, `ORD-PERF-`, `DEMO`), so none is created. The test now asserts the table is empty and checks the UUID v4 default on a new instance instead.
6. **`frontend/src/services/placeOrder.test.ts`.** The sold-out test now uses DRF's real error shape, `items: [ "…" ]`, rather than a plain string.
7. **`catalog/test_kv_photos.py` `test_every_photo_is_shipped_at_the_right_size`.** The owner decided the photos stay portrait. Every photo in `KV_PHOTOS` must now be 1024×1536, and replaced photos must also have a 400×600 card file. Each photo runs in its own `subTest`, so a future mismatch lists every bad photo instead of stopping at the first. The plain photos in `products/plain/` are unchanged and stay square (1000 and 400 px).

**Diff review:**
- Production code: only the `seed_perf_orders` load-test tool fix (F1, approved by the owner) and one comment in `catalog/kv_photos.py`. No change to checkout, stock, OTP or payment code.
- No new `skip` or `expectedFailure`.
- The only new mock is the rate-limit patch in `test_b` above.
- The added Razorpay settings overrides only supply test keys. They don't mock `is_usable()`, and `common.test_environment` checks the real gateway check with the real SDK.
- One assertion was changed, in the India-mode test in `test_razorpay_checkout`. It now checks the India row going down by the order quantity and the city row staying at 10, which is stricter than before.

## 7. OTP: original tests compared with the new contract

**What the API does:**
- `POST /api/auth/otp/verify/` returns **400 with `detail` only** (no `code` field) for a wrong code, an expired code, a code used up after 5 wrong tries, and a replaced code.
- A sixth OTP request within a minute returns 429.
- `POST /api/auth/otp/send/` returns 503 `sms_unavailable` when SMS isn't set up and 502 `sms_failed` when the provider refuses.
- A phone number that belongs to staff gets a **separate** parent account. The staff account's role and password are not changed.

**What the phone shows** (`ParentSignInSheet.tsx:170-172`):
- Any 400 from verify shows `signin.wrongOtp`: "That OTP is wrong or old. Try again." (also in Gujarati and Hindi).
- A 429 shows `signin.tooMany`.
- Anything else shows `signin.verifyFailed`.
- On send, `sms_unavailable` shows `signin.smsOff` and `sms_failed` shows `signin.smsFailed`.

The phone never reads a `code` on verify. So a parent with a wrong, expired or already-used code sees one message and requests a new code. That is the intended behaviour: it doesn't tell anyone which numbers are registered or belong to staff.

| Suite | Result | Agrees with the phone? |
|---|---|---|
| New `accounts.test_otp_verify` (a–h) | 8/8 pass | Yes |
| Original `test_otp_login.py` from `76b3de0` | 5 pass: new parent, returning parent, SMS off (503), MSG91 refusal (502, mocked), send rate limit. 4 errors with `KeyError: 'code'`: they expect `otp_wrong` and `otp_expired` codes the API doesn't send. 1 failure: it expects a 400 `staff_account` for a staff number, and the API returns 200 with a new parent account. | Only the 5 passing cases agree. The other 5 describe a contract that was never shipped on `live`. The phone doesn't use the `code` they expect, and `staff_account` would reveal that a number belongs to staff. |

The original file is from the retired repo and is **not** part of this branch. It was copied in for this run and deleted afterwards. I recommend not bringing it back: the new contract tests replace it.

## 8. Portrait KV photo (owner decision, reported separately)

`catalog.test_kv_photos.KvPhotosTests.test_every_photo_is_shipped_at_the_right_size` failed on both databases, before the decision below, with `1024 != 1536 : kv-boys-1-5-shirt-summer.webp`.

That message names only the first photo, because the test stops at its first failed assertion. Checking every entry in `catalog.kv_photos.KV_PHOTOS` without stopping shows that **all 25 photos fail**:

- Every photo is 1024×1536 (portrait, 2:3).
- The 17 photos marked `replaced` should be 1000×1000 with 400×400 thumbnails. Their thumbnails are 400×600.
- The 8 photos marked `kept` should be square.

The set is consistently portrait, and the shop's photo viewer uses `object-fit: contain`, so portrait looks like a deliberate format change that the test was never updated for.

On 2026-12-03 the owner first chose "make it square", based on my earlier wrong statement that only one photo was portrait. Squaring in code was tried in a preview only (scratchpad, no repo file changed):

- Padding leaves visible flat bands beside the lit backdrop.
- Centre-cropping cuts off the head and shoes.

**Decision (owner, 2026-12-03): keep the photos portrait and fix the test.** No photo was changed. The test now expects 1024×1536 photos with 400×600 card files (section 6, item 7). It passes on SQLite and PostgreSQL, and `catalog.test_portal_api` also passes (28/28 together). The portal's own photo upload, which makes square 900 px files, is a separate feature and was not touched.

## 9. Remaining findings

1. **Settled: the KV photos stay portrait,** and the test now expects portrait (section 8).
2. **F1. Fixed on this branch (owner decision, 2026-12-03): the benchmark seeding tool failed on PostgreSQL.**
   - **Symptom:** `common.tests.FoundationAndDataModelTests.test_perf_orders_generator_command` failed with `NotNullViolation: null value in column "cancel_reason"`.
   - **Cause:** in `backend/common/management/commands/seed_perf_orders.py`, the PostgreSQL `COPY` column lists left out NOT NULL text columns. PostgreSQL `COPY` doesn't apply Django field defaults, so those columns got NULL.
   - **Full scope:** I compared both models with the `COPY` lists. Besides `orders_order.cancel_reason`, it also missed `orders_orderitem.fit_model_version` and `fit_feedback`, which would have failed straight after.
   - **Fix:** all three are added to the column lists with `""`, their Django default.
   - **Result:** the test passes on PostgreSQL. It needs at least 100 perf orders, and the line-item `COPY` in the same batch would raise if a column were still missing. The tool is load-test tooling only and doesn't affect checkout. Prompt B's benchmark harness can now use it.
3. **F2. Fixed: `requirements.txt` gave a broken Celery Redis setup on a fresh install.** The `packaging>=23.0` line that section 9 described (added at 15:14 as an interim edit by the second pass in section 10) fixed the import but not the queue path, and was replaced. See section 10 for the runs.
   - **Cause:** `celery>=5.3` installs celery 5.7.0, which requires kombu 5.7.0. kombu 5.7's Redis transport needs two things it only declares under its optional `redis` extra (`redis<9.0.0,>=6.4.0` and `packaging==26.3`), which nothing in this file asks for: the `packaging` module, and redis-py 6.1 or later at run time (`kombu/transport/redis.py:2071`). `requirements.txt` pins `redis>=5.0,<6.0`, so `pip check` reports nothing.
   - **Effect, reproduced:** in a brand-new environment, queuing `analytics.refresh_daily_sales_summary` with a real Redis broker raised `ModuleNotFoundError: No module named 'packaging'`, and nothing reached the queue. With `packaging` added, the same call raised `kombu.exceptions.VersionMismatch: Redis transport requires redis-py versions 6.1.0 or later. You have 5.3.1`. Size-chart import, student bulk import, exports, tailor sheets and order push notifications all queue this way, so a server built fresh from `live` cannot queue any of them.
   - **Fix (smallest change):** `kombu<5.7` replaces the `packaging` line. pip then resolves celery 5.6.3, kombu 5.6.2, redis 5.3.1. Raising the redis pin to 6.4+ instead would also change the Django cache client, so it was not chosen here.
   - **Verified:** in a second brand-new environment the same call queued the task (`LLEN celery` = 1, task `analytics.refresh_daily_sales_summary`), `pip check` is clean, and both full suites pass in that environment (section 10).
4. **Nothing is committed yet.** All the changes in section 1 are uncommitted in this worktree.

**What still prevents merging:** only committing the changes, including `requirements.txt`. Owner check before the next server build: the store server's installed celery/kombu/redis versions were not inspected (this review did not touch the server).

## 10. Second pass (2026-12-03, 15:00 to 16:00, separate session)

Done in this worktree, after sections 1 to 9 were written. Nothing committed, pushed or deployed.

**Revision and local changes tested:** HEAD `2f1e421a1791c217d11e4dc5cc90e1fe6e352ece`, with the uncommitted changes listed in section 1. In this pass: `requirements.txt` (`kombu<5.7`) and the stronger `test_perf_orders_generator_command` in `backend/common/tests.py`.

**CodeGraph.** The index covers `School_Store` (`perf/read-baseline`, dae3587), not this worktree, so each finding was checked against SSL-suite's own files.
- Query `seed_perf_orders Command handle COPY orders_order orders_orderitem test_perf_orders_generator_command`: returned `handle` and the test. Finding: the test only asserted `count >= 100`, so a value written into the wrong column would still pass.
- Column check (by script, SSL-suite models): orders get 24 values for 24 columns, line items 16 for 16, in the same order. Every NOT NULL column is listed. The 10 left out (`branch_id`, `hold_expires_at`, `payment_checked_at`, `payment_check_ok`, `payment_check_failed_since`, `fit_height_cm`, `fit_weight_kg`, `fit_shoulder_cm`, `fit_shoulder_confidence`, `fit_feedback_answered_at`) are all nullable.

**Test change.** `test_perf_orders_generator_command` now reads each generated order back and checks every copied column against where its value came from: school and city match the student, `student_class`, payer = placer, role, `ONLINE`, `cancel_reason=""`, subtotal = total = price × quantity, the line's category, price and cost come from its product, the product belongs to the student's school or is shared, and the fit fields are empty. Mutation check: swapping `unit_price_snapshot` and `unit_cost_snapshot` in the `COPY` list makes it fail (`850.00 != 1350.00`). The file was restored afterwards.

**Environment.** Python 3.11.9. PostgreSQL 16.16 in a new throwaway container `ssl-claude-pg` on `127.0.0.1:55433`; the other session's `ssl-suite-pg` was not used. Redis 7 in a throwaway container `ssl-claude-redis` on `127.0.0.1:56379` (queue check only). Clean environments were built in the session scratchpad with `py -3.11 -m venv` and `pip install --no-cache-dir -r requirements.txt`. Tests ran with LocMemCache and in-process Celery, as in section 2.

| Check | Environment | Ran | Result | Skipped |
|---|---|---|---|---|
| `Django connection vendor` (settings loaded with `test` in argv, `USE_POSTGRES_FOR_TESTS=1`) | `.venv` | - | `postgresql`, PostgreSQL 16.16, LocMemCache, eager Celery | - |
| `test_perf_orders_generator_command` (before strengthening) | `.venv`, PostgreSQL | 1 | OK | 0 |
| `test_perf_orders_generator_command` (strengthened) | `.venv`, PostgreSQL | 1 | OK | 0 |
| Full suite | `.venv` (kombu 5.7 + packaging), PostgreSQL | 533 | OK, 0 failures, 0 errors | 0 |
| Queue a task through Redis | clean install 1 (no fix: celery 5.7.0, kombu 5.7.0) | - | `No module named 'packaging'` | - |
| Queue a task through Redis | clean install 2 (`packaging>=23.0`) | - | `VersionMismatch … redis-py 6.1.0 or later. You have 5.3.1` | - |
| Queue a task through Redis | clean install 3 (`kombu<5.7`: celery 5.6.3, kombu 5.6.2, redis 5.3.1) | - | queued, `LLEN celery` = 1 | - |
| `pip check` | clean install 3 | - | No broken requirements | - |
| `makemigrations --check --dry-run` | clean install 3, SQLite and PostgreSQL settings | - | No changes detected (both) | - |
| Full suite | clean install 3, SQLite | 533 | OK | 24 (need PostgreSQL) |
| Full suite | clean install 3, PostgreSQL | 533 | OK, 0 failures, 0 errors | 0 |

Commands (Git Bash, from `backend/`; `$V` is the clean environment's `Scripts` folder):

```bash
export USE_POSTGRES_FOR_TESTS=1 POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=55433 POSTGRES_USER=postgres POSTGRES_PASSWORD=localtest POSTGRES_DB=schoolstore_test
unset DATABASE_URL REDIS_URL SMS_PROVIDER RAZORPAY_KEY_ID RAZORPAY_KEY_SECRET
../.venv/Scripts/python manage.py test common.tests.FoundationAndDataModelTests.test_perf_orders_generator_command --noinput -v 2
$V/python manage.py test --noinput -v 2                       # PostgreSQL, then again with the PostgreSQL variables unset (SQLite)
$V/python manage.py makemigrations --check --dry-run
# Queue check: USE_SQLITE=1, REDIS_URL=redis://127.0.0.1:56379, no CELERY_TASK_ALWAYS_EAGER;
# calls analytics.tasks.refresh_daily_sales_summary.delay(), then: redis-cli -n 0 LLEN celery
```

Not rerun in this pass: frontend Vitest and the worker route test (no frontend file changed).
