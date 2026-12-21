from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from django.db.models import Count, DecimalField, F, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone

from orders.models import Order, OrderItem
from .commission import get_school_commission_balances, resolve_rule_for_date
from .models import SchoolCommissionLedger


def _to_paise(val) -> int:
    if val is None:
        return 0
    return int((Decimal(str(val)) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def resolve_date_range(
    preset: str | None = None,
    date_from_str: str | None = None,
    date_to_str: str | None = None,
) -> tuple[date, date, str]:
    today = timezone.localdate()
    p = (preset or "").strip().lower()

    if date_from_str and date_to_str and (not p or p == "custom"):
        d_from = date.fromisoformat(date_from_str)
        d_to = date.fromisoformat(date_to_str)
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
        start_year = today.year if today.month >= 4 else today.year - 1
        return date(start_year, 4, 1), today, p

    # Default: last 30 days
    return today - timedelta(days=29), today, "30d"


def _eligible_orders_qs(school_id, date_from: date, date_to: date, *, branch_id=None):
    return Order.objects.filter(**({"branch_id": branch_id} if branch_id else {}),
        school_id=school_id,
        status=Order.Status.DELIVERED,
        payment_status=Order.PaymentStatus.PAID,
        created_at__date__gte=date_from,
        created_at__date__lte=date_to,
    )


def get_school_dashboard_summary(school, date_from: date, date_to: date, *, branch_id=None) -> dict:
    orders_qs = _eligible_orders_qs(school.id, date_from, date_to, branch_id=branch_id)
    order_agg = orders_qs.aggregate(
        total_orders=Count("id"),
        total_subtotal=Sum("subtotal"),
        total_amount=Sum("total"),
    )
    units_sold = (
        OrderItem.objects.filter(order__in=orders_qs).aggregate(u=Sum("quantity"))["u"] or 0
    )

    period_ledger = SchoolCommissionLedger.objects.filter(**({"order__branch_id": branch_id} if branch_id else {}),
        school_id=school.id,
        transaction_date__gte=date_from,
        transaction_date__lte=date_to,
    )
    gross_earned = (
        period_ledger.filter(commission_paise__gt=0).aggregate(s=Sum("commission_paise"))["s"] or 0
    )
    refund_adj = (
        period_ledger.filter(commission_paise__lt=0).aggregate(s=Sum("commission_paise"))["s"] or 0
    )
    net_period_comm = int(gross_earned) + int(refund_adj)

    balances = get_school_commission_balances(school.id, branch_id=branch_id)
    rule = resolve_rule_for_date(school.id, timezone.localdate())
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
        }

    # Academic session label (Apr-Mar)
    today = timezone.localdate()
    ay_start = today.year if today.month >= 4 else today.year - 1
    academic_session = f"{ay_start}-{str(ay_start + 1)[-2:]}"

    return {
        "school": {
            "id": str(school.id),
            "name": school.name,
            "code": school.code,
            "city": school.city.name if school.city else "",
            "state": school.city.state if school.city else "",
            "logo_url": school.logo_url or "",
            "academic_session": academic_session,
        },
        "period": {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
        },
        "kpis": {
            "total_uniforms_sold": int(units_sold),
            "total_orders": int(order_agg["total_orders"] or 0),
            "total_net_sales_paise": _to_paise(order_agg["total_subtotal"]),
            "period_gross_commission_paise": int(gross_earned),
            "period_refund_adjustments_paise": int(refund_adj),
            "period_net_commission_paise": int(net_period_comm),
            "commission_earned_paise": balances["lifetime_earned_paise"],
            "commission_paid_paise": balances["lifetime_paid_paise"],
            "pending_commission_paise": balances["pending_commission_paise"],
            "last_settlement_date": balances["last_settlement_date"],
        },
        "active_commission_rule": rule_summary,
        "last_updated": timezone.now().isoformat(),
    }


def get_sales_trend(school_id, date_from: date, date_to: date, *, branch_id=None) -> list[dict]:
    span = (date_to - date_from).days + 1
    monthly = span > 62
    orders_qs = _eligible_orders_qs(school_id, date_from, date_to, branch_id=branch_id)
    trunc_fn = TruncMonth("order__created_at") if monthly else TruncDate("order__created_at")

    line_expr = F("quantity") * F("unit_price_snapshot")
    item_rows = (
        OrderItem.objects.filter(order__in=orders_qs)
        .annotate(bucket=trunc_fn)
        .values("bucket")
        .annotate(units=Sum("quantity"), sales=Sum(line_expr, output_field=DecimalField(max_digits=14, decimal_places=2)))
        .order_by("bucket")
    )

    comm_trunc = TruncMonth("transaction_date") if monthly else TruncDate("transaction_date")
    comm_rows = (
        SchoolCommissionLedger.objects.filter(**({"order__branch_id": branch_id} if branch_id else {}),
            school_id=school_id,
            transaction_date__gte=date_from,
            transaction_date__lte=date_to,
        )
        .annotate(bucket=comm_trunc)
        .values("bucket")
        .annotate(comm=Sum("commission_paise"))
    )
    comm_map = {str(r["bucket"])[:10]: int(r["comm"] or 0) for r in comm_rows}

    out = []
    for r in item_rows:
        key = str(r["bucket"])[:10]
        out.append({
            "date": key[:7] if monthly else key,
            "units": int(r["units"] or 0),
            "sales_paise": _to_paise(r["sales"]),
            "commission_paise": comm_map.get(key, 0),
        })
    return out


def get_product_wise_sales(school_id, date_from: date, date_to: date, *, branch_id=None) -> list[dict]:
    sold_orders = _eligible_orders_qs(school_id, date_from, date_to, branch_id=branch_id)
    line_expr = F("quantity") * F("unit_price_snapshot")
    sold_rows = (
        OrderItem.objects.filter(order__in=sold_orders)
        .values(
            "variant__product_id",
            "variant__product__name",
            "variant__product__images",
            "variant__product__category__name",
        )
        .annotate(qty_sold=Sum("quantity"), sales=Sum(line_expr, output_field=DecimalField(max_digits=14, decimal_places=2)))
        .order_by("-sales")
    )

    returned_orders = Order.objects.filter(**({"branch_id": branch_id} if branch_id else {}),
        school_id=school_id,
        status__in=[Order.Status.RETURNED, Order.Status.REFUNDED],
        created_at__date__gte=date_from,
        created_at__date__lte=date_to,
    )
    ret_rows = (
        OrderItem.objects.filter(order__in=returned_orders)
        .values("variant__product_id")
        .annotate(qty_ret=Sum("quantity"))
    )
    ret_map = {str(r["variant__product_id"]): int(r["qty_ret"] or 0) for r in ret_rows}

    comm_rows = (
        SchoolCommissionLedger.objects.filter(**({"order__branch_id": branch_id} if branch_id else {}),
            school_id=school_id,
            transaction_date__gte=date_from,
            transaction_date__lte=date_to,
        )
        .values("product_id")
        .annotate(comm=Sum("commission_paise"))
    )
    comm_map = {str(r["product_id"]): int(r["comm"] or 0) for r in comm_rows if r["product_id"]}

    out = []
    for r in sold_rows:
        pid = str(r["variant__product_id"])
        qty_sold = int(r["qty_sold"] or 0)
        qty_ret = ret_map.get(pid, 0)
        out.append({
            "product_id": pid,
            "product_name": r["variant__product__name"] or "Product",
            "image_url": (r["variant__product__images"] or [""])[0],
            "category": r["variant__product__category__name"] or "Uncategorized",
            "quantity_sold": qty_sold,
            "returned_quantity": qty_ret,
            "net_quantity_sold": max(qty_sold - qty_ret, 0),
            "net_sales_paise": _to_paise(r["sales"]),
            "commission_paise": comm_map.get(pid, 0),
        })
    return out


def get_class_wise_sales(school_id, date_from: date, date_to: date, *, branch_id=None) -> list[dict]:
    """Aggregated sales by class only — zero student or parent personal information."""
    sold_orders = _eligible_orders_qs(school_id, date_from, date_to, branch_id=branch_id)
    line_expr = F("quantity") * F("unit_price_snapshot")
    rows = (
        OrderItem.objects.filter(order__in=sold_orders)
        .values("order__student__class_name")
        .annotate(
            units=Sum("quantity"),
            orders=Count("order_id", distinct=True),
            sales=Sum(line_expr, output_field=DecimalField(max_digits=14, decimal_places=2)),
        )
        .order_by("order__student__class_name")
    )
    comm_rows = (
        SchoolCommissionLedger.objects.filter(**({"order__branch_id": branch_id} if branch_id else {}),
            school_id=school_id,
            transaction_date__gte=date_from,
            transaction_date__lte=date_to,
        )
        .values("order__student__class_name")
        .annotate(comm=Sum("commission_paise"))
    )
    comm_map = {(r["order__student__class_name"] or "Unassigned"): int(r["comm"] or 0) for r in comm_rows}

    out = []
    for r in rows:
        cls_name = r["order__student__class_name"] or "Unassigned"
        out.append({
            "class_name": cls_name,
            "units_sold": int(r["units"] or 0),
            "orders": int(r["orders"] or 0),
            "net_sales_paise": _to_paise(r["sales"]),
            "commission_paise": comm_map.get(cls_name, 0),
        })
    return out


def get_returns_and_cancellations(school_id, date_from: date, date_to: date, *, branch_id=None) -> dict:
    cancelled = Order.objects.filter(**({"branch_id": branch_id} if branch_id else {}),
        school_id=school_id,
        status=Order.Status.CANCELLED,
        created_at__date__gte=date_from,
        created_at__date__lte=date_to,
    )
    returned = Order.objects.filter(**({"branch_id": branch_id} if branch_id else {}),
        school_id=school_id,
        status__in=[Order.Status.RETURNED, Order.Status.REFUNDED],
        created_at__date__gte=date_from,
        created_at__date__lte=date_to,
    )
    cancelled_units = OrderItem.objects.filter(order__in=cancelled).aggregate(u=Sum("quantity"))["u"] or 0
    returned_units = OrderItem.objects.filter(order__in=returned).aggregate(u=Sum("quantity"))["u"] or 0
    refunded_amount = returned.aggregate(s=Sum("total"))["s"] or 0
    comm_adj = (
        SchoolCommissionLedger.objects.filter(**({"order__branch_id": branch_id} if branch_id else {}),
            school_id=school_id,
            transaction_date__gte=date_from,
            transaction_date__lte=date_to,
            commission_paise__lt=0,
        ).aggregate(s=Sum("commission_paise"))["s"]
        or 0
    )
    return {
        "cancelled_units": int(cancelled_units),
        "returned_units": int(returned_units),
        "refunded_amount_paise": _to_paise(refunded_amount),
        "commission_adjustments_paise": int(comm_adj),
    }
