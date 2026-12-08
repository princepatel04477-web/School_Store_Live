"""Product-receipt idempotency across both backends on ONE PostgreSQL database (commits real rows).

Run on a disposable database that has the Django tables plus store_pay + store_stock (never on live):
    python manage.py shell -c "exec(open('../supabase/receipt_proof.py', encoding='utf-8').read())"

Django is called through StockMovementViewSet.product_receipt (its own transaction, as a request is).
Supabase is called the way PostgREST calls it: a separate connection, SET ROLE authenticated, the
caller's claims in request.jwt.claims, then store_api.stock_product_receipt(data). Every step prints the
HTTP status, the body, the receipt rows for that key, the movements and the balances before and after.
"""

import json
import threading
import time
import uuid
from decimal import Decimal

import psycopg
from django.conf import settings
from django.db import connection, transaction
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from inventory.models import StockBalance, StockMovement, StockReceipt
from inventory.views import StockMovementViewSet
from schools.models import City

TAG = uuid.uuid4().hex[:6]
DB = settings.DATABASES["default"]
DSN = f"host={DB['HOST']} port={DB['PORT']} dbname={DB['NAME']} user={DB['USER']} password={DB['PASSWORD']}"
INT_MAX = 2147483647

city = City.objects.create(name=f"Receipt City {TAG}", code=f"RC{TAG}", state="Gujarat", active=True)
admin = User.objects.create(username=f"receipt_admin_{TAG}", role="ADMIN", city=city)
cat = Category.objects.create(name=f"Receipt {TAG}", slug=f"receipt-{TAG}")
prod = Product.objects.create(category=cat, name=f"Receipt Shirt {TAG}", cost_price=Decimal("100"),
                              selling_price=Decimal("250"))


def variant(prefix, size, stock):
    # The id prefix fixes the line order both backends use (sorted by variant id).
    v = ProductVariant.objects.create(id=uuid.UUID(prefix + uuid.uuid4().hex[len(prefix):]), product=prod, size=size,
                                      sku=f"RC-{size}-{TAG}", active=True)
    StockBalance.objects.create(city=city, variant=v, stock_quantity=stock)
    return v


V1 = variant("00", "28", 10)
V2 = variant("11", "30", 10)
VBIG = variant("ff", "32", INT_MAX - 500)  # second line overflows the integer column after line 1 is written
NAMES = {str(V1.id): "V1", str(V2.id): "V2", str(VBIG.id): "VBIG"}


def balances():
    return {NAMES[str(v)]: q for v, q in StockBalance.objects.filter(city=city, variant__product=prod)
            .values_list("variant_id", "stock_quantity")}


def movements():
    return StockMovement.objects.filter(variant__product=prod, reason="RESTOCK").count()


def receipt_rows(rid):
    return list(StockReceipt.objects.filter(receipt_id=rid).values_list("movement_count", "request_hash"))


def body(lines, rid):
    return {"scope": "city", "city": str(city.id), "receipt_id": rid,
            "lines": [{"variant": str(v.id), "quantity": q} for v, q in lines]}


def django_call(data):
    req = APIRequestFactory().post("/api/stock-movements/product-receipt/", data, format="json")
    force_authenticate(req, user=admin)
    try:
        res = StockMovementViewSet.as_view({"post": "product_receipt"})(req)
        res.render()
        return res.status_code, json.loads(res.content or b"{}")
    except Exception as exc:  # what a real request would turn into a 500
        connection.close()
        return 500, {"exception": f"{type(exc).__name__}: {str(exc).splitlines()[0]}"}


def supabase_call(data):
    claims = json.dumps({"sub": str(admin.id), "iat": int(time.time()), "role": "authenticated",
                         "app_metadata": supabase_auth.app_metadata(admin)})
    with psycopg.connect(DSN) as conn:
        try:
            with conn.transaction():
                conn.execute("set local role authenticated")
                conn.execute("select set_config('request.jwt.claims', %s, true)", [claims])
                r = conn.execute("select store_api.stock_product_receipt(%s::jsonb)", [json.dumps(data)]).fetchone()[0]
            r = r if isinstance(r, dict) else json.loads(r)
            return r["status"], r["body"]
        except psycopg.Error as exc:  # PostgREST would answer HTTP 400 with this SQLSTATE; the Worker answers 503
            return f"SQL error {exc.sqlstate}", {"exception": str(exc).splitlines()[0]}


CALL = {"django": django_call, "supabase": supabase_call}
LOG = []


def step(label, engine, lines, rid):
    b_before, m_before = balances(), movements()
    status, answer = CALL[engine](body(lines, rid))
    row = {"step": label, "engine": engine, "status": status, "body": answer, "receipt_rows": len(receipt_rows(rid)),
           "movement_count_in_row": [r[0] for r in receipt_rows(rid)], "movements_added": movements() - m_before,
           "balances_before": b_before, "balances_after": balances()}
    LOG.append(row)
    print(json.dumps(row, default=str))
    return row


def expect(row, status, added, rows):
    ok = row["status"] == status and row["movements_added"] == added and row["receipt_rows"] == rows
    if not ok:
        print(f"  !! expected status {status}, movements +{added}, receipt rows {rows}")
    return ok


results = []
R = lambda name: f"pilot-{TAG}-{name}"  # noqa: E731

print("== A. Django first, Supabase retry (lines reordered)")
results.append(expect(step("A1 new", "django", [(V1, 3), (V2, 2)], R("A")), 201, 2, 1))
results.append(expect(step("A2 retry", "supabase", [(V2, 2), (V1, 3)], R("A")), 200, 0, 1))

print("== B. Supabase first, Django retry")
results.append(expect(step("B1 new", "supabase", [(V1, 4)], R("B")), 201, 1, 1))
results.append(expect(step("B2 retry", "django", [(V1, 4)], R("B")), 200, 0, 1))

print("== C. Identical replay after the size is deactivated")
results.append(expect(step("C1 new", "django", [(V2, 1)], R("C")), 201, 1, 1))
ProductVariant.objects.filter(pk=V2.pk).update(active=False)
results.append(expect(step("C2 replay, size inactive", "supabase", [(V2, 1)], R("C")), 200, 0, 1))
results.append(expect(step("C3 replay, size inactive", "django", [(V2, 1)], R("C")), 200, 0, 1))
results.append(expect(step("C4 new key, size inactive", "supabase", [(V2, 1)], R("C-new-sb")), 400, 0, 0))
results.append(expect(step("C5 new key, size inactive", "django", [(V2, 1)], R("C-new-dj")), 400, 0, 0))
ProductVariant.objects.filter(pk=V2.pk).update(active=True)

print("== D. Same key, changed quantity")
results.append(expect(step("D1 new", "django", [(V1, 5)], R("D")), 201, 1, 1))
results.append(expect(step("D2 changed qty", "supabase", [(V1, 6)], R("D")), 409, 0, 1))
results.append(expect(step("D3 changed qty", "django", [(V1, 6)], R("D")), 409, 0, 1))
results.append(expect(step("D4 new", "supabase", [(V2, 7)], R("E")), 201, 1, 1))
results.append(expect(step("D5 changed qty", "django", [(V2, 8)], R("E")), 409, 0, 1))

print("== F. Second movement fails after the first write succeeded (line 2 overflows the integer column)")
results.append(expect(step("F1 overflow", "django", [(V1, 1), (VBIG, 1000)], R("F")), 500, 0, 0))
results.append(expect(step("F2 overflow", "supabase", [(V1, 1), (VBIG, 1000)], R("F")), "SQL error 22003", 0, 0))
StockBalance.objects.filter(city=city, variant=VBIG).update(stock_quantity=0)
results.append(expect(step("F3 same key after the fix", "supabase", [(V1, 1), (VBIG, 1000)], R("F")), 201, 2, 1))
results.append(expect(step("F4 replay", "django", [(V1, 1), (VBIG, 1000)], R("F")), 200, 0, 1))

print("== G. Django and Supabase at the same moment with one key")
barrier = threading.Barrier(2)
race = {}


def racer(engine):
    barrier.wait()
    race[engine] = CALL[engine](body([(V1, 9), (V2, 9)], R("G")))
    if engine == "django":
        connection.close()


b_before, m_before = balances(), movements()
threads = [threading.Thread(target=racer, args=(e,)) for e in ("django", "supabase")]
for t in threads:
    t.start()
for t in threads:
    t.join()
row = {"step": "G race", "answers": race, "receipt_rows": len(receipt_rows(R("G"))), "movements_added": movements() - m_before,
       "balances_before": b_before, "balances_after": balances()}
print(json.dumps(row, default=str))
codes = sorted(str(a[0]) for a in race.values())
results.append(codes == ["200", "201"] and row["movements_added"] == 2 and row["receipt_rows"] == 1
               and row["balances_after"]["V1"] == b_before["V1"] + 9)

print(f"RECEIPT PROOF: {sum(results)}/{len(results)} checks passed (tag {TAG})")
