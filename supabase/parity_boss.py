"""Compare Supabase's boss dashboard functions (supabase/store_boss.sql) with panel/boss_views.py.

Run inside a Django environment whose database has store_pay + store_checkout + store_boss (the test copy):
    python manage.py shell -c "exec(open('/tmp/parity_boss.py').read())"

Summary rows chosen to hit the awkward cases (half-even rounding ties, quiet days, week and month buckets,
category / city / school filters, an empty range) are added inside a transaction that is rolled back.
Django's 60-second cache is bypassed so both sides read the same rows.
"""

import datetime as dt
import json
import time
import uuid
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from analytics.models import DailyProductTotal, DailySalesSummary, DailySchoolTotal
from catalog.models import Category, Product
from panel import boss_views
from schools.models import City, School


class Rollback(Exception):
    pass


class NoCache:
    def get(self, *a, **k):
        return None

    def set(self, *a, **k):
        return None


VIEWS = {
    "kpis": (boss_views.BossKpisView, "boss_kpis"),
    "revenue-profit": (boss_views.BossRevenueProfitTimeView, "boss_revenue_profit"),
    "categories": (boss_views.BossCategorySalesView, "boss_categories"),
    "cities": (boss_views.BossCitySalesView, "boss_cities"),
    "top-schools": (boss_views.BossTopSchoolsView, "boss_top_schools"),
    "top-products": (boss_views.BossTopProductsView, "boss_top_products"),
    "stock-categories": (boss_views.BossStockCategoryView, "boss_stock_categories"),
    "filters": (boss_views.BossFilterOptionsView, "boss_filters"),
}


def seed():
    today = timezone.localdate()
    city = City.objects.filter(active=True).order_by("name").first()
    school = School.objects.filter(active=True).order_by("name").first()
    cats = list(Category.objects.order_by("name")[:2])
    product = Product.objects.order_by("name").first()
    rows = [
        # (days ago, revenue, cost, orders, units)
        (1, "100.00", "99.95", 1, 2),      # margin 0.05% -> half-even 0.0, not 0.1
        (3, "0.25", "0.10", 2, 3),         # average order 0.125 -> half-even 0.12
        (10, "1234.50", "800.25", 5, 9),
        (40, "300.00", "450.00", 2, 2),    # loss
        (200, "999.99", "500.00", 3, 4),   # only in long ranges
    ]
    for ago, rev, cost, orders, units in rows:
        day = today - dt.timedelta(days=ago)
        DailySchoolTotal.objects.create(date=day, city=city, school=school, revenue=Decimal(rev), cost=Decimal(cost),
                                        orders=orders, units=units)
        for cat in cats:
            DailySalesSummary.objects.create(date=day, city=city, school=school, category=cat, revenue=Decimal(rev),
                                             cost=Decimal(cost), orders=orders, units=units)
        DailyProductTotal.objects.create(date=day, city=city, school=school, category=cats[0], product=product,
                                         revenue=Decimal(rev), cost=Decimal(cost), units=units)
    return {"city": str(city.id), "school": str(school.id), "category": str(cats[0].id), "today": today}


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


def run(view_key, params, role, engine, refs_holder):
    out = None
    try:
        with transaction.atomic():
            refs = seed()
            refs_holder.update(refs)
            user = User.objects.create(username=f"parity_{role.lower()}_{uuid.uuid4().hex[:6]}", role=role)
            q = {k: (refs[v[1:]] if isinstance(v, str) and v.startswith("@") else v) for k, v in params.items()}
            q = {k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in q.items()}
            view_cls, fn = VIEWS[view_key]
            if engine == "django":
                with mock.patch.object(boss_views, "cache", NoCache()):
                    req = APIRequestFactory().get(f"/api/panel/boss/{view_key}/", q)
                    force_authenticate(req, user=user)
                    res = view_cls.as_view()(req)
                    res.render()
                    out = (res.status_code, json.loads(res.content))
            else:
                with connection.cursor() as cur:
                    cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
                    if fn == "boss_filters":
                        cur.execute("select store_pay.boss_filters()")
                    else:
                        cur.execute(f"select store_pay.{fn}(%s, %s, %s, %s, %s)",
                                    [q.get("date_from") or q.get("from") or "", q.get("date_to") or q.get("to") or "",
                                     q.get("city") or None, q.get("school") or None, q.get("category") or None])
                    r = cur.fetchone()[0]
                    r = r if isinstance(r, dict) else json.loads(r)
                    out = (r["status"], r["body"])
            raise Rollback
    except Rollback:
        pass
    return out


def d(days):
    return lambda refs: (refs["today"] - dt.timedelta(days=days)).isoformat()


RANGES = {
    "default range": {},
    "last 7 days": {"date_from": "-7"},
    "90 days (daily)": {"date_from": "-90"},
    "120 days (weekly)": {"date_from": "-120"},
    "500 days (monthly)": {"date_from": "-500"},
    "range with no sales": {"date_from": "-2000", "date_to": "-1500"},
    "from after to": {"date_from": "-1", "date_to": "-5"},
    "city filter": {"date_from": "-60", "city": "@city"},
    "school filter": {"date_from": "-60", "school": "@school"},
    "category filter": {"date_from": "-60", "category": "@category"},
    "all filters": {"date_from": "-400", "city": "@city", "school": "@school", "category": "@category"},
    "old param names": {"from": "-30", "to": "0"},
    "single day: margin tie 0.05%": {"date_from": "-1", "date_to": "-1"},
    "single day: average tie 0.125": {"date_from": "-3", "date_to": "-3"},
}

same = different = total = 0
holder = {}
today = timezone.localdate()
for view_key in VIEWS:
    for range_name, raw in (RANGES.items() if view_key != "filters" else [("filters", {})]):
        params = {}
        for k, v in raw.items():
            if isinstance(v, str) and v.lstrip("-").isdigit():
                params[k] = (today - dt.timedelta(days=abs(int(v)))).isoformat()
            else:
                params[k] = v
        for role in (["BOSS", "ADMIN"] if range_name in ("default range", "filters") else ["BOSS"]):
            total += 1
            a = run(view_key, params, role, "django", holder)
            b = run(view_key, params, role, "supabase", holder)
            if a == b:
                same += 1
            else:
                different += 1
                print(f"DIFF {view_key} / {range_name} / {role}\n   django:   {json.dumps(a)[:700]}\n   supabase: {json.dumps(b)[:700]}")
print(f"PARITY: {same} same, {different} different, out of {total} requests")
