from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from schools.models import City

from .models import Order, OrderStatusEvent, PaymentAttempt, PaymentReview, Shipment
from .status import apply_provider_payment
from .test_razorpay_checkout import RazorpayTestBase


class FulfilmentTests(RazorpayTestBase):
    def setUp(self):
        super().setUp()
        self.staff = APIClient()
        self.staff.force_authenticate(self.city_admin)

    def act(self, order, command, data=None, client=None):
        return (client or self.staff).post(
            reverse("fulfilment-action", args=[order.pk, command]), data or {}, format="json",
        )

    def pack(self, order):
        for command, values in (
            ("claim", {}),
            ("confirm", {"item_id": str(order.items.get().pk), "confirmed": True}),
            ("pack", {}),
        ):
            response = self.act(order, command, values)
            self.assertEqual(response.status_code, 200, response.json())

    def test_retries_and_case_only_correction_have_single_history_entries(self):
        order = self.make_order(payment_method=Order.PaymentMethod.CASH_ON_DELIVERY)
        self.pack(order)
        self.assertEqual(self.act(order, "pack").status_code, 200)
        booking = {"article_number": "AB-123", "receipt_confirmed": True}
        for _ in range(2):
            response = self.act(order, "handover", booking)
            self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(OrderStatusEvent.objects.filter(order=order, status=Order.Status.PACKED).count(), 1)
        self.assertEqual(OrderStatusEvent.objects.filter(order=order, status=Order.Status.DISPATCHED).count(), 1)

        corrected = self.act(order, "correct", {"article_number": "ab 123", "reason": "Staff-only receipt note"})
        self.assertEqual(corrected.status_code, 200, corrected.json())
        self.assertEqual(len(corrected.data["corrections"]), 1)
        parent = self.parent_client.get(reverse("order-detail", args=[order.pk])).json()
        self.assertEqual(parent["tracking"]["article_number"], "ab 123")
        self.assertNotIn("Staff-only receipt note", str(parent))
        self.assertTrue(all(set(event) == {"status", "timestamp"} for event in parent["status_events"]))
        self.assertNotIn("payment_reviews", parent)
        self.assertNotIn("razorpay_payment_id", parent)

    def test_handover_validation_and_duplicate_article_number(self):
        first = self.make_order(payment_method=Order.PaymentMethod.CASH_ON_DELIVERY)
        second = self.make_order(payment_method=Order.PaymentMethod.CASH_ON_DELIVERY)
        self.pack(first)
        self.pack(second)
        for values in (
            {"article_number": 12345},
            {"article_number": " "},
            {"article_number": "X" * 41},
            {"article_number": "AB123", "receipt_confirmed": "false"},
            {"article_number": "AB123", "booked_at": "2000-01-01"},
        ):
            response = self.act(first, "handover", {"receipt_confirmed": True, **values})
            self.assertEqual(response.status_code, 400, response.json())
        self.assertEqual(self.act(first, "handover", {
            "article_number": "AB-123", "receipt_confirmed": True,
        }).status_code, 200)
        duplicate = self.act(second, "handover", {"article_number": "ab 123", "receipt_confirmed": True})
        self.assertEqual(duplicate.status_code, 409, duplicate.json())
        self.assertEqual(duplicate.data["code"], "DUPLICATE_ARTICLE_NUMBER")
        second.refresh_from_db()
        self.assertEqual(second.status, Order.Status.PACKED)
        self.assertEqual(Shipment.objects.count(), 1)

    def test_packing_gate_scope_claim_and_pickup(self):
        unpaid = self.make_order()
        response = self.act(unpaid, "claim")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "PAYMENT_NOT_PAID")
        pickup = self.make_order(
            payment_status=Order.PaymentStatus.PAID,
            fulfillment_type=Order.FulfillmentType.SCHOOL_PICKUP,
        )
        review = PaymentReview.objects.create(order=pickup, reason=PaymentReview.Reason.REFUND_AFTER_RELEASE)
        self.assertEqual(self.act(pickup, "claim").data["code"], "PAYMENT_REVIEW_OPEN")
        review.delete()

        outsider = APIClient()
        other_city = City.objects.create(name="Other fulfilment city", code="OTF")
        outsider.force_authenticate(User.objects.create_user(username="other-city-staff", role="ADMIN", city=other_city))
        self.assertEqual(self.act(pickup, "claim", client=outsider).status_code, 404)
        self.assertEqual(outsider.get(reverse("fulfilment-queue")).data["results"], [])
        self.assertEqual(self.act(pickup, "claim").status_code, 200)
        self.assertEqual(self.act(pickup, "claim").status_code, 200)
        outsider.force_authenticate(self.boss)
        self.assertEqual(self.act(pickup, "claim", client=outsider).status_code, 409)
        self.pack(pickup)
        self.assertEqual(self.act(pickup, "pickup").status_code, 200)
        self.assertEqual(self.act(pickup, "pickup").status_code, 200)
        parent = self.parent_client.get(reverse("order-detail", args=[pickup.pk])).json()
        self.assertEqual(parent["status"], Order.Status.DELIVERED)
        self.assertIsNone(parent["tracking"])

        shipped = self.make_order(status=Order.Status.SHIPPED)
        sent = self.staff.get(reverse("fulfilment-queue"), {"tab": "sent"}).json()["results"]
        self.assertIn(str(shipped.pk), {str(row["id"]) for row in sent})

    def test_verified_capture_unlocks_packing_and_late_capture_does_not(self):
        for order_status, expected in ((Order.Status.PLACED, 200), (Order.Status.CANCELLED, 409)):
            with self.subTest(order_status=order_status):
                order = self.make_order(status=order_status, razorpay_order_id=f"rzp_day3_{order_status}")
                apply_provider_payment(order, {
                    "id": f"pay_day3_{order_status}",
                    "order_id": order.razorpay_order_id,
                    "amount": int(order.total * 100),
                    "currency": "INR",
                    "status": "captured",
                }, PaymentAttempt.Source.WEBHOOK)
                order.refresh_from_db()
                self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
                response = self.act(order, "claim")
                self.assertEqual(response.status_code, expected, response.json())
                if order_status == Order.Status.CANCELLED:
                    self.assertEqual(response.data["code"], "PAYMENT_REVIEW_OPEN")
                    self.assertFalse(hasattr(order, "packing"))


PARENT_DETAIL_KEYS = {
    "id", "order_number", "student", "student_name", "school_name", "status", "payment_view", "payment_status",
    "fulfillment_type", "payment_method", "subtotal", "total", "items", "status_events", "tracking",
    "created_at", "updated_at",
}


class GenericStatusCannotSkipFulfilmentTests(RazorpayTestBase):
    """PATCH/PUT /api/orders/<id>/ and bulk-status refuse MANAGED_STATUSES; /api/fulfilment/ still works."""

    def setUp(self):
        super().setUp()
        self.staff = APIClient()
        self.staff.force_authenticate(self.city_admin)
        self.boss_client = APIClient()
        self.boss_client.force_authenticate(self.boss)

    def snapshot(self, orders):
        from common.models import AuditLog
        ids = [o.pk for o in orders]
        return (
            dict(Order.objects.filter(pk__in=ids).values_list("pk", "status")),
            list(OrderStatusEvent.objects.filter(order_id__in=ids).order_by("pk").values_list("pk", "status", "note")),
            AuditLog.objects.filter(target_id__in=[str(i) for i in ids]).count(),
            self.stock(),
        )

    def cod(self, status=Order.Status.PLACED, **extra):
        return self.make_order(payment_method=Order.PaymentMethod.CASH_ON_DELIVERY, status=status, **extra)

    def act(self, order, command, data=None, client=None):
        return (client or self.staff).post(
            reverse("fulfilment-action", args=[order.pk, command]), data or {}, format="json",
        )

    def test_single_update_refuses_every_fulfilment_status_without_writing(self):
        cases = (
            (Order.Status.CONFIRMED, Order.Status.PROCESSING, {}),
            (Order.Status.PROCESSING, Order.Status.PACKED, {}),
            (Order.Status.PACKED, Order.Status.DISPATCHED, {}),
            (Order.Status.DISPATCHED, Order.Status.DELIVERED, {}),
            (Order.Status.PACKED, Order.Status.DELIVERED, {"fulfillment_type": Order.FulfillmentType.SCHOOL_PICKUP}),
        )
        for start, target, extra in cases:
            for client, method in ((self.staff, "patch"), (self.boss_client, "put")):
                with self.subTest(start=start, target=target, method=method):
                    order = self.cod(start, **extra)
                    before = self.snapshot([order])
                    response = getattr(client, method)(
                        reverse("order-detail", args=[order.pk]), {"status": target}, format="json",
                    )
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(response.json(), {"status": ["Use the fulfilment workflow to update this status."]})
                    self.assertEqual(self.snapshot([order]), before)

    def test_illegal_or_unpaid_moves_keep_their_own_reason(self):
        home_packed = self.cod(Order.Status.PACKED)
        response = self.staff.patch(reverse("order-detail", args=[home_packed.pk]), {"status": "DELIVERED"}, format="json")
        self.assertEqual(response.json(), {"status": ["Home delivery orders must be dispatched first."]})
        refunded = self.cod(payment_status=Order.PaymentStatus.REFUNDED)
        response = self.staff.patch(reverse("order-detail", args=[refunded.pk]), {"status": "CONFIRMED"}, format="json")
        self.assertEqual(response.json(), {"status": ["A refunded order cannot move through fulfilment."]})

    def test_bulk_with_a_fulfilment_status_refuses_the_whole_mixed_request(self):
        orders = [self.cod(s) for s in (Order.Status.PLACED, Order.Status.CONFIRMED, Order.Status.PROCESSING,
                                         Order.Status.PACKED, Order.Status.DELIVERED)]
        for target in ("PROCESSING", "PACKED", "DISPATCHED", "DELIVERED"):
            with self.subTest(target=target):
                before = self.snapshot(orders)
                response = self.staff.post(reverse("order-bulk-status"), {
                    "order_ids": [str(o.pk) for o in orders], "status": target, "note": "batch",
                }, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json(), {"status": ["Use the fulfilment workflow to update this status."]})
                self.assertEqual(self.snapshot(orders), before)

    def test_unmanaged_moves_still_work_single_and_bulk(self):
        placed = self.cod()
        response = self.staff.patch(reverse("order-detail", args=[placed.pk]), {"status": "CONFIRMED"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        dispatched = self.cod(Order.Status.DISPATCHED)
        response = self.boss_client.put(reverse("order-detail", args=[dispatched.pk]), {"status": "RETURNED"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

        movable = [self.cod(), self.cod(Order.Status.PROCESSING)]
        stuck = self.cod(Order.Status.DISPATCHED)
        response = self.staff.post(reverse("order-bulk-status"), {
            "order_ids": [str(o.pk) for o in (*movable, stuck)], "status": "CANCELLED",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["updated_count"], 2)
        self.assertEqual(body["skipped_ids"], [str(stuck.pk)])
        self.assertEqual(body["skipped_reasons"][str(stuck.pk)], "An order that is DISPATCHED cannot move to CANCELLED.")
        from inventory.models import StockMovement
        cancelled = StockMovement.objects.filter(reason="ORDER_CANCELLED")
        self.assertEqual(sorted(cancelled.values_list("reference_order_id", flat=True)),
                         sorted(o.pk for o in movable))
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, Order.Status.DISPATCHED)
        self.assertEqual(OrderStatusEvent.objects.filter(order=stuck).count(), 0)

    def test_staff_claim_pack_dispatch_and_deliver_with_parent_tracking(self):
        order = self.cod()
        parent_url = reverse("order-detail", args=[order.pk])

        before = self.parent_client.get(parent_url).json()
        self.assertEqual(set(before), PARENT_DETAIL_KEYS)
        self.assertIsNone(before["tracking"])

        school_admin = APIClient()
        school_admin.force_authenticate(self.school_admin)
        self.assertEqual(self.act(order, "claim", client=school_admin).status_code, 403)

        steps = (
            ("claim", {}, Order.Status.PROCESSING),
            ("confirm", {"item_id": str(order.items.get().pk), "confirmed": True}, Order.Status.PROCESSING),
            ("pack", {}, Order.Status.PACKED),
            ("handover", {"article_number": "EP123456789IN", "receipt_confirmed": True}, Order.Status.DISPATCHED),
        )
        for command, data, expected in steps:
            response = self.act(order, command, data)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["status"], expected)

        shipment = Shipment.objects.get(order=order)
        dispatched = self.parent_client.get(parent_url).json()
        self.assertEqual(set(dispatched), PARENT_DETAIL_KEYS)
        self.assertEqual(dispatched["status"], Order.Status.DISPATCHED)
        self.assertEqual(dispatched["tracking"]["article_number"], "EP123456789IN")
        self.assertEqual(dispatched["tracking"]["booked_at"],
                         shipment.booked_at.isoformat().replace("+00:00", "Z"))
        self.assertTrue(all(set(event) == {"status", "timestamp"} for event in dispatched["status_events"]))

        response = self.act(order, "deliver")
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DELIVERED)
        self.assertEqual(
            list(OrderStatusEvent.objects.filter(order=order).order_by("timestamp").values_list("status", flat=True)),
            ["PROCESSING", "PACKED", "DISPATCHED", "DELIVERED"],
        )
        delivered = self.parent_client.get(parent_url).json()
        self.assertEqual(delivered["tracking"]["article_number"], "EP123456789IN")

        staff_view = self.staff.get(parent_url).json()
        self.assertIn("payment_reviews", staff_view)
        self.assertNotIn("tracking", staff_view)

        other_parent = User.objects.create_user(username="other-parent-day3", role="PARENT", city=self.city)
        outsider = APIClient()
        outsider.force_authenticate(other_parent)
        self.assertEqual(outsider.get(parent_url).status_code, 404)
