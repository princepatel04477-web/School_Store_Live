"""
Synthetic data for checking the School Partner Portal by hand or in a browser test.

Local and staging only: it refuses to run unless DEBUG is on, or --allow-non-debug is
given for a staging database. Every name, number and child here is made up.

    python manage.py seed_partner_demo
    python manage.py seed_partner_demo --password "<local password>"

Creates (or reuses) one Boss, two city Admins, two schools in two cities, a 10% rule
for the first school, delivered and paid orders across classes and dates, a cancelled
order, a cash-on-delivery order, a part refund, a size exchange at a higher price, and
one payment to the school. School partner logins are NOT created here: make them from
the Boss panel, which is the flow under test.
"""

import uuid
import secrets
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from orders.models import Order, OrderItem, OrderItemExchange
from orders.refunds import record_refund
from orders.status import change_order_status
from partners.commission import get_school_commission_balances, sync_order_commission
from partners.models import SchoolCommissionRule, SchoolSettlement
from schools.models import City, School, Student



class Command(BaseCommand):
    help = "Seed synthetic partner-portal data into a local or staging database."

    def add_arguments(self, parser):
        parser.add_argument("--password", default="", help="Password for the seeded Boss and Admins. Left out, a random one is made and printed once.")
        parser.add_argument("--allow-non-debug", action="store_true", help="Allow on a staging database with DEBUG off.")

    def handle(self, *args, **opts):
        if not settings.DEBUG and not opts["allow_non_debug"]:
            raise CommandError("Refusing: DEBUG is off. This seeds synthetic data and is for local or staging databases only.")
        if Order.objects.filter(order_number__startswith="DEMO-").exists():
            self.stdout.write("Demo data already present. Nothing changed.")
            return
        pw = opts["password"] or secrets.token_urlsafe(12)
        if not opts["password"]:
            self.stdout.write(f"Local demo password (shown once, not stored anywhere else): {pw}")

        surat, _ = City.objects.get_or_create(code="DSU", defaults={"name": "Demo Surat", "state": "Gujarat"})
        pune, _ = City.objects.get_or_create(code="DPU", defaults={"name": "Demo Pune", "state": "Maharashtra"})
        school, _ = School.objects.get_or_create(code="DEMOSPS", defaults={"name": "Demo Sunrise Public School", "city": surat})
        other, _ = School.objects.get_or_create(code="DEMOHVS", defaults={"name": "Demo Hillview School", "city": pune})

        def user(username, role, city=None):
            u, created = User.objects.get_or_create(username=username, defaults={"role": role, "city": city, "is_active": True})
            if created:
                u.set_password(pw)
                u.save(update_fields=["password"])
            return u

        boss = user("demo_boss", User.Role.BOSS)
        user("demo_admin_surat", User.Role.ADMIN, surat)
        user("demo_admin_pune", User.Role.ADMIN, pune)

        shirts, _ = Category.objects.get_or_create(slug="demo-shirts", defaults={"name": "Demo Shirts"})
        trousers, _ = Category.objects.get_or_create(slug="demo-trousers", defaults={"name": "Demo Trousers"})
        shirt = Product.objects.create(name="Demo White Shirt", category=shirts, school=school,
                                       cost_price=Decimal("300.00"), selling_price=Decimal("450.00"))
        trouser = Product.objects.create(name="Demo Grey Trouser", category=trousers, school=school,
                                         cost_price=Decimal("380.00"), selling_price=Decimal("620.00"))
        v = {
            "s28": ProductVariant.objects.create(product=shirt, sku=f"DEMO-SH28-{uuid.uuid4().hex[:4]}", size="28"),
            "s30": ProductVariant.objects.create(product=shirt, sku=f"DEMO-SH30-{uuid.uuid4().hex[:4]}", size="30"),
            "t30": ProductVariant.objects.create(product=trouser, sku=f"DEMO-TR30-{uuid.uuid4().hex[:4]}", size="30"),
        }
        kids = [
            Student.objects.create(school=school, name=f"Demo Child {i}", gr_number=f"DEMO-GR-{i}",
                                   class_name=f"Class {c}", section="A")
            for i, c in enumerate([1, 3, 5, 5, 8, 10], start=1)
        ]
        other_kid = Student.objects.create(school=other, name="Demo Other Child", gr_number="DEMO-GR-OTHER",
                                           class_name="Class 4", section="B")

        SchoolCommissionRule.objects.create(
            school=school, method=SchoolCommissionRule.Method.PERCENTAGE, default_rate_percent=Decimal("10.00"),
            effective_from=date(2026, 4, 1), created_by=boss, notes="Synthetic demo agreement",
        )

        now = timezone.now()
        orders = []

        def order(n, kid, lines, days_ago, method=Order.PaymentMethod.ONLINE, paid=True, status=Order.Status.DISPATCHED):
            subtotal = sum(Decimal(p) * q for _, q, p in lines)
            o = Order.objects.create(
                order_number=f"DEMO-{n:04d}", student=kid, placed_by=boss, status=status,
                payment_method=method,
                payment_status=Order.PaymentStatus.PAID if paid else Order.PaymentStatus.PENDING,
                subtotal=subtotal, total=subtotal, created_at=now - timedelta(days=days_ago),
            )
            for var, q, p in lines:
                OrderItem.objects.create(order=o, variant=var, category=var.product.category, quantity=q,
                                         unit_price_snapshot=Decimal(p), unit_cost_snapshot=Decimal("1.00"))
            orders.append(o)
            return o

        def deliver(o):
            with transaction.atomic():
                change_order_status(Order.objects.filter(pk=o.pk), Order.Status.DELIVERED, boss)
            sync_order_commission(o.pk)

        o1 = order(1, kids[0], [(v["s28"], 2, "450.00")], 25)
        o2 = order(2, kids[1], [(v["s30"], 1, "450.00"), (v["t30"], 1, "620.00")], 18)
        o3 = order(3, kids[2], [(v["t30"], 2, "620.00")], 12)
        o4 = order(4, kids[3], [(v["s30"], 3, "450.00")], 6)
        o5 = order(5, kids[4], [(v["s30"], 1, "450.00")], 3, method=Order.PaymentMethod.CASH_ON_DELIVERY, paid=False)
        o6 = order(6, kids[5], [(v["t30"], 1, "620.00")], 2)
        order(7, kids[5], [(v["s28"], 1, "450.00")], 1, status=Order.Status.PLACED)  # placed, not delivered: earns nothing yet
        o8 = order(8, other_kid, [(v["s30"], 1, "450.00")], 4)
        for o in (o1, o2, o3, o4, o5, o6, o8):
            deliver(o)
        cancelled = order(9, kids[2], [(v["s28"], 1, "450.00")], 9, status=Order.Status.PLACED)
        change_order_status(Order.objects.filter(pk=cancelled.pk), Order.Status.CANCELLED, boss)

        record_refund(o3, amount_paise=31000, quantity=0, reason="Demo part refund", user=boss,
                      idempotency_key="demo-refund-1")
        sync_order_commission(o3.pk)
        OrderItemExchange.objects.create(order_item=o6.items.get(), from_size="30", to_size="32", reason="TOO_SMALL",
                                         unit_price_after=Decimal("680.00"), created_by=boss)
        sync_order_commission(o6.pk)

        settlement = SchoolSettlement.objects.create(
            school=school, settlement_number="DEMO-SET-0001", period_from=date(2026, 11, 1), period_to=now.date(),
            amount_paise=20000, payment_method=SchoolSettlement.PaymentMethod.BANK_TRANSFER,
            transaction_reference="DEMO-UTR-0001", payment_date=now.date(),
            status=SchoolSettlement.Status.COMPLETED, created_by=boss, idempotency_key="demo-settlement-1",
        )
        from partners.views import _allocate_settlement
        with transaction.atomic():
            _allocate_settlement(settlement, school)
        earned = get_school_commission_balances(school.id)
        self.stdout.write(self.style.SUCCESS(
            f"Seeded {len(orders) + 1} demo orders, 1 refund, 1 exchange, 1 payment. "
            f"Users: demo_boss, demo_admin_surat, demo_admin_pune (password from --password, or the one printed above). Balances: {earned}"
        ))
