// Mock routes for the market modules: GET /levels, /indicators, /events, /audit and the daily
// report archive. Same shapes as backend/app/api/v1/market.py, reports.py and signals.py
// (/audit). Everything is computed from the mock price model, so levels, indicators and the
// live tick always agree with the charts.
import { TIMEFRAMES } from './config.js';

const ok = (data, status = 200) => ({ status, data });
const error = (status, code, message) => ({
  status,
  data: { error: { code, message, details: {} } },
});
const round = (v, d = 2) => (v === null ? null : Math.round(v * 10 ** d) / 10 ** d);
const iso = (sec) => new Date(sec * 1000).toISOString();

/** Hash an integer to [0, 1) (same mixer as mock.js). */
function hash01(n) {
  let t = (n + 0x6d2b79f5) | 0;
  t = Math.imul(t ^ (t >>> 15), t | 1);
  t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
}

// ---------------------------------------------------------------------------
// Indicators (app.analysis.indicators: TA-Lib seeding, Wilder smoothing)
// ---------------------------------------------------------------------------

/** Recursive smoothing seeded with the SMA of the first `period` valid values. */
function seededEwm(values, period, alpha) {
  const out = values.map(() => null);
  const start = values.findIndex((v) => v !== null);
  if (start < 0 || start + period - 1 >= values.length) return out;
  const seed = start + period - 1;
  let prev = values.slice(start, seed + 1).reduce((a, b) => a + b, 0) / period;
  out[seed] = prev;
  for (let i = seed + 1; i < values.length; i++) {
    if (values[i] !== null) prev = alpha * values[i] + (1 - alpha) * prev;
    out[i] = prev;
  }
  return out;
}

const ema = (v, p) => seededEwm(v, p, 2 / (p + 1));
const wilder = (v, p) => seededEwm(v, p, 1 / p);

function rolling(values, period, fn) {
  return values.map((_, i) => {
    if (i < period - 1) return null;
    const win = values.slice(i - period + 1, i + 1);
    return win.some((x) => x === null) ? null : fn(win);
  });
}

const mean = (w) => w.reduce((a, b) => a + b, 0) / w.length;

export function computeIndicators(candles) {
  const close = candles.map((c) => c.close);
  const delta = close.map((c, i) => (i ? c - close[i - 1] : null));
  const gain = wilder(
    delta.map((d) => (d === null ? null : Math.max(d, 0))),
    14,
  );
  const loss = wilder(
    delta.map((d) => (d === null ? null : Math.max(-d, 0))),
    14,
  );
  const rsi = gain.map((g, i) => {
    if (g === null) return null;
    return loss[i] === 0 ? 100 : 100 - 100 / (1 + g / loss[i]);
  });
  const tr = candles.map((c, i) =>
    i
      ? Math.max(c.high - c.low, Math.abs(c.high - close[i - 1]), Math.abs(c.low - close[i - 1]))
      : null,
  );
  const ema12 = ema(close, 12);
  const ema26 = ema(close, 26);
  const macd = ema12.map((f, i) => (f === null || ema26[i] === null ? null : f - ema26[i]));
  const macdSignal = ema(macd, 9);
  const bbMid = rolling(close, 20, mean);
  const bbStd = rolling(close, 20, (w) => {
    const m = mean(w);
    return Math.sqrt(mean(w.map((x) => (x - m) ** 2)));
  });
  const lowest = rolling(
    candles.map((c) => c.low),
    14,
    (w) => Math.min(...w),
  );
  const highest = rolling(
    candles.map((c) => c.high),
    14,
    (w) => Math.max(...w),
  );
  const fastK = close.map((c, i) => {
    const span = highest[i] - lowest[i];
    return lowest[i] === null || span === 0 ? null : (100 * (c - lowest[i])) / span;
  });
  const stochK = rolling(fastK, 3, mean);
  return {
    ema20: ema(close, 20),
    ema50: ema(close, 50),
    ema200: ema(close, 200),
    rsi14: rsi,
    atr14: wilder(tr, 14),
    macd,
    macd_signal: macdSignal,
    macd_hist: macd.map((m, i) =>
      m === null || macdSignal[i] === null ? null : m - macdSignal[i],
    ),
    bb_mid: bbMid,
    bb_upper: bbMid.map((m, i) => (m === null ? null : m + 2 * bbStd[i])),
    bb_lower: bbMid.map((m, i) => (m === null ? null : m - 2 * bbStd[i])),
    stoch_k: stochK,
    stoch_d: rolling(stochK, 3, mean),
  };
}

function indicators(generateCandles, query) {
  const tf = query?.tf ?? 'H1';
  if (!TIMEFRAMES[tf]) return error(422, 'VALIDATION_ERROR', `Unknown timeframe ${tf}`);
  const limit = Math.min(Math.max(Number(query?.limit ?? 500), 1), 5000);
  const candles = generateCandles(tf, { limit: limit + 300 });
  const series = computeIndicators(candles);
  const cols = Object.keys(series);
  const start = Math.max(0, candles.length - limit);
  const rows = candles
    .slice(start)
    .map((c, i) => [c.time, ...cols.map((k) => round(series[k][start + i], 4))]);
  return ok({ symbol: 'XAUUSD', timeframe: tf, columns: ['time', ...cols], rows });
}

// ---------------------------------------------------------------------------
// Levels (app.analysis.levels.find_levels + pivot_points)
// ---------------------------------------------------------------------------

function pivotPoints(high, low, close) {
  const p = (high + low + close) / 3;
  const r = (v) => round(v, 3);
  return {
    P: r(p),
    R1: r(2 * p - low),
    S1: r(2 * p - high),
    R2: r(p + (high - low)),
    S2: r(p - (high - low)),
    R3: r(high + 2 * (p - low)),
    S3: r(low - 2 * (high - p)),
  };
}

export function findLevels(candles, { left = 2, right = 2, toleranceAtr = 0.25, max = 10 } = {}) {
  const atr = computeIndicators(candles).atr14.at(-1);
  const points = [];
  for (let i = left; i < candles.length - right; i++) {
    const c = candles[i];
    const before = candles.slice(i - left, i);
    const after = candles.slice(i + 1, i + 1 + right);
    if (
      c.high > Math.max(...before.map((x) => x.high)) &&
      c.high >= Math.max(...after.map((x) => x.high))
    )
      points.push({ time: c.time, price: c.high });
    if (
      c.low < Math.min(...before.map((x) => x.low)) &&
      c.low <= Math.min(...after.map((x) => x.low))
    )
      points.push({ time: c.time, price: c.low });
  }
  if (!points.length || !(atr > 0)) return [];
  points.sort((a, b) => a.price - b.price);
  const tolerance = toleranceAtr * atr;
  const clusters = [];
  for (const p of points) {
    const last = clusters.at(-1);
    if (last && Math.abs(p.price - mean(last.map((x) => x.price))) <= tolerance) last.push(p);
    else clusters.push([p]);
  }
  const close = candles.at(-1).close;
  return clusters
    .map((cl) => {
      const price = mean(cl.map((x) => x.price));
      const times = cl.map((x) => x.time);
      return {
        price: round(price, 3),
        touches: cl.length,
        kind: price < close ? 'support' : 'resistance',
        first_touch: iso(Math.min(...times)),
        last_touch: iso(Math.max(...times)),
      };
    })
    .sort((a, b) => b.touches - a.touches || b.last_touch.localeCompare(a.last_touch))
    .slice(0, max);
}

function levels(generateCandles, query) {
  const tf = query?.tf ?? 'H4';
  if (!TIMEFRAMES[tf]) return error(422, 'VALIDATION_ERROR', `Unknown timeframe ${tf}`);
  const pivots = {};
  for (const [name, ptf] of [
    ['daily', 'D1'],
    ['weekly', 'W1'],
  ]) {
    const [prev] = generateCandles(ptf, { limit: 2 });
    pivots[name] = pivotPoints(prev.high, prev.low, prev.close);
  }
  return ok({ timeframe: tf, levels: findLevels(generateCandles(tf, { limit: 500 })), pivots });
}

// ---------------------------------------------------------------------------
// Economic calendar (GET /events)
// ---------------------------------------------------------------------------

// [country, title, impact, UTC "HH:MM", value format or null]
// format: [base, step, unit, decimals] → "0.3%", "215K", "-1.2B".
const EVENT_POOL = [
  ['USD', 'Non-Farm Employment Change', 'high', '13:30', [180, 12, 'K', 0]],
  ['USD', 'CPI m/m', 'high', '13:30', [0.3, 0.1, '%', 1]],
  ['USD', 'Core CPI m/m', 'high', '13:30', [0.3, 0.1, '%', 1]],
  ['USD', 'Retail Sales m/m', 'high', '13:30', [0.4, 0.2, '%', 1]],
  ['USD', 'Core PCE Price Index m/m', 'high', '13:30', [0.2, 0.1, '%', 1]],
  ['USD', 'ISM Manufacturing PMI', 'high', '15:00', [48.6, 0.4, '', 1]],
  ['USD', 'Federal Funds Rate', 'high', '19:00', [4.5, 0.25, '%', 2]],
  ['USD', 'FOMC Press Conference', 'high', '19:30', null],
  ['USD', 'Unemployment Claims', 'medium', '13:30', [224, 4, 'K', 0]],
  ['USD', 'PPI m/m', 'medium', '13:30', [0.2, 0.1, '%', 1]],
  ['USD', 'JOLTS Job Openings', 'medium', '15:00', [7.6, 0.15, 'M', 2]],
  ['USD', 'CB Consumer Confidence', 'medium', '15:00', [101.2, 1.4, '', 1]],
  ['USD', 'Crude Oil Inventories', 'low', '15:30', [-1.2, 1.1, 'M', 1]],
  ['USD', '10-y Bond Auction', 'low', '18:00', [4.31, 0.03, '%', 2]],
  ['EUR', 'Main Refinancing Rate', 'high', '13:15', [3.15, 0.25, '%', 2]],
  ['EUR', 'ECB Press Conference', 'high', '13:45', null],
  ['EUR', 'German ZEW Economic Sentiment', 'medium', '10:00', [12.4, 2.5, '', 1]],
  ['EUR', 'CPI Flash Estimate y/y', 'medium', '10:00', [2.2, 0.1, '%', 1]],
  ['EUR', 'German Factory Orders m/m', 'low', '07:00', [0.6, 0.4, '%', 1]],
  ['GBP', 'Official Bank Rate', 'high', '12:00', [4.75, 0.25, '%', 2]],
  ['GBP', 'GDP m/m', 'medium', '07:00', [0.1, 0.1, '%', 1]],
  ['GBP', 'Claimant Count Change', 'medium', '07:00', [24.5, 3.5, 'K', 1]],
  ['GBP', 'BRC Shop Price Index y/y', 'low', '00:01', [0.6, 0.2, '%', 1]],
  ['JPY', 'BOJ Policy Rate', 'high', '03:00', [0.25, 0.25, '%', 2]],
  ['JPY', 'Household Spending y/y', 'low', '23:30', [-1.1, 0.6, '%', 1]],
  ['CNY', 'Trade Balance', 'medium', '03:00', [96.4, 4.2, 'B', 1]],
  ['CNY', 'CPI y/y', 'medium', '01:30', [0.3, 0.2, '%', 1]],
  ['AUD', 'Employment Change', 'medium', '00:30', [25.1, 6.4, 'K', 1]],
  ['CAD', 'Employment Change', 'medium', '13:30', [21.4, 8.1, 'K', 1]],
  ['CHF', 'SNB Policy Rate', 'high', '08:30', [1, 0.25, '%', 2]],
];

const HOLIDAYS = [
  ['JPY', 'Bank Holiday'],
  ['GBP', 'Bank Holiday'],
  ['USD', 'Bank Holiday'],
];

function formatValue([, step, unit, decimals], value) {
  const v = Math.round(value / step) * step;
  return `${v.toFixed(decimals)}${unit}`;
}

function eventsForDay(dayIndex, nowSec) {
  const dayStart = dayIndex * 86400;
  const weekday = new Date(dayStart * 1000).getUTCDay();
  if (weekday === 0 || weekday === 6) return [];
  const out = [];
  const used = new Set();
  const count = 4 + Math.floor(hash01(dayIndex * 31) * 6);
  for (let k = 0; out.length < count && k < 40; k++) {
    const idx = Math.floor(hash01(dayIndex * 97 + k * 13) * EVENT_POOL.length);
    if (used.has(idx)) continue;
    used.add(idx);
    const [country, title, impact, hhmm, fmt] = EVENT_POOL[idx];
    const [hh, mm] = hhmm.split(':').map(Number);
    const time = dayStart + hh * 3600 + mm * 60;
    const seed = dayIndex * 1000 + idx;
    let forecast = null;
    let previous = null;
    let actual = null;
    if (fmt) {
      const [base, step] = fmt;
      const f = base + step * Math.round((hash01(seed) - 0.5) * 4);
      forecast = formatValue(fmt, f);
      previous = formatValue(fmt, base + step * Math.round((hash01(seed + 1) - 0.5) * 4));
      // Released events carry the actual: above, below or in line with the forecast.
      if (time <= nowSec)
        actual = formatValue(fmt, f + step * Math.round((hash01(seed + 2) - 0.5) * 4));
    }
    out.push({ id: seed, time, country, title, impact, actual, forecast, previous });
  }
  // One weekday in five has a bank holiday somewhere.
  if (hash01(dayIndex * 7) < 0.2) {
    const [country, title] = HOLIDAYS[Math.floor(hash01(dayIndex * 11) * HOLIDAYS.length)];
    out.push({
      id: dayIndex * 1000 + 999,
      time: dayStart,
      country,
      title,
      impact: 'holiday',
      actual: null,
      forecast: null,
      previous: null,
    });
  }
  return out;
}

export function mockEvents({ from, to, impact, country } = {}, now = Date.now()) {
  const nowSec = Math.floor(now / 1000);
  const start = from ? Math.floor(new Date(from).getTime() / 1000) : nowSec - 86400;
  const end = to ? Math.floor(new Date(to).getTime() / 1000) : nowSec + 7 * 86400;
  let items = [];
  for (let d = Math.floor(start / 86400); d <= Math.floor(end / 86400); d++) {
    items.push(...eventsForDay(d, nowSec));
  }
  // A high-impact speech a couple of hours ahead, so the countdown always has a target.
  const speech = Math.ceil((nowSec + 2 * 3600) / 900) * 900;
  items.push({
    id: 1,
    time: speech,
    country: 'USD',
    title: 'Fed Chair Powell Speaks',
    impact: 'high',
    actual: null,
    forecast: null,
    previous: null,
  });
  items = items.filter((e) => e.time >= start && e.time <= end);
  if (impact) items = items.filter((e) => e.impact === impact);
  if (country) items = items.filter((e) => e.country === String(country).toUpperCase());
  return items
    .sort((a, b) => a.time - b.time || a.id - b.id)
    .slice(0, 500)
    .map((e) => ({ ...e, time: iso(e.time) }));
}

// ---------------------------------------------------------------------------
// Audit log (GET /audit, admin only)
// ---------------------------------------------------------------------------

const DEMO_USER = 'user:demo@example.com';
const DEMO_ID = '5b1f0c9e-7c1a-4b53-9d2e-2f6c9d7b1a01';
const sid = (n) => `sig-${1000 + n}`;

/** [minutes ago, actor, action, entity, entity_id, reason, payload] — newest first. */
function auditTemplate(priceNow, at) {
  const p = Math.round(priceNow * 100) / 100;
  const ks = (active, min) => ({
    active,
    changed_at: at(min),
    changed_by: DEMO_USER,
    close_positions: false,
  });
  const votes = (strategy, direction, confidence) => [{ strategy, direction, confidence }];
  return [
    [
      6,
      'system:signal_engine',
      'signal.created',
      'signal',
      sid(1),
      null,
      { confidence: 0.72, votes: votes('london_breakout', 'BUY', 0.72) },
    ],
    [7, DEMO_USER, 'auth.login', 'user', DEMO_ID, null, { ip: '10.0.0.24', method: 'totp' }],
    [
      42,
      'system:signal_engine',
      'signal.rejected',
      'signal',
      sid(2),
      'FILTER_NEWS',
      { confidence: 0.64, votes: votes('trend_pullback', 'SELL', 0.64) },
    ],
    [
      95,
      'system:execution',
      'execution.opened',
      'signal',
      sid(3),
      null,
      { ticket: '5003', price: p - 4.1 },
    ],
    [
      96,
      DEMO_USER,
      'execution.requested',
      'signal',
      sid(3),
      null,
      { lots: 0.02, risk_amount: 20, side: 'BUY' },
    ],
    [97, DEMO_USER, 'execution.queued', 'signal', sid(3), null, null],
    [
      180,
      'system:monitor',
      'execution.kill_close',
      'system',
      'kill_switch',
      null,
      { closed: 2, failed: 0 },
    ],
    [181, DEMO_USER, 'killswitch.activated', 'system', 'kill_switch', null, ks(true, 181)],
    [240, DEMO_USER, 'killswitch.deactivated', 'system', 'kill_switch', null, ks(false, 240)],
    [
      300,
      'anonymous',
      'auth.login_failed',
      'user',
      null,
      null,
      { email: 'someone@example.com', ip: '203.0.113.7' },
    ],
    [
      302,
      'anonymous',
      'auth.login_failed',
      'user',
      DEMO_ID,
      null,
      { email: 'demo@example.com', ip: '203.0.113.7' },
    ],
    [420, 'system:expiry', 'signal.expired', 'signal', sid(4), null, null],
    [610, 'system:outcomes', 'signal.outcome', 'signal', sid(5), 'tp2', { result_r: 1.84 }],
    [
      720,
      DEMO_USER,
      'settings.updated',
      'engine_settings',
      '1',
      null,
      {
        before: { risk_percent: 1, news_filter_minutes: 15 },
        after: { risk_percent: 0.5, news_filter_minutes: 30 },
      },
    ],
    [
      725,
      DEMO_USER,
      'strategy.updated',
      'strategy',
      'london_breakout',
      null,
      { before: { enabled: false }, after: { enabled: true } },
    ],
    [900, 'system:execution', 'execution.refused', 'signal', sid(6), 'RISK_DAILY_LIMIT', null],
    [1440, DEMO_USER, 'killswitch.activated', 'system', 'kill_switch', null, ks(true, 1440)],
    [1500, DEMO_USER, 'killswitch.deactivated', 'system', 'kill_switch', null, ks(false, 1500)],
    [
      1620,
      'system:prop',
      'execution.prop_limit',
      'system',
      'prop',
      'PROP_DAILY_LIMIT',
      { equity: 9712.4, floor: 9700 },
    ],
    [
      2000,
      DEMO_USER,
      'user.updated',
      'user',
      '8c2d4e1a-0b7f-4f8e-9a3c-61d2e5f4a9b0',
      null,
      { before: { role: 'user', is_active: true }, after: { role: 'user', is_active: false } },
    ],
    [
      2100,
      'telegram:demo@example.com',
      'telegram.linked',
      'telegram_link',
      '730015524',
      null,
      { telegram_user_id: 730015524, username: 'gold_desk' },
    ],
    [2880, DEMO_USER, 'auth.2fa_enabled', 'user', DEMO_ID, null, null],
    [
      2885,
      DEMO_USER,
      'settings.updated',
      'settings',
      DEMO_ID,
      null,
      { changes: { timezone: ['UTC', 'Asia/Kuwait'], language: ['en', 'ar'] } },
    ],
    [
      3000,
      'system:signal_engine',
      'signal.rejected',
      'signal',
      sid(7),
      'FILTER_SESSION',
      { confidence: 0.58, votes: votes('sr_bounce', 'BUY', 0.58) },
    ],
    [3300, 'system:execution', 'execution.failed', 'signal', sid(8), 'REQUOTE', null],
    [4320, DEMO_USER, 'trade.closed_manually', 'signal', sid(9), 'manual', { price: p - 11.2 }],
    [
      5760,
      'anonymous',
      'auth.registered',
      'user',
      '8c2d4e1a-0b7f-4f8e-9a3c-61d2e5f4a9b0',
      null,
      { role: 'user', ip: '10.0.0.31' },
    ],
  ];
}

export function mockAudit(query = {}, now = Date.now(), priceNow = 2650) {
  const at = (min) => new Date(now - min * 60000).toISOString();
  const all = auditTemplate(priceNow, at).map(
    ([min, actor, action, entity, entityId, reason, payload], i, arr) => ({
      id: 9000 + arr.length - i,
      time: at(min),
      actor,
      action,
      entity,
      entity_id: entityId,
      reason,
      payload,
    }),
  );
  let rows = all;
  if (query.entity) rows = rows.filter((r) => r.entity === query.entity);
  if (query.entity_id) rows = rows.filter((r) => r.entity_id === query.entity_id);
  if (query.action) rows = rows.filter((r) => r.action === query.action);
  const limit = Math.min(Math.max(Number(query.limit ?? 100), 1), 500);
  return rows.slice(0, limit);
}

// ---------------------------------------------------------------------------
// Daily reports (GET /reports/daily?limit=N): one per weekday, newest first
// ---------------------------------------------------------------------------

const TREND_AR = { up: 'صاعد', down: 'هابط', sideways: 'عرضي' };

/** The report of `daysAgo` days back, with the facts it was written from (app.ai.report). */
export function mockDailyReport(priceAt, daysAgo = 0, source = 'template', now = Date.now()) {
  const created = new Date(now - daysAgo * 86400000);
  if (daysAgo > 0) created.setUTCHours(5, 0, 0, 0);
  const sec = created.getTime() / 1000;
  const price = round(priceAt(sec));
  const seed = Math.floor(sec / 86400);
  const trend = (k) => ['up', 'down', 'sideways'][Math.floor(hash01(seed * 5 + k) * 3)];
  const level = (offset, k) => ({
    price: round(price + offset),
    touches: 2 + Math.floor(hash01(seed + k) * 4),
  });
  const frames = {
    H1: { trend: trend(1), support: level(-6.4, 1), resistance: level(5.2, 2) },
    H4: { trend: trend(2), support: level(-14.8, 3), resistance: level(12.1, 4) },
    D1: { trend: trend(3), support: level(-31.5, 5), resistance: null },
  };
  const events = eventsForDay(seed, sec + 86400)
    .filter((e) => e.impact === 'high')
    .map((e) => ({
      time: new Date(e.time * 1000).toISOString().slice(11, 16),
      country: e.country,
      title: e.title,
      forecast: e.forecast,
      previous: e.previous,
    }));
  const total = Math.floor(hash01(seed * 3) * 6);
  const rejected = Math.min(total, Math.floor(hash01(seed * 4) * 4));
  const macro = {
    score: round(hash01(seed * 6) - 0.5, 3),
    dollar: round(0.6 - hash01(seed * 8) * 1.2, 3),
    real_yield: round(0.4 - hash01(seed * 9) * 0.8, 3),
    news: null,
  };
  const sentimentScore = round(hash01(seed * 10) * 0.8 - 0.4, 3);
  const sentiment =
    daysAgo % 4 === 3
      ? null
      : {
          score: sentimentScore,
          count: 6 + Math.floor(hash01(seed * 12) * 20),
          label: sentimentScore > 0.15 ? 'bullish' : sentimentScore < -0.15 ? 'bearish' : 'neutral',
        };
  const data = {
    generated_at: created.toISOString(),
    timezone: 'Asia/Kuwait',
    price,
    frames,
    events,
    sentiment,
    macro,
    signals: {
      total,
      approved: total - rejected,
      rejected,
      reject_reasons: rejected ? ['FILTER_NEWS', 'RISK_MIN_RR'].slice(0, rejected) : [],
      results_r:
        total - rejected > 0
          ? [
              {
                strategy: 'london_breakout',
                direction: 'BUY',
                result_r: round(hash01(seed) * 3 - 1),
              },
            ]
          : [],
    },
  };
  const lvl = (v) => (v ? `${v.price.toFixed(2)} (${v.touches} لمسات)` : '—');
  const lines = [`تقرير الذهب الصباحي — السعر ${price.toFixed(2)}`];
  for (const [tf, fr] of Object.entries(frames)) {
    lines.push(
      `${tf}: ترند ${TREND_AR[fr.trend]} · دعم ${lvl(fr.support)} · مقاومة ${lvl(fr.resistance)}`,
    );
  }
  lines.push(
    events.length
      ? `أحداث اليوم المهمة: ${events.map((e) => `${e.time} ${e.country} ${e.title}`).join('، ')}`
      : 'لا توجد أحداث اقتصادية عالية التأثير اليوم.',
  );
  const sign = (v) => `${v >= 0 ? '+' : ''}${(v ?? 0).toFixed(2)}`;
  lines.push(
    `الاقتصاد الكلي: ${sign(macro.score)} (الدولار ${sign(macro.dollar)}، العائد الحقيقي ${sign(macro.real_yield)}) — موجب يعني داعماً للذهب.`,
  );
  lines.push(
    sentiment
      ? `مشاعر الأخبار (24 ساعة): ${sign(sentiment.score)} من ${sentiment.count} خبراً.`
      : 'مشاعر الأخبار: غير متاحة.',
  );
  lines.push(`إشارات آخر 24 ساعة: ${total} (معتمدة ${total - rejected}، مرفوضة ${rejected}).`);
  lines.push('للمساعدة في القرار فقط — ليست نصيحة مالية.');
  return {
    day: created.toISOString().slice(0, 10),
    created_at: created.toISOString(),
    text: lines.join('\n'),
    source: daysAgo % 3 === 1 ? 'ai' : source,
    data,
  };
}

/** Weekday reports, newest first (no report on Saturdays and Sundays). */
export function mockReportArchive(priceAt, limit = 7, now = Date.now()) {
  const items = [];
  for (let d = 0; items.length < limit && d < 120; d++) {
    const day = new Date(now - d * 86400000).getUTCDay();
    if (day === 0 || day === 6) continue;
    items.push(mockDailyReport(priceAt, d, 'template', now));
  }
  return items;
}

// ---------------------------------------------------------------------------
// Routes
// ---------------------------------------------------------------------------

export function marketRoutes({ generateCandles, priceNow }) {
  return [
    ['GET', /^\/levels$/, ({ query }) => levels(generateCandles, query)],
    ['GET', /^\/indicators$/, ({ query }) => indicators(generateCandles, query)],
    ['GET', /^\/events$/, ({ query }) => ok({ items: mockEvents(query ?? {}) })],
    ['GET', /^\/audit$/, ({ query }) => ok(mockAudit(query ?? {}, Date.now(), priceNow()))],
  ];
}
