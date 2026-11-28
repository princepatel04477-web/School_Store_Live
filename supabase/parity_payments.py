"""Compare Supabase's payment functions (supabase/store_pay.sql) with Django's, scenario by scenario.

Run inside a Django environment whose database has the store_pay schema (the test copy):
    python manage.py shell -c "exec(open('/tmp/parity_payments.py').read())"

Every scenario builds the same order twice inside a transaction that is rolled back: once
processed by Django (orders/status.py, orders/webhooks.py) and once by the Supabase function.
All rows the two write (order, payment attempts, reviews, status events, audit log, payment
events, follow-up jobs) are compared. Nothing is left behind in the database.
"""

import hashlib
import hmac
import json
import time
import uuid
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from django.test import RequestFactory, override_settings

from accounts.models import User
from common.models import AuditLog
from orders import tasks as order_tasks
from orders.models import Order, OrderStatusEvent, PaymentAttempt, PaymentEvent, PaymentReview
from orders.status import apply_provider_payment
from orders.webhooks import razorpay_webhook
from schools.models import Student

SECRET = "parity-webhook-secret"
UUID_TEXT = __import__("re").compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class Rollback(Exception):
    pass


def base_refs():
    student = Student.objects.select_related("school").first()
    user = User.objects.filter(role=User.Role.BOSS).order_by("username").first() or User.objects.first()
    assert student and user, "the test database needs at least one student and one user"
    return student, user


def make_order(spec, student, user):
    order = Order.objects.create(
        order_number="ORD-PARITY-1",
        idempotency_key=f"parity-{uuid.uuid4().hex}",
        placed_by=user, placed_by_role=user.role, payer=user, student=student,
        school_id=student.school_id, city_id=student.city_id or student.school.city_id,
        subtotal=Decimal(spec.get("total", "450.00")), total=Decimal(spec.get("total", "450.00")),
        status=spec.get("status", "PLACED"), payment_status=spec.get("payment_status", "PENDING"),
        payment_method=spec.get("method", "ONLINE"), razorpay_order_id=spec.get("rzp_order", "order_PARITY1"),
        razorpay_payment_id=spec.get("paid_with", ""), delivery_details={},
    )
    for att in spec.get("attempts", []):
        PaymentAttempt.objects.create(order=order, razorpay_payment_id=att["id"], status=att["status"],
                                      amount_paise=att.get("amount", int(order.total * 100)), currency="INR",
                                      last_source="VERIFY")
    if spec.get("other_order_attempt"):
        other = Order.objects.create(
            order_number="ORD-PARITY-2", idempotency_key=f"parity-{uuid.uuid4().hex}",
            placed_by=user, placed_by_role=user.role, student=student, school_id=student.school_id,
            city_id=order.city_id, subtotal=order.total, total=order.total, status="PLACED",
            payment_status="PENDING", payment_method="ONLINE", razorpay_order_id="order_OTHER", delivery_details={})
        PaymentAttempt.objects.create(order=other, razorpay_payment_id=spec["other_order_attempt"], status="CREATED",
                                      amount_paise=45000, currency="INR", last_source="VERIFY")
    return order


def run_on_commit_recorded():
    """Run Django's pending on-commit callbacks with the Celery calls recorded, not sent."""
    calls = []
    with mock.patch.object(order_tasks.refresh_order_summary, "delay",
                           side_effect=lambda oid: calls.append(("refresh_order_summary", {}))), \
         mock.patch.object(order_tasks.send_order_status_push, "delay",
                           side_effect=lambda oid, st: calls.append(("send_order_status_push", {"status": st}))):
        for _sids, func, *_ in list(connection.run_on_commit):
            func()
    connection.run_on_commit.clear()
    return calls


def snapshot(order_ids, side_effects, started):
    def rows(qs, fields):
        # Order ids differ between the two runs, so they are masked wherever they appear in text.
        def text(v):
            return None if v is None else UUID_TEXT.sub("<id>", str(v))
        return sorted([tuple(text(r[f]) for f in fields) for r in qs.values(*fields)])
    ids = [str(i) for i in order_ids]
    return {
        "orders": rows(Order.objects.filter(id__in=order_ids),
                       ["order_number", "status", "payment_status", "razorpay_payment_id", "payment_method"]),
        "attempts": rows(PaymentAttempt.objects.filter(order_id__in=order_ids),
                         ["razorpay_payment_id", "status", "method", "amount_paise", "currency", "error_code",
                          "error_reason", "last_source"]),
        "first_seen_before_start": sorted(
            str(a.razorpay_payment_id) for a in PaymentAttempt.objects.filter(order_id__in=order_ids)
            if a.first_seen_at.timestamp() < started - 5),
        "reviews": rows(PaymentReview.objects.filter(order_id__in=order_ids), ["reason", "payment_id", "notes"]),
        "status_events": rows(OrderStatusEvent.objects.filter(order_id__in=order_ids, timestamp__gte=STARTED_AT),
                              ["status", "note", "changed_by_id"]),
        "audit": rows(AuditLog.objects.filter(target_id__in=ids, created_at__gte=STARTED_AT),
                      ["action", "actor_username", "target_type", "details"]),
        "side_effects": sorted(json.dumps(s, sort_keys=True) for s in side_effects),
    }


def outbox_rows(order_ids):
    with connection.cursor() as cur:
        cur.execute("select kind, data from store_pay.outbox where order_id = any(%s::uuid[])", [[str(i) for i in order_ids]])
        return [(k, d if isinstance(d, dict) else json.loads(d)) for k, d in cur.fetchall()]


def run_scenario(name, spec, steps, engine):
    student, user = base_refs()
    result = {}
    try:
        with transaction.atomic():
            order = make_order(spec, student, user)
            order_ids = list(Order.objects.filter(order_number__startswith="ORD-PARITY-").values_list("id", flat=True))
            started = time.time()
            side = []
            returned = []
            for entity in steps:
                changed_by = user.id if spec.get("as_user") else None
                if engine == "django":
                    attempt = apply_provider_payment(order.id, entity, spec.get("source", "WEBHOOK"),
                                                     changed_by=user if spec.get("as_user") else None)
                    side += run_on_commit_recorded()
                    returned.append(attempt is not None)
                else:
                    with connection.cursor() as cur:
                        cur.execute("select store_pay.apply_provider_payment(%s, %s::jsonb, %s, %s)",
                                    [str(order.id), json.dumps(entity), spec.get("source", "WEBHOOK"), changed_by])
                        returned.append(cur.fetchone()[0] is not None)
            if engine == "supabase":
                side = outbox_rows(order_ids)
            result = snapshot(order_ids, side, started)
            result["returned"] = returned
            raise Rollback
    except Rollback:
        pass
    return result


def signed(body):
    return hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()


def run_webhook(name, spec, deliveries, engine):
    student, user = base_refs()
    result = {}
    try:
        with transaction.atomic():
            order = make_order(spec, student, user)
            order_ids = list(Order.objects.filter(order_number__startswith="ORD-PARITY-").values_list("id", flat=True))
            if engine == "supabase":
                with connection.cursor() as cur:
                    cur.execute("insert into store_pay.config (key, value) values ('razorpay_webhook_secret', %s) "
                                "on conflict (key) do update set value = excluded.value", [SECRET])
            started = time.time()
            answers = []
            side = []
            for d in deliveries:
                body = d["body"] if isinstance(d["body"], str) else json.dumps(d["body"]).replace("{ORDER_ID}", str(order.id))
                sig = d.get("signature", signed(body))
                if engine == "django":
                    req = RequestFactory().post("/api/payments/razorpay/webhook/", data=body, content_type="application/json",
                                                HTTP_X_RAZORPAY_SIGNATURE=sig, HTTP_X_RAZORPAY_EVENT_ID=d.get("event_id", ""))
                    with override_settings(RAZORPAY_WEBHOOK_SECRET=SECRET):
                        res = razorpay_webhook(req)
                    side += run_on_commit_recorded()
                    answers.append((res.status_code, json.loads(res.content)))
                else:
                    with connection.cursor() as cur:
                        cur.execute("select store_pay.razorpay_webhook(%s, %s, %s)", [body, sig, d.get("event_id", "")])
                        out = cur.fetchone()[0]
                        out = out if isinstance(out, dict) else json.loads(out)
                        answers.append((out["status"], out["body"]))
            if engine == "supabase":
                side = outbox_rows(order_ids)
            result = snapshot(order_ids, side, started)
            result["answers"] = answers
            ev_fields = ["event_id", "event_type", "razorpay_order_id", "razorpay_payment_id", "amount", "currency",
                         "state", "tries"]
            result["events"] = sorted(tuple(str(r[f]) for f in ev_fields)
                                      for r in PaymentEvent.objects.filter(event_id__startswith="evt_parity").values(*ev_fields))
            result["event_errors"] = sorted(bool(e) for e in PaymentEvent.objects.filter(
                event_id__startswith="evt_parity").values_list("last_error", flat=True))
            raise Rollback
    except Rollback:
        pass
    return result


def pay(pid="pay_P1", status="captured", amount=45000, order_id="order_PARITY1", **extra):
    entity = {"id": pid, "order_id": order_id, "amount": amount, "currency": "INR", "status": status, "method": "upi"}
    entity.update(extra)
    return entity


SCENARIOS = {
    "captured, matching, placed order": ({}, [pay()]),
    "authorized then captured": ({}, [pay(status="authorized"), pay(status="captured")]),
    "failed with reason": ({}, [pay(status="failed", error_code="BAD_REQUEST_ERROR", error_description="Card declined")]),
    "amount mismatch": ({}, [pay(amount=40000)]),
    "other razorpay order id": ({}, [pay(order_id="order_SOMEONE_ELSE")]),
    "no order id in payment": ({}, [{"id": "pay_P1", "amount": 45000, "status": "captured"}]),
    "missing payment id": ({}, [{"order_id": "order_PARITY1", "amount": 45000, "status": "captured"}]),
    "duplicate payment on paid order": ({"payment_status": "PAID", "status": "CONFIRMED", "paid_with": "pay_OLD",
                                         "attempts": [{"id": "pay_OLD", "status": "CAPTURED"}]}, [pay(pid="pay_NEW")]),
    "payment after cancellation": ({"status": "CANCELLED"}, [pay()]),
    "payment on cash-on-delivery order": ({"method": "COD"}, [pay()]),
    "payment on confirmed unpaid order": ({"status": "CONFIRMED"}, [pay()]),
    "captured never downgraded": ({}, [pay(), pay(status="failed")]),
    "captured then refunded": ({}, [pay(), pay(status="refunded")]),
    "payment already on another order": ({"other_order_attempt": "pay_P1"}, [pay()]),
    "wrong currency": ({}, [pay(currency="USD")]),
    "provider created_at in the past": ({}, [pay(status="authorized", created_at=1700000000)]),
    "unknown status": ({}, [pay(status="created")]),
    "null method and errors": ({}, [pay(method=None, error_code=None, error_description=None)]),
    "staff user recorded on events": ({"status": "CANCELLED", "as_user": True, "source": "VERIFY"}, [pay()]),
    "total with paise": ({"total": "449.50"}, [pay(amount=44950)]),
}


def wh(event, evt_id, payment=None, order=None):
    payload = {}
    if payment is not None:
        payload["payment"] = {"entity": payment}
    if order is not None:
        payload["order"] = {"entity": order}
    return {"body": {"event": event, "payload": payload}, "event_id": evt_id}


WEBHOOKS = {
    "bad signature": ({}, [dict(wh("payment.captured", "evt_parity_1", pay()), signature="nope")]),
    "invalid json": ({}, [{"body": "{not json", "event_id": "evt_parity_2"}]),
    "missing event id": ({}, [{"body": {"event": "payment.captured", "payload": {"payment": {"entity": pay()}}}}]),
    "event id from body": ({}, [{"body": {"event_id": "evt_parity_body", "event": "payment.captured",
                                          "payload": {"payment": {"entity": pay()}}}}]),
    "captured, matched by order id": ({}, [wh("payment.captured", "evt_parity_3", pay())]),
    "captured, matched by notes": ({"rzp_order": ""}, [wh("payment.captured", "evt_parity_4",
                                                       pay(order_id="", notes={"store_order_id": "{ORDER_ID}"}))]),
    "unmatched order": ({}, [wh("payment.captured", "evt_parity_5", pay(order_id="order_NOBODY"))]),
    "same event delivered twice": ({}, [wh("payment.captured", "evt_parity_6", pay()),
                                        wh("payment.captured", "evt_parity_6", pay())]),
    "ignored event type": ({}, [wh("refund.created", "evt_parity_7", pay())]),
    "order.paid without payment": ({}, [wh("order.paid", "evt_parity_8", None,
                                           {"id": "order_PARITY1", "amount": 45000, "currency": "INR"})]),
    "payment.failed without status": ({}, [wh("payment.failed", "evt_parity_9",
                                              {"id": "pay_F1", "order_id": "order_PARITY1", "amount": 45000})]),
    "bad store_order_id in notes": ({"rzp_order": ""}, [wh("payment.captured", "evt_parity_10",
                                                        pay(order_id="", notes={"store_order_id": "not-a-uuid"}))]),
    "authorized then captured events": ({}, [wh("payment.authorized", "evt_parity_11", pay(status="authorized")),
                                             wh("payment.captured", "evt_parity_12", pay())]),
}

from django.utils import timezone  # noqa: E402

STARTED_AT = timezone.now()
same = different = 0
for name, (spec, steps) in SCENARIOS.items():
    d, s = run_scenario(name, spec, steps, "django"), run_scenario(name, spec, steps, "supabase")
    if d == s:
        same += 1
    else:
        different += 1
        print(f"DIFF payment: {name}")
        for k in d:
            if d[k] != s.get(k):
                print(f"   {k}:\n     django:   {d[k]}\n     supabase: {s.get(k)}")
for name, (spec, deliveries) in WEBHOOKS.items():
    d, s = run_webhook(name, spec, deliveries, "django"), run_webhook(name, spec, deliveries, "supabase")
    if d == s:
        same += 1
    else:
        different += 1
        print(f"DIFF webhook: {name}")
        for k in d:
            if d[k] != s.get(k):
                print(f"   {k}:\n     django:   {d[k]}\n     supabase: {s.get(k)}")
print(f"PARITY: {same} same, {different} different, out of {len(SCENARIOS) + len(WEBHOOKS)} scenarios")
