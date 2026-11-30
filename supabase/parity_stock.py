"""Compare Supabase's stock reads and writes (supabase/store_stock.sql) with Django's inventory views.

Run inside a Django environment whose database has store_pay + store_stock.sql applied:
    python manage.py shell -c "exec(open('/tmp/parity_stock.py').read())"

Part 1 (T2 reads): walks paginated stock-balances, stock-balances/low, stock-movements (next links, then
previous links back) and single stock-balances/<id>/ reads. Uses fixed IDs and timestamps (including ties)
to verify cursor tie-breaking.
Part 2 (T3 writes): tests POST /api/stock-movements/ and POST /api/stock-movements/bulk-receipt/, comparing
HTTP status, JSON body, StockBalance rows, StockMovement rows, AuditLog STOCK_CHANGED rows, and hand-offs.
All changes are rolled back.
"""

import datetime
import json
import re
import time
import uuid
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from django.db import connection, transaction
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from common.models import AuditLog
from inventory.models import StockBalance, StockMovement
from inventory.services import india_stock_city
from inventory.views import StockBalanceViewSet, StockMovementViewSet
from orders.models import Order
from schools.models import City, School, Student

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TS_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")
MISSING = "11111111-2222-4333-8444-555555555555"


class Rollback(Exception):
    pass


def fixture():
    tag = uuid.uuid4().hex[:6].upper()
    india = india_stock_city()
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    other_city = City.objects.create(name=f"Parity Other {tag}", code=f"PO{tag}", state="Gujarat", active=True)
    school = School.objects.create(name=f"Parity School {tag}", code=f"PS{tag}", city=city)
    far = School.objects.create(name=f"Parity Far {tag}", code=f"PF{tag}", city=other_city)

    def user(name, role, **kw):
        return User.objects.create(
            username=f"parity_{name}_{tag.lower()}",
            role=role,
            phone="9800000000",
            first_name=name.title(),
            last_name="Tester",
            **kw,
        )

    users = {
        "boss": user("boss", "BOSS"),
        "admin": user("admin", "ADMIN", city=city),
        "global_admin": user("gadmin", "ADMIN", city=None),
        "other_admin": user("oadmin", "ADMIN", city=other_city),
        "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school),
        "teacher": user("teacher", "TEACHER", school=school),
        "parent": user("parent", "PARENT"),
        "retailer": user("retail", "RETAILER"),
    }

    cat = Category.objects.create(name=f"Parity {tag}", slug=f"parity-{tag.lower()}", display_order=99)
    p0 = Product.objects.create(
        category=cat, school=school, city=city, name=f"Parity Shirt {tag}",
        cost_price=Decimal("100.00"), selling_price=Decimal("250.00"), gender="boy", product_type="UNIFORM",
    )
    p1 = Product.objects.create(
        category=cat, school=None, city=None, name=f"Parity Belt {tag}",
        cost_price=Decimal("50.00"), selling_price=Decimal("120.00"), gender="unisex", product_type="ACCESSORY",
    )
    p2 = Product.objects.create(
        category=cat, school=None, city=other_city, name=f"Parity Tie {tag}",
        cost_price=Decimal("40.00"), selling_price=Decimal("90.00"), gender="unisex", product_type="ACCESSORY",
    )

    variants = {
        "v0": ProductVariant.objects.create(
            id=uuid.UUID("00005700-0000-4000-8000-000000000001"),
            product=p0, school=school, city=city, size="30", sku=f"PAR-V0-{tag}", active=True,
        ),
        "v1": ProductVariant.objects.create(
            id=uuid.UUID("00005700-0000-4000-8000-000000000002"),
            product=p0, school=school, city=city, size="32", sku=f"PAR-V1-{tag}", active=True,
        ),
        "v2": ProductVariant.objects.create(
            id=uuid.UUID("00005700-0000-4000-8000-000000000003"),
            product=p1, school=None, city=None, size="M", sku=f"PAR-V2-{tag}", active=True,
        ),
        "v3": ProductVariant.objects.create(
            id=uuid.UUID("00005700-0000-4000-8000-000000000004"),
            product=p1, school=None, city=None, size="L", sku=f"PAR-V3-{tag}", active=False,
        ),
        "v4": ProductVariant.objects.create(
            id=uuid.UUID("00005700-0000-4000-8000-000000000005"),
            product=p2, school=None, city=other_city, size="ONE", sku=f"PAR-V4-{tag}", active=True,
        ),
    }

    base_ts = timezone.make_aware(datetime.datetime(2026, 11, 20, 10, 0, 0), datetime.timezone.utc)
    balances = {}
    bal_specs = [
        ("b0", city, variants["v0"], 20, 10, 0),
        ("b1", city, variants["v1"], 5, 10, 0),   # same updated_at as b0 -> cursor tie!
        ("b2", city, variants["v2"], 0, 10, 1),
        ("b3", other_city, variants["v2"], 10, 10, 2),
        ("b4", other_city, variants["v4"], 30, 10, 3),
        ("b_india0", india, variants["v0"], 50, 10, 4),
        ("b_india1", india, variants["v2"], 4, 10, 5),
    ]
    for idx, (key, cty, var, qty, thr, mins) in enumerate(bal_specs):
        b = StockBalance.objects.create(
            id=uuid.UUID(f"0000570b-0000-4000-8000-{idx + 1:012d}"),
            city=cty, variant=var, stock_quantity=qty, low_stock_threshold=thr,
        )
        StockBalance.objects.filter(pk=b.pk).update(updated_at=base_ts + datetime.timedelta(minutes=mins))
        b.refresh_from_db()
        balances[key] = b

    movements = {}
    mov_specs = [
        ("m0", city, school, variants["v0"], 20, "INITIAL_STOCK", 0),
        ("m1", city, school, variants["v1"], 5, "INITIAL_STOCK", 0),  # same created_at as m0 -> cursor tie!
        ("m2", other_city, None, variants["v2"], 10, "RESTOCK", 1),
        ("m3", india, school, variants["v0"], 50, "RESTOCK", 2),
        ("m4", city, None, variants["v2"], 3, "RETURN", 3),
    ]
    for idx, (key, cty, sch, var, qty, rsn, mins) in enumerate(mov_specs):
        m = StockMovement.objects.create(
            id=uuid.UUID(f"0000570c-0000-4000-8000-{idx + 1:012d}"),
            city=cty, school=sch, variant=var, quantity_change=qty, reason=rsn,
            created_by=users["boss"], created_at=base_ts + datetime.timedelta(minutes=mins),
        )
        movements[key] = m

    student = Student.objects.create(
        name="Parity Child", gr_number=f"GR{tag}", section="A",
        school=school, city=city, class_name="5", gender="MALE", parent=users["parent"],
    )
    order_city = Order.objects.create(
        order_number=f"ORD-PAR{tag}001", idempotency_key=f"parity-ord-{tag}",
        placed_by=users["parent"], placed_by_role="PARENT", payer=users["parent"],
        parent=users["parent"], student=student, school=school, city=city,
        subtotal=Decimal("250.00"), total=Decimal("250.00"), delivery_details={},
    )
    order_other = Order.objects.create(
        order_number=f"ORD-PAR{tag}002", idempotency_key=f"parity-ord2-{tag}",
        placed_by=users["parent"], placed_by_role="PARENT", payer=users["parent"],
        parent=users["parent"], student=student, school=far, city=other_city,
        subtotal=Decimal("90.00"), total=Decimal("90.00"), delivery_details={},
    )
    Order.objects.filter(pk=order_other.pk).update(school=far, city=other_city)
    order_other.refresh_from_db()

    names = {str(u.id): f"<user:{k}>" for k, u in users.items()}
    names.update({str(v.id): f"<var:{k}>" for k, v in variants.items()})
    names.update({str(b.id): f"<bal:{k}>" for k, b in balances.items()})
    names.update({str(m.id): f"<mov:{k}>" for k, m in movements.items()})
    for key, obj in (
        ("city", city), ("other_city", other_city), ("india", india),
        ("school", school), ("far", far), ("cat", cat),
        ("p0", p0), ("p1", p1), ("p2", p2),
        ("order_city", order_city), ("order_other", order_other),
    ):
        names[str(obj.id)] = f"<{key}>"
    names[tag] = "<tag>"
    names[tag.lower()] = "<tag>"

    return {
        "users": users, "city": city, "other_city": other_city, "india": india,
        "school": school, "far": far, "p0": p0, "p1": p1, "p2": p2,
        "variants": variants, "balances": balances, "movements": movements,
        "order_city": order_city, "order_other": order_other, "names": names,
    }


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    for k, n in names.items():
        text = text.replace(k, n)
    text = UUID_RE.sub("<id>", text)
    text = TS_RE.sub("<time>", text)
    return json.loads(text)


def claims(user):
    return json.dumps({
        "sub": str(user.id),
        "iat": int(time.time()),
        "role": "authenticated",
        "app_metadata": supabase_auth.app_metadata(user),
    })


def call_read(engine, kind, user, q, pk=None):
    if kind == "stock-balances-low":
        path = "/api/stock-balances/low/"
    elif pk:
        path = f"/api/{kind}/{pk}/"
    else:
        path = f"/api/{kind}/"
    req = APIRequestFactory().get(path, q)
    base = req.build_absolute_uri()
    if engine == "django":
        force_authenticate(req, user=user)
        if kind == "stock-balances-low":
            view = StockBalanceViewSet.as_view({"get": "low"})
        elif kind == "stock-balances":
            view = StockBalanceViewSet.as_view({"get": "retrieve" if pk else "list"})
        else:
            view = StockMovementViewSet.as_view({"get": "list"})
        res = view(req, pk=pk) if pk else view(req)
        res.render()
        return res.status_code, json.loads(res.content or b"{}")

    with connection.cursor() as cur:
        cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
        if pk:
            cur.execute("select store_pay.stock_balance_get(%s)", [pk])
        elif kind in ("stock-balances", "stock-balances-low"):
            f = {k: q[k] for k in ("city", "variant", "school", "product", "scope") if q.get(k)}
            fn = "stock_balance_low" if kind == "stock-balances-low" else "stock_balance_list"
            cur.execute(
                f"select store_pay.{fn}(%s::jsonb, %s, %s, %s)",
                [json.dumps(f), base, q.get("cursor", ""), q.get("page_size", "")],
            )
        else:
            f = {k: q[k] for k in ("variant",) if q.get(k)}
            cur.execute(
                "select store_pay.stock_movement_list(%s::jsonb, %s, %s, %s)",
                [json.dumps(f), base, q.get("cursor", ""), q.get("page_size", "")],
            )
        r = cur.fetchone()[0]
    r = r if isinstance(r, dict) else json.loads(r)
    return r["status"], r["body"]


def walk_read(engine, kind, who, params, target=None):
    out = []
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][who]

            def fill(val):
                if isinstance(val, str) and val.startswith("@"):
                    key = val[1:]
                    if key in fx["variants"]:
                        return str(fx["variants"][key].id)
                    return str(fx[key].id)
                return val

            q = {k: fill(v) for k, v in params.items()}
            pk = str(fx["balances"][target].id) if target in fx["balances"] else target
            direction = "next"
            for _ in range(10):
                st, body = call_read(engine, kind, user, q, pk)
                out.append([st, norm(body, fx["names"])])
                if pk or st != 200:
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


READ_CASES = {}
for who in ("boss", "admin", "global_admin", "school_admin", "teacher", "parent", "retailer"):
    READ_CASES[f"balances: {who}"] = ("stock-balances", who, {}, None)
    READ_CASES[f"balances low: {who}"] = ("stock-balances-low", who, {}, None)
    READ_CASES[f"movements: {who}"] = ("stock-movements", who, {}, None)

for name, (who, params) in {
    "balances: boss pages of 2 (ties)": ("boss", {"page_size": "2"}),
    "balances: boss page_size 999 capped": ("boss", {"page_size": "999"}),
    "balances: boss city filter (2000 grid)": ("boss", {"city": "@city", "page_size": "2"}),
    "balances: boss scope=india": ("boss", {"scope": "india", "page_size": "1"}),
    "balances: admin scope=india (403)": ("admin", {"scope": "india"}),
    "balances: global_admin scope=india (403)": ("global_admin", {"scope": "india"}),
    "balances: boss variant": ("boss", {"variant": "@v2"}),
    "balances: boss school": ("boss", {"school": "@school"}),
    "balances: boss product": ("boss", {"product": "@p1"}),
}.items():
    READ_CASES[name] = ("stock-balances", who, params, None)

for name, (who, params) in {
    "balances low: boss pages of 1": ("boss", {"page_size": "1"}),
    "balances low: boss city": ("boss", {"city": "@city"}),
    "balances low: boss scope=india": ("boss", {"scope": "india"}),
    "balances low: admin scope=india (403)": ("admin", {"scope": "india"}),
    "balances low: boss school": ("boss", {"school": "@school"}),
}.items():
    READ_CASES[name] = ("stock-balances-low", who, params, None)

for name, (who, target) in {
    "balance get: boss city": ("boss", "b1"),
    "balance get: boss india without scope (404)": ("boss", "b_india0"),
    "balance get: admin own city": ("admin", "b1"),
    "balance get: admin other city (404)": ("admin", "b3"),
    "balance get: parent (403)": ("parent", "b1"),
}.items():
    READ_CASES[name] = ("stock-balances", who, {}, target)

for name, (who, params) in {
    "movements: boss pages of 2 (ties)": ("boss", {"page_size": "2"}),
    "movements: boss variant v0": ("boss", {"variant": "@v0"}),
    "movements: admin pages of 1": ("admin", {"page_size": "1"}),
}.items():
    READ_CASES[name] = ("stock-movements", who, params, None)


def snapshot_state(fx):
    var_ids = [v.id for v in fx["variants"].values()]
    bal_ids = list(StockBalance.objects.filter(variant_id__in=var_ids).values_list(
        "city_id", "variant_id", "stock_quantity", "low_stock_threshold", "is_low_stock"
    ))
    movs = list(StockMovement.objects.filter(variant_id__in=var_ids).values_list(
        "city_id", "school_id", "variant_id", "quantity_change", "reason", "reference_order_id", "created_by_id"
    ))
    audits = list(AuditLog.objects.filter(
        action="STOCK_CHANGED", target_id__in=[str(x) for x in var_ids]
    ).values_list("action", "actor_id", "actor_username", "target_type", "target_id", "details"))
    # Mask movement_id inside audit details before sorting.
    clean_audits = []
    for act, aid, aun, tt, tid, det in audits:
        d = dict(det or {})
        if "movement_id" in d:
            d["movement_id"] = "<id>"
        clean_audits.append((act, aid, aun, tt, tid, d))

    bal_norm = sorted([norm(list(r), fx["names"]) for r in bal_ids], key=lambda x: json.dumps(x))
    mov_norm = sorted([norm(list(r), fx["names"]) for r in movs], key=lambda x: json.dumps(x))
    aud_norm = sorted([norm(list(r), fx["names"]) for r in clean_audits], key=lambda x: json.dumps(x))
    return {"balances": bal_norm, "movements": mov_norm, "audits": aud_norm}


def run_write(engine, kind, who, payload_fn):
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][who]
            payload = payload_fn(fx)
            if engine == "django":
                path = "/api/stock-movements/bulk-receipt/" if kind == "bulk" else "/api/stock-movements/"
                req = APIRequestFactory().post(path, data=json.dumps(payload), content_type="application/json")
                force_authenticate(req, user=user)
                view = StockMovementViewSet.as_view({"post": "bulk_receipt" if kind == "bulk" else "create"})
                res = view(req)
                res.render()
                st = res.status_code
                body = json.loads(res.content or b"{}")
            else:
                fn = "stock_movement_bulk_receipt" if kind == "bulk" else "stock_movement_create"
                with connection.cursor() as cur:
                    cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
                    cur.execute(f"select store_pay.{fn}(%s::jsonb)", [json.dumps(payload)])
                    r = cur.fetchone()[0]
                r = r if isinstance(r, dict) else json.loads(r)
                st, body = r["status"], r["body"]
            result = (st, norm(body, fx["names"]), snapshot_state(fx))
            raise Rollback
    except Rollback:
        pass
    return result


WRITE_CASES = {
    "create: boss INITIAL_STOCK creates balance": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v3"].id), "city": str(fx["city"].id), "quantity_change": 15, "reason": "INITIAL_STOCK"},
    ),
    "create: boss RESTOCK increments balance": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": 5, "reason": "RESTOCK"},
    ),
    "create: boss ADJUSTMENT decrements balance": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": -3, "reason": "ADJUSTMENT"},
    ),
    "create: boss negative stock refused (exact error)": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v1"].id), "city": str(fx["city"].id), "quantity_change": -10, "reason": "DAMAGE"},
    ),
    "create: boss decrement missing balance refused": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v3"].id), "city": str(fx["city"].id), "quantity_change": -1, "reason": "ADJUSTMENT"},
    ),
    "create: boss scope=india RESTOCK": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "scope": "india", "quantity_change": 20, "reason": "RESTOCK"},
    ),
    "create: boss scope=india with city refused": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "scope": "india", "city": str(fx["city"].id), "quantity_change": 5, "reason": "RESTOCK"},
    ),
    "create: boss scope=india with order refused": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "scope": "india", "reference_order": str(fx["order_city"].id), "quantity_change": 5, "reason": "RESTOCK"},
    ),
    "create: admin omits city uses own city": (
        "create", "admin",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "quantity_change": 4, "reason": "RESTOCK"},
    ),
    "create: admin own city explicit": (
        "create", "admin",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": 4, "reason": "RESTOCK"},
    ),
    "create: admin other city 403": (
        "create", "admin",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "city": str(fx["other_city"].id), "quantity_change": 4, "reason": "RESTOCK"},
    ),
    "create: admin scope=india 403": (
        "create", "admin",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "scope": "india", "quantity_change": 4, "reason": "RESTOCK"},
    ),
    "create: global_admin missing city 400": (
        "create", "global_admin",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "quantity_change": 4, "reason": "RESTOCK"},
    ),
    "create: boss missing city 400": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "quantity_change": 4, "reason": "RESTOCK"},
    ),
    "create: quantity_change 0 refused": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": 0, "reason": "ADJUSTMENT"},
    ),
    "create: bad reason BOGUS (exact error)": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": 5, "reason": "BOGUS"},
    ),
    "create: disallowed reason ORDER_PLACED": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": 5, "reason": "ORDER_PLACED"},
    ),
    "create: INITIAL_STOCK negative refused": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": -2, "reason": "INITIAL_STOCK"},
    ),
    "create: city-specific product wrong city refused": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v4"].id), "city": str(fx["city"].id), "quantity_change": 5, "reason": "RESTOCK"},
    ),
    "create: reference_order wrong city refused": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "city": str(fx["city"].id), "reference_order": str(fx["order_other"].id), "quantity_change": 2, "reason": "RETURN"},
    ),
    "create: reference_order same city": (
        "create", "boss",
        lambda fx: {"variant": str(fx["variants"]["v2"].id), "city": str(fx["city"].id), "reference_order": str(fx["order_city"].id), "quantity_change": 2, "reason": "RETURN"},
    ),
    "create: parent 403": (
        "create", "parent",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": 1, "reason": "RESTOCK"},
    ),
    "create: school_admin 403": (
        "create", "school_admin",
        lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": 1, "reason": "RESTOCK"},
    ),
    "bulk: boss active variants of one product": (
        "bulk", "boss",
        lambda fx: {"variants": [str(fx["variants"]["v1"].id), str(fx["variants"]["v0"].id)], "quantity_per_size": 12},
    ),
    "bulk: admin 403": (
        "bulk", "admin",
        lambda fx: {"variants": [str(fx["variants"]["v0"].id)], "quantity_per_size": 5},
    ),
    "bulk: parent 403": (
        "bulk", "parent",
        lambda fx: {"variants": [str(fx["variants"]["v0"].id)], "quantity_per_size": 5},
    ),
    "bulk: duplicate variants 400": (
        "bulk", "boss",
        lambda fx: {"variants": [str(fx["variants"]["v0"].id), str(fx["variants"]["v0"].id)], "quantity_per_size": 5},
    ),
    "bulk: inactive variant 400": (
        "bulk", "boss",
        lambda fx: {"variants": [str(fx["variants"]["v2"].id), str(fx["variants"]["v3"].id)], "quantity_per_size": 5},
    ),
    "bulk: mixed products 400": (
        "bulk", "boss",
        lambda fx: {"variants": [str(fx["variants"]["v0"].id), str(fx["variants"]["v2"].id)], "quantity_per_size": 5},
    ),
}

HANDOFF_READS = [
    ("stock-balances", "boss", {"cursor": "not-base64"}, None),
    ("stock-balances", "boss", {}, MISSING),
    ("stock-balances", "boss", {}, "not-a-uuid"),
    ("stock-movements", "boss", {"cursor": "not-base64"}, None),
]

HANDOFF_WRITES = [
    ("create", "boss", lambda fx: [1, 2]),
    ("create", "boss", lambda fx: {"variant": MISSING, "city": str(fx["city"].id), "quantity_change": 5, "reason": "RESTOCK"}),
    ("create", "boss", lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": None, "quantity_change": 5, "reason": "RESTOCK"}),
    ("create", "boss", lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": MISSING, "quantity_change": 5, "reason": "RESTOCK"}),
    ("create", "boss", lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "quantity_change": "5", "reason": "RESTOCK"}),
    ("create", "boss", lambda fx: {"variant": str(fx["variants"]["v0"].id), "city": str(fx["city"].id), "reference_order": MISSING, "quantity_change": 5, "reason": "RESTOCK"}),
    ("bulk", "boss", lambda fx: {"variants": [], "quantity_per_size": 5}),
    ("bulk", "boss", lambda fx: {"variants": [str(fx["variants"]["v0"].id)], "quantity_per_size": 0}),
    ("bulk", "boss", lambda fx: {"variants": ["not-a-uuid"], "quantity_per_size": 5}),
]

r_same = r_diff = 0
for name, (kind, who, params, target) in READ_CASES.items():
    d, s = walk_read("django", kind, who, params, target), walk_read("supabase", kind, who, params, target)
    if d == s:
        r_same += 1
    elif s and s[0][0] == 0 and d and d[0][0] in (403, 404):
        r_same += 1
    else:
        r_diff += 1
        print(f"READ DIFF {name}")
        for i, (a, b) in enumerate(zip(d, s)):
            if a != b:
                print(f"  step {i}\n    django   {json.dumps(a, sort_keys=True)[:1000]}\n    supabase {json.dumps(b, sort_keys=True)[:1000]}")
                break
        else:
            print(f"  steps: django {len(d)}, supabase {len(s)}")

w_same = w_diff = 0
for name, (kind, who, payload_fn) in WRITE_CASES.items():
    d = run_write("django", kind, who, payload_fn)
    s = run_write("supabase", kind, who, payload_fn)
    if d == s:
        w_same += 1
    else:
        w_diff += 1
        print(f"WRITE DIFF {name}")
        print(f"  django   st={d[0]} body={json.dumps(d[1], sort_keys=True)[:600]} state={json.dumps(d[2], sort_keys=True)[:600]}")
        print(f"  supabase st={s[0]} body={json.dumps(s[1], sort_keys=True)[:600]} state={json.dumps(s[2], sort_keys=True)[:600]}")

h_ok = h_fail = 0
for kind, who, params, target in HANDOFF_READS:
    s = walk_read("supabase", kind, who, params, target)
    if s and s[0][0] == 0:
        h_ok += 1
    else:
        h_fail += 1
        print(f"HANDOFF READ FAIL {kind} {params} {target}: {s}")

for kind, who, payload_fn in HANDOFF_WRITES:
    s = run_write("supabase", kind, who, payload_fn)
    if s[0] == 0:
        h_ok += 1
    else:
        h_fail += 1
        print(f"HANDOFF WRITE FAIL {kind}: {s}")

print(
    f"STOCK PARITY: reads {r_same}/{len(READ_CASES)} ({r_diff} diff), "
    f"writes {w_same}/{len(WRITE_CASES)} ({w_diff} diff), "
    f"handoffs {h_ok}/{len(HANDOFF_READS) + len(HANDOFF_WRITES)} ({h_fail} fail)"
)
