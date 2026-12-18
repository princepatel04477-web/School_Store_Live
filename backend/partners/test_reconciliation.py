"""
Financial reconciliation tests for the School Partner commission ledger.

Every scenario drives the real order workflow (status changes, payment
capture, refunds, Razorpay notifications, size exchanges) and then checks the
ledger, the balances, the dashboard and the downloaded reports agree.
Synthetic data only.
"""

import csv
import hashlib
import hmac
import io
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from orders.models import Order, OrderItem, OrderItemExchange
from orders.refunds import RefundError, record_refund
from orders.status import change_order_status, record_payment
from schools.models import City, School, Student

from .commission import get_school_commission_balances, sync_order_commission
from .models import (
    PartnerAdminGrant,
    SchoolCommissionLedger,
    SchoolCommissionRule,
    SchoolCommissionRuleItem,
    SchoolSettlement,
)

WEBHOOK_SECRET = "whsec_partner_tests"
L = SchoolCommissionLedger.EntryType


def ledger_total(school=None, order=None) -> int:
    qs = SchoolCommissionLedger.objects.all()
    if school is not None:
        qs = qs.filter(school=school)
    if order is not None:
        qs = qs.filter(order=order)
    return sum(qs.values_list("commission_paise", flat=True))


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        uid = uuid.uuid4().hex[:5].upper()
        cls.city = City.objects.create(name=f"Surat {uid}", code=f"S{uid[:3]}", state="Gujarat")
        cls.other_city = City.objects.create(name=f"Pune {uid}", code=f"P{uid[:3]}", state="Maharashtra")
        cls.school = School.objects.create(name="Test Vidyalaya", code=f"TV{uid}", city=cls.city)
        cls.other_school = School.objects.create(name="Other Vidyalaya", code=f"OV{uid}", city=cls.other_city)
        cls.boss = User.objects.create_user(username=f"boss_{uid}", password="x-Boss-Pass-91!", role=User.Role.BOSS)
        cls.admin = User.objects.create_user(
            username=f"admin_{uid}", password="x-Admin-Pass-91!", role=User.Role.ADMIN, city=cls.city
        )
        cls.other_admin = User.objects.create_user(
            username=f"admin2_{uid}", password="x-Admin-Pass-91!", role=User.Role.ADMIN, city=cls.other_city
        )
        cls.shirts, _ = Category.objects.get_or_create(slug=f"shirts-{uid.lower()}", defaults={"name": "Shirts"})
        cls.ties, _ = Category.objects.get_or_create(slug=f"ties-{uid.lower()}", defaults={"name": "Ties"})
        cls.shirt = Product.objects.create(
            name="White Shirt", category=cls.shirts, school=cls.school,
            cost_price=Decimal("300.00"), selling_price=Decimal("500.00"),
        )
        cls.tie = Product.objects.create(
            name="School Tie", category=cls.ties, school=cls.school,
            cost_price=Decimal("50.00"), selling_price=Decimal("100.00"),
        )
        cls.shirt_30 = ProductVariant.objects.create(product=cls.shirt, sku=f"SH30-{uid}", size="30")
        cls.shirt_32 = ProductVariant.objects.create(product=cls.shirt, sku=f"SH32-{uid}", size="32")
        cls.tie_std = ProductVariant.objects.create(product=cls.tie, sku=f"TIE-{uid}", size="STD")
        cls.student = Student.objects.create(
            school=cls.school, name="Synthetic Child", gr_number=f"GR-{uid}", class_name="Class 5", section="A",
        )
        cls.other_student = Student.objects.create(
            school=cls.other_school, name="Synthetic Other", gr_number=f"GO-{uid}", class_name="Class 6", section="A",
        )

    n = 0

    def rule(self, *, rate="10.00", method=SchoolCommissionRule.Method.PERCENTAGE, fixed=0, start=date(2025, 4, 1), school=None):
        return SchoolCommissionRule.objects.create(
            school=school or self.school, method=method, default_rate_percent=Decimal(rate),
            fixed_amount_paise=fixed, effective_from=start, created_by=self.boss,
        )

    def order(self, lines, *, status=Order.Status.DISPATCHED, paid=True, method=Order.PaymentMethod.ONLINE,
              discount=Decimal("0"), delivery=Decimal("0"), student=None):
        Base.n += 1
        subtotal = sum(Decimal(price) * qty for _, qty, price in lines)
        o = Order.objects.create(
            order_number=f"T-{uuid.uuid4().hex[:8]}",
            student=student or self.student,
            placed_by=self.boss,
            status=status,
            payment_method=method,
            payment_status=Order.PaymentStatus.PAID if paid else Order.PaymentStatus.PENDING,
            razorpay_order_id=f"order_t{uuid.uuid4().hex[:10]}",
            subtotal=subtotal,
            total=subtotal - discount + delivery,
        )
        for variant, qty, price in lines:
            OrderItem.objects.create(
                order=o, variant=variant, category=variant.product.category, quantity=qty,
                unit_price_snapshot=Decimal(price), unit_cost_snapshot=Decimal("1.00"),
            )
        return o

    def move(self, order, status):
        with self.captureOnCommitCallbacks(execute=True):
            changed = change_order_status(Order.objects.filter(pk=order.pk), status, self.boss)
        order.refresh_from_db()
        return changed

    def refund(self, order, amount_paise, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return record_refund(order, amount_paise=amount_paise, user=self.boss, **kw)

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c


class ScenarioTests(Base):
    # A: ₹10,000 eligible at 10% earns ₹1,000.
    def test_a_percentage_commission(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 20, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 100000)
        earned = SchoolCommissionLedger.objects.get(order=o)
        self.assertEqual(earned.entry_type, L.EARNED)
        self.assertEqual(earned.eligible_amount_paise, 1000000)
        self.assertEqual(earned.rate_percent, Decimal("10.00"))
        # Re-running the sync any number of times writes nothing new.
        for _ in range(3):
            self.assertEqual(sync_order_commission(o.id), [])
        self.assertEqual(SchoolCommissionLedger.objects.filter(order=o).count(), 1)

    # B: refund ₹4,000 of ₹10,000 reverses ₹400, leaving ₹600.
    def test_b_partial_refund(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 20, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        self.refund(o, 400000)
        rev = SchoolCommissionLedger.objects.filter(order=o, entry_type=L.REFUND_REVERSAL)
        self.assertEqual(sum(e.commission_paise for e in rev), -40000)
        self.assertEqual(ledger_total(order=o), 60000)

    # C: refunds of ₹3,000 + ₹2,000 + ₹5,000 reverse exactly ₹1,000, never more.
    def test_c_multiple_partial_refunds_never_over_reverse(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 20, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        self.refund(o, 300000, idempotency_key="r1")
        self.assertEqual(ledger_total(order=o), 70000)
        self.refund(o, 200000, idempotency_key="r2")
        self.assertEqual(ledger_total(order=o), 50000)
        self.refund(o, 500000, idempotency_key="r3")
        self.assertEqual(ledger_total(order=o), 0)
        reversed_total = sum(
            SchoolCommissionLedger.objects.filter(order=o, entry_type=L.REFUND_REVERSAL).values_list("commission_paise", flat=True)
        )
        self.assertEqual(reversed_total, -100000)
        # The same refund sent again is the same refund, not a new one.
        again, created = self.refund(o, 500000, idempotency_key="r3")
        self.assertFalse(created)
        # More than was paid is refused outright.
        with self.assertRaises(RefundError):
            self.refund(o, 1, idempotency_key="r4")
        # A forced re-sync cannot push earned commission below zero.
        sync_order_commission(o.id)
        self.assertEqual(ledger_total(order=o), 0)

    def test_c_rounding_across_refunds(self):
        # 3 x ₹333.33 at 7.5%: each refund is measured against the cumulative total,
        # so the paise always add up to the exact target.
        self.rule(rate="7.50")
        o = self.order([(self.shirt_30, 3, "333.33")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 7500)  # 99999 x 7.5% = 7499.925 -> 7500
        for amt in (33333, 33333, 33333):
            self.refund(o, amt)
        self.assertEqual(ledger_total(order=o), 0)

    # D: earned ₹10,000, paid ₹6,000, ₹4,000 outstanding.
    def test_d_partial_settlement(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 200, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(self.school), 1000000)
        res = self.client_for(self.boss).post(
            "/api/partners/settlements/",
            {"school": str(self.school.id), "amount_paise": 600000, "payment_method": "BANK_TRANSFER", "transaction_reference": "UTR-SYN-1"},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertTrue(res.json()["is_partial"])
        bal = get_school_commission_balances(self.school.id)
        self.assertEqual((bal["lifetime_earned_paise"], bal["lifetime_paid_paise"], bal["pending_commission_paise"]), (1000000, 600000, 400000))
        dash = self.client_for(self.boss).get(f"/api/partners/dashboard/?school={self.school.id}&preset=30d").json()
        self.assertEqual(dash["kpis"]["pending_commission_paise"], 400000)
        self.assertEqual(dash["kpis"]["commission_paid_paise"], 600000)

    # E: fully paid, then ₹2,000 reversed: -₹2,000 is carried forward.
    def test_e_refund_after_settlement_carries_forward(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 200, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        boss = self.client_for(self.boss)
        s = boss.post("/api/partners/settlements/", {"school": str(self.school.id), "amount_paise": 1000000}, format="json")
        self.assertEqual(s.status_code, 201, s.content)
        settled = list(SchoolCommissionLedger.objects.filter(order=o).values_list("id", "commission_paise", "status"))
        self.assertTrue(all(st == SchoolCommissionLedger.Status.SETTLED for _, _, st in settled))

        self.refund(o, 2000000)  # ₹20,000 of goods refunded -> ₹2,000 commission back
        self.assertEqual(get_school_commission_balances(self.school.id)["pending_commission_paise"], -200000)
        # The settled entry and the settlement are untouched; the adjustment is a new row.
        self.assertEqual(
            settled,
            list(SchoolCommissionLedger.objects.filter(id__in=[r[0] for r in settled]).values_list("id", "commission_paise", "status")),
        )
        self.assertEqual(SchoolSettlement.objects.get().amount_paise, 1000000)
        adj = SchoolCommissionLedger.objects.get(order=o, entry_type=L.REFUND_REVERSAL)
        self.assertEqual(adj.commission_paise, -200000)

        # Nothing more can be paid while the school owes money back...
        self.assertEqual(
            boss.post("/api/partners/settlements/", {"school": str(self.school.id), "amount_paise": 100}, format="json").status_code,
            400,
        )
        # ...and the next earnings absorb the carried-forward amount.
        o2 = self.order([(self.shirt_30, 100, "500.00")])
        self.move(o2, Order.Status.DELIVERED)
        self.assertEqual(get_school_commission_balances(self.school.id)["pending_commission_paise"], 300000)

    # F: a new rate applies to new sales only.
    def test_f_rate_change_keeps_history(self):
        old_rule = self.rule(rate="10.00", start=date(2025, 4, 1))
        o1 = self.order([(self.shirt_30, 2, "500.00")])
        self.move(o1, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o1), 10000)

        boss = self.client_for(self.boss)
        # Editing the rate of a rule already used is refused...
        r = boss.patch(f"/api/partners/commission-rules/{old_rule.id}/", {"default_rate_percent": "15.00"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        # ...the way to change it is an end date plus a new rule.
        today = timezone.localdate()
        self.assertEqual(
            boss.patch(f"/api/partners/commission-rules/{old_rule.id}/", {"effective_to": (today - timedelta(days=1)).isoformat()}, format="json").status_code,
            200,
        )
        new = boss.post(
            "/api/partners/commission-rules/",
            {"school": str(self.school.id), "method": "PERCENTAGE", "default_rate_percent": "15.00", "effective_from": today.isoformat()},
            format="json",
        )
        self.assertEqual(new.status_code, 201, new.content)

        o2 = self.order([(self.shirt_30, 2, "500.00")])
        self.move(o2, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o2), 15000)
        self.assertEqual(ledger_total(order=o1), 10000)
        # A refund on the old order still uses the old 10%.
        self.refund(o1, 50000)
        self.assertEqual(ledger_total(order=o1), 5000)

    # H: ₹30 per shirt on 10 shirts = ₹300; 2 returned leaves ₹240.
    def test_h_fixed_per_unit_with_return(self):
        self.rule(method=SchoolCommissionRule.Method.FIXED_PER_UNIT, fixed=3000)
        o = self.order([(self.shirt_30, 10, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 30000)
        item = o.items.get()
        self.refund(o, 100000, order_item=item, quantity=2)
        self.assertEqual(ledger_total(order=o), 24000)
        rev = SchoolCommissionLedger.objects.get(order=o, entry_type=L.REFUND_REVERSAL)
        self.assertEqual((rev.eligible_quantity, rev.eligible_amount_paise), (-2, -100000))
        # Returning more units than were bought is refused.
        with self.assertRaises(RefundError):
            self.refund(o, 0, order_item=item, quantity=9)


class LifecycleTests(Base):
    def test_payment_after_delivery_earns_once(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 2, "500.00")], status=Order.Status.DELIVERED, paid=False)
        sync_order_commission(o.id)
        self.assertEqual(ledger_total(order=o), 0)  # delivered but not paid
        with self.captureOnCommitCallbacks(execute=True):
            record_payment(Order.objects.filter(pk=o.pk), payment_id="pay_syn_1")
        o.refresh_from_db()
        self.assertEqual(o.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(ledger_total(order=o), 10000)
        with self.captureOnCommitCallbacks(execute=True):
            record_payment(Order.objects.filter(pk=o.pk), payment_id="pay_syn_1")  # retried verify
        self.assertEqual(SchoolCommissionLedger.objects.filter(order=o).count(), 1)

    def test_cod_delivered_counts_as_paid(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 2, "500.00")], paid=False, method=Order.PaymentMethod.CASH_ON_DELIVERY)
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 10000)

    def test_cancelled_order_earns_nothing(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 2, "500.00")], status=Order.Status.CONFIRMED)
        self.move(o, Order.Status.CANCELLED)
        self.assertFalse(SchoolCommissionLedger.objects.filter(order=o).exists())

    def test_full_return_reverses_everything(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 2, "500.00"), (self.tie_std, 1, "100.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 11000)
        self.move(o, Order.Status.RETURNED)
        self.assertEqual(ledger_total(order=o), 0)
        # A refund recorded after the return changes nothing further.
        self.refund(o, 110000)
        self.assertEqual(ledger_total(order=o), 0)
        for e in SchoolCommissionLedger.objects.filter(order=o, commission_paise__gt=0):
            self.assertEqual(e.status, SchoolCommissionLedger.Status.REVERSED)

    def test_discount_is_spread_over_lines(self):
        self.rule(rate="10.00")
        # ₹1,100 of goods, ₹110 discount -> ₹990 eligible -> ₹99 commission.
        o = self.order([(self.shirt_30, 2, "500.00"), (self.tie_std, 1, "100.00")], discount=Decimal("110.00"))
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 9900)
        self.assertEqual(
            sum(SchoolCommissionLedger.objects.filter(order=o).values_list("eligible_amount_paise", flat=True)), 99000
        )

    def test_delivery_charge_is_not_commissioned(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 2, "500.00")], delivery=Decimal("50.00"))
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 10000)
        # Refunding the whole payment (goods + delivery) reverses exactly the goods.
        self.refund(o, 105000)
        self.assertEqual(ledger_total(order=o), 0)

    def test_category_and_product_overrides(self):
        rule = self.rule(method=SchoolCommissionRule.Method.DEFAULT_WITH_OVERRIDES, rate="10.00")
        SchoolCommissionRuleItem.objects.create(rule=rule, product=self.tie, override_type="FIXED_PER_UNIT", fixed_amount_paise=1500)
        SchoolCommissionRuleItem.objects.create(rule=rule, category=self.shirts, override_type="PERCENTAGE", rate_percent=Decimal("12.00"))
        o = self.order([(self.shirt_30, 2, "500.00"), (self.tie_std, 2, "100.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 12000 + 3000)

    def test_product_specific_rule_and_exclusion(self):
        rule = self.rule(method=SchoolCommissionRule.Method.PRODUCT_SPECIFIC)
        SchoolCommissionRuleItem.objects.create(rule=rule, product=self.shirt, override_type="PERCENTAGE", rate_percent=Decimal("5.00"))
        o = self.order([(self.shirt_30, 2, "500.00"), (self.tie_std, 1, "100.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(ledger_total(order=o), 5000)  # the tie has no rate under a product-only rule
        tie_entry = SchoolCommissionLedger.objects.get(order=o, product=self.tie)
        self.assertEqual((tie_entry.commission_paise, tie_entry.eligible_amount_paise), (0, 10000))

    def test_no_rule_means_no_entries(self):
        o = self.order([(self.shirt_30, 2, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertFalse(SchoolCommissionLedger.objects.exists())
        # Configured later, a backfill picks the order up exactly once.
        self.rule(rate="10.00")
        boss = self.client_for(self.boss)
        prev = boss.post("/api/partners/commission-rules/backfill/", {"school": str(self.school.id), "preset": "30d", "preview": True}, format="json")
        self.assertEqual(prev.json()["eligible_orders"], 1)
        self.assertEqual(prev.json()["estimated_commission_paise"], 10000)
        for _ in range(2):
            boss.post("/api/partners/commission-rules/backfill/", {"school": str(self.school.id), "preview": False}, format="json")
        self.assertEqual(ledger_total(order=o), 10000)


class ExchangeTests(Base):
    def setUp(self):
        self.rule(rate="10.00")
        self.o = self.order([(self.shirt_30, 1, "500.00")])
        self.move(self.o, Order.Status.DELIVERED)
        self.item = self.o.items.get()

    def exchange(self, price=None, to_size="32"):
        with self.captureOnCommitCallbacks(execute=True):
            OrderItemExchange.objects.create(
                order_item=self.item, from_size="30", to_size=to_size, reason="TOO_SMALL",
                unit_price_after=Decimal(price) if price else None, created_by=self.boss,
            )

    def test_same_price_exchange_changes_nothing(self):
        self.exchange()
        self.assertEqual(ledger_total(order=self.o), 5000)
        self.assertEqual(SchoolCommissionLedger.objects.filter(order=self.o).count(), 1)

    def test_higher_price_exchange_earns_the_difference(self):
        self.exchange("600.00")
        adj = SchoolCommissionLedger.objects.get(order=self.o, entry_type=L.EXCHANGE_ADJUSTMENT)
        self.assertEqual((adj.commission_paise, adj.eligible_amount_paise), (1000, 10000))
        self.assertEqual(ledger_total(order=self.o), 6000)

    def test_lower_price_exchange_reverses_the_difference(self):
        self.exchange("450.00")
        self.assertEqual(ledger_total(order=self.o), 4500)
        # Changing back to the original price nets the adjustment to zero.
        self.exchange("500.00", to_size="30")
        self.assertEqual(ledger_total(order=self.o), 5000)

    def test_exchange_then_return(self):
        self.exchange("600.00")
        self.move(self.o, Order.Status.RETURNED)
        self.assertEqual(ledger_total(order=self.o), 0)


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class WebhookRefundTests(Base):
    def post_refund(self, order, refund_id, amount, event_id):
        body = json.dumps({
            "event": "refund.processed",
            "event_id": event_id,
            "payload": {
                "refund": {"entity": {"id": refund_id, "payment_id": "pay_web_1", "amount": amount, "currency": "INR"}},
                "payment": {"entity": {"id": "pay_web_1", "order_id": order.razorpay_order_id, "amount": int(order.total * 100), "currency": "INR"}},
            },
        }).encode()
        sig = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("razorpay-webhook"), body, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=sig)

    def test_razorpay_partial_refund_reverses_and_retries_are_ignored(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 20, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        self.assertEqual(self.post_refund(o, "rfnd_1", 400000, "evt_r1").status_code, 200)
        self.assertEqual(ledger_total(order=o), 60000)
        # Same notification again, and the same refund under a new event id.
        self.post_refund(o, "rfnd_1", 400000, "evt_r1")
        self.post_refund(o, "rfnd_1", 400000, "evt_r1b")
        self.assertEqual(o.refunds.count(), 1)
        self.assertEqual(ledger_total(order=o), 60000)

    def test_refund_events_stored_by_another_handler_are_imported(self):
        from orders.models import PaymentEvent
        from partners.tasks import sync_commissions

        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 20, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        PaymentEvent.objects.create(
            event_id="evt_sb_1", event_type="refund.processed", state=PaymentEvent.State.IGNORED,
            payload={"event": "refund.processed", "payload": {
                "refund": {"entity": {"id": "rfnd_sb_1", "payment_id": "pay_x", "amount": 1000000}},
                "payment": {"entity": {"id": "pay_x", "order_id": o.razorpay_order_id}},
            }},
        )
        with self.captureOnCommitCallbacks(execute=True):
            result = sync_commissions()
        self.assertEqual(result["refunds_imported"], 1)
        self.assertEqual(ledger_total(order=o), 0)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(sync_commissions()["refunds_imported"], 0)


class OutsideDjangoChangeTests(Base):
    def test_status_written_directly_to_the_table_is_caught_up(self):
        """The Supabase store functions update orders_order without running Django code."""
        from partners.tasks import sync_commissions

        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 2, "500.00")])
        Order.objects.filter(pk=o.pk).update(status=Order.Status.DELIVERED, updated_at=timezone.now())
        self.assertEqual(ledger_total(order=o), 0)
        sync_commissions()
        self.assertEqual(ledger_total(order=o), 10000)
        Order.objects.filter(pk=o.pk).update(status=Order.Status.RETURNED, updated_at=timezone.now())
        sync_commissions()
        self.assertEqual(ledger_total(order=o), 0)


class AccessTests(Base):
    def test_admin_needs_a_boss_grant_for_money_actions(self):
        self.rule(rate="10.00")
        o = self.order([(self.shirt_30, 20, "500.00")])
        self.move(o, Order.Status.DELIVERED)
        admin = self.client_for(self.admin)
        rule_body = {"school": str(self.school.id), "method": "PERCENTAGE", "default_rate_percent": "12.00", "effective_from": "2030-01-01"}
        self.assertEqual(admin.post("/api/partners/commission-rules/", rule_body, format="json").status_code, 403)
        # Refused before validation: an empty body is a 403, not a 400 that echoes field rules.
        self.assertEqual(admin.post("/api/partners/commission-rules/", {}, format="json").status_code, 403)
        self.assertEqual(admin.post("/api/partners/settlements/", {"school": str(self.school.id), "amount_paise": 100}, format="json").status_code, 403)
        self.assertEqual(admin.post("/api/partners/refunds/", {"order": str(o.id), "amount_paise": 100}, format="json").status_code, 403)
        self.assertEqual(admin.get("/api/partners/admin-grants/").status_code, 403)

        boss = self.client_for(self.boss)
        g = boss.post("/api/partners/admin-grants/", {"admin_id": str(self.admin.id), "can_manage_commission": True, "can_record_settlements": True}, format="json")
        self.assertEqual(g.status_code, 200)
        self.assertEqual(admin.post("/api/partners/commission-rules/", rule_body, format="json").status_code, 201)
        self.assertEqual(admin.post("/api/partners/settlements/", {"school": str(self.school.id), "amount_paise": 100}, format="json").status_code, 201)

        # Refund by order number (what the screen sends), twice with one key: one refund.
        body = {"order_number": o.order_number.lower(), "amount_paise": 50000, "reason": "fit", "idempotency_key": "ui-r1"}
        with self.captureOnCommitCallbacks(execute=True):
            r1 = admin.post("/api/partners/refunds/", body, format="json")
            r2 = admin.post("/api/partners/refunds/", body, format="json")
        self.assertEqual(r1.status_code, 201, r1.content)
        self.assertEqual(r1.json()["id"], r2.json()["id"])
        self.assertEqual(ledger_total(order=o), 100000 - 5000)
        self.assertEqual(admin.post("/api/partners/refunds/", {"order_number": "NO-SUCH", "amount_paise": 1}, format="json").status_code, 404)

        # A grant never reaches outside the Admin's city.
        PartnerAdminGrant.objects.create(admin=self.other_admin, can_manage_commission=True, can_record_settlements=True)
        other = self.client_for(self.other_admin)
        self.assertEqual(other.post("/api/partners/settlements/", {"school": str(self.school.id), "amount_paise": 100}, format="json").status_code, 403)
        self.assertEqual(other.get(f"/api/partners/dashboard/?school={self.school.id}").status_code, 403)
        summary = other.get("/api/partners/settlements/summary/").json()["results"]
        self.assertNotIn(str(self.school.id), [r["school_id"] for r in summary])

    def test_admin_overview_lists_assigned_schools_only(self):
        admin = self.client_for(self.admin)
        rows = admin.get("/api/partners/settlements/summary/").json()
        ids = [r["school_id"] for r in rows["results"]]
        self.assertIn(str(self.school.id), ids)
        self.assertNotIn(str(self.other_school.id), ids)
        self.assertFalse(rows["permissions"]["can_record_settlements"])
        self.assertEqual(admin.get(f"/api/partners/my-commission/?school={self.school.id}").status_code, 200)
        self.assertEqual(admin.get(f"/api/partners/my-commission/?school={self.other_school.id}").status_code, 403)


class ReportReconciliationTests(Base):
    def test_dashboard_ledger_and_reports_agree(self):
        rule = self.rule(method=SchoolCommissionRule.Method.DEFAULT_WITH_OVERRIDES, rate="10.00")
        SchoolCommissionRuleItem.objects.create(rule=rule, product=self.tie, override_type="FIXED_PER_UNIT", fixed_amount_paise=1500)
        o1 = self.order([(self.shirt_30, 4, "500.00"), (self.tie_std, 2, "100.00")])
        o2 = self.order([(self.shirt_32, 2, "500.00")], discount=Decimal("100.00"))
        o3 = self.order([(self.tie_std, 3, "100.00")], status=Order.Status.CONFIRMED)
        for o in (o1, o2):
            self.move(o, Order.Status.DELIVERED)
        self.move(o3, Order.Status.CANCELLED)
        self.refund(o1, 50000, order_item=o1.items.get(variant=self.shirt_30), quantity=1)
        boss = self.client_for(self.boss)
        boss.post("/api/partners/settlements/", {"school": str(self.school.id), "amount_paise": 10000}, format="json")

        ledger = SchoolCommissionLedger.objects.filter(school=self.school)
        ledger_comm = sum(ledger.values_list("commission_paise", flat=True))
        ledger_sales = sum(ledger.values_list("eligible_amount_paise", flat=True))
        ledger_units = sum(ledger.values_list("eligible_quantity", flat=True))
        # o1: 3 shirts kept (₹1,500) + 2 ties (₹200); o2: ₹1,000 - ₹100 = ₹900.
        self.assertEqual(ledger_sales, 150000 + 20000 + 90000)
        self.assertEqual(ledger_units, 3 + 2 + 2)
        self.assertEqual(ledger_comm, 15000 + 3000 + 9000)

        q = f"school={self.school.id}&preset=30d"
        dash = boss.get(f"/api/partners/dashboard/?{q}").json()["kpis"]
        self.assertEqual(dash["total_net_sales_paise"], ledger_sales)
        self.assertEqual(dash["total_uniforms_sold"], ledger_units)
        self.assertEqual(dash["total_orders"], 2)
        self.assertEqual(dash["commission_earned_paise"], ledger_comm)
        self.assertEqual(dash["commission_paid_paise"], 10000)
        self.assertEqual(dash["pending_commission_paise"], ledger_comm - 10000)

        an = boss.get(f"/api/partners/analytics/?{q}").json()
        self.assertEqual(sum(p["net_sales_paise"] for p in an["products"]), ledger_sales)
        self.assertEqual(sum(p["commission_paise"] for p in an["products"]), ledger_comm)
        self.assertEqual(sum(c["net_sales_paise"] for c in an["classes"]), ledger_sales)
        self.assertEqual(sum(t["sales_paise"] for t in an["trend"]), ledger_sales)
        self.assertEqual(an["returns"]["cancelled_units"], 3)
        self.assertEqual(an["returns"]["returned_units"], 1)
        self.assertEqual(an["returns"]["refunded_amount_paise"], 50000)

        def csv_rows(report):
            r = boss.get(f"/api/partners/reports/download/?{q}&report_type={report}&format=csv")
            self.assertEqual(r.status_code, 200, report)
            return list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))

        def rupees(text):
            return int(Decimal(text.replace("'", "").replace("Rs.", "").replace(",", "").strip()) * 100)

        commission_rows = csv_rows("commission")
        self.assertEqual(rupees(commission_rows[-1][-1]), ledger_comm)
        products = csv_rows("products")
        self.assertEqual(rupees(products[-1][5]), ledger_sales)
        self.assertEqual(rupees(products[-1][6]), ledger_comm)
        summary = {row[0]: row[1] for row in csv_rows("sales")[1:]}
        self.assertEqual(rupees(summary["Pending Commission Balance"]), ledger_comm - 10000)
        self.assertEqual(rupees(summary["Total Net Sales"]), ledger_sales)

        for fmt, magic in (("pdf", b"%PDF"), ("xlsx", b"PK")):
            for report in ("sales", "products", "classes", "commission", "settlements"):
                r = boss.get(f"/api/partners/reports/download/?{q}&report_type={report}&format={fmt}")
                self.assertEqual(r.status_code, 200, (fmt, report))
                self.assertTrue(r.content.startswith(magic), (fmt, report))
                self.assertNotIn(b"Synthetic Child", r.content)

        # Another school's partner, or an Admin of another city, cannot download this school's reports.
        self.assertEqual(
            self.client_for(self.other_admin).get(f"/api/partners/reports/download/?{q}&format=csv").status_code, 403
        )


class ExportFormattingTests(TestCase):
    def test_amounts_stay_readable_and_formulas_stay_neutralised(self):
        from .exports import build_csv_bytes, build_xlsx_bytes, sanitize_cell

        self.assertEqual(sanitize_cell("-Rs. 31"), "-Rs. 31")
        self.assertEqual(sanitize_cell("-Rs. 1,234.50"), "-Rs. 1,234.50")
        self.assertEqual(sanitize_cell("-"), "-")
        self.assertEqual(sanitize_cell("-12.5%"), "-12.5%")
        for evil in ("=HYPERLINK(\"x\")", "+1+1", "-1+cmd|' /C calc'!A0", "@SUM(A1)", "-Rs. 1=2"):
            self.assertTrue(sanitize_cell(evil).startswith("'"), evil)

        csv_text = build_csv_bytes(["Amount"], [["-Rs. 31"], ["=1+1"]]).decode("utf-8-sig")
        self.assertIn("\n-Rs. 31", csv_text.replace("\r", ""))
        self.assertIn("'=1+1", csv_text)

        import openpyxl

        data = build_xlsx_bytes(
            title="T", school_name="S", school_code="C", period_label="P",
            columns=["Item", "Amount"], rows=[["Shirt", "Rs. 1,234.50"], ["Refund", "-Rs. 31"]],
            totals_row=["TOTAL", "Rs. 1,203.50"],
        )
        ws = openpyxl.load_workbook(io.BytesIO(data)).active
        values = [r for r in ws.iter_rows(min_row=7, values_only=True)]
        self.assertEqual(float(values[0][1]), 1234.5)
        self.assertEqual(float(values[1][1]), -31.0)
        self.assertEqual(float(values[2][1]), 1203.5)
        self.assertNotIn("\u2014", ws["A1"].value)


class ClassOrderTests(TestCase):
    def test_classes_sort_by_number(self):
        from .analytics import _class_sort_key

        names = ["Class 10", "Class 2", "Nursery", "Class 1", "Unassigned"]
        ordered = [r["class_name"] for r in sorted(({"class_name": n} for n in names), key=_class_sort_key)]
        self.assertEqual(ordered, ["Class 1", "Class 2", "Class 10", "Nursery", "Unassigned"])
