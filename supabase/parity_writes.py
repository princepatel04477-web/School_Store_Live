"""Compare Supabase's catalogue writes (supabase/store_writes.sql) with Django's catalog views.

Run inside a Django environment whose database has store_pay with store_admin.sql and store_writes.sql:
    python manage.py shell -c "exec(open('/tmp/parity_writes.py').read())"

Each scenario builds its own data in a transaction that is rolled back, sends the same write to Django and to
Supabase as the same signed-in user, and compares the HTTP status, the answer, the rows afterwards and whether
the catalogue cache was cleared (Django directly, Supabase through an outbox job). "Django" cases must hand over.
"""

import json
import re
import time
import uuid
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from catalog import models as catalog_models
from catalog import views as catalog_views
from catalog.models import Category, Product, ProductCityPrice, ProductVariant
from schools.models import City, School

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class Rollback(Exception):
    pass


def fixture():
    tag = uuid.uuid4().hex[:6].upper()
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    other_city = City.objects.create(name=f"Parity Other {tag}", code=f"PO{tag}", state="Gujarat", active=True)
    school = School.objects.create(name=f"Parity School {tag}", code=f"PS{tag}", city=city)
    far = School.objects.create(name=f"Parity Far {tag}", code=f"PF{tag}", city=other_city)

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{tag.lower()}", role=role, phone="9800000000",
                                   first_name=name.title(), last_name="Tester", **kw)

    users = {"boss": user("boss", "BOSS"), "admin": user("admin", "ADMIN", city=city),
             "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school), "parent": user("parent", "PARENT"),
             "teacher": user("teacher", "TEACHER", school=school)}
    cat = Category.objects.create(name=f"Parity {tag}", slug=f"parity-{tag.lower()}")

    def product(n, sch, **kw):
        return Product.objects.create(category=cat, school=sch, name=f"Parity P{n} {tag}", cost_price=Decimal("100.00"),
                                      selling_price=Decimal("250.00"), gender="unisex", **kw)

    prods = [product(0, school), product(1, far), product(2, None), product(3, None, class_from=4, class_to=6),
             product(4, school, class_from=8, class_to=6), product(5, school, active=False)]
    Product.objects.filter(pk=prods[2].pk).update(city=city)           # a shared item with a city left on it
    Product.objects.filter(pk=prods[5].pk).update(paused_by_school=True)
    variants = [ProductVariant.objects.create(product=p, size="30", sku=f"PARV{i}-{tag}") for i, p in enumerate(prods)]
    ProductVariant.objects.filter(pk=variants[0].pk).update(active=False, paused_by_school=True)
    ProductVariant.objects.filter(pk=variants[1].pk).update(city=city)  # stale scope: a far school's size in our city
    prices = [ProductCityPrice.objects.create(product=prods[0], city=city, selling_price=Decimal("199.00")),
              ProductCityPrice.objects.create(product=prods[1], city=other_city, selling_price=Decimal("299.00"),
                                              cost_price=Decimal("150.00"))]
    for o in prods + variants + prices:
        o.refresh_from_db()
    names = {str(u.id): f"<user:{k}>" for k, u in users.items()}
    names.update({str(p.id): f"<product:{i}>" for i, p in enumerate(prods)})
    names.update({str(v.id): f"<variant:{i}>" for i, v in enumerate(variants)})
    names.update({str(c.id): f"<price:{i}>" for i, c in enumerate(prices)})
    for key, obj in (("school", school), ("far", far), ("city", city), ("other_city", other_city), ("cat", cat)):
        names[str(obj.id)] = f"<{key}>"
    names[tag] = "<tag>"
    names[tag.lower()] = "<tag>"
    return {"users": users, "prods": prods, "variants": variants, "prices": prices, "city": city,
            "other_city": other_city, "names": names}


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    for k, n in names.items():
        text = text.replace(k, n)
    text = UUID_RE.sub("<id>", text)
    text = re.sub(r'"(created_at|updated_at)": "[^"]+"', lambda m: '"%s": "<time>"' % m.group(1), text)
    return json.loads(text)


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


def state(fx):
    ids = [p.id for p in fx["prods"]]
    raw = {
        "products": [[str(p.id), p.active, p.paused_by_school, str(p.city_id)] for p in Product.objects.filter(id__in=ids)],
        "variants": [[str(v.id), v.active, v.paused_by_school, str(v.school_id), str(v.city_id)]
                     for v in ProductVariant.objects.filter(product_id__in=ids)],
        "prices": [[str(c.product_id), str(c.city_id), str(c.selling_price), str(c.cost_price), c.active]
                   for c in ProductCityPrice.objects.filter(product_id__in=ids)],
    }
    return {k: sorted(norm(v, fx["names"])) for k, v in raw.items()}


VIEW = {"variant": (catalog_views.ProductVariantViewSet, "/api/variants/"),
        "product": (catalog_views.ProductViewSet, "/api/products/"),
        "price": (catalog_views.ProductCityPriceViewSet, "/api/city-prices/")}


def run(kind, method, who, target, body, engine):
    out = {}
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][who]
            pk = None
            if target is not None:
                pk = MISSING if target == "missing" else str(fx[{"variant": "variants", "product": "prods",
                                                                  "price": "prices"}[kind]][target].id)

            def fill(v):
                if isinstance(v, str) and v.startswith("@p"):
                    return str(fx["prods"][int(v[2:])].id)
                if isinstance(v, str) and v.startswith("@"):
                    return str(fx[v[1:]].id)
                return v

            data = {k: fill(v) for k, v in body.items()} if isinstance(body, dict) else body
            cleared = []
            if engine == "django":
                view_cls, path = VIEW[kind]
                with mock.patch.object(catalog_models, "invalidate_catalog_cache", lambda: cleared.append(1)), \
                     mock.patch.object(catalog_views, "invalidate_catalog_cache", lambda: cleared.append(1)):
                    req = getattr(APIRequestFactory(), method)(f"{path}{pk}/" if pk else path, data, format="json")
                    force_authenticate(req, user=user)
                    action = {"patch": "partial_update", "delete": "destroy", "post": "create"}[method]
                    view = view_cls.as_view({method: action})
                    res = view(req, pk=pk) if pk else view(req)
                    res.render()
                    answer = [res.status_code, json.loads(res.content) if res.content else None]
            else:
                fn = {("variant", "patch"): "variant_patch", ("variant", "delete"): "variant_delete",
                      ("product", "patch"): "product_patch", ("price", "post"): "city_price_upsert",
                      ("price", "delete"): "city_price_delete"}[(kind, method)]
                with connection.cursor() as cur:
                    cur.execute("select coalesce(max(id), 0) from store_pay.outbox")
                    last = cur.fetchone()[0]
                    cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
                    if method == "post":
                        cur.execute(f"select store_pay.{fn}(%s::jsonb)", [json.dumps(data)])
                    elif method == "patch":
                        cur.execute(f"select store_pay.{fn}(%s, %s::jsonb)", [pk, json.dumps(data)])
                    else:
                        cur.execute(f"select store_pay.{fn}(%s)", [pk])
                    r = cur.fetchone()[0]
                    r = r if isinstance(r, dict) else json.loads(r)
                    answer = [r["status"], r["body"]]
                    cur.execute("select count(*) from store_pay.outbox where id > %s and kind = 'invalidate_catalog_cache'", [last])
                    if cur.fetchone()[0]:
                        cleared.append(1)
            out = {"answer": norm(answer, fx["names"]), "cleared": bool(cleared), "state": state(fx)}
            raise Rollback
    except Rollback:
        pass
    return out


MISSING = "11111111-2222-4333-8444-555555555555"
ON, OFF = {"active": True}, {"active": False}
CASES = {
    "variant: boss switches on a paused size": ("variant", "patch", "boss", 0, ON),
    "variant: boss switches off": ("variant", "patch", "boss", 2, OFF),
    "variant: admin, own city": ("variant", "patch", "admin", 0, ON),
    "variant: admin, far school's size in the city": ("variant", "patch", "admin", 1, OFF),
    "variant: school admin": ("variant", "patch", "school_admin", 0, ON),
    "variant: parent": ("variant", "patch", "parent", 0, ON),
    "variant: boss removes": ("variant", "delete", "boss", 3, None),
    "variant: admin removes": ("variant", "delete", "admin", 0, None),
    "variant: teacher removes": ("variant", "delete", "teacher", 0, None),
    "product: boss switches on a paused one": ("product", "patch", "boss", 5, ON),
    "product: boss, shared item keeps no city": ("product", "patch", "boss", 2, OFF),
    "product: admin, own school": ("product", "patch", "admin", 0, OFF),
    "product: admin, shared item": ("product", "patch", "admin", 2, ON),
    "product: boss, class range without a school": ("product", "patch", "boss", 3, ON),
    "product: boss, class range upside down": ("product", "patch", "boss", 4, ON),
    "product: teacher": ("product", "patch", "teacher", 0, ON),
    "price: boss sets a new one": ("price", "post", "boss", None, {"product": "@p2", "city": "@city", "selling_price": "120.50"}),
    "price: boss updates, cost cleared": ("price", "post", "boss", None, {"product": "@p0", "city": "@city",
                                                                          "selling_price": 175, "cost_price": None}),
    "price: boss updates, switched off": ("price", "post", "boss", None, {"product": "@p0", "city": "@city",
                                                                          "selling_price": "175.00", "cost_price": "80", "active": False}),
    "price: admin, own city": ("price", "post", "admin", None, {"product": "@p0", "city": "@city", "selling_price": "150"}),
    "price: admin, other city": ("price", "post", "admin", None, {"product": "@p1", "city": "@other_city", "selling_price": "150"}),
    "price: teacher": ("price", "post", "teacher", None, {"product": "@p0", "city": "@city", "selling_price": "150"}),
    "price: boss deletes": ("price", "delete", "boss", 1, None),
    "price: admin deletes own": ("price", "delete", "admin", 0, None),
}
TO_DJANGO = {
    "variant: size edit": ("variant", "patch", "boss", 0, {"size": "32"}),
    "variant: active as text": ("variant", "patch", "boss", 0, {"active": "true"}),
    "variant: unknown": ("variant", "patch", "boss", "missing", ON),
    "product: name edit": ("product", "patch", "boss", 0, {"name": "New"}),
    "product: admin, far school": ("product", "patch", "admin", 1, ON),
    "price: bad price": ("price", "post", "boss", None, {"product": "@p0", "city": "@city", "selling_price": "1.234"}),
    "price: missing selling_price": ("price", "post", "boss", None, {"product": "@p0", "city": "@city"}),
    "price: unknown product": ("price", "post", "boss", None, {"product": MISSING, "city": "@city", "selling_price": "1"}),
    "price: extra field": ("price", "post", "boss", None, {"product": "@p0", "city": "@city", "selling_price": "1", "x": 1}),
    "price: admin, other city price": ("price", "delete", "admin", 1, None),
}

same = different = 0
for name, (kind, method, who, target, body) in CASES.items():
    d = run(kind, method, who, target, body, "django")
    s = run(kind, method, who, target, body, "supabase")
    if d == s:
        same += 1
    else:
        different += 1
        print(f"DIFF {name}\n   django:   {json.dumps(d, sort_keys=True)[:1500]}\n   supabase: {json.dumps(s, sort_keys=True)[:1500]}")
handed = 0
for name, (kind, method, who, target, body) in TO_DJANGO.items():
    s = run(kind, method, who, target, body, "supabase")
    base = run("variant", "patch", "parent", 0, ON, "supabase")  # a refused write: the untouched state
    if s["answer"][0] == 0 and not s["cleared"] and s["state"] == base["state"]:
        handed += 1
    else:
        print(f"NOT HANDED OVER {name}: {json.dumps(s)[:500]}")
print(f"WRITES PARITY: {same} same, {different} different, out of {len(CASES)}; "
      f"{handed} of {len(TO_DJANGO)} handed to Django")
