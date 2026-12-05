import threading
import unittest
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from accounts.serializers import build_tokens_for_user
from catalog.models import ProductVariant
from orders.models import Order
from schools.models import City, Student

from .models import StockBalance, StockMovement, StockReceipt
from .services import (
    InsufficientStockError,
    apply_stock_movement,
    stock_flags,
)


# CityStockTests specifically verifies per-city stock isolation when INDIA_STOCK=False.
@override_settings(
    INDIA_STOCK=False,
    RAZORPAY_KEY_ID="rzp_test_inv",
    RAZORPAY_KEY_SECRET="inv_secret",
    RAZORPAY_WEBHOOK_SECRET="inv_webhook_secret",
)
class CityStockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_data")
        cls.surat = City.objects.get(code="SUR")
        cls.ahmedabad = City.objects.get(code="AMD")
        cls.student = Student.objects.get(gr_number="DPS-2026-001")
        cls.teacher = User.objects.get(username="teacher_dps")
        cls.parent = User.objects.get(username="parent_rahul")
        cls.admin_surat = User.objects.get(username="admin_surat")
        cls.variant = ProductVariant.objects.get(sku="SHOE-BLK-UK2")

    def jwt_client(self, user):
        client = APIClient()
        token = build_tokens_for_user(user)["access"]
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def test_a_variant_has_independent_city_balances(self):
        surat_balance = StockBalance.objects.get(city=self.surat, variant=self.variant)
        ahmedabad_balance = StockBalance.objects.get(city=self.ahmedabad, variant=self.variant)
        self.assertEqual(surat_balance.stock_quantity, 400)
        self.assertEqual(ahmedabad_balance.stock_quantity, 400)
        self.assertNotEqual(surat_balance.pk, ahmedabad_balance.pk)

    def test_city_admin_only_sees_their_stock_balances(self):
        response = self.jwt_client(self.admin_surat).get("/api/stock-balances/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["results"])
        self.assertEqual(
            {str(row["city"]) for row in response.data["results"]},
            {str(self.surat.pk)},
        )

    def test_teacher_order_debits_school_city_and_records_payer_and_placer(self):
        surat_balance = StockBalance.objects.get(city=self.surat, variant=self.variant)
        ahmedabad_balance = StockBalance.objects.get(city=self.ahmedabad, variant=self.variant)
        before_surat = surat_balance.stock_quantity
        before_ahmedabad = ahmedabad_balance.stock_quantity

        response = self.jwt_client(self.teacher).post(
            "/api/orders/",
            {
                "idempotency_key": "teacher-city-stock-test-001",
                "student": str(self.student.pk),
                "fulfillment_type": Order.FulfillmentType.SCHOOL_PICKUP,
                "payment_method": "COD",
                "items": [{"variant": str(self.variant.pk), "quantity": 2}],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["placed_by_role"], User.Role.TEACHER)
        self.assertEqual(str(response.data["payer"]), str(self.teacher.pk))
        self.assertEqual(str(response.data["parent"]), str(self.parent.pk))
        self.assertEqual(response.data["fulfillment_type"], Order.FulfillmentType.SCHOOL_PICKUP)

        surat_balance.refresh_from_db()
        ahmedabad_balance.refresh_from_db()
        self.assertEqual(surat_balance.stock_quantity, before_surat - 2)
        self.assertEqual(ahmedabad_balance.stock_quantity, before_ahmedabad)
        self.assertTrue(
            StockMovement.objects.filter(
                reference_order_id=response.data["id"],
                city=self.surat,
                quantity_change=-2,
                reason=StockMovement.Reason.ORDER_PLACED,
            ).exists()
        )

    def test_school_fulfillment_setting_is_enforced_at_checkout(self):
        school = self.student.school
        school.home_delivery_enabled = False
        school.school_pickup_enabled = True
        school.save(update_fields=["home_delivery_enabled", "school_pickup_enabled"])

        response = self.jwt_client(self.parent).post(
            "/api/orders/",
            {
                "idempotency_key": "delivery-disabled-test-001",
                "student": str(self.student.pk),
                "fulfillment_type": Order.FulfillmentType.HOME_DELIVERY,
                "payment_method": "COD",
                "items": [{"variant": str(self.variant.pk), "quantity": 1}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("fulfillment_type", response.data)


class StockMovementLedgerTests(TestCase):
    """Every stock change is a StockMovement applied as an atomic UPDATE."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_data")
        cls.surat = City.objects.get(code="SUR")
        cls.admin_surat = User.objects.get(username="admin_surat")
        cls.variant = ProductVariant.objects.get(sku="SHOE-BLK-UK2")  # 400 in Surat

    def jwt_client(self, user):
        client = APIClient()
        from accounts.serializers import build_tokens_for_user

        token = build_tokens_for_user(user)["access"]
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def balance(self):
        return StockBalance.objects.get(city=self.surat, variant=self.variant)

    def test_restock_movement_increments_balance_and_writes_ledger(self):
        before = self.balance().stock_quantity
        response = self.jwt_client(self.admin_surat).post(
            "/api/stock-movements/",
            {
                "variant": str(self.variant.pk),
                "quantity_change": 50,
                "reason": StockMovement.Reason.RESTOCK,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.balance().stock_quantity, before + 50)
        self.assertTrue(
            StockMovement.objects.filter(
                variant=self.variant,
                city=self.surat,
                quantity_change=50,
                reason=StockMovement.Reason.RESTOCK,
                created_by=self.admin_surat,
            ).exists()
        )

    def test_return_reason_is_accepted(self):
        response = self.jwt_client(self.admin_surat).post(
            "/api/stock-movements/",
            {
                "variant": str(self.variant.pk),
                "quantity_change": 2,
                "reason": StockMovement.Reason.RETURN,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)

    def test_overdraw_is_rejected_and_nothing_is_written(self):
        before = self.balance().stock_quantity
        movements_before = StockMovement.objects.count()
        response = self.jwt_client(self.admin_surat).post(
            "/api/stock-movements/",
            {
                "variant": str(self.variant.pk),
                "quantity_change": -(before + 1),
                "reason": StockMovement.Reason.ADJUSTMENT,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.balance().stock_quantity, before)
        self.assertEqual(StockMovement.objects.count(), movements_before)

    def test_service_raises_on_insufficient_stock(self):
        with self.assertRaises(InsufficientStockError):
            apply_stock_movement(
                variant=self.variant,
                city_id=self.surat.pk,
                quantity_change=-(self.balance().stock_quantity + 1),
                reason=StockMovement.Reason.ADJUSTMENT,
            )

    def test_generated_low_stock_flag_and_stock_flags_helper(self):
        quantity = self.balance().stock_quantity  # threshold is 20
        apply_stock_movement(
            variant=self.variant,
            city_id=self.surat.pk,
            quantity_change=-(quantity - 5),
            reason=StockMovement.Reason.ADJUSTMENT,
        )
        balance = self.balance()
        self.assertEqual(balance.stock_quantity, 5)
        self.assertTrue(balance.is_low_stock)  # DB-maintained generated column

        flags = stock_flags(self.surat.pk, [self.variant.pk])
        self.assertEqual(flags[str(self.variant.pk)], "LOW_STOCK")

        apply_stock_movement(
            variant=self.variant,
            city_id=self.surat.pk,
            quantity_change=-5,
            reason=StockMovement.Reason.ADJUSTMENT,
        )
        flags = stock_flags(self.surat.pk, [self.variant.pk])
        self.assertEqual(flags[str(self.variant.pk)], "OUT_OF_STOCK")
        self.assertTrue(self.balance().is_low_stock)

    def test_low_stock_list_returns_only_low_rows(self):
        apply_stock_movement(
            variant=self.variant,
            city_id=self.surat.pk,
            quantity_change=-(self.balance().stock_quantity - 3),
            reason=StockMovement.Reason.ADJUSTMENT,
        )
        response = self.jwt_client(self.admin_surat).get("/api/stock-balances/low/")
        self.assertEqual(response.status_code, 200)
        rows = response.data["results"]
        self.assertTrue(rows)
        self.assertEqual({row["variant_sku"] for row in rows}, {self.variant.sku})
        self.assertTrue(all(row["is_low_stock"] for row in rows))


class ProductReceiptIdempotencyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_data")
        cls.surat = City.objects.get(code="SUR")
        cls.boss = User.objects.get(username="boss")
        cls.v1 = ProductVariant.objects.get(sku="SHOE-BLK-UK2")
        cls.v2 = ProductVariant.objects.get(sku="DPS-SHIRT-30")

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.boss)
        return client

    def _bal(self, variant):
        obj = StockBalance.objects.filter(city=self.surat, variant=variant).first()
        return obj.stock_quantity if obj else 0

    def test_failed_second_line_rolls_back_valid_first_line(self):
        b1_before = self._bal(self.v1)
        inactive = ProductVariant.objects.create(
            product=self.v2.product, sku="INACTIVE-TEST-SZ", size="99", active=False
        )
        res = self._client().post(
            "/api/stock-movements/product-receipt/",
            {
                "scope": "city",
                "city": str(self.surat.pk),
                "receipt_id": "rcpt-rollback-001",
                "lines": [
                    {"variant": str(self.v1.pk), "quantity": 4},
                    {"variant": str(inactive.pk), "quantity": 2},
                ],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self._bal(self.v1), b1_before)

    def test_receipt_replay_conflict_and_intentional_repeat(self):
        b1_before = self._bal(self.v1)
        b2_before = self._bal(self.v2)
        payload = {
            "scope": "city",
            "city": str(self.surat.pk),
            "receipt_id": "rcpt-shipment-001",
            "lines": [
                {"variant": str(self.v1.pk), "quantity": 3},
                {"variant": str(self.v2.pk), "quantity": 5},
            ],
        }
        client = self._client()
        r1 = client.post("/api/stock-movements/product-receipt/", payload, format="json")
        self.assertEqual(r1.status_code, 201, r1.data)
        self.assertFalse(r1.data["replayed"])
        self.assertEqual(self._bal(self.v1), b1_before + 3)
        self.assertEqual(self._bal(self.v2), b2_before + 5)

        r2 = client.post("/api/stock-movements/product-receipt/", payload, format="json")
        self.assertEqual(r2.status_code, 200, r2.data)
        self.assertTrue(r2.data["replayed"])
        self.assertEqual(self._bal(self.v1), b1_before + 3)
        self.assertEqual(self._bal(self.v2), b2_before + 5)

        bad_payload = {
            **payload,
            "lines": [
                {"variant": str(self.v1.pk), "quantity": 9},
                {"variant": str(self.v2.pk), "quantity": 5},
            ],
        }
        r3 = client.post("/api/stock-movements/product-receipt/", bad_payload, format="json")
        self.assertEqual(r3.status_code, 409, r3.data)
        self.assertEqual(self._bal(self.v1), b1_before + 3)

        r4 = client.post(
            "/api/stock-movements/product-receipt/",
            {**payload, "receipt_id": "rcpt-shipment-002"},
            format="json",
        )
        self.assertEqual(r4.status_code, 201, r4.data)
        self.assertEqual(self._bal(self.v1), b1_before + 6)
        self.assertEqual(self._bal(self.v2), b2_before + 10)

        # Reordered lines with the same receipt_id produce the identical canonical hash and replay cleanly
        reordered = {
            **payload,
            "lines": [
                {"variant": str(self.v2.pk), "quantity": 5},
                {"variant": str(self.v1.pk), "quantity": 3},
            ],
        }
        r5 = client.post("/api/stock-movements/product-receipt/", reordered, format="json")
        self.assertEqual(r5.status_code, 200, r5.data)
        self.assertTrue(r5.data["replayed"])
        self.assertEqual(self._bal(self.v1), b1_before + 6)
        self.assertEqual(self._bal(self.v2), b2_before + 10)

    def test_replay_succeeds_after_size_deactivated(self):
        b1_before = self._bal(self.v1)
        b2_before = self._bal(self.v2)
        payload = {
            "scope": "city",
            "city": str(self.surat.pk),
            "receipt_id": "rcpt-deactivated-replay-001",
            "lines": [
                {"variant": str(self.v1.pk), "quantity": 2},
                {"variant": str(self.v2.pk), "quantity": 3},
            ],
        }
        client = self._client()
        r1 = client.post("/api/stock-movements/product-receipt/", payload, format="json")
        self.assertEqual(r1.status_code, 201, r1.data)

        self.v2.active = False
        self.v2.save(update_fields=["active"])
        try:
            r2 = client.post("/api/stock-movements/product-receipt/", payload, format="json")
            self.assertEqual(r2.status_code, 200, r2.data)
            self.assertTrue(r2.data["replayed"])
            self.assertEqual(self._bal(self.v1), b1_before + 2)
            self.assertEqual(self._bal(self.v2), b2_before + 3)
        finally:
            self.v2.active = True
            self.v2.save(update_fields=["active"])

    def test_second_movement_failure_after_first_write_rolls_back_both(self):
        b1_before = self._bal(self.v1)
        b2_before = self._bal(self.v2)
        mv_count_before = StockMovement.objects.count()
        rcpt_count_before = StockReceipt.objects.count()

        calls = {"n": 0}
        real_apply = apply_stock_movement

        def fail_second(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise InsufficientStockError("Simulated second-write failure")
            return real_apply(*args, **kwargs)

        with patch("inventory.serializers.apply_stock_movement", side_effect=fail_second):
            res = self._client().post(
                "/api/stock-movements/product-receipt/",
                {
                    "scope": "city",
                    "city": str(self.surat.pk),
                    "receipt_id": "rcpt-second-write-fail-001",
                    "lines": [
                        {"variant": str(self.v1.pk), "quantity": 4},
                        {"variant": str(self.v2.pk), "quantity": 5},
                    ],
                },
                format="json",
            )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(self._bal(self.v1), b1_before)
        self.assertEqual(self._bal(self.v2), b2_before)
        self.assertEqual(StockMovement.objects.count(), mv_count_before)
        self.assertEqual(StockReceipt.objects.count(), rcpt_count_before)
        self.assertFalse(StockReceipt.objects.filter(receipt_id="rcpt-second-write-fail-001").exists())


class ProductReceiptConcurrencyTests(TransactionTestCase):
    def setUp(self):
        call_command("seed_data")
        self.surat = City.objects.get(code="SUR")
        self.boss = User.objects.get(username="boss")
        self.v1 = ProductVariant.objects.get(sku="SHOE-BLK-UK2")
        self.v2 = ProductVariant.objects.get(sku="DPS-SHIRT-30")

    @unittest.skipUnless(
        connection.vendor == "postgresql",
        "Requires PostgreSQL for concurrent connection race test",
    )
    def test_concurrent_same_receipt_id_adds_stock_once(self):
        b1_before = (
            StockBalance.objects.filter(city=self.surat, variant=self.v1)
            .values_list("stock_quantity", flat=True)
            .first()
            or 0
        )
        b2_before = (
            StockBalance.objects.filter(city=self.surat, variant=self.v2)
            .values_list("stock_quantity", flat=True)
            .first()
            or 0
        )
        payload = {
            "scope": "city",
            "city": str(self.surat.pk),
            "receipt_id": "rcpt-concurrent-pg-001",
            "lines": [
                {"variant": str(self.v1.pk), "quantity": 4},
                {"variant": str(self.v2.pk), "quantity": 6},
            ],
        }
        barrier = threading.Barrier(2)
        results = []

        def worker():
            connections.close_all()
            try:
                client = APIClient()
                client.force_authenticate(user=self.boss)
                barrier.wait(timeout=5)
                res = client.post("/api/stock-movements/product-receipt/", payload, format="json")
                results.append((res.status_code, res.data))
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        statuses = sorted(r[0] for r in results)
        self.assertEqual(statuses, [200, 201], results)
        b1_after = StockBalance.objects.get(city=self.surat, variant=self.v1).stock_quantity
        b2_after = StockBalance.objects.get(city=self.surat, variant=self.v2).stock_quantity
        self.assertEqual(b1_after, b1_before + 4)
        self.assertEqual(b2_after, b2_before + 6)
