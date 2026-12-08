"""Worker-level check with real SQL: the real Worker code, a local PostgREST stand-in, a disposable database.

Run on a disposable database (never live) that has store_pay + store_stock + store_status:
    python manage.py shell -c "exec(open('../supabase/worker_real_sql.py', encoding='utf-8').read())"

The stand-in does what PostgREST does for one /rpc call: SET ROLE authenticated, put the token's claims in
request.jwt.claims, call store_api.<fn>(named args) and return its JSON with HTTP 200. It does NOT verify
the token signature or run store_api.check_request; those stay PostgREST's and are not covered here.
"""

import base64
import json
import subprocess
import tempfile
import threading
import time
import uuid
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg
from django.conf import settings

from accounts import supabase_auth
from accounts.models import User
from catalog.models import Category, Product, ProductVariant
from inventory.models import StockBalance, StockMovement, StockReceipt
from orders.models import Order, OrderItem, OrderStatusEvent
from schools.models import City, School, Student

DB = settings.DATABASES["default"]
DSN = f"host={DB['HOST']} port={DB['PORT']} dbname={DB['NAME']} user={DB['USER']} password={DB['PASSWORD']}"
TAG = uuid.uuid4().hex[:6]
PORT = 46400

city = City.objects.create(name=f"Worker City {TAG}", code=f"WC{TAG}", state="Gujarat", active=True)
school = School.objects.create(name=f"Worker School {TAG}", code=f"WS{TAG}", city=city)
admin = User.objects.create(username=f"worker_admin_{TAG}", role="ADMIN", city=city)
parent = User.objects.create(username=f"worker_parent_{TAG}", role="PARENT")
cat = Category.objects.create(name=f"Worker {TAG}", slug=f"worker-{TAG}")
prod = Product.objects.create(category=cat, name=f"Worker Shirt {TAG}", cost_price=Decimal("100"), selling_price=Decimal("250"))
v1 = ProductVariant.objects.create(product=prod, size="28", sku=f"WK-28-{TAG}", active=True)
StockBalance.objects.create(city=city, variant=v1, stock_quantity=10)
kid = Student.objects.create(name="Worker Child", gr_number=f"WK{TAG}", section="A", school=school, city=city,
                             class_name="5", gender="MALE", parent=parent)
order = Order.objects.create(order_number=f"ORD-WK{TAG}", idempotency_key=f"wk-{TAG}", placed_by=parent,
                             placed_by_role="PARENT", payer=parent, parent=parent, student=kid, school=school, city=city,
                             status="CONFIRMED", payment_method="COD", subtotal=Decimal("250"), total=Decimal("250"),
                             delivery_details={})
OrderItem.objects.create(order=order, variant=v1, category=cat, quantity=1, unit_price_snapshot=Decimal("250"),
                         unit_cost_snapshot=Decimal("100"))


def token(user):
    claims = {"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
              "app_metadata": supabase_auth.app_metadata(user)}
    enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'ES256', 'kid': 'local'})}.{enc(claims)}.unsigned"


class Shim(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        from urllib.parse import parse_qsl, urlsplit
        parts = urlsplit(self.path)
        self.answer(parts.path.removeprefix("/rpc/"), dict(parse_qsl(parts.query, keep_blank_values=True)))

    def do_POST(self):  # noqa: N802
        self.answer(self.path.removeprefix("/rpc/"),
                    json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}"))

    def answer(self, fn, args):
        claims = self.headers["Authorization"].split()[1].split(".")[1]
        claims = base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)).decode()
        named = ", ".join(f"{k} => %s" for k in args)
        values = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in args.values()]
        try:
            with psycopg.connect(DSN) as conn, conn.transaction():
                conn.execute("set local role authenticated")
                conn.execute("select set_config('request.jwt.claims', %s, true)", [claims])
                row = conn.execute(f"select store_api.{fn}({named})", values).fetchone()[0]
            out, code = json.dumps(row).encode(), 200
        except psycopg.Error as exc:
            out, code = json.dumps({"code": exc.sqlstate, "message": str(exc)}).encode(), 400
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(out)


server = ThreadingHTTPServer(("127.0.0.1", PORT), Shim)
threading.Thread(target=server.serve_forever, daemon=True).start()

RID = f"worker-{TAG}"
receipt = lambda q: {"scope": "city", "city": str(city.id), "receipt_id": RID,  # noqa: E731
                     "lines": [{"variant": str(v1.id), "quantity": q}]}
runs = [
    (admin, [
        {"label": "receipt new", "method": "POST", "path": "/api/stock-movements/product-receipt/", "body": receipt(3)},
        {"label": "receipt identical replay", "method": "POST", "path": "/api/stock-movements/product-receipt/", "body": receipt(3)},
        {"label": "receipt same key, changed quantity", "method": "POST", "path": "/api/stock-movements/product-receipt/", "body": receipt(4)},
        {"label": "PATCH status PACKED (refused)", "method": "PATCH", "path": f"/api/orders/{order.id}/", "body": {"status": "PACKED"}},
        {"label": "bulk PROCESSING (refused)", "method": "POST", "path": "/api/orders/bulk-status/",
         "body": {"order_ids": [str(order.id)], "status": "PROCESSING"}},
    ]),
    (parent, [{"label": "parent GET order", "method": "GET", "path": f"/api/orders/{order.id}/"}]),
]
here = Path(settings.BASE_DIR).parent / "supabase"
for user, reqs in runs:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(reqs, fh)
    out = subprocess.run(["node", str(here / "worker_real_sql.mjs"), f"http://127.0.0.1:{PORT}", token(user), fh.name],
                         capture_output=True, text=True, cwd=str(here))
    print(out.stdout.strip() or out.stderr)
server.shutdown()

order.refresh_from_db()
print(json.dumps({
    "receipt_rows": StockReceipt.objects.filter(receipt_id=RID).count(),
    "restock_movements": StockMovement.objects.filter(variant=v1, reason="RESTOCK").count(),
    "balance": StockBalance.objects.get(city=city, variant=v1).stock_quantity,
    "order_status_after_refusals": order.status,
    "order_events_after_refusals": OrderStatusEvent.objects.filter(order=order).count(),
}))
