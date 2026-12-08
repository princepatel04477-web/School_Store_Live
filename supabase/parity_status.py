"""Compare Supabase's staff status changes (supabase/store_status.sql) with Django's OrderViewSet.

Run inside a Django environment whose database has store_pay + store_checkout + store_orders + store_status:
    python manage.py shell -c "exec(open('/tmp/parity_status.py').read())"

Each scenario builds the same schools, users, stock and orders twice inside a transaction that is rolled
back, sends the same PATCH/PUT /api/orders/<id>/ or POST /api/orders/bulk-status/ to Django and to the
Supabase function as the same signed-in user, and compares the HTTP status, the JSON answer, each
order's status, status events, stock movements, stock balances, audit entries and the jobs queued after
commit. Ids and times are masked; known rows are named instead. The "Django" cases check that Supabase
hands the request over (status 0) instead of answering.
"""

import json
import re
import time
import uuid
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from common.models import AuditLog
from inventory.models import StockBalance, StockMovement
from inventory.services import india_stock_city
from orders import tasks as order_tasks
from orders.models import Order, OrderItem, OrderStatusEvent, PaymentReview
from orders.views import OrderViewSet
from schools.models import City, School, SchoolBranch, Student

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TS_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")
MISSING = "11111111-2222-4333-8444-555555555555"
LINK_RE = re.compile(r"\?key=([^&\"]+)&expires=(\d+)&signature=([0-9a-f]{64})")
PHOTO_KEY = "parity-photo-link-key"


class Rollback(Exception):
    pass


def fixture():
    tag = uuid.uuid4().hex[:6].upper()
    india = india_stock_city()
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    other_city = City.objects.create(name=f"Parity Other {tag}", code=f"PO{tag}", state="Gujarat", active=True)
    school = School.objects.create(name=f"Parity School {tag}", code=f"PS{tag}", city=city)
    other_school = School.objects.create(name=f"Parity Other School {tag}", code=f"PX{tag}", city=city)
    far_school = School.objects.create(name=f"Parity Far School {tag}", code=f"PF{tag}", city=other_city)
    branch = SchoolBranch.objects.create(school=school, city=city, name=f"Parity Branch {tag}")
    cat = Category.objects.create(name=f"Parity {tag}", slug=f"parity-{tag.lower()}")

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{tag.lower()}", role=role, phone="9800000000",
                                   first_name=name.title(), last_name="Tester", **kw)

    users = {
        "parent": user("parent", "PARENT"),
        "teacher": user("teacher", "TEACHER", school=school),
        "other_teacher": user("oteacher", "TEACHER", school=other_school),
        "all_teacher": user("allteacher", "TEACHER", school=other_school, all_schools_access=True),
        "branch_teacher": user("bteacher", "TEACHER", branch=branch),
        "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school),
        "other_sadmin": user("osadmin", "SCHOOL_ADMIN", school=other_school),
        "admin": user("admin", "ADMIN", city=city), "other_admin": user("oadmin", "ADMIN", city=other_city),
        "boss": user("boss", "BOSS"), "retailer": user("retail", "RETAILER"),
    }
    student = Student.objects.create(name="Parity Child", gr_number=f"GR{tag}", section="A", school=school,
                                     city=city, class_name="5", gender="MALE", parent=users["parent"])

    def variant(key, stock=10, city_stock=None):
        p = Product.objects.create(category=cat, name=f"Parity {key}", cost_price=Decimal("300.00"),
                                   selling_price=Decimal("450.00"), gender="unisex")
        v = ProductVariant.objects.create(product=p, size="32", sku=f"PAR-{key}-{tag}", active=True)
        StockBalance.objects.create(city=india, variant=v, stock_quantity=stock)
        if city_stock is not None:
            StockBalance.objects.create(city=city, variant=v, stock_quantity=city_stock)
        return v

    v = {"shirt": variant("SHIRT"), "tie": variant("TIE", stock=3), "belt": variant("BELT", stock=5, city_stock=2)}

    n = [0]

    def order(key, status="PLACED", method="COD", paid="PENDING", sch=None, cty=None, items=(("shirt", 2),),
              placed_stock=True, brn=None, upload=False, ftype="HOME_DELIVERY"):
        n[0] += 1
        o = Order.objects.create(
            order_number=f"ORD-PAR{tag}{n[0]:03d}", idempotency_key=f"parity-{key}-{tag}", placed_by=users["parent"],
            placed_by_role="PARENT", payer=users["parent"], parent=users["parent"], student=student,
            school=sch or school, city=cty or city, branch=brn, status=status, payment_method=method,
            payment_status=paid, subtotal=Decimal("900.00"), total=Decimal("900.00"), delivery_details={},
            fulfillment_type=ftype)
        # Order.save() copies the child's school and city; these orders stand for other children.
        Order.objects.filter(pk=o.pk).update(school=sch or school, city=cty or city, branch=brn)
        o.refresh_from_db()
        for vk, qty in items:
            OrderItem.objects.create(order=o, variant=v[vk], category=cat, quantity=qty,
                                     unit_price_snapshot=Decimal("450.00"), unit_cost_snapshot=Decimal("300.00"),
                                     customisation_data={"photo": f"customisations/{tag}.jpg"} if upload else {})
            if placed_stock:
                StockMovement.objects.create(variant=v[vk], city=india, school=o.school, quantity_change=-qty,
                                             reason="ORDER_PLACED", reference_order=o, created_by=users["parent"])
        OrderStatusEvent.objects.create(order=o, status=status, changed_by=users["parent"], note="Order placed.")
        return o

    orders = {
        "placed": order("placed", items=(("shirt", 2), ("tie", 1))),
        "placed2": order("placed2", items=(("shirt", 1),)),
        "pending": order("pending", status="PENDING"),
        "online_unpaid": order("onl_unpaid", method="ONLINE"),
        "online_paid": order("onl_paid", method="ONLINE", paid="PAID"),
        "online_review": order("onl_review", method="ONLINE", paid="PAID"),
        "confirmed": order("confirmed", status="CONFIRMED"),
        "packed": order("packed", status="PACKED"),
        "dispatched": order("dispatched", status="DISPATCHED"),
        "shipped": order("shipped", status="SHIPPED"),
        "delivered": order("delivered", status="DELIVERED"),
        "cancelled": order("cancelled", status="CANCELLED"),
        "returned": order("returned", status="RETURNED"),
        "no_movement": order("nomove", items=(("belt", 2),), placed_stock=False),
        "other_school": order("oschool", sch=other_school),
        "far": order("far", sch=far_school, cty=other_city),
        "branch": order("branch", brn=branch),
        "upload": order("upload", upload=True),
        "packed_pickup": order("packed_pickup", status="PACKED", ftype="SCHOOL_PICKUP"),
        "processing": order("processing", status="PROCESSING"),
        "cod_refunded": order("cod_refunded", paid="REFUNDED"),
        "online_refunded": order("onl_refunded", method="ONLINE", paid="REFUNDED"),
    }
    PaymentReview.objects.create(order=orders["online_review"], reason="AMOUNT_MISMATCH", payment_id=f"pay_{tag}")

    names = {str(u.id): f"<user:{k}>" for k, u in users.items()}
    names.update({str(o.id): f"<order:{k}>" for k, o in orders.items()})
    names.update({str(x.id): f"<variant:{k}>" for k, x in v.items()})
    names.update({str(student.id): "<student>", str(school.id): "<school>", str(other_school.id): "<other_school>",
                  str(far_school.id): "<far_school>", str(branch.id): "<branch>", str(city.id): "<city>",
                  str(other_city.id): "<other_city>", str(india.id): "<india>", str(cat.id): "<category>"})
    for x in v.values():
        names[str(x.product_id)] = f"<product:{x.sku}>"
    names[tag] = "<tag>"
    names[tag.lower()] = "<tag>"  # inside usernames
    return {"users": users, "orders": orders, "v": v, "names": names, "tag": tag}


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    text = LINK_RE.sub(lambda m: f"?key={m.group(1)}&expires=<expires>&signature=<signature>", text)
    for k, nm in names.items():
        text = text.replace(k, nm)
    text = UUID_RE.sub("<id>", text)
    return json.loads(TS_RE.sub("<time>", text))


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


def fill(fx, x):
    """"@placed" -> that order's id, "@missing" -> an id no order has."""
    if isinstance(x, dict):
        return {k: fill(fx, val) for k, val in x.items()}
    if isinstance(x, list):
        return [fill(fx, val) for val in x]
    if isinstance(x, str) and x.startswith("@"):
        if x == "@missing":
            return MISSING
        if x.startswith("@UP:"):
            return str(fx["orders"][x[4:]].id).upper()
        return str(fx["orders"][x[1:]].id)
    return x


def written(fx):
    names = fx["names"]
    ids = [o.id for o in fx["orders"].values()]

    def rows(qs):
        return sorted(norm([list(r) for r in qs], names), key=lambda r: json.dumps(r, sort_keys=True))

    return {
        "status": norm({str(i): s for i, s in Order.objects.filter(id__in=ids).values_list("id", "status")}, names),
        "events": rows(OrderStatusEvent.objects.filter(order_id__in=ids)
                       .values_list("order_id", "status", "note", "changed_by_id")),
        "movements": rows(StockMovement.objects.filter(reference_order_id__in=ids)
                          .values_list("reference_order_id", "variant_id", "city_id", "school_id",
                                       "quantity_change", "reason", "created_by_id")),
        "stock": rows(StockBalance.objects.filter(variant_id__in=[x.id for x in fx["v"].values()])
                      .values_list("city_id", "variant_id", "stock_quantity")),
        "audit": rows(AuditLog.objects.filter(target_id__in=[str(i) for i in ids])
                      .values_list("action", "actor_id", "actor_username", "target_type", "target_id", "details")),
    }


def run(kind, as_user, target, data, engine, method="patch", links=True):
    out = {}
    try:
        with transaction.atomic():
            fx = fixture()
            before = written(fx)
            user = fx["users"][as_user]
            body = fill(fx, data)
            jobs = []
            if engine == "django":
                with override_settings(PHOTO_LINK_KEY=PHOTO_KEY), \
                     mock.patch.object(order_tasks.refresh_order_summary, "delay",
                                       lambda oid: jobs.append(("refresh_order_summary", str(oid), None))), \
                     mock.patch.object(order_tasks.send_order_status_push, "delay",
                                       lambda oid, s: jobs.append(("send_order_status_push", str(oid), s))):
                    factory = APIRequestFactory()
                    if kind == "one":
                        pk = fill(fx, target)
                        req = getattr(factory, method)(f"/api/orders/{pk}/", body, format="json")
                        force_authenticate(req, user=user)
                        res = OrderViewSet.as_view({"patch": "partial_update", "put": "update"})(req, pk=pk)
                    else:
                        req = factory.post("/api/orders/bulk-status/", body, format="json")
                        force_authenticate(req, user=user)
                        res = OrderViewSet.as_view({"post": "bulk_status"})(req)
                    res.render()
                    answer = (res.status_code, json.loads(res.content or b"{}"))
                    for entry in list(connection.run_on_commit):
                        entry[1]()
                    connection.run_on_commit.clear()
            else:
                with connection.cursor() as cur:
                    cur.execute("select coalesce(max(id), 0) from store_pay.outbox")
                    last_job = cur.fetchone()[0]
                    cur.execute("delete from store_pay.config where key in ('photo_link_key', 'photo_link_path')")
                    if links:
                        cur.execute("insert into store_pay.config (key, value) values ('photo_link_key', %s), "
                                    "('photo_link_path', %s)", [PHOTO_KEY, reverse("local-storage-download")])
                    cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
                    if kind == "one":
                        cur.execute("select store_pay.order_set_status(%s, %s::jsonb)",
                                    [fill(fx, target).lower(), json.dumps(body)])
                    else:
                        cur.execute("select store_pay.order_bulk_status(%s::jsonb)", [json.dumps(body)])
                    r = cur.fetchone()[0]
                    r = r if isinstance(r, dict) else json.loads(r)
                    answer = (r["status"], r["body"])
                    cur.execute("select kind, order_id, data from store_pay.outbox where id > %s order by id", [last_job])
                    for jk, joid, jdata in cur.fetchall():
                        jdata = jdata if isinstance(jdata, dict) else json.loads(jdata or "{}")
                        jobs.append((jk, str(joid), jdata.get("status")))
            body_out = norm(answer[1], fx["names"])
            if kind == "bulk" and isinstance(answer[1], dict) and "skipped_ids" in answer[1]:
                for k in ("order_ids", "skipped_ids"):
                    raw = answer[1][k]
                    body_out[k + "_sorted"] = raw == sorted(raw)
                    body_out[k] = sorted(body_out[k])
            after = written(fx)
            out = {"answer": [answer[0], body_out],
                   "jobs": sorted(norm(jobs, fx["names"]), key=json.dumps), **after,
                   "unchanged": {k: after[k] == before[k] for k in after}}
            raise Rollback
    except Rollback:
        pass
    return out


ONE = lambda who, target, data, method="patch": ("one", who, target, data, method)  # noqa: E731
BULK = lambda who, data: ("bulk", who, None, data, "post")  # noqa: E731

CASES = {
    "boss confirms": ONE("boss", "@placed", {"status": "CONFIRMED"}),
    "boss confirms by PUT": ONE("boss", "@placed", {"status": "CONFIRMED"}, "put"),
    "boss cancels, note trimmed, stock back": ONE("boss", "@placed", {"status": "CANCELLED", "note": "  Out of stock  "}),
    "admin cancels, no placed movement": ONE("admin", "@no_movement", {"status": "CANCELLED"}),
    "school admin packs": ONE("school_admin", "@placed", {"status": "PACKED", "note": None}),
    "pending to processing": ONE("boss", "@pending", {"status": "PROCESSING"}),
    "parent refused": ONE("parent", "@placed", {"status": "CANCELLED"}),
    "parent refused, unknown order": ONE("parent", "@missing", {"status": "CANCELLED"}),
    "teacher refused": ONE("teacher", "@placed", {"status": "CONFIRMED"}),
    "all-schools teacher refused": ONE("all_teacher", "@placed", {"status": "CONFIRMED"}),
    "unknown status": ONE("boss", "@placed", {"status": "FOO"}),
    "no status": ONE("boss", "@placed", {}),
    "null status": ONE("boss", "@placed", {"status": None}),
    "empty status": ONE("boss", "@placed", {"status": ""}),
    "lower-case status": ONE("boss", "@placed", {"status": "confirmed"}),
    "unpaid online cannot confirm": ONE("boss", "@online_unpaid", {"status": "CONFIRMED"}),
    "unpaid online can cancel": ONE("boss", "@online_unpaid", {"status": "CANCELLED"}),
    "paid online confirms": ONE("admin", "@online_paid", {"status": "CONFIRMED"}),
    "open review blocks packing": ONE("boss", "@online_review", {"status": "PACKED"}),
    "open review allows cancel": ONE("boss", "@online_review", {"status": "CANCELLED"}),
    "confirmed to placed": ONE("boss", "@confirmed", {"status": "PLACED"}),
    "packed to dispatched": ONE("boss", "@packed", {"status": "DISPATCHED"}),
    "packed to delivered": ONE("boss", "@packed", {"status": "DELIVERED"}),
    "dispatched delivered": ONE("boss", "@dispatched", {"status": "DELIVERED"}),
    "shipped returned": ONE("boss", "@shipped", {"status": "RETURNED"}),
    "delivered returned": ONE("school_admin", "@delivered", {"status": "RETURNED"}),
    "delivered to packed": ONE("boss", "@delivered", {"status": "PACKED"}),
    "cancelled is final": ONE("boss", "@cancelled", {"status": "CONFIRMED"}),
    "returned is final": ONE("boss", "@returned", {"status": "REFUNDED"}),
    "same status": ONE("boss", "@placed", {"status": "PLACED"}),
    "boss on another city": ONE("boss", "@far", {"status": "CONFIRMED"}),
    "branch order, school admin": ONE("school_admin", "@branch", {"status": "CONFIRMED"}),
    "order with an uploaded photo": ONE("boss", "@upload", {"status": "CONFIRMED"}),

    "bulk boss confirms a mix": BULK("boss", {"order_ids": ["@placed", "@packed", "@online_unpaid", "@far", "@missing",
                                                            "@placed2"], "status": "CONFIRMED"}),
    "bulk admin, other city unseen": BULK("admin", {"order_ids": ["@placed", "@far", "@online_review", "@cancelled"],
                                                     "status": "CONFIRMED", "note": "Batch"}),
    "bulk cancel adds stock up": BULK("boss", {"order_ids": ["@placed", "@placed2", "@no_movement", "@delivered"],
                                               "status": "CANCELLED", "note": " Closed "}),
    "bulk school admin": BULK("school_admin", {"order_ids": ["@placed", "@other_school", "@pending"],
                                               "status": "PACKED"}),
    "bulk one visible cannot move": BULK("school_admin", {"order_ids": ["@delivered", "@far"], "status": "PACKED"}),
    "bulk one visible moves": BULK("boss", {"order_ids": ["@placed"], "status": "CONFIRMED"}),
    "bulk duplicates": BULK("boss", {"order_ids": ["@placed", "@placed", "@packed"], "status": "CANCELLED"}),
    "bulk none visible": BULK("other_sadmin", {"order_ids": ["@placed", "@missing"], "status": "CONFIRMED"}),
    "bulk nothing moves": BULK("boss", {"order_ids": ["@cancelled", "@returned"], "status": "CONFIRMED"}),
    "bulk no ids": BULK("boss", {"status": "CONFIRMED"}),
    "bulk empty ids": BULK("boss", {"order_ids": [], "status": "CONFIRMED"}),
    "bulk ids not a list": BULK("boss", {"order_ids": "@placed", "status": "CONFIRMED"}),
    "bulk too many": BULK("boss", {"order_ids": [str(uuid.UUID(int=i)) for i in range(501)], "status": "CONFIRMED"}),
    "bulk parent refused": BULK("parent", {"order_ids": ["@placed"], "status": "CONFIRMED"}),
    "bulk teacher refused": BULK("teacher", {"order_ids": ["@placed"], "status": "CONFIRMED"}),
    "bulk bad status": BULK("boss", {"order_ids": ["@placed"], "status": "NOPE"}),
    "bulk no status": BULK("admin", {"order_ids": ["@placed"]}),

    # Fulfilment statuses (orders/fulfilment.py MANAGED_STATUSES) only move through /api/fulfilment/.
    "boss cannot set processing": ONE("boss", "@confirmed", {"status": "PROCESSING"}),
    "admin cannot set packed": ONE("admin", "@processing", {"status": "PACKED"}),
    "boss cannot set dispatched by PUT": ONE("boss", "@packed", {"status": "DISPATCHED"}, "put"),
    "pickup packed cannot be delivered here": ONE("boss", "@packed_pickup", {"status": "DELIVERED"}),
    "home packed to delivered reason": ONE("boss", "@packed", {"status": "DELIVERED"}),
    "illegal move keeps its own reason": ONE("boss", "@cancelled", {"status": "PACKED"}),
    "processing can still cancel": ONE("admin", "@processing", {"status": "CANCELLED"}),
    "dispatched can be returned": ONE("boss", "@dispatched", {"status": "RETURNED"}),
    "refunded COD cannot confirm": ONE("boss", "@cod_refunded", {"status": "CONFIRMED"}),
    "refunded online cannot confirm": ONE("boss", "@online_refunded", {"status": "CONFIRMED"}),
    "refunded COD can cancel": ONE("boss", "@cod_refunded", {"status": "CANCELLED"}),
    "bulk mixed refused for packed": BULK("boss", {"order_ids": ["@placed", "@confirmed", "@processing", "@packed",
                                                                "@delivered", "@far"], "status": "PACKED"}),
    "bulk mixed refused for delivered": BULK("admin", {"order_ids": ["@dispatched", "@shipped", "@packed_pickup",
                                                                    "@placed"], "status": "DELIVERED"}),
    "bulk refused for processing, none movable": BULK("boss", {"order_ids": ["@cancelled", "@returned"],
                                                               "status": "PROCESSING"}),
    "bulk refused for dispatched, none visible": BULK("other_sadmin", {"order_ids": ["@packed"], "status": "DISPATCHED"}),
    "bulk one visible managed": BULK("school_admin", {"order_ids": ["@confirmed", "@far"], "status": "PROCESSING"}),
    "bulk mixed unmanaged moves the movable": BULK("boss", {"order_ids": ["@placed", "@processing", "@dispatched",
                                                                         "@cod_refunded", "@cancelled"],
                                                            "status": "CANCELLED"}),
    "bulk mixed returned": BULK("boss", {"order_ids": ["@dispatched", "@shipped", "@delivered", "@placed"],
                                         "status": "RETURNED"}),
}

# A refused request must leave every order's status and history exactly as it was.
REFUSED_UNCHANGED = [name for name in CASES if "cannot" in name or "refused" in name
                     or name in ("home packed to delivered reason", "illegal move keeps its own reason")]

TO_DJANGO = {
    "other city admin": ONE("other_admin", "@placed", {"status": "CONFIRMED"}),
    "other school teacher": ONE("other_teacher", "@placed", {"status": "CONFIRMED"}),
    "other school admin": ONE("other_sadmin", "@placed", {"status": "CONFIRMED"}),
    "branch teacher, no school": ONE("branch_teacher", "@branch", {"status": "CONFIRMED"}),
    "unknown order": ONE("boss", "@missing", {"status": "CONFIRMED"}),
    "retailer": ONE("retailer", "@placed", {"status": "CONFIRMED"}),
    "status a number": ONE("boss", "@placed", {"status": 5}),
    "note a number": ONE("boss", "@placed", {"status": "CONFIRMED", "note": 7}),
    "bulk id not a uuid": BULK("boss", {"order_ids": ["@placed", "abc"], "status": "CONFIRMED"}),
    "bulk upper-case id": BULK("parent", {"order_ids": ["@UP:placed"], "status": "CONFIRMED"}),
    "bulk id a number": BULK("boss", {"order_ids": [5], "status": "CONFIRMED"}),
    "bulk status a list": BULK("admin", {"order_ids": ["@placed"], "status": ["CONFIRMED"]}),
}

ok = bad = 0
for name, (kind, who, target, data, method) in CASES.items():
    dj = run(kind, who, target, data, "django", method)
    sb = run(kind, who, target, data, "supabase", method)
    if dj == sb:
        ok += 1
    else:
        bad += 1
        print(f"DIFF {name}")
        for key in dj:
            if dj.get(key) != sb.get(key):
                print(f"  {key}:\n    django   {json.dumps(dj.get(key), sort_keys=True)[:1500]}\n"
                      f"    supabase {json.dumps(sb.get(key), sort_keys=True)[:1500]}")
    if name in REFUSED_UNCHANGED:
        for engine, res in (("django", dj), ("supabase", sb)):
            moved = res["answer"][0] not in (400, 403) or not all(res["unchanged"].values())
            if moved:
                bad += 1
                print(f"REFUSAL CHANGED DATA {name} ({engine}): {res['answer'][0]} {res['unchanged']}")
print(f"status parity: {ok}/{len(CASES)} match")
print(f"refusals that left status, history, stock and audit untouched: {len(REFUSED_UNCHANGED)} cases checked")

handed = 0
TO_DJANGO["photo link key not copied yet"] = ONE("boss", "@upload", {"status": "CONFIRMED"})
for name, (kind, who, target, data, method) in TO_DJANGO.items():
    sb = run(kind, who, target, data, "supabase", method, links=not name.startswith("photo link"))
    dj = run(kind, who, target, data, "django", method) if sb["answer"][0] != 0 else None
    if sb["answer"][0] == 0 and sb["jobs"] == [] and sb["audit"] == []:
        handed += 1
    else:
        print(f"NOT HANDED OVER {name}: {sb['answer']} (django {dj and dj['answer']})")
print(f"handed to Django: {handed}/{len(TO_DJANGO)}")
