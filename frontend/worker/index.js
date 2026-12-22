// Cloudflare Worker = the permanent public address of School Store.
//
//   visitor -> this Worker -> React app (bundled assets, frontend/dist)
//                          -> /api /admin /static /media -> tunnel -> Django on OUR OWN SERVER (E: drive machine)
//
// The server's current tunnel address lives in KV key "origin". The server (deploy/publish.ps1)
// refreshes it by POSTing to /__origin with the shared secret every time its tunnel (re)starts.
// If the server or its tunnel is down, server paths get a clear "offline" page (never a different copy of the store).

// Paths Django answers on the server; everything else is the React app.
const SERVER_PATH = /^\/(api|admin|static|media)(\/|$)/;

const TUNNEL_DOWN = new Set([502, 503, 504, 521, 522, 523, 524, 530]);

// Only accept tunnel addresses (quick tunnels now; add your own domain here later).
const ORIGIN_OK = /^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/;

const OFFLINE_PAGE = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SchoolStore is offline</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f5f3ee;color:#1f2a24;font:16px/1.5 system-ui,sans-serif;text-align:center;padding:24px}
h1{font-size:28px;margin:0 0 8px}p{margin:0;color:#55695d}</style></head>
<body><main><h1>SchoolStore is offline</h1><p>The store server is not reachable right now. Please try again in a minute.</p></main></body></html>`;

// Only the Android app shell, local dev and our own Workers may read API replies cross-origin.
// Anyone can create a *.workers.dev or *.trycloudflare.com site, so those suffixes are not trusted.
const CORS_ORIGINS = new Set(['https://localhost', 'capacitor://localhost', 'http://localhost:5173']);
const OWN_WORKER_ORIGIN = /^https:\/\/[a-z0-9-]+\.colorbenz\.workers\.dev$/;

/** CORS headers for an allowed Origin, or null (then no CORS headers are added). */
function getCorsHeaders(request) {
  const origin = request.headers.get('Origin') || '';
  if (!CORS_ORIGINS.has(origin) && !OWN_WORKER_ORIGIN.test(origin)) return null;
  return {
    'Access-Control-Allow-Origin': origin,
    Vary: 'Origin',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, PATCH, DELETE, OPTIONS',
    'Access-Control-Allow-Headers':
      request.headers.get('Access-Control-Request-Headers') ||
      'Content-Type, Authorization, X-Requested-With',
    'Access-Control-Allow-Credentials': 'true',
    'Access-Control-Max-Age': '86400',
  };
}

function offline(request) {
  const headers = {
    'content-type': 'text/html; charset=utf-8',
    'retry-after': '60',
    'cache-control': 'no-store',
    'x-served-by': 'none',
  };
  const cors = request ? getCorsHeaders(request) : null;
  if (cors) Object.assign(headers, cors);
  return new Response(OFFLINE_PAGE, {
    status: 503,
    headers,
  });
}

// KV keys: "origin" = Django on the store server, "sb_origin" = the Supabase catalogue API on the database server.
const ORIGIN_KEYS = { django: 'origin', supabase: 'sb_origin' };

async function register(request, env) {
  if (request.method !== 'POST') return new Response('method not allowed', { status: 405 });
  const enc = new TextEncoder();
  const given = enc.encode(request.headers.get('x-register-secret') || '');
  const want = enc.encode(env.REGISTER_SECRET || '');
  if (!want.length || given.length !== want.length || !crypto.subtle.timingSafeEqual(given, want)) {
    return new Response('forbidden', { status: 403 });
  }
  const { origin, target = 'django' } = await request.json().catch(() => ({}));
  if (!ORIGIN_OK.test(origin || '')) return new Response('bad origin', { status: 400 });
  const key = ORIGIN_KEYS[target];
  if (!key) return new Response('bad target', { status: 400 });
  await env.CONFIG.put(key, origin);
  return Response.json({ ok: true, origin, target });
}

// ---- Phase 1 of the Supabase move: the public catalogue is answered by Supabase ----
//
// GET requests for schools, cities, branches, classes and products go to the store_api functions
// (supabase/store_api.sql) through the database server's tunnel. Only well-formed requests are sent there,
// and only a 200 answer is used: anything else (odd parameters, errors, Supabase down or slow)
// goes to Django exactly as before. Set KV "sb_catalogue" to "off" to send everything to Django.

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const GENDER_WORDS = new Set(['boy', 'girl', 'male', 'female', 'm', 'f']);
const SUPABASE_TIMEOUT_MS = 4000;

function onlyKeys(params, allowed) {
  for (const key of params.keys()) if (!allowed.includes(key)) return false;
  return true;
}

/** Optional ?school=: absent or blank means every school; anything but a UUID goes to Django. */
function schoolArg(params, args) {
  const school = (params.get('school') || '').trim();
  if (!school) return true;
  if (!UUID_RE.test(school)) return false;
  args.school = school;
  return true;
}

/** Map one public catalogue request to {fn, args}, or null when Django should answer it. */
function catalogueCall(url) {
  const p = url.searchParams;
  const path = url.pathname;
  let m;
  if (path === '/api/public/schools/') {
    if (!onlyKeys(p, ['search'])) return null;
    const search = (p.get('search') || '').trim();
    return { fn: 'schools', args: search ? { search } : {} };
  }
  if (path === '/api/public/schools/delivered/' || path === '/api/public/schools/logos/') {
    return p.toString() ? null : { fn: 'schools_delivered', args: {} };
  }
  if ((m = path.match(/^\/api\/public\/schools\/([^/]+)\/cities\/$/))) {
    if (!UUID_RE.test(m[1]) || p.toString()) return null;
    return { fn: 'school_cities', args: { school_id: m[1] } };
  }
  if (path === '/api/public/states/') {
    const args = {};
    if (!onlyKeys(p, ['school']) || !schoolArg(p, args)) return null;
    return { fn: 'states', args };
  }
  if (path === '/api/public/cities/') {
    const state = (p.get('state') || '').trim();
    const args = { state };
    if (!state || !onlyKeys(p, ['state', 'school']) || !schoolArg(p, args)) return null;
    return { fn: 'cities', args };
  }
  if ((m = path.match(/^\/api\/public\/cities\/([^/]+)\/branches\/$/))) {
    const args = { city_id: m[1], media_base: url.origin };
    if (!UUID_RE.test(m[1]) || !onlyKeys(p, ['search', 'school']) || !schoolArg(p, args)) return null;
    const search = (p.get('search') || '').trim();
    if (search) args.search = search;
    return { fn: 'city_branches', args };
  }
  if (path === '/api/public/grades/') {
    return p.toString() ? null : { fn: 'grades', args: {} };
  }
  if (path === '/api/public/products/') {
    // Later pages (?cursor=) stay on Django, which made the cursor.
    if (!onlyKeys(p, ['school', 'class', 'grade', 'gender', 'city', 'category', 'product_type', 'page_size'])) return null;
    const school = p.get('school') || '';
    const grade = p.get('class') || p.get('grade') || '';
    const gender = p.get('gender') || '';
    const city = p.get('city') || '';
    if (!UUID_RE.test(school) || !grade || !GENDER_WORDS.has(gender.trim().toLowerCase())) return null;
    if (city && !UUID_RE.test(city)) return null;
    const args = { school, grade, gender };
    if (city) args.city = city;
    if (p.get('category')) args.category = p.get('category');
    if (p.get('product_type')) args.product_type = p.get('product_type');
    if (p.has('page_size')) {
      // DRF: a positive whole number, capped at 50; anything else means the default 25.
      const raw = p.get('page_size');
      const n = /^\d+$/.test(raw) ? parseInt(raw, 10) : 0;
      args.page_size = String(n > 0 ? Math.min(n, 50) : 25);
    }
    return { fn: 'products', args };
  }
  return null;
}

async function publicProductPage(response, url) {
  try {
    const page = await response.clone().json();
    if (!Array.isArray(page?.results)) return response;
    for (const key of ['next', 'previous']) {
      if (!page[key]) continue;
      const link = new URL(page[key], url);
      if (link.pathname === url.pathname) {
        page[key] = new URL(url.pathname + link.search, url.origin).href;
      }
    }
    const headers = new Headers(response.headers);
    for (const key of ['content-length', 'content-encoding', 'etag']) headers.delete(key);
    return new Response(JSON.stringify(page), { status: response.status, headers });
  } catch (_) {
    return response;
  }
}

/** DRF CursorPagination link for the page after `afterId` (same as Django's own next link). */
function nextPageLink(url, afterId) {
  const next = new URL(url.toString());
  next.searchParams.set('cursor', btoa(`p=${afterId}`));
  next.searchParams.sort();
  return next.toString();
}

async function fromSupabase(request, env, url) {
  if (request.method !== 'GET' || !env.STORE_EDGE_SECRET) return null;
  const call = catalogueCall(url);
  if (!call) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_catalogue', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue === 'off') return null;
  try {
    const rpc = new URL(`/rpc/${call.fn}`, origin);
    for (const [k, v] of Object.entries(call.args)) rpc.searchParams.set(k, v);
    const res = await fetch(rpc.toString(), {
      headers: { 'x-store-edge': env.STORE_EDGE_SECRET, accept: 'application/json' },
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS),
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || answer.status !== 200) return null;   // errors: let Django word them
    let body = answer.body;
    const headers = { 'content-type': 'application/json', 'x-served-by': 'supabase' };
    if (call.fn === 'products') {
      body = {
        next: body.next_after ? nextPageLink(url, body.next_after) : null,
        previous: null,
        results: body.results,
      };
      headers['cache-control'] = 'no-store';
    }
    return attachCors(new Response(JSON.stringify(body), { status: 200, headers }), request);
  } catch (_) {
    return null;
  }
}

// ---- Phase 3a: Razorpay's payment notifications (webhook) are processed by Supabase ----
//
// store_pay.razorpay_webhook (supabase/store_pay.sql) follows orders/webhooks.py line for line on the
// same tables. Opt-in: only when KV "sb_payments" is "on". Only a clean 200 from Supabase is used;
// anything else (bad signature, errors, Supabase down or slow) goes to Django with the original bytes,
// and Django checks the signature itself. A delivery both sides see is processed once (event id).
const RAZORPAY_WEBHOOK_PATH = '/api/payments/razorpay/webhook/';

async function webhookToSupabase(request, env, bodyBytes) {
  if (request.method !== 'POST' || !bodyBytes || !env.STORE_EDGE_SECRET) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_payments', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  let rawBody;
  try {
    rawBody = new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes);
  } catch (_) {
    return null;  // not UTF-8: Django checks the signature on the raw bytes
  }
  try {
    const res = await fetch(new URL('/rpc/razorpay_webhook', origin).toString(), {
      method: 'POST',
      headers: { 'x-store-edge': env.STORE_EDGE_SECRET, 'content-type': 'application/json', accept: 'application/json' },
      body: JSON.stringify({
        raw_body: rawBody,
        signature: request.headers.get('X-Razorpay-Signature') || '',
        event_id: request.headers.get('X-Razorpay-Event-Id') || '',
      }),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS),
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || answer.status !== 200) return null;
    return new Response(JSON.stringify(answer.body), {
      status: 200,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase' },
    });
  } catch (_) {
    return null;
  }
}

// ---- Phase 3b: checkout payment steps are answered by Supabase ----
//
// POST /api/orders/<id>/{payment,verify-payment,reconcile-payment,switch-to-cod}/ run as
// store_api.order_* (supabase/store_checkout.sql) for callers holding a Supabase access token (ES256;
// password sign-ins since phase 2). Opt-in: only when KV "sb_checkout" is "on". Supabase's answer is used
// only when it is one of the answers Django itself gives; "let Django answer" (status 0), Django tokens,
// odd requests and any error go to Django unchanged.
const CHECKOUT_PATH = /^\/api\/orders\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/(payment|verify-payment|reconcile-payment|switch-to-cod)\/$/i;
const CHECKOUT_FN = {
  payment: 'order_payment',
  'verify-payment': 'order_verify_payment',
  'reconcile-payment': 'order_reconcile_payment',
  'switch-to-cod': 'order_switch_to_cod',
};
const CHECKOUT_STATUSES = new Set([200, 400, 403, 404, 409, 503]);

function bearerAlg(request) {
  const auth = request.headers.get('Authorization') || '';
  const m = auth.match(/^Bearer ([A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
  if (!m) return null;
  try {
    const head = JSON.parse(atob(m[1].replace(/-/g, '+').replace(/_/g, '/')));
    return head.alg || null;
  } catch (_) {
    return null;
  }
}

async function checkoutToSupabase(request, env, url, bodyBytes) {
  if (request.method !== 'POST' || url.search || !env.STORE_EDGE_SECRET) return null;
  const m = url.pathname.match(CHECKOUT_PATH);
  if (!m || bearerAlg(request) !== 'ES256') return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_checkout', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  const args = { order_id: m[1].toLowerCase() };
  if (m[2] === 'verify-payment') {
    try {
      const text = bodyBytes && bodyBytes.byteLength ? new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes) : '{}';
      const data = JSON.parse(text);
      if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
      args.data = data;
    } catch (_) {
      return null;
    }
  }
  try {
    const res = await fetch(new URL(`/rpc/${CHECKOUT_FN[m[2]]}`, origin).toString(), {
      method: 'POST',
      headers: {
        'x-store-edge': env.STORE_EDGE_SECRET,
        Authorization: request.headers.get('Authorization'),
        'content-type': 'application/json',
        accept: 'application/json',
      },
      body: JSON.stringify(args),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 3),  // may call Razorpay (5 s) once or twice
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || !CHECKOUT_STATUSES.has(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// ---- Phase 3c: quote and place an order on Supabase ----
//
// POST /api/orders/quote/ and POST /api/orders/ run as store_api.order_quote / order_create
// (supabase/store_orders.sql) for callers holding a Supabase access token. Opt-in: only when KV
// "sb_orders" is "on". Only a JSON object body is sent, with the Idempotency-Key header as the key's
// fallback. Supabase hands orders with a measurement or customisation, and every request DRF would
// reject, back to Django (status 0). If the answer is lost after Supabase saved the order, Django
// returns that same order for the same key, so a retry never makes a second one.
const ORDER_FN = { '/api/orders/quote/': 'order_quote', '/api/orders/': 'order_create' };
const ORDER_STATUSES = {
  order_quote: new Set([200, 400, 403]),
  order_create: new Set([201, 400, 403, 409]),
};

async function ordersToSupabase(request, env, url, bodyBytes) {
  if (request.method !== 'POST' || url.search || !env.STORE_EDGE_SECRET) return null;
  const fn = ORDER_FN[url.pathname];
  if (!fn || bearerAlg(request) !== 'ES256') return null;
  if (!/^application\/json\s*(;|$)/i.test(request.headers.get('content-type') || '')) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_orders', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  let data;
  try {
    data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes || new Uint8Array()));
  } catch (_) {
    return null;
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
  const args = fn === 'order_create'
    ? { data, idempotency_key: request.headers.get('Idempotency-Key') || '' }
    : { data };
  try {
    const res = await fetch(new URL(`/rpc/${fn}`, origin).toString(), {
      method: 'POST',
      headers: {
        'x-store-edge': env.STORE_EDGE_SECRET,
        Authorization: request.headers.get('Authorization'),
        'content-type': 'application/json',
        accept: 'application/json',
      },
      body: JSON.stringify(args),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2),
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || !ORDER_STATUSES[fn].has(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// ---- Phase 3d: staff order status changes on Supabase ----
//
// PUT|PATCH /api/orders/<id>/ and POST /api/orders/bulk-status/ run as store_api.order_set_status /
// order_bulk_status (supabase/store_status.sql) for callers holding a Supabase access token. Opt-in:
// only when KV "sb_status" is "on". Only a JSON object body is sent. An order the caller cannot see,
// one with uploaded photos, and any value Django would read oddly go to Django (status 0).
const STATUS_ORDER_PATH = /^\/api\/orders\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/$/i;
const STATUS_ANSWERS = new Set([200, 400, 403]);

async function statusToSupabase(request, env, url, bodyBytes) {
  if (url.search || !env.STORE_EDGE_SECRET) return null;
  let fn;
  let args;
  const m = url.pathname.match(STATUS_ORDER_PATH);
  if (m && (request.method === 'PUT' || request.method === 'PATCH')) {
    fn = 'order_set_status';
    args = { order_id: m[1].toLowerCase() };
  } else if (url.pathname === '/api/orders/bulk-status/' && request.method === 'POST') {
    fn = 'order_bulk_status';
    args = {};
  } else {
    return null;
  }
  if (bearerAlg(request) !== 'ES256') return null;
  if (!/^application\/json\s*(;|$)/i.test(request.headers.get('content-type') || '')) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_status', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  let data;
  try {
    data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes || new Uint8Array()));
  } catch (_) {
    return null;
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
  args.data = data;
  try {
    const res = await fetch(new URL(`/rpc/${fn}`, origin).toString(), {
      method: 'POST',
      headers: {
        'x-store-edge': env.STORE_EDGE_SECRET,
        Authorization: request.headers.get('Authorization'),
        'content-type': 'application/json',
        accept: 'application/json',
      },
      body: JSON.stringify(args),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2),
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || !STATUS_ANSWERS.has(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// ---- Phase 4a: the boss dashboard reads from Supabase ----
//
// GET /api/panel/boss/{kpis,filters,charts/...}/ run as store_api.boss_* (supabase/store_boss.sql) for
// callers holding a Supabase access token. Opt-in: only when KV "sb_boss" is "on". Only YYYY-MM-DD dates
// and UUID filters are sent; anything else, "let Django answer" and any error go to Django unchanged.
const BOSS_PATHS = {
  '/api/panel/boss/kpis/': 'boss_kpis',
  '/api/panel/boss/charts/revenue-profit/': 'boss_revenue_profit',
  '/api/panel/boss/charts/categories/': 'boss_categories',
  '/api/panel/boss/charts/cities/': 'boss_cities',
  '/api/panel/boss/charts/top-schools/': 'boss_top_schools',
  '/api/panel/boss/charts/top-products/': 'boss_top_products',
  '/api/panel/boss/charts/stock-categories/': 'boss_stock_categories',
  '/api/panel/boss/filters/': 'boss_filters',
};
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

// ---- Phase 4b: admin panel reads on Supabase ----
//
// GET /api/panel/{dashboard,commission,filters,schools}/ run as store_api.panel_* (supabase/store_panel.sql)
// for Supabase tokens when KV "sb_panel" is "on". Only known parameters, each at most once, with plain
// YYYY-MM-DD dates and lower-case UUIDs (Django compares a school id as text); anything else goes to Django.
const PANEL_ROUTES = {
  '/api/panel/dashboard/': { fn: 'panel_dashboard', keys: ['school', 'date_from', 'from', 'date_to', 'to'],
                             dates: { date_from: ['date_from', 'from'], date_to: ['date_to', 'to'] } },
  '/api/panel/commission/': { fn: 'panel_commission', keys: ['school', 'date_from', 'date_to'],
                              dates: { date_from: ['date_from'], date_to: ['date_to'] } },
  '/api/panel/filters/': { fn: 'panel_filters', keys: ['school'] },
  '/api/panel/schools/': { fn: 'panel_schools', keys: [] },
  '/api/panel/teacher-summary/': { fn: 'panel_teacher_summary', keys: ['school'] },
  '/api/panel/city-daily-sales/': { fn: 'panel_city_daily_sales', keys: ['city', 'date'], uuids: ['city'],
                                    dates: { date: ['date'] } },
};
const LOWER_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const PANEL_ANSWERS = new Set([200, 400, 403, 404]);

function panelArgs(route, p) {
  const seen = new Set();
  for (const key of p.keys()) {
    if (!route.keys.includes(key) || seen.has(key)) return null;
    seen.add(key);
  }
  const args = {};
  for (const key of route.uuids || (route.keys.includes('school') ? ['school'] : [])) {
    const v = p.get(key) || '';
    if (v && !LOWER_UUID.test(v)) return null;
    args[key] = v;
  }
  for (const [arg, names] of Object.entries(route.dates || {})) {
    let value = '';
    for (const name of names) {  // Django: params.get(a) or params.get(b)
      value = p.get(name) || '';
      if (value) break;
    }
    if (value && !ISO_DATE.test(value)) return null;
    args[arg] = value;
  }
  return args;
}

async function panelToSupabase(request, env, url) {
  // Django enforces state boundaries and role-specific commission visibility.
  if (['/api/panel/dashboard/', '/api/panel/commission/', '/api/panel/schools/', '/api/panel/city-daily-sales/'].includes(url.pathname)) return null;
  if (request.method !== 'GET' || !env.STORE_EDGE_SECRET) return null;
  const route = PANEL_ROUTES[url.pathname];
  if (!route || bearerAlg(request) !== 'ES256') return null;
  const args = panelArgs(route, url.searchParams);
  if (!args) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_panel', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  try {
    const rpc = new URL(`/rpc/${route.fn}`, origin);
    for (const [k, v] of Object.entries(args)) rpc.searchParams.set(k, v);
    const res = await fetch(rpc.toString(), {
      headers: { 'x-store-edge': env.STORE_EDGE_SECRET, Authorization: request.headers.get('Authorization'),
                 accept: 'application/json' },
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS),
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || !PANEL_ANSWERS.has(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// Panel lists (POST to store_api with a JSON body): the filters as Django reads them (first non-empty of
// each name group), the URL the paging links are built from, and the cursor / page. Same rules as above.
const ORDER_FILTERS = { class: ['class_name', 'class'], section: ['section'], category: ['category', 'category_id'],
                        date_from: ['date_from', 'from', 'start'], date_to: ['date_to', 'to', 'end'],
                        placed_by_role: ['placed_by_role', 'placed_by'], status: ['status'],
                        student: ['student', 'student_id'] };
const STUDENT_FILTERS = { class: ['class_name', 'class'], section: ['section'], approval_status: ['approval_status'],
                          pending: ['pending'] };
const ROSTER_KEYS = ['search', 'q', 'class_name', 'class', 'section', 'approval_status', 'pending'];
const STUDENT_ORDERS_PATH = /^\/api\/panel\/students\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/orders\/$/;

function firstOf(p, names) {
  for (const name of names) {
    const v = p.get(name);
    if (v) return v;
  }
  return '';
}

function groupFilters(p, groups) {
  const out = {};
  for (const [key, names] of Object.entries(groups)) {
    const v = firstOf(p, names);
    if (v) out[key] = v;
  }
  return out;
}

function panelListCall(url) {
  const p = url.searchParams;
  const seen = new Set();
  for (const key of p.keys()) {
    if (seen.has(key)) return null;
    seen.add(key);
  }
  const school = p.get('school') || '';
  if (school && !LOWER_UUID.test(school)) return null;
  const cursor = p.get('cursor');
  if (cursor !== null && !/^[A-Za-z0-9+/]+={0,2}$/.test(cursor)) return null;
  const pageSize = p.get('page_size');
  if (pageSize !== null && !/^[0-9]{1,9}$/.test(pageSize)) return null;
  const only = (keys) => [...p.keys()].every((k) => keys.includes(k));
  const base = url.toString();
  const m = url.pathname.match(STUDENT_ORDERS_PATH);
  if (url.pathname === '/api/panel/orders/') {
    if (!only(['school', 'cursor', 'page_size', ...Object.values(ORDER_FILTERS).flat()])) return null;
    const filters = groupFilters(p, ORDER_FILTERS);
    for (const k of ['category', 'student']) if (filters[k] && !LOWER_UUID.test(filters[k])) return null;
    for (const k of ['date_from', 'date_to']) if (filters[k] && !ISO_DATE.test(filters[k])) return null;
    return { fn: 'panel_orders', body: { school, filters, base, cursor: cursor || '', page_size: pageSize || '' } };
  }
  if (url.pathname === '/api/panel/payments/needs-reconciliation/') {
    if (!only(['school'])) return null;
    return { fn: 'panel_payments_to_check', body: { school } };
  }
  const roster = () => {
    const filters = groupFilters(p, STUDENT_FILTERS);
    const search = (p.get('search') || p.get('q') || '').trim();
    if (search) filters.search = search;
    return filters;
  };
  if (url.pathname === '/api/panel/students/') {
    if (!only(['school', 'cursor', 'page_size', ...ROSTER_KEYS])) return null;
    return { fn: 'panel_students', body: { school, filters: roster(), base, cursor: cursor || '', page_size: pageSize || '' } };
  }
  if (url.pathname === '/api/panel/students/pending/') {
    if (!only(['school'])) return null;
    return { fn: 'panel_students_pending', body: { school } };
  }
  if (m) {
    if (!only(['school', 'cursor', 'page_size', 'year', 'date_from', 'date_to', 'category', ...ROSTER_KEYS])) return null;
    const year = p.get('year') || '';
    const from = p.get('date_from') || '';
    const to = p.get('date_to') || '';
    const category = p.get('category') || '';
    if (year && !/^[0-9]{1,4}$/.test(year)) return null;
    if ((from && !ISO_DATE.test(from)) || (to && !ISO_DATE.test(to))) return null;
    if (category && !LOWER_UUID.test(category)) return null;
    return { fn: 'panel_student_orders', body: { student: m[1], school, filters: roster(), year, date_from: from,
                                                 date_to: to, category, base, cursor: cursor || '', page_size: pageSize || '' } };
  }
  if (url.pathname === '/api/panel/teachers/') {
    if (!only(['school', 'page', 'page_size'])) return null;
    const page = p.get('page') || '';
    if (page && !/^[1-9][0-9]{0,5}$/.test(page)) return null;
    return { fn: 'panel_teachers', body: { school, base, page, page_size: pageSize || '' } };
  }
  return null;
}

async function panelListToSupabase(request, env, url) {
  if (request.method !== 'GET' || !env.STORE_EDGE_SECRET) return null;
  if (bearerAlg(request) !== 'ES256') return null;
  const call = panelListCall(url);
  if (!call) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_panel', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  try {
    const res = await fetch(new URL(`/rpc/${call.fn}`, origin).toString(), {
      method: 'POST',
      headers: { 'x-store-edge': env.STORE_EDGE_SECRET, Authorization: request.headers.get('Authorization'),
                 'content-type': 'application/json', accept: 'application/json' },
      body: JSON.stringify(call.body),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2),
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || !PANEL_ANSWERS.has(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// ---- Phase 5a: everyday reads on Supabase ----
//
// GET /api/orders/<id>/, GET /api/orders/, GET /api/students/ and GET /api/auth/me/ run as store_api.order_get /
// order_list / student_list / me (supabase/store_parent.sql) for Supabase tokens when KV "sb_reads" is "on".
// Known parameters only, each at most once; ids lower-case UUIDs; dates YYYY-MM-DD; anything else to Django.
const ORDER_GET_PATH = /^\/api\/orders\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/$/;
const ISO_DATETIME_TZ = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$/;

function readsCall(url) {
  const p = url.searchParams;
  const seen = new Set();
  for (const key of p.keys()) {
    if (seen.has(key)) return null;
    seen.add(key);
  }
  const only = (keys) => [...p.keys()].every((k) => keys.includes(k));
  const base = url.toString();
  const m = url.pathname.match(ORDER_GET_PATH);
  if (m) return url.search ? null : { fn: 'order_get', get: { order_id: m[1] } };
  if (url.pathname === '/api/auth/me/') return url.search ? null : { fn: 'me', get: {} };
  const cursor = p.get('cursor');
  if (cursor !== null && !/^[A-Za-z0-9+/]+={0,2}$/.test(cursor)) return null;
  const pageSize = p.get('page_size');
  if (pageSize !== null && !/^[0-9]{1,9}$/.test(pageSize)) return null;
  if (url.pathname === '/api/orders/') {
    const keys = ['payment_attention', 'status', 'school', 'branch', 'city', 'student', 'date_from', 'date_to', 'updated_since'];
    if (!only([...keys, 'cursor', 'page_size'])) return null;
    const filters = {};
    for (const k of keys) if (p.get(k)) filters[k] = p.get(k);
    for (const k of ['school', 'branch', 'city', 'student']) if (filters[k] && !LOWER_UUID.test(filters[k])) return null;
    for (const k of ['date_from', 'date_to']) if (filters[k] && !ISO_DATE.test(filters[k])) return null;
    if (filters.updated_since && !ISO_DATETIME_TZ.test(filters.updated_since)) return null;
    return { fn: 'order_list', body: { filters, base, cursor: cursor || '', page_size: pageSize || '' } };
  }
  if (url.pathname === '/api/students/') {
    if (!only(['school', 'class_name', 'class', 'section', 'search', 'q', 'approval_status', 'pending', 'active',
               'id_card', 'page', 'page_size'])) return null;
    const idCard = p.get('id_card');
    if (idCard !== null && !['all', 'sent', 'not_sent'].includes(idCard)) return null;
    const filters = {};
    const school = p.get('school') || '';
    if (school && !LOWER_UUID.test(school)) return null;
    if (school) filters.school = school;
    const klass = p.get('class_name') || p.get('class') || '';
    if (klass) filters.class = klass;
    for (const k of ['section', 'approval_status', 'pending']) if (p.get(k)) filters[k] = p.get(k);
    const search = (p.get('search') || p.get('q') || '').trim();
    if (search) filters.search = search;
    if (p.has('active')) filters.active = p.get('active');
    if (idCard) filters.id_card = idCard;
    const page = p.get('page') || '';
    if (page && !/^[1-9][0-9]{0,5}$/.test(page)) return null;
    return { fn: 'student_list', body: { filters, base, page, page_size: pageSize || '' } };
  }
  return null;
}

async function readsToSupabase(request, env, url) {
  if (request.method !== 'GET' || !env.STORE_EDGE_SECRET) return null;
  if (bearerAlg(request) !== 'ES256') return null;
  const call = readsCall(url);
  if (!call) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_reads', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  try {
    const rpc = new URL(`/rpc/${call.fn}`, origin);
    let init;
    if (call.get) {
      for (const [k, v] of Object.entries(call.get)) rpc.searchParams.set(k, v);
      init = { headers: { 'x-store-edge': env.STORE_EDGE_SECRET, Authorization: request.headers.get('Authorization'),
                          accept: 'application/json' } };
    } else {
      init = { method: 'POST', body: JSON.stringify(call.body),
               headers: { 'x-store-edge': env.STORE_EDGE_SECRET, Authorization: request.headers.get('Authorization'),
                          'content-type': 'application/json', accept: 'application/json' } };
    }
    const res = await fetch(rpc.toString(), { ...init, signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2) });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || ![200, 404].includes(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// ---- Phase 5b: admin catalogue reads on Supabase ----
//
// GET /api/{categories,products,variants,city-prices}/[<id>/] run as store_api.<kind>_list / <kind>_get
// (supabase/store_admin.sql) for Supabase tokens when KV "sb_admin" is "on". Same parameter rules as the panel.
const ADMIN_KINDS = {
  categories: { fn: 'category', paging: 'page', filters: [] },
  products: { fn: 'product', paging: 'cursor', filters: ['category', 'school', 'gender', 'active', 'search', 'class', 'grade'],
              uuids: ['category', 'school'] },
  variants: { fn: 'variant', paging: 'cursor', filters: ['product', 'school'], uuids: ['product', 'school'] },
  'city-prices': { fn: 'city_price', paging: 'page', filters: ['city', 'product', 'school'], uuids: ['city', 'product', 'school'] },
};
const ADMIN_PATH = /^\/api\/(categories|products|variants|city-prices)\/(?:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/)?$/;

function adminCall(url) {
  const m = url.pathname.match(ADMIN_PATH);
  if (!m) return null;
  const kind = ADMIN_KINDS[m[1]];
  if (m[2]) return url.search ? null : { fn: `${kind.fn}_get`, get: { id: m[2] } };
  const p = url.searchParams;
  const seen = new Set();
  for (const key of p.keys()) {
    if (seen.has(key)) return null;
    seen.add(key);
  }
  const pagingKeys = kind.paging === 'cursor' ? ['cursor', 'page_size'] : ['page', 'page_size'];
  if (![...p.keys()].every((k) => kind.filters.includes(k) || pagingKeys.includes(k))) return null;
  const pageSize = p.get('page_size');
  if (pageSize !== null && !/^[0-9]{1,9}$/.test(pageSize)) return null;
  const filters = {};
  for (const k of kind.filters) {
    if (k === 'active') { if (p.has('active')) filters.active = p.get('active'); continue; }
    if (k === 'class' || k === 'grade') continue;
    if (p.get(k)) filters[k] = p.get(k);
  }
  const klass = p.get('class') || p.get('grade') || '';
  if (klass && kind.filters.includes('class')) filters.class = klass;
  for (const k of kind.uuids || []) if (filters[k] && !LOWER_UUID.test(filters[k])) return null;
  const body = { base: url.toString(), page_size: pageSize || '' };
  if (kind.filters.length) body.filters = filters;
  if (kind.paging === 'cursor') {
    const cursor = p.get('cursor');
    if (cursor !== null && !/^[A-Za-z0-9+/]+={0,2}$/.test(cursor)) return null;
    body.cursor = cursor || '';
  } else {
    const page = p.get('page') || '';
    if (page && !/^[1-9][0-9]{0,5}$/.test(page)) return null;
    body.page = page;
  }
  return { fn: `${kind.fn}_list`, body };
}

async function adminToSupabase(request, env, url) {
  if (request.method !== 'GET' || !env.STORE_EDGE_SECRET) return null;
  if (bearerAlg(request) !== 'ES256') return null;
  const call = adminCall(url);
  if (!call) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_admin', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  try {
    const rpc = new URL(`/rpc/${call.fn}`, origin);
    const headers = { 'x-store-edge': env.STORE_EDGE_SECRET, Authorization: request.headers.get('Authorization'),
                      accept: 'application/json' };
    let init = { headers };
    if (call.get) {
      for (const [k, v] of Object.entries(call.get)) rpc.searchParams.set(k, v);
    } else {
      init = { method: 'POST', body: JSON.stringify(call.body), headers: { ...headers, 'content-type': 'application/json' } };
    }
    const res = await fetch(rpc.toString(), { ...init, signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2) });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || ![200, 403, 404].includes(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// ---- T2/T3: stock reads and writes on Supabase ----
//
// GET /api/stock-balances/[low/|<id>/] and GET /api/stock-movements/ run as store_api.stock_*
// (supabase/store_stock.sql) for Supabase tokens when KV "sb_stock" is "on".
// POST /api/stock-movements/[bulk-receipt/] run as store_api.stock_movement_{create,bulk_receipt}
// when KV "sb_stock_writes" is "on"; status 0 falls back to Django, uncertain outcomes return 503.
const STOCK_BAL_GET_PATH = /^\/api\/stock-balances\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/$/;
const STOCK_WRITE_PATHS = {
  '/api/stock-movements/': 'stock_movement_create',
  '/api/stock-movements/bulk-receipt/': 'stock_movement_bulk_receipt',
};

function stockCall(url) {
  const m = url.pathname.match(STOCK_BAL_GET_PATH);
  if (m) return url.search ? null : { fn: 'stock_balance_get', get: { id: m[1] } };
  const isBal = url.pathname === '/api/stock-balances/' || url.pathname === '/api/stock-balances/low/';
  const isMov = url.pathname === '/api/stock-movements/';
  if (!isBal && !isMov) return null;
  const p = url.searchParams;
  const seen = new Set();
  for (const key of p.keys()) {
    if (seen.has(key)) return null;
    seen.add(key);
  }
  const allowed = isBal
    ? ['city', 'variant', 'school', 'product', 'scope', 'cursor', 'page_size']
    : ['variant', 'cursor', 'page_size'];
  if (![...p.keys()].every((k) => allowed.includes(k))) return null;
  const cursor = p.get('cursor');
  if (cursor !== null && !/^[A-Za-z0-9+/]+={0,2}$/.test(cursor)) return null;
  const pageSize = p.get('page_size');
  if (pageSize !== null && !/^[0-9]{1,9}$/.test(pageSize)) return null;
  const filters = {};
  for (const k of allowed) {
    if (k === 'cursor' || k === 'page_size') continue;
    if (p.get(k)) filters[k] = p.get(k);
  }
  for (const k of ['city', 'variant', 'school', 'product']) {
    if (filters[k] && !LOWER_UUID.test(filters[k])) return null;
  }
  const fn = url.pathname === '/api/stock-balances/low/'
    ? 'stock_balance_low'
    : (isBal ? 'stock_balance_list' : 'stock_movement_list');
  return { fn, body: { filters, base: url.toString(), cursor: cursor || '', page_size: pageSize || '' } };
}

async function stockToSupabase(request, env, url) {
  if (request.method !== 'GET' || !env.STORE_EDGE_SECRET) return null;
  if (bearerAlg(request) !== 'ES256') return null;
  const call = stockCall(url);
  if (!call) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_stock', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  try {
    const rpc = new URL(`/rpc/${call.fn}`, origin);
    const headers = {
      'x-store-edge': env.STORE_EDGE_SECRET,
      Authorization: request.headers.get('Authorization'),
      accept: 'application/json',
    };
    let init = { headers };
    if (call.get) {
      for (const [k, v] of Object.entries(call.get)) rpc.searchParams.set(k, v);
    } else {
      init = { method: 'POST', body: JSON.stringify(call.body), headers: { ...headers, 'content-type': 'application/json' } };
    }
    const res = await fetch(rpc.toString(), { ...init, signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2) });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || ![200, 403].includes(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return null;
  }
}

// PostgREST rejected the JWT before executing the write.
async function postgrestRejectedJwt(response) {
  if (response.status !== 401) return false;
  const error = await response.json();
  return error?.code === 'PGRST301' || error?.code === 'PGRST303';
}

async function stockWritesToSupabase(request, env, url, bodyBytes) {
  if (request.method !== 'POST' || url.search || !env.STORE_EDGE_SECRET) return null;
  const fn = STOCK_WRITE_PATHS[url.pathname];
  if (!fn || bearerAlg(request) !== 'ES256') return null;
  if (!/^application\/json\s*(;|$)/i.test(request.headers.get('content-type') || '')) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_stock_writes', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  let data;
  try {
    data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes || new Uint8Array()));
  } catch (_) {
    return null;
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
  try {
    const res = await fetch(new URL(`/rpc/${fn}`, origin).toString(), {
      method: 'POST',
      headers: {
        'x-store-edge': env.STORE_EDGE_SECRET,
        Authorization: request.headers.get('Authorization'),
        'content-type': 'application/json',
        accept: 'application/json',
      },
      body: JSON.stringify({ data }),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2),
    });
    if (await postgrestRejectedJwt(res)) return null;
    if (res.status === 200) {
      const answer = await res.json();
      if (answer && answer.status === 0) return null;
      if (answer && [201, 400, 403].includes(answer.status)) {
        return attachCors(new Response(JSON.stringify(answer.body), {
          status: answer.status,
          headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
        }), request);
      }
    }
  } catch (_) {
    // Fall through to controlled 503 so uncertain stock writes are never retried blindly on Django.
  }
  return attachCors(new Response(JSON.stringify({
    detail: 'Stock update status uncertain. Please refresh and check stock before retrying.',
  }), {
    status: 503,
    headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
  }), request);
}

// ---- Phase 5c: admin catalogue writes on Supabase ----
//
// PATCH /api/{variants,products}/<id>/, DELETE /api/{variants,city-prices}/<id>/, POST /api/city-prices/
// run as store_api.{variant_patch,product_patch,variant_delete,city_price_delete,city_price_upsert}
// (supabase/store_writes.sql) for Supabase tokens when KV "sb_writes" is "on".
const WRITES_ANSWERS = new Set([200, 201, 204, 400, 403]);
const WRITES_ROUTES = {
  'PATCH:variants:id': 'variant_patch',
  'PATCH:products:id': 'product_patch',
  'DELETE:variants:id': 'variant_delete',
  'POST:city-prices': 'city_price_upsert',
  'DELETE:city-prices:id': 'city_price_delete',
};

function writesUncertainError(request) {
  return attachCors(new Response(JSON.stringify({ detail: 'The write could not be confirmed. Refresh before trying again.' }), {
    status: 503,
    headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
  }), request);
}

async function writesToSupabase(request, env, url, bodyBytes) {
  if (url.search || !env.STORE_EDGE_SECRET) return null;
  const m = url.pathname.match(ADMIN_PATH);
  if (!m) return null;
  const fn = WRITES_ROUTES[`${request.method}:${m[1]}${m[2] ? ':id' : ''}`];
  if (!fn || bearerAlg(request) !== 'ES256') return null;
  const hasBody = request.method === 'PATCH' || request.method === 'POST';
  if (hasBody && !/^application\/json\s*(;|$)/i.test(request.headers.get('content-type') || '')) return null;
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_writes', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  const args = {};
  if (m[2]) args.id = m[2];
  if (hasBody) {
    let data;
    try {
      data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes || new Uint8Array()));
    } catch (_) {
      return null;
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
    args.data = data;
  }
  try {
    const res = await fetch(new URL(`/rpc/${fn}`, origin).toString(), {
      method: 'POST',
      headers: {
        'x-store-edge': env.STORE_EDGE_SECRET,
        Authorization: request.headers.get('Authorization'),
        'content-type': 'application/json',
        accept: 'application/json',
      },
      body: JSON.stringify(args),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2),
    });
    if (await postgrestRejectedJwt(res)) return null;
    if (res.status !== 200) return writesUncertainError(request);
    const answer = await res.json();
    if (answer && answer.status === 0) return null;
    if (!answer || !WRITES_ANSWERS.has(answer.status)) return writesUncertainError(request);
    if (answer.status === 204) {
      return attachCors(new Response(null, {
        status: 204,
        headers: { 'x-served-by': 'supabase', 'cache-control': 'no-store' },
      }), request);
    }
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
    }), request);
  } catch (_) {
    return writesUncertainError(request);
  }
}

// ---- Phase 6: ID card requests and the ID office panel on Supabase ----
//
// supabase/store_idcards.sql, for Supabase tokens when KV "sb_idcards" is "on":
//   GET  /api/id-card-requests/[<id>/[csv/]]   POST /api/id-card-requests/[<id>/status/]
//   GET  /api/id-office/schools/[<id>/]        GET|POST /api/id-office/classes/   DELETE /api/id-office/classes/<id>/
// Odd parameters, other methods and anything Supabase hands back (status 0) go to Django. A write Supabase may
// have made but did not confirm gets a 503, never a second try on Django. Photos and teacher logins stay on Django.
const IDCARD_PATH = /^\/api\/id-card-requests\/(?:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/(?:(status|csv)\/)?)?$/;
const OFFICE_PATH = /^\/api\/id-office\/(schools|classes)\/(?:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/)?$/;
const IDCARD_READ_ANSWERS = new Set([200, 400, 404]);
const IDCARD_WRITE_ANSWERS = new Set([200, 201, 204, 400, 403]);

// Which function, with what arguments; null = Django.
function idcardCall(method, url) {
  const p = url.searchParams;
  const keys = [...p.keys()];
  if (new Set(keys).size !== keys.length) return null;
  const only = (allowed) => keys.every((k) => allowed.includes(k));
  const uuidOk = (k) => !p.get(k) || LOWER_UUID.test(p.get(k));
  const pageOk = () => (!p.get('page') || /^[1-9][0-9]{0,5}$/.test(p.get('page')))
    && (!p.get('page_size') || /^[0-9]{1,9}$/.test(p.get('page_size')));
  const pick = (names) => Object.fromEntries(names.filter((k) => p.has(k)).map((k) => [k, p.get(k)]));
  const base = url.toString();
  let m = url.pathname.match(IDCARD_PATH);
  if (m) {
    const [, id, sub] = m;
    if (method === 'GET' && !id) {
      if (!only(['school', 'branch', 'status', 'search', 'page', 'page_size']) || !uuidOk('school') || !uuidOk('branch')
          || !pageOk()) return null;
      return { fn: 'idcard_list', read: true,
               args: { filters: pick(['school', 'branch', 'status', 'search']), base, page: p.get('page') || '',
                       page_size: p.get('page_size') || '' } };
    }
    if (keys.length) return null;
    if (method === 'GET' && id && !sub) return { fn: 'idcard_get', read: true, args: { id } };
    if (method === 'GET' && sub === 'csv') return { fn: 'idcard_csv', read: true, csv: true, args: { id } };
    if (method === 'POST' && !id) return { fn: 'idcard_send', body: true, args: {} };
    if (method === 'POST' && sub === 'status') return { fn: 'idcard_set_status', body: true, args: { id } };
    return null;
  }
  m = url.pathname.match(OFFICE_PATH);
  if (!m) return null;
  const [, kind, id] = m;
  if (kind === 'schools') {
    if (method !== 'GET') return null;
    if (id) return keys.length ? null : { fn: 'office_schools', read: true, args: { id } };
    if (!only(['search', 'has_new', 'page', 'page_size']) || !pageOk()) return null;
    return { fn: 'office_schools', read: true,
             args: { id: '', filters: pick(['search', 'has_new']), base, page: p.get('page') || '',
                     page_size: p.get('page_size') || '' } };
  }
  if (method === 'GET' && !id) {
    if (!only(['school', 'branch']) || !uuidOk('school') || !uuidOk('branch')) return null;
    return { fn: 'office_classes', read: true, args: { filters: pick(['school', 'branch']) } };
  }
  if (keys.length) return null;
  if (method === 'POST' && !id) return { fn: 'office_class_add', body: true, args: {} };
  if (method === 'DELETE' && id) return { fn: 'office_class_remove', args: { id } };
  return null;
}

function idcardUncertain(request) {
  return attachCors(new Response(JSON.stringify({ detail: 'This could not be confirmed. Refresh before trying again.' }), {
    status: 503,
    headers: { 'content-type': 'application/json', 'x-served-by': 'supabase', 'cache-control': 'no-store' },
  }), request);
}

async function idcardsToSupabase(request, env, url, bodyBytes) {
  if (!env.STORE_EDGE_SECRET) return null;
  const call = idcardCall(request.method, url);
  if (!call || bearerAlg(request) !== 'ES256') return null;
  if (call.body) {
    if (!/^application\/json\s*(;|$)/i.test(request.headers.get('content-type') || '')) return null;
    let data;
    try {
      data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes || new Uint8Array()));
    } catch (_) {
      return null;
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
    call.args.data = data;
  }
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_idcards', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  const headers = { 'x-store-edge': env.STORE_EDGE_SECRET, 'cache-control': 'no-store' };
  let res;
  try {
    res = await fetch(new URL(`/rpc/${call.fn}`, origin).toString(), {
      method: 'POST',
      headers: { 'x-store-edge': env.STORE_EDGE_SECRET, Authorization: request.headers.get('Authorization'),
                 'content-type': 'application/json', accept: 'application/json' },
      body: JSON.stringify(call.args),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS * 2),
    });
  } catch (_) {
    return call.read ? null : idcardUncertain(request);
  }
  try {
    if (await postgrestRejectedJwt(res.clone())) return null;
    if (res.status !== 200) return call.read ? null : idcardUncertain(request);
    const answer = await res.json();
    if (answer && answer.status === 0) return null;
    const allowed = call.read ? IDCARD_READ_ANSWERS : IDCARD_WRITE_ANSWERS;
    if (!answer || !allowed.has(answer.status)) return call.read ? null : idcardUncertain(request);
    delete headers['x-store-edge'];
    headers['x-served-by'] = 'supabase';
    if (answer.status === 204) return attachCors(new Response(null, { status: 204, headers }), request);
    if (call.csv && answer.status === 200) {
      const { filename, text } = answer.body || {};
      if (typeof filename !== 'string' || typeof text !== 'string' || !/^[A-Za-z0-9-]+\.csv$/.test(filename)) return null;
      return attachCors(new Response(text, { status: 200, headers: { ...headers, 'content-type': 'text/csv; charset=utf-8',
        'content-disposition': `attachment; filename="${filename}"` } }), request);
    }
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status, headers: { ...headers, 'content-type': 'application/json' },
    }), request);
  } catch (_) {
    return call.read ? null : idcardUncertain(request);
  }
}

async function bossToSupabase(request, env, url) {
  if (request.method !== 'GET' || !env.STORE_EDGE_SECRET) return null;
  const fn = BOSS_PATHS[url.pathname];
  if (!fn || bearerAlg(request) !== 'ES256') return null;
  const p = url.searchParams;
  const args = {};
  if (fn !== 'boss_filters') {
    if (!onlyKeys(p, ['date_from', 'from', 'date_to', 'to', 'city', 'school', 'category'])) return null;
    const from = p.get('date_from') || p.get('from') || '';
    const to = p.get('date_to') || p.get('to') || '';
    if ((from && !ISO_DATE.test(from)) || (to && !ISO_DATE.test(to))) return null;
    args.date_from = from;
    args.date_to = to;
    for (const key of ['city', 'school', 'category']) {
      const v = p.get(key) || '';
      if (v && !UUID_RE.test(v)) return null;
      if (v) args[key] = v;
    }
  } else if (p.toString()) {
    return null;
  }
  const [origin, switchValue] = await Promise.all([
    env.CONFIG.get('sb_origin', { cacheTtl: 60 }),
    env.CONFIG.get('sb_boss', { cacheTtl: 60 }),
  ]);
  if (!origin || switchValue !== 'on') return null;
  try {
    const rpc = new URL(`/rpc/${fn}`, origin);
    for (const [k, v] of Object.entries(args)) rpc.searchParams.set(k, v);
    const res = await fetch(rpc.toString(), {
      headers: { 'x-store-edge': env.STORE_EDGE_SECRET, Authorization: request.headers.get('Authorization'),
                 accept: 'application/json' },
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS),
    });
    if (res.status !== 200) return null;
    const answer = await res.json();
    if (!answer || ![200, 400, 403].includes(answer.status)) return null;
    return attachCors(new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'content-type': 'application/json', 'x-served-by': 'supabase' },
    }), request);
  } catch (_) {
    return null;
  }
}

async function forwardToShowcase(env, request, bodyBytes) {
  if (!env.SHOWCASE) return null;
  const init = {
    method: request.method,
    headers: request.headers,
    redirect: request.redirect,
  };
  if (bodyBytes && !['GET', 'HEAD'].includes(request.method)) {
    init.body = bodyBytes;
  }
  return env.SHOWCASE.fetch(request.url, init);
}

function attachCors(res, request) {
  const cors = getCorsHeaders(request);
  if (!cors) return res;
  const out = new Response(res.body, res);
  for (const [k, v] of Object.entries(cors)) {
    out.headers.set(k, v);
  }
  return out;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === '/__origin') return register(request, env);

    // The React app is served from the assets bundled with this Worker (frontend/dist), so a frontend
    // change goes live with `wrangler deploy` alone. Only the server's own paths go through the tunnel.
    if (!SERVER_PATH.test(url.pathname)) {
      const res = await env.ASSETS.fetch(request);
      const out = new Response(res.body, res);
      out.headers.set('x-served-by', 'worker');
      if (!url.pathname.startsWith('/assets/')) out.headers.set('cache-control', 'no-cache');
      return out;
    }

    // Answer CORS preflight for the app's own origins here; anything else goes on to Django as before.
    const preflightCors = request.method === 'OPTIONS' ? getCorsHeaders(request) : null;
    if (preflightCors) {
      return new Response(null, { status: 204, headers: preflightCors });
    }

    // Retailer endpoints (/api/retail/...) live on Cloudflare Showcase (D1 + KV).
    const isRetail = url.pathname.startsWith('/api/retail/');
    const isAuth = url.pathname === '/api/auth/token/' || url.pathname === '/api/auth/token/refresh/' || url.pathname === '/api/auth/me/';
    const isStoreTransaction = /^\/api\/(auth\/otp|orders|payments)(\/|$)/.test(url.pathname);
    const isPublicRetail = url.pathname.startsWith('/api/public/schools/') || url.pathname.startsWith('/api/public/mockups/');

    if (url.pathname.startsWith('/api/public/')) {
      const sb = await fromSupabase(request, env, url);
      if (sb) return sb;
    }
    if (url.pathname.startsWith('/api/panel/boss/')) {
      const sb = await bossToSupabase(request, env, url);
      if (sb) return sb;
    }
    if (request.method === 'GET' && ADMIN_PATH.test(url.pathname)) {
      const sb = await adminToSupabase(request, env, url);
      if (sb) return sb;
    }
    if (request.method === 'GET' && (url.pathname.startsWith('/api/stock-balances/') || url.pathname === '/api/stock-movements/')) {
      const sb = await stockToSupabase(request, env, url);
      if (sb) return sb;
    }
    if (request.method === 'GET' && (url.pathname.startsWith('/api/orders/') || url.pathname === '/api/students/'
                                     || url.pathname === '/api/auth/me/')) {
      const sb = await readsToSupabase(request, env, url);
      if (sb) return sb;
    }
    if (PANEL_ROUTES[url.pathname]) {
      const sb = await panelToSupabase(request, env, url);
      if (sb) return sb;
    }
    if (url.pathname.startsWith('/api/panel/') && !PANEL_ROUTES[url.pathname]) {
      const sb = await panelListToSupabase(request, env, url);
      if (sb) return sb;
    }

    const bodyBytes = ['POST', 'PUT', 'PATCH'].includes(request.method)
      ? await request.arrayBuffer()
      : null;

    if (url.pathname === RAZORPAY_WEBHOOK_PATH) {
      const sb = await webhookToSupabase(request, env, bodyBytes);
      if (sb) return sb;
    }
    if (url.pathname.startsWith('/api/orders/')) {
      const sb = (await ordersToSupabase(request, env, url, bodyBytes))
        || (await statusToSupabase(request, env, url, bodyBytes))
        || (await checkoutToSupabase(request, env, url, bodyBytes));
      if (sb) return sb;
    }
    if (request.method === 'POST' && url.pathname.startsWith('/api/stock-movements/')) {
      const sb = await stockWritesToSupabase(request, env, url, bodyBytes);
      if (sb) return sb;
    }

    if (request.method !== 'GET' && ADMIN_PATH.test(url.pathname)) {
      const sb = await writesToSupabase(request, env, url, bodyBytes);
      if (sb) return sb;
    }

    // supabase/store_idcards.sql keeps staff cards private and saves the extended student fields.
    if (url.pathname.startsWith('/api/id-card-requests/') || url.pathname.startsWith('/api/id-office/')) {
      const sb = await idcardsToSupabase(request, env, url, bodyBytes);
      if (sb) return sb;
    }

    if (isRetail && env.SHOWCASE) {
      try {
        const scRes = await forwardToShowcase(env, request, bodyBytes);
        if (scRes) {
          const out = attachCors(new Response(scRes.body, scRes), request);
          out.headers.set('x-served-by', 'showcase');
          return out;
        }
      } catch (_) {}
    }

    const origin = await env.CONFIG.get('origin', { cacheTtl: 60 });
    if (!origin) {
      if ((isAuth || isRetail || isPublicRetail) && env.SHOWCASE) {
        const scRes = await forwardToShowcase(env, request, bodyBytes);
        if (scRes) return attachCors(scRes, request);
      }
      return offline(request);
    }

    try {
      const headers = new Headers(request.headers);
      headers.set('X-Forwarded-Host', url.host);
      const init = {
        method: request.method,
        headers,
        redirect: request.redirect,
      };
      if (bodyBytes && !['GET', 'HEAD'].includes(request.method)) {
        init.body = bodyBytes;
      }
      const upstreamUrl = new URL(url.pathname + url.search, origin);
      let res = await fetch(upstreamUrl.toString(), init);
      if (request.method === 'GET' && url.pathname === '/api/public/products/' && res.ok) {
        res = await publicProductPage(res, url);
      }

      // Keep live sign-in, orders and payments on the same backend.
      // Preserve structured application errors when Django is reachable.
      if (isStoreTransaction) {
        if (TUNNEL_DOWN.has(res.status) && !res.headers.get('content-type')?.includes('application/json')) {
          return attachCors(offline(), request);
        }
        const out = attachCors(new Response(res.body, res), request);
        out.headers.set('x-served-by', 'local');
        return out;
      }

      // If Django returns 401 on auth (e.g. retailer account in D1) or 404 on retail/public assets, fall back to showcase
      if (
        ((isAuth && res.status === 401) ||
          ((isRetail || isPublicRetail) && res.status === 404) ||
          TUNNEL_DOWN.has(res.status)) &&
        env.SHOWCASE
      ) {
        try {
          const scRes = await forwardToShowcase(env, request, bodyBytes);
          if (scRes && (scRes.ok || (TUNNEL_DOWN.has(res.status) && scRes.status !== 404))) {
            const out = attachCors(new Response(scRes.body, scRes), request);
            out.headers.set('x-served-by', 'showcase-fallback');
            return out;
          }
        } catch (_) {}
      }

      if (TUNNEL_DOWN.has(res.status)) return offline(request);
      const out = attachCors(new Response(res.body, res), request);
      out.headers.set('x-served-by', 'local');
      return out;
    } catch (_) {
      if ((isAuth || isRetail || isPublicRetail) && env.SHOWCASE) {
        try {
          const scRes = await forwardToShowcase(env, request, bodyBytes);
          if (scRes) return attachCors(scRes, request);
        } catch (_) {}
      }
      return offline(request);
    }
  },
};
