// Drives the real Worker (frontend/worker/index.js) against a local PostgREST stand-in that runs the real
// store_api SQL (supabase/worker_real_sql.py starts it). Prints one JSON line per request.
// Usage: node worker_real_sql.mjs <shim origin> <token> <requests.json>
import { readFileSync } from 'node:fs';
import worker from '../frontend/worker/index.js';

const [, , shim, token, file] = process.argv;
const requests = JSON.parse(readFileSync(file, 'utf8'));
const kv = { origin: 'http://127.0.0.1:9', sb_origin: shim, sb_stock_writes: 'on', sb_status: 'on', sb_reads: 'on' };
const env = { STORE_EDGE_SECRET: 'edge', CONFIG: { get: async (k) => kv[k] ?? null }, ASSETS: { fetch: async () => new Response('app') } };

for (const r of requests) {
  const headers = { 'content-type': 'application/json', Authorization: `Bearer ${token}` };
  const res = await worker.fetch(new Request(`https://school-store-live.colorbenz.workers.dev${r.path}`, {
    method: r.method, headers, body: r.body ? JSON.stringify(r.body) : undefined,
  }), env);
  const text = await res.text();
  console.log(JSON.stringify({ label: r.label, status: res.status, served_by: res.headers.get('x-served-by'), body: JSON.parse(text || '{}') }));
}
