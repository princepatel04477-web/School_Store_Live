"""Compare Supabase's admin panel lists (supabase/store_panel.sql) with Django's panel views.

Run inside a Django environment whose database has store_pay + store_checkout + store_boss + store_panel:
    python manage.py shell -c "exec(open('/tmp/parity_panel_lists.py').read())"

Each scenario builds a school with orders (fixed times, some equal on purpose, so the cursors are the same
on both sides), children and teachers inside a transaction that is rolled back, then walks the pages: the
first request, then each `next` link the answer gave, then the `previous` links back, comparing every
answer. Payments-to-check for the Boss also covers the database's own orders.
"""

import datetime as dt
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
from catalog.models import Category, Product, ProductVariant
from orders.models import Order, OrderItem, PaymentEvent, PaymentReview
from panel.views import PanelOrdersView, PanelStudentViewSet, PanelTeacherViewSet, PaymentsToCheckView
from schools.models import City, School, Student

BASE = dt.datetime(2026, 11, 20, 4, 30, tzinfo=dt.timezone.utc)


class Rollback(Exception):
    pass


def fixture():
    tag = uuid.uuid4().hex[:6].upper()
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    other_city = City.objects.create(name=f"Parity Other {tag}", code=f"PO{tag}", state="Gujarat", active=True)
    school = School.objects.create(name=f"AAA Parity School {tag}", code=f"PS{tag}", city=city)
    other = School.objects.create(name=f"AAB Parity Other {tag}", code=f"PX{tag}", city=city)

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{tag.lower()}", role=role, phone="9800000000",
                                   first_name=kw.pop("first", name.title()), last_name=kw.pop("last", "Tester"), **kw)

    users = {
        "boss": user("boss", "BOSS"), "admin": user("admin", "ADMIN", city=city),
        "other_admin": user("oadmin", "ADMIN", city=other_city),
        "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school), "parent": user("parent", "PARENT"),
        "teacher": user("teacher", "TEACHER", school=school), "nameless": user("nameless", "PARENT", first="", last=""),
    }
    for n, (first, last) in enumerate((("Asha", "Rao"), ("Asha", "Rao"), ("Bina", ""), ("", "Zed"), ("Chetan", "Iyer"))):
        user(f"t{n}", "TEACHER", school=school, first=first, last=last)
    cats = [Category.objects.create(name=f"Parity {n} {tag}", slug=f"parity-{n}-{tag.lower()}") for n in ("Shirts", "Belts")]
    prods = [Product.objects.create(category=cats[i % 2], name=f"Parity {n} {tag}", cost_price=Decimal("100.00"),
                                    selling_price=Decimal("250.00")) for i, n in enumerate(("Shirt", "Belt", "Tie"))]
    variants = [ProductVariant.objects.create(product=p, size=sz, sku=f"PAR-{i}{sz}-{tag}")
                for i, p in enumerate(prods) for sz in ("28", "30")]
    kids = []
    for n, (klass, section, status, parent) in enumerate((
            ("5", "A", "APPROVED", "parent"), ("5", "A", "PENDING", "nameless"), ("5", "B", "APPROVED", None),
            ("10", "A", "PENDING", "parent"), ("Nursery", "", "APPROVED", None), ("5", "A", "APPROVED", None),
            ("7", "C", "APPROVED", None), ("7", "C", "PENDING", None))):
        kids.append(Student.objects.create(name=f"{'Kid' if n % 2 else 'Asha'} {n}", gr_number=f"GR{tag}{n}",
                                           section=section, school=school, city=city, class_name=klass, gender="MALE",
                                           approval_status=status, parent=users[parent] if parent else None))
    Student.objects.create(name="Other child", gr_number=f"GRX{tag}", school=other, city=city, class_name="5")
    orders = []
    plan = [  # minutes after BASE (equal ones on purpose), kid, method, status, payment
        (0, 0, "COD", "PLACED", "PENDING"), (5, 1, "ONLINE", "PLACED", "PENDING"), (5, 2, "COD", "CONFIRMED", "PENDING"),
        (5, 3, "ONLINE", "CONFIRMED", "PAID"), (9, 0, "COD", "DELIVERED", "PENDING"), (12, 4, "ONLINE", "CANCELLED", "PENDING"),
        (20, 5, "COD", "PLACED", "PENDING"), (20, 0, "ONLINE", "PLACED", "PENDING"), (31, 6, "COD", "PACKED", "PENDING"),
    ]
    for n, (minutes, kid, method, status, paid) in enumerate(plan):
        # fixed ids: orders with the same time are ordered by id, the same way on both sides
        o = Order.objects.create(id=uuid.UUID(f"0000a11c-0000-4000-8000-{n:012d}"), order_number=f"ORD-PAR{tag}{n:03d}", idempotency_key=f"parity-{n}-{tag}",
                                 placed_by=users["parent" if n % 3 else "teacher"],
                                 placed_by_role="PARENT" if n % 3 else "TEACHER", payer=users["parent"],
                                 student=kids[kid], school=school, city=city, status=status, payment_method=method,
                                 payment_status=paid, subtotal=Decimal("500.00"), total=Decimal("500.00"),
                                 razorpay_order_id=f"order_{tag}{n}" if method == "ONLINE" else "", delivery_details={})
        Order.objects.filter(pk=o.pk).update(created_at=BASE + dt.timedelta(minutes=minutes))
        for j, (v, qty, data) in enumerate(((variants[n % 6], 1 + n % 2, {}),
                                            (variants[(n + 2) % 6], 2, {"house_badge": "Red", "print_name": "Asha",
                                                                        "count": 2, "gift": True} if n % 4 == 0 else {}),
                                            (variants[(n + 4) % 6], 1, {"photo": "customisations/p.jpg",
                                                                        "photo_thumb": "customisations/t.jpg"} if n == 3 else {}),
                                            (variants[1], 1, {}), (variants[3], 3, {}))[: 2 + n % 4]):
            OrderItem.objects.create(order=o, variant=v, category=v.product.category, quantity=qty,
                                     unit_price_snapshot=Decimal("250.00"), unit_cost_snapshot=Decimal("100.00"),
                                     customisation_data=data)
        orders.append(o)
    PaymentReview.objects.create(order=orders[3], reason="AMOUNT_MISMATCH", payment_id=f"pay_{tag}")
    Order.objects.filter(pk=orders[7].pk).update(payment_check_ok=False,
                                                 payment_check_failed_since=BASE - dt.timedelta(hours=1))
    PaymentEvent.objects.create(event_id=f"evt_{tag}", event_type="payment.captured", state="RETRY",
                                razorpay_order_id=orders[1].razorpay_order_id, payload={})
    PaymentEvent.objects.create(event_id=f"evt_u_{tag}", event_type="payment.failed", state="UNMATCHED", payload={})
    names = {str(u.id): f"<user:{k}>" for k, u in users.items()}
    names.update({str(o.id): f"<order:{i}>" for i, o in enumerate(orders)})
    names.update({str(k.id): f"<kid:{i}>" for i, k in enumerate(kids)})
    names.update({str(c.id): f"<cat:{i}>" for i, c in enumerate(cats)})
    names.update({str(v.id): f"<variant:{i}>" for i, v in enumerate(variants)})
    for key, obj in (("school", school), ("other", other), ("city", city)):
        names[str(obj.id)] = f"<{key}>"
    names[tag] = "<tag>"
    names[tag.lower()] = "<tag>"
    return {"users": users, "school": school, "other": other, "kids": kids, "cats": cats, "names": names}


UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TS_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    for k, n in names.items():
        text = text.replace(k, n)
    text = UUID_RE.sub("<id>", text)
    # children and teachers are made just now; order times are fixed and stay in the cursors
    text = re.sub(r'"(created_at|photo_consent_at)": "[^"]+"', lambda m: '"%s": "<time>"' % m.group(1), text)
    return json.loads(text)


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


ORDER_FILTER_NAMES = {"class": ("class_name", "class"), "section": ("section",), "category": ("category", "category_id"),
                      "date_from": ("date_from", "from", "start"), "date_to": ("date_to", "to", "end"),
                      "placed_by_role": ("placed_by_role", "placed_by"), "status": ("status",),
                      "student": ("student", "student_id")}
STUDENT_FILTER_NAMES = {"search": ("search", "q"), "class": ("class_name", "class"), "section": ("section",),
                        "approval_status": ("approval_status",), "pending": ("pending",)}


def pick(q, names_map):
    out = {}
    for key, names in names_map.items():
        for nm in names:
            if q.get(nm) not in (None, ""):
                out[key] = q[nm]
                break
    return out


def call(engine, page, user, q, pk=None):
    path = {"orders": "/api/panel/orders/", "pay": "/api/panel/payments/needs-reconciliation/",
            "students": "/api/panel/students/", "pending": "/api/panel/students/pending/",
            "kid_orders": f"/api/panel/students/{pk}/orders/", "teachers": "/api/panel/teachers/"}[page]
    req = APIRequestFactory().get(path, q)
    base = req.build_absolute_uri()
    if engine == "django":
        force_authenticate(req, user=user)
        view = {"orders": PanelOrdersView.as_view({"get": "list"}), "pay": PaymentsToCheckView.as_view(),
                "students": PanelStudentViewSet.as_view({"get": "list"}),
                "pending": PanelStudentViewSet.as_view({"get": "pending"}),
                "kid_orders": PanelStudentViewSet.as_view({"get": "orders"}),
                "teachers": PanelTeacherViewSet.as_view({"get": "list"})}[page]
        res = view(req, pk=pk) if pk else view(req)
        res.render()
        return res.status_code, json.loads(res.content or b"{}")
    school = q.get("school", "")
    with connection.cursor() as cur:
        cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
        if page == "orders":
            cur.execute("select store_pay.panel_orders(%s, %s::jsonb, %s, %s, %s)",
                        [school, json.dumps(pick(q, ORDER_FILTER_NAMES)), base, q.get("cursor", ""), q.get("page_size", "")])
        elif page == "pay":
            cur.execute("select store_pay.panel_payments_to_check(%s)", [school])
        elif page == "students":
            cur.execute("select store_pay.panel_students(%s, %s::jsonb, %s, %s, %s)",
                        [school, json.dumps(pick(q, STUDENT_FILTER_NAMES)), base, q.get("cursor", ""), q.get("page_size", "")])
        elif page == "pending":
            cur.execute("select store_pay.panel_students_pending(%s)", [school])
        elif page == "kid_orders":
            cur.execute("select store_pay.panel_student_orders(%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)",
                        [pk, school, json.dumps(pick(q, STUDENT_FILTER_NAMES)), q.get("year", ""), q.get("date_from", ""),
                         q.get("date_to", ""), q.get("category", ""), base, q.get("cursor", ""), q.get("page_size", "")])
        else:
            cur.execute("select store_pay.panel_teachers(%s, %s, %s, %s)",
                        [school, base, q.get("page", ""), q.get("page_size", "")])
        r = cur.fetchone()[0]
    r = r if isinstance(r, dict) else json.loads(r)
    return r["status"], r["body"]


def walk(engine, page, who, params, kid=None):
    """First page, then every next link, then previous links back (at most 8 requests)."""
    out = []
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][who]

            def fill(v):
                if isinstance(v, str) and v.startswith("@cat"):
                    return str(fx["cats"][int(v[4:])].id)
                if isinstance(v, str) and v.startswith("@kid"):
                    return str(fx["kids"][int(v[4:])].id)
                if isinstance(v, str) and v.startswith("@"):
                    return str(fx[v[1:]].id)
                return v

            q = {k: fill(v) for k, v in params.items()}
            pk = str(fx["kids"][kid].id) if kid is not None else None
            seen = 0
            direction = "next"
            while seen < 8:
                status, body = call(engine, page, user, q, pk)
                shown = norm(body, fx["names"])
                if page == "pay" and isinstance(shown, dict):  # Django orders these by time only
                    shown["results"] = sorted(shown.get("results", []), key=lambda r: (r.get("created_at", ""), r["id"]))
                out.append([status, shown])
                seen += 1
                if status != 200 or not isinstance(body, dict):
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


def first_diff(a, b, path="$"):
    if type(a) is not type(b):
        return f"{path}: {json.dumps(a)[:300]} | {json.dumps(b)[:300]}"
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if a.get(k, "<missing>") != b.get(k, "<missing>"):
                return first_diff(a.get(k, "<missing>"), b.get(k, "<missing>"), f"{path}.{k}")
    elif isinstance(a, list):
        if len(a) != len(b):
            return f"{path}: length {len(a)} | {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y:
                return first_diff(x, y, f"{path}[{i}]")
    elif a != b:
        return f"{path}: {json.dumps(a)[:300]} | {json.dumps(b)[:300]}"
    return None


CASES = {
    "orders: school admin, all": ("orders", "school_admin", {}),
    "orders: pages of 2": ("orders", "school_admin", {"page_size": "2"}),
    "orders: pages of 3, boss picks school": ("orders", "boss", {"school": "@school", "page_size": "3"}),
    "orders: page size 0 and 999": ("orders", "admin", {"page_size": "0"}),
    "orders: page size too big": ("orders", "admin", {"page_size": "999"}),
    "orders: by class": ("orders", "school_admin", {"class": "5", "page_size": "2"}),
    "orders: by section": ("orders", "school_admin", {"section": "A"}),
    "orders: by category": ("orders", "school_admin", {"category": "@cat1"}),
    "orders: by status": ("orders", "school_admin", {"status": "PLACED", "page_size": "1"}),
    "orders: placed by teacher": ("orders", "school_admin", {"placed_by": "TEACHER"}),
    "orders: one child": ("orders", "school_admin", {"student_id": "@kid0"}),
    "orders: dates": ("orders", "school_admin", {"from": "2026-11-20", "to": "2026-11-20"}),
    "orders: dates, none": ("orders", "school_admin", {"date_from": "2026-11-21"}),
    "orders: admin, other school": ("orders", "admin", {"school": "@other"}),
    "orders: other city admin": ("orders", "other_admin", {"school": "@school"}),
    "orders: teacher": ("orders", "teacher", {}),
    "pay: school admin": ("pay", "school_admin", {}),
    "pay: admin picks school": ("pay", "admin", {"school": "@school"}),
    "pay: admin, other school": ("pay", "admin", {"school": "@other"}),
    "pay: boss, everything": ("pay", "boss", {}),
    "pay: parent": ("pay", "parent", {}),
    "students: school admin": ("students", "school_admin", {}),
    "students: pages of 2": ("students", "school_admin", {"page_size": "2"}),
    "students: pages of 3": ("students", "admin", {"school": "@school", "page_size": "3"}),
    "students: search": ("students", "school_admin", {"search": "asha"}),
    "students: search by q, GR": ("students", "school_admin", {"q": "gr"}),
    "students: search with a percent": ("students", "school_admin", {"search": "a%"}),
    "students: class and section": ("students", "school_admin", {"class": "5", "section": "A"}),
    "students: pending": ("students", "school_admin", {"pending": "true"}),
    "students: approval status": ("students", "school_admin", {"approval_status": "APPROVED", "page_size": "2"}),
    "pending: school admin": ("pending", "school_admin", {}),
    "pending: boss": ("pending", "boss", {"school": "@school"}),
    "teachers: school admin": ("teachers", "school_admin", {}),
    "teachers: pages of 2": ("teachers", "school_admin", {"page_size": "2"}),
    "teachers: page 3 of 2": ("teachers", "school_admin", {"page_size": "2", "page": "3"}),
    "teachers: page too far": ("teachers", "school_admin", {"page": "9"}),
    "teachers: other school": ("teachers", "admin", {"school": "@other"}),
    "teachers: teacher": ("teachers", "teacher", {}),
}
KID_CASES = {
    "child orders: this year": (0, "school_admin", {}),
    "child orders: year 2026": (0, "school_admin", {"year": "2026"}),
    "child orders: pages of 1": (0, "school_admin", {"page_size": "1", "year": "2026"}),
    "child orders: dates": (0, "school_admin", {"date_from": "2026-11-01", "date_to": "2026-11-30"}),
    "child orders: one date only": (0, "school_admin", {"date_from": "2026-11-01"}),
    "child orders: category": (0, "boss", {"school": "@school", "year": "2026", "category": "@cat0"}),
    "child orders: no orders": (7, "school_admin", {"year": "2026"}),
    "child orders: filtered out by search": (0, "school_admin", {"search": "zzz"}),
}

same = different = 0
for name, (page, who, params) in CASES.items():
    d, s = walk("django", page, who, params), walk("supabase", page, who, params)
    if d == s:
        same += 1
    else:
        different += 1
        print(f"DIFF {name}")
        for i, (a, b) in enumerate(zip(d, s)):
            if a != b:
                print(f"  step {i}: {first_diff(a, b)}")
                break
        else:
            print(f"  steps: django {len(d)}, supabase {len(s)}")
for name, (kid, who, params) in KID_CASES.items():
    d, s = walk("django", "kid_orders", who, params, kid), walk("supabase", "kid_orders", who, params, kid)
    if d == s:
        same += 1
    elif s and s[0][0] == 0 and d and d[0][0] == 404:
        same += 1  # handed to Django, which says not found
    else:
        different += 1
        print(f"DIFF {name}")
        for i, (a, b) in enumerate(zip(d, s)):
            if a != b:
                print(f"  step {i}: {first_diff(a, b)}")
                break
print(f"PANEL LIST PARITY: {same} same, {different} different, out of {len(CASES) + len(KID_CASES)} scenarios")
