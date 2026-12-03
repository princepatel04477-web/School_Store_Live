import uuid
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import User
from accounts.serializers import build_tokens_for_user
from catalog.models import Category, Product, ProductCityPrice, ProductVariant
from common.testing import seed_sellable_stock
from inventory.models import StockBalance, StockMovement
from inventory.services import sales_stock_city
from orders.models import Order, OrderItem
from schools.models import City, School, Student


class CheckoutGuaranteesTests(TestCase):
    """Concrete proof tests for price change, idempotency, and sold-out refusal."""

    @classmethod
    def setUpTestData(cls):
        uid = uuid.uuid4().hex[:6]
        cls.city = City.objects.create(name=f"Guarantee City {uid}", code=f"GC{uid[:3]}")
        cls.school = School.objects.create(name=f"Guarantee School {uid}", code=f"GS-{uid}", city=cls.city)
        cls.parent = User.objects.create_user(
            username=f"parent_g_{uid}",
            password="Pass123456!",
            role=User.Role.PARENT,
            city=cls.city,
            school=cls.school,
        )
        cls.other_parent = User.objects.create_user(
            username=f"other_g_{uid}",
            password="Pass123456!",
            role=User.Role.PARENT,
            city=cls.city,
            school=cls.school,
        )
        cls.student = Student.objects.create(
            name="Guarantee Student",
            gr_number=f"GS-{uid}",
            class_name="5",
            section="A",
            gender=Student.Gender.MALE,
            school=cls.school,
            parent=cls.parent,
        )
        # The other parent's own child, so a reused key reaches the idempotency check
        # instead of being refused earlier for ordering for someone else's child.
        cls.other_student = Student.objects.create(
            name="Other Student",
            gr_number=f"GO-{uid}",
            class_name="5",
            section="A",
            gender=Student.Gender.MALE,
            school=cls.school,
            parent=cls.other_parent,
        )
        cls.category = Category.objects.create(name=f"Uniform {uid}", slug=f"uniform-g-{uid}")
        cls.product = Product.objects.create(
            name="Guarantee Shirt",
            category=cls.category,
            school=cls.school,
            gender=Product.Gender.UNISEX,
            needs_review=False,
            cost_price=Decimal("200.00"),
            selling_price=Decimal("400.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product, sku=f"G-SHIRT-{uid}", size="M", school=cls.school
        )
        cls.city_price = ProductCityPrice.objects.create(
            city=cls.city, product=cls.product, selling_price=Decimal("450.00")
        )
        seed_sellable_stock(cls.variant, cls.city, 5)

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {build_tokens_for_user(self.parent)['access']}"
        )
        self.other_client = APIClient()
        self.other_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {build_tokens_for_user(self.other_parent)['access']}"
        )

    def _assert_other_parent_refused(self, res, first_order):
        """Reusing someone else's key is refused and reveals nothing about their order."""
        self.assertEqual(res.status_code, 403, res.content)
        self.assertIn("belongs to another account", str(res.json()).lower())
        text = res.content.decode()
        self.assertNotIn(first_order["id"], text)
        self.assertNotIn(first_order["order_number"], text)
        self.assertNotIn(self.student.name, text)

    def _balance(self):
        return StockBalance.objects.get(
            city_id=sales_stock_city(self.city.id), variant=self.variant
        ).stock_quantity

    def test_1_changed_price_returns_409_with_new_quote_and_writes_nothing(self):
        quote_res = self.client.post(
            "/api/orders/quote/",
            {
                "student": str(self.student.id),
                "items": [{"variant": str(self.variant.id), "quantity": 1}],
            },
            format="json",
        )
        self.assertEqual(quote_res.status_code, 200, quote_res.content)
        old_total_paise = quote_res.json()["total_paise"]
        self.assertEqual(old_total_paise, 45000)

        self.city_price.selling_price = Decimal("520.00")
        self.city_price.save(update_fields=["selling_price"])

        orders_before = Order.objects.count()
        items_before = OrderItem.objects.count()
        movements_before = StockMovement.objects.count()
        balance_before = self._balance()

        res = self.client.post(
            "/api/orders/",
            {
                "idempotency_key": str(uuid.uuid4()),
                "student": str(self.student.id),
                "fulfillment_type": Order.FulfillmentType.HOME_DELIVERY,
                "payment_method": Order.PaymentMethod.CASH_ON_DELIVERY,
                "expected_total_paise": old_total_paise,
                "items": [{"variant": str(self.variant.id), "quantity": 1}],
            },
            format="json",
        )

        self.assertEqual(res.status_code, 409, res.content)
        body = res.json()
        self.assertEqual(body["code"], "price_changed")
        self.assertEqual(body["quote"]["total_paise"], 52000)
        self.assertEqual(Order.objects.count(), orders_before)
        self.assertEqual(OrderItem.objects.count(), items_before)
        self.assertEqual(StockMovement.objects.count(), movements_before)
        self.assertEqual(self._balance(), balance_before)

    def test_2a_repeated_checkout_with_body_idempotency_key_creates_one_order_and_one_debit(self):
        key = str(uuid.uuid4())
        payload = {
            "idempotency_key": key,
            "student": str(self.student.id),
            "fulfillment_type": Order.FulfillmentType.HOME_DELIVERY,
            "payment_method": Order.PaymentMethod.CASH_ON_DELIVERY,
            "items": [{"variant": str(self.variant.id), "quantity": 1}],
        }
        balance_before = self._balance()

        res1 = self.client.post("/api/orders/", payload, format="json")
        self.assertEqual(res1.status_code, 201, res1.content)
        order_id = res1.json()["id"]

        res2 = self.client.post("/api/orders/", payload, format="json")
        self.assertIn(res2.status_code, (200, 201), res2.content)
        self.assertEqual(res2.json()["id"], order_id)

        self.assertEqual(Order.objects.filter(idempotency_key=key).count(), 1)
        self.assertEqual(
            StockMovement.objects.filter(
                reference_order_id=order_id,
                variant=self.variant,
                reason=StockMovement.Reason.ORDER_PLACED,
            ).count(),
            1,
        )
        self.assertEqual(self._balance(), balance_before - 1)

        # Same key from another parent, for that parent's own child -> 403, nothing leaked, nothing written
        other_payload = {**payload, "student": str(self.other_student.id)}
        res_other = self.other_client.post("/api/orders/", other_payload, format="json")
        self._assert_other_parent_refused(res_other, res1.json())
        self.assertEqual(Order.objects.filter(idempotency_key=key).count(), 1)
        self.assertEqual(self._balance(), balance_before - 1)

    def test_2b_repeated_checkout_with_header_idempotency_key_creates_one_order_and_one_debit(self):
        key = str(uuid.uuid4())
        payload = {
            "student": str(self.student.id),
            "fulfillment_type": Order.FulfillmentType.HOME_DELIVERY,
            "payment_method": Order.PaymentMethod.CASH_ON_DELIVERY,
            "items": [{"variant": str(self.variant.id), "quantity": 1}],
        }
        balance_before = self._balance()

        res1 = self.client.post(
            "/api/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=key
        )
        self.assertEqual(res1.status_code, 201, res1.content)
        order_id = res1.json()["id"]

        res2 = self.client.post(
            "/api/orders/", payload, format="json", HTTP_IDEMPOTENCY_KEY=key
        )
        self.assertIn(res2.status_code, (200, 201), res2.content)
        self.assertEqual(res2.json()["id"], order_id)

        self.assertEqual(Order.objects.filter(idempotency_key=key).count(), 1)
        self.assertEqual(
            StockMovement.objects.filter(
                reference_order_id=order_id,
                variant=self.variant,
                reason=StockMovement.Reason.ORDER_PLACED,
            ).count(),
            1,
        )
        self.assertEqual(self._balance(), balance_before - 1)

        other_payload = {**payload, "student": str(self.other_student.id)}
        res_other = self.other_client.post(
            "/api/orders/", other_payload, format="json", HTTP_IDEMPOTENCY_KEY=key
        )
        self._assert_other_parent_refused(res_other, res1.json())
        self.assertEqual(Order.objects.filter(idempotency_key=key).count(), 1)
        self.assertEqual(self._balance(), balance_before - 1)

    def test_3_insufficient_stock_returns_400_and_writes_nothing(self):
        orders_before = Order.objects.count()
        movements_before = StockMovement.objects.count()
        balance_before = self._balance()

        res = self.client.post(
            "/api/orders/",
            {
                "idempotency_key": str(uuid.uuid4()),
                "student": str(self.student.id),
                "fulfillment_type": Order.FulfillmentType.HOME_DELIVERY,
                "payment_method": Order.PaymentMethod.CASH_ON_DELIVERY,
                "items": [{"variant": str(self.variant.id), "quantity": balance_before + 1}],
            },
            format="json",
        )

        self.assertEqual(res.status_code, 400, res.content)
        body = res.json()
        self.assertIn("items", body)
        self.assertIn("Insufficient stock for SKU", str(body["items"]))
        self.assertEqual(Order.objects.count(), orders_before)
        self.assertEqual(StockMovement.objects.count(), movements_before)
        self.assertEqual(self._balance(), balance_before)
