from datetime import date, timedelta
from decimal import Decimal
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from orders.models import Order, OrderItem
from schools.models import City, Grade, School, Student
from .commission import (
    apply_backfill,
    preview_backfill,
    record_exchange_adjustment,
    record_order_commission,
    record_refund_reversal,
)
from .models import (
    SchoolCommissionLedger,
    SchoolCommissionRule,
    SchoolCommissionRuleItem,
    SchoolPartnerProfile,
    SchoolSettlement,
)


class SchoolPartnerPortalTests(TestCase):
    def setUp(self):
        cache.clear()  # sign-in attempts count across tests

    @classmethod
    def setUpTestData(cls):
        cls.city1 = City.objects.create(name="Surat", code="SRT", state="Gujarat")
        cls.city2 = City.objects.create(name="Ahmedabad", code="AMD", state="Other test state")
        cls.school1 = School.objects.create(name="KV Surat", code="KVSRT", city=cls.city1)
        cls.school2 = School.objects.create(name="KV Ahmedabad", code="KVAMD", city=cls.city2)
        cls.grade, _ = Grade.objects.get_or_create(name="Class 5", defaults={"sort_order": 8})

        cls.boss = User.objects.create_user(
            username="boss_p", password="BossPassword123!", role=User.Role.BOSS, is_superuser=True, is_staff=True
        )
        cls.admin1 = User.objects.create_user(
            username="admin_p1", password="AdminPassword123!", role=User.Role.ADMIN, city=cls.city1, is_staff=True
        )
        cls.admin2 = User.objects.create_user(
            username="admin_p2", password="AdminPassword123!", role=User.Role.ADMIN, city=cls.city2, is_staff=True
        )

        cls.cat_shirt, _ = Category.objects.get_or_create(slug="shirts", defaults={"name": "Shirts"})
        cls.cat_acc, _ = Category.objects.get_or_create(slug="accessories", defaults={"name": "Accessories"})
        cls.prod_shirt = Product.objects.create(
            name="KV White Shirt", category=cls.cat_shirt, school=cls.school1, cost_price=Decimal("300.00"), selling_price=Decimal("500.00")
        )
        cls.prod_tie = Product.objects.create(
            name="KV Tie", category=cls.cat_acc, school=cls.school1, cost_price=Decimal("50.00"), selling_price=Decimal("100.00")
        )
        cls.var_shirt = ProductVariant.objects.create(
            product=cls.prod_shirt, sku="KV-SH-30", size="30"
        )
        cls.var_tie = ProductVariant.objects.create(
            product=cls.prod_tie, sku="KV-TIE-STD", size="STD"
        )

        cls.student1 = Student.objects.create(
            school=cls.school1, name="Aarav Mehta", gr_number="GR-1001", class_name="Class 5", section="A", grade=cls.grade, gender="BOY"
        )
        cls.student2 = Student.objects.create(
            school=cls.school2, name="Diya Shah", gr_number="GR-2001", class_name="Class 6", section="A", grade=cls.grade, gender="GIRL"
        )

    def _make_delivered_paid_order(self, school, student, items_spec, *, order_num, discount=Decimal("0")):
        subtotal = sum(v.product.selling_price * qty for v, qty in items_spec)
        total = max(subtotal - discount, Decimal("0"))
        order = Order.objects.create(
            order_number=order_num,
            school=school,
            city=school.city,
            student=student,
            placed_by=self.boss,
            status=Order.Status.DELIVERED,
            payment_status=Order.PaymentStatus.PAID,
            subtotal=subtotal,
            total=total,
        )
        for v, qty in items_spec:
            unit_p = v.product.selling_price
            OrderItem.objects.create(
                order=order,
                variant=v,
                category=v.product.category,
                quantity=qty,
                unit_price_snapshot=unit_p,
                unit_cost_snapshot=v.product.cost_price,
            )
        return order

    def test_account_lifecycle_scoping_expiry_and_password_change(self):
        client = APIClient()
        # Admin1 creates account for school1 (same city)
        client.force_authenticate(user=self.admin1)
        res = client.post(
            "/api/partners/accounts/",
            {"school": str(self.school1.id), "contact_person": "Principal Joshi", "designation": "Principal", "mobile": "9876543210"},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.json())
        data = res.json()
        self.assertTrue(data["username"].startswith("SCH-KVSRT-"))
        self.assertTrue(data.get("temporary_password"))
        temp_pw = data["temporary_password"]

        # Admin1 cannot create account for school2 (other state)
        denied = client.post(
            "/api/partners/accounts/",
            {"school": str(self.school2.id), "contact_person": "Other Principal"},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)

        # List API never returns temporary_password
        listed = client.get("/api/partners/accounts/")
        self.assertEqual(listed.status_code, 200)
        for row in listed.json()["results"]:
            self.assertNotIn("temporary_password", row)

        # Partner logs in with temporary password -> must_change_password=True blocks dashboard
        anon = APIClient()
        tok = anon.post("/api/auth/token/", {"username": data["username"], "password": temp_pw}, format="json")
        self.assertEqual(tok.status_code, 200, tok.json())
        self.assertTrue(tok.json()["user"]["must_change_password"])

        partner_client = APIClient()
        partner_client.credentials(HTTP_AUTHORIZATION=f"Bearer {tok.json()['access']}")
        self.assertEqual(partner_client.get("/api/partners/dashboard/").status_code, 403)

        # Change password -> unlocks dashboard
        chg = partner_client.post(
            "/api/partners/change-password/",
            {"current_password": temp_pw, "new_password": "SchoolPartnerStrong99!"},
            format="json",
        )
        self.assertEqual(chg.status_code, 200, chg.json())
        partner_client.credentials(HTTP_AUTHORIZATION=f"Bearer {chg.json()['access']}")
        dash = partner_client.get("/api/partners/dashboard/")
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(dash.json()["school"]["code"], "KVSRT")

        # Cannot access school2 dashboard or reports
        self.assertEqual(partner_client.get(f"/api/partners/dashboard/?school={self.school2.id}").status_code, 403)
        self.assertEqual(partner_client.get(f"/api/partners/reports/download/?school={self.school2.id}&format=csv").status_code, 403)

        # Expired temporary password blocks login
        client.force_authenticate(user=self.boss)
        reset_res = client.post(f"/api/partners/accounts/{data['id']}/reset-credentials/")
        self.assertEqual(reset_res.status_code, 200)
        new_temp = reset_res.json()["temporary_password"]
        SchoolPartnerProfile.objects.filter(pk=data["id"]).update(temp_password_expires_at=timezone.now() - timedelta(minutes=5))
        expired_login = anon.post("/api/auth/token/", {"username": data["username"], "password": new_temp}, format="json")
        self.assertEqual(expired_login.status_code, 403)

        # Disabled account cannot log in
        SchoolPartnerProfile.objects.filter(pk=data["id"]).update(temp_password_expires_at=timezone.now() + timedelta(hours=5))
        client.post(f"/api/partners/accounts/{data['id']}/toggle-active/", {"is_active": False}, format="json")
        disabled_login = anon.post("/api/auth/token/", {"username": data["username"], "password": new_temp}, format="json")
        self.assertEqual(disabled_login.status_code, 401)

    def test_commission_engine_methods_refunds_exchanges_and_settlements(self):
        # Configure DEFAULT_WITH_OVERRIDES rule: 10% default, Tie fixed ₹15/unit
        rule = SchoolCommissionRule.objects.create(
            school=self.school1,
            method=SchoolCommissionRule.Method.DEFAULT_WITH_OVERRIDES,
            default_rate_percent=Decimal("10.00"),
            effective_from=date(2026, 1, 1),
            created_by=self.boss,
        )
        SchoolCommissionRuleItem.objects.create(
            rule=rule,
            product=self.prod_tie,
            override_type=SchoolCommissionRuleItem.OverrideType.FIXED_PER_UNIT,
            fixed_amount_paise=1500,
        )

        # Order 1: 2 shirts (1000 Rs) + 1 tie (100 Rs) = 1100 Rs, DELIVERED + PAID
        # Commission: 10% of 1000 = 100 Rs (10000 paise) + 15 Rs (1500 paise) = 11500 paise
        o1 = self._make_delivered_paid_order(self.school1, self.student1, [(self.var_shirt, 2), (self.var_tie, 1)], order_num="ORD-P-001")
        entries1 = record_order_commission(o1)
        self.assertEqual(len(entries1), 2)
        self.assertEqual(sum(e.commission_paise for e in entries1), 11500)

        # Idempotent: calling again creates 0 new entries
        self.assertEqual(len(record_order_commission(o1)), 0)

        # Rate change must NOT recalculate historical ledger entries
        rule.default_rate_percent = Decimal("20.00")
        rule.save()
        self.assertEqual(
            sum(e.commission_paise for e in SchoolCommissionLedger.objects.filter(order=o1)),
            11500,
        )

        # Partial refund (50%) reverses 5750 paise
        rev = record_refund_reversal(o1, refund_ratio=Decimal("0.5"), reversal_tag="partial50")
        self.assertEqual(sum(e.commission_paise for e in rev), -5750)

        # Price-neutral size exchange creates 0 adjustment; price-changing creates delta
        o1_item = o1.items.get(variant=self.var_shirt)
        self.assertIsNone(record_exchange_adjustment(o1, o1_item, old_amount_paise=50000, new_amount_paise=50000, exchange_tag="same"))
        adj = record_exchange_adjustment(o1, o1_item, old_amount_paise=50000, new_amount_paise=60000, exchange_tag="up100")
        self.assertIsNotNone(adj)
        self.assertEqual(adj.commission_paise, 2000)  # 20% of 100 Rs delta

        # Net pending balance = 11500 - 5750 + 2000 = 7750 paise
        client = APIClient()
        client.force_authenticate(user=self.boss)
        # Overpay rejected
        over = client.post(
            "/api/partners/settlements/",
            {"school": str(self.school1.id), "amount_paise": 9000, "payment_method": "UPI"},
            format="json",
        )
        self.assertEqual(over.status_code, 400)

        # Partial settlement of 5000 paise with idempotency_key
        s1 = client.post(
            "/api/partners/settlements/",
            {"school": str(self.school1.id), "amount_paise": 5000, "payment_method": "BANK_TRANSFER", "transaction_reference": "UTR123", "idempotency_key": "stl-1"},
            format="json",
        )
        self.assertEqual(s1.status_code, 201, s1.json())
        self.assertTrue(s1.json()["is_partial"])

        # Duplicate idempotency_key returns existing 200 without creating a second settlement
        s1_dup = client.post(
            "/api/partners/settlements/",
            {"school": str(self.school1.id), "amount_paise": 5000, "idempotency_key": "stl-1"},
            format="json",
        )
        self.assertEqual(s1_dup.status_code, 200)
        self.assertEqual(SchoolSettlement.objects.filter(school=self.school1).count(), 1)

        # Reverse settlement -> restores pending balance
        rev_stl = client.post(f"/api/partners/settlements/{s1.json()['id']}/reverse/", {"notes": "Bank bounce"}, format="json")
        self.assertEqual(rev_stl.status_code, 201)

        # Dashboard & exports match and have no student PII
        dash = client.get(f"/api/partners/dashboard/?school={self.school1.id}&preset=30d")
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(dash.json()["kpis"]["pending_commission_paise"], 7750)

        for fmt, ctype in (("pdf", "application/pdf"), ("xlsx", "spreadsheetml"), ("csv", "text/csv")):
            exp = client.get(f"/api/partners/reports/download/?school={self.school1.id}&report_type=classes&format={fmt}")
            self.assertEqual(exp.status_code, 200)
            self.assertIn(ctype, exp["Content-Type"])
            self.assertNotIn(b"Aarav Mehta", exp.content)

        # Admin cannot modify commission rules or record settlements
        client.force_authenticate(user=self.admin1)
        self.assertEqual(
            client.post("/api/partners/commission-rules/", {"school": str(self.school1.id), "method": "PERCENTAGE", "default_rate_percent": "15.00", "effective_from": "2026-01-01"}, format="json").status_code,
            403,
        )
        self.assertEqual(
            client.post("/api/partners/settlements/", {"school": str(self.school1.id), "amount_paise": 1000}, format="json").status_code,
            403,
        )
