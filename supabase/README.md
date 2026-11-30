# Supabase (self-hosted on the database server)

The store's data lives in a self-hosted Supabase on a separate Linux machine. Django reaches it
through `DATABASE_URL` in the store server's `.env`. The tables are in the `public` schema of the
`postgres` database and are owned by the `store_app` role.

## Phase 1: the public catalogue is served by Supabase

The Cloudflare Worker (`frontend/worker/index.js`) answers these GET requests from Supabase
instead of Django:

| Django path | Supabase function |
|---|---|
| `/api/public/schools/` | `store_api.schools(search)` |
| `/api/public/schools/delivered/`, `/logos/` | `store_api.schools_delivered()` |
| `/api/public/schools/<id>/cities/` | `store_api.school_cities(school_id)` |
| `/api/public/states/` | `store_api.states(school)` |
| `/api/public/cities/?state=` | `store_api.cities(state, school)` |
| `/api/public/cities/<id>/branches/` | `store_api.city_branches(city_id, search, school, media_base)` |
| `/api/public/grades/` | `store_api.grades()` |
| `/api/public/products/` (first page) | `store_api.products(...)` |

Rules:

* Only well-formed requests go to Supabase. Unknown parameters, later product pages (`cursor`)
  and anything Supabase answers with an error go to Django, so error messages stay Django's.
* If Supabase is down or slower than 4 seconds, Django answers. Responses from Supabase carry
  `x-served-by: supabase`.
* Off switch: set the Worker KV key `sb_catalogue` to `off` (namespace `school-store-config`).

Pieces:

* `store_api.sql`: the functions. Apply with `psql -U supabase_admin -d postgres -f store_api.sql`
  inside the `supabase-db` container. Safe to run again.
* `store-api/docker-compose.yml`: a separate PostgREST that only serves `store_api`, as role
  `store_web` (execute on those functions only), plus a Cloudflare quick tunnel. Every request
  must carry the Worker's secret in `x-store-edge` (`store_api.check_request`). Secrets live in
  `/opt/supabase-setup/store-api/` on the database server, never in git.
* `store-api/store-api-register.sh`: systemd timer that tells the Worker the tunnel address
  (KV `sb_origin`).
* `manage.py sync_store_api`: copies the photo thumbnail/alt rules (`catalog/kv_photos.py`) and
  class aliases (`common/constants.py`) into `store_api.photo_meta` / `class_alias`.
  `deploy/publish.ps1` runs it on every start.
* `parity_check.py`: asks Django and Supabase the same questions and reports every difference.
  Run it after changing either side.

When `catalog/public.py` changes, change `store_api.sql` the same way and run `parity_check.py`.

## Phase 3c: quote and place an order

`store_orders.sql` copies `POST /api/orders/quote/` and `POST /api/orders/` (OrderQuoteSerializer,
OrderCreateSerializer, calculate_order_pricing_and_validate) onto the same tables. The Worker sends them
to `store_api.order_quote` / `store_api.order_create` only for Supabase tokens and only when KV `sb_orders`
is `on`. Orders with a child measurement (`fit`) are answered too: the size suggestion (catalog/sizing.py)
is worked out in SQL and the measurement is saved on the child's record. Customisation with text and
choices (the house colour, names, classes) is checked as `_validate_customisation` checks it. Orders with an
uploaded photo are answered too: Supabase signs the same 15-minute download links Django signs, with
PHOTO_LINK_KEY (a key of its own, never SECRET_KEY, copied by `sync_store_api`), and queues the image
processing in `store_pay.outbox`. Until that key is copied, photo orders go to Django. Django still
answers customisation it would read in an unusual way, a measurement DRF would read in an unusual way, every request DRF would reject while reading
fields, and children with a typed class but no class record (status 0). `sync_store_api` copies
FIT_USE_SHOULDER and FIT_SHOULDER_MIN_CONFIDENCE; until it has, a sure camera shoulder reading goes to Django.
The order text message, the summary refresh and the 15-minute hold release go through `store_pay.outbox`.

Apply after `store_checkout.sql`, then check with `parity_orders.py` on the test copy (130 scenarios plus
40 that must go to Django). Switch off: set KV `sb_orders` to anything but `on`.

## Phase 3d: staff order status changes

`store_status.sql` copies `PUT|PATCH /api/orders/<id>/` and `POST /api/orders/bulk-status/`
(OrderViewSet.update / bulk_status with orders/status.py: allowed moves, the paid-before-packing rule,
stock back on cancel, audit entries) onto the same tables. The Worker sends them to
`store_api.order_set_status` / `store_api.order_bulk_status` only for Supabase tokens and only when KV
`sb_status` is `on`. Django still answers an order the caller cannot see (its 404), a teacher whose school
does not match the order, an order with uploaded photos, and any status, note or id Django would read
in an odd way (status 0). The summary refresh and the status push go through `store_pay.outbox`.
The 15-minute hold release stays in Celery (it asks Razorpay first).

Apply after `store_orders.sql`, then check with `parity_status.py` on the test copy (49 scenarios plus
13 that must go to Django). Switch off: set KV `sb_status` to anything but `on`.

## Phase 4b: the admin panel reads

`store_panel.sql` copies the panel's read endpoints onto the same tables: dashboard, commission, filters,
schools, city daily sales, the teacher's summary, the orders table, payments to check, the roster (with
the approval queue and one child's orders) and the teacher list. Django REST framework's cursor and page
links are rebuilt in SQL (the same cursors, from the URL the Worker received). The Worker sends them only
for Supabase tokens and only when KV `sb_panel` is `on`, with plain dates and lower-case UUIDs; anything
else goes to Django.

Django keeps the writes (adding and approving children, teacher sign-ins), the size-advice report, and the
export, tailor-sheet and student-import jobs: Celery builds those files on the store server.

Apply after `store_boss.sql`, then check with `parity_panel.py` (84 scenarios) and
`parity_panel_lists.py` (46, walking every page forward and back). Switch off: KV `sb_panel` to anything
but `on`.

## Phase 5a: everyday reads

`store_parent.sql` answers what the phone asks for most: one order (`GET /api/orders/<id>/`), the order
list (cursor pages), the children list (`GET /api/students/`, pages of 50, after linking a verified
parent's roster children by phone, as Django does) and `GET /api/auth/me/`. The Worker sends them only
for Supabase tokens and only when KV `sb_reads` is `on`. Check with `parity_parent.py` (56 scenarios).

## Phase 5b: admin catalogue reads

`store_admin.sql` answers the staff catalogue screens: categories, products (cursor by id, up to 200 a
page), variants (cursor by SKU) and city prices, as lists and single items, with the catalogue scope and
Django's object checks. Writes stay on Django: they clear its caches and log price changes. The Worker
sends them only for Supabase tokens and only when KV `sb_admin` is `on`. Check with `parity_admin.py`
(64 scenarios; on a database without `store_api.photo_meta` it masks the thumbnails of real photos).

## KV switches (rollback to Django)

Every Supabase route in `frontend/worker/index.js` is gated by a Cloudflare KV key in the `CONFIG`
namespace (`school-store-config`). Setting a key to `on` routes eligible requests to Supabase; any other
value (such as `off`) sends all traffic for that area back to Django immediately (60s Worker cache TTL):

```powershell
npx wrangler kv key put --namespace-id <CONFIG_KV_ID> --remote <switch> off
```

| Switch | SQL file | What it covers |
|---|---|---|
| `sb_catalogue` | `store_api.sql` | Public catalogue (`schools`, `states`, `cities`, `branches`, `grades`, `products` page 1) |
| `sb_payments` | `store_pay.sql` | Razorpay webhook and payment status |
| `sb_checkout` | `store_checkout.sql` | Checkout payment, verify-payment, reconcile-payment, switch-to-cod |
| `sb_orders` | `store_orders.sql` | Order quote and create (including fit, customisation, and uploaded photos) |
| `sb_status` | `store_status.sql` | Staff order status updates and bulk-status |
| `sb_boss` | `store_boss.sql` | Boss dashboard KPIs, charts, and filters |
| `sb_panel` | `store_panel.sql` | Admin panel reads (dashboard, commission, filters, schools, daily sales, orders, payments, roster, teachers) |
| `sb_reads` | `store_parent.sql` | Parent/staff order detail & list, children list, `GET /api/auth/me/` |
| `sb_admin` | `store_admin.sql` | Admin catalogue reads (categories, products, variants, city-prices) |
| `sb_writes` | `store_writes.sql` | Catalogue quick writes (`PATCH` active on variants/products, `DELETE` variant/city-price, `POST` city-price) |
| `sb_stock` | `store_stock.sql` | Stock balance and stock movement reads (`/api/stock-balances/`, `/api/stock-movements/`) |
| `sb_stock_writes` | `store_stock.sql` | Stock movement create and bulk-receipt (`POST /api/stock-movements/`, `bulk-receipt/`) |
| `sb_schools` | `store_schools.sql` | Cities, schools, branches, and classes reads |
| `sb_schools_writes` | `store_schools.sql` | Cities, schools, branches, and classes creates/updates/deletes |
| `sb_students` | `store_students.sql` | Single child reads, measurements list/latest, and last-sizes |
| `sb_students_writes` | `store_students.sql` | Student create/update/delete, claim, manual-add, measurements POST, approve, assign-parent |
| `sb_catalog_edit` | `store_catalog_edit.sql` | Full product/variant/size-chart editing |
| `sb_public_small` | `store_public_small.sql` | `public/measure-config/`, `public/app-version/`, `public/size-fit/`, `public/fit/estimate/`, `cart/validate/` |
| `sb_accounts_light` | `store_accounts_light.sql` | `PATCH /api/auth/me/`, user list/retrieve, teacher activate/deactivate |
