"""Checkout "Skip": a parent types the child's name instead of picking from the school list."""
import uuid
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from accounts.serializers import build_tokens_for_user
from catalog.models import Category, Product, ProductVariant
from inventory.services import apply_stock_movement
from orders.models import Order
from schools.models import City, School, Student


def client_for(user):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {build_tokens_for_user(user)['access']}")
    return c


class QuickAddChildTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        uid = uuid.uuid4().hex[:6]
        cls.city = City.objects.create(name=f"Surat {uid}", code=f"Q{uid[:3]}")
        cls.school = School.objects.create(name="KV Surat", code=f"KV-{uid}", city=cls.city)
        cls.parent = User.objects.create_user(username=f"p_{uid}", password="Pass123456!", role="PARENT")
        cls.other_parent = User.objects.create_user(username=f"p2_{uid}", password="Pass123456!", role="PARENT")
        cls.school_admin = User.objects.create_user(
            username=f"sa_{uid}", password="Pass123456!", role="SCHOOL_ADMIN", school=cls.school, city=cls.city
        )
        cls.category = Category.objects.create(name=f"Uniform {uid}", slug=f"uniform-{uid}")
        cls.product = Product.objects.create(
            name="School Shirt", category=cls.category, school=cls.school, gender="unisex",
            needs_review=False, cost_price=Decimal("200.00"), selling_price=Decimal("400.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product, sku=f"SHIRT-{uid}", size="M", school=cls.school
        )
        apply_stock_movement(variant=cls.variant, city_id=cls.city.id, quantity_change=20, reason="INITIAL_STOCK")

    def setUp(self):
        cache.clear()

    def payload(self, **extra):
        return {"school": str(self.school.id), "name": "  Aarav   Patel ", "class_name": "5", "gender": "boy", **extra}

    def test_parent_skips_picking_and_child_is_saved_pending_from_the_shop_choice(self):
        res = client_for(self.parent).post("/api/students/quick-add/", self.payload(), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["name"], "Aarav Patel")
        self.assertEqual(res.data["approval_status"], "PENDING")
        self.assertEqual(res.data["source"], "PARENT_MANUAL")
        st = Student.objects.get(id=res.data["id"])
        self.assertEqual(st.parent_id, self.parent.id)
        self.assertEqual(st.school_id, self.school.id)
        self.assertEqual(st.city_id, self.city.id)
        self.assertEqual(st.gender, Student.Gender.MALE)
        self.assertEqual(st.class_name, "Class 5")
        self.assertTrue(st.gr_number.startswith("NO-GR-"))

    def test_shop_class_id_that_is_not_a_grade_falls_back_to_the_class_name(self):
        res = client_for(self.parent).post(
            "/api/students/quick-add/", self.payload(grade="cls-4", class_name="Class 1"), format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        st = Student.objects.get(id=res.data["id"])
        self.assertEqual(st.class_name, "Class 1")
        if st.grade_id:  # the Student record links the matching Grade from the class name
            self.assertEqual(st.grade.name, "Class 1")

    def test_same_name_again_reuses_the_child(self):
        c = client_for(self.parent)
        first = c.post("/api/students/quick-add/", self.payload(), format="json")
        again = c.post("/api/students/quick-add/", self.payload(name="aarav patel"), format="json")
        self.assertEqual(again.status_code, 201, again.data)
        self.assertEqual(first.data["id"], again.data["id"])
        self.assertEqual(Student.objects.filter(parent=self.parent).count(), 1)

    def test_girl_and_missing_name_or_class(self):
        c = client_for(self.parent)
        girl = c.post("/api/students/quick-add/", self.payload(name="Diya", gender="girl"), format="json")
        self.assertEqual(Student.objects.get(id=girl.data["id"]).gender, Student.Gender.FEMALE)
        self.assertEqual(c.post("/api/students/quick-add/", self.payload(name=" "), format="json").status_code, 400)
        self.assertEqual(c.post("/api/students/quick-add/", self.payload(class_name=""), format="json").status_code, 400)

    def test_only_parents_and_the_child_stays_private(self):
        staff = client_for(self.school_admin).post("/api/students/quick-add/", self.payload(), format="json")
        self.assertEqual(staff.status_code, 403)
        mine = client_for(self.parent).post("/api/students/quick-add/", self.payload(), format="json")
        self.assertEqual(client_for(self.other_parent).get(f"/api/students/{mine.data['id']}/").status_code, 404)

    @override_settings(INDIA_STOCK=True, DEBUG=False, RAZORPAY_KEY_ID="")
    def test_order_can_be_placed_for_a_skipped_child(self):
        from inventory.services import india_stock_city

        apply_stock_movement(
            variant=self.variant, city_id=india_stock_city().id, quantity_change=5, reason="INITIAL_STOCK"
        )
        c = client_for(self.parent)
        child = c.post("/api/students/quick-add/", self.payload(), format="json").data
        items = {"student": child["id"], "items": [{"variant": str(self.variant.id), "quantity": 1}]}
        quote = c.post("/api/orders/quote/", items, format="json")
        self.assertEqual(quote.status_code, 200, quote.data)
        order = c.post(
            "/api/orders/",
            {**items, "fulfillment_type": "HOME_DELIVERY", "payment_method": "COD",
             "expected_total_paise": quote.data["total_paise"], "idempotency_key": str(uuid.uuid4())},
            format="json",
        )
        self.assertEqual(order.status_code, 201, order.data)
        saved = Order.objects.get(id=order.data["id"])
        self.assertEqual(str(saved.student_id), child["id"])
        self.assertEqual(saved.parent_id, self.parent.id)
