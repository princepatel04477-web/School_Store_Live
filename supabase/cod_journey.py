"""One synthetic COD order end to end on a disposable PostgreSQL database (commits real rows; never live).

    python manage.py shell -c "exec(open('../supabase/cod_journey.py', encoding='utf-8').read())"

Every step goes through Django's URL routing and middleware (APIClient), as a phone's request would.
At each parent-visible stage the same order is also read through the Supabase RPC
(store_api.order_get, SET ROLE authenticated with the parent's claims) and compared with Django's answer.
One order number is used throughout. The exchange is staff-driven and does not move stock at completion.
"""

import json
import time
import uuid
from decimal import Decimal

import psycopg
from django.conf import settings
from rest_framework.test import APIClient

from accounts import supabase_auth
from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from inventory.models import StockBalance, StockMovement
from inventory.services import india_stock_city
from orders.models import Order, OrderStatusEvent, Shipment, SizeExchangeRequest
from schools.models import City, Grade, School, Student

DB = settings.DATABASES["default"]
DSN = f"host={DB['HOST']} port={DB['PORT']} dbname={DB['NAME']} user={DB['USER']} password={DB['PASSWORD']}"
TAG = uuid.uuid4().hex[:6].upper()
ARTICLE = f"EG{int(time.time()) % 1000000000:09d}IN"  # synthetic India Post article number

india = india_stock_city()
city = City.objects.create(name=f"Journey City {TAG}", code=f"JC{TAG}", state="Gujarat", active=True)
school = School.objects.create(name=f"Journey School {TAG}", code=f"JS{TAG}", city=city, home_delivery_enabled=True)
parent = User.objects.create(username=f"journey_parent_{TAG.lower()}", role="PARENT", phone="9800000000",
                             first_name="Journey", last_name="Parent")
admin = User.objects.create(username=f"journey_admin_{TAG.lower()}", role="ADMIN", city=city)
outsider = User.objects.create(username=f"journey_other_{TAG.lower()}", role="PARENT")
kid = Student.objects.create(name="Journey Child", gr_number=f"JR{TAG}", section="A", school=school, city=city,
                             grade=Grade.objects.get(name="Class 5"), gender="MALE", parent=parent)
cat = Category.objects.create(name=f"Journey {TAG}", slug=f"journey-{TAG.lower()}")
shirt = Product.objects.create(category=cat, name=f"Journey Shirt {TAG}", cost_price=Decimal("300"),
                               selling_price=Decimal("450"), gender="unisex", needs_review=False)
size30 = ProductVariant.objects.create(product=shirt, size="30", sku=f"JR-30-{TAG}", active=True)
size32 = ProductVariant.objects.create(product=shirt, size="32", sku=f"JR-32-{TAG}", active=True)
for v in (size30, size32):
    StockBalance.objects.create(city=india, variant=v, stock_quantity=10)


def client(user):
    c = APIClient(HTTP_HOST="localhost")
    c.force_authenticate(user)
    return c


PARENT, STAFF, OTHER = client(parent), client(admin), client(outsider)


def stock():
    return {v.size: StockBalance.objects.get(city=india, variant=v).stock_quantity for v in (size30, size32)}


def supabase_get(user, order_id):
    claims = json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                         "app_metadata": supabase_auth.app_metadata(user)})
    with psycopg.connect(DSN) as conn, conn.transaction():
        conn.execute("set local role authenticated")
        conn.execute("select set_config('request.jwt.claims', %s, true)", [claims])
        r = conn.execute("select store_api.order_get(%s)", [str(order_id)]).fetchone()[0]
    r = r if isinstance(r, dict) else json.loads(r)
    return r["status"], r["body"]


LOG, CHECKS = [], {}


def step(name, response=None, **extra):
    row = {"step": name, "stock": stock(), **extra}
    if response is not None:
        row["http"] = response.status_code
    LOG.append(row)
    print(json.dumps(row, default=str))
    return row


def parent_view(name, order_id):
    """Parent GET through Django, then the same read through the Supabase RPC; both must agree."""
    dj = PARENT.get(f"/api/orders/{order_id}/")
    sb_status, sb_body = supabase_get(parent, order_id)
    body = dj.json()
    same = sb_status == 200 and json.loads(json.dumps(sb_body)) == json.loads(json.dumps(body))
    CHECKS[f"{name}: Django and Supabase parent views identical"] = same
    step(name, dj, order_number=body.get("order_number"), status=body.get("status"), tracking=body.get("tracking"),
         staff_fields_present=sorted({"payment_reviews", "notes", "staff_note"} & set(body)), supabase=sb_status)
    return body


start = step("0. stock recorded")

res = PARENT.post("/api/orders/", {
    "idempotency_key": str(uuid.uuid4()), "student": str(kid.id), "fulfillment_type": "HOME_DELIVERY",
    "payment_method": "COD", "items": [{"variant": str(size30.id), "quantity": 1}],
    "delivery_details": {"recipient_name": "Journey Parent", "phone": "9800000000", "address": "1 Test Lane",
                         "city": "Surat", "state": "Gujarat", "pincode": "395001"},
}, format="json")
assert res.status_code == 201, res.content
order_id, ORDER_NO = res.json()["id"], res.json()["order_number"]
placed = step("1. COD order placed", res, order_number=ORDER_NO, status=res.json()["status"])
CHECKS["order took one size 30"] = placed["stock"] == {"30": 9, "32": 10}

refreshed = parent_view("2. parent refreshes", order_id)
CHECKS["refresh shows the same order"] = refreshed["order_number"] == ORDER_NO and refreshed["tracking"] is None

item_id = str(Order.objects.get(pk=order_id).items.get().pk)
for command, data in (("claim", {}), ("confirm", {"item_id": item_id, "confirmed": True}), ("pack", {})):
    r = STAFF.post(f"/api/fulfilment/{order_id}/{command}/", data, format="json")
    step(f"3. staff {command}", r, status=r.json().get("status"))
    CHECKS[f"staff {command} 200"] = r.status_code == 200
packed = parent_view("4. parent sees PACKED", order_id)

refused = STAFF.patch(f"/api/orders/{order_id}/", {"status": "DELIVERED"}, format="json")
step("5. generic status DELIVERED refused", refused, body=refused.json())
CHECKS["generic jump to DELIVERED refused, nothing written"] = (
    refused.status_code == 400 and Order.objects.get(pk=order_id).status == "PACKED")

r = STAFF.post(f"/api/fulfilment/{order_id}/handover/", {"article_number": ARTICLE, "receipt_confirmed": True},
               format="json")
step("6. dispatched with India Post article", r, status=r.json().get("status"), article=ARTICLE)
CHECKS["dispatch 200"] = r.status_code == 200
dispatched = parent_view("7. parent tracking view", order_id)
CHECKS["parent sees article and booking time"] = (
    (dispatched.get("tracking") or {}).get("article_number") == ARTICLE
    and bool((dispatched.get("tracking") or {}).get("booked_at")))
CHECKS["parent view has no staff-only fields"] = "payment_reviews" not in dispatched
CHECKS["another parent cannot read it"] = OTHER.get(f"/api/orders/{order_id}/").status_code == 404

r = STAFF.post(f"/api/fulfilment/{order_id}/deliver/", {}, format="json")
step("8. marked delivered", r, status=r.json().get("status"))
delivered = parent_view("9. parent sees DELIVERED", order_id)
CHECKS["delivered, tracking kept"] = delivered["status"] == "DELIVERED" and delivered["tracking"]["article_number"] == ARTICLE

r = PARENT.post(f"/api/orders/{order_id}/exchange/", {
    "order_item": item_id, "target_variant": str(size32.id), "reason": "TOO_SMALL", "quantity": 1}, format="json")
step("10. parent asks for size 32", r, exchange_status=r.json().get("status"), body=None if r.status_code == 201 else r.json())
CHECKS["exchange request 201"] = r.status_code == 201
req_id = r.json()["id"]
for action, data in (("set-handover", {"handover_method": "HOME_VISIT", "note": "Van visit"}),
                     ("approve", {}),
                     ("receive", {"replacement_set_aside": True, "condition": "RESTOCKABLE"}),
                     ("complete", {"handover_evidence": "HOME_VISIT", "received_by_name": "Journey Parent"})):
    r = STAFF.post(f"/api/orders/exchange-queue/{req_id}/{action}/", data, format="json")
    step(f"11. staff exchange {action}", r, exchange_status=r.json().get("status"))
    CHECKS[f"exchange {action} 200"] = r.status_code == 200
final_view = parent_view("12. parent after exchange", order_id)

order = Order.objects.get(pk=order_id)
events = list(OrderStatusEvent.objects.filter(order=order).order_by("timestamp").values_list("status", flat=True))
movements = list(StockMovement.objects.filter(reference_order=order).order_by("created_at")
                 .values_list("variant__size", "quantity_change", "reason"))
summary = {
    "order_number": ORDER_NO, "status": order.status, "payment_status": order.payment_status,
    "events": events, "shipment": list(Shipment.objects.filter(order=order).values_list("article_number", flat=True)),
    "exchange": SizeExchangeRequest.objects.get(pk=req_id).status, "stock_movements": movements,
    "stock_start": start["stock"], "stock_end": stock(),
}
print(json.dumps(summary, default=str))
CHECKS["same order number at every step"] = all(r.get("order_number", ORDER_NO) == ORDER_NO for r in LOG)
CHECKS["events PLACED, PROCESSING, PACKED, DISPATCHED, DELIVERED"] = events == ["PLACED", "PROCESSING", "PACKED", "DISPATCHED", "DELIVERED"]
CHECKS["exchange completed"] = summary["exchange"] == "COMPLETED"
for name, ok in CHECKS.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
print(f"COD JOURNEY {ORDER_NO}: {sum(CHECKS.values())}/{len(CHECKS)} checks passed")
