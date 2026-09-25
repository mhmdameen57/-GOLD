// Mock backend (P4-T11) — lets the frontend run with no API. Enabled with ?mock=1 on localhost.
//
// Prices come from a deterministic function of time, so any window of candles (and live ticks)
// is always consistent, however the chart pages through history.
import { TIMEFRAMES } from './config.js';
import { bucketStart } from './candles.js';
import * as account from './mock-account.js';
import * as backtests from './mock-backtests.js';

const SYMBOL = 'XAUUSD';
const BASE_PRICE = 2650;

// ---------------------------------------------------------------------------
// Deterministic price model
// ---------------------------------------------------------------------------

/** Hash an integer to [0, 1). */
function hash01(n) {
  let t = (n + 0x6d2b79f5) | 0;
  t = Math.imul(t ^ (t >>> 15), t | 1);
  t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
}

/** Smooth value noise in [-1, 1] at continuous position x. */
function noise(x, seed) {
  const i = Math.floor(x);
  const f = x - i;
  const u = f * f * (3 - 2 * f);
  const a = hash01(i * 7919 + seed) * 2 - 1;
  const b = hash01((i + 1) * 7919 + seed) * 2 - 1;
  return a + (b - a) * u;
}

/** Mock XAU/USD mid price at UNIX time `t` (seconds). Range ≈ 2560–2740. */
export function priceAt(t) {
  const trend = 55 * noise(t / (86400 * 9), 11);
  const swing = 22 * noise(t / (86400 * 1.5), 23);
  const intraday = 7 * noise(t / (3600 * 4), 37);
  const micro = 1.6 * noise(t / 240, 41);
  return BASE_PRICE + trend + swing + intraday + micro;
}

const round2 = (v) => Math.round(v * 100) / 100;

function candleAt(start, tf) {
  const open = priceAt(start);
  const close = priceAt(start + tf);
  // Sample inside the bucket for realistic wicks.
  const samples = [0.25, 0.5, 0.75].map((f) => priceAt(start + tf * f));
  const wick = Math.sqrt(tf / 3600) * 1.5;
  const high = Math.max(open, close, ...samples) + wick * hash01(start / 60 + 1);
  const low = Math.min(open, close, ...samples) - wick * hash01(start / 60 + 2);
  return {
    time: start,
    open: round2(open),
    high: round2(high),
    low: round2(low),
    close: round2(close),
    volume: Math.round(500 + 4500 * hash01(start / 60 + 3) * Math.sqrt(tf / 60)),
  };
}

/** Candles for `tf` ending at the bucket containing `to` (inclusive), oldest first. Skips weekends. */
export function generateCandles(tf, { to, limit = 500 } = {}) {
  const tfSec = TIMEFRAMES[tf];
  if (!tfSec) throw new Error(`Unknown timeframe ${tf}`);
  const now = Math.floor(Date.now() / 1000);
  let start = bucketStart(Math.min(to ?? now, now), tfSec);
  const out = [];
  while (out.length < limit) {
    const day = new Date(start * 1000).getUTCDay();
    const hour = new Date(start * 1000).getUTCHours();
    // Gold trades Sun 22:00 → Fri 21:00 UTC; intraday candles skip the weekend gap.
    const isWeekend =
      tfSec < 86400 && (day === 6 || (day === 0 && hour < 22) || (day === 5 && hour >= 21));
    if (!isWeekend) {
      const c = candleAt(start, tfSec);
      // The current bucket is still forming: close at the live price.
      if (start + tfSec > now) {
        c.close = round2(priceAt(now));
        c.high = Math.max(c.high, c.close);
        c.low = Math.min(c.low, c.close);
      }
      out.push(c);
    }
    start -= tfSec;
  }
  return out.reverse();
}

/** Daily report (P6-T04) in the API's shape. */
function mockReport(source) {
  const price = round2(priceAt(Date.now() / 1000));
  return {
    day: new Date().toISOString().slice(0, 10),
    created_at: new Date().toISOString(),
    source,
    text: [
      `تقرير الذهب الصباحي — السعر ${price}`,
      `H1: ترند صاعد · دعم ${round2(price - 12)} (3 لمسات) · مقاومة ${round2(price + 9)} (4 لمسات)`,
      'H4: ترند عرضي · D1: ترند صاعد',
      'أحداث اليوم المهمة: 15:30 USD Core PCE Price Index m/m',
      'الاقتصاد الكلي: +0.18 (الدولار +0.31، العائد الحقيقي -0.12)',
      'إشارات آخر 24 ساعة: 3 (معتمدة 1، مرفوضة 2).',
      'للمساعدة في القرار فقط — ليست نصيحة مالية.',
    ].join('\n'),
    data: {},
  };
}

/**
 * Market structure over the mock candles — the same ATR zigzag as app.analysis.market_structure
 * (swings confirmed after a 1.5 × ATR reversal; zones cluster swings within 0.3 × ATR).
 */
export function mockStructure(tf) {
  const candles = generateCandles(tf, { limit: 500 });
  const atr = candles.reduce((a, c) => a + (c.high - c.low), 0) / candles.length;
  const th = 1.5 * atr;
  const swings = [];
  let dir = 0;
  let hi = 0;
  let lo = 0;
  candles.forEach((c, i) => {
    if (dir >= 0 && c.high >= candles[hi].high) hi = i;
    if (dir <= 0 && c.low <= candles[lo].low) lo = i;
    if (dir >= 0 && hi < i && c.low <= candles[hi].high - th) {
      swings.push({ i: hi, price: candles[hi].high, kind: 'high' });
      dir = -1;
      lo = i;
    } else if (dir <= 0 && lo < i && c.high >= candles[lo].low + th) {
      swings.push({ i: lo, price: candles[lo].low, kind: 'low' });
      dir = 1;
      hi = i;
    }
  });
  const last = {};
  const labelled = swings.map((w) => {
    const prev = last[w.kind];
    last[w.kind] = w.price;
    const up = prev !== undefined && w.price > prev;
    const label =
      prev === undefined ? null : w.kind === 'high' ? (up ? 'HH' : 'LH') : up ? 'HL' : 'LL';
    const time = new Date(candles[w.i].time * 1000).toISOString();
    return { time, price: round2(w.price), kind: w.kind, label };
  });
  const zones = [];
  for (const w of swings) {
    const z = zones.find((x) => Math.abs(x.centre - w.price) <= 0.3 * atr);
    if (z) {
      z.prices.push(w.price);
      z.centre = z.prices.reduce((a, b) => a + b, 0) / z.prices.length;
    } else zones.push({ centre: w.price, prices: [w.price] });
  }
  const close = candles.at(-1).close;
  const highs = swings.filter((w) => w.kind === 'high').slice(-2);
  const lows = swings.filter((w) => w.kind === 'low').slice(-2);
  let trend = 'sideways';
  if (highs.length === 2 && lows.length === 2) {
    if (highs[1].price > highs[0].price && lows[1].price > lows[0].price && close > lows[1].price)
      trend = 'up';
    if (highs[1].price < highs[0].price && lows[1].price < lows[0].price && close < highs[1].price)
      trend = 'down';
  }
  return {
    timeframe: tf,
    trend,
    swings: labelled,
    zones: zones
      .filter((z) => z.prices.length >= 2)
      .sort((a, b) => Math.abs(a.centre - close) - Math.abs(b.centre - close))
      .slice(0, 8)
      .map((z) => ({
        centre: round2(z.centre),
        top: round2(z.centre + 0.3 * atr),
        bottom: round2(z.centre - 0.3 * atr),
        touches: z.prices.length,
        kind: z.centre <= close ? 'support' : 'resistance',
      })),
  };
}

// ---------------------------------------------------------------------------
// Fixtures (frontend/mocks/*.json) with relative times and prices
// ---------------------------------------------------------------------------

const fixtureCache = new Map();

async function fixture(name) {
  if (!fixtureCache.has(name)) {
    fixtureCache.set(
      name,
      fetch(`/mocks/${name}.json`).then((r) => {
        if (!r.ok) throw new Error(`Missing fixture ${name}`);
        return r.json();
      }),
    );
  }
  return structuredClone(await fixtureCache.get(name));
}

const REL_TIME = /^([+-]\d+(?:\.\d+)?)([smhd])$/;
const REL_PRICE = /^@([+-]\d+(?:\.\d+)?)$/;
const UNIT = { s: 1, m: 60, h: 3600, d: 86400 };

/** "-35m" → ISO time relative to now; "@+12.5" → current price + 12.5. Applied recursively. */
export function resolveRelative(value, nowMs, price) {
  if (Array.isArray(value)) return value.map((v) => resolveRelative(v, nowMs, price));
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).map(([k, v]) => [k, resolveRelative(v, nowMs, price)]),
    );
  }
  if (typeof value === 'string') {
    const time = value.match(REL_TIME);
    if (time) return new Date(nowMs + Number(time[1]) * UNIT[time[2]] * 1000).toISOString();
    const rel = value.match(REL_PRICE);
    if (rel) return round2(price + Number(rel[1]));
  }
  return value;
}

async function resolvedFixture(name) {
  const now = Date.now();
  return resolveRelative(await fixture(name), now, priceAt(now / 1000));
}

// ---------------------------------------------------------------------------
// In-memory state
// ---------------------------------------------------------------------------

const state = {
  killSwitch: { active: false, changed_at: null, changed_by: null },
  signalStatus: new Map(), // id → status changed in this session (cancel, execute)
  executions: new Map(), // signal id → execution
};

const MOCK_BROKER = () => ({
  at: new Date().toISOString(),
  broker: 'mt5',
  connected: true,
  account: '5039874@MetaQuotes-Demo',
  currency: 'USD',
  balance: 10000,
  equity: 10000,
  demo: true,
  hedging: true,
  trade_allowed: true,
  fresh: true,
  ready: true,
});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const ok = (data, status = 200) => ({ status, data });
const error = (status, code, message, details = {}) => ({
  status,
  data: { error: { code, message, details } },
});

// ---------------------------------------------------------------------------
// Request router
// ---------------------------------------------------------------------------

const routes = [
  [
    'GET',
    /^\/health$/,
    () =>
      ok({
        status: 'ok',
        version: 'mock',
        checks: {
          database: { status: 'up', latency_ms: 1.4 },
          redis: { status: 'up', latency_ms: 0.6 },
        },
      }),
  ],
  ['GET', /^\/strategies$/, async () => ok(await fixture('strategies'))],
  [
    'POST',
    /^\/backtests$/,
    async ({ body }) => backtests.createRun(body, await fixture('strategies')),
  ],
  ['GET', /^\/backtests$/, ({ query }) => backtests.listRuns(Number(query?.limit ?? 20))],
  ['GET', /^\/backtests\/([\w-]+)$/, (_req, [, id]) => backtests.getRun(id)],
  [
    'GET',
    /^\/backtests\/([\w-]+)\/trades$/,
    ({ query }, [, id]) =>
      backtests.getTrades(id, Number(query?.offset ?? 0), Number(query?.limit ?? 200)),
  ],
  [
    'GET',
    /^\/candles$/,
    ({ query }) => {
      const tf = query?.tf ?? 'H1';
      if (!TIMEFRAMES[tf]) return error(422, 'VALIDATION_ERROR', `Unknown timeframe ${tf}`);
      const limit = Math.min(Number(query?.limit ?? 500), 5000);
      const to = query?.to ? Number(query.to) : undefined;
      return ok({ symbol: SYMBOL, timeframe: tf, candles: generateCandles(tf, { to, limit }) });
    },
  ],
  ['GET', /^\/market\/status$/, async () => ok(await resolvedFixture('market-status'))],
  ['GET', /^\/market\/structure$/, ({ query }) => ok(mockStructure(query?.tf ?? 'H1'))],
  ['GET', /^\/reports\/daily$/, () => ok({ items: [mockReport('template')] })],
  [
    'POST',
    /^\/reports\/daily$/,
    () => {
      const report = mockReport('ai');
      broadcast('report.daily', 'system', report);
      return ok(report, 201);
    },
  ],
  [
    'GET',
    /^\/signals$/,
    async ({ query }) => {
      let items = await signals();
      const statuses = query?.status ? query.status.split(',') : null;
      if (statuses) items = items.filter((s) => statuses.includes(s.status));
      if (query?.strategy) items = items.filter((s) => s.strategy === query.strategy);
      if (query?.direction) items = items.filter((s) => s.direction === query.direction);
      if (query?.from) items = items.filter((s) => s.candle_time >= query.from);
      if (query?.to) items = items.filter((s) => s.candle_time <= query.to);
      return ok({ items, total: items.length });
    },
  ],
  [
    'GET',
    /^\/signals\/([\w-]+)$/,
    async (_req, [, id]) => {
      const signal = (await signals()).find((s) => s.id === id);
      return signal ? ok({ ...signal, audit: auditTrail(signal) }) : error(404, 'NOT_FOUND', '');
    },
  ],
  [
    'POST',
    /^\/signals\/([\w-]+)\/cancel$/,
    async (_req, [, id]) => {
      const signal = (await signals()).find((s) => s.id === id);
      if (!signal) return error(404, 'NOT_FOUND', '');
      if (signal.status !== 'active') return error(409, 'INVALID_STATE', '');
      state.signalStatus.set(id, 'cancelled');
      const updated = { ...signal, status: 'cancelled' };
      broadcast('signal.updated', 'signals', updated);
      return ok(updated);
    },
  ],
  // --- Execution (P5): a connected demo broker; orders fill at the mock price ------------------
  [
    'GET',
    /^\/execution\/status$/,
    async () =>
      ok({
        mode: (await account.currentSettings(fixture)).execution_mode,
        broker: MOCK_BROKER(),
      }),
  ],
  [
    'GET',
    /^\/executions$/,
    ({ query }) => {
      let items = [...state.executions.values()].reverse();
      if (query?.signal_id) items = items.filter((e) => e.signal_id === query.signal_id);
      return ok({ items, total: items.length });
    },
  ],
  [
    'POST',
    /^\/signals\/([\w-]+)\/execute$/,
    async (_req, [, id]) => {
      if (state.executions.has(id))
        return ok({ queued: false, execution: state.executions.get(id) }, 202);
      const signal = (await signals()).find((s) => s.id === id);
      if (!signal) return error(404, 'NOT_FOUND', '');
      const settings = await account.currentSettings(fixture);
      if (settings.execution_mode === 'signals_only') return error(409, 'EXECUTION_DISABLED', '');
      if (signal.status !== 'active') return error(409, 'SIGNAL_NOT_ACTIVE', '');
      const price =
        Math.round((priceNow() + (signal.direction === 'BUY' ? 0.15 : -0.15)) * 100) / 100;
      const execution = {
        id: `ex-${id}`,
        signal_id: id,
        status: 'open',
        stage: 0,
        actor: `user:${account.DEMO.email}`,
        broker: 'mt5',
        account: MOCK_BROKER().account,
        side: signal.direction,
        lots: signal.lots ?? 0.01,
        remaining_lots: signal.lots ?? 0.01,
        risk_amount: signal.risk_amount,
        requested_price: price,
        fill_price: price,
        stop_loss: signal.stop_loss,
        take_profit: signal.take_profits.at(-1),
        tp1: signal.take_profits.length > 1 ? signal.take_profits[0] : null,
        ticket: String(5000 + state.executions.size),
        opened_at: new Date().toISOString(),
        closed_at: null,
        close_reason: null,
        pnl: null,
        error_code: null,
        error_message: null,
      };
      state.executions.set(id, execution);
      state.signalStatus.set(id, 'open');
      setTimeout(() => {
        broadcast('execution.result', 'trades', { signal_id: id, ok: true, execution });
        broadcast('signal.updated', 'signals', { ...signal, status: 'open' });
      }, 300);
      return ok({ queued: true, execution: null }, 202);
    },
  ],
  ['GET', /^\/kill-switch$/, () => ok(state.killSwitch)],
  [
    'POST',
    /^\/kill-switch$/,
    ({ body }) => {
      if (typeof body?.active !== 'boolean')
        return error(422, 'VALIDATION_ERROR', '`active` must be boolean');
      state.killSwitch = {
        active: body.active,
        changed_at: new Date().toISOString(),
        changed_by: 'user:mock',
      };
      broadcast('killswitch.changed', 'system', {
        ...state.killSwitch,
        close_positions: Boolean(body.close_positions),
      });
      return ok(state.killSwitch);
    },
  ],
];

async function signals() {
  return (await resolvedFixture('signals')).map((s) =>
    state.signalStatus.has(s.id) ? { ...s, status: state.signalStatus.get(s.id) } : s,
  );
}

function auditTrail(signal) {
  const trail = [
    {
      time: signal.created_at,
      action: signal.status === 'rejected' ? 'signal.rejected' : 'signal.created',
      actor: 'system:engine',
      reason: signal.reject_reason,
      payload: null,
    },
  ];
  if (['expired', 'cancelled'].includes(signal.status)) {
    trail.push({
      time: signal.valid_until,
      action: `signal.${signal.status}`,
      actor: signal.status === 'cancelled' ? `user:${account.DEMO.email}` : 'system:expiry',
      reason: null,
      payload: null,
    });
  }
  if (signal.outcome_at) {
    trail.push({
      time: signal.outcome_at,
      action: 'signal.outcome',
      actor: 'system:outcomes',
      reason: signal.outcome,
      payload: { result_r: signal.result_r },
    });
  }
  return trail;
}

const priceNow = () => priceAt(Date.now() / 1000);

routes.push(
  ...account.authRoutes(fixture),
  ...account.tradeRoutes({ resolvedFixture, priceNow, broadcast }),
  ...account.settingsRoutes(fixture),
  ...account.adminRoutes(),
  ['GET', /^\/performance$/, ({ query }) => account.performance(query?.from)],
);

// End-to-end tests push events through the fake socket (mock mode only, localhost only).
globalThis.__mockBroadcast = (type, channel, data) => broadcast(type, channel, data);

export async function handleRequest(method, path, { body, query } = {}) {
  await sleep(120 + Math.random() * 120);
  for (const [m, pattern, handler] of routes) {
    const match = m === method && path.match(pattern);
    if (match) return handler({ body, query }, match);
  }
  return error(404, 'NOT_FOUND', `Mock has no route for ${method} ${path}`);
}

// ---------------------------------------------------------------------------
// Fake WebSocket with the same surface the Socket class uses
// ---------------------------------------------------------------------------

const sockets = new Set();

/** Push an event to every connected mock socket subscribed to `channel`. */
export function broadcast(type, channel, data) {
  for (const s of sockets) s._deliver(type, channel, data);
}

export class MockWebSocket {
  readyState = 0;
  onopen = null;
  onmessage = null;
  onclose = null;
  onerror = null;
  #channels = new Set();
  #timers = [];

  constructor(url) {
    this.url = url;
    sockets.add(this);
    this.#timers.push(
      setTimeout(() => {
        this.readyState = 1;
        this.onopen?.({});
      }, 150),
      setInterval(() => this.#tick(), 1000),
      setInterval(() => this.#demoSignal(), 90000),
    );
  }

  send(raw) {
    const msg = JSON.parse(raw);
    if (msg.op === 'ping') this.#raw({ type: 'pong' });
    if (msg.op === 'subscribe') msg.channels.forEach((c) => this.#channels.add(c));
    if (msg.op === 'unsubscribe') msg.channels.forEach((c) => this.#channels.delete(c));
  }

  close() {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this.#timers.forEach((t) => {
      clearTimeout(t);
      clearInterval(t);
    });
    sockets.delete(this);
    setTimeout(() => this.onclose?.({ code: 1000 }), 0);
  }

  _deliver(type, channel, data) {
    if (this.readyState === 1 && this.#channels.has(channel)) {
      this.#raw({ type, channel, ts: new Date().toISOString(), data });
    }
  }

  #raw(payload) {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }

  #tick() {
    const time = Math.floor(Date.now() / 1000);
    const mid = priceAt(time);
    const spread = 0.3;
    this._deliver('price.tick', 'prices', {
      symbol: SYMBOL,
      time,
      price: round2(mid),
      bid: round2(mid - spread / 2),
      ask: round2(mid + spread / 2),
    });
  }

  async #demoSignal() {
    const [template] = await resolvedFixture('signals');
    this._deliver('signal.created', 'signals', {
      ...template,
      id: `demo-${Date.now()}`,
      status: 'active',
      created_at: new Date().toISOString(),
    });
  }
}
