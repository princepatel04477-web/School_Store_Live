# School commission policy

How the store works out what it owes each partner school. The code is `backend/partners/commission.py`.

## The one rule

An order's commission entries must always add up to what that order is worth to the school **now**.

`sync_order_commission(order)` works out that target, line by line, from the order's current state: status, payment, refunds, returns and price-changing exchanges. It compares the target with what the ledger already holds and writes only the difference. Because of that:

- Events can arrive in any order. Payment after delivery, a refund before the status change, or a webhook retried five times all end in the same ledger.
- Running it twice writes nothing the second time. Each write also has a unique idempotency key.
- Refunds are measured against the total refunded so far, capped at the line's value, so commission is never reversed below zero.
- Rounding never drifts. Each target is rounded once, from totals.

Ledger entries are never edited or deleted. A change after a settlement is a new negative entry, which the school's balance carries into the next payment (see "After a payment" below).

## When an order earns commission

An order is eligible when **both** of these hold:

- Its status is `DELIVERED`.
- Payment is `PAID`, or it is cash on delivery and the payment is not `REFUNDED` or `FAILED`.

Pending, placed, dispatched, cancelled and failed orders earn nothing. Cancelled items earn nothing, even when the rest of the order is delivered.

## What the commission is worked out on

- The line total, reduced in proportion by any order-level discount.
- Delivery charges are excluded.
- Refunds recorded against the whole order are split across its lines by largest remainder, so the parts add up exactly.
- All money is integer paise. `Decimal` is used only to scale, never `float`. Rounding is half up, to the paisa.

## Methods

| Method | Commission on a line |
|---|---|
| `PERCENTAGE` | net eligible amount × rate % |
| `FIXED_PER_UNIT` | fixed amount × eligible units |
| `PRODUCT_SPECIFIC` | product override, else category override, else nothing |
| `DEFAULT_WITH_OVERRIDES` | product override, else category override, else the default rate |

An override can be a percentage, a fixed amount per unit, or `EXCLUDED`. A school with no rule for the order date earns nothing and its pages say "Commission not configured".

## Events and what they do

| Event | Ledger effect |
|---|---|
| Delivered and paid (either order) | `EARNED`, once |
| Cancelled before delivery | nothing |
| Full refund | `REFUND_REVERSAL` equal to everything earned on the order |
| Part refund | a reversal in proportion; later refunds add up, capped at the line value |
| Return of some units | a reversal for the returned units |
| Size exchange at the same price | nothing |
| Exchange to a dearer or cheaper item | `EXCHANGE_ADJUSTMENT` for the difference |
| Manual adjustment by the Boss | `MANUAL_ADJUSTMENT`, which later syncs respect |

## Rates are frozen per entry

Each entry stores the rule and the policy it used: `rate_percent` or `fixed_per_unit_paise`, plus a readable label. Later adjustments to an entry use that stored policy, not today's rule.

A rule that already has ledger entries cannot have its money fields changed. The Boss ends it with an "effective to" date and adds a new rule.

## After a payment

A refund or return after a settlement adds a negative entry. The school's pending balance (earned minus paid) drops by that amount and the next payment is smaller.

Settled entries keep their amounts; only their status records the allocation.

## How changes reach the ledger

- **Django paths.** Status changes, Razorpay payments and refunds (`refund.processed` webhook), exchanges and staff refunds run the sync when the transaction commits.
- **Supabase paths.** Order create, status and payments on the live Worker go to Supabase SQL functions and do not pass through Django. The Celery beat task `partners.sync_commissions` runs every 10 minutes. It re-syncs recently changed orders and imports `refund.processed` events stored by Supabase.
- **By hand.** `python manage.py sync_school_commissions` (see `--help`).

## Old orders

Old orders are not filled in automatically. The Boss previews and applies a backfill with `POST /api/partners/commission-rules/backfill/`.

## One official figure

Decided on 2026-12-18: the partner ledger is the only commission figure.

- The school-admin dashboard and `/api/panel/commission/` now read the ledger (`panel/services.py commission_payload`). They show the period's net commission and the amount waiting to be paid.
- The Boss "School Commissions" rate page has been removed. `/boss/schools` now opens Commission settings.
- The school edit form no longer has a commission rate box.
- `School.commission_rate` stays in the database but affects no money. Dropping the column can wait for a later clean-up.

- Supabase answers the same figure: `store_pay._commission` in `supabase/store_panel.sql` reads the same ledger and settlement tables, so the dashboard shows the same number whether the `sb_panel` switch is on or off.

## Campus logins

A school login can be limited to one campus (`User.branch`). That login sees only its campus's orders, ledger entries and the payments allocated to them. Commission rules and payment records stay whole-school, so a campus login cannot open them.
