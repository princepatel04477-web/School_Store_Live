"""Compare Supabase's admin panel reads (supabase/store_panel.sql) with Django's panel views.

Run inside a Django environment whose database has store_pay + store_checkout + store_boss + store_panel:
    python manage.py shell -c "exec(open('/tmp/parity_panel.py').read())"

Each scenario builds schools, users, rollup rows and children inside a transaction that is rolled back,
sends the same GET to Django and to the Supabase function as the same signed-in user, and compares the
HTTP status and the JSON answer. The Boss and city admins also see the database's own schools, so those
answers compare real data too. The "Django" cases check that Supabase hands the request over.
"""

import datetime as dt
import json
import re
import time
import uuid
from decimal import Decimal

from django.db import connection, transaction
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from analytics.models import DailySalesSummary, DailySchoolTotal
from catalog.models import Category
from panel.views import (CityDailySalesView, CommissionView, DashboardView, PanelFilterOptionsView,
                         PanelSchoolsView, TeacherSummaryView)
from schools.models import City, School, Student

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class Rollback(Exception):
    pass


def fixture():
    tag = uuid.uuid4().hex[:6].upper()
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    other_city = City.objects.create(name=f"Parity Other {tag}", code=f"PO{tag}", state="Gujarat", active=True)
    # "AAA" sorts first in its city, so a city admin without ?school= lands on it
    school = School.objects.create(name=f"AAA Parity School {tag}", code=f"PS{tag}", city=city,
                                   commission_rate=Decimal("12.50"))
    plain = School.objects.create(name=f"AAB Parity Plain {tag}", code=f"PP{tag}", city=city)
    ten = School.objects.create(name=f"AAC Parity Ten {tag}", code=f"PT{tag}", city=city, commission_rate=Decimal("10.00"))
    closed = School.objects.create(name=f"AAD Parity Closed {tag}", code=f"PZ{tag}", city=city, active=False)
    far = School.objects.create(name=f"Parity Far {tag}", code=f"PF{tag}", city=other_city)

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{tag.lower()}", role=role, phone="9800000000",
                                   first_name=name.title(), last_name="Tester", **kw)

    users = {
        "boss": user("boss", "BOSS"), "admin": user("admin", "ADMIN", city=city),
        "other_admin": user("oadmin", "ADMIN", city=other_city),
        "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school),
        "closed_admin": user("cadmin", "SCHOOL_ADMIN", school=closed),
        "lost_admin": user("ladmin", "SCHOOL_ADMIN"),
        "teacher": user("teacher", "TEACHER", school=school), "parent": user("parent", "PARENT"),
        "retailer": user("retail", "RETAILER"),
    }
    cats = [Category.objects.create(name=f"Parity {n} {tag}", slug=f"parity-{n}-{tag.lower()}", display_order=o)
            for n, o in (("Shirts", 1), ("Belts", 1), ("Bags", 0))]
    today = timezone.localdate()
    days = [today, today - dt.timedelta(days=3), today - dt.timedelta(days=10), today - dt.timedelta(days=40),
            today - dt.timedelta(days=200), dt.date(2026, 3, 2)]
    for i, day in enumerate(days):
        for sch, k in ((school, 1), (ten, 3), (far, 5)):
            DailySchoolTotal.objects.create(date=day, city=sch.city, school=sch, orders=k + i, units=2 * k + i,
                                            revenue=Decimal(f"{100 * k + 7 * i}.25"), cost=Decimal(f"{60 * k + i}.10"))
            for c, share in zip(cats, (Decimal("0.5"), Decimal("0.3"), Decimal("0.2"))):
                DailySalesSummary.objects.create(date=day, city=sch.city, school=sch, category=c, orders=k + i,
                                                 units=k, revenue=(Decimal(f"{100 * k + 7 * i}.25") * share).quantize(Decimal("0.01")),
                                                 cost=Decimal("1.00"))
    for n, (klass, section, status) in enumerate((("5", "A", "APPROVED"), ("5", "B", "PENDING"), ("10", "A", "PENDING"),
                                                  ("Nursery", "", "APPROVED"), ("5", "A", "APPROVED"))):
        Student.objects.create(name=f"Parity Child {n}", gr_number=f"GR{tag}{n}", section=section, school=school,
                               city=city, class_name=klass, gender="MALE", approval_status=status)
    commission_fixture(school, ten, users["parent"], tag, today)
    names = {str(u.id): f"<user:{k}>" for k, u in users.items()}
    for key, obj in (("school", school), ("plain", plain), ("ten", ten), ("closed", closed), ("far", far),
                     ("city", city), ("other_city", other_city)):
        names[str(obj.id)] = f"<{key}>"
    names.update({str(c.id): f"<category:{i}>" for i, c in enumerate(cats)})
    names[tag] = "<tag>"
    return {"users": users, "school": school, "plain": plain, "ten": ten, "closed": closed, "far": far, "names": names,
            "city": city, "other_city": other_city}


def commission_fixture(school, ten, parent, tag, today):
    """The panel commission reads the partner ledger: rules, ledger rows across the ranges, one payment.
    commission_rate stays set on the schools to show that it no longer counts."""
    from orders.models import Order
    from partners.models import SchoolCommissionLedger, SchoolCommissionRule, SchoolSettlement

    start = today - dt.timedelta(days=400)
    SchoolCommissionRule.objects.create(school=school, method="PERCENTAGE", default_rate_percent=Decimal("12.50"),
                                        effective_from=start)
    SchoolCommissionRule.objects.create(school=ten, method="FIXED_PER_UNIT", fixed_amount_paise=125050,
                                        effective_from=start)
    child = Student.objects.filter(school=school).first()
    order = Order.objects.create(order_number=f"ORD-PAR-{tag}", idempotency_key=f"parity-{tag}", placed_by=parent,
                                 placed_by_role="PARENT", payer=parent, student=child, school=school,
                                 city=school.city, status="DELIVERED", payment_status="PAID",
                                 subtotal=Decimal("100.00"), total=Decimal("100.00"))
    for n, (days_ago, paise, kind) in enumerate(((0, 1250, "EARNED"), (3, 805, "EARNED"), (10, -300, "REFUND_REVERSAL"),
                                                (40, 500, "EARNED"), (200, 999, "EARNED"))):
        SchoolCommissionLedger.objects.create(school=school, order=order, entry_type=kind, commission_paise=paise,
                                              idempotency_key=f"parity-{tag}-{n}",
                                              transaction_date=today - dt.timedelta(days=days_ago))
    SchoolSettlement.objects.create(settlement_number=f"STL-PAR-{tag}", school=school, period_from=start,
                                    period_to=today, amount_paise=1000, payment_date=today - dt.timedelta(days=5))


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str)
    for k, n in names.items():
        text = text.replace(k, n)
    return json.loads(text)


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


VIEWS = {"dashboard": DashboardView, "commission": CommissionView, "filters": PanelFilterOptionsView,
         "schools": PanelSchoolsView, "city_daily_sales": CityDailySalesView, "teacher_summary": TeacherSummaryView}
ARGS = {"dashboard": ("school", ("date_from", "from"), ("date_to", "to")),
        "commission": ("school", ("date_from",), ("date_to",)), "filters": ("school",), "schools": (),
        "city_daily_sales": ("city", "date"), "teacher_summary": ("school",)}


def run(page, as_user, params, engine):
    out = {}
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][as_user]
            q = {k: (str(fx[v[1:]].id) if isinstance(v, str) and v.startswith("@") else v) for k, v in params.items()}
            if engine == "django":
                req = APIRequestFactory().get(f"/api/panel/{page.replace('_', '-')}/", q)
                force_authenticate(req, user=user)
                res = VIEWS[page].as_view()(req)
                res.render()
                answer = (res.status_code, json.loads(res.content or b"{}"))
            else:
                args = []
                for a in ARGS[page]:
                    names = (a,) if isinstance(a, str) else a
                    value = ""
                    for nm in names:
                        value = q.get(nm) or ""
                        if value:
                            break
                    args.append(value)
                with connection.cursor() as cur:
                    cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
                    cur.execute(f"select store_pay.panel_{page}({', '.join(['%s'] * len(args))})", args)
                    r = cur.fetchone()[0]
                r = r if isinstance(r, dict) else json.loads(r)
                answer = (r["status"], r["body"])
            out = {"answer": [answer[0], norm(answer[1], fx["names"])]}
            raise Rollback
    except Rollback:
        pass
    return out


today = timezone.localdate()
CASES = {}
for page in ("dashboard", "commission"):
    for who in ("boss", "admin", "school_admin"):
        CASES[f"{page}: {who}, default range"] = (page, who, {})
    CASES[f"{page}: boss picks a school with no rate"] = (page, "boss", {"school": "@plain"})
    CASES[f"{page}: boss picks a ten percent school"] = (page, "boss", {"school": "@ten", "date_from": "2026-01-01",
                                                                         "date_to": "2026-12-31"})
    CASES[f"{page}: admin, own city school"] = (page, "admin", {"school": "@ten"})
    CASES[f"{page}: admin, other city school"] = (page, "admin", {"school": "@far"})
    CASES[f"{page}: admin, closed school"] = (page, "admin", {"school": "@closed"})
    CASES[f"{page}: school admin, own school named"] = (page, "school_admin", {"school": "@school"})
    CASES[f"{page}: school admin, another school"] = (page, "school_admin", {"school": "@ten"})
    CASES[f"{page}: school admin of a closed school"] = (page, "closed_admin", {})
    CASES[f"{page}: school admin without a school"] = (page, "lost_admin", {})
    CASES[f"{page}: other city admin"] = (page, "other_admin", {})
    CASES[f"{page}: teacher"] = (page, "teacher", {})
    CASES[f"{page}: parent"] = (page, "parent", {})
    CASES[f"{page}: retailer"] = (page, "retailer", {})
    CASES[f"{page}: reversed range"] = (page, "school_admin", {"date_from": "2026-11-29", "date_to": "2026-02-01"})
    CASES[f"{page}: range too long"] = (page, "school_admin", {"date_from": "2025-01-01", "date_to": "2026-11-01"})
    CASES[f"{page}: 366 days"] = (page, "school_admin", {"date_from": "2025-11-01", "date_to": "2026-11-02"})
    CASES[f"{page}: only one date"] = (page, "school_admin", {"date_from": "2026-01-01"})
    CASES[f"{page}: a quiet range"] = (page, "school_admin", {"date_from": "2020-01-01", "date_to": "2020-01-31"})
CASES["dashboard: from and to names"] = ("dashboard", "boss", {"school": "@school", "from": "2026-02-01",
                                                                 "to": "2026-11-30"})
CASES["dashboard: weekly buckets"] = ("dashboard", "school_admin", {"date_from": "2026-01-15", "date_to": "2026-11-29"})
for who in ("boss", "admin", "school_admin", "closed_admin", "lost_admin", "teacher", "parent", "other_admin"):
    CASES[f"filters: {who}"] = ("filters", who, {})
    CASES[f"schools: {who}"] = ("schools", who, {})
for who in ("boss", "admin", "other_admin", "school_admin", "teacher", "parent", "retailer", "lost_admin"):
    CASES[f"city sales: {who}"] = ("city_daily_sales", who, {})
    CASES[f"teacher summary: {who}"] = ("teacher_summary", who, {})
CASES["city sales: boss picks a city"] = ("city_daily_sales", "boss", {"city": "@city"})
CASES["city sales: boss picks a day"] = ("city_daily_sales", "boss", {"city": "@city", "date": "2026-03-02"})
CASES["city sales: admin, a quiet day"] = ("city_daily_sales", "admin", {"date": "2020-01-01", "city": "@other_city"})
CASES["city sales: boss, unknown city"] = ("city_daily_sales", "boss", {"city": "11111111-2222-4333-8444-555555555555"})
CASES["teacher summary: boss picks a school"] = ("teacher_summary", "boss", {"school": "@ten"})
CASES["teacher summary: teacher, another school"] = ("teacher_summary", "teacher", {"school": "@ten"})
CASES["filters: boss picks a school"] = ("filters", "boss", {"school": "@school"})
CASES["filters: admin, other city school"] = ("filters", "admin", {"school": "@far"})

same = different = 0
for name, (page, who, params) in CASES.items():
    d = run(page, who, params, "django")
    s = run(page, who, params, "supabase")
    if d == s:
        same += 1
    else:
        different += 1
        print(f"DIFF {name}")
        print(f"   django:   {json.dumps(d, sort_keys=True)[:1800]}\n   supabase: {json.dumps(s, sort_keys=True)[:1800]}")
handed = 0
with transaction.atomic():
    with connection.cursor() as cur:
        cur.execute("select set_config('request.jwt.claims', '', true)")
        cur.execute("select store_pay.panel_schools()")
        r = cur.fetchone()[0]
        r = r if isinstance(r, dict) else json.loads(r)
        handed += r["status"] == 0
    transaction.set_rollback(True)
print(f"PANEL PARITY: {same} same, {different} different, out of {len(CASES)} scenarios; "
      f"no sign-in handed to Django: {bool(handed)}")
