"""Compare Supabase's admin catalogue reads (supabase/store_admin.sql) with Django's catalog views.

Run inside a Django environment whose database has the store_pay schema with store_admin.sql applied:
    python manage.py shell -c "exec(open('/tmp/parity_admin.py').read())"

Lists are walked page by page (next links, then previous links back); single items are opened directly.
The Boss sees the database's whole catalogue, so those cases compare real data too. All rolled back.
"""

import json
import re
import time
import uuid
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from django.db import connection, transaction
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from catalog.models import Category, Product, ProductCityPrice, ProductVariant
from catalog.views import CategoryViewSet, ProductCityPriceViewSet, ProductVariantViewSet, ProductViewSet
from schools.models import City, Grade, School

with connection.cursor() as _c:
    _c.execute("select to_regclass('store_api.photo_meta') is not null")
    HAS_PHOTO_META = _c.fetchone()[0]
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
             "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school),
             "teacher": user("teacher", "TEACHER", school=school), "parent": user("parent", "PARENT"),
             "school_parent": user("sparent", "PARENT", school=school), "retailer": user("retail", "RETAILER")}
    cat = Category.objects.create(name=f"Parity {tag}", slug=f"parity-{tag.lower()}", display_order=99)
    c5, c7 = Grade.objects.get(name="Class 5"), Grade.objects.get(name="Class 7")
    prods = []
    for n, (sch, cty, gender, active, cfrom, cto, grades, name) in enumerate((
            (school, city, "boy", True, None, None, [c5], "Shirt Boys"), (school, city, "girl", True, 4, 8, [], "Skirt"),
            (None, None, "unisex", True, None, None, [c5, c7], "Belt 100% leather"), (far, other_city, "boy", False, None, None, [], "Tie"),
            (None, city, "unisex", True, None, None, [], "Socks_white"))):
        p = Product.objects.create(id=uuid.UUID(f"0000a11c-0000-4000-8000-{n:012d}"), category=cat, school=sch, city=cty,
                                   name=f"Parity {name} {tag}", cost_price=Decimal("100.00"),
                                   selling_price=Decimal(f"{250 + n}.50"), gender=gender, active=active,
                                   class_from=cfrom, class_to=cto,
                                   images=["https://cdn.example.com/p.jpg"] if n % 2 else [])
        p.grades.set(grades)
        for size in ("30", "28", "32")[: 1 + n % 3]:
            ProductVariant.objects.create(product=p, school=sch, city=cty, size=size, sku=f"PARITY{n}-{size}")  # fixed: the cursor carries it
        prods.append(p)
    ProductCityPrice.objects.create(product=prods[0], city=city, selling_price=Decimal("199.00"), cost_price=Decimal("90.00"))
    ProductCityPrice.objects.create(product=prods[2], city=city, selling_price=Decimal("99.00"), cost_price=Decimal("40.00"))
    ProductCityPrice.objects.create(product=prods[2], city=other_city, selling_price=Decimal("98.00"), cost_price=Decimal("40.00"))
    names = {str(u.id): f"<user:{k}>" for k, u in users.items()}
    names.update({str(p.id): f"<product:{i}>" for i, p in enumerate(prods)})
    for key, obj in (("school", school), ("far", far), ("city", city), ("other_city", other_city), ("cat", cat)):
        names[str(obj.id)] = f"<{key}>"
    names[tag] = "<tag>"
    names[tag.lower()] = "<tag>"
    return {"users": users, "prods": prods, "school": school, "far": far, "city": city, "cat": cat, "names": names}


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    for k, n in names.items():
        text = text.replace(k, n)
    text = UUID_RE.sub("<id>", text)
    text = re.sub(r'"(created_at|updated_at)": "[^"]+"', lambda m: '"%s": "<time>"' % m.group(1), text)
    if not HAS_PHOTO_META:  # the test copy has no store_api.photo_meta: real KV thumbnails cannot match there
        text = re.sub(r'"thumbnail": ("[^"]*"|null)', '"thumbnail": "<thumb>"', text)
    return json.loads(text)


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


VIEWS = {"categories": CategoryViewSet, "products": ProductViewSet, "variants": ProductVariantViewSet,
         "city-prices": ProductCityPriceViewSet}
FN = {"categories": "category", "products": "product", "variants": "variant", "city-prices": "city_price"}


def filters_for(kind, q):
    if kind == "products":
        f = {k: q[k] for k in ("category", "school", "gender", "search") if q.get(k)}
        if "active" in q:
            f["active"] = q["active"]
        klass = q.get("class") or q.get("grade")
        if klass:
            f["class"] = klass
        return f
    if kind == "variants":
        return {k: q[k] for k in ("product", "school") if q.get(k)}
    if kind == "city-prices":
        return {k: q[k] for k in ("city", "product", "school") if q.get(k)}
    return {}


def call(engine, kind, user, q, pk):
    path = f"/api/{kind}/{pk}/" if pk else f"/api/{kind}/"
    req = APIRequestFactory().get(path, q)
    base = req.build_absolute_uri()
    if engine == "django":
        force_authenticate(req, user=user)
        view = VIEWS[kind].as_view({"get": "retrieve" if pk else "list"})
        res = view(req, pk=pk) if pk else view(req)
        res.render()
        return res.status_code, json.loads(res.content or b"{}")
    with connection.cursor() as cur:
        cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
        if pk:
            cur.execute(f"select store_pay.{FN[kind]}_get(%s)", [pk])
        elif kind == "categories":
            cur.execute("select store_pay.category_list(%s, %s, %s)", [base, q.get("page", ""), q.get("page_size", "")])
        elif kind in ("products", "variants"):
            cur.execute(f"select store_pay.{FN[kind]}_list(%s::jsonb, %s, %s, %s)",
                        [json.dumps(filters_for(kind, q)), base, q.get("cursor", ""), q.get("page_size", "")])
        else:
            cur.execute("select store_pay.city_price_list(%s::jsonb, %s, %s, %s)",
                        [json.dumps(filters_for(kind, q)), base, q.get("page", ""), q.get("page_size", "")])
        r = cur.fetchone()[0]
    r = r if isinstance(r, dict) else json.loads(r)
    return r["status"], r["body"]


def walk(engine, kind, who, params, target=None):
    out = []
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][who]

            def fill(v):
                if isinstance(v, str) and v.startswith("@p"):
                    return str(fx["prods"][int(v[2:])].id)
                if isinstance(v, str) and v.startswith("@"):
                    return str(fx[v[1:]].id)
                return v

            q = {k: fill(v) for k, v in params.items()}
            pk = None
            if target is not None:
                pk = {"products": lambda: str(fx["prods"][target].id),
                      "variants": lambda: str(fx["prods"][target].variants.order_by("size").first().id),
                      "categories": lambda: str(fx["cat"].id),
                      "city-prices": lambda: str(ProductCityPrice.objects.filter(product=fx["prods"][target]).order_by("city__name").first().id)}[kind]()
            direction = "next"
            for _ in range(12):
                status, body = call(engine, kind, user, q, pk)
                out.append([status, norm(body, fx["names"])])
                if pk or status != 200:
                    break
                link = body.get(direction)
                if not link and direction == "next":
                    direction = "previous"
                    link = body.get(direction)
                if not link:
                    break
                q = {k: v[-1] for k, v in parse_qs(urlparse(link).query, keep_blank_values=True).items()}
            raise Rollback
    except Rollback:
        pass
    return out


CASES = {}
for who in ("boss", "admin", "school_admin", "teacher", "parent", "school_parent", "retailer"):
    CASES[f"products: {who}, our category"] = ("products", who, {"category": "@cat"}, None)
    CASES[f"variants: {who}, our school"] = ("variants", who, {"school": "@school"}, None)
    CASES[f"product: {who} opens 0"] = ("products", who, {}, 0)
    CASES[f"product: {who} opens 3"] = ("products", who, {}, 3)
for name, params in {
        "products: boss, all, pages of 50": {"page_size": "50"}, "products: boss, pages of 2": {"category": "@cat", "page_size": "2"},
        "products: page size 999": {"category": "@cat", "page_size": "999"}, "products: school": {"school": "@school"},
        "products: gender": {"category": "@cat", "gender": "unisex"}, "products: inactive": {"category": "@cat", "active": "false"},
        "products: active blank": {"category": "@cat", "active": ""}, "products: search %": {"search": "100%"},
        "products: search _": {"search": "socks_"}, "products: class 5": {"category": "@cat", "class": "5"},
        "products: grade Class 7": {"category": "@cat", "grade": "Class 7"}, "products: class with no number": {"category": "@cat", "class": "KG"},
        "products: class 6 range": {"category": "@cat", "class": "6"}}.items():
    CASES[name] = ("products", "boss", params, None)
for name, (who, params) in {
        "variants: boss, all, pages of 50": ("boss", {"page_size": "50"}), "variants: product": ("boss", {"product": "@p2"}),
        "variants: pages of 2": ("admin", {"school": "@school", "page_size": "2"})}.items():
    CASES[name] = ("variants", who, params, None)
for who in ("boss", "admin", "parent"):
    CASES[f"variant: {who} opens 0"] = ("variants", who, {}, 0)
    CASES[f"categories: {who}"] = ("categories", who, {}, None)
CASES["categories: pages of 2"] = ("categories", "boss", {"page_size": "2"}, None)
CASES["categories: page 2"] = ("categories", "boss", {"page_size": "2", "page": "2"}, None)
for who in ("parent", "admin", "boss", "school_admin"):
    CASES[f"category: {who} opens ours"] = ("categories", who, {}, 0)
for who in ("boss", "admin", "school_admin"):
    CASES[f"city prices: {who}"] = ("city-prices", who, {}, None)
CASES["city prices: product"] = ("city-prices", "boss", {"product": "@p2"}, None)
CASES["city prices: school"] = ("city-prices", "admin", {"school": "@school"}, None)
CASES["city prices: city, pages of 1"] = ("city-prices", "boss", {"city": "@city", "page_size": "1"}, None)
CASES["city price: admin opens own"] = ("city-prices", "admin", {}, 0)
CASES["city price: boss opens"] = ("city-prices", "boss", {}, 2)

same = different = 0
for name, (kind, who, params, target) in CASES.items():
    d, s = walk("django", kind, who, params, target), walk("supabase", kind, who, params, target)
    if d == s:
        same += 1
    elif s and s[0][0] == 0 and d and d[0][0] in (403, 404):
        same += 1  # handed to Django, which refuses
    else:
        different += 1
        print(f"DIFF {name}")
        for i, (a, b) in enumerate(zip(d, s)):
            if a != b:
                print(f"  step {i}\n    django   {json.dumps(a, sort_keys=True)[:1200]}\n    supabase {json.dumps(b, sort_keys=True)[:1200]}")
                break
        else:
            print(f"  steps: django {len(d)}, supabase {len(s)}")
print(f"ADMIN PARITY: {same} same, {different} different, out of {len(CASES)} scenarios")
