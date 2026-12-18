# School settlement guide

## Where

| Who | Page |
|---|---|
| Boss | Boss Panel: **Settlements** (`/boss/settlements`) and **Commission settings** (`/boss/commission-settings`) |
| City Admin | Admin Portal: **School commission** (`/portal/school-commission`) and **Commission rules** (`/portal/commission-rules`). Only their own city's schools. |
| School | School portal: **Settlements**, read-only |

A city Admin can always view. They can record payments and refunds only after the Boss ticks **Record payments** for them. They can change rules only after the Boss ticks **Change rules**. Both boxes are in the "What city Admins may do" card on the Boss settlements page; the grant is stored in `PartnerAdminGrant`.

Without a grant the Admin sees a note saying so, and the server refuses the request with a 403 before it reads the request body.

## Recording a payment

1. Check the school in **By school**: orders, units, sales, earned, paid, pending, last paid, status.
2. In **Record a payment to a school**, choose the school (the list shows what is pending). Then enter:
   - the amount;
   - the method: bank transfer, UPI, cheque, cash or other;
   - the reference: UTR, cheque or UPI reference;
   - the payment date;
   - the period it covers;
   - notes, if any.
3. Press **Record payment**.

What protects it:

- **Over-payment.** A payment above the pending balance is refused, first on the page and again by the server (409).
- **Double clicks and retries.** The page keeps one key per payment and sends it again on a retry, and the server records a key only once. The school's row is locked while the payment is written, so two Admins paying at the same moment cannot both pass the balance check.
- **Allocation.** Each payment is allocated to the oldest unpaid ledger entries first (`SchoolSettlementAllocation`).

## Recording a refund

Use **Record a part refund** for a refund paid outside Razorpay, such as cash or UPI. Enter the order number (any letter case), the amount and a reason. The commission is adjusted at once.

Razorpay refunds arrive by webhook and need no form.

## Reversing a payment

Only the Boss can reverse a payment. Use **Reverse** in **Payment history**, confirm, and give a reason. This:

- marks the payment `REVERSED`;
- releases its allocations, so the amount is pending again;
- writes `SETTLEMENT_REVERSED` to `SchoolPartnerAuditLog`.

Nothing is deleted.

## Reports

**School reports** downloads PDF, Excel or CSV files: sales summary, products, classes, commission statement and settlement history.

Periods: this month, previous month, last 30 days, academic session. In Excel, amounts are numbers. Negative amounts show as `-Rs. 31`, without the quote mark the old exports added.
