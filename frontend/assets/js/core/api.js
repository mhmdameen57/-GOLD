// API client (P4-T06). Same-origin cookies carry the session; the JS never sees the JWT.
import { API_BASE, isMockEnabled, REQUEST_TIMEOUT_MS } from './config.js';

export { API_BASE };

const CSRF_COOKIE = 'csrf_token';
const CSRF_HEADER = 'X-CSRF-Token';
const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

export class ApiError extends Error {
  constructor(status, code, message, details = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

function readCookie(name) {
  const doc = globalThis.document;
  if (!doc?.cookie) return null;
  const match = doc.cookie.split('; ').find((c) => c.startsWith(`${name}=`));
  return match ? decodeURIComponent(match.slice(name.length + 1)) : null;
}

function defaultUnauthorizedHandler() {
  const loc = globalThis.location;
  if (!loc || /^\/(login|register)/.test(loc.pathname)) return;
  const next = encodeURIComponent(loc.pathname + loc.search);
  loc.assign(`/login.html?next=${next}`);
}

let onUnauthorized = defaultUnauthorizedHandler;
let mockEnabled = null;
let refreshing = null;

/** Override what happens when the session cannot be refreshed (tests, custom flows). */
export function setUnauthorizedHandler(handler) {
  onUnauthorized = handler;
}

/** Test hook: force mock mode on/off (null = auto-detect). */
export function _setMockMode(value) {
  mockEnabled = value;
}

function buildUrl(path, query) {
  const qs = query
    ? new URLSearchParams(
        Object.entries(query).filter(([, v]) => v !== undefined && v !== null && v !== ''),
      ).toString()
    : '';
  return `${API_BASE}${path}${qs ? `?${qs}` : ''}`;
}

async function send(method, path, { body, query, timeoutMs, signal }) {
  if (mockEnabled ?? isMockEnabled()) {
    const { handleRequest } = await import('./mock.js');
    return handleRequest(method, path, { body, query });
  }

  const controller = new AbortController();
  const timer = setTimeout(
    () => controller.abort(new DOMException('timeout', 'TimeoutError')),
    timeoutMs,
  );
  const onAbort = () => controller.abort(signal.reason);
  signal?.addEventListener('abort', onAbort, { once: true });

  const headers = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (!SAFE_METHODS.has(method)) {
    const csrf = readCookie(CSRF_COOKIE);
    if (csrf) headers[CSRF_HEADER] = csrf;
  }

  try {
    const res = await fetch(buildUrl(path, query), {
      method,
      credentials: 'same-origin',
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
    if (res.status === 204) return { status: 204, data: null };
    let data;
    try {
      data = await res.json();
    } catch {
      throw new ApiError(res.status, 'BAD_RESPONSE', 'Response is not JSON');
    }
    return { status: res.status, data };
  } catch (err) {
    if (err instanceof ApiError) throw err;
    if (signal?.aborted) throw new ApiError(0, 'ABORTED', 'Request aborted');
    if (err?.name === 'AbortError' || err?.name === 'TimeoutError') {
      throw new ApiError(0, 'TIMEOUT', 'Request timed out');
    }
    throw new ApiError(0, 'NETWORK_ERROR', 'Network error');
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', onAbort);
  }
}

/** One refresh at a time: concurrent 401s share the same refresh request. */
function refreshSession() {
  refreshing ??= send('POST', '/auth/refresh', { timeoutMs: REQUEST_TIMEOUT_MS })
    .then((res) => res.status >= 200 && res.status < 300)
    .catch(() => false)
    .finally(() => {
      refreshing = null;
    });
  return refreshing;
}

/**
 * Call the API. Resolves with `data` for 2xx (and for any status in `acceptStatuses`, as
 * `{ status, data }` when `raw: true`). Throws ApiError otherwise.
 * On 401 it refreshes the session once and retries; if that fails it calls the unauthorized handler.
 */
export async function request(
  path,
  {
    method = 'GET',
    body,
    query,
    timeoutMs = REQUEST_TIMEOUT_MS,
    signal,
    acceptStatuses = [],
    raw = false,
    retryOn401 = true,
  } = {},
) {
  const res = await send(method, path, { body, query, timeoutMs, signal });
  const ok = (res.status >= 200 && res.status < 300) || acceptStatuses.includes(res.status);
  if (ok) return raw ? res : res.data;

  if (res.status === 401 && retryOn401 && !path.startsWith('/auth/')) {
    if (await refreshSession()) {
      return request(path, {
        method,
        body,
        query,
        timeoutMs,
        signal,
        acceptStatuses,
        raw,
        retryOn401: false,
      });
    }
    onUnauthorized();
  }

  const err = res.data?.error ?? {};
  throw new ApiError(
    res.status,
    err.code ?? 'HTTP_ERROR',
    err.message ?? `HTTP ${res.status}`,
    err.details ?? {},
  );
}

export const api = {
  get: (path, opts) => request(path, { ...opts, method: 'GET' }),
  post: (path, body, opts) => request(path, { ...opts, method: 'POST', body }),
  put: (path, body, opts) => request(path, { ...opts, method: 'PUT', body }),
  patch: (path, body, opts) => request(path, { ...opts, method: 'PATCH', body }),
  del: (path, opts) => request(path, { ...opts, method: 'DELETE' }),
};
