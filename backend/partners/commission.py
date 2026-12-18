from datetime import date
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


def _round_paise(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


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


def compute_item_commission(
    rule: SchoolCommissionRule | None,
    *,
    product_id,
    category_id,
    quantity: int,
    net_amount_paise: int,
) -> tuple[int, str]:
    """
    Calculate integer paise commission using exact Decimal arithmetic.
    Never uses floating-point arithmetic.
    """
    if rule is None or quantity <= 0 or net_amount_paise <= 0:
        return 0, "Not configured"

    items = list(rule.items.all())
    matched_item = None
    for it in items:
        if it.product_id and str(it.product_id) == str(product_id):
            matched_item = it
            break
    if matched_item is None and category_id:
        for it in items:
            if it.category_id and str(it.category_id) == str(category_id):
                matched_item = it
                break

    if matched_item is not None:
        if matched_item.override_type == SchoolCommissionRuleItem.OverrideType.EXCLUDED:
            return 0, "Excluded (0%)"
        if matched_item.override_type == SchoolCommissionRuleItem.OverrideType.FIXED_PER_UNIT:
            paise = int(matched_item.fixed_amount_paise) * int(quantity)
            rupees = Decimal(paise // 100)
            return paise, f"₹{matched_item.fixed_amount_paise / Decimal(100):.2f}/unit"
        rate = Decimal(matched_item.rate_percent)
        paise = _round_paise(Decimal(net_amount_paise) * rate / Decimal(100))
        return paise, f"{rate:.2f}%"

    if rule.method == SchoolCommissionRule.Method.PRODUCT_SPECIFIC:
        return 0, "Not configured (0%)"

    if rule.method == SchoolCommissionRule.Method.FIXED_PER_UNIT:
        paise = int(rule.fixed_amount_paise) * int(quantity)
        return paise, f"₹{Decimal(rule.fixed_amount_paise) / Decimal(100):.2f}/unit"

    # PERCENTAGE or DEFAULT_WITH_OVERRIDES fallback
    rate = Decimal(rule.default_rate_percent)
    paise = _round_paise(Decimal(net_amount_paise) * rate / Decimal(100))
    return paise, f"{rate:.2f}%"


def _order_item_net_paise(order: Order, item, order_items_total_paise: int) -> int:
    """
    Compute eligible net sales in paise for a single OrderItem, excluding delivery
    charges and taxes, and proportionally deducting any order-level discount.
    """
    line_paise = _round_paise(Decimal(str(item.unit_price_snapshot)) * Decimal(item.quantity) * Decimal(100))
    if line_paise <= 0:
        return 0
    # Order.subtotal is the sum of item line totals; Order.total may include delivery/discount.
    subtotal_paise = _round_paise(Decimal(str(order.subtotal)) * Decimal(100))
    total_paise = _round_paise(Decimal(str(order.total)) * Decimal(100))
    if subtotal_paise > 0 and total_paise < subtotal_paise:
        # Order had a discount; scale proportionally.
        return _round_paise(Decimal(line_paise) * Decimal(total_paise) / Decimal(subtotal_paise))
    return line_paise


def record_order_commission(order: Order) -> list[SchoolCommissionLedger]:
    """
    Idempotently record earned commission ledger entries for a DELIVERED + PAID order.
    """
    if order.status != Order.Status.DELIVERED or order.payment_status != Order.PaymentStatus.PAID:
        return []
    if not order.school_id:
        return []

    tx_date = (order.created_at or timezone.now()).date()
    rule = resolve_rule_for_date(order.school_id, tx_date)
    if rule is None:
        return []

    items = list(order.items.select_related("variant__product__category").all())
    total_items_paise = sum(
        _round_paise(Decimal(str(i.unit_price_snapshot)) * Decimal(i.quantity) * Decimal(100))
        for i in items
    )
    created: list[SchoolCommissionLedger] = []

    with transaction.atomic():
        for item in items:
            idem_key = f"earned:{order.id}:{item.id}"
            if SchoolCommissionLedger.objects.filter(idempotency_key=idem_key).exists():
                continue
            product = item.variant.product if item.variant_id else None
            net_paise = _order_item_net_paise(order, item, total_items_paise)
            comm_paise, rate_label = compute_item_commission(
                rule,
                product_id=product.id if product else None,
                category_id=product.category_id if product else None,
                quantity=item.quantity,
                net_amount_paise=net_paise,
            )
            try:
                entry = SchoolCommissionLedger.objects.create(
                    school_id=order.school_id,
                    order=order,
                    order_item=item,
                    product=product,
                    entry_type=SchoolCommissionLedger.EntryType.EARNED,
                    eligible_quantity=item.quantity,
                    eligible_amount_paise=net_paise,
                    rule=rule,
                    applied_rate_label=rate_label,
                    commission_paise=comm_paise,
                    status=SchoolCommissionLedger.Status.ELIGIBLE,
                    idempotency_key=idem_key,
                    transaction_date=tx_date,
                )
                created.append(entry)
            except IntegrityError:
                continue
    return created


def record_refund_reversal(
    order: Order,
    *,
    refund_ratio: Decimal = Decimal("1"),
    reversal_tag: str = "full",
    reason: str = "Order refunded/cancelled",
) -> list[SchoolCommissionLedger]:
    """
    Create idempotent negative reversal entries for previously earned commission.
    Full refund uses refund_ratio=1; partial refund uses proportional ratio (0 < ratio <= 1).
    """
    if refund_ratio <= Decimal("0") or refund_ratio > Decimal("1"):
        raise ValueError("refund_ratio must be between 0 and 1.")

    earned_entries = list(
        SchoolCommissionLedger.objects.filter(
            order=order,
            entry_type=SchoolCommissionLedger.EntryType.EARNED,
        )
    )
    if not earned_entries:
        return []

    tx_date = timezone.localdate()
    created: list[SchoolCommissionLedger] = []
    with transaction.atomic():
        for earned in earned_entries:
            idem_key = f"reversal:{order.id}:{earned.order_item_id}:{reversal_tag}"
            if SchoolCommissionLedger.objects.filter(idempotency_key=idem_key).exists():
                continue
            rev_comm = -_round_paise(Decimal(earned.commission_paise) * refund_ratio)
            rev_amt = -_round_paise(Decimal(earned.eligible_amount_paise) * refund_ratio)
            rev_qty = -_round_paise(Decimal(earned.eligible_quantity) * refund_ratio)
            try:
                entry = SchoolCommissionLedger.objects.create(
                    school_id=earned.school_id,
                    order=order,
                    order_item=earned.order_item,
                    product=earned.product,
                    entry_type=SchoolCommissionLedger.EntryType.REFUND_REVERSAL,
                    eligible_quantity=rev_qty,
                    eligible_amount_paise=rev_amt,
                    rule=earned.rule,
                    applied_rate_label=earned.applied_rate_label,
                    commission_paise=rev_comm,
                    status=SchoolCommissionLedger.Status.REVERSED,
                    idempotency_key=idem_key,
                    transaction_date=tx_date,
                    notes=reason[:255],
                )
                if refund_ratio == Decimal("1") and earned.status == SchoolCommissionLedger.Status.ELIGIBLE:
                    earned.status = SchoolCommissionLedger.Status.REVERSED
                    earned.save(update_fields=["status"])
                created.append(entry)
            except IntegrityError:
                continue
    return created


def record_exchange_adjustment(
    order: Order,
    order_item,
    *,
    old_amount_paise: int,
    new_amount_paise: int,
    exchange_tag: str,
) -> SchoolCommissionLedger | None:
    """
    Size exchanges without price change create no duplicate commission.
    Price-changing exchanges record the net commission difference.
    """
    delta_paise = int(new_amount_paise) - int(old_amount_paise)
    if delta_paise == 0 or not order.school_id:
        return None
    idem_key = f"exchange:{order.id}:{order_item.id}:{exchange_tag}"
    if SchoolCommissionLedger.objects.filter(idempotency_key=idem_key).exists():
        return None

    tx_date = timezone.localdate()
    rule = resolve_rule_for_date(order.school_id, tx_date)
    if rule is None:
        return None

    product = order_item.variant.product if order_item.variant_id else None
    sign = 1 if delta_paise > 0 else -1
    abs_comm, label = compute_item_commission(
        rule,
        product_id=product.id if product else None,
        category_id=product.category_id if product else None,
        quantity=order_item.quantity if rule.method != SchoolCommissionRule.Method.FIXED_PER_UNIT else 0,
        net_amount_paise=abs(delta_paise),
    )
    if abs_comm == 0:
        return None

    return SchoolCommissionLedger.objects.create(
        school_id=order.school_id,
        order=order,
        order_item=order_item,
        product=product,
        entry_type=SchoolCommissionLedger.EntryType.EXCHANGE_ADJUSTMENT,
        eligible_quantity=0,
        eligible_amount_paise=delta_paise,
        rule=rule,
        applied_rate_label=label,
        commission_paise=sign * abs_comm,
        status=SchoolCommissionLedger.Status.ELIGIBLE,
        idempotency_key=idem_key,
        transaction_date=tx_date,
        notes=f"Size exchange price delta ({delta_paise} paise)",
    )


def preview_backfill(school_id, date_from: date, date_to: date) -> dict:
    """Preview eligible DELIVERED+PAID orders in range that lack earned ledger entries."""
    orders = (
        Order.objects.filter(
            school_id=school_id,
            status=Order.Status.DELIVERED,
            payment_status=Order.PaymentStatus.PAID,
            created_at__date__gte=date_from,
            created_at__date__lte=date_to,
        )
        .prefetch_related("items__variant__product__category")
        .order_by("created_at")
    )
    already = set(
        SchoolCommissionLedger.objects.filter(
            school_id=school_id,
            entry_type=SchoolCommissionLedger.EntryType.EARNED,
        ).values_list("order_id", flat=True)
    )
    eligible_orders = 0
    estimated_commission_paise = 0
    for o in orders:
        if o.id in already:
            continue
        tx_date = o.created_at.date()
        rule = resolve_rule_for_date(school_id, tx_date)
        if rule is None:
            continue
        eligible_orders += 1
        items = list(o.items.all())
        tot = sum(
            _round_paise(Decimal(str(i.unit_price_snapshot)) * Decimal(i.quantity) * Decimal(100))
            for i in items
        )
        for item in items:
            prod = item.variant.product if item.variant_id else None
            net_p = _order_item_net_paise(o, item, tot)
            c_p, _ = compute_item_commission(
                rule,
                product_id=prod.id if prod else None,
                category_id=prod.category_id if prod else None,
                quantity=item.quantity,
                net_amount_paise=net_p,
            )
            estimated_commission_paise += c_p
    return {
        "eligible_orders": eligible_orders,
        "estimated_commission_paise": estimated_commission_paise,
    }


def apply_backfill(school_id, date_from: date, date_to: date) -> dict:
    orders = (
        Order.objects.filter(
            school_id=school_id,
            status=Order.Status.DELIVERED,
            payment_status=Order.PaymentStatus.PAID,
            created_at__date__gte=date_from,
            created_at__date__lte=date_to,
        )
        .prefetch_related("items__variant__product__category")
        .order_by("created_at")
    )
    entries_created = 0
    commission_paise = 0
    for o in orders:
        created = record_order_commission(o)
        entries_created += len(created)
        commission_paise += sum(e.commission_paise for e in created)
    return {
        "entries_created": entries_created,
        "commission_paise": commission_paise,
    }


def get_school_commission_balances(school_id, *, branch_id=None) -> dict:
    """Lifetime commission earned, paid, and pending balance for a school."""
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
        SchoolCommissionLedger.objects.filter(school_id=school_id)
        .aggregate(total=Sum("commission_paise"))["total"]
        or 0
    )
    paid = (
        SchoolSettlement.objects.filter(
            school_id=school_id,
            status__in=[SchoolSettlement.Status.COMPLETED, SchoolSettlement.Status.REVERSED],
        ).aggregate(total=Sum("amount_paise"))["total"]
        or 0
    )
    last_stl = (
        SchoolSettlement.objects.filter(
            school_id=school_id,
            status=SchoolSettlement.Status.COMPLETED,
        )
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
