from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Now
from django.utils import timezone

from inventory.models import StockBalance, StockMovement
from inventory.services import order_stock_cities

from .models import Order, OrderStatusEvent, PaymentAttempt, PaymentEvent, PaymentReview
from .payment import RazorpayGateway
from .payment_view import HOLD_DURATION, check_provider
from .status import apply_provider_payment


@shared_task
def send_order_confirmation(order_id):
    """Texts the parent their order number. Runs after commit, never inside checkout."""
    from accounts.sms import send_order_confirmation as send_sms
    from common.phone import normalize_in_mobile

    order = (
        Order.objects.select_related("parent", "payer")
        .only("order_number", "total", "parent__phone", "payer__phone")
        .get(pk=order_id)
    )
    recipient = order.parent or order.payer
    phone = normalize_in_mobile(recipient.phone if recipient else "")
    return send_sms(phone, order.order_number, order.total)


@shared_task
def refresh_order_summary(order_id):
    from analytics.tasks import refresh_daily_sales_summary

    order = Order.objects.only("created_at").get(pk=order_id)
    local_date = timezone.localtime(order.created_at).date()
    return refresh_daily_sales_summary(local_date.isoformat())


@shared_task
def release_expired_reservation(order_id):
    """
    Release unpaid city stock exactly once after the 15-minute reservation window (Section 6).
    Locks the order row. While holding lock, fetches payments from Razorpay and decides.
    """
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_id)

        # COD orders never expire unpaid
        if order.payment_method == Order.PaymentMethod.CASH_ON_DELIVERY:
            return False

        # Already paid or final status
        if order.payment_status == Order.PaymentStatus.PAID or order.status in (
            Order.Status.CANCELLED,
            Order.Status.RETURNED,
            Order.Status.CONFIRMED,
            Order.Status.PROCESSING,
            Order.Status.PACKED,
            Order.Status.DISPATCHED,
            Order.Status.DELIVERED,
        ):
            return False

        now = timezone.now()
        if (order.hold_expires_at or order.created_at + HOLD_DURATION) > now:
            return False
        if not check_provider(order, PaymentAttempt.Source.EXPIRY_CHECK):
            if order.created_at <= now - timedelta(hours=2):
                PaymentReview.objects.get_or_create(order=order, reason=PaymentReview.Reason.RECONCILE_STUCK)
            return False
        if order.payment_status == Order.PaymentStatus.PAID:
            return False
        if order.payment_attempts.filter(
            status__in=[
                PaymentAttempt.Status.AUTHORIZED, PaymentAttempt.Status.CREATED,
                PaymentAttempt.Status.CAPTURED, PaymentAttempt.Status.REFUNDED,
            ],
        ).exists():
            order.hold_expires_at = now + timedelta(minutes=5)
            order.save(update_fields=["hold_expires_at", "updated_at"])
            return False

        # No attempts, or only failed ones: release stock exactly as today
        items = list(order.items.only("variant_id", "quantity").order_by("variant_id"))

        stock_city_id = order_stock_cities([order.id]).get(order.id, order.city_id)
        movements = []
        for item in items:
            restored = StockBalance.objects.filter(
                city_id=stock_city_id, variant_id=item.variant_id
            ).update(
                stock_quantity=F("stock_quantity") + item.quantity,
                updated_at=Now(),
            )
            if not restored:
                raise StockBalance.DoesNotExist(
                    "Cannot release reservation because a city stock balance is missing."
                )
            movements.append(
                StockMovement(
                    variant_id=item.variant_id,
                    city_id=stock_city_id,
                    school_id=order.school_id,
                    quantity_change=item.quantity,
                    reason=StockMovement.Reason.ORDER_CANCELLED,
                    reference_order=order,
                )
            )
        StockMovement.objects.bulk_create(movements)
        order.status = Order.Status.CANCELLED
        order.cancel_reason = "PAYMENT_EXPIRED"
        order.save(update_fields=["status", "cancel_reason", "updated_at"])
        OrderStatusEvent.objects.create(
            order=order,
            status=order.status,
            note="Payment reservation expired.",
        )
        transaction.on_commit(lambda o=str(order.id): send_order_status_push.delay(o, Order.Status.CANCELLED))
        return True


@shared_task(name="orders.sweep_expired_reservations")
def sweep_expired_reservations():
    """Runs every 5 minutes via Celery beat: sweeps unpaid ONLINE orders past their 15-minute hold."""
    cutoff = timezone.now() - timedelta(minutes=15)
    expired_orders = list(
        Order.objects.filter(
            payment_method=Order.PaymentMethod.ONLINE,
            status__in=[Order.Status.PLACED, Order.Status.PENDING],
        )
        .filter(Q(hold_expires_at__lte=timezone.now()) | Q(hold_expires_at__isnull=True, created_at__lte=cutoff))
        .exclude(payment_status=Order.PaymentStatus.PAID)
        .values_list("id", flat=True)
    )
    results = []
    for oid in expired_orders:
        results.append(release_expired_reservation(str(oid)))
    return results


@shared_task(name="orders.reprocess_payment_events")
def reprocess_payment_events():
    """
    Runs every minute via Celery beat (Section 4).
    Reprocesses RETRY and UNMATCHED events whose next_try_at has passed, with backoff.
    An event still unmatched after 24 hours opens one UNMATCHED_EVENT review item.
    """
    now = timezone.now()
    events = list(
        PaymentEvent.objects.filter(
            state__in=[PaymentEvent.State.RETRY, PaymentEvent.State.UNMATCHED],
        ).filter(
            Q(next_try_at__isnull=True) | Q(next_try_at__lte=now)
        ).order_by("received_at")[:100]
    )

    backoff_delays = [1, 2, 5, 10, 30]

    for event in events:
        try:
            with transaction.atomic():
                ev = PaymentEvent.objects.select_for_update().get(pk=event.pk)
                if ev.state not in (PaymentEvent.State.RETRY, PaymentEvent.State.UNMATCHED):
                    continue

                # If unmatched for > 24 hours, open UNMATCHED_EVENT review item
                if ev.state == PaymentEvent.State.UNMATCHED and ev.received_at <= now - timedelta(hours=24):
                    PaymentReview.objects.get_or_create(
                        order=None,
                        reason=PaymentReview.Reason.UNMATCHED_EVENT,
                        payment_id=ev.razorpay_payment_id or ev.event_id,
                    )

                # Attempt to find store order
                store_order = None
                if ev.razorpay_order_id:
                    store_order = Order.objects.filter(razorpay_order_id=ev.razorpay_order_id).first()
                if not store_order and isinstance(ev.payload, dict):
                    notes = (
                        ev.payload.get("payload", {}).get("payment", {}).get("entity", {}).get("notes", {})
                        or ev.payload.get("payload", {}).get("order", {}).get("entity", {}).get("notes", {})
                    )
                    if isinstance(notes, dict) and notes.get("store_order_id"):
                        store_order = Order.objects.filter(id=notes["store_order_id"]).first()

                if not store_order:
                    # Still unmatched
                    ev.state = PaymentEvent.State.UNMATCHED
                    delay_min = backoff_delays[min(ev.tries, len(backoff_delays) - 1)]
                    ev.tries += 1
                    ev.next_try_at = now + timedelta(minutes=delay_min)
                    ev.save(update_fields=["state", "tries", "next_try_at"])
                    continue

                # Order matched! Process the event
                payload = ev.payload or {}
                if ev.event_type == "refund.processed":
                    from .refunds import record_razorpay_refund

                    record_razorpay_refund(payload if isinstance(payload, dict) else {})
                    ev.state = PaymentEvent.State.PROCESSED
                    ev.save(update_fields=["state"])
                    continue
                p_entity = (
                    payload.get("payload", {}).get("payment", {}).get("entity", {})
                    if isinstance(payload, dict)
                    else {}
                )
                if not p_entity:
                    p_entity = {
                        "id": ev.razorpay_payment_id or f"pay_for_{ev.razorpay_order_id}",
                        "order_id": ev.razorpay_order_id,
                        "amount": ev.amount,
                        "currency": ev.currency,
                        "status": "captured" if ev.event_type in ("payment.captured", "order.paid") else "authorized",
                    }
                elif ev.event_type in ("payment.captured", "order.paid"):
                    p_entity.setdefault("status", "captured")
                elif ev.event_type == "payment.authorized":
                    p_entity.setdefault("status", "authorized")
                elif ev.event_type == "payment.failed":
                    p_entity.setdefault("status", "failed")

                apply_provider_payment(store_order, p_entity, PaymentAttempt.Source.WEBHOOK)
                ev.state = PaymentEvent.State.PROCESSED
                ev.save(update_fields=["state"])

        except Exception as exc:
            with transaction.atomic():
                ev = PaymentEvent.objects.select_for_update().get(pk=event.pk)
                ev.state = PaymentEvent.State.RETRY
                delay_min = backoff_delays[min(ev.tries, len(backoff_delays) - 1)]
                ev.tries += 1
                ev.last_error = str(exc)
                ev.next_try_at = now + timedelta(minutes=delay_min)
                ev.save(update_fields=["state", "tries", "last_error", "next_try_at"])


@shared_task(name="orders.clear_fit_data")
def clear_old_fit_data():
    """Daily: clear height and weight from finished orders (see orders/fit_retention.py)."""
    from .fit_retention import clear_fit_data

    return clear_fit_data()


@shared_task(name="orders.send_order_status_push")
def send_order_status_push(order_id, status_or_event):
    """Sends FCM push notification to parent devices. Runs after commit."""
    from .fcm import send_order_push

    return send_order_push(str(order_id), status_or_event)


@shared_task(name="orders.send_post_delivery_fit_prompts")
def send_post_delivery_fit_prompts():
    """
    Daily task (Prompt 9):
    5 days after an order with a fitted item is delivered (or picked up),
    send one push notification asking 'How did size {size} fit?'.
    Respects opt-out via send_fit_feedback_push.
    """
    from datetime import timedelta
    from .fcm import send_fit_feedback_push

    now = timezone.now()
    window_start = now - timedelta(days=6)
    window_end = now - timedelta(days=5)

    delivered_events = OrderStatusEvent.objects.filter(
        status=Order.Status.DELIVERED,
        created_at__gte=window_start,
        created_at__lte=window_end,
    ).select_related("order", "order__parent")

    count = 0
    for event in delivered_events:
        order = event.order
        fitted_items = order.items.filter(
            fit_feedback="",
        ).exclude(recommended_size="").exclude(chosen_size="")

        if not fitted_items.exists():
            continue

        item = fitted_items.first()
        size = item.chosen_size or item.recommended_size or (item.variant.size if item.variant else "")
        res = send_fit_feedback_push(order, size)
        if res.get("status") in ("sent", "simulated"):
            count += 1

    return count




@shared_task(name="orders.run_store_outbox")
def run_store_outbox():
    """Follow-up jobs queued by the Supabase payment functions (see orders/store_outbox.py)."""
    from .store_outbox import run_outbox

    return run_outbox()
