"""
GET /api/public/products/ with its response cache: city prices, fresh stock,
school visibility, pagination links, invalidation, and one cache entry for the
same filters in any order.
"""
from decimal import Decimal
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from inventory.services import apply_stock_movement, india_stock_city, sales_stock_city
from schools.models import City, Grade, School, SchoolBranch

from .models import Category, Product, ProductCityPrice, ProductVariant

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
URL = "/api/public/products/"


@override_settings(CACHES=LOCMEM)
class PublicProductsCacheTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.city_a = City.objects.create(code="PCA", name="Cache City A", state="Gujarat")
        cls.city_b = City.objects.create(code="PCB", name="Cache City B", state="Gujarat")
        cls.school = School.objects.create(code="PC-S1", name="Cache School", city=cls.city_a)
        cls.other_school = School.objects.create(code="PC-S2", name="Other School", city=cls.city_a)
        SchoolBranch.objects.create(school=cls.school, city=cls.city_b, active=True)
        cls.grade = Grade.objects.filter(name="Class 5").first() or Grade.objects.create(
            name="Class 5", sort_order=8
        )
        cls.category = Category.objects.create(name="Cache Uniform", slug="cache-uniform")
        if settings.INDIA_STOCK:
            india_stock_city()

        cls.products = [cls.make_product(f"Shirt {i:02d}", cls.school, 300 + i) for i in range(30)]
        cls.other = [cls.make_product(f"Other {i}", cls.other_school, 500) for i in range(3)]
        ProductCityPrice.objects.create(
            product=cls.products[0], city=cls.city_b, selling_price=Decimal("999.00"), active=True
        )

    @classmethod
    def make_product(cls, name, school, price):
        product = Product.objects.create(
            name=name,
            category=cls.category,
            school=school,
            gender=Product.Gender.BOY,
            cost_price=Decimal("100.00"),
            selling_price=Decimal(price),
        )
        variant = ProductVariant.objects.create(product=product, sku=f"PC-{name}", size="28")
        apply_stock_movement(
            variant=variant,
            city_id=sales_stock_city(cls.city_b.id),
            quantity_change=20,
            reason="INITIAL_STOCK",
        )
        return product

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def params(self, **extra):
        params = {
            "school": str(self.school.id),
            "city": str(self.city_b.id),
            "grade": str(self.grade.id),
            "gender": "boy",
        }
        params.update(extra)
        return params

    def get(self, url):
        with CaptureQueriesContext(connection) as queries:
            res = self.client.get(url)
        self.assertEqual(res.status_code, 200, res.content[:300])
        return res.json(), len(queries)

    def walk(self, url):
        ids = []
        while url:
            body, _ = self.get(url)
            ids += [row["id"] for row in body["results"]]
            url = body["next"]
        return ids

    def card(self, body, product):
        return next(row for row in body["results"] if row["id"] == str(product.id))

    def find(self, url, product):
        """The product's card, following next links as needed."""
        while url:
            body, _ = self.get(url)
            for row in body["results"]:
                if row["id"] == str(product.id):
                    return row
            url = body["next"]
        return None

    def test_same_filters_in_another_order_reuse_the_cached_page(self):
        params = self.params()
        canonical = f"{URL}?{urlencode(params)}"
        reordered = f"{URL}?{urlencode(list(reversed(list(params.items()))))}"

        cold_body, cold_queries = self.get(canonical)
        warm_body, warm_queries = self.get(canonical)
        reordered_body, reordered_queries = self.get(reordered)

        self.assertLess(warm_queries, cold_queries)
        self.assertEqual(reordered_queries, warm_queries)
        self.assertEqual(reordered_body, warm_body)
        self.assertEqual(warm_body, cold_body)

    def test_city_price_applies_only_in_its_city(self):
        # City B first, so a city-A request would see 999 if the entry leaked.
        in_b = self.find(f"{URL}?{urlencode(self.params())}", self.products[0])
        self.assertEqual(in_b["price"], 999.0)

        without_city = {k: v for k, v in self.params().items() if k != "city"}
        in_a = self.find(f"{URL}?{urlencode(without_city)}", self.products[0])
        self.assertEqual(in_a["price"], 300.0)
        explicit_a = self.find(f"{URL}?{urlencode(self.params(city=str(self.city_a.id)))}", self.products[0])
        self.assertEqual(explicit_a["price"], 300.0)

    def test_stock_is_read_fresh_on_a_cache_hit(self):
        url = f"{URL}?{urlencode(self.params())}"
        target = self.products[1]
        self.assertEqual(self.find(url, target)["variants"][0]["stock_status"], "IN_STOCK")

        variant = target.variants.get()
        apply_stock_movement(
            variant=variant,
            city_id=sales_stock_city(self.city_b.id),
            quantity_change=-20,
            reason="ADJUSTMENT",
        )
        reordered = f"{URL}?{urlencode(list(reversed(list(self.params().items()))))}"
        self.assertEqual(self.find(reordered, target)["variants"][0]["stock_status"], "OUT_OF_STOCK")

    def test_only_this_schools_products_and_closed_schools_are_refused_when_cached(self):
        url = f"{URL}?{urlencode(self.params())}"
        ids = set(self.walk(url))
        self.assertEqual(ids, {str(p.id) for p in self.products})
        self.assertFalse(ids & {str(p.id) for p in self.other})

        self.school.active = False
        self.school.save()
        self.assertEqual(self.client.get(url).status_code, 400)

        self.school.active = True
        self.school.is_public_store = False
        self.school.save()
        self.assertEqual(self.client.get(url).status_code, 400)

    def test_wrong_city_is_refused_even_when_the_page_is_cached(self):
        self.walk(f"{URL}?{urlencode(self.params())}")
        elsewhere = City.objects.create(code="PCX", name="Nowhere", state="Gujarat")
        res = self.client.get(f"{URL}?{urlencode(self.params(city=str(elsewhere.id)))}")
        self.assertEqual(res.status_code, 400)

    def test_next_links_walk_every_product_once_from_any_parameter_order(self):
        canonical = f"{URL}?{urlencode(self.params())}"
        reordered = f"{URL}?{urlencode(list(reversed(list(self.params().items()))))}"
        first = self.walk(canonical)
        self.assertEqual(len(first), 30)
        self.assertEqual(len(set(first)), 30)
        # Served from the canonical request's cached pages, links included.
        self.assertEqual(self.walk(reordered), first)

        body, _ = self.get(canonical)
        self.assertIsNone(body["previous"])
        self.assertIn("cursor=", body["next"])
        page2, _ = self.get(body["next"])
        self.assertIn("cursor=", page2["previous"])

    def test_catalogue_changes_reach_a_cached_page(self):
        url = f"{URL}?{urlencode(self.params())}"
        self.walk(url)

        product = self.products[2]
        product.selling_price = Decimal("777.00")
        product.save()
        self.assertEqual(self.find(url, product)["price"], 777.0)

        city_price = ProductCityPrice.objects.get(product=self.products[0], city=self.city_b)
        city_price.selling_price = Decimal("888.00")
        city_price.save()
        self.assertEqual(self.find(url, self.products[0])["price"], 888.0)

        ProductVariant.objects.create(product=product, sku="PC-new-size", size="30")
        self.assertEqual({v["size"] for v in self.find(url, product)["variants"]}, {"28", "30"})

        product.active = False
        product.save()
        self.assertIsNone(self.find(url, product))
