import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';

import {
  ApiError,
  _setMockMode,
  api,
  request,
  setUnauthorizedHandler,
} from '../../assets/js/core/api.js';

const realFetch = globalThis.fetch;
let unauthorized = 0;

beforeEach(() => {
  _setMockMode(false);
  unauthorized = 0;
  setUnauthorizedHandler(() => unauthorized++);
});
afterEach(() => {
  globalThis.fetch = realFetch;
  delete globalThis.document;
});

function json(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** Queue of responses; records every call. */
function fakeFetch(...responses) {
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, ...opts });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return typeof next === 'function' ? next(url, opts) : next;
  };
  return calls;
}

test('2xx resolves with data; query params skip empty values', async () => {
  const calls = fakeFetch(json(200, { ok: 1 }));
  const data = await api.get('/candles', { query: { tf: 'H1', to: undefined, limit: 500, x: '' } });
  assert.deepEqual(data, { ok: 1 });
  assert.equal(calls[0].url, '/api/v1/candles?tf=H1&limit=500');
  assert.equal(calls[0].credentials, 'same-origin');
});

test('non-2xx throws ApiError built from the unified error body', async () => {
  fakeFetch(
    json(409, { error: { code: 'RISK_DAILY_LIMIT', message: 'limit', details: { a: 1 } } }),
  );
  await assert.rejects(api.post('/x', {}), (e) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.status, 409);
    assert.equal(e.code, 'RISK_DAILY_LIMIT');
    assert.deepEqual(e.details, { a: 1 });
    return true;
  });
});

test('acceptStatuses + raw return status and body (used by /health)', async () => {
  fakeFetch(json(503, { status: 'degraded' }));
  const res = await request('/health', { acceptStatuses: [503], raw: true });
  assert.deepEqual(res, { status: 503, data: { status: 'degraded' } });
});

test('unsafe methods send JSON and the CSRF token from the cookie', async () => {
  globalThis.document = { cookie: 'foo=1; csrf_token=abc%3D%3D' };
  const calls = fakeFetch(json(200, {}), json(200, {}));
  await api.put('/settings', { risk_percent: 1 });
  assert.equal(calls[0].method, 'PUT');
  assert.equal(calls[0].headers['Content-Type'], 'application/json');
  assert.equal(calls[0].headers['X-CSRF-Token'], 'abc==');
  assert.equal(calls[0].body, '{"risk_percent":1}');
  await api.get('/settings');
  assert.equal(calls[1].headers['X-CSRF-Token'], undefined);
});

test('401 → refresh once → retry succeeds', async () => {
  const calls = fakeFetch(json(401, {}), json(200, {}), json(200, { me: 1 }));
  assert.deepEqual(await api.get('/me'), { me: 1 });
  assert.deepEqual(
    calls.map((c) => `${c.method} ${c.url}`),
    ['GET /api/v1/me', 'POST /api/v1/auth/refresh', 'GET /api/v1/me'],
  );
  assert.equal(unauthorized, 0);
});

test('401 with failed refresh calls the unauthorized handler and throws', async () => {
  fakeFetch(json(401, {}), json(401, {}));
  await assert.rejects(api.get('/me'), (e) => e.status === 401);
  assert.equal(unauthorized, 1);
});

test('concurrent 401s share a single refresh request', async () => {
  const calls = fakeFetch(
    json(401, {}),
    json(401, {}),
    () => new Promise((r) => setTimeout(() => r(json(200, {})), 10)),
    json(200, { n: 1 }),
    json(200, { n: 2 }),
  );
  await Promise.all([api.get('/a'), api.get('/b')]);
  assert.equal(calls.filter((c) => c.url.endsWith('/auth/refresh')).length, 1);
});

test('204 resolves with null', async () => {
  fakeFetch(new Response(null, { status: 204 }));
  assert.equal(await api.del('/x'), null);
});

test('network failure, bad JSON and timeout map to error codes', async () => {
  fakeFetch(new TypeError('fetch failed'));
  await assert.rejects(api.get('/x'), (e) => e.code === 'NETWORK_ERROR');

  fakeFetch(new Response('<html>', { status: 502 }));
  await assert.rejects(api.get('/x'), (e) => e.code === 'BAD_RESPONSE' && e.status === 502);

  globalThis.fetch = (_url, { signal }) =>
    new Promise((_resolve, reject) =>
      signal.addEventListener('abort', () => reject(signal.reason)),
    );
  await assert.rejects(api.get('/x', { timeoutMs: 20 }), (e) => e.code === 'TIMEOUT');
});

test('caller abort maps to ABORTED', async () => {
  globalThis.fetch = (_url, { signal }) =>
    new Promise((_resolve, reject) =>
      signal.addEventListener('abort', () => reject(signal.reason)),
    );
  const ctrl = new AbortController();
  const p = api.get('/x', { signal: ctrl.signal });
  ctrl.abort();
  await assert.rejects(p, (e) => e.code === 'ABORTED');
});
