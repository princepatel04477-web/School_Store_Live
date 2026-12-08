"""Worker-restart drill for the 15-minute online-payment hold. Disposable database and Redis only.

    python manage.py shell -c "exec(open('../supabase/reservation_drill.py', encoding='utf-8').read())"

Needs DATABASE_URL and REDIS_URL pointing at throwaway services: it FLUSHES the Redis broker and result DBs.
Runs real Celery workers (solo pool, as deploy/run.ps1 does) through supabase/reservation_drill_app.py.

  A  unpaid ONLINE order, hold already expired          -> must release its stock exactly once
  B  ONLINE order, payment confirmed (PAID, CONFIRMED)  -> must keep its allocation
  C  unpaid ONLINE order, hold expires during the drill -> its delayed task survives a killed worker

1. Worker 1 receives the delayed release tasks (checkout's apply_async countdown) and is killed hard
   before they are due. Nothing has run; the messages sit unacknowledged in Redis.
2. While no worker runs, the beat sweep is published. Worker 2 starts and runs it (releases A). Worker 2
   then idles for 60 s: on Windows the solo worker never hands the killed worker's messages back.
   C's hold passes and the next sweep releases C. The stuck messages are then put back by hand, as an
   event-loop worker would after the visibility timeout, and run late.
3. A third sweep and duplicate release tasks are published. Everything after the first release is a no-op.
"""

import json
import re
import os
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import redis
from celery.result import AsyncResult
from django.conf import settings
from django.utils import timezone

from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from inventory.models import StockBalance, StockMovement
from orders.models import Order, OrderItem, OrderStatusEvent
from orders.tasks import release_expired_reservation, sweep_expired_reservations
from schools.models import City, School, Student

assert not settings.CELERY_TASK_ALWAYS_EAGER, "the drill needs a real broker"
BACKEND = Path(settings.BASE_DIR)
HERE = BACKEND.parent / "supabase"
LOGS = Path(os.environ.get("DRILL_LOG_DIR", HERE))
TAG = uuid.uuid4().hex[:6]
broker = redis.Redis.from_url(settings.CELERY_BROKER_URL)
results_db = redis.Redis.from_url(settings.CELERY_RESULT_BACKEND)
broker.flushdb()
results_db.flushdb()
# Clear expired online orders other runs left on this database, so the drill's sweeps only meet its own.
print("pre-drill sweep (inline) released", len([r for r in sweep_expired_reservations() if r]), "leftover orders")

city = City.objects.create(name=f"Drill City {TAG}", code=f"DC{TAG}", state="Gujarat", active=True)
school = School.objects.create(name=f"Drill School {TAG}", code=f"DS{TAG}", city=city)
parent = User.objects.create(username=f"drill_parent_{TAG}", role="PARENT")
cat = Category.objects.create(name=f"Drill {TAG}", slug=f"drill-{TAG}")
prod = Product.objects.create(category=cat, name=f"Drill Shirt {TAG}", cost_price=Decimal("100"), selling_price=Decimal("250"))
variant = ProductVariant.objects.create(product=prod, size="28", sku=f"DR-28-{TAG}", active=True)
kid = Student.objects.create(name="Drill Child", gr_number=f"DR{TAG}", section="A", school=school, city=city,
                             class_name="5", gender="MALE", parent=parent)
START_STOCK = 20
balance = StockBalance.objects.create(city=city, variant=variant, stock_quantity=START_STOCK)


def place(label, qty, **fields):
    """An order as checkout leaves it: stock taken with an ORDER_PLACED movement."""
    order = Order.objects.create(order_number=f"ORD-DR{TAG}{label}", idempotency_key=f"dr-{TAG}-{label}",
                                 placed_by=parent, placed_by_role="PARENT", payer=parent, parent=parent, student=kid,
                                 school=school, city=city, payment_method="ONLINE", subtotal=Decimal(250 * qty),
                                 total=Decimal(250 * qty), delivery_details={}, **fields)
    OrderItem.objects.create(order=order, variant=variant, category=cat, quantity=qty,
                             unit_price_snapshot=Decimal("250"), unit_cost_snapshot=Decimal("100"))
    StockBalance.objects.filter(pk=balance.pk).update(stock_quantity=balance.__class__.objects.get(pk=balance.pk).stock_quantity - qty)
    StockMovement.objects.create(variant=variant, city=city, school=school, quantity_change=-qty,
                                 reason="ORDER_PLACED", reference_order=order)
    return order


def state():
    out = {"stock": StockBalance.objects.get(pk=balance.pk).stock_quantity,
           "redis_unacked": broker.hlen("unacked"), "redis_queued": broker.llen("celery")}
    for label, order in ORDERS.items():
        order.refresh_from_db()
        out[label] = {
            "status": order.status, "payment_status": order.payment_status,
            "release_movements": list(StockMovement.objects.filter(reference_order=order, reason="ORDER_CANCELLED")
                                      .values_list("quantity_change", flat=True)),
            "expiry_events": OrderStatusEvent.objects.filter(order=order, note="Payment reservation expired.").count(),
        }
    return out


def start_worker(name):
    log = LOGS / f"reservation_drill_{name}.log"
    log.unlink(missing_ok=True)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(BACKEND), str(HERE)]))
    proc = subprocess.Popen([sys.executable, "-m", "celery", "-A", "reservation_drill_app", "worker", "--pool=solo",
                             "-l", "info", "-n", f"{name}@drill", "-f", str(log)], cwd=str(BACKEND), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for(log, r"@drill ready\.", 1, 90)
    return proc, log


def wait_for(log, text, count, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if log.exists() and len(re.findall(text, log.read_text(encoding="utf-8", errors="replace"))) >= count:
            return
        time.sleep(0.5)
    raise TimeoutError(f"{log.name}: wanted {count} x {text!r}")


def kill(proc):
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    proc.wait(timeout=30)


def outcome(task_id, timeout=120):
    return AsyncResult(task_id).get(timeout=timeout, propagate=False)


def show(title, data):
    print(f"== {title}")
    print(json.dumps(data, default=str, indent=1))


now = timezone.now()
ORDERS = {
    "A_unpaid_expired": place("A", 2, status="PLACED", payment_status="PENDING", hold_expires_at=now - timedelta(minutes=1)),
    "B_paid": place("B", 3, status="CONFIRMED", payment_status="PAID", hold_expires_at=now - timedelta(minutes=1)),
}
show("0. after checkout", state())

print("== 1. worker 1 receives the delayed release tasks, then is killed before they are due")
w1, log1 = start_worker("worker1")
ORDERS["C_unpaid_later"] = place("C", 4, status="PLACED", payment_status="PENDING",
                                 hold_expires_at=timezone.now() + timedelta(seconds=35))
delayed = {
    "A": release_expired_reservation.apply_async(args=[str(ORDERS["A_unpaid_expired"].id)], countdown=15).id,
    "B": release_expired_reservation.apply_async(args=[str(ORDERS["B_paid"].id)], countdown=15).id,
    "C": release_expired_reservation.apply_async(args=[str(ORDERS["C_unpaid_later"].id)], countdown=40).id,
}
wait_for(log1, r"Task orders\.tasks\.release_expired_reservation\[[0-9a-f-]+\] received", 3, 30)
kill(w1)
killed_state = state()
show("1. worker 1 killed (taskkill /F)", killed_state)

print("== 2. beat publishes the sweep while no worker runs; worker 2 starts")
sweep1 = sweep_expired_reservations.delay().id
w2, log2 = start_worker("worker2")
sweep1_result = outcome(sweep1)
after_sweep = state()
show(f"2a. first sweep returned {sweep1_result}", after_sweep)

time.sleep(60)  # three visibility timeouts with worker 2 idle
idle_state = state()
show("2b. after 60 s idle: are the killed worker's messages handed back?", idle_state)

C_order = ORDERS["C_unpaid_later"]
C_order.refresh_from_db()
time.sleep(max(0.0, (C_order.hold_expires_at - timezone.now()).total_seconds()) + 1)
sweep2 = outcome(sweep_expired_reservations.delay().id)
after_sweep2 = state()
show(f"2c. C's hold has passed; next beat sweep returned {sweep2}", after_sweep2)

# What an event-loop worker (Linux, prefork) would do after the visibility timeout: put each held
# message back on the queue. Done by hand here because the Windows solo worker never does it.
with release_expired_reservation.app.connection_for_write() as conn:
    stuck_tags = [t.decode() for t in broker.hkeys("unacked")]
    for tag in stuck_tags:
        conn.default_channel.qos.restore_by_tag(tag)
redelivered = {k: outcome(v) for k, v in delayed.items()}
after_redelivery = state()
show(f"2d. {len(stuck_tags)} stuck messages put back by hand and run: {redelivered}", after_redelivery)

print("== 3. next beat sweep and duplicate deliveries")
sweep3 = outcome(sweep_expired_reservations.delay().id)
dupes = {k: outcome(release_expired_reservation.delay(str(o.id)).id) for k, o in ORDERS.items()}
time.sleep(3)  # let the order-status push tasks finish before the worker goes
kill(w2)
final = state()
show(f"3. third sweep {sweep3}; duplicates {dupes}", final)

A, B, C = final["A_unpaid_expired"], final["B_paid"], final["C_unpaid_later"]
checks = {
    "nothing ran while worker 1 held the tasks": killed_state["A_unpaid_expired"]["status"] == "PLACED"
    and killed_state["stock"] == START_STOCK - 9 and killed_state["redis_unacked"] == 3,
    "first sweep released A, not C yet": after_sweep["A_unpaid_expired"]["release_movements"] == [2]
    and after_sweep["C_unpaid_later"]["status"] == "PLACED",
    "Windows solo worker left the killed worker's 3 messages stuck": idle_state["redis_unacked"] == 3,
    "second sweep released C once its hold passed": after_sweep2["C_unpaid_later"]["release_movements"] == [4],
    "late redelivered tasks are no-ops": redelivered == {"A": False, "B": False, "C": False},
    "third sweep and duplicates are no-ops": not any(dupes.values())
    and {k: v["release_movements"] for k, v in final.items() if k in ORDERS}
    == {k: v["release_movements"] for k, v in after_redelivery.items() if k in ORDERS},
    "A released exactly once": A["status"] == "CANCELLED" and A["release_movements"] == [2] and A["expiry_events"] == 1,
    "C released exactly once": C["status"] == "CANCELLED" and C["release_movements"] == [4] and C["expiry_events"] == 1,
    "B keeps its allocation": B["status"] == "CONFIRMED" and B["payment_status"] == "PAID" and B["release_movements"] == [],
    "stock = start - B only": final["stock"] == START_STOCK - 3,
    "no message left in Redis": final["redis_unacked"] == 0 and final["redis_queued"] == 0,
}
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
print(f"RESERVATION DRILL: {sum(checks.values())}/{len(checks)} checks passed (tag {TAG}); logs {log1} {log2}")
