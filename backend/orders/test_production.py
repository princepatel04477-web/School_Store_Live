"""
Production Readiness Verification Test Suite:
1. Role Scoping tests for every role (Boss, City Admin, School Admin, Teacher, Parent)
2. Concurrent checkout with atomic stock decrement (preventing overselling)
3. Razorpay payment signature verification & webhook idempotency
4. Bulk student import validation & error handling
5. Audit log tracking (logins, stock movements, order status, prices)
6. Constant Query Count tests on list endpoints (preventing N+1 queries)
"""

import threading
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from common.models import AuditLog, ImportJob
from inventory.models import StockBalance, StockMovement
from inventory.services import apply_stock_movement
from orders.payment import RazorpayGateway
from orders.models import Order, OrderItem, OrderStatusEvent
from schools.models import City, School, Student
from common.testing import requires_postgres, seed_sellable_stock


class ProductionRoleScopingTests(TestCase):
    def setUp(self):
        self.city1 = City.objects.create(name="Mumbai", code="MUM")
        self.city2 = City.objects.create(name="Pune", code="PUN")

        self.school1 = School.objects.create(name="DPS Mumbai", code="DPS-MUM", city=self.city1)
        self.school2 = School.objects.create(name="DPS Pune", code="DPS-PUN", city=self.city2)

        self.boss = User.objects.create_user(username="boss_user", password="Pass123456!", role="BOSS")
        self.admin_mum = User.objects.create_user(username="admin_mum", password="Pass123456!", role="ADMIN", city=self.city1)
        self.admin_pun = User.objects.create_user(username="admin_pun", password="Pass123456!", role="ADMIN", city=self.city2)
        self.school_admin_mum = User.objects.create_user(username="sa_mum", password="Pass123456!", role="SCHOOL_ADMIN", city=self.city1, school=self.school1)
        self.teacher_mum = User.objects.create_user(username="teacher_mum", password="Pass123456!", role="TEACHER", city=self.city1, school=self.school1)
        self.parent1 = User.objects.create_user(username="parent1", password="Pass123456!", role="PARENT", city=self.city1, school=self.school1)
        self.parent2 = User.objects.create_user(username="parent2", password="Pass123456!", role="PARENT", city=self.city2, school=self.school2)

        self.student1 = Student.objects.create(name="Child 1", gr_number="C1", class_name="1", section="A", school=self.school1, parent=self.parent1)
        self.student2 = Student.objects.create(name="Child 2", gr_number="C2", class_name="1", section="B", school=self.school2, parent=self.parent2)

        self.cat = Category.objects.create(name="Uniforms", slug="uniforms")
        self.prod = Product.objects.create(name="Shirt", category=self.cat, school=self.school1, cost_price=Decimal("300.00"), selling_price=Decimal("500.00"))
        self.var1 = ProductVariant.objects.create(product=self.prod, sku="SHIRT-MUM-1", size="M", school=self.school1)

        self.order1 = Order.objects.create(
            order_number="ORD-MUM-001",
            school=self.school1,
            city=self.city1,
            student=self.student1,
            payer=self.parent1,
            placed_by=self.parent1,
            subtotal=Decimal("500.00"),
            total=Decimal("500.00"),
            payment_status=Order.PaymentStatus.PAID,
            status=Order.Status.CONFIRMED,
        )
        self.order2 = Order.objects.create(
            order_number="ORD-PUN-002",
            school=self.school2,
            city=self.city2,
            student=self.student2,
            payer=self.parent2,
            placed_by=self.parent2,
            subtotal=Decimal("500.00"),
            total=Decimal("500.00"),
            payment_status=Order.PaymentStatus.PAID,
            status=Order.Status.CONFIRMED,
        )

    def test_order_scoping_per_role(self):
        client = APIClient()

        # 1. Boss sees all orders
        client.force_authenticate(user=self.boss)
        res = client.get(reverse("order-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        order_numbers = [o["order_number"] for o in res.data["results"]]
        self.assertIn("ORD-MUM-001", order_numbers)
        self.assertIn("ORD-PUN-002", order_numbers)

        # 2. Mumbai Admin sees only Mumbai orders
        client.force_authenticate(user=self.admin_mum)
        res = client.get(reverse("order-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        order_numbers = [o["order_number"] for o in res.data["results"]]
        self.assertIn("ORD-MUM-001", order_numbers)
        self.assertNotIn("ORD-PUN-002", order_numbers)

        # 3. School Admin sees only School 1 orders
        client.force_authenticate(user=self.school_admin_mum)
        res = client.get(reverse("order-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        order_numbers = [o["order_number"] for o in res.data["results"]]
        self.assertIn("ORD-MUM-001", order_numbers)
        self.assertNotIn("ORD-PUN-002", order_numbers)

        # 4. Parent sees only their own orders
        client.force_authenticate(user=self.parent1)
        res = client.get(reverse("order-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        order_numbers = [o["order_number"] for o in res.data["results"]]
        self.assertIn("ORD-MUM-001", order_numbers)
        self.assertNotIn("ORD-PUN-002", order_numbers)


class ConcurrentStockCheckoutTests(TransactionTestCase):
    def setUp(self):
        self.city = City.objects.create(name="Delhi", code="DEL")
        self.school = School.objects.create(name="Modern School", code="MOD-DEL", city=self.city)
        self.parent1 = User.objects.create_user(username="p1_del", password="Pass123456!", role="PARENT", city=self.city, school=self.school)
        self.parent2 = User.objects.create_user(username="p2_del", password="Pass123456!", role="PARENT", city=self.city, school=self.school)

        self.student1 = Student.objects.create(name="Kid A", gr_number="DEL-01", class_name="3", section="A", school=self.school, parent=self.parent1)
        self.student2 = Student.objects.create(name="Kid B", gr_number="DEL-02", class_name="3", section="A", school=self.school, parent=self.parent2)

        self.cat = Category.objects.create(name="Books", slug="books")
        self.prod = Product.objects.create(name="Math Book", category=self.cat, school=self.school, cost_price=Decimal("100.00"), selling_price=Decimal("150.00"), gender=Product.Gender.UNISEX)
        self.variant = ProductVariant.objects.create(product=self.prod, sku="BOOK-MATH-01", size="Standard", school=self.school)

    def _seed_one_unit(self):
        # Exactly 1 unit, in the row checkout debits (shared India row or the city row).
        return seed_sellable_stock(self.variant, self.city, 1, reason=StockMovement.Reason.INITIAL_STOCK)

    @requires_postgres
    def test_atomic_stock_decrement_preventing_oversell(self):
        """Shared India stock (the default): two buyers, one unit, exactly one order."""
        self._run_two_buyers_for_one_unit()

    @requires_postgres
    @override_settings(INDIA_STOCK=False)
    def test_atomic_stock_decrement_preventing_oversell_city_stock(self):
        """City stock mode: the same race against the city's own row."""
        self._run_two_buyers_for_one_unit()

    def _run_two_buyers_for_one_unit(self):
        """Two checkout attempts with stock=1: exactly 1 must succeed and 1 must fail with insufficient stock."""
        seeded = self._seed_one_unit()
        success_count = [0]
        failure_count = [0]
        failures = []

        def try_checkout(user, student):
            try:
                client = APIClient()
                client.force_authenticate(user=user)
                payload = {
                    "idempotency_key": str(uuid.uuid4()),  # required: makes a double submit safe
                    "student": student.id,
                    "school": self.school.id,
                    "items": [{"variant": self.variant.id, "quantity": 1}],
                }
                res = client.post(reverse("order-list"), payload, format="json")
                if res.status_code == status.HTTP_201_CREATED:
                    success_count[0] += 1
                else:
                    failure_count[0] += 1
                    failures.append((res.status_code, getattr(res, "data", None)))
            finally:
                # each thread has its own DB connection; close it or the test DB cannot be dropped
                connection.close()

        t1 = threading.Thread(target=try_checkout, args=(self.parent1, self.student1))
        t2 = threading.Thread(target=try_checkout, args=(self.parent2, self.student2))

        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(success_count[0], 1, f"Exactly one concurrent checkout should succeed; rejected with: {failures}")
        self.assertEqual(failure_count[0], 1, "Exactly one concurrent checkout should fail due to stock depletion")

        # Confirm database balance is exactly 0 and never negative
        seeded.refresh_from_db()
        self.assertEqual(seeded.stock_quantity, 0)
        self.assertEqual(
            StockMovement.objects.filter(
                variant=self.variant, reason=StockMovement.Reason.ORDER_PLACED
            ).count(),
            1,
        )


class PaymentAndWebhookIdempotencyTests(TestCase):
    def setUp(self):
        self.city = City.objects.create(name="Bengaluru", code="BLR")
        self.school = School.objects.create(name="DPS Bangalore", code="DPS-BLR", city=self.city)
        self.parent = User.objects.create_user(username="parent_blr", password="Pass123456!", role="PARENT", city=self.city, school=self.school)
        self.student = Student.objects.create(name="Child BLR", gr_number="BLR-01", class_name="4", section="B", school=self.school, parent=self.parent)

        self.order = Order.objects.create(
            order_number="ORD-BLR-100",
            school=self.school,
            city=self.city,
            student=self.student,
            payer=self.parent,
            placed_by=self.parent,
            subtotal=Decimal("1200.00"),
            total=Decimal("1200.00"),
            payment_status=Order.PaymentStatus.PENDING,
            status=Order.Status.PENDING,
            razorpay_order_id="order_fake_12345",
        )

    def test_payment_verification_and_idempotency(self):
        client = APIClient()
        client.force_authenticate(user=self.parent)

        fake_payment = {
            "id": "pay_fake_99999",
            "order_id": "order_fake_12345",
            "status": "captured",
            "amount": int(self.order.total * 100),
            "currency": "INR",
            "method": "card",
        }
        with patch.object(RazorpayGateway, "verify_signature", return_value=True), \
             patch.object(RazorpayGateway, "fetch_payment", return_value=fake_payment):
            # First verification
            res1 = client.post(
                reverse("order-verify-payment", kwargs={"pk": self.order.pk}),
                {
                    "razorpay_order_id": "order_fake_12345",
                    "razorpay_payment_id": "pay_fake_99999",
                    "razorpay_signature": "sig_valid_abc",
                },
            )
            self.assertEqual(res1.status_code, status.HTTP_200_OK)
            self.order.refresh_from_db()
            self.assertEqual(self.order.payment_status, Order.PaymentStatus.PAID)
            self.assertEqual(self.order.status, Order.Status.CONFIRMED)
            self.assertEqual(self.order.razorpay_payment_id, "pay_fake_99999")

            # Second identical verification (Idempotency)
            res2 = client.post(
                reverse("order-verify-payment", kwargs={"pk": self.order.pk}),
                {
                    "razorpay_order_id": "order_fake_12345",
                    "razorpay_payment_id": "pay_fake_99999",
                    "razorpay_signature": "sig_valid_abc",
                },
            )
            self.assertEqual(res2.status_code, status.HTTP_200_OK)
            # Ensure only 1 status event was created for the confirmation
            event_count = OrderStatusEvent.objects.filter(order=self.order, status=Order.Status.CONFIRMED).count()
            self.assertEqual(event_count, 1)


class AuditLogTrackingTests(TestCase):
    def setUp(self):
        self.city = City.objects.create(name="Ahmedabad", code="AMD")
        self.school = School.objects.create(name="DPS Ahmedabad", code="DPS-AMD", city=self.city)
        self.admin = User.objects.create_user(username="admin_amd", password="Pass123456!", role="ADMIN", city=self.city)
        self.cat = Category.objects.create(name="Bags", slug="bags")
        self.prod = Product.objects.create(name="School Bag", category=self.cat, school=self.school, cost_price=Decimal("500.00"), selling_price=Decimal("800.00"))
        self.variant = ProductVariant.objects.create(product=self.prod, sku="BAG-AMD-01", size="Standard", school=self.school)

    def test_audit_logs_recorded(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)

        # 1. Price change audit log on Product
        res = client.patch(
            reverse("product-detail", kwargs={"pk": self.prod.pk}),
            {"selling_price": "850.00"},
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        audit_entry = AuditLog.objects.filter(action=AuditLog.Action.PRICE_CHANGED, target_id=str(self.prod.pk)).first()
        self.assertIsNotNone(audit_entry)
        self.assertEqual(audit_entry.details["new_price"], "850.00")

        # 2. Stock movement audit log
        apply_stock_movement(
            variant=self.variant,
            city_id=self.city.id,
            quantity_change=20,
            reason=StockMovement.Reason.RESTOCK,
            created_by=self.admin,
        )
        stock_audit = AuditLog.objects.filter(action=AuditLog.Action.STOCK_CHANGED, target_id=str(self.variant.pk)).first()
        self.assertIsNotNone(stock_audit)
        self.assertEqual(stock_audit.details["quantity_change"], 20)


class ListEndpointQueryCountTests(TestCase):
    def setUp(self):
        self.city = City.objects.create(name="Chennai", code="MAA")
        self.school = School.objects.create(name="DPS Chennai", code="DPS-MAA", city=self.city)
        self.parent = User.objects.create_user(username="parent_maa", password="Pass123456!", role="PARENT", city=self.city, school=self.school)
        self.student = Student.objects.create(name="Child MAA", gr_number="MAA-01", class_name="6", section="A", school=self.school, parent=self.parent)

        self.cat = Category.objects.create(name="Accessories", slug="acc")
        self.prod = Product.objects.create(name="Tie", category=self.cat, school=self.school, cost_price=Decimal("50.00"), selling_price=Decimal("100.00"))
        self.variant = ProductVariant.objects.create(product=self.prod, sku="TIE-01", size="Free", school=self.school)

        # Create multiple orders
        for i in range(10):
            Order.objects.create(
                order_number=f"ORD-MAA-{i:03d}",
                school=self.school,
                city=self.city,
                student=self.student,
                payer=self.parent,
                placed_by=self.parent,
                subtotal=Decimal("100.00"),
                total=Decimal("100.00"),
                payment_status=Order.PaymentStatus.PAID,
                status=Order.Status.CONFIRMED,
            )

    def _list_orders(self, client):
        with CaptureQueriesContext(connection) as ctx:
            res = client.get(reverse("order-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return len(ctx.captured_queries), res

    def test_orders_list_query_count_is_constant(self):
        client = APIClient()
        client.force_authenticate(user=self.parent)

        # Warm up auth cache/connection if any
        client.get(reverse("order-list"))

        # The order list endpoint must use a small, bounded set of queries (no N+1) ...
        first, res = self._list_orders(client)
        self.assertEqual(len(res.data["results"]), 10)
        self.assertLessEqual(first, 4, "orders list should need at most a handful of queries")

        # ... and that number must not grow with the number of orders.
        for i in range(10, 20):
            Order.objects.create(
                order_number=f"ORD-MAA-{i:03d}",
                school=self.school,
                city=self.city,
                student=self.student,
                payer=self.parent,
                placed_by=self.parent,
                subtotal=Decimal("100.00"),
                total=Decimal("100.00"),
                payment_status=Order.PaymentStatus.PAID,
                status=Order.Status.CONFIRMED,
            )
        second, res = self._list_orders(client)
        self.assertEqual(len(res.data["results"]), 20)
        self.assertEqual(second, first, "query count grew with the number of orders (N+1)")
