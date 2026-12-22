// Run: node frontend/worker/routes.test.mjs
// Offline check of how the Worker builds its Supabase calls (no network: fetch is replaced).
import assert from 'node:assert/strict';
import worker from './index.js';

const SB = 'https://sb-test.trycloudflare.com';
const DJ = 'https://dj-test.trycloudflare.com';
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
const ES = `Bearer ${b64({ alg: 'ES256', kid: 'k' })}.${b64({ sub: 'u' })}.sig`;
const HS = `Bearer ${b64({ alg: 'HS256' })}.${b64({ user_id: 'u' })}.sig`;
const ORDER = '11111111-2222-4333-8444-555555555555';
const CITY = '66666666-7777-4888-9999-000000000000';

function env(flags) {
  const kv = { origin: DJ, sb_origin: SB, ...flags };
  return { STORE_EDGE_SECRET: 'edge', CONFIG: { get: async (k) => kv[k] ?? null }, ASSETS: { fetch: async () => new Response('app') } };
}

let calls = [];
globalThis.fetch = async (url, init = {}) => {
  calls.push({ url: String(url), init });
  if (String(url).startsWith(SB)) {
    const st = String(url).endsWith('/rpc/order_create') ? 201 : 200;
    return new Response(JSON.stringify({ status: st, body: { from: 'supabase' } }), { status: 200 });
  }
  return new Response(JSON.stringify({ from: 'django' }), { status: 200, headers: { 'content-type': 'application/json' } });
};

async function call(method, path, { auth, body, flags } = {}) {
  calls = [];
  const headers = { 'content-type': 'application/json' };
  if (auth) headers.Authorization = auth;
  const res = await worker.fetch(new Request(`https://school-store-live.colorbenz.workers.dev${path}`, { method, headers, body }), env(flags));
  return { res, text: await res.text(), calls };
}

const ON = { sb_boss: 'on', sb_checkout: 'on', sb_orders: 'on' };

// Boss: dates and filters pass through; token forwarded; answered by Supabase.
let r = await call('GET', `/api/panel/boss/kpis/?date_from=2026-11-01&city=${CITY}`, { auth: ES, flags: ON });
let u = new URL(r.calls[0].url);
assert.equal(u.origin + u.pathname, `${SB}/rpc/boss_kpis`);
assert.equal(u.searchParams.get('date_from'), '2026-11-01');
assert.equal(u.searchParams.get('date_to'), '');
assert.equal(u.searchParams.get('city'), CITY);
assert.equal(u.searchParams.get('school'), null);
assert.equal(r.calls[0].init.headers.Authorization, ES);
assert.equal(r.res.headers.get('x-served-by'), 'supabase');
// Old param names
r = await call('GET', '/api/panel/boss/charts/top-schools/?from=2026-10-01&to=2026-11-01', { auth: ES, flags: ON });
u = new URL(r.calls[0].url);
assert.equal(u.pathname, '/rpc/boss_top_schools');
assert.equal(u.searchParams.get('date_from'), '2026-10-01');
assert.equal(u.searchParams.get('date_to'), '2026-11-01');
// Filters endpoint takes no params
r = await call('GET', '/api/panel/boss/filters/', { auth: ES, flags: ON });
assert.equal(new URL(r.calls[0].url).pathname, '/rpc/boss_filters');
// Odd date / Django token / switch off -> Django
for (const [path, opts] of [
  ['/api/panel/boss/kpis/?date_from=2026-W48-1', { auth: ES, flags: ON }],
  ['/api/panel/boss/kpis/', { auth: HS, flags: ON }],
  ['/api/panel/boss/kpis/', { auth: ES, flags: {} }],
  [`/api/panel/boss/kpis/?city=not-a-uuid`, { auth: ES, flags: ON }],
]) {
  r = await call('GET', path, opts);
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${path}`);
  assert.ok(r.calls.some((c) => c.url.startsWith(DJ)), `should reach Django: ${path}`);
}

// Checkout: order id and verify body pass through.
r = await call('POST', `/api/orders/${ORDER}/verify-payment/`, {
  auth: ES, flags: ON, body: JSON.stringify({ razorpay_payment_id: 'pay_1', razorpay_signature: 'sig' }) });
assert.equal(r.calls[0].url, `${SB}/rpc/order_verify_payment`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { order_id: ORDER, data: { razorpay_payment_id: 'pay_1', razorpay_signature: 'sig' } });
assert.equal(r.calls[0].init.headers.Authorization, ES);
for (const [action, fn] of [['payment', 'order_payment'], ['reconcile-payment', 'order_reconcile_payment'], ['switch-to-cod', 'order_switch_to_cod']]) {
  r = await call('POST', `/api/orders/${ORDER}/${action}/`, { auth: ES, flags: ON });
  assert.equal(r.calls[0].url, `${SB}/rpc/${fn}`);
  assert.deepEqual(JSON.parse(r.calls[0].init.body), { order_id: ORDER });
}
// Checkout with Django token, with query string, or switch off -> Django
for (const [path, opts] of [
  [`/api/orders/${ORDER}/payment/`, { auth: HS, flags: ON }],
  [`/api/orders/${ORDER}/payment/?x=1`, { auth: ES, flags: ON }],
  [`/api/orders/${ORDER}/payment/`, { auth: ES, flags: {} }],
  [`/api/orders/not-a-uuid/payment/`, { auth: ES, flags: ON }],
]) {
  r = await call('POST', path, opts);
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${path}`);
}

// Orders: quote and create go to Supabase with the body as data; create also carries the header key.
const ORDER_BODY = { idempotency_key: 'k1', student: ORDER, items: [{ variant: CITY, quantity: 1 }] };
r = await call('POST', '/api/orders/quote/', { auth: ES, flags: ON, body: JSON.stringify(ORDER_BODY) });
assert.equal(r.calls[0].url, `${SB}/rpc/order_quote`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { data: ORDER_BODY });
assert.equal(r.res.headers.get('x-served-by'), 'supabase');
calls = [];
{
  const headers = { 'content-type': 'application/json; charset=utf-8', Authorization: ES, 'Idempotency-Key': 'hdr-1' };
  const res = await worker.fetch(new Request('https://school-store-live.colorbenz.workers.dev/api/orders/', {
    method: 'POST', headers, body: JSON.stringify(ORDER_BODY) }), env(ON));
  assert.equal(calls[0].url, `${SB}/rpc/order_create`);
  assert.deepEqual(JSON.parse(calls[0].init.body), { data: ORDER_BODY, idempotency_key: 'hdr-1' });
  assert.equal(res.headers.get('x-served-by'), 'supabase');
}
// Django token, switch off, query string, not JSON, a list body, another method -> Django
for (const [method, path, opts] of [
  ['POST', '/api/orders/', { auth: HS, flags: ON, body: JSON.stringify(ORDER_BODY) }],
  ['POST', '/api/orders/', { auth: ES, flags: { sb_checkout: 'on' }, body: JSON.stringify(ORDER_BODY) }],
  ['POST', '/api/orders/?x=1', { auth: ES, flags: ON, body: JSON.stringify(ORDER_BODY) }],
  ['POST', '/api/orders/quote/', { auth: ES, flags: ON, body: '[1]' }],
  ['POST', '/api/orders/quote/', { auth: ES, flags: ON, body: 'not json' }],
  ['GET', '/api/orders/', { auth: ES, flags: ON }],
]) {
  r = await call(method, path, opts);
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${method} ${path}`);
  assert.ok(r.calls.some((c) => c.url.startsWith(DJ)), `should reach Django: ${method} ${path}`);
}
// Not JSON content type -> Django
calls = [];
await worker.fetch(new Request('https://school-store-live.colorbenz.workers.dev/api/orders/', {
  method: 'POST', headers: { 'content-type': 'application/x-www-form-urlencoded', Authorization: ES }, body: 'a=1' }), env(ON));
assert.ok(calls.every((c) => !c.url.startsWith(SB)) && calls.some((c) => c.url.startsWith(DJ)));

// Status changes: PATCH/PUT one order and bulk-status go to Supabase when sb_status is on.
const ST_ON = { ...ON, sb_status: 'on' };
for (const method of ['PATCH', 'PUT']) {
  r = await call(method, `/api/orders/${ORDER.toUpperCase()}/`, { auth: ES, flags: ST_ON, body: JSON.stringify({ status: 'PACKED' }) });
  assert.equal(r.calls[0].url, `${SB}/rpc/order_set_status`);
  assert.deepEqual(JSON.parse(r.calls[0].init.body), { order_id: ORDER, data: { status: 'PACKED' } });
  assert.equal(r.calls[0].init.headers.Authorization, ES);
  assert.equal(r.res.headers.get('x-served-by'), 'supabase');
}
const BULK = { order_ids: [ORDER], status: 'CANCELLED', note: 'n' };
r = await call('POST', '/api/orders/bulk-status/', { auth: ES, flags: ST_ON, body: JSON.stringify(BULK) });
assert.equal(r.calls[0].url, `${SB}/rpc/order_bulk_status`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { data: BULK });
// Switch off, Django token, query string, list body, other methods/paths -> Django
for (const [method, path, opts] of [
  ['PATCH', `/api/orders/${ORDER}/`, { auth: ES, flags: ON, body: '{"status":"PACKED"}' }],
  ['PATCH', `/api/orders/${ORDER}/`, { auth: HS, flags: ST_ON, body: '{"status":"PACKED"}' }],
  ['PATCH', `/api/orders/${ORDER}/?x=1`, { auth: ES, flags: ST_ON, body: '{"status":"PACKED"}' }],
  ['PATCH', `/api/orders/${ORDER}/`, { auth: ES, flags: ST_ON, body: '[1]' }],
  ['POST', `/api/orders/${ORDER}/`, { auth: ES, flags: ST_ON, body: '{"status":"PACKED"}' }],
  ['DELETE', `/api/orders/${ORDER}/`, { auth: ES, flags: ST_ON }],
  ['PATCH', '/api/orders/not-a-uuid/', { auth: ES, flags: ST_ON, body: '{"status":"PACKED"}' }],
  ['GET', '/api/orders/bulk-status/', { auth: ES, flags: ST_ON }],
  ['POST', '/api/orders/bulk-status/', { auth: ES, flags: ST_ON, body: 'nope' }],
]) {
  r = await call(method, path, opts);
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${method} ${path}`);
  assert.ok(r.calls.some((c) => c.url.startsWith(DJ)), `should reach Django: ${method} ${path}`);
}

// Panel reads: dashboard (from/to fallbacks), commission, filters, schools when sb_panel is on.
const P_ON = { ...ON, sb_panel: 'on' };
// Dashboard, commission, schools and city sales go to Django: it knows state limits and who may see commission.
for (const path of [
  `/api/panel/dashboard/?school=${CITY}&from=2026-10-01&date_to=2026-11-01`,
  '/api/panel/schools/',
  '/api/panel/commission/?date_from=2026-11-01&date_to=2026-11-02',
  `/api/panel/city-daily-sales/?city=${CITY}&date=2026-11-02`,
]) {
  r = await call('GET', path, { auth: ES, flags: P_ON });
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)) && r.calls.some((c) => c.url.startsWith(DJ)), `should reach Django: ${path}`);
}
r = await call('GET', '/api/panel/filters/', { auth: ES, flags: P_ON });
u = new URL(r.calls[0].url);
assert.equal(u.pathname, '/rpc/panel_filters');
assert.equal(u.searchParams.get('school'), '');
for (const path of [
  '/api/panel/dashboard/?school=ABCDEF01-2222-4333-8444-555555555555',
  '/api/panel/dashboard/?date_from=2026-11-01&date_from=2026-11-02',
  '/api/panel/dashboard/?date_from=01-11-2026',
  '/api/panel/dashboard/?page=2',
  '/api/panel/commission/?from=2026-11-01',
  '/api/panel/schools/?x=1',
]) {
  r = await call('GET', path, { auth: ES, flags: P_ON });
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${path}`);
}
for (const [path, opts] of [['/api/panel/dashboard/', { auth: HS, flags: P_ON }], ['/api/panel/dashboard/', { auth: ES, flags: ON }]]) {
  r = await call('GET', path, opts);
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)) && r.calls.some((c) => c.url.startsWith(DJ)));
}

r = await call('GET', '/api/panel/teacher-summary/', { auth: ES, flags: P_ON });
assert.equal(new URL(r.calls[0].url).pathname, '/rpc/panel_teacher_summary');
r = await call('GET', '/api/panel/city-daily-sales/?date=2/11/2026', { auth: ES, flags: P_ON });
assert.ok(r.calls.every((c) => !c.url.startsWith(SB)));
r = await call('GET', '/api/panel/size-accuracy/', { auth: ES, flags: P_ON });
assert.ok(r.calls.every((c) => !c.url.startsWith(SB)));

// Panel lists: POST with filters, the link base and the cursor.
r = await call('GET', `/api/panel/orders/?class=5&from=2026-11-01&placed_by=TEACHER&page_size=2&cursor=bz0x`, { auth: ES, flags: P_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/panel_orders`);
{
  const b = JSON.parse(r.calls[0].init.body);
  assert.deepEqual(b.filters, { class: '5', date_from: '2026-11-01', placed_by_role: 'TEACHER' });
  assert.equal(b.cursor, 'bz0x');
  assert.equal(b.page_size, '2');
  assert.ok(b.base.endsWith('/api/panel/orders/?class=5&from=2026-11-01&placed_by=TEACHER&page_size=2&cursor=bz0x'));
}
r = await call('GET', `/api/panel/students/?q=%20asha%20&class_name=5&school=${CITY}`, { auth: ES, flags: P_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/panel_students`);
assert.deepEqual(JSON.parse(r.calls[0].init.body).filters, { class: '5', search: 'asha' });
r = await call('GET', `/api/panel/students/${ORDER}/orders/?year=2026&search=a`, { auth: ES, flags: P_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/panel_student_orders`);
assert.equal(JSON.parse(r.calls[0].init.body).student, ORDER);
r = await call('GET', '/api/panel/teachers/?page=2', { auth: ES, flags: P_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/panel_teachers`);
for (const path of ['/api/panel/students/pending/', '/api/panel/payments/needs-reconciliation/']) {
  r = await call('GET', path, { auth: ES, flags: P_ON });
  assert.ok(r.calls[0].url.startsWith(`${SB}/rpc/panel_`), path);
}
for (const path of [
  '/api/panel/orders/?student=not-a-uuid', '/api/panel/orders/?date_from=2026-1-1', '/api/panel/orders/?page=2',
  '/api/panel/orders/?cursor=%%%', '/api/panel/orders/?page_size=-1', '/api/panel/orders/?status=A&status=B',
  '/api/panel/students/?ordering=name', '/api/panel/teachers/?page=last', '/api/panel/teachers/?page=0',
  `/api/panel/students/${ORDER}/orders/?year=20x6`, '/api/panel/payments/needs-reconciliation/?x=1',
  `/api/panel/students/${ORDER}/`, '/api/panel/exports/',
]) {
  r = await call('GET', path, { auth: ES, flags: P_ON });
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${path}`);
}
r = await call('POST', '/api/panel/students/', { auth: ES, flags: P_ON, body: '{}' });
assert.ok(r.calls.every((c) => !c.url.startsWith(SB)));

// Everyday reads when sb_reads is on.
const R_ON = { ...ON, sb_reads: 'on' };
r = await call('GET', `/api/orders/${ORDER}/`, { auth: ES, flags: R_ON });
u = new URL(r.calls[0].url);
assert.equal(u.pathname, '/rpc/order_get');
assert.equal(u.searchParams.get('order_id'), ORDER);
r = await call('GET', '/api/auth/me/', { auth: ES, flags: R_ON });
assert.equal(new URL(r.calls[0].url).pathname, '/rpc/me');
assert.equal(r.res.headers.get('x-served-by'), 'supabase');
r = await call('GET', `/api/orders/?status=PLACED&student=${ORDER}&updated_since=2026-11-20T04:45:00Z`, { auth: ES, flags: R_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/order_list`);
assert.deepEqual(JSON.parse(r.calls[0].init.body).filters, { status: 'PLACED', student: ORDER, updated_since: '2026-11-20T04:45:00Z' });
r = await call('GET', '/api/students/?class_name=5&active=&q=%20asha', { auth: ES, flags: R_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/student_list`);
assert.deepEqual(JSON.parse(r.calls[0].init.body).filters, { class: '5', search: 'asha', active: '' });
for (const path of [`/api/orders/${ORDER}/?status=X`, '/api/orders/?updated_since=yesterday', '/api/orders/?ordering=x',
                    '/api/students/?page=last', '/api/students/?school=ABC', '/api/auth/me/?x=1', `/api/orders/${ORDER}/items/`]) {
  r = await call('GET', path, { auth: ES, flags: R_ON });
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${path}`);
}
r = await call('GET', `/api/orders/${ORDER}/`, { auth: ES, flags: ON });
assert.ok(r.calls.every((c) => !c.url.startsWith(SB)));

// Admin catalogue reads when sb_admin is on.
const A_ON = { ...ON, sb_admin: 'on' };
r = await call('GET', `/api/products/?category=${CITY}&active=&class=5&cursor=cD0x&page_size=200`, { auth: ES, flags: A_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/product_list`);
{
  const b = JSON.parse(r.calls[0].init.body);
  assert.deepEqual(b.filters, { category: CITY, active: '', class: '5' });
  assert.equal(b.cursor, 'cD0x');
}
r = await call('GET', `/api/variants/${ORDER}/`, { auth: ES, flags: A_ON });
u = new URL(r.calls[0].url);
assert.equal(u.pathname, '/rpc/variant_get');
assert.equal(u.searchParams.get('id'), ORDER);
r = await call('GET', '/api/categories/?page=2', { auth: ES, flags: A_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/category_list`);
assert.equal(JSON.parse(r.calls[0].init.body).page, '2');
r = await call('GET', `/api/city-prices/?city=${CITY}`, { auth: ES, flags: A_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/city_price_list`);
for (const path of ['/api/products/?cursor=x&page=2', '/api/categories/?cursor=abc', '/api/products/?school=ABC',
                    `/api/products/${ORDER}/photo/`, `/api/products/${ORDER}/?x=1`, '/api/variants/?search=x']) {
  r = await call('GET', path, { auth: ES, flags: A_ON });
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${path}`);
}
r = await call('POST', '/api/products/', { auth: ES, flags: A_ON, body: '{}' });
assert.ok(r.calls.every((c) => !c.url.startsWith(SB)));

// Stock reads (sb_stock) and writes (sb_stock_writes).
const STK_ON = { ...ON, sb_stock: 'on', sb_stock_writes: 'on' };
r = await call('GET', `/api/stock-balances/?city=${CITY}&scope=city&cursor=cD0x&page_size=200`, { auth: ES, flags: STK_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/stock_balance_list`);
assert.deepEqual(JSON.parse(r.calls[0].init.body).filters, { city: CITY, scope: 'city' });
assert.equal(r.res.headers.get('x-served-by'), 'supabase');

r = await call('GET', `/api/stock-balances/low/?school=${ORDER}`, { auth: ES, flags: STK_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/stock_balance_low`);
assert.deepEqual(JSON.parse(r.calls[0].init.body).filters, { school: ORDER });

r = await call('GET', `/api/stock-balances/${ORDER}/`, { auth: ES, flags: STK_ON });
u = new URL(r.calls[0].url);
assert.equal(u.pathname, '/rpc/stock_balance_get');
assert.equal(u.searchParams.get('id'), ORDER);

r = await call('GET', `/api/stock-movements/?variant=${CITY}`, { auth: ES, flags: STK_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/stock_movement_list`);
assert.deepEqual(JSON.parse(r.calls[0].init.body).filters, { variant: CITY });

for (const path of [
  '/api/stock-balances/?city=ABC',
  '/api/stock-balances/?cursor=%%%',
  `/api/stock-balances/${ORDER}/?scope=india`,
  '/api/stock-balances/not-a-uuid/',
  `/api/stock-movements/${ORDER}/`,
  '/api/stock-movements/?city=' + CITY,
]) {
  r = await call('GET', path, { auth: ES, flags: STK_ON });
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${path}`);
}
r = await call('GET', '/api/stock-balances/', { auth: ES, flags: ON });
assert.ok(r.calls.every((c) => !c.url.startsWith(SB)));

const STK_MOV = { variant: CITY, city: ORDER, quantity_change: 5, reason: 'RESTOCK' };
r = await call('POST', '/api/stock-movements/', { auth: ES, flags: STK_ON, body: JSON.stringify(STK_MOV) });
assert.equal(r.calls[0].url, `${SB}/rpc/stock_movement_create`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { data: STK_MOV });
assert.equal(r.res.headers.get('x-served-by'), 'supabase');

const STK_BULK = { variants: [CITY, ORDER], quantity_per_size: 10 };
r = await call('POST', '/api/stock-movements/bulk-receipt/', { auth: ES, flags: STK_ON, body: JSON.stringify(STK_BULK) });
assert.equal(r.calls[0].url, `${SB}/rpc/stock_movement_bulk_receipt`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { data: STK_BULK });

for (const [method, path, opts] of [
  ['POST', '/api/stock-movements/', { auth: ES, flags: { sb_stock: 'on' }, body: JSON.stringify(STK_MOV) }],
  ['POST', '/api/stock-movements/', { auth: HS, flags: STK_ON, body: JSON.stringify(STK_MOV) }],
  ['POST', '/api/stock-movements/?x=1', { auth: ES, flags: STK_ON, body: JSON.stringify(STK_MOV) }],
  ['POST', '/api/stock-movements/', { auth: ES, flags: STK_ON, body: '[1]' }],
  ['POST', '/api/stock-movements/bulk-receipt/', { auth: ES, flags: STK_ON, body: 'bad' }],
]) {
  r = await call(method, path, opts);
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${method} ${path}`);
  assert.ok(r.calls.some((c) => c.url.startsWith(DJ)), `should reach Django: ${method} ${path}`);
}

// Supabase says "let Django answer" -> Django
globalThis.fetch = async (url) => {
  calls.push({ url: String(url) });
  if (String(url).startsWith(SB)) return new Response(JSON.stringify({ status: 0, body: {} }), { status: 200 });
  return new Response('{"from":"django"}', { status: 200 });
};
r = await call('POST', `/api/orders/${ORDER}/payment/`, { auth: ES, flags: ON });
assert.ok(r.calls.some((c) => c.url.startsWith(SB)) && r.calls.some((c) => c.url.startsWith(DJ)));
assert.equal(JSON.parse(r.text).from, 'django');

r = await call('POST', '/api/orders/', { auth: ES, flags: ON, body: JSON.stringify(ORDER_BODY) });
assert.ok(r.calls.some((c) => c.url.startsWith(SB)) && r.calls.some((c) => c.url.startsWith(DJ)));
assert.equal(JSON.parse(r.text).from, 'django');

r = await call('POST', '/api/stock-movements/', { auth: ES, flags: STK_ON, body: JSON.stringify(STK_MOV) });
assert.ok(r.calls.some((c) => c.url.startsWith(SB)) && r.calls.some((c) => c.url.startsWith(DJ)));
assert.equal(JSON.parse(r.text).from, 'django');

globalThis.fetch = async (url) => {
  calls.push({ url: String(url) });
  return String(url).startsWith(SB) ? new Response('{"code":"PGRST301"}', { status: 401 })
    : new Response('{"detail":"Invalid token"}', { status: 401 });
};
r = await call('POST', '/api/stock-movements/', { auth: ES, flags: STK_ON, body: JSON.stringify(STK_MOV) });
assert.equal(r.res.status, 401);
assert.equal(r.res.headers.get('x-served-by'), 'local');
assert.ok(r.calls.some((c) => c.url.startsWith(DJ)));

// Stock write uncertain outcome (timeout / 502) -> controlled 503, never falls back to Django
globalThis.fetch = async (url) => {
  calls.push({ url: String(url) });
  if (String(url).startsWith(SB)) return new Response('bad gateway', { status: 502 });
  return new Response('{"from":"django"}', { status: 200 });
};
r = await call('POST', '/api/stock-movements/', { auth: ES, flags: STK_ON, body: JSON.stringify(STK_MOV) });
assert.equal(r.res.status, 503);
assert.equal(r.res.headers.get('x-served-by'), 'supabase');
assert.ok(r.calls.every((c) => !c.url.startsWith(DJ)));

globalThis.fetch = async (url) => {
  calls.push({ url: String(url) });
  if (String(url).startsWith(SB)) throw new Error('network timeout');
  return new Response('{"from":"django"}', { status: 200 });
};
r = await call('POST', '/api/stock-movements/bulk-receipt/', { auth: ES, flags: STK_ON, body: JSON.stringify(STK_BULK) });
assert.equal(r.res.status, 503);
assert.ok(r.calls.every((c) => !c.url.startsWith(DJ)));

// Admin catalogue writes when sb_writes is on.
const W_ON = { ...ON, sb_writes: 'on' };
globalThis.fetch = async (url, init = {}) => {
  calls.push({ url: String(url), init });
  if (String(url).startsWith(SB)) {
    const p = new URL(String(url)).pathname;
    const st = p.endsWith('_delete') ? 204 : p === '/rpc/city_price_upsert' ? 201 : 200;
    return new Response(JSON.stringify({ status: st, body: st === 204 ? null : { from: 'supabase' } }), { status: 200 });
  }
  return new Response(JSON.stringify({ from: 'django' }), { status: 200, headers: { 'content-type': 'application/json' } });
};

r = await call('PATCH', `/api/variants/${ORDER}/`, { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) });
assert.equal(r.calls[0].url, `${SB}/rpc/variant_patch`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { id: ORDER, data: { active: true } });
assert.equal(r.res.status, 200);
assert.equal(r.res.headers.get('x-served-by'), 'supabase');

r = await call('PATCH', `/api/products/${ORDER}/`, { auth: ES, flags: W_ON, body: JSON.stringify({ active: false }) });
assert.equal(r.calls[0].url, `${SB}/rpc/product_patch`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { id: ORDER, data: { active: false } });
assert.equal(r.res.status, 200);

r = await call('DELETE', `/api/variants/${ORDER}/`, { auth: ES, flags: W_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/variant_delete`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { id: ORDER });
assert.equal(r.res.status, 204);
assert.equal(r.text, '');
assert.equal(r.res.headers.get('x-served-by'), 'supabase');

const CP_BODY = { product: ORDER, city: CITY, selling_price: '120.00' };
r = await call('POST', '/api/city-prices/', { auth: ES, flags: W_ON, body: JSON.stringify(CP_BODY) });
assert.equal(r.calls[0].url, `${SB}/rpc/city_price_upsert`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { data: CP_BODY });
assert.equal(r.res.status, 201);
assert.equal(r.res.headers.get('x-served-by'), 'supabase');

r = await call('DELETE', `/api/city-prices/${CITY}/`, { auth: ES, flags: W_ON });
assert.equal(r.calls[0].url, `${SB}/rpc/city_price_delete`);
assert.deepEqual(JSON.parse(r.calls[0].init.body), { id: CITY });
assert.equal(r.res.status, 204);
assert.equal(r.text, '');

// Disabled switch, ineligible requests -> Django (preserving body)
for (const [method, path, opts] of [
  ['PATCH', `/api/variants/${ORDER}/`, { auth: ES, flags: ON, body: JSON.stringify({ active: true }) }],
  ['PATCH', `/api/variants/${ORDER}/`, { auth: HS, flags: W_ON, body: JSON.stringify({ active: true }) }],
  ['PATCH', `/api/variants/${ORDER}/?x=1`, { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) }],
  ['PATCH', '/api/variants/AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE/', { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) }],
  ['PATCH', '/api/variants/not-a-uuid/', { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) }],
  ['PATCH', `/api/products/${ORDER}/`, { auth: ES, flags: W_ON, body: '[1]' }],
  ['POST', '/api/city-prices/', { auth: ES, flags: W_ON, body: 'not json' }],
  ['PUT', `/api/products/${ORDER}/`, { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) }],
  ['PATCH', `/api/categories/${ORDER}/`, { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) }],
]) {
  r = await call(method, path, opts);
  assert.ok(r.calls.every((c) => !c.url.startsWith(SB)), `should not reach Supabase: ${method} ${path}`);
  assert.ok(r.calls.some((c) => c.url.startsWith(DJ)), `should reach Django: ${method} ${path}`);
}
{
  calls = [];
  const res = await worker.fetch(new Request(`https://school-store-live.colorbenz.workers.dev/api/products/${ORDER}/`, {
    method: 'PATCH', headers: { 'content-type': 'text/plain', Authorization: ES }, body: '{"active":true}',
  }), env(W_ON));
  assert.ok(calls.every((c) => !c.url.startsWith(SB)) && calls.some((c) => c.url.startsWith(DJ)));
  assert.equal(res.status, 200);
}

// Allowed error statuses (400, 403) stay on Supabase; explicit status 0 falls back to Django;
// timeout, non-200 PostgREST, or unexpected status return controlled 503 with no Django replay.
for (const st of [400, 403]) {
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    if (String(url).startsWith(SB)) return new Response(JSON.stringify({ status: st, body: { detail: 'err' } }), { status: 200 });
    return new Response('{"from":"django"}', { status: 200 });
  };
  r = await call('PATCH', `/api/variants/${ORDER}/`, { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) });
  assert.equal(r.res.status, st);
  assert.equal(r.res.headers.get('x-served-by'), 'supabase');
}
{
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    if (String(url).startsWith(SB)) return new Response(JSON.stringify({ status: 0, body: {} }), { status: 200 });
    return new Response('{"from":"django"}', { status: 200 });
  };
  r = await call('POST', '/api/city-prices/', { auth: ES, flags: W_ON, body: JSON.stringify(CP_BODY) });
  assert.ok(r.calls.some((c) => c.url.startsWith(SB)) && r.calls.some((c) => c.url.startsWith(DJ)));
  assert.equal(JSON.parse(r.text).from, 'django');
  const djCall = r.calls.find((c) => c.url.startsWith(DJ));
  assert.equal(new TextDecoder().decode(djCall.init.body), JSON.stringify(CP_BODY));
}
{
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    return String(url).startsWith(SB) ? new Response('{"code":"PGRST301"}', { status: 401 })
      : new Response('{"detail":"Invalid token"}', { status: 401 });
  };
  r = await call('PATCH', `/api/variants/${ORDER}/`, { auth: ES, flags: W_ON, body: JSON.stringify({ active: true }) });
  assert.equal(r.res.status, 401);
  assert.equal(r.res.headers.get('x-served-by'), 'local');
  assert.ok(r.calls.some((c) => c.url.startsWith(DJ)));
}
for (const mockFetch of [
  async (url, init = {}) => { calls.push({ url: String(url), init }); return String(url).startsWith(SB) ? new Response(JSON.stringify({ status: 404, body: {} }), { status: 200 }) : new Response('{"from":"django"}', { status: 200 }); },
  async (url, init = {}) => { calls.push({ url: String(url), init }); return String(url).startsWith(SB) ? new Response('bad gateway', { status: 502 }) : new Response('{"from":"django"}', { status: 200 }); },
  async (url, init = {}) => { calls.push({ url: String(url), init }); if (String(url).startsWith(SB)) throw new Error('timeout'); return new Response('{"from":"django"}', { status: 200 }); },
]) {
  globalThis.fetch = mockFetch;
  r = await call('POST', '/api/city-prices/', { auth: ES, flags: W_ON, body: JSON.stringify(CP_BODY) });
  assert.equal(r.res.status, 503);
  assert.ok(r.calls.some((c) => c.url.startsWith(SB)));
  assert.ok(r.calls.every((c) => !c.url.startsWith(DJ)), 'must not replay mutation to Django');
}

// Django cursor links must keep callers on the public storefront.
{
  const path = '/api/public/products/?school=example&cursor=abc';
  globalThis.fetch = async () => Response.json({
    next: DJ + path,
    previous: null,
    results: [{ id: ORDER }],
  });
  r = await call('GET', path);
  assert.equal(r.res.headers.get('x-served-by'), 'local');
  assert.deepEqual(JSON.parse(r.text), {
    next: 'https://school-store-live.colorbenz.workers.dev' + path,
    previous: null,
    results: [{ id: ORDER }],
  });
}

// ---- Phase 6: ID cards when sb_idcards is on ----
globalThis.fetch = async (url, init = {}) => {
  calls.push({ url: String(url), init });
  if (String(url).startsWith(SB)) return new Response(JSON.stringify({ status: 200, body: { from: 'supabase' } }), { status: 200 });
  return new Response(JSON.stringify({ from: 'django' }), { status: 200, headers: { 'content-type': 'application/json' } });
};
{
  const ID_ON = { sb_idcards: 'on' };
  const REQ = '22222222-3333-4444-8555-666666666666';
  // List: filters and paging pass through as one JSON body
  let t = await call('GET', `/api/id-card-requests/?school=${CITY}&status=NEW&page=2`, { auth: ES, flags: ID_ON });
  assert.equal(t.calls[0].url, `${SB}/rpc/idcard_list`);
  let a = JSON.parse(t.calls[0].init.body);
  assert.deepEqual(a.filters, { school: CITY, status: 'NEW' });
  assert.equal(a.page, '2');
  assert.equal(a.page_size, '');
  assert.ok(a.base.endsWith(`/api/id-card-requests/?school=${CITY}&status=NEW&page=2`));
  assert.equal(t.res.headers.get('x-served-by'), 'supabase');
  // One request, status change, send, classes
  t = await call('GET', `/api/id-card-requests/${REQ}/`, { auth: ES, flags: ID_ON });
  assert.deepEqual(JSON.parse(t.calls[0].init.body), { id: REQ });
  t = await call('POST', `/api/id-card-requests/${REQ}/status/`, { auth: ES, flags: ID_ON, body: JSON.stringify({ status: 'PRINTING' }) });
  assert.equal(t.calls[0].url, `${SB}/rpc/idcard_set_status`);
  assert.deepEqual(JSON.parse(t.calls[0].init.body), { id: REQ, data: { status: 'PRINTING' } });
  t = await call('POST', '/api/id-card-requests/', { auth: ES, flags: ID_ON, body: JSON.stringify({ student_ids: [ORDER] }) });
  assert.deepEqual(JSON.parse(t.calls[0].init.body), { data: { student_ids: [ORDER] } });
  assert.equal(t.res.status, 200);
  t = await call('GET', `/api/id-office/classes/?school=${CITY}`, { auth: ES, flags: ID_ON });
  assert.equal(t.calls[0].url, `${SB}/rpc/office_classes`);
  t = await call('DELETE', `/api/id-office/classes/${REQ}/`, { auth: ES, flags: ID_ON });
  assert.equal(t.calls[0].url, `${SB}/rpc/office_class_remove`);
  t = await call('GET', '/api/id-office/schools/?search=kv&has_new=1', { auth: ES, flags: ID_ON });
  assert.deepEqual(JSON.parse(t.calls[0].init.body).filters, { search: 'kv', has_new: '1' });
  // Django: switch off, Django token, odd params, photos, teachers, bad JSON, a CSV answer without a file
  for (const [method, path, opts] of [
    ['GET', '/api/id-card-requests/', { auth: ES }],
    ['GET', '/api/id-card-requests/', { auth: HS, flags: ID_ON }],
    ['GET', '/api/id-card-requests/?school=X', { auth: ES, flags: ID_ON }],
    ['GET', '/api/id-card-requests/?ordering=x', { auth: ES, flags: ID_ON }],
    ['GET', `/api/id-card-requests/${REQ}/?x=1`, { auth: ES, flags: ID_ON }],
    ['GET', '/api/id-office/teachers/', { auth: ES, flags: ID_ON }],
    ['POST', `/api/id-office/teachers/${REQ}/setup-link/`, { auth: ES, flags: ID_ON }],
    ['GET', `/api/id-card-requests/?school=${CITY}&kind=teacher`, { auth: ES, flags: ID_ON }],
    ['POST', '/api/id-card-requests/teacher/', { auth: ES, flags: ID_ON, body: '{}' }],
    ['GET', `/api/id-card-requests/${REQ}/portrait/`, { auth: ES, flags: ID_ON }],
    ['GET', `/api/id-card-requests/${REQ}/pdf/?version=1`, { auth: ES, flags: ID_ON }],
    ['POST', `/api/id-card-requests/${REQ}/generate-pdf/`, { auth: ES, flags: ID_ON, body: '{}' }],
    ['POST', '/api/id-card-requests/', { auth: ES, flags: ID_ON, body: '{bad' }],
    ['POST', '/api/id-card-requests/', { auth: ES, flags: ID_ON, body: '[1]' }],
    ['PATCH', `/api/id-card-requests/${REQ}/`, { auth: ES, flags: ID_ON, body: '{}' }],
    ['GET', `/api/id-card-requests/${REQ}/csv/`, { auth: ES, flags: ID_ON }],
  ]) {
    t = await call(method, path, opts);
    assert.ok(t.calls.at(-1).url.startsWith(DJ), `${method} ${path} should reach Django`);
  }
  // The student list takes the ID card filter
  t = await call('GET', '/api/students/?id_card=not_sent', { auth: ES, flags: { sb_reads: 'on' } });
  assert.equal(new URL(t.calls[0].url).pathname, '/rpc/student_list');
  assert.ok(t.calls[0].url.includes('not_sent') || String(t.calls[0].init.body || '').includes('not_sent'));
  t = await call('GET', '/api/students/?id_card=maybe', { auth: ES, flags: { sb_reads: 'on' } });
  assert.ok(t.calls.at(-1).url.startsWith(DJ));
}
// A write Supabase did not confirm is never sent on to Django
{
  const real = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (String(url).startsWith(SB)) throw new Error('down');
    return real(url, init);
  };
  const t = await call('POST', '/api/id-card-requests/', { auth: ES, flags: { sb_idcards: 'on' }, body: JSON.stringify({ student_ids: [ORDER] }) });
  assert.equal(t.res.status, 503);
  assert.equal(t.calls.filter((c) => c.url.startsWith(DJ)).length, 0);
  const g = await call('GET', '/api/id-card-requests/', { auth: ES, flags: { sb_idcards: 'on' } });
  assert.ok(g.calls.at(-1).url.startsWith(DJ));
  globalThis.fetch = real;
}

console.log('worker route checks: all passed');
