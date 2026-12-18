"""
School Partner sales figures.

Sales come from the same per-line calculation the commission engine uses
(partners.commission.line_states): after order discounts, price-changing
exchanges, partial refunds and returns. So for a school with a commission rule,
net sales here equal the eligible amounts in the commission ledger, and the
dashboard, the ledger and every downloaded report agree.

A sale counts once it is delivered and paid (cash on delivery: delivered).
Each order line is counted once, so a set ordered as one line is one line, and
accessories are counted as their own lines, never twice.
"""

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from django.db.models import Prefetch, Sum
from django.utils import timezone

from orders.models import Order, OrderItem, OrderItemExchange, OrderRefund
from .commission import (
    get_school_commission_balances,
    is_commission_eligible,
    line_states,
    order_date,
    resolve_rule_for_date,
)
from .models import SchoolCommissionLedger, SchoolSettlement


def resolve_date_range(
    preset: str | None = None,
    date_from_str: str | None = None,
    date_to_str: str | None = None,
) -> tuple[date, date, str]:
    today = timezone.localdate()
    p = (preset or "").strip().lower()

    if date_from_str and date_to_str and (not p or p == "custom"):
        try:
            d_from = date.fromisoformat(date_from_str)
            d_to = date.fromisoformat(date_to_str)
        except ValueError:
            from rest_framework.exceptions import ValidationError

            raise ValidationError({"date_from": "Dates must be YYYY-MM-DD."})
        if d_from > d_to:
            d_from, d_to = d_to, d_from
        return d_from, d_to, "custom"

    if p == "today":
        return today, today, "today"
    if p == "yesterday":
        y = today - timedelta(days=1)
        return y, y, "yesterday"
    if p in ("7d", "last_7_days"):
        return today - timedelta(days=6), today, "7d"
    if p in ("this_month",):
        return today.replace(day=1), today, "this_month"
    if p in ("prev_month", "previous_month"):
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        return last_prev.replace(day=1), last_prev, "prev_month"
    if p in ("academic_session", "financial_year"):
        # Both run April to March in India.
        start_year = today.year if today.month >= 4 else today.year - 1
        return date(start_year, 4, 1), today, p

    return today - timedelta(days=29), today, "30d"


def _day_bounds(date_from: date, date_to: date):
    start = timezone.make_aware(datetime.combine(date_from, time.min))
    end = timezone.make_aware(datetime.combine(date_to + timedelta(days=1), time.min))
    return start, end


def _orders(school_id, date_from: date | None = None, date_to: date | None = None, *, branch_id=None):
    qs = Order.objects.filter(school_id=school_id)
    if branch_id:
        qs = qs.filter(branch_id=branch_id)
    if date_from and date_to:
        start, end = _day_bounds(date_from, date_to)
        qs = qs.filter(created_at__gte=start, created_at__lt=end)
    return qs


def sold_lines(school_id, date_from: date | None = None, date_to: date | None = None, *, branch_id=None) -> list[dict]:
    """Every line of every delivered and paid order of the school in the period."""
    orders = (
        _orders(school_id, date_from, date_to, branch_id=branch_id)
        .filter(status=Order.Status.DELIVERED)
        .select_related("student")
        .prefetch_related(
            Prefetch(
                "items",
                queryset=OrderItem.objects.select_related("variant__product__category", "category").order_by("id"),
            ),
            Prefetch("items__exchanges", queryset=OrderItemExchange.objects.order_by("created_at")),
            Prefetch("refunds", queryset=OrderRefund.objects.all()),
        )
        .order_by("created_at")
    )
    out = []
    for o in orders:
        if not is_commission_eligible(o):
            continue
        sale_day = order_date(o)
        class_name = o.student_class or (o.student.class_name if o.student_id else "") or "Unassigned"
        for st in line_states(o, list(o.items.all()), list(o.refunds.all())):
            product = st.item.variant.product if st.item.variant_id else None
            category = (product.category if product and product.category_id else None) or st.item.category
            out.append({
                "order_id": str(o.id),
                "sale_date": sale_day,
                "class_name": class_name,
                "product_id": str(product.id) if product else "",
                "product_name": product.name if product else "Item",
                "image_url": (product.images[0] if product and product.images else "") if product else "",
                "category": category.name if category else "Uncategorised",
                "quantity": st.quantity,
                "returned_quantity": st.refunded_quantity,
                "net_quantity": st.remaining_quantity,
                "gross_paise": st.effective_net_paise,
                "refunded_paise": st.refunded_paise,
                "net_paise": st.remaining_paise,
            })
    return out


def school_sales_totals(school_id, date_from: date | None = None, date_to: date | None = None, *, branch_id=None) -> dict:
    lines = sold_lines(school_id, date_from, date_to, branch_id=branch_id)
    kept_orders = {ln["order_id"] for ln in lines if ln["net_quantity"] > 0 or ln["net_paise"] > 0}
    return {
        "orders": len(kept_orders),
        "units": sum(ln["net_quantity"] for ln in lines),
        "net_sales_paise": sum(ln["net_paise"] for ln in lines),
    }


def _ledger(school_id, date_from: date, date_to: date, *, branch_id=None):
    qs = SchoolCommissionLedger.objects.filter(
        school_id=school_id, transaction_date__gte=date_from, transaction_date__lte=date_to
    )
    return qs.filter(order__branch_id=branch_id) if branch_id else qs


def get_school_dashboard_summary(school, date_from: date, date_to: date, *, branch_id=None) -> dict:
    totals = school_sales_totals(school.id, date_from, date_to, branch_id=branch_id)
    period_ledger = _ledger(school.id, date_from, date_to, branch_id=branch_id)
    gross_earned = period_ledger.filter(commission_paise__gt=0).aggregate(s=Sum("commission_paise"))["s"] or 0
    adjustments = period_ledger.filter(commission_paise__lt=0).aggregate(s=Sum("commission_paise"))["s"] or 0
    if branch_id:
        # A campus login sees only the payments allocated to its own orders.
        from .models import SchoolSettlementAllocation

        period_paid = (
            SchoolSettlementAllocation.objects.filter(
                ledger_entry__school_id=school.id,
                ledger_entry__order__branch_id=branch_id,
                settlement__status=SchoolSettlement.Status.COMPLETED,
                settlement__payment_date__gte=date_from,
                settlement__payment_date__lte=date_to,
            ).aggregate(s=Sum("allocated_paise"))["s"]
            or 0
        )
    else:
        period_paid = (
            SchoolSettlement.objects.filter(
                school_id=school.id,
                status__in=[SchoolSettlement.Status.COMPLETED, SchoolSettlement.Status.REVERSED],
                payment_date__gte=date_from,
                payment_date__lte=date_to,
            ).aggregate(s=Sum("amount_paise"))["s"]
            or 0
        )

    balances = get_school_commission_balances(school.id, branch_id=branch_id)
    today = timezone.localdate()
    rule = resolve_rule_for_date(school.id, today)
    rule_summary = None
    if rule:
        rule_summary = {
            "id": str(rule.id),
            "method": rule.method,
            "method_label": rule.get_method_display(),
            "default_rate_percent": str(rule.default_rate_percent),
            "fixed_amount_paise": rule.fixed_amount_paise,
            "effective_from": rule.effective_from.isoformat(),
            "effective_to": rule.effective_to.isoformat() if rule.effective_to else None,
            "override_count": rule.items.count(),
        }

    ay_start = today.year if today.month >= 4 else today.year - 1
    return {
        "school": {
            "id": str(school.id),
            "name": school.name,
            "code": school.code,
            "city": school.city.name if school.city else "",
            "state": school.city.state if school.city else "",
            "logo_url": school.logo_url or "",
            "academic_session": f"{ay_start}-{str(ay_start + 1)[-2:]}",
        },
        "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
        "kpis": {
            "total_uniforms_sold": totals["units"],
            "total_orders": totals["orders"],
            "total_net_sales_paise": totals["net_sales_paise"],
            "period_gross_commission_paise": int(gross_earned),
            "period_refund_adjustments_paise": int(adjustments),
            "period_net_commission_paise": int(gross_earned) + int(adjustments),
            "period_paid_paise": int(period_paid),
            "commission_earned_paise": balances["lifetime_earned_paise"],
            "commission_paid_paise": balances["lifetime_paid_paise"],
            "pending_commission_paise": balances["pending_commission_paise"],
            "last_settlement_date": balances["last_settlement_date"],
        },
        "commission_configured": rule is not None
        or SchoolCommissionLedger.objects.filter(school_id=school.id).exists(),
        "active_commission_rule": rule_summary,
        "last_updated": timezone.now().isoformat(),
    }


def get_sales_trend(school_id, date_from: date, date_to: date, *, branch_id=None) -> list[dict]:
    monthly = (date_to - date_from).days + 1 > 62
    buckets = defaultdict(lambda: {"units": 0, "sales_paise": 0, "commission_paise": 0})

    def key(d: date) -> str:
        return d.strftime("%Y-%m") if monthly else d.isoformat()

    for ln in sold_lines(school_id, date_from, date_to, branch_id=branch_id):
        b = buckets[key(ln["sale_date"])]
        b["units"] += ln["net_quantity"]
        b["sales_paise"] += ln["net_paise"]
    for row in _ledger(school_id, date_from, date_to, branch_id=branch_id).values("transaction_date").annotate(c=Sum("commission_paise")):
        buckets[key(row["transaction_date"])]["commission_paise"] += int(row["c"] or 0)
    return [{"date": k, **v} for k, v in sorted(buckets.items())]


def get_product_wise_sales(school_id, date_from: date, date_to: date, *, branch_id=None) -> list[dict]:
    rows: dict[str, dict] = {}
    for ln in sold_lines(school_id, date_from, date_to, branch_id=branch_id):
        r = rows.setdefault(ln["product_id"] or ln["product_name"], {
            "product_id": ln["product_id"],
            "product_name": ln["product_name"],
            "image_url": ln["image_url"],
            "category": ln["category"],
            "quantity_sold": 0,
            "returned_quantity": 0,
            "net_quantity_sold": 0,
            "net_sales_paise": 0,
            "commission_paise": 0,
        })
        r["quantity_sold"] += ln["quantity"]
        r["returned_quantity"] += ln["returned_quantity"]
        r["net_quantity_sold"] += ln["net_quantity"]
        r["net_sales_paise"] += ln["net_paise"]
    for c in _ledger(school_id, date_from, date_to, branch_id=branch_id).values("product_id", "product__name").annotate(s=Sum("commission_paise")):
        pid = str(c["product_id"]) if c["product_id"] else (c["product__name"] or "Item")
        r = rows.setdefault(pid, {
            "product_id": pid, "product_name": c["product__name"] or "Item", "image_url": "", "category": "",
            "quantity_sold": 0, "returned_quantity": 0, "net_quantity_sold": 0, "net_sales_paise": 0,
            "commission_paise": 0,
        })
        r["commission_paise"] += int(c["s"] or 0)
    return sorted(rows.values(), key=lambda r: (-r["net_sales_paise"], r["product_name"]))


def get_class_wise_sales(school_id, date_from: date, date_to: date, *, branch_id=None) -> list[dict]:
    """By class only: no student or parent personal information leaves here."""
    rows: dict[str, dict] = {}
    orders_by_class: dict[str, set] = defaultdict(set)
    for ln in sold_lines(school_id, date_from, date_to, branch_id=branch_id):
        r = rows.setdefault(ln["class_name"], {
            "class_name": ln["class_name"], "units_sold": 0, "orders": 0, "net_sales_paise": 0, "commission_paise": 0,
        })
        r["units_sold"] += ln["net_quantity"]
        r["net_sales_paise"] += ln["net_paise"]
        if ln["net_quantity"] > 0 or ln["net_paise"] > 0:
            orders_by_class[ln["class_name"]].add(ln["order_id"])
    comm = (
        _ledger(school_id, date_from, date_to, branch_id=branch_id)
        .values("order__student_class", "order__student__class_name")
        .annotate(s=Sum("commission_paise"))
    )
    for c in comm:
        name = c["order__student_class"] or c["order__student__class_name"] or "Unassigned"
        r = rows.setdefault(name, {"class_name": name, "units_sold": 0, "orders": 0, "net_sales_paise": 0, "commission_paise": 0})
        r["commission_paise"] += int(c["s"] or 0)
    for name, r in rows.items():
        r["orders"] = len(orders_by_class.get(name, ()))
    return sorted(rows.values(), key=_class_sort_key)


def _class_sort_key(row):
    """Class 2 before Class 10; names without a number (Nursery, Unassigned) after, alphabetically."""
    import re

    m = re.search(r"\d+", row["class_name"])
    return (0, int(m.group()), row["class_name"]) if m else (1, 0, row["class_name"])


def get_returns_and_cancellations(school_id, date_from: date, date_to: date, *, branch_id=None) -> dict:
    period = _orders(school_id, date_from, date_to, branch_id=branch_id)
    cancelled = period.filter(status=Order.Status.CANCELLED)
    returned = period.filter(status__in=[Order.Status.RETURNED, Order.Status.REFUNDED])
    cancelled_units = OrderItem.objects.filter(order__in=cancelled).aggregate(u=Sum("quantity"))["u"] or 0
    returned_whole = OrderItem.objects.filter(order__in=returned).aggregate(u=Sum("quantity"))["u"] or 0
    start, end = _day_bounds(date_from, date_to)
    refunds = OrderRefund.objects.filter(order__school_id=school_id, created_at__gte=start, created_at__lt=end)
    if branch_id:
        refunds = refunds.filter(order__branch_id=branch_id)
    partial_units = refunds.filter(order__status=Order.Status.DELIVERED).aggregate(u=Sum("quantity"))["u"] or 0
    refunded = refunds.aggregate(s=Sum("amount_paise"))["s"] or 0
    adjustments = (
        _ledger(school_id, date_from, date_to, branch_id=branch_id).filter(commission_paise__lt=0).aggregate(s=Sum("commission_paise"))["s"]
        or 0
    )
    return {
        "cancelled_orders": cancelled.count(),
        "cancelled_units": int(cancelled_units),
        "returned_orders": returned.count(),
        "returned_units": int(returned_whole) + int(partial_units),
        "refunded_amount_paise": int(refunded),
        "commission_adjustments_paise": int(adjustments),
    }
