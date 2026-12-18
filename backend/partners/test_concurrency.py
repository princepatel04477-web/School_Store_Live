"""
Scenario G: two settlements at the same moment against one balance.

Real threads, real transactions. On PostgreSQL the school row lock makes the
second request wait and then see the first payment; on SQLite the database
lock does the same job. Either way the school is never paid more than it earned.
Also checks that simultaneous commission syncs for one order write once.
"""

import threading
import uuid
from datetime import date
from decimal import Decimal

from django.db import connection, connections
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from orders.models import Order, OrderItem
from schools.models import City, School, Student

from .commission import get_school_commission_balances, sync_order_commission
from .models import SchoolCommissionLedger, SchoolCommissionRule, SchoolSettlement


class ConcurrentSettlementTests(TransactionTestCase):
    def setUp(self):
        uid = uuid.uuid4().hex[:5].upper()
        city = City.objects.create(name=f"C {uid}", code=f"C{uid[:3]}", state="Gujarat")
        self.school = School.objects.create(name="Concurrent School", code=f"CS{uid}", city=city)
        self.boss = User.objects.create_user(username=f"cboss_{uid}", password="x-Boss-Pass-91!", role=User.Role.BOSS)
        cat = Category.objects.create(slug=f"c-{uid.lower()}", name="Shirts")
        product = Product.objects.create(name="Shirt", category=cat, school=self.school, cost_price=1, selling_price=500)
        variant = ProductVariant.objects.create(product=product, sku=f"C-{uid}", size="30")
        student = Student.objects.create(school=self.school, name="Synthetic", gr_number=f"G{uid}", class_name="Class 1", section="A")
        SchoolCommissionRule.objects.create(
            school=self.school, method="PERCENTAGE", default_rate_percent=Decimal("10"), effective_from=date(2025, 4, 1)
        )
        self.order = Order.objects.create(
            order_number=f"C-{uid}", student=student, placed_by=self.boss, status=Order.Status.DELIVERED,
            payment_status=Order.PaymentStatus.PAID, subtotal=Decimal("100000"), total=Decimal("100000"),
        )
        OrderItem.objects.create(
            order=self.order, variant=variant, category=cat, quantity=200,
            unit_price_snapshot=Decimal("500"), unit_cost_snapshot=Decimal("1"),
        )

    def _run_together(self, fn, n=2):
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()

        def worker(i):
            try:
                barrier.wait()
                out = fn(i)
            except Exception as exc:  # noqa: BLE001 - recorded for the assertion
                out = exc
            finally:
                connections.close_all()
            with lock:
                results.append(out)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        return results

    def test_g_two_settlements_cannot_overpay(self):
        sync_order_commission(self.order.id)
        self.assertEqual(get_school_commission_balances(self.school.id)["pending_commission_paise"], 1000000)

        def settle(i):
            c = APIClient()
            c.force_authenticate(user=self.boss)
            return c.post(
                "/api/partners/settlements/",
                {"school": str(self.school.id), "amount_paise": 800000, "transaction_reference": f"UTR-{i}"},
                format="json",
            ).status_code

        results = self._run_together(settle)
        ok = [r for r in results if r == 201]
        paid = sum(
            SchoolSettlement.objects.filter(school=self.school, status="COMPLETED").values_list("amount_paise", flat=True)
        )
        self.assertLessEqual(paid, 1000000, results)
        self.assertIn(paid, (0, 800000), results)
        if connection.vendor == "postgresql":
            self.assertEqual(paid, 800000 * len(ok), results)
            # With row locks the loser gets a clean refusal, not an error.
            self.assertEqual(sorted(results), [201, 400], results)
        self.assertGreaterEqual(get_school_commission_balances(self.school.id)["pending_commission_paise"], 0)

    def test_same_idempotency_key_twice_at_once_records_one(self):
        sync_order_commission(self.order.id)

        def settle(i):
            c = APIClient()
            c.force_authenticate(user=self.boss)
            return c.post(
                "/api/partners/settlements/",
                {"school": str(self.school.id), "amount_paise": 100000, "idempotency_key": "same-key"},
                format="json",
            ).status_code

        results = self._run_together(settle)
        count = SchoolSettlement.objects.filter(idempotency_key="same-key").count()
        if connection.vendor == "postgresql":
            self.assertEqual(count, 1, results)
        else:
            # SQLite test databases lock the whole table across threads, so both requests can
            # fail with "database table is locked". The rule that matters still holds: never two.
            self.assertIn(count, (0, 1), results)

    def test_simultaneous_syncs_write_once(self):
        results = self._run_together(lambda i: sync_order_commission(self.order.id), n=4)
        if connection.vendor != "postgresql":
            # SQLite test databases lock the whole table across threads, so every worker can
            # fail with "database table is locked" and write nothing. Run the locked-out ones
            # again: a retry must still not add a second entry.
            for r in results:
                if isinstance(r, Exception) and "locked" in str(r):
                    sync_order_commission(self.order.id)
        self.assertEqual(SchoolCommissionLedger.objects.filter(order=self.order).count(), 1, results)
        self.assertEqual(
            sum(SchoolCommissionLedger.objects.filter(order=self.order).values_list("commission_paise", flat=True)),
            1000000,
        )
