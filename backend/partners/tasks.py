from datetime import timedelta

from celery import shared_task
from django.utils import timezone


@shared_task(name="partners.sync_commissions")
def sync_commissions(days: int = 3) -> dict:
    """
    Catch-up for order, payment and refund changes made outside Django (the
    Supabase store functions write the same tables but do not run Django code).
    Idempotent: an order already in step writes nothing.
    """
    from orders.refunds import import_refund_events
    from .commission import sync_recent_orders

    since = timezone.now() - timedelta(days=days)
    refunds = import_refund_events(since)
    result = sync_recent_orders(since)
    result["refunds_imported"] = refunds
    return result
