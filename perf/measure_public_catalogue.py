"""
Measure GET /api/public/products/ : SQL query count and latency for a cold
request, a repeated warm request, and the same filters in a different order.

Runs in-process through Django's test client against the configured database
and cache, so the numbers include view, ORM, cache and database round trips but
no network hop or web server. Use a disposable database only: --setup writes a
fixture and the run clears the cache.

    cd backend
    python ../perf/measure_public_catalogue.py --setup        # once per database
    python ../perf/measure_public_catalogue.py --label before --out ../perf/results/catalogue-before.json
"""
import argparse
import itertools
import json
import os
import platform
import statistics
import sys
import time
from decimal import Decimal
from urllib.parse import urlencode

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.core.cache import cache  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import Client  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

from catalog.models import Category, Product, ProductCityPrice, ProductVariant  # noqa: E402
from catalog.public import PublicCatalogThrottle  # noqa: E402
from common.cache_utils import invalidate_catalog_cache  # noqa: E402
from inventory.models import StockBalance  # noqa: E402
from inventory.services import india_stock_city, sales_stock_city  # noqa: E402
from schools.models import City, Grade, School, SchoolBranch  # noqa: E402

# Keep the throttle's real cache work but never refuse a measured request.
PublicCatalogThrottle.THROTTLE_RATES = {
    **PublicCatalogThrottle.THROTTLE_RATES,
    "public_catalog": "100000000/min",
}

URL = "/api/public/products/"
SIZES = ["22", "24", "26", "28", "30", "32"]


def setup_fixture():
    call_command("seed_data", verbosity=0)
    category = Category.objects.order_by("display_order", "name").first()
    city_a, _ = City.objects.get_or_create(code="PFA", defaults={"name": "Perf City A", "state": "Gujarat"})
    city_b, _ = City.objects.get_or_create(code="PFB", defaults={"name": "Perf City B", "state": "Gujarat"})
    s1, _ = School.objects.get_or_create(code="PERF-S1", defaults={"name": "Perf School One", "city": city_a})
    s2, _ = School.objects.get_or_create(code="PERF-S2", defaults={"name": "Perf School Two", "city": city_a})
    School.objects.get_or_create(code="PERF-S3", defaults={"name": "Perf Closed", "city": city_a, "active": False})
    SchoolBranch.objects.get_or_create(school=s1, city=city_b, defaults={"active": True})
    Product.objects.filter(name__startswith="PERF ").delete()

    plan = (
        [(s1, Product.Gender.BOY)] * 45
        + [(s1, Product.Gender.UNISEX)] * 30
        + [(s1, Product.Gender.GIRL)] * 15
        + [(None, Product.Gender.UNISEX)] * 30
        + [(s2, Product.Gender.BOY)] * 60
    )
    products = Product.objects.bulk_create(
        [
            Product(
                name=f"PERF {i:03d}",
                category=category,
                school=school,
                gender=gender,
                cost_price=Decimal("100.00"),
                selling_price=Decimal(200 + i),
                description="Perf fixture product " * 10,
                images=[],
            )
            for i, (school, gender) in enumerate(plan)
        ]
    )
    variants = ProductVariant.objects.bulk_create(
        [
            ProductVariant(product=p, size=size, sku=f"PERF-{p.name[5:]}-{size}", school=p.school)
            for p in products
            for size in SIZES
        ]
    )
    # City B price override on the first 40 school-one products.
    ProductCityPrice.objects.bulk_create(
        [
            ProductCityPrice(product=p, city=city_b, selling_price=p.selling_price + 50, active=True)
            for p in products[:40]
        ]
    )
    india_stock_city()
    stock_city = sales_stock_city(city_b.id)
    StockBalance.objects.bulk_create(
        [
            StockBalance(city_id=stock_city, variant=v, stock_quantity=(i % 7) * 4, low_stock_threshold=5)
            for i, v in enumerate(variants)
        ]
    )
    invalidate_catalog_cache()
    print(
        f"fixture: {len(products)} perf products, {len(variants)} variants, "
        f"{ProductCityPrice.objects.filter(city=city_b).count()} city prices, "
        f"stock rows in {'India' if settings.INDIA_STOCK else 'city'} scope"
    )


def pct(values, p):
    ordered = sorted(values)
    k = (len(ordered) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def timed_get(client, url):
    with CaptureQueriesContext(connection) as ctx:
        t0 = time.perf_counter()
        res = client.get(url, secure=True)
        ms = (time.perf_counter() - t0) * 1000
    assert res.status_code == 200, (res.status_code, res.content[:300])
    return ms, len(ctx.captured_queries), res, [q["sql"] for q in ctx.captured_queries]


def summary(rows):
    lat = [r[0] for r in rows]
    queries = sorted({r[1] for r in rows})
    return {
        "n": len(rows),
        "queries": queries[0] if len(queries) == 1 else queries,
        "p50_ms": round(statistics.median(lat), 2),
        "p95_ms": round(pct(lat, 95), 2),
        "min_ms": round(min(lat), 2),
        "max_ms": round(max(lat), 2),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", action="store_true")
    parser.add_argument("--label", default="run")
    parser.add_argument("--iterations", type=int, default=40)
    parser.add_argument("--out")
    args = parser.parse_args()

    if args.setup:
        setup_fixture()
        return

    s1 = School.objects.get(code="PERF-S1")
    city_b = City.objects.get(code="PFB")
    grade = Grade.objects.get(name="Class 5")
    params = [("school", str(s1.id)), ("city", str(city_b.id)), ("grade", str(grade.id)), ("gender", "boy")]
    canonical = f"{URL}?{urlencode(params)}"
    reorderings = [f"{URL}?{urlencode(list(p))}" for p in itertools.permutations(params)][1:]
    client = Client()
    n = args.iterations

    # Warm the interpreter and connection once (not measured).
    cache.clear()
    timed_get(client, canonical)

    cold = []
    for _ in range(n):
        cache.clear()
        cold.append(timed_get(client, canonical))

    cache.clear()
    timed_get(client, canonical)
    warm = [timed_get(client, canonical) for _ in range(n)]

    reordered = []
    for i in range(n):
        cache.clear()
        timed_get(client, canonical)
        reordered.append(timed_get(client, reorderings[i % len(reorderings)]))

    first = warm[0][2].json()
    page2_url = first["next"]
    matching, pages, next_url = 0, 0, canonical
    while next_url:
        body = client.get(next_url, secure=True).json()
        matching, pages, next_url = matching + len(body["results"]), pages + 1, body["next"]
    cache.clear()
    timed_get(client, page2_url)
    page2_warm = [timed_get(client, page2_url) for _ in range(n)]

    result = {
        "label": args.label,
        "environment": {
            "python": platform.python_version(),
            "django": django.get_version(),
            "database": f"{connection.vendor} {connection.cursor().connection.info.server_version}",
            "db_host": f"{settings.DATABASES['default']['HOST']}:{settings.DATABASES['default']['PORT']}",
            "cache_backend": settings.CACHES["default"]["BACKEND"],
            "cache_location": settings.CACHES["default"].get("LOCATION"),
            "stock_scope": "india" if settings.INDIA_STOCK else "city",
            "machine": platform.platform(),
        },
        "fixture": {
            "products_total": Product.objects.count(),
            "variants_total": ProductVariant.objects.count(),
            "matching_products_for_request": matching,
            "pages": pages,
            "page_size": len(first["results"]),
        },
        "request": canonical,
        "cold": summary(cold),
        "warm": summary(warm),
        "reordered_after_canonical_warm": summary(reordered),
        "page2_warm": summary(page2_warm),
        "warm_sql": warm[0][3],
    }
    text = json.dumps(result, indent=2)
    print(text)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)


if __name__ == "__main__":
    main()
