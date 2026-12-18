"""
School commission engine.

One rule decides every ledger entry: an order's commission ledger must add up
to what the order is worth to the school *now*. `sync_order_commission` works
out that target from the order's current state (status, payment, refunds,
returns, price-changing exchanges) and writes only the difference. Because it
compares target with what is already recorded:

  - events can arrive in any order (paid after delivery, refund before the
    status change, a webhook retried five times) and the result is the same;
  - running it twice writes nothing the second time;
  - refunds are measured against the cumulative refunded amount, capped at the
    line's value, so commission can never be reversed below zero;
  - rounding never drifts, since each target is rounded once from totals.

Entries are never edited or deleted. A reversal after a settlement is a new
negative entry, and the school's balance (earned minus paid) carries it into the
next settlement.

All money is integer paise. Decimal is used only to scale, never float.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from orders.models import Order
from .models import (
    SchoolCommissionLedger,
    SchoolCommissionRule,
    SchoolCommissionRuleItem,
)

Entry = SchoolCommissionLedger.EntryType


def _round_paise(val: Decimal) -> int:
    return int(Decimal(val).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _to_paise(rupees) -> int:
    return _round_paise(Decimal(str(rupees or 0)) * Decimal(100))


def order_date(order: Order) -> date:
    """The sale date used for rules and reports (store's local calendar day)."""
    created = order.created_at or timezone.now()
    return timezone.localdate(created) if timezone.is_aware(created) else created.date()


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Policy:
    """How one order line earns commission. Frozen onto every ledger entry."""

    rate_percent: Decimal | None = None
    fixed_per_unit_paise: int | None = None
    label: str = "Not configured"
    rule: SchoolCommissionRule | None = None

    @property
    def configured(self) -> bool:
        return self.rule is not None

    def commission(self, amount_paise: int, quantity: int, base_amount_paise: int, base_quantity: int) -> int:
        """
        Commission for `amount_paise` / `quantity` of a line whose full value is
        base_amount_paise / base_quantity.

        Percentage: rate x amount.
        Fixed per unit: fixed x units, scaled down by the smaller of the share of
        units kept and the share of money kept, so a money-only partial refund
        also reduces it, and a price change on exchange does not.
        """
        if amount_paise <= 0 and quantity <= 0:
            return 0
        if self.fixed_per_unit_paise is not None:
            if base_quantity <= 0 or quantity <= 0:
                return 0
            full = int(self.fixed_per_unit_paise) * int(base_quantity)
            ratio = Decimal(quantity) / Decimal(base_quantity)
            if base_amount_paise > 0:
                ratio = min(ratio, Decimal(max(amount_paise, 0)) / Decimal(base_amount_paise))
            ratio = min(ratio, Decimal(1))
            return _round_paise(Decimal(full) * ratio)
        if self.rate_percent is not None:
            if amount_paise <= 0:
                return 0
            return _round_paise(Decimal(amount_paise) * Decimal(self.rate_percent) / Decimal(100))
        return 0


NO_POLICY = Policy()


def resolve_rule_for_date(school_id, tx_date: date) -> SchoolCommissionRule | None:
    qs = (
        SchoolCommissionRule.objects.filter(
            school_id=school_id,
            active=True,
            effective_from__lte=tx_date,
        )
        .prefetch_related("items")
        .order_by("-effective_from", "-created_at")
    )
    for rule in qs:
        if rule.effective_to is None or rule.effective_to >= tx_date:
            return rule
    return None


def _rupees_label(paise: int) -> str:
    return f"₹{Decimal(int(paise)) / Decimal(100):.2f}/unit"


def policy_for_line(rule: SchoolCommissionRule | None, *, product_id, category_id) -> Policy:
    if rule is None:
        return NO_POLICY
    matched = None
    items = list(rule.items.all())
    for it in items:
        if it.product_id and str(it.product_id) == str(product_id):
            matched = it
            break
    if matched is None and category_id:
        for it in items:
            if it.category_id and str(it.category_id) == str(category_id):
                matched = it
                break

    if matched is not None:
        if matched.override_type == SchoolCommissionRuleItem.OverrideType.EXCLUDED:
            return Policy(rate_percent=Decimal("0"), label="Excluded (0%)", rule=rule)
        if matched.override_type == SchoolCommissionRuleItem.OverrideType.FIXED_PER_UNIT:
            return Policy(
                fixed_per_unit_paise=int(matched.fixed_amount_paise),
                label=_rupees_label(matched.fixed_amount_paise),
                rule=rule,
            )
        rate = Decimal(matched.rate_percent)
        return Policy(rate_percent=rate, label=f"{rate:.2f}%", rule=rule)

    if rule.method == SchoolCommissionRule.Method.PRODUCT_SPECIFIC:
        return Policy(rate_percent=Decimal("0"), label="Not configured (0%)", rule=rule)
    if rule.method == SchoolCommissionRule.Method.FIXED_PER_UNIT:
        return Policy(
            fixed_per_unit_paise=int(rule.fixed_amount_paise),
            label=_rupees_label(rule.fixed_amount_paise),
            rule=rule,
        )
    rate = Decimal(rule.default_rate_percent)
    return Policy(rate_percent=rate, label=f"{rate:.2f}%", rule=rule)


def _policy_from_entry(entry: SchoolCommissionLedger) -> Policy:
    rate, fixed = entry.rate_percent, entry.fixed_per_unit_paise
    if rate is None and fixed is None and entry.applied_rate_label:
        # Entries written before the policy snapshot existed: read the label.
        label = entry.applied_rate_label
        try:
            if label.endswith("/unit"):
                fixed = _round_paise(Decimal(label.lstrip("₹").split("/")[0]) * 100)
            elif "%" in label:
                rate = Decimal(label.split("%")[0].split("(")[-1])
        except Exception:  # noqa: BLE001 - unreadable label means 0
            pass
    return Policy(
        rate_percent=rate,
        fixed_per_unit_paise=fixed,
        label=entry.applied_rate_label,
        rule=entry.rule,
    )


def compute_item_commission(rule, *, product_id, category_id, quantity: int, net_amount_paise: int) -> tuple[int, str]:
    """Commission for a whole line under `rule` (used for previews)."""
    policy = policy_for_line(rule, product_id=product_id, category_id=category_id)
    if not policy.configured:
        return 0, policy.label
    return policy.commission(net_amount_paise, quantity, net_amount_paise, quantity), policy.label


# --------------------------------------------------------------------------- #
# What each order line is worth now
# --------------------------------------------------------------------------- #

@dataclass
class LineState:
    item: object
    product_id: object
    category_id: object
    quantity: int
    original_net_paise: int   # at the price paid, after any order discount
    effective_net_paise: int  # after a price-changing exchange
    refunded_paise: int
    refunded_quantity: int

    @property
    def remaining_paise(self) -> int:
        return max(self.effective_net_paise - self.refunded_paise, 0)

    @property
    def remaining_quantity(self) -> int:
        return max(self.quantity - self.refunded_quantity, 0)


def is_commission_eligible(order: Order) -> bool:
    """
    A sale counts once the goods are with the family and the money is in:
    DELIVERED and PAID. Cash on delivery is collected at the door, so a
    delivered COD order counts as paid. Any refunded payment does not count.
    """
    if not order.school_id or order.status != Order.Status.DELIVERED:
        return False
    if order.payment_status == Order.PaymentStatus.PAID:
        return True
    return (
        order.payment_method == Order.PaymentMethod.CASH_ON_DELIVERY
        and order.payment_status not in (Order.PaymentStatus.REFUNDED, Order.PaymentStatus.FAILED)
    )


def _discount_scale(order: Order) -> tuple[int, int]:
    subtotal = _to_paise(order.subtotal)
    total = _to_paise(order.total)
    if subtotal > 0 and 0 <= total < subtotal:
        return total, subtotal
    return 1, 1


def _scaled(line_paise: int, scale: tuple[int, int]) -> int:
    num, den = scale
    if num == den:
        return line_paise
    return _round_paise(Decimal(line_paise) * Decimal(num) / Decimal(den))


def _allocate(amount: int, weights: list[int]) -> list[int]:
    """Split `amount` over weights exactly (largest remainder)."""
    total = sum(weights)
    if amount <= 0 or total <= 0:
        return [0] * len(weights)
    raw = [Decimal(amount) * Decimal(w) / Decimal(total) for w in weights]
    floors = [int(r) for r in raw]
    left = amount - sum(floors)
    order_idx = sorted(range(len(weights)), key=lambda i: (raw[i] - floors[i], weights[i]), reverse=True)
    for i in order_idx[:left]:
        floors[i] += 1
    return floors


def line_states(order: Order, items=None, refunds=None) -> list[LineState]:
    """Per-line value of an order after discounts, exchanges, refunds and returns."""
    if items is None:
        items = list(order.items.select_related("variant__product").prefetch_related("exchanges").order_by("id"))
    if refunds is None:
        refunds = list(order.refunds.all())
    scale = _discount_scale(order)

    states: list[LineState] = []
    for item in items:
        product = item.variant.product if item.variant_id else None
        exchanges = sorted(item.exchanges.all(), key=lambda e: e.created_at)
        priced = [e for e in exchanges if e.unit_price_after is not None]
        unit_now = priced[-1].unit_price_after if priced else item.unit_price_snapshot
        qty = int(item.quantity)
        states.append(
            LineState(
                item=item,
                product_id=product.id if product else None,
                category_id=(product.category_id if product else None) or item.category_id,
                quantity=qty,
                original_net_paise=_scaled(_to_paise(item.unit_price_snapshot) * qty, scale),
                effective_net_paise=_scaled(_to_paise(unit_now) * qty, scale),
                refunded_paise=0,
                refunded_quantity=0,
            )
        )

    by_item = {str(s.item.id): s for s in states}
    order_level = 0
    for r in refunds:
        target = by_item.get(str(r.order_item_id)) if r.order_item_id else None
        if target is not None:
            amount = int(r.amount_paise)
            if r.quantity and not amount:
                # A return recorded without an amount refunds those units at their value.
                per_unit = Decimal(target.effective_net_paise) / Decimal(max(target.quantity, 1))
                amount = _round_paise(per_unit * r.quantity)
            target.refunded_paise += amount
            target.refunded_quantity += int(r.quantity or 0)
        else:
            order_level += int(r.amount_paise)

    for s in states:
        s.refunded_paise = min(s.refunded_paise, s.effective_net_paise)
        s.refunded_quantity = min(s.refunded_quantity, s.quantity)

    if order_level > 0 and states:
        # An order-level refund comes out of what the family paid, which may
        # include a delivery charge: only the goods share reduces sales.
        goods = sum(s.effective_net_paise for s in states)
        paid = _to_paise(order.total)
        if paid > goods > 0:
            order_level = _round_paise(Decimal(order_level) * Decimal(goods) / Decimal(paid))
        room = [s.effective_net_paise - s.refunded_paise for s in states]
        for s, extra in zip(states, _allocate(min(order_level, sum(room)), room)):
            s.refunded_paise += extra
    return states


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #

def _sum_by_type(entries) -> dict:
    out = {}
    for e in entries:
        c, a, q = out.get(e.entry_type, (0, 0, 0))
        out[e.entry_type] = (c + e.commission_paise, a + e.eligible_amount_paise, q + e.eligible_quantity)
    return out


def _reversal_note(order: Order, state: LineState) -> str:
    if order.status == Order.Status.CANCELLED:
        return "Order cancelled"
    if order.status in (Order.Status.RETURNED, Order.Status.REFUNDED):
        return f"Order {order.get_status_display().lower()}"
    if order.payment_status == Order.PaymentStatus.REFUNDED:
        return "Payment refunded"
    if order.status != Order.Status.DELIVERED:
        return f"Order moved back to {order.get_status_display().lower()}"
    parts = []
    if state.refunded_quantity:
        parts.append(f"{state.refunded_quantity} unit(s) returned")
    if state.refunded_paise:
        parts.append(f"refunds to date ₹{Decimal(state.refunded_paise) / Decimal(100):.2f}")
    return ", ".join(parts) or "Adjustment"


def sync_order_commission(order_or_id) -> list[SchoolCommissionLedger]:
    """
    Make the order's ledger equal its current commission value. Safe to call
    from any event, any number of times, in any order. Locks the order row so
    two simultaneous calls (a webhook and a staff click) cannot both write.
    """
    order_pk = order_or_id.pk if isinstance(order_or_id, Order) else order_or_id
    created: list[SchoolCommissionLedger] = []
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().filter(pk=order_pk).first()
            if order is None or not order.school_id:
                return []
            existing = list(SchoolCommissionLedger.objects.filter(order=order).order_by("created_at"))
            eligible = is_commission_eligible(order)
            if not existing and not eligible:
                return []

            sale_date = order_date(order)
            today = timezone.localdate()
            rule = None
            states = line_states(order)
            for st in states:
                item_entries = [e for e in existing if str(e.order_item_id) == str(st.item.id)]
                earned = [e for e in item_entries if e.entry_type == Entry.EARNED]
                if earned:
                    policy = _policy_from_entry(earned[0])
                else:
                    if not eligible:
                        continue
                    if rule is None:
                        rule = resolve_rule_for_date(order.school_id, sale_date)
                        if rule is None:
                            return []  # school has no commission set up for this date
                    policy = policy_for_line(rule, product_id=st.product_id, category_id=st.category_id)

                stored = _sum_by_type(item_entries)
                full_orig = (st.original_net_paise, st.quantity)
                full_eff = (st.effective_net_paise, st.quantity)
                c_orig = policy.commission(*full_orig, *full_orig)
                c_eff = policy.commission(*full_eff, *full_eff)

                if earned:
                    t_earned = stored[Entry.EARNED]
                else:
                    t_earned = (c_orig, st.original_net_paise, st.quantity)
                if eligible:
                    t_exch = (c_eff - c_orig, st.effective_net_paise - st.original_net_paise, 0)
                    c_final = policy.commission(st.remaining_paise, st.remaining_quantity, *full_eff)
                    t_final = (c_final, st.remaining_paise, st.remaining_quantity)
                else:
                    t_exch = stored.get(Entry.EXCHANGE_ADJUSTMENT, (0, 0, 0))
                    t_final = (0, 0, 0)
                manual = stored.get(Entry.MANUAL_ADJUSTMENT, (0, 0, 0))
                t_rev = tuple(t_final[i] - t_earned[i] - t_exch[i] - manual[i] for i in range(3))

                plan = [
                    (Entry.EARNED, t_earned, sale_date, "Delivered and paid"),
                    (Entry.EXCHANGE_ADJUSTMENT, t_exch, today, "Exchange to a different price"),
                    (Entry.REFUND_REVERSAL, t_rev, today, _reversal_note(order, st)),
                ]
                for entry_type, target, tx_date, note in plan:
                    have = stored.get(entry_type, (0, 0, 0))
                    delta = tuple(target[i] - have[i] for i in range(3))
                    if entry_type == Entry.EARNED and earned:
                        continue
                    if delta == (0, 0, 0) and not (entry_type == Entry.EARNED and not earned):
                        continue
                    if entry_type == Entry.EARNED:
                        key = f"earned:{order.id}:{st.item.id}"
                    else:
                        n = sum(1 for e in item_entries if e.entry_type == entry_type) + 1
                        key = f"sync:{st.item.id}:{entry_type}:{n}"
                    entry = SchoolCommissionLedger.objects.create(
                        school_id=order.school_id,
                        order=order,
                        order_item=st.item,
                        product_id=st.product_id,
                        entry_type=entry_type,
                        commission_paise=delta[0],
                        eligible_amount_paise=delta[1],
                        eligible_quantity=delta[2],
                        rule=policy.rule,
                        applied_rate_label=policy.label[:64],
                        rate_percent=policy.rate_percent,
                        fixed_per_unit_paise=policy.fixed_per_unit_paise,
                        status=(
                            SchoolCommissionLedger.Status.ELIGIBLE
                            if delta[0] >= 0
                            else SchoolCommissionLedger.Status.REVERSED
                        ),
                        idempotency_key=key,
                        transaction_date=tx_date,
                        notes=note[:255],
                    )
                    item_entries.append(entry)
                    created.append(entry)

                # A line worth nothing any more should not soak up a future
                # settlement. Only unsettled entries change status; amounts never change.
                if sum(e.commission_paise for e in item_entries) <= 0:
                    for e in item_entries:
                        if e.commission_paise > 0 and e.status == SchoolCommissionLedger.Status.ELIGIBLE:
                            e.status = SchoolCommissionLedger.Status.REVERSED
                            e.save(update_fields=["status"])
    except IntegrityError:
        # Another worker wrote the same entry first. Its result is the same target.
        return []
    return created


def sync_orders(order_ids) -> dict:
    entries = 0
    commission = 0
    for oid in order_ids:
        made = sync_order_commission(oid)
        entries += len(made)
        commission += sum(e.commission_paise for e in made)
    return {"entries_created": entries, "commission_paise": commission}


def sync_recent_orders(since=None) -> dict:
    """
    Catch-up pass for changes made outside Django (the Supabase order and
    payment functions write the same tables). Scans orders of schools that have
    a commission rule, changed since `since` (default: the last 3 days).
    """
    from orders.models import OrderRefund

    since = since or (timezone.now() - timedelta(days=3))
    schools = SchoolCommissionRule.objects.values_list("school_id", flat=True).distinct()
    ids = set(
        Order.objects.filter(school_id__in=schools, updated_at__gte=since).values_list("id", flat=True)
    )
    ids |= set(OrderRefund.objects.filter(created_at__gte=since).values_list("order_id", flat=True))
    ids |= set(
        SchoolCommissionLedger.objects.filter(created_at__gte=since).values_list("order_id", flat=True)
    )
    result = sync_orders(sorted(ids, key=str))
    result["orders_checked"] = len(ids)
    return result


def _orders_in_range(school_id, date_from: date, date_to: date):
    start = timezone.make_aware(datetime.combine(date_from, time.min))
    end = timezone.make_aware(datetime.combine(date_to + timedelta(days=1), time.min))
    return Order.objects.filter(school_id=school_id, created_at__gte=start, created_at__lt=end)


def preview_backfill(school_id, date_from: date, date_to: date) -> dict:
    """Eligible orders in range with no earned entry yet, and what they would earn."""
    already = set(
        SchoolCommissionLedger.objects.filter(school_id=school_id, entry_type=Entry.EARNED).values_list("order_id", flat=True)
    )
    eligible_orders = 0
    estimated = 0
    orders = _orders_in_range(school_id, date_from, date_to).filter(status=Order.Status.DELIVERED).order_by("created_at")
    for o in orders:
        if o.id in already or not is_commission_eligible(o):
            continue
        rule = resolve_rule_for_date(school_id, order_date(o))
        if rule is None:
            continue
        eligible_orders += 1
        for st in line_states(o):
            policy = policy_for_line(rule, product_id=st.product_id, category_id=st.category_id)
            estimated += policy.commission(st.remaining_paise, st.remaining_quantity, st.effective_net_paise, st.quantity)
    return {"eligible_orders": eligible_orders, "estimated_commission_paise": estimated}


def apply_backfill(school_id, date_from: date, date_to: date) -> dict:
    ids = list(_orders_in_range(school_id, date_from, date_to).values_list("id", flat=True))
    return sync_orders(ids)


def get_school_commission_balances(school_id, *, branch_id=None) -> dict:
    """
    Lifetime commission earned (net of every reversal), paid, and the balance.
    A negative balance is money the school owes back: it is carried into the
    next settlement, never written off by editing old records.
    With `branch_id`, only that campus's orders and the payments allocated to them.
    """
    from .models import SchoolSettlement

    if branch_id:
        from .models import SchoolSettlementAllocation
        from django.db.models import Max

        entries = SchoolCommissionLedger.objects.filter(school_id=school_id, order__branch_id=branch_id)
        earned = entries.aggregate(total=Sum("commission_paise"))["total"] or 0
        payouts = SchoolSettlementAllocation.objects.filter(
            ledger_entry__in=entries, settlement__status=SchoolSettlement.Status.COMPLETED
        ).aggregate(total=Sum("allocated_paise"), last=Max("settlement__payment_date"))
        paid = payouts["total"] or 0
        return {
            "lifetime_earned_paise": earned,
            "lifetime_paid_paise": paid,
            "pending_commission_paise": earned - paid,
            "last_settlement_date": payouts["last"].isoformat() if payouts["last"] else None,
        }

    earned = (
        SchoolCommissionLedger.objects.filter(school_id=school_id).aggregate(total=Sum("commission_paise"))["total"]
        or 0
    )
    # A reversed settlement keeps its row (status REVERSED, +amount) and gets a
    # mirror row (-amount), so together they net to zero.
    paid = (
        SchoolSettlement.objects.filter(
            school_id=school_id,
            status__in=[SchoolSettlement.Status.COMPLETED, SchoolSettlement.Status.REVERSED],
        ).aggregate(total=Sum("amount_paise"))["total"]
        or 0
    )
    last_stl = (
        SchoolSettlement.objects.filter(school_id=school_id, status=SchoolSettlement.Status.COMPLETED)
        .order_by("-payment_date")
        .values_list("payment_date", flat=True)
        .first()
    )
    return {
        "lifetime_earned_paise": int(earned),
        "lifetime_paid_paise": int(paid),
        "pending_commission_paise": int(earned) - int(paid),
        "last_settlement_date": last_stl.isoformat() if last_stl else None,
    }
