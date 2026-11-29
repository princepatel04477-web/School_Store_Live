"""Compare Supabase's quote and place-order (supabase/store_orders.sql) with Django's OrderViewSet,
including orders with a child's measurement (size suggestions from catalog/sizing.py) and with
customisation (text, choices and uploaded photos: signed download links and the image job).
Photo links are compared with their expiry and signature masked; every signature is checked separately.

Run inside a Django environment whose database has store_pay + store_checkout + store_orders (the test copy):
    python manage.py shell -c "exec(open('/tmp/parity_orders.py').read())"

Each scenario builds the same school, products, stock, users and child twice inside a transaction that is
rolled back, sends the same request to Django and to the Supabase function as the same signed-in user,
and compares the HTTP status, the JSON answer, every row written (order, lines, stock, stock movements,
status events) and the jobs queued after commit. Ids, order numbers and times are masked; known rows
(users, the child, the school, products) are named instead, so a wrong parent or payer still shows up.
The "Django" cases check that Supabase hands the request over (status 0) instead of answering.
"""

import json
import re
import time
import uuid
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from catalog.models import Category, Product, ProductCityPrice, ProductVariant, SizeChartRow
from inventory.models import StockBalance, StockMovement
from inventory.services import india_stock_city
import hashlib
import hmac
from urllib.parse import unquote_plus

from django.conf import settings
from django.urls import reverse

from orders import image_tasks
from orders import tasks as order_tasks
from orders.models import Order, OrderItem, OrderStatusEvent
from orders.views import OrderViewSet
from schools.models import City, Grade, School, Student, StudentMeasurement

KEY_ID, KEY_SECRET, HOOK_SECRET = "rzp_test_parity", "parity-key-secret", "parity-hook-secret"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TS_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")
ORD_RE = re.compile(r"ORD-[0-9A-F]{16}")
LINK_RE = re.compile(r"\?key=([^&\"]+)&expires=(\d+)&signature=([0-9a-f]{64})")
PHOTO_KEY = "parity-photo-link-key"


class Rollback(Exception):
    pass


def fixture(spec):
    tag = uuid.uuid4().hex[:6].upper()
    names = {}
    india = india_stock_city()
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    other_city = City.objects.create(name=f"Parity Other {tag}", code=f"PO{tag}", state="Gujarat", active=True)
    school = School.objects.create(name=f"Parity School {tag}", code=f"PS{tag}", city=city,
                                   home_delivery_enabled=spec.get("home", True),
                                   school_pickup_enabled=spec.get("pickup", False))
    other_school = School.objects.create(name=f"Parity Other School {tag}", code=f"PX{tag}", city=city)
    cat = Category.objects.create(name=f"Parity {tag}", slug=f"parity-{tag.lower()}")
    class5, class7 = Grade.objects.get(name="Class 5"), Grade.objects.get(name="Class 7")

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{tag.lower()}", role=role, phone="9800000000",
                                   first_name=name.title(), last_name="Tester", **kw)

    users = {
        "parent": user("parent", "PARENT"), "other_parent": user("other", "PARENT"),
        "teacher": user("teacher", "TEACHER", school=school), "other_teacher": user("oteacher", "TEACHER", school=other_school),
        "all_teacher": user("allteacher", "TEACHER", school=other_school, all_schools_access=True),
        "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school),
        "admin": user("admin", "ADMIN", city=city), "other_admin": user("oadmin", "ADMIN", city=other_city),
        "boss": user("boss", "BOSS"), "retailer": user("retail", "RETAILER"),
    }
    kid = spec.get("kid", {})
    student = Student.objects.create(
        name="Parity Child", gr_number=f"GR{tag}", section="A", school=school, city=city,
        grade=None if kid.get("no_grade") else class5, class_name=kid.get("class", ""),
        gender=kid.get("gender", "MALE"), parent=users["parent"])

    def product(key, price="450.00", **kw):
        p = Product.objects.create(category=cat, name=f"Parity {key}", cost_price=Decimal("300.00"),
                                   selling_price=Decimal(price), gender=kw.pop("gender", "unisex"),
                                   needs_review=kw.pop("needs_review", False), **kw)
        return p

    def variant(p, key, stock=10, active=True):
        v = ProductVariant.objects.create(product=p, size="32", sku=f"PAR-{key}-{tag}", active=active)
        if stock is not None:
            StockBalance.objects.create(city=india, variant=v, stock_quantity=stock)
        return v

    p_plain = product("plain")
    p_boy = product("boy", gender="boy", price="520.00")
    ProductCityPrice.objects.create(product=p_boy, city=city, selling_price=Decimal("399.50"),
                                    cost_price=Decimal("250.00"), active=True)
    p_girl = product("girl", gender="girl")
    p_review = product("review", needs_review=True)
    p_school = product("otherschool", school=other_school)
    p_grades = product("class7only")
    p_grades.grades.add(class7)
    p_from = product("from6", class_from=6)
    p_to = product("upto4", class_to=4)
    p_custom = product("custom", customisation_schema=[{"key": "name", "label": "Name", "type": "text", "required": True}])
    v = {
        "plain": variant(p_plain, "PLAIN"), "boy": variant(p_boy, "BOY"), "girl": variant(p_girl, "GIRL"),
        "review": variant(p_review, "REV"), "otherschool": variant(p_school, "OS"), "class7only": variant(p_grades, "G7"),
        "from6": variant(p_from, "F6"), "upto4": variant(p_to, "T4"), "custom": variant(p_custom, "CUS"),
        "inactive": variant(p_plain, "OFF", active=False), "nostock": variant(p_plain, "NOS", stock=None),
        "last1": variant(p_plain, "ONE", stock=1),
    }
    schemas = {
        "house": {"fields": [{"key": "house_badge", "type": "select", "label": "House Colour",
                              "options": ["Red", "Blue", "Green", "Yellow"], "required": False}]},
        "idcard": [{"key": "photo", "type": "image", "label": "Photo", "required": False},
                   {"key": "name", "type": "text", "label": "Name", "required": True, "max_length": 10},
                   {"key": "klass", "type": "text", "label": "Class", "required": True},
                   {"key": "blood", "type": "select", "options": ["A+", "B+", "O+"], "required": True},
                   {"key": "note", "label": "Note", "required": False}],
        "numbers": [{"key": "copies", "type": "select", "options": [1, 2, 3]}],
        "quoted": [{"key": "team", "type": "select", "options": ["O'Neil", "Kapoor"]}],
        "dictreq": {"required": True, "fields": []},
        "jsonschema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        "nokey": [{"label": "Name", "required": True}],
        "textlen": [{"key": "name", "type": "text", "max_length": "10"}],
        "dupkey": [{"key": "name", "type": "select", "options": ["A"]}, {"key": "name", "type": "text", "max_length": 3}],
    }
    for key, schema in schemas.items():
        cp = product(f"c-{key}", customisation_schema=schema)
        v[f"c_{key}"] = variant(cp, f"C{key.upper()}")
        names[str(cp.id)] = f"<product:{cp.name}>"
    p_sized = product("sized", price="600.00")
    chart = [("26", 100, 115, 20, (25, 28)), ("28", 115, 125, 26, (28, 31)), ("30", 122, 132, 30, (30, 33)),
             ("32", 135, 145, 36, (33, 36)), ("34", 145, 155, 42, None)]
    for size, hmin, hmax, wmax, sh in chart:
        sv = ProductVariant.objects.create(product=p_sized, size=size, sku=f"PAR-S{size}-{tag}", active=True)
        StockBalance.objects.create(city=india, variant=sv, stock_quantity=10)
        SizeChartRow.objects.create(variant=sv, height_cm_min=hmin, height_cm_max=hmax, weight_kg_min=10,
                                    weight_kg_max=wmax, shoulder_cm_min=sh[0] if sh else None,
                                    shoulder_cm_max=sh[1] if sh else None)
        v[f"s{size}"] = sv
    # an inactive size whose chart row must be ignored
    off = ProductVariant.objects.create(product=p_sized, size="29", sku=f"PAR-S29-{tag}", active=False)
    SizeChartRow.objects.create(variant=off, height_cm_min=126, height_cm_max=128, weight_kg_max=99)
    if spec.get("measured"):
        StudentMeasurement.objects.create(student=student, measured_by=users["parent"], measured_by_role="PARENT",
                                          **spec["measured"])
    dup = Order.objects.create(
        order_number=f"ORD-PARITYDUP{tag}", idempotency_key=f"parity-dup-{tag}", placed_by=users["parent"],
        placed_by_role="PARENT", payer=users["parent"], parent=users["parent"], student=student, school=school,
        city=city, subtotal=Decimal("450.00"), total=Decimal("450.00"), payment_method="COD", delivery_details={})
    names.update({str(u.id): f"<user:{k}>" for k, u in users.items()})
    names.update({str(student.id): "<student>", str(school.id): "<school>", str(other_school.id): "<other_school>",
                  str(city.id): "<city>", str(india.id): "<india>", str(dup.id): "<dup_order>", str(cat.id): "<category>"})
    names.update({str(x.id): f"<variant:{k}>" for k, x in v.items()})
    for p in (p_plain, p_boy, p_girl, p_review, p_school, p_grades, p_from, p_to, p_custom, p_sized):
        names[str(p.id)] = f"<product:{p.name}>"
    names[tag] = "<tag>"  # the run's label inside names, codes and SKUs (after the ids)
    return {"users": users, "student": student, "v": v, "tag": tag, "names": names, "dup": dup}


def links_ok(value):
    """Every photo link in the answer is signed for its key and expires in about 15 minutes."""
    now = int(time.time())
    keys = {PHOTO_KEY.encode(), settings.SECRET_KEY.encode()}
    for key, expires, sig in LINK_RE.findall(json.dumps(value)):
        payload = f"get:{unquote_plus(key)}:{expires}".encode()
        if not any(hmac.compare_digest(sig, hmac.new(k, payload, hashlib.sha256).hexdigest()) for k in keys):
            return False
        if not 880 <= int(expires) - now <= 905:
            return False
    return True


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    text = LINK_RE.sub(lambda m: f"?key={m.group(1)}&expires=<expires>&signature=<signature>", text)
    for k, n in names.items():
        text = text.replace(k, n)
    text = UUID_RE.sub("<id>", text)
    text = TS_RE.sub("<time>", text)
    return json.loads(ORD_RE.sub("<order>", text))


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


def body_for(fx, data):
    """Fill the request: "@plain" -> that variant's id, "@student" -> the child, "@dup" -> the old key."""
    def fill(x):
        if isinstance(x, dict):
            return {k: fill(val) for k, val in x.items()}
        if isinstance(x, list):
            return [fill(val) for val in x]
        if isinstance(x, str) and x.startswith("@"):
            if x == "@student":
                return str(fx["student"].id)
            if x == "@dup":
                return fx["dup"].idempotency_key
            if x == "@newkey":
                return f"parity-key-{fx['tag']}"
            return str(fx["v"][x[1:]].id)
        return x
    return fill(data)


def written(fx, before):
    names = fx["names"]
    new = Order.objects.exclude(pk__in=before).order_by("created_at")
    orders = []
    for o in new:
        orders.append({
            "order": norm({f: getattr(o, f) for f in (
                "idempotency_key", "placed_by_id", "payer_id", "placed_by_role", "student_id", "student_class",
                "parent_id", "school_id", "branch_id", "city_id", "status", "subtotal", "total", "payment_status",
                "fulfillment_type", "payment_method", "cancel_reason", "razorpay_order_id", "delivery_details")}, names),
            "order_number_ok": bool(re.fullmatch(r"ORD-[0-9A-F]{16}", o.order_number)),
            "hold_minutes": round((o.hold_expires_at - o.created_at).total_seconds() / 60) if o.hold_expires_at else None,
            "items": sorted(norm(list(OrderItem.objects.filter(order=o).values(
                "variant_id", "category_id", "quantity", "unit_price_snapshot", "unit_cost_snapshot",
                "customisation_data", "fit_source", "chosen_size", "recommended_size", "fit_shoulder_edited",
                "fit_height_cm", "fit_weight_kg", "fit_shoulder_cm", "fit_shoulder_confidence", "fit_model_version",
                "recommended_alt_size", "recommendation_status")), names),
                key=json.dumps),
            "movements": sorted(norm(list(StockMovement.objects.filter(reference_order=o).values(
                "variant_id", "city_id", "school_id", "quantity_change", "reason", "created_by_id")), names), key=json.dumps),
            "events": norm(list(OrderStatusEvent.objects.filter(order=o).values("status", "note", "changed_by_id")), names),
        })
    stock = norm({str(k): q for k, q in StockBalance.objects.filter(variant_id__in=[x.id for x in fx["v"].values()])
                  .values_list("variant_id", "stock_quantity")}, names)
    measurements = norm(list(StudentMeasurement.objects.filter(student=fx["student"]).order_by("measured_at").values(
        "height_cm", "weight_kg", "shoulder_cm", "shoulder_confidence", "source", "shoulder_edited",
        "measured_by_id", "measured_by_role", "school_id", "city_id", "parent_id")), names)
    return {"orders": orders, "stock": stock, "measurements": measurements}


def run(spec, kind, as_user, data, engine, header=None, repeat=1, usable=True, shoulder=False, links=True):
    out = {}
    try:
        with transaction.atomic():
            fx = fixture(spec)
            user = fx["users"][as_user]
            body = body_for(fx, data)
            before = list(Order.objects.values_list("pk", flat=True))
            answers, jobs = [], []
            keys = (KEY_ID, KEY_SECRET, HOOK_SECRET) if usable else ("", "", "")
            for _ in range(repeat):
                if engine == "django":
                    with override_settings(RAZORPAY_KEY_ID=keys[0], RAZORPAY_KEY_SECRET=keys[1],
                                           RAZORPAY_WEBHOOK_SECRET=keys[2], DEBUG=False,
                                           FIT_USE_SHOULDER=bool(shoulder), FIT_SHOULDER_MIN_CONFIDENCE=0.6,
                                           PHOTO_LINK_KEY=PHOTO_KEY), \
                         mock.patch.object(image_tasks.process_customisation_image, "delay",
                                           lambda item_id, key: jobs.append(("process_customisation_image", key))), \
                         mock.patch.object(order_tasks.send_order_confirmation, "delay",
                                           lambda oid: jobs.append(("send_order_confirmation", None))), \
                         mock.patch.object(order_tasks.refresh_order_summary, "delay",
                                           lambda oid: jobs.append(("refresh_order_summary", None))), \
                         mock.patch.object(order_tasks.release_expired_reservation, "apply_async",
                                           lambda args, countdown: jobs.append(("release_expired_reservation", countdown))):
                        path = "/api/orders/quote/" if kind == "quote" else "/api/orders/"
                        extra = {"HTTP_IDEMPOTENCY_KEY": body_for(fx, header)} if header else {}
                        req = APIRequestFactory().post(path, body, format="json", **extra)
                        force_authenticate(req, user=user)
                        view = OrderViewSet.as_view({"post": "quote" if kind == "quote" else "create"})
                        res = view(req)
                        res.render()
                        answers.append((res.status_code, json.loads(res.content or b"{}")))
                        for entry in list(connection.run_on_commit):
                            entry[1]()
                        connection.run_on_commit.clear()
                else:
                    with connection.cursor() as cur:
                        cur.execute("select coalesce(max(id), 0) from store_pay.outbox")
                        last_job = cur.fetchone()[0]
                        for k, val in zip(("razorpay_key_id", "razorpay_key_secret", "razorpay_webhook_secret"), keys):
                            cur.execute("delete from store_pay.config where key = %s", [k])
                            if val:
                                cur.execute("insert into store_pay.config (key, value) values (%s, %s)", [k, val])
                        cur.execute("delete from store_pay.config where key in ('fit_use_shoulder', "
                                    "'fit_shoulder_min_confidence')")
                        cur.execute("delete from store_pay.config where key in ('photo_link_key', 'photo_link_path')")
                        if links:  # False: Django has not copied the photo link key yet
                            cur.execute("insert into store_pay.config (key, value) values ('photo_link_key', %s), "
                                        "('photo_link_path', %s)", [PHOTO_KEY, reverse("local-storage-download")])
                        if shoulder is not None:  # None: Django has not copied the setting yet
                            cur.execute("insert into store_pay.config (key, value) values ('fit_use_shoulder', %s), "
                                        "('fit_shoulder_min_confidence', '0.6')", ["1" if shoulder else "0"])
                        cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
                        if kind == "quote":
                            cur.execute("select store_pay.order_quote(%s::jsonb)", [json.dumps(body)])
                        else:
                            cur.execute("select store_pay.order_create(%s::jsonb, %s)",
                                        [json.dumps(body), body_for(fx, header) if header else ""])
                        r = cur.fetchone()[0]
                        r = r if isinstance(r, dict) else json.loads(r)
                        answers.append((r["status"], r["body"]))
                        cur.execute("select kind, order_id, data from store_pay.outbox where id > %s order by id", [last_job])
                        for jk, joid, jdata in cur.fetchall():
                            jdata = jdata if isinstance(jdata, dict) else json.loads(jdata or "{}")
                            if jk == "process_customisation_image":
                                jobs.append((jk, jdata["key"]))
                                continue
                            if jk == "release_expired_reservation":
                                o = Order.objects.get(pk=joid)
                                from django.utils.dateparse import parse_datetime
                                due = round((parse_datetime(jdata["run_at"]) - o.created_at).total_seconds())
                                jobs.append((jk, due))
                            else:
                                jobs.append((jk, None))
            out = {"answers": [(s, norm(b, fx["names"])) for s, b in answers], "jobs": sorted(jobs, key=str),
                   "links_ok": all(links_ok(b) for _, b in answers),
                   **written(fx, before)}
            raise Rollback
    except Rollback:
        pass
    return out


I = lambda key, qty=1, **kw: {"variant": f"@{key}", "quantity": qty, **kw}  # noqa: E731
HOME = {"recipient_name": "Asha", "phone": "9800000001", "address": "1 Lane", "city": "Surat", "state": "Gujarat",
        "pincode": "395001"}


def order(*items, **kw):
    return {"idempotency_key": "@newkey", "student": "@student", "fulfillment_type": "HOME_DELIVERY",
            "payment_method": "ONLINE", "delivery_details": HOME, "items": list(items), **kw}


def quote(*items, **kw):
    return {"student": "@student", "fulfillment_type": "HOME_DELIVERY", "items": list(items), **kw}


# name: (fixture spec, "quote"/"create", as user, body, options)
CASES = {
    "quote: one line": ({}, "quote", "parent", quote(I("plain", 2)), {}),
    "quote: city price and repeated lines": ({}, "quote", "parent", quote(I("plain"), I("boy", 2), I("plain", 3)), {}),
    "quote: no online payment configured": ({}, "quote", "parent", quote(I("plain")), {"usable": False}),
    "quote: pickup not offered": ({}, "quote", "parent", quote(I("plain"), fulfillment_type="SCHOOL_PICKUP"), {}),
    "quote: home delivery not offered": ({"home": False, "pickup": True}, "quote", "parent", quote(I("plain")), {}),
    "quote: defaults (no fulfillment, no payment)": ({}, "quote", "parent", {"student": "@student", "items": [I("plain")]}, {}),
    "quote: girl product for a boy": ({}, "quote", "parent", quote(I("girl")), {}),
    "quote: girl child, girl product": ({"kid": {"gender": "FEMALE"}}, "quote", "parent", quote(I("girl"), I("plain")), {}),
    "quote: odd child gender": ({"kid": {"gender": "OTHER"}}, "quote", "parent", quote(I("plain")), {}),
    "quote: under review": ({}, "quote", "parent", quote(I("plain"), I("review")), {}),
    "quote: other school's product": ({}, "quote", "parent", quote(I("otherschool")), {}),
    "quote: class 7 only": ({}, "quote", "parent", quote(I("class7only")), {}),
    "quote: class 7 only, child without class": ({"kid": {"no_grade": True}}, "quote", "parent", quote(I("class7only")), {}),
    "quote: from class 6": ({}, "quote", "parent", quote(I("from6")), {}),
    "quote: up to class 4": ({}, "quote", "parent", quote(I("upto4")), {}),
    "quote: required customisation": ({}, "quote", "parent", quote(I("plain"), I("custom")), {}),
    "quote: inactive variant": ({}, "quote", "parent", quote(I("inactive")), {}),
    "quote: no stock row": ({}, "quote", "parent", quote(I("nostock"), I("plain")), {}),
    "quote: not enough stock": ({}, "quote", "parent", quote(I("last1", 2)), {}),
    "quote: not enough stock across lines": ({}, "quote", "parent", quote(I("last1"), I("last1")), {}),
    "quote: another parent": ({}, "quote", "other_parent", quote(I("plain")), {}),
    "quote: teacher of the school": ({}, "quote", "teacher", quote(I("plain")), {}),
    "quote: teacher of another school": ({}, "quote", "other_teacher", quote(I("plain")), {}),
    "quote: teacher with all schools": ({}, "quote", "all_teacher", quote(I("plain")), {}),
    "quote: city admin": ({}, "quote", "admin", quote(I("plain")), {}),
    "quote: other city admin": ({}, "quote", "other_admin", quote(I("plain")), {}),
    "create: online": ({}, "create", "parent", order(I("plain", 2), I("boy")), {}),
    "create: cash on delivery, pickup": ({"pickup": True}, "create", "parent",
                                         order(I("plain"), payment_method="COD", fulfillment_type="SCHOOL_PICKUP",
                                               delivery_details={"recipient_name": "Asha", "phone": "9800000001"}), {}),
    "create: expected total matches": ({}, "create", "parent", order(I("plain", 2), expected_total_paise=90000), {}),
    "create: price changed": ({}, "create", "parent", order(I("plain", 2), expected_total_paise=80000), {}),
    "create: expected total null": ({}, "create", "parent", order(I("plain"), expected_total_paise=None), {}),
    "create: online not configured": ({}, "create", "parent", order(I("plain")), {"usable": False}),
    "create: cash when online not configured": ({}, "create", "parent", order(I("plain"), payment_method="COD"), {"usable": False}),
    "create: pickup not offered": ({}, "create", "parent", order(I("plain"), fulfillment_type="SCHOOL_PICKUP"), {}),
    "create: same key twice": ({}, "create", "parent", order(I("plain")), {"repeat": 2}),
    "create: key of an old order": ({}, "create", "parent", order(I("plain"), idempotency_key="@dup"), {}),
    "create: key of another account": ({}, "create", "teacher", order(I("plain"), idempotency_key="@dup"), {}),
    "create: key in the header only": ({}, "create", "parent",
                                       {k: v for k, v in order(I("plain")).items() if k != "idempotency_key"},
                                       {"header": "@newkey"}),
    "create: last one in stock": ({}, "create", "parent", order(I("last1")), {}),
    "create: not enough stock": ({}, "create", "parent", order(I("last1", 2)), {}),
    "create: under review": ({}, "create", "parent", order(I("review")), {}),
    "create: required customisation": ({}, "create", "parent", order(I("custom")), {}),
    "create: another parent": ({}, "create", "other_parent", order(I("plain")), {}),
    "create: teacher of the school": ({}, "create", "teacher", order(I("plain"), payment_method="COD"), {}),
    "create: teacher of another school": ({}, "create", "other_teacher", order(I("plain")), {}),
    "create: school admin": ({}, "create", "school_admin", order(I("plain")), {}),
    "create: city admin": ({}, "create", "admin", order(I("plain")), {}),
    "create: other city admin": ({}, "create", "other_admin", order(I("plain")), {}),
    "create: boss": ({}, "create", "boss", order(I("plain")), {}),
}

F = lambda h, w, **kw: {"height_cm": h, "weight_kg": w, **kw}  # noqa: E731
SURE = {"shoulder_confidence": 0.9}
FIT_CASES = {
    "fit: one size fits": order(I("s30", fit=F(128, 27))),
    "fit: two sizes overlap": order(I("s30", fit=F(123, 22))),
    "fit: on the edge of two sizes": order(I("s28", fit=F(125, 26))),
    "fit: in the gap": order(I("s32", fit=F(133, 30))),
    "fit: in the gap and heavy": order(I("s32", fit=F(133, 40))),
    "fit: heavier than the size": order(I("s30", fit=F(128, 33))),
    "fit: heavier than the biggest": order(I("s34", fit=F(150, 50))),
    "fit: below the chart": order(I("s26", fit=F(90, 15))),
    "fit: above the chart": order(I("s34", fit=F(170, 45))),
    "fit: product without a chart": order(I("plain", fit=F(128.4, 27.25, source="MANUAL"))),
    "fit: order-level fit, chart lines only": order(I("plain"), I("s30"), fit=F(128, 27)),
    "fit: line fit beats the order fit": order(I("s30", fit=F(123, 22)), I("s28"), fit=F(128, 27)),
    "fit: two lines, first one remembered": order(I("s28", fit=F(118, 21)), I("s30", fit=F(128, 27))),
    "fit: null line fit": order(I("s30", fit=None), I("plain")),
    "fit: text numbers rounded half up": order(I("s30", fit=F(" 130.25 ", "28.05"))),
    "fit: shoulder narrows two to one": (order(I("s30", fit=F(123, 22, shoulder_cm=29, **SURE))), {"shoulder": True}),
    "fit: shoulder setting off": (order(I("s30", fit=F(123, 22, shoulder_cm=29, **SURE))), {"shoulder": False}),
    "fit: phone not sure enough": (order(I("s30", fit=F(123, 22, shoulder_cm=29, shoulder_confidence=0.45))),
                                   {"shoulder": True}),
    "fit: wide shoulder, next size up": (order(I("s30", fit=F(128, 27, shoulder_cm=34, **SURE))), {"shoulder": True}),
    "fit: wide shoulder on the biggest": (order(I("s34", fit=F(150, 40, shoulder_cm=60, **SURE))), {"shoulder": True}),
    "fit: confidence rounded": (order(I("s30", fit=F(128, 27, shoulder_cm=31.26, shoulder_confidence=0.66666))),
                                {"shoulder": True}),
    "fit: typed shoulder (no confidence)": order(I("s30", fit=F(128, 27, shoulder_cm=31))),
    "fit: camera source, edited": order(I("s30", fit=F(128, 27, shoulder_cm=31, source="CAMERA", shoulder_edited=True,
                                                      **SURE))),
    "fit: edited but typed by hand": order(I("s30", fit=F(128, 27, shoulder_cm=31, shoulder_edited=True))),
    "fit: estimate with model": order(I("s30", fit=F(128, 27, source="ESTIMATE", model_version=" pose-v2 "))),
    "fit: blank source": order(I("s30", fit=F(128, 27, source=""))),
    "fit: same as the newest measurement": (order(I("s30", fit=F(128, 27, source="MANUAL"))),
                                            {"spec": {"measured": {"height_cm": Decimal("128.0"),
                                                                   "weight_kg": Decimal("27.0"), "source": "MANUAL"}}}),
    "fit: differs from the newest measurement": (order(I("s30", fit=F(128, 27))),
                                                 {"spec": {"measured": {"height_cm": Decimal("127.0"),
                                                                        "weight_kg": Decimal("27.0")}}}),
    "fit: cash on delivery by a teacher": order(I("s30", fit=F(128, 27)), payment_method="COD"),
    "fit: height too small": order(I("s30", fit=F(60, 27))),
    "fit: weight too big": order(I("s30", fit=F(128, 130))),
    "fit: shoulder out of range": order(I("s30", fit=F(128, 27, shoulder_cm=90))),
    "fit: confidence over 1": order(I("s30", fit=F(128, 27, shoulder_cm=30, shoulder_confidence=1.5))),
    "fit: confidence without shoulder": order(I("s30", fit=F(128, 27, shoulder_confidence=0.9))),
    "fit: every number wrong": order(I("s30", fit=F(300, 1, shoulder_cm=5, shoulder_confidence=2))),
    "fit: second line wrong": order(I("s30", fit=F(128, 27)), I("s28", fit=F(128, 200))),
    "fit: order fit wrong": order(I("s30"), fit=F(40, 27)),
    "fit: order and line wrong": order(I("s30", fit=F(40, 27)), fit=F(40, 27)),
    "fit: wrong and pickup not offered": order(I("s30", fit=F(40, 27)), fulfillment_type="SCHOOL_PICKUP"),
    "fit: wrong and another parent": (order(I("s30", fit=F(40, 27))), {"as": "other_parent"}),
    "fit: wrong and online unavailable": (order(I("s30", fit=F(40, 27))), {"usable": False}),
    "fit: quote with a fit": quote(I("s30", fit=F(128, 27))),
    "fit: quote with a wrong fit": quote(I("s30", fit=F(128, 5))),
    "fit: quote, sure reading, setting not copied": (quote(I("s30", fit=F(123, 22, shoulder_cm=29, **SURE))),
                                                     {"shoulder": None}),
}
for name, entry in FIT_CASES.items():
    body, extra = entry if isinstance(entry, tuple) else (entry, {})
    extra = dict(extra)
    spec = extra.pop("spec", {})
    who = extra.pop("as", "teacher" if "teacher" in name else "parent")
    kind = "quote" if name.startswith("fit: quote") else "create"
    CASES[name] = (spec, kind, who, body, extra)

C = lambda key, data, qty=1: I(key, qty, customisation_data=data)  # noqa: E731
CUSTOM_CASES = {
    "custom: house colour": order(C("c_house", {"house_badge": "Red"})),
    "custom: house colour not offered": order(C("c_house", {"house_badge": "Purple"})),
    "custom: house colour left out": order(C("c_house", {})),
    "custom: house colour, no data key": order(I("c_house")),
    "custom: required name given": order(C("custom", {"name": "Asha"})),
    "custom: ID card filled in": order(C("c_idcard", {"name": "Asha P", "klass": "5 A", "blood": "O+", "note": "x"})),
    "custom: ID card missing fields": order(C("c_idcard", {"klass": "5 A"})),
    "custom: ID card blank name": order(C("c_idcard", {"name": "", "klass": "5 A", "blood": None})),
    "custom: ID card name too long": order(C("c_idcard", {"name": "Asha Patel X", "klass": "5 A", "blood": "A+"})),
    "custom: ID card class as a number": order(C("c_idcard", {"name": "Asha", "klass": 5, "blood": "A+"})),
    "custom: ID card bad blood group": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "AB-"})),
    "custom: photo not uploaded": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+",
                                                       "photo": "https://example.com/a.jpg"})),
    "custom: photo blank": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+", "photo": "  "})),
    "custom: unknown key kept": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+", "extra": [1, 2]})),
    "custom: base64 photo": order(C("c_house", {"house_badge": "Red", "pic": "data:image/png;base64,AAAA"})),
    "custom: very long value, no schema": order(C("plain", {"words": "w" * 2001})),
    "custom: text on a plain product": order(C("plain", {"words": "hello", "n": 3})),
    "custom: number options": order(C("c_numbers", {"copies": 2})),
    "custom: number option not offered": order(C("c_numbers", {"copies": 5})),
    "custom: number option as text": order(C("c_numbers", {"copies": "3"})),
    "custom: option with a quote mark": order(C("c_quoted", {"team": "Kapoor"})),
    "custom: wrapped empty list, data": order(C("c_dictreq", {"anything": "x"})),
    "custom: wrapped empty list, no data": order(C("c_dictreq", {})),
    "custom: same key twice in the schema": order(C("c_dupkey", {"name": "Long name"})),
    "custom: second line wrong": order(C("c_house", {"house_badge": "Red"}), C("c_idcard", {"klass": "5"})),
    "custom: wrong and not enough stock": order(C("c_house", {"house_badge": "Pink"}), I("last1", 2)),
    "custom: with a measurement": order(C("c_house", {"house_badge": "Blue"}), I("s30", fit=F(128, 27))),
    "custom: quote": quote(C("c_house", {"house_badge": "Green"})),
    "custom: quote, wrong": quote(C("c_idcard", {"name": "Asha"})),
}
UP = "customisations/parity/child photo+1.jpg"  # a space and a plus: quote_plus matters
PHOTO_CASES = {
    "photo: ID card with an uploaded photo": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+",
                                                                  "photo": UP})),
    "photo: thumb, print and status given": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+",
                                                                 "photo": UP, "photo_thumb": "customisations/t.jpg",
                                                                 "photo_print": "", "photo_status": None})),
    "photo: guessed image key": order(C("plain", {"cover_art": "customisations/c.png", "words": "hi"})),
    "photo: upload under a text field": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+",
                                                             "note": "customisations/n.webp"})),
    "photo: two photos, two lines": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+", "photo": UP}),
                                          C("plain", {"image": "customisations/p/2.jpg"})),
    "photo: cash order by a teacher": order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+",
                                                           "photo": "customisations/t/x.jpg"}), payment_method="COD"),
    "photo: wrong field with a photo": order(C("c_idcard", {"klass": "5", "photo": UP})),
    "photo: quote": quote(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+", "photo": UP})),
}
for name, body in PHOTO_CASES.items():
    CASES[name] = ({}, "quote" if name == "photo: quote" else "create", "teacher" if "teacher" in name else "parent",
                   body, {})

for name, body in CUSTOM_CASES.items():
    CASES[name] = ({}, "quote" if name.startswith("custom: quote") else "create", "parent", body, {})

# Supabase must hand these to Django (status 0).
TO_DJANGO = {
    "fit: empty object": ({}, "create", "parent", order(I("s30", fit={})), {}),
    "fit: no weight": ({}, "create", "parent", order(I("s30", fit={"height_cm": 128})), {}),
    "fit: height not a number": ({}, "create", "parent", order(I("s30", fit=F("abc", 27))), {}),
    "fit: height blank": ({}, "quote", "parent", quote(I("s30", fit=F("", 27))), {}),
    "fit: height true": ({}, "create", "parent", order(I("s30", fit=F(True, 27))), {}),
    "fit: height with exponent": ({}, "create", "parent", order(I("s30", fit=F("1.3e2", 27))), {}),
    "fit: height too long": ({}, "create", "parent", order(I("s30", fit=F("128.0000000", 27))), {}),
    "fit: confidence too long": ({}, "create", "parent", order(I("s30", fit=F(128, 27, shoulder_cm=30,
                                                                               shoulder_confidence=0.12345678912))), {}),
    "fit: blank shoulder": ({}, "create", "parent", order(I("s30", fit=F(128, 27, shoulder_cm=""))), {}),
    "fit: unknown source": ({}, "create", "parent", order(I("s30", fit=F(128, 27, source="PHONE"))), {}),
    "fit: null source": ({}, "create", "parent", order(I("s30", fit=F(128, 27, source=None))), {}),
    "fit: edited as text": ({}, "create", "parent", order(I("s30", fit=F(128, 27, shoulder_edited="yes"))), {}),
    "fit: model version too long": ({}, "create", "parent", order(I("s30", fit=F(128, 27, model_version="m" * 41))), {}),
    "fit: fit is a list": ({}, "quote", "parent", quote(I("s30"), fit=[128, 27]), {}),
    "fit: sure reading, setting not copied": ({}, "create", "parent",
                                              order(I("s30", fit=F(123, 22, shoulder_cm=29, **SURE))), {"shoulder": None}),
    "photo: link key not copied yet": ({}, "create", "parent", order(C("c_idcard", {"name": "Asha", "klass": "5",
                                                                                    "blood": "A+", "photo": UP})),
                                        {"links": False}),
    "photo: quote, link key not copied yet": ({}, "quote", "parent", quote(C("c_house", {"house_badge": "Red",
                                                                                   "img": "customisations/b.png"})),
                                               {"links": False}),
    "photo: thumb is a number": ({}, "create", "parent", order(C("c_idcard", {"name": "Asha", "klass": "5", "blood": "A+",
                                                                              "photo": UP, "photo_thumb": 7})), {}),
    "custom: data is a list": ({}, "create", "parent", order(C("c_house", ["Red"])), {}),
    "custom: data is null": ({}, "create", "parent", order(C("c_house", None)), {}),
    "custom: data is empty text": ({}, "create", "parent", order(C("c_house", "")), {}),
    "custom: JSON-schema style": ({}, "create", "parent", order(C("c_jsonschema", {"name": "Asha"})), {}),
    "custom: field without a key": ({}, "create", "parent", order(C("c_nokey", {"name": "Asha"})), {}),
    "custom: two values too long": ({}, "create", "parent", order(C("plain", {"a": "x" * 2001, "b": "y" * 2001})), {}),
    "custom: two fields wrong": ({}, "create", "parent", order(C("c_idcard", {"name": "Asha Patel XY", "klass": 5,
                                                                              "blood": "A+"})), {}),
    "custom: select value true": ({}, "create", "parent", order(C("c_house", {"house_badge": True})), {}),
    "custom: quoted option not offered": ({}, "create", "parent", order(C("c_quoted", {"team": "Singh"})), {}),
    "custom: max length as text": ({}, "create", "parent", order(C("c_textlen", {"name": "Asha"})), {}),
    "quantity as text": ({}, "create", "parent", order(I("plain", "2")), {}),
    "quantity 0": ({}, "quote", "parent", quote(I("plain", 0)), {}),
    "quantity 101": ({}, "quote", "parent", quote(I("plain", 101)), {}),
    "no items": ({}, "quote", "parent", quote(), {}),
    "unknown variant": ({}, "create", "parent", order({"variant": str(uuid.uuid4()), "quantity": 1}), {}),
    "unknown student": ({}, "create", "parent", {**order(I("plain")), "student": str(uuid.uuid4())}, {}),
    "bad payment method": ({}, "create", "parent", order(I("plain"), payment_method="CARD"), {}),
    "no key at all": ({}, "create", "parent", {k: v for k, v in order(I("plain")).items() if k != "idempotency_key"}, {}),
    "key with spaces": ({}, "create", "parent", order(I("plain"), idempotency_key=" spaced "), {}),
    "expected total as text": ({}, "create", "parent", order(I("plain"), expected_total_paise="45000"), {}),
    "child with a typed class only": ({"kid": {"no_grade": True, "class": "Batch Z"}}, "quote", "parent", quote(I("plain")), {}),
    "retailer": ({}, "create", "retailer", order(I("plain")), {}),
}

same = different = 0
for name, (spec, kind, as_user, data, opts) in CASES.items():
    d = run(spec, kind, as_user, data, "django", **opts)
    s = run(spec, kind, as_user, data, "supabase", **opts)
    if d == s:
        same += 1
    else:
        different += 1
        print(f"DIFF {name}")
        for k in d:
            if d[k] != s.get(k):
                print(f"   {k}:\n     django:   {json.dumps(d[k])[:1500]}\n     supabase: {json.dumps(s.get(k))[:1500]}")
handed = 0
for name, (spec, kind, as_user, data, opts) in TO_DJANGO.items():
    s = run(spec, kind, as_user, data, "supabase", **opts)
    if [a[0] for a in s["answers"]] == [0] and not s["orders"]:
        handed += 1
    else:
        different += 1
        print(f"NOT HANDED TO DJANGO {name}: {json.dumps(s['answers'])[:600]}")
print(f"PARITY: {same} same, {different} different, out of {len(CASES)} scenarios; "
      f"{handed} of {len(TO_DJANGO)} handed to Django")
