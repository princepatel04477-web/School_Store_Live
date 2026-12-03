"""
Two buyers and the last shirt, on PostgreSQL, with a fixed interleaving.

Each buyer is a real checkout request in its own thread, so each has its own
database connection. Buyer A is paused after its stock UPDATE, still holding
the row lock. Buyer B starts only then, and the test waits until PostgreSQL
shows B blocked on that lock before letting A finish. Nothing depends on
thread timing, so the race is exercised on every run.
"""
import threading
import time
import uuid
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from common.testing import requires_postgres
from inventory.models import StockBalance, StockMovement
from inventory.services import (
    INDIA_STOCK_ID,
    apply_stock_movement,
    india_stock_city,
    sales_stock_city,
)
from orders.models import Order
from schools.models import City, School, Student

WAIT_SECONDS = 15  # a step that never happens fails the test instead of hanging it


class LastShirtRaceTests(TransactionTestCase):
    def setUp(self):
        self.city = City.objects.create(name="Vadodara", code="VAD")
        self.school = School.objects.create(name="Race School", code="RACE-VAD", city=self.city)
        self.parent_a = User.objects.create_user(
            username="race_parent_a", password="Pass123456!", role="PARENT", city=self.city, school=self.school
        )
        self.parent_b = User.objects.create_user(
            username="race_parent_b", password="Pass123456!", role="PARENT", city=self.city, school=self.school
        )
        self.child_a = Student.objects.create(
            name="Child A", gr_number="RACE-A", class_name="3", section="A", school=self.school, parent=self.parent_a
        )
        self.child_b = Student.objects.create(
            name="Child B", gr_number="RACE-B", class_name="3", section="A", school=self.school, parent=self.parent_b
        )
        category = Category.objects.create(name="Uniform", slug="race-uniform")
        product = Product.objects.create(
            name="Shirt",
            category=category,
            school=self.school,
            cost_price=Decimal("200.00"),
            selling_price=Decimal("350.00"),
            gender=Product.Gender.UNISEX,
        )
        self.shirt = ProductVariant.objects.create(product=product, sku="RACE-SHIRT-28", size="28", school=self.school)

    def seed_last_shirt(self):
        stock_city_id = sales_stock_city(self.city.id)
        if stock_city_id == INDIA_STOCK_ID:
            india_stock_city()
        apply_stock_movement(
            variant=self.shirt,
            city_id=stock_city_id,
            quantity_change=1,
            reason=StockMovement.Reason.INITIAL_STOCK,
        )
        return StockBalance.objects.get(city_id=stock_city_id, variant=self.shirt)

    def checkout(self, user, child, results, name):
        try:
            # The test client reports request errors through a process-wide
            # signal, so with two clients in flight one would re-raise the
            # other's error. Return each failure as its own 500 instead.
            client = APIClient(raise_request_exception=False)
            client.force_authenticate(user=user)
            res = client.post(
                reverse("order-list"),
                {
                    "idempotency_key": str(uuid.uuid4()),
                    "student": str(child.id),
                    "payment_method": Order.PaymentMethod.CASH_ON_DELIVERY,
                    "items": [{"variant": str(self.shirt.id), "quantity": 1}],
                },
                format="json",
            )
            results[name] = (res.status_code, getattr(res, "data", None))
        except Exception as exc:  # the request itself blew up
            results[name] = ("exception", repr(exc))
        finally:
            connection.close()

    def wait_until_buyer_b_waits_on_the_stock_row(self):
        deadline = time.monotonic() + WAIT_SECONDS
        with connection.cursor() as cursor:
            while time.monotonic() < deadline:
                cursor.execute(
                    """
                    SELECT count(*) FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND pid <> pg_backend_pid()
                      AND wait_event_type = 'Lock'
                      AND query ILIKE 'UPDATE "inventory_stockbalance"%%'
                    """
                )
                if cursor.fetchone()[0]:
                    return
                time.sleep(0.02)
        self.fail("Buyer B never waited on the stock row lock")

    def run_race(self, *, buyer_a_fails=False):
        """Buyer A debits first and holds the lock; B queues behind it; then A
        commits (or fails). Returns both results."""
        a_holds_lock = threading.Event()
        release_a = threading.Event()
        real_bulk_create = StockMovement.objects.bulk_create

        def pause_buyer_a(objs, *args, **kwargs):
            # Runs after checkout's stock UPDATE, inside its transaction.
            if threading.current_thread().name == "buyer-a":
                a_holds_lock.set()
                if not release_a.wait(WAIT_SECONDS):
                    raise RuntimeError("buyer A was never released")
                if buyer_a_fails:
                    raise RuntimeError("buyer A failed after taking the stock")
            return real_bulk_create(objs, *args, **kwargs)

        results = {}
        buyer_a = threading.Thread(
            target=self.checkout, args=(self.parent_a, self.child_a, results, "a"), name="buyer-a"
        )
        buyer_b = threading.Thread(
            target=self.checkout, args=(self.parent_b, self.child_b, results, "b"), name="buyer-b"
        )
        with mock.patch.object(StockMovement.objects, "bulk_create", side_effect=pause_buyer_a):
            buyer_a.start()
            self.assertTrue(a_holds_lock.wait(WAIT_SECONDS), f"buyer A never reached its stock debit: {results}")
            buyer_b.start()
            try:
                self.wait_until_buyer_b_waits_on_the_stock_row()
            finally:
                release_a.set()
            buyer_a.join(WAIT_SECONDS)
            buyer_b.join(WAIT_SECONDS)
        self.assertFalse(buyer_a.is_alive() or buyer_b.is_alive(), "a buyer thread hung")
        return results

    def assert_one_sale(self, balance, winner_child, loser_child):
        balance.refresh_from_db()
        self.assertEqual(balance.stock_quantity, 0)
        winner_order = Order.objects.get(student=winner_child)
        self.assertFalse(Order.objects.filter(student=loser_child).exists())
        sales = StockMovement.objects.filter(variant=self.shirt, reason=StockMovement.Reason.ORDER_PLACED)
        self.assertEqual(
            list(sales.values_list("reference_order_id", "quantity_change", "city_id")),
            [(winner_order.id, -1, balance.city_id)],
        )
        # The ledger still adds up to the balance: +1 seeded, -1 sold.
        ledger = StockMovement.objects.filter(variant=self.shirt, city_id=balance.city_id)
        self.assertEqual(sum(ledger.values_list("quantity_change", flat=True)), balance.stock_quantity)

    def check_second_buyer_is_refused(self):
        balance = self.seed_last_shirt()
        results = self.run_race()

        self.assertEqual(results["a"][0], 201, results)
        self.assertEqual(results["b"][0], 400, results)
        self.assertIn("Insufficient stock for SKU RACE-SHIRT-28", str(results["b"][1]["items"]))
        self.assert_one_sale(balance, winner_child=self.child_a, loser_child=self.child_b)

    def check_waiting_buyer_gets_the_shirt_when_the_first_fails(self):
        balance = self.seed_last_shirt()
        results = self.run_race(buyer_a_fails=True)

        self.assertEqual(results["a"][0], 500, results)
        self.assertEqual(results["b"][0], 201, results)
        self.assert_one_sale(balance, winner_child=self.child_b, loser_child=self.child_a)

    @requires_postgres
    def test_second_buyer_waits_then_is_refused_shared_india_stock(self):
        self.check_second_buyer_is_refused()

    @requires_postgres
    @override_settings(INDIA_STOCK=False)
    def test_second_buyer_waits_then_is_refused_city_stock(self):
        self.check_second_buyer_is_refused()

    @requires_postgres
    def test_waiting_buyer_gets_the_shirt_when_the_first_checkout_fails(self):
        self.check_waiting_buyer_gets_the_shirt_when_the_first_fails()
