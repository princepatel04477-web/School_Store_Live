"""
Recording money returned to families (whole or partial refunds, returns).

Every refund becomes one OrderRefund row. Retried webhooks and double clicks
cannot record a refund twice: Razorpay refunds are unique by refund id, staff
refunds by an idempotency key. Refunds above what was paid are refused.
After a refund is saved the school commission ledger is brought up to date.
"""

import logging
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum

from .models import Order, OrderItem, OrderRefund, PaymentEvent

log = logging.getLogger(__name__)


class RefundError(ValueError):
    pass


def _paid_paise(order: Order) -> int:
    return int((Decimal(str(order.total)) * 100).quantize(Decimal("1")))


def _sync_after_commit(order_id) -> None:
    def run():
        try:
            from partners.commission import sync_order_commission

            sync_order_commission(order_id)
        except Exception:  # noqa: BLE001 - the periodic sync retries
            log.exception("commission sync failed after refund on order %s", order_id)

    transaction.on_commit(run)


def record_refund(
    order: Order,
    *,
    amount_paise: int,
    quantity: int = 0,
    order_item: OrderItem | None = None,
    reason: str = "",
    source: str = OrderRefund.Source.STAFF,
    provider_refund_id: str | None = None,
    idempotency_key: str | None = None,
    user=None,
) -> tuple[OrderRefund, bool]:
    """Save one refund. Returns (refund, created); an exact repeat returns the first."""
    amount_paise = int(amount_paise or 0)
    quantity = int(quantity or 0)
    if amount_paise < 0 or quantity < 0:
        raise RefundError("Refund amount and quantity cannot be negative.")
    if amount_paise == 0 and quantity == 0:
        raise RefundError("Enter a refund amount or a returned quantity.")
    if order_item is not None and order_item.order_id != order.id:
        raise RefundError("That item is not part of this order.")
    if quantity and order_item is None:
        raise RefundError("Choose the item that was returned.")

    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if provider_refund_id:
            found = OrderRefund.objects.filter(provider_refund_id=provider_refund_id).first()
            if found:
                return found, False
        if idempotency_key:
            found = OrderRefund.objects.filter(idempotency_key=idempotency_key).first()
            if found:
                return found, False

        refunded = OrderRefund.objects.filter(order=locked).aggregate(s=Sum("amount_paise"))["s"] or 0
        if refunded + amount_paise > _paid_paise(locked):
            raise RefundError(
                f"Refunds would total more than the order value (already refunded {refunded} paise)."
            )
        if quantity:
            returned = (
                OrderRefund.objects.filter(order_item=order_item).aggregate(s=Sum("quantity"))["s"] or 0
            )
            if returned + quantity > order_item.quantity:
                raise RefundError(
                    f"Only {order_item.quantity - returned} unit(s) of this item can still be returned."
                )
        try:
            with transaction.atomic():
                refund = OrderRefund.objects.create(
                    order=locked,
                    order_item=order_item,
                    amount_paise=amount_paise,
                    quantity=quantity,
                    reason=(reason or "")[:255],
                    source=source,
                    provider_refund_id=provider_refund_id or None,
                    idempotency_key=idempotency_key or None,
                    created_by=user if getattr(user, "is_authenticated", False) else None,
                )
        except IntegrityError:
            existing = OrderRefund.objects.filter(provider_refund_id=provider_refund_id).first() if provider_refund_id else None
            existing = existing or (
                OrderRefund.objects.filter(idempotency_key=idempotency_key).first() if idempotency_key else None
            )
            if existing:
                return existing, False
            raise
        _sync_after_commit(locked.id)
    return refund, True


def _find_order(payload: dict) -> Order | None:
    payment = (payload.get("payment") or {}).get("entity") or {}
    refund = (payload.get("refund") or {}).get("entity") or {}
    payment_id = refund.get("payment_id") or payment.get("id") or ""
    razorpay_order_id = payment.get("order_id") or ""
    order = None
    if razorpay_order_id:
        order = Order.objects.filter(razorpay_order_id=razorpay_order_id).first()
    if order is None and payment_id:
        order = (
            Order.objects.filter(razorpay_payment_id=payment_id).first()
            or Order.objects.filter(payment_attempts__razorpay_payment_id=payment_id).first()
        )
    return order


def record_razorpay_refund(data: dict) -> OrderRefund | None:
    """Handle a refund.processed notification body. None if it cannot be matched."""
    payload = data.get("payload") or {}
    refund = (payload.get("refund") or {}).get("entity") or {}
    refund_id = refund.get("id") or ""
    if not refund_id:
        return None
    order = _find_order(payload)
    if order is None:
        return None
    obj, _ = record_refund(
        order,
        amount_paise=int(refund.get("amount") or 0),
        reason="Razorpay refund",
        source=OrderRefund.Source.RAZORPAY,
        provider_refund_id=refund_id,
    )
    return obj


def import_refund_events(since=None) -> int:
    """
    Pick up refund.processed notifications stored by any webhook handler,
    including the Supabase one, which keeps them in the same table but does not
    act on them. Already-recorded refunds are skipped by refund id.
    """
    qs = PaymentEvent.objects.filter(event_type="refund.processed")
    if since is not None:
        qs = qs.filter(received_at__gte=since)
    made = 0
    for event in qs.order_by("received_at"):
        try:
            payload = event.payload if isinstance(event.payload, dict) else {}
            refund_id = (((payload.get("payload") or {}).get("refund") or {}).get("entity") or {}).get("id")
            if refund_id and OrderRefund.objects.filter(provider_refund_id=refund_id).exists():
                continue
            if record_razorpay_refund(payload):
                made += 1
        except RefundError:
            log.warning("refund event %s refused", event.event_id, exc_info=True)
    return made
