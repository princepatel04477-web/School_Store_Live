"""Compare Supabase's checkout payment steps (supabase/store_checkout.sql) with Django's OrderViewSet.

Run inside a Django environment whose database has store_pay + store_checkout (the test copy):
    python manage.py shell -c "exec(open('/tmp/parity_checkout.py').read())"

Each scenario builds the same users and order twice inside a transaction that is rolled back, calls the
Django action (payment / verify-payment / reconcile-payment / switch-to-cod) and the Supabase function
as the same signed-in user, and compares the HTTP status, the JSON answer and every row written.
Razorpay is replaced by the same canned answers on both sides; no real Razorpay call is made.
"""

import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import supabase_auth
from accounts.models import User
from orders import tasks as order_tasks
from orders.models import Order, OrderStatusEvent, PaymentAttempt, PaymentReview
from orders.payment import RazorpayGateway
from orders.views import OrderViewSet
from schools.models import Student

KEY_ID, KEY_SECRET, HOOK_SECRET = "rzp_test_parity", "parity-key-secret", "parity-hook-secret"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TS_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")
ORD_RE = re.compile(r"ORD-PARITY-[A-Z0-9]+")


class Rollback(Exception):
    pass


def norm(value):
    """Mask ids, times and order numbers, which differ between the two runs."""
    text = json.dumps(value, sort_keys=True, default=str)
    text = UUID_RE.sub("<id>", text)
    text = TS_RE.sub("<time>", text)
    return json.loads(ORD_RE.sub("<order>", text))


def sorted_items(body):
    if isinstance(body, dict) and isinstance(body.get("items"), list):
        body = {**body, "items": sorted(body["items"], key=lambda i: json.dumps(i, sort_keys=True))}
    return body


def fixture(spec):
    student = Student.objects.select_related("school").first()
    school_id, city_id = student.school_id, student.city_id or student.school.city_id

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{uuid.uuid4().hex[:6]}", role=role, phone="9800000000",
                                   first_name=name.title(), last_name="Tester", **kw)

    users = {
        "parent": user("parent", "PARENT"), "other_parent": user("other", "PARENT"),
        "teacher": user("teacher", "TEACHER", school_id=school_id), "retailer": user("retail", "RETAILER"),
        "boss": user("boss", "BOSS"),
    }
    student.parent = users["parent"]
    student.save(update_fields=["parent"])
    now = timezone.now()
    order = Order.objects.create(
        order_number=f"ORD-PARITY-{uuid.uuid4().hex[:8].upper()}", idempotency_key=f"parity-{uuid.uuid4().hex}",
        placed_by=users["parent"], placed_by_role="PARENT", payer=users["parent"], parent=users["parent"],
        student=student, school_id=school_id, city_id=city_id, subtotal=Decimal("450.00"), total=Decimal("450.00"),
        status=spec.get("status", "PLACED"), payment_status=spec.get("payment_status", "PENDING"),
        payment_method=spec.get("method", "ONLINE"), razorpay_order_id=spec.get("rzp_order", ""),
        razorpay_payment_id=spec.get("paid_with", ""), delivery_details={},
        hold_expires_at=(now + timedelta(minutes=spec["hold_minutes"])) if "hold_minutes" in spec else
                        (now + timedelta(minutes=15) if spec.get("method", "ONLINE") == "ONLINE" else None),
        payment_checked_at=now if spec.get("fresh_check") else None,
        payment_check_ok=True if spec.get("fresh_check") else None,
    )
    for att in spec.get("attempts", []):
        PaymentAttempt.objects.create(order=order, razorpay_payment_id=att["id"], status=att["status"],
                                      amount_paise=45000, currency="INR", last_source="VERIFY")
    return order, users


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


def provider_payment(pid, status, rzp_order):
    return {"id": pid, "order_id": rzp_order, "amount": 45000, "currency": "INR", "status": status, "method": "upi",
            "error_code": "BAD_REQUEST_ERROR" if status == "failed" else None,
            "error_description": "Payment declined" if status == "failed" else None}


def fake_rzp_sql(rz):
    """A store_pay._rzp that answers like the canned Razorpay of this scenario (rolled back afterwards)."""
    cases = []
    if rz.get("create") == "fail":
        cases.append("WHEN p_method = 'POST' AND p_path = '/v1/orders' THEN RAISE EXCEPTION 'down';")
    else:
        cases.append(f"WHEN p_method = 'POST' AND p_path = '/v1/orders' THEN RETURN '{json.dumps({'id': rz.get('create', 'order_NEW1')})}'::jsonb;")
    if rz.get("payments") == "fail":
        cases.append("WHEN p_path LIKE '/v1/orders/%/payments' THEN RAISE EXCEPTION 'down';")
    else:
        cases.append(f"WHEN p_path LIKE '/v1/orders/%/payments' THEN RETURN '{json.dumps({'items': rz.get('payments', [])})}'::jsonb;")
    if rz.get("payment") == "fail":
        cases.append("WHEN p_path LIKE '/v1/payments/%' THEN RAISE EXCEPTION 'down';")
    else:
        cases.append(f"WHEN p_path LIKE '/v1/payments/%' THEN RETURN '{json.dumps(rz.get('payment', {}))}'::jsonb;")
    body = "BEGIN CASE " + " ".join(cases) + " ELSE RAISE EXCEPTION 'unexpected %', p_path; END CASE; END"
    return ("CREATE OR REPLACE FUNCTION store_pay._rzp(p_method text, p_path text, p_body jsonb DEFAULT NULL) "
            f"RETURNS jsonb LANGUAGE plpgsql AS $fake${body}$fake$")


def django_gateway(rz):
    def create_order(self, order):
        if rz.get("create") == "fail":
            raise RuntimeError("down")
        return {"id": rz.get("create", "order_NEW1")}

    def fetch_order_payments(self, rzp_order):
        if rz.get("payments") == "fail":
            raise RuntimeError("down")
        return list(rz.get("payments", []))

    def fetch_payment(self, pid):
        if rz.get("payment") == "fail":
            raise RuntimeError("down")
        return dict(rz.get("payment", {}))

    return [mock.patch.object(RazorpayGateway, "create_order", create_order),
            mock.patch.object(RazorpayGateway, "fetch_order_payments", fetch_order_payments),
            mock.patch.object(RazorpayGateway, "fetch_payment", fetch_payment),
            mock.patch.object(RazorpayGateway, "is_usable", lambda self: True)]


def rows(order_id):
    o = Order.objects.get(pk=order_id)
    return {
        "order": norm({f: getattr(o, f) for f in ("status", "payment_status", "payment_method", "razorpay_order_id",
                                                 "razorpay_payment_id", "razorpay_signature", "payment_check_ok")}),
        "order_flags": {"hold_cleared": o.hold_expires_at is None, "checked": o.payment_checked_at is not None,
                        "failed_since": o.payment_check_failed_since is not None},
        "attempts": sorted(norm(list(PaymentAttempt.objects.filter(order_id=order_id).values(
            "razorpay_payment_id", "status", "method", "amount_paise", "error_code", "error_reason", "last_source"))),
            key=json.dumps),
        "reviews": sorted(norm(list(PaymentReview.objects.filter(order_id=order_id).values("reason", "payment_id", "notes"))),
                          key=json.dumps),
        "events": sorted(norm(list(OrderStatusEvent.objects.filter(order_id=order_id).values("status", "note"))),
                         key=json.dumps),
    }


def run(spec, action, as_user, data, engine, repeat=1):
    out = {}
    try:
        with transaction.atomic():
            order, users = fixture(spec)
            user = users[as_user]
            rz = dict(spec.get("rz", {}))
            for k in ("payments",):
                if isinstance(rz.get(k), list):
                    rz[k] = [provider_payment(p[0], p[1], spec.get("rzp_order") or "order_NEW1") for p in rz[k]]
            if isinstance(rz.get("payment"), tuple):
                rz["payment"] = provider_payment(rz["payment"][0], rz["payment"][1], spec.get("rzp_order") or "order_NEW1")
            body = dict(data or {})
            if "sign" in body:
                pid = body.pop("sign")
                body["razorpay_payment_id"] = pid
                body["razorpay_signature"] = hmac.new(KEY_SECRET.encode(), f"{spec.get('rzp_order', '')}|{pid}".encode(),
                                                      hashlib.sha256).hexdigest()
            answers = []
            for _ in range(repeat):
                if engine == "django":
                    patches = django_gateway(rz)
                    for p in patches:
                        p.start()
                    try:
                        with override_settings(RAZORPAY_KEY_ID=KEY_ID, RAZORPAY_KEY_SECRET=KEY_SECRET,
                                               RAZORPAY_WEBHOOK_SECRET=HOOK_SECRET), \
                             mock.patch.object(order_tasks.refresh_order_summary, "delay"), \
                             mock.patch.object(order_tasks.send_order_status_push, "delay"):
                            req = APIRequestFactory().post(f"/api/orders/{order.id}/{action}/", body, format="json")
                            force_authenticate(req, user=user)
                            view = OrderViewSet.as_view({"post": action.replace("-", "_").replace("reconcile_payment", "reconcile_payment")})
                            res = view(req, pk=str(order.id))
                            res.render()
                            answers.append((res.status_code, json.loads(res.content or b"{}")))
                            connection.run_on_commit.clear()
                    finally:
                        for p in patches:
                            p.stop()
                else:
                    fn = {"payment": "order_payment", "verify-payment": "order_verify_payment",
                          "reconcile-payment": "order_reconcile", "switch-to-cod": "order_switch_to_cod"}[action]
                    with connection.cursor() as cur:
                        for k, v in (("razorpay_key_id", KEY_ID), ("razorpay_key_secret", KEY_SECRET),
                                     ("razorpay_webhook_secret", HOOK_SECRET)):
                            cur.execute("insert into store_pay.config (key, value) values (%s, %s) "
                                        "on conflict (key) do update set value = excluded.value", [k, v])
                        cur.execute(fake_rzp_sql(rz))
                        cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
                        if fn == "order_verify_payment":
                            cur.execute(f"select store_pay.{fn}(%s, %s::jsonb)", [str(order.id), json.dumps(body)])
                        else:
                            cur.execute(f"select store_pay.{fn}(%s)", [str(order.id)])
                        r = cur.fetchone()[0]
                        r = r if isinstance(r, dict) else json.loads(r)
                        answers.append((r["status"], r["body"]))
            out = {"answers": [(s, norm(sorted_items(b))) for s, b in answers], **rows(order.id)}
            raise Rollback
    except Rollback:
        pass
    return out


CASES = {
    # payment
    "pay: fresh online order": ({}, "payment", "parent", None),
    "pay: existing razorpay order, provider has none": ({"rzp_order": "order_OLD1", "rz": {"payments": []}}, "payment", "parent", None),
    "pay: provider check fails": ({"rzp_order": "order_OLD1", "rz": {"payments": "fail"}}, "payment", "parent", None),
    "pay: razorpay order create fails": ({"rz": {"create": "fail"}}, "payment", "parent", None),
    "pay: already paid": ({"rzp_order": "order_OLD1", "payment_status": "PAID", "status": "CONFIRMED", "paid_with": "pay_A",
                           "attempts": [{"id": "pay_A", "status": "CAPTURED"}], "rz": {"payments": []}}, "payment", "parent", None),
    "pay: hold too short": ({"hold_minutes": 1}, "payment", "parent", None),
    "pay: hold expired": ({"hold_minutes": -5}, "payment", "parent", None),
    "pay: cancelled order": ({"status": "CANCELLED"}, "payment", "parent", None),
    "pay: cash on delivery order": ({"method": "COD"}, "payment", "parent", None),
    "pay: payment in progress": ({"attempts": [{"id": "pay_W", "status": "AUTHORIZED"}]}, "payment", "parent", None),
    "pay: another parent": ({}, "payment", "other_parent", None),
    "pay: teacher of the school, not payer": ({}, "payment", "teacher", None),
    "pay: retailer": ({}, "payment", "retailer", None),
    "pay: boss, not payer": ({}, "payment", "boss", None),
    # verify
    "verify: captured": ({"rzp_order": "order_OLD1", "rz": {"payment": ("pay_V", "captured")}}, "verify-payment", "parent", {"sign": "pay_V"}),
    "verify: authorized": ({"rzp_order": "order_OLD1", "rz": {"payment": ("pay_V", "authorized")}}, "verify-payment", "parent", {"sign": "pay_V"}),
    "verify: failed": ({"rzp_order": "order_OLD1", "rz": {"payment": ("pay_V", "failed")}}, "verify-payment", "parent", {"sign": "pay_V"}),
    "verify: bad signature": ({"rzp_order": "order_OLD1"}, "verify-payment", "parent",
                              {"razorpay_payment_id": "pay_V", "razorpay_signature": "forged"}),
    "verify: other razorpay order in body": ({"rzp_order": "order_OLD1", "rz": {"payment": ("pay_V", "captured")}},
                                             "verify-payment", "parent", {"sign": "pay_V", "razorpay_order_id": "order_CHEAP"}),
    "verify: provider unreachable": ({"rzp_order": "order_OLD1", "rz": {"payment": "fail"}}, "verify-payment", "parent", {"sign": "pay_V"}),
    "verify: no razorpay order yet": ({}, "verify-payment", "parent", {"razorpay_payment_id": "pay_V", "razorpay_signature": "x"}),
    "verify: not the payer": ({"rzp_order": "order_OLD1"}, "verify-payment", "teacher", {"sign": "pay_V"}),
    # reconcile
    "reconcile: provider has a capture": ({"rzp_order": "order_OLD1", "rz": {"payments": [("pay_R", "captured")]}},
                                          "reconcile-payment", "parent", None),
    "reconcile: provider fails": ({"rzp_order": "order_OLD1", "rz": {"payments": "fail"}}, "reconcile-payment", "parent", None),
    "reconcile: twice within 5 seconds": ({"rzp_order": "order_OLD1", "rz": {"payments": []}}, "reconcile-payment", "parent", None, 2),
    "reconcile: cash order without razorpay": ({"method": "COD"}, "reconcile-payment", "parent", None),
    "reconcile: online, no razorpay order": ({}, "reconcile-payment", "parent", None),
    # switch to cash on delivery
    "cod: online order": ({}, "switch-to-cod", "parent", None),
    "cod: already cash": ({"method": "COD"}, "switch-to-cod", "parent", None),
    "cod: provider check fails": ({"rzp_order": "order_OLD1", "rz": {"payments": "fail"}}, "switch-to-cod", "parent", None),
    "cod: hold too short": ({"hold_minutes": 1}, "switch-to-cod", "parent", None),
    "cod: paid meanwhile": ({"rzp_order": "order_OLD1", "rz": {"payments": [("pay_C", "captured")]}}, "switch-to-cod", "parent", None),
}

same = different = 0
for name, case in CASES.items():
    spec, action, as_user, data = case[:4]
    repeat = case[4] if len(case) > 4 else 1
    d = run(spec, action, as_user, data, "django", repeat)
    s = run(spec, action, as_user, data, "supabase", repeat)
    if d == s:
        same += 1
    else:
        different += 1
        print(f"DIFF {name}")
        for k in d:
            if d[k] != s.get(k):
                print(f"   {k}:\n     django:   {json.dumps(d[k])[:900]}\n     supabase: {json.dumps(s.get(k))[:900]}")
print(f"PARITY: {same} same, {different} different, out of {len(CASES)} scenarios")
