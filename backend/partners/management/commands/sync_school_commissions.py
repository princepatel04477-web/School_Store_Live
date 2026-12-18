from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = (
        "Bring the school commission ledger in line with current orders, payments, "
        "refunds and exchanges. Safe to run any number of times."
    )

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=3, help="Orders changed in the last N days (default 3).")
        parser.add_argument("--all", action="store_true", help="Every order of every school with a commission rule.")
        parser.add_argument("--school", help="Only this school id (with --all).")

    def handle(self, *args, **opts):
        from orders.models import Order
        from orders.refunds import import_refund_events
        from partners.commission import sync_orders, sync_recent_orders
        from partners.models import SchoolCommissionRule

        if opts["all"]:
            refunds = import_refund_events(None)
            schools = SchoolCommissionRule.objects.values_list("school_id", flat=True).distinct()
            qs = Order.objects.filter(school_id__in=schools)
            if opts.get("school"):
                qs = qs.filter(school_id=opts["school"])
            ids = list(qs.values_list("id", flat=True))
            result = sync_orders(ids)
            result["orders_checked"] = len(ids)
        else:
            since = timezone.now() - timedelta(days=opts["days"])
            refunds = import_refund_events(since)
            result = sync_recent_orders(since)
        result["refunds_imported"] = refunds
        self.stdout.write(self.style.SUCCESS(str(result)))
