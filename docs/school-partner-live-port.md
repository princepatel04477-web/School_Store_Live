# School Partner Portal: port onto School_Store_Live

Branch `feat/partner-ledger-live`, cut from `live` at `271a3f8` on 2026-12-18. Local only: not pushed, not merged, not deployed.

## What live already had

`0bae76d` had already added an earlier copy of the `partners` app to `live`: `partners/0001_initial`, `accounts/0011_partner_login`, campus (branch) limits for school logins, and the partner API. It had no partner screens, and commission did not follow refunds, returns, exchanges or cancellations.

## What this branch adds

Backend:

- Commission follows the real order lifecycle (`partners/commission.py`, `orders/status.py`, `orders/webhooks.py`, `orders/tasks.py`): earned once on delivery when paid, reversed on cancellation, return and refund, adjusted on exchange. A refund after a payment becomes a negative balance carried into the next payment.
- Part refunds (`orders/refunds.py`, `POST /api/partners/refunds/`) and the refund and exchange price fields on orders.
- Boss and Admin money controls: Admins change rules or record payments only when the Boss allows them (`PartnerAdminGrant`).
- Reports in PDF, Excel and CSV with numeric money cells.
- A 10-minute catch-up task `partners.sync_commissions`, for order changes made outside Django.
- The school-admin dashboard and `/api/panel/commission/` read the partner ledger. `School.commission_rate` no longer affects money.
- `POST /api/auth/password-setup/confirm/`: live already issued setup links for school logins but had no way to use them.

Campus limits from live are kept in every partner figure: sales, products, classes, returns, ledger, balance and paid-in-period.

Frontend:

- School login (`/school/login`) and the school dashboard (`/school/dashboard`).
- Boss: School Partners, Commission Settings, Settlements. The old "School Commissions" rate page is gone and `/boss/schools` opens Commission Settings.
- Admin portal: School Partners, school payments and commission rules.
- The rate box is removed from the school form.

Supabase:

- `supabase/store_panel.sql`: `store_pay._commission` reads the ledger with the same output as Django. It now takes the date range, and both callers pass it.
- `supabase/parity_panel.py` adds commission rules, ledger rows and a payment, so the parity run compares the new figure.

## Migrations, in order

| Migration | Depends on |
|---|---|
| `orders/0017_order_refunds_exchange_price` | `orders/0016_merge_web_live_and_main` |
| `partners/0002_ledger_policy_snapshot_admin_grants` | `partners/0001_initial` |

Both only add columns and tables. `makemigrations --check` reports no changes.

## Release steps (none done)

1. Back up the live database.
2. Deploy the store server, then run `manage.py migrate`.
3. Apply `supabase/store_panel.sql` on the database server. Run `supabase/parity_panel.py` and expect every case to match.
4. Run `manage.py sync_school_commissions --all` once to fill the ledger for past orders of schools with a commission rule. Check the totals on a few schools before telling them.
5. Deploy the Worker. It needs no code change: `/api/partners/*` and `/api/auth/password-setup/confirm/` already fall through to Django.
6. On staging, check that a school login through the Worker is blocked until the password is changed, and that a disabled login is refused.

Rollback: redeploy `271a3f8`. The new columns and tables can stay, because the old code ignores them.

## Not verified here

- Anything on PostgreSQL. Docker was down, so these did not run: the 8 PostgreSQL-only panel tests, the Postgres branch of the concurrency tests, and the SQL in `store_panel.sql` (`parity_panel.py`).
- The pages in a browser and on a phone.
