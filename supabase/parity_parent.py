"""Compare Supabase's everyday reads (supabase/store_parent.sql) with Django's views.

Run inside a Django environment whose database has store_pay + store_checkout + store_panel + store_parent:
    python manage.py shell -c "exec(open('/tmp/parity_parent.py').read())"

GET /api/orders/<id>/, GET /api/orders/ (walking every page), GET /api/students/ (walking pages, and the
roster children a verified parent gets linked to), GET /api/auth/me/. Each scenario builds its own data
inside a transaction that is rolled back; the "Django" cases check the hand-over (status 0).
"""

import datetime as dt
import json
import re
import time
import uuid
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from django.db import connection, transaction
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from accounts.views import MeView
from catalog.models import Category, Product, ProductVariant
from orders.models import Order, OrderItem
from orders.views import OrderViewSet
from schools.models import City, Grade, School, SchoolBranch, Student
from schools.views import StudentViewSet

BASE = dt.datetime(2026, 11, 20, 4, 30, tzinfo=dt.timezone.utc)
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
LINK_RE = re.compile(r"expires=\d+&signature=[0-9a-f]{64}")


class Rollback(Exception):
    pass


def fixture():
    tag = uuid.uuid4().hex[:6].upper()
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    other_city = City.objects.create(name=f"Parity Other {tag}", code=f"PO{tag}", state="Gujarat", active=True)
    # fixed ids: the roster is ordered by school id first
    school = School.objects.create(id=uuid.UUID("0000a11c-0000-4000-8000-00000000000a"), name=f"Parity School {tag}",
                                   code=f"PS{tag}", city=city)
    other = School.objects.create(id=uuid.UUID("0000a11c-0000-4000-8000-00000000000b"), name=f"Parity Other {tag}",
                                  code=f"PX{tag}", city=other_city)
    branch = SchoolBranch.objects.create(school=school, city=city, name=f"Parity Branch {tag}")

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{tag.lower()}", role=role,
                                   phone=kw.pop("phone", "9800000000"), first_name=name.title(), last_name="Tester", **kw)

    users = {
        "boss": user("boss", "BOSS"), "admin": user("admin", "ADMIN", city=city),
        "cityless_admin": user("nadmin", "ADMIN"), "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school),
        "teacher": user("teacher", "TEACHER", school=school), "branch_teacher": user("bteacher", "TEACHER", branch=branch),
        "all_teacher": user("allteacher", "TEACHER", school=other, all_schools_access=True),
        "parent": user("parent", "PARENT", phone="+91 98111 22233", phone_verified=True),
        "unverified": user("unverified", "PARENT", phone="9811122244"),
        "other_parent": user("oparent", "PARENT", phone="9811122255", phone_verified=True),
        "retailer": user("retail", "RETAILER"),
    }
    class5 = Grade.objects.get(name="Class 5")
    kids = []
    for n, (sch, klass, grade, parent, roster, active, brn) in enumerate((
            (school, "5", class5, "parent", "", True, None), (school, "Class 5", class5, None, "9811122233", True, None),
            (school, "5", None, None, "9811122233", False, None), (school, "7", None, None, "9811122244", True, branch),
            (school, "Nursery", None, "other_parent", "", True, None), (other, "5", None, None, "9811122233", True, None),
            (school, "10", None, None, "", False, None), (school, "5", class5, "parent", "", True, branch))):
        kids.append(Student.objects.create(name=f"{'Asha' if n % 2 else 'Kiran'} {n}", gr_number=f"GR{tag}{n}",
                                           section="A" if n % 3 else "B", school=sch, city=sch.city, class_name=klass,
                                           grade=grade, gender="MALE", roster_phone=roster, active=active,
                                           branch=brn, parent=users[parent] if parent else None))
    cat = Category.objects.create(name=f"Parity {tag}", slug=f"parity-{tag.lower()}")
    v = ProductVariant.objects.create(product=Product.objects.create(category=cat, name=f"Parity Shirt {tag}",
                                                                     cost_price=Decimal("100.00"), selling_price=Decimal("250.00")),
                                      size="30", sku=f"PAR-S-{tag}")
    orders = []
    for n, (kid, minutes, method, status, photo) in enumerate((
            (0, 0, "ONLINE", "PLACED", False), (0, 5, "COD", "CONFIRMED", False), (7, 5, "ONLINE", "CANCELLED", False),
            (4, 9, "COD", "PLACED", False), (5, 12, "COD", "PLACED", False), (3, 20, "ONLINE", "PLACED", False),
            (0, 31, "COD", "DELIVERED", True), (7, 31, "COD", "PLACED", False))):
        k = kids[kid]
        o = Order.objects.create(id=uuid.UUID(f"0000a11c-0000-4000-8000-{n:012d}"), order_number=f"ORD-PAR{tag}{n:03d}",
                                 idempotency_key=f"parity-{n}-{tag}", placed_by=users["parent"], placed_by_role="PARENT",
                                 payer=users["parent"], parent=k.parent, student=k, school=k.school, city=k.city,
                                 status=status, payment_method=method, subtotal=Decimal("500.00"),
                                 total=Decimal("500.00"), delivery_details={})
        Order.objects.filter(pk=o.pk).update(created_at=BASE + dt.timedelta(minutes=minutes),
                                             updated_at=BASE + dt.timedelta(minutes=minutes, seconds=30))
        OrderItem.objects.create(order=o, variant=v, category=cat, quantity=2, unit_price_snapshot=Decimal("250.00"),
                                 unit_cost_snapshot=Decimal("100.00"),
                                 customisation_data={"photo": "customisations/a.jpg"} if photo else {})
        orders.append(o)
    names = {str(u.id): f"<user:{k}>" for k, u in users.items()}
    names.update({str(o.id): f"<order:{i}>" for i, o in enumerate(orders)})
    names.update({str(k.id): f"<kid:{i}>" for i, k in enumerate(kids)})
    for key, obj in (("school", school), ("other", other), ("city", city), ("other_city", other_city), ("branch", branch),
                     ("cat", cat), ("variant", v), ("product", v.product)):
        names[str(obj.id)] = f"<{key}>"
    names[tag] = "<tag>"
    names[tag.lower()] = "<tag>"
    return {"users": users, "kids": kids, "orders": orders, "school": school, "other": other, "city": city,
            "branch": branch, "names": names}


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    for k, n in names.items():
        text = text.replace(k, n)
    text = UUID_RE.sub("<id>", text)
    text = LINK_RE.sub("expires=<e>&signature=<s>", text)
    text = re.sub(r'"(created_at|photo_consent_at|updated_at)": "[^"]+"', lambda m: '"%s": "<time>"' % m.group(1), text)
    return json.loads(text)


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


ORDER_FILTERS = ("payment_attention", "status", "school", "branch", "city", "student", "date_from", "date_to", "updated_since")


def student_filters(q):
    f = {}
    for key, names in (("school", ("school",)), ("class", ("class_name", "class")), ("section", ("section",)),
                       ("approval_status", ("approval_status",)), ("pending", ("pending",))):
        for nm in names:
            if q.get(nm):
                f[key] = q[nm]
                break
    search = (q.get("search") or q.get("q") or "").strip()
    if search:
        f["search"] = search
    if "active" in q:
        f["active"] = q["active"]
    return f


def call(engine, page, user, q, pk=None):
    path = {"order": f"/api/orders/{pk}/", "orders": "/api/orders/", "students": "/api/students/",
            "me": "/api/auth/me/"}[page]
    req = APIRequestFactory().get(path, q)
    base = req.build_absolute_uri()
    if engine == "django":
        force_authenticate(req, user=user)
        with override_settings(PHOTO_LINK_KEY="parity-photo-link-key"):
            return django_call(page, req, pk)
    with connection.cursor() as cur:
        cur.execute("delete from store_pay.config where key in ('photo_link_key', 'photo_link_path')")
        cur.execute("insert into store_pay.config (key, value) values ('photo_link_key', 'parity-photo-link-key'), "
                    "('photo_link_path', %s)", [reverse("local-storage-download")])
    return supabase_call(page, user, q, pk, base)


def django_call(page, req, pk):
    if True:
        view = {"order": OrderViewSet.as_view({"get": "retrieve"}), "orders": OrderViewSet.as_view({"get": "list"}),
                "students": StudentViewSet.as_view({"get": "list"}), "me": MeView.as_view()}[page]
        res = view(req, pk=pk) if pk else view(req)
        res.render()
        return res.status_code, json.loads(res.content or b"{}")


def supabase_call(page, user, q, pk, base):
    with connection.cursor() as cur:
        cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
        if page == "order":
            cur.execute("select store_pay.order_get(%s)", [pk])
        elif page == "orders":
            cur.execute("select store_pay.order_list(%s::jsonb, %s, %s, %s)",
                        [json.dumps({k: q[k] for k in ORDER_FILTERS if q.get(k)}), base, q.get("cursor", ""),
                         q.get("page_size", "")])
        elif page == "students":
            cur.execute("select store_pay.student_list(%s::jsonb, %s, %s, %s)",
                        [json.dumps(student_filters(q)), base, q.get("page", ""), q.get("page_size", "")])
        else:
            cur.execute("select store_pay.me()")
        r = cur.fetchone()[0]
    r = r if isinstance(r, dict) else json.loads(r)
    return r["status"], r["body"]


def walk(engine, page, who, params, target=None):
    out = []
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][who]

            def fill(v):
                if isinstance(v, str) and v.startswith("@kid"):
                    return str(fx["kids"][int(v[4:])].id)
                if isinstance(v, str) and v.startswith("@"):
                    return str(fx[v[1:]].id)
                return v

            q = {k: fill(v) for k, v in params.items()}
            pk = str(fx["orders"][target].id) if target is not None else None
            direction = "next"
            for _ in range(8):
                status, body = call(engine, page, user, q, pk)
                out.append([status, norm(body, fx["names"])])
                if status != 200 or not isinstance(body, dict) or page in ("order", "me"):
                    break
                link = body.get(direction)
                if not link and direction == "next":
                    direction = "previous"
                    link = body.get(direction)
                if not link:
                    break
                q = {k: v[-1] for k, v in parse_qs(urlparse(link).query, keep_blank_values=True).items()}
            out.append(sorted(norm([[str(k.id), str(k.parent_id)] for k in Student.objects.filter(
                id__in=[k.id for k in fx["kids"]])], fx["names"])))
            raise Rollback
    except Rollback:
        pass
    return out


CASES = {}
for who, target in (("parent", 0), ("parent", 3), ("other_parent", 3), ("teacher", 1), ("branch_teacher", 7),
                    ("branch_teacher", 1), ("all_teacher", 4), ("school_admin", 4), ("admin", 4), ("cityless_admin", 4),
                    ("boss", 5), ("retailer", 0), ("parent", 6)):
    CASES[f"order: {who} opens order {target}"] = ("order", who, {}, target)
for who in ("parent", "other_parent", "unverified", "teacher", "branch_teacher", "all_teacher", "school_admin", "admin",
            "boss"):
    CASES[f"orders: {who}, pages of 2"] = ("orders", who, {"page_size": "2"}, None)
for name, params in {
        "orders: payment attention": {"payment_attention": "1"}, "orders: status": {"status": "PLACED"},
        "orders: school": {"school": "@school"}, "orders: branch": {"branch": "@branch"}, "orders: city": {"city": "@city"},
        "orders: student": {"student": "@kid0"}, "orders: dates": {"date_from": "2026-11-20", "date_to": "2026-11-20"},
        "orders: updated since": {"updated_since": "2026-11-20T04:45:00+00:00"}, "orders: default page": {}}.items():
    CASES[name] = ("orders", "boss" if name != "orders: payment attention" else "parent", params, None)
for who in ("parent", "unverified", "other_parent", "teacher", "branch_teacher", "school_admin", "admin", "boss"):
    CASES[f"students: {who}"] = ("students", who, {"school": "@school"} if who in ("admin", "boss") else {}, None)
for name, params in {
        "students: pages of 2": {"page_size": "2", "school": "@school"}, "students: page 3": {"page": "3", "page_size": "2", "school": "@school"},
        "students: page too far": {"page": "9", "school": "@school"}, "students: class 5": {"class": "5", "school": "@school"},
        "students: class 'Class 5'": {"class_name": " Class 5 ", "school": "@school"},
        "students: class lower": {"class": "class 5", "school": "@school"}, "students: search": {"q": "asha", "school": "@school"},
        "students: active all": {"active": "", "school": "@school"}, "students: inactive": {"active": "False", "school": "@school"},
        "students: section": {"section": "B", "school": "@school"}}.items():
    CASES[name] = ("students", "boss", params, None)
CASES["students: teacher sees inactive when asked"] = ("students", "teacher", {"active": "0"}, None)
for who in ("parent", "teacher", "branch_teacher", "admin", "boss", "retailer"):
    CASES[f"me: {who}"] = ("me", who, {}, None)

same = different = 0
for name, (page, who, params, target) in CASES.items():
    d, s = walk("django", page, who, params, target), walk("supabase", page, who, params, target)
    if d == s:
        same += 1
    elif s and s[0][0] == 0 and d and d[0][0] in (403, 404) and s[1:] == d[1:]:
        same += 1  # handed to Django, which refuses
    else:
        different += 1
        print(f"DIFF {name}")
        for i, (a, b) in enumerate(zip(d, s)):
            if a != b:
                print(f"  step {i}\n    django   {json.dumps(a, sort_keys=True)[:1500]}\n    supabase {json.dumps(b, sort_keys=True)[:1500]}")
                break
print(f"PARENT PARITY: {same} same, {different} different, out of {len(CASES)} scenarios")


# One synthetic order read by its parent at each fulfilment stage, then by staff and by another parent.
# ParentOrderDetailSerializer is the contract: these keys and nothing staff-only.
PARENT_KEYS = {"id", "order_number", "student", "student_name", "school_name", "status", "payment_view",
               "payment_status", "fulfillment_type", "payment_method", "subtotal", "total", "items",
               "status_events", "tracking", "created_at", "updated_at"}
STAFF_ONLY = {"placed_by", "payer", "parent", "delivery_details", "razorpay_order_id", "razorpay_payment_id",
              "payment_attempts", "payment_reviews", "last_attempt_failed", "student_gr", "school_code", "city",
              "city_name", "placed_by_role"}
ARTICLE = "EP 987654321 IN"


def stages():
    from orders.models import OrderStatusEvent, Shipment, ShipmentCorrection
    out = []
    try:
        with transaction.atomic():
            fx = fixture()
            parent, staff = fx["users"]["parent"], fx["users"]["admin"]
            o = fx["orders"][1]  # the parent's COD order, home delivery
            Order.objects.filter(pk=o.pk).update(status="PACKED")
            OrderStatusEvent.objects.create(order=o, status="PACKED", changed_by=staff, note="Staff-only packing note")

            def read(label, who=parent):
                # Both backends read the same rows at the same moment: no time masking needed.
                ds, db = call("django", "order", who, {}, str(o.pk))
                ss, sb = call("supabase", "order", who, {}, str(o.pk))
                out.append([label, (ds, norm(db, fx["names"])), (ss, norm(sb, fx["names"]))])

            read("before dispatch")
            shipment = Shipment.objects.create(order=o, article_number=ARTICLE, article_key="ep987654321in",
                                               booked_by=staff)
            Order.objects.filter(pk=o.pk).update(status="DISPATCHED")
            OrderStatusEvent.objects.create(order=o, status="DISPATCHED", changed_by=staff,
                                            note="Handed to India Post by staff")
            read("after home-delivery dispatch")
            ShipmentCorrection.objects.create(shipment=shipment, previous_number=ARTICLE, article_number="EP111222333IN",
                                              reason="Staff-only correction reason", changed_by=staff)
            Shipment.objects.filter(pk=shipment.pk).update(article_number="EP111222333IN", article_key="ep111222333in")
            read("after article correction")
            Order.objects.filter(pk=o.pk).update(status="DELIVERED")
            OrderStatusEvent.objects.create(order=o, status="DELIVERED", changed_by=staff, note="Delivered")
            read("delivered")
            read("staff view of the same order", staff)
            read("another parent", fx["users"]["other_parent"])
            Order.objects.filter(pk=o.pk).update(fulfillment_type="SCHOOL_PICKUP")
            read("school pickup (a booking row exists but must not show)")
            pickup = fx["orders"][7]  # the parent's branch order, school pickup, never booked
            Order.objects.filter(pk=pickup.pk).update(fulfillment_type="SCHOOL_PICKUP", status="DELIVERED")
            o = pickup
            read("school pickup order")
            raise Rollback
    except Rollback:
        pass
    return out


d_st = stages()
stage_ok = 0
for label, (ds, db), (ss, sb) in d_st:
    match = (ds, db) == (ss, sb) or (ss == 0 and ds in (403, 404))
    keys = sorted(db) if isinstance(db, dict) else db
    print(f"STAGE {label}: django {ds} / supabase {ss} {'same' if match else 'DIFFERENT'}")
    if isinstance(db, dict) and ds == 200 and label != "staff view of the same order":
        extra, missing = set(db) - PARENT_KEYS, PARENT_KEYS - set(db)
        leaked = STAFF_ONLY & set(sb if isinstance(sb, dict) else {})
        print(f"  keys {keys}")
        print(f"  tracking django {db.get('tracking')} / supabase {sb.get('tracking') if isinstance(sb, dict) else sb}")
        print(f"  events {db.get('status_events')}")
        if extra or missing or leaked:
            match = False
            print(f"  CONTRACT extra={sorted(extra)} missing={sorted(missing)} supabase_leaks={sorted(leaked)}")
    if not match:
        print(f"    django   {json.dumps(db, sort_keys=True)[:1500]}\n    supabase {json.dumps(sb, sort_keys=True)[:1500]}")
    stage_ok += match
print(f"PARENT ORDER STAGES: {stage_ok}/{len(d_st)} same")
