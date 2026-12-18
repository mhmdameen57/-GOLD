// Mock routes for P4-B (auth, account, trades, performance, settings, strategies, admin).
// Same response shapes as the API (checked against frontend/mocks by a backend test).
import { passwordProblems } from './password.js';
import { levelsProblem } from './profit-lock.js';
import { load, save } from './storage.js';

const SESSION_KEY = 'mock_session';
export const DEMO = { email: 'demo@example.com', password: 'Demo-2026-gold', code: '123456' };

const ok = (data, status = 200) => ({ status, data });
const error = (status, code, message, details = {}) => ({
  status,
  data: { error: { code, message, details } },
});

// ---------------------------------------------------------------------------
// Auth
// ---------------------------------------------------------------------------

const auth = { failures: 0, twoFactor: null };

export const isLoggedIn = () => load(SESSION_KEY) !== 'out';
const setLoggedIn = (value) => save(SESSION_KEY, value ? null : 'out');

export function authRoutes(fixture) {
  const me = async () => {
    const user = await fixture('me');
    if (auth.twoFactor !== null) user.two_factor_enabled = auth.twoFactor;
    // localStorage mock_role=user: a non-admin session (tests of the admin-only parts).
    if (load('mock_role')) user.role = load('mock_role');
    return user;
  };
  const checkCode = (code) => code === DEMO.code || /^[0-9a-f]{4}-[0-9a-f]{4}$/.test(code ?? '');
  return [
    ['GET', /^\/me$/, async () => (isLoggedIn() ? ok(await me()) : error(401, 'UNAUTHORIZED', ''))],
    [
      'POST',
      /^\/auth\/login$/,
      async ({ body }) => {
        if (auth.failures >= 5) return error(429, 'RATE_LIMITED', '', { retry_after: 840 });
        if (body?.email?.toLowerCase() !== DEMO.email || body?.password !== DEMO.password) {
          auth.failures += 1;
          return error(401, 'INVALID_CREDENTIALS', 'Wrong e-mail or password');
        }
        const user = await me();
        if (user.two_factor_enabled) return ok({ two_factor_required: true, challenge: 'mock' });
        auth.failures = 0;
        setLoggedIn(true);
        return ok({ user });
      },
    ],
    [
      'POST',
      /^\/auth\/login\/2fa$/,
      async ({ body }) => {
        if (body?.challenge !== 'mock') return error(401, 'CHALLENGE_EXPIRED', '');
        if (!checkCode(body?.code)) return error(401, 'INVALID_CODE', '');
        auth.failures = 0;
        setLoggedIn(true);
        return ok({ user: await me() });
      },
    ],
    [
      'POST',
      /^\/auth\/register$/,
      async ({ body }) => {
        const email = String(body?.email ?? '')
          .trim()
          .toLowerCase();
        if (!body?.disclaimer_accepted) return error(422, 'DISCLAIMER_REQUIRED', '');
        const problems = passwordProblems(body?.password ?? '', email);
        if (problems.length) return error(422, 'WEAK_PASSWORD', '', { problems });
        if (email === DEMO.email) return error(409, 'EMAIL_TAKEN', '');
        setLoggedIn(true);
        return ok({ user: { ...(await me()), email, two_factor_enabled: false } }, 201);
      },
    ],
    [
      'POST',
      /^\/auth\/logout$/,
      () => {
        setLoggedIn(false);
        return { status: 204, data: null };
      },
    ],
    [
      'POST',
      /^\/auth\/refresh$/,
      () => (isLoggedIn() ? ok({}) : error(401, 'SESSION_EXPIRED', '')),
    ],
    [
      'POST',
      /^\/auth\/2fa\/setup$/,
      () =>
        ok({
          secret: 'JBSWY3DPEHPK3PXP',
          otpauth_url:
            'otpauth://totp/Gold%20Platform:demo%40example.com?secret=JBSWY3DPEHPK3PXP&issuer=Gold%20Platform',
        }),
    ],
    [
      'POST',
      /^\/auth\/2fa\/enable$/,
      ({ body }) => {
        if (body?.code !== DEMO.code) return error(422, 'INVALID_CODE', '');
        auth.twoFactor = true;
        return ok({
          backup_codes: Array.from({ length: 10 }, (_, i) => `a1b${i}-c2d${i}`),
        });
      },
    ],
    [
      'POST',
      /^\/auth\/2fa\/disable$/,
      async ({ body }) => {
        if (body?.password !== DEMO.password || !checkCode(body?.code))
          return error(422, 'INVALID_CODE', '');
        auth.twoFactor = false;
        return ok(await me());
      },
    ],
  ];
}

// ---------------------------------------------------------------------------
// Trades & account
// ---------------------------------------------------------------------------

const closedManually = new Map(); // id → closed trade

function liveR(trade, price) {
  if (!trade.entered || !trade.risk_per_unit) return null;
  const buy = trade.direction === 'BUY';
  const exit = buy ? price - 0.15 : price + 0.15; // bid / ask around the mid
  return (
    trade.realized_r +
    trade.remaining * (buy ? 1 : -1) * ((exit - trade.open_price) / trade.risk_per_unit)
  );
}

function withLive(trade, price) {
  const r = liveR(trade, price);
  return r === null
    ? trade
    : { ...trade, result_r: round(r, 4), pnl: round(r * trade.risk_amount, 2) };
}

const round = (v, d) => Math.round(v * 10 ** d) / 10 ** d;

export async function allTrades(resolvedFixture, price) {
  return (await resolvedFixture('trades')).map(
    (t) => closedManually.get(t.id) ?? (t.state === 'open' ? withLive(t, price) : t),
  );
}

export const isMockAdmin = () => (load('mock_role') ?? 'admin') === 'admin';

// Same shape as app.risk.prop.report().
const MOCK_PROP = {
  initial_balance: 10000,
  equity: 10051,
  daily_loss: 180,
  daily_limit: 500,
  daily_cap: 400,
  total_loss: 0,
  total_limit: 1000,
  total_cap: 800,
  profit: 51,
  profit_target: 800,
  trading_days: 3,
  min_trading_days: 5,
  day_profit: -180,
  day_profit_cap: null,
};

/**
 * Broker executions from earlier sessions (GET /executions, newest first): an open position, a
 * closed winner and loser, and two orders the broker refused. None belongs to an active signal,
 * so "execute" stays available on those (P5 tests).
 */
export function executionLog(price) {
  const at = (minutes) => new Date(Date.now() - minutes * 60000).toISOString();
  const p = (offset) => round(price + offset, 2);
  const row = (fields) => ({
    stage: 0,
    actor: 'auto',
    broker: 'mt5',
    account: '5039874@MetaQuotes-Demo',
    symbol: 'XAUUSD',
    remaining_lots: fields.lots,
    risk_amount: null,
    risk_budget: null,
    tp1: null,
    opened_at: null,
    closed_at: null,
    close_reason: null,
    pnl: null,
    error_code: null,
    error_message: null,
    resting: false,
    order_kind: 'MARKET',
    expires_at: null,
    ...fields,
  });
  return [
    row({
      id: 'ex-sig-0998',
      signal_id: 'sig-0998',
      status: 'open',
      actor: `user:${DEMO.email}`,
      side: 'BUY',
      lots: 0.08,
      risk_amount: 96,
      requested_price: p(-18.1),
      fill_price: p(-18),
      stop_loss: p(-30),
      take_profit: p(42),
      tp1: p(24),
      ticket: '4821',
      opened_at: at(290),
    }),
    row({
      id: 'ex-sig-0994',
      signal_id: 'sig-0994',
      status: 'failed',
      actor: 'telegram:412093311',
      side: 'SELL',
      lots: 0.05,
      requested_price: p(6.4),
      fill_price: null,
      stop_loss: p(15),
      take_profit: p(-12),
      ticket: null,
      error_code: 'PRICE_CHANGED',
      error_message: 'TRADE_RETCODE_PRICE_CHANGED (10020): prices changed',
    }),
    row({
      id: 'ex-sig-0985',
      signal_id: 'sig-0985',
      status: 'closed',
      stage: 1,
      side: 'BUY',
      lots: 0.1,
      remaining_lots: 0,
      risk_amount: 100,
      requested_price: p(-40.2),
      fill_price: p(-40),
      stop_loss: p(-40),
      take_profit: p(-10),
      tp1: p(-25),
      ticket: '4790',
      opened_at: at(47 * 60),
      closed_at: at(40 * 60),
      close_reason: 'tp2',
      pnl: 150,
    }),
    row({
      id: 'ex-sig-0982',
      signal_id: 'sig-0982',
      status: 'failed',
      side: 'BUY',
      lots: 0.12,
      requested_price: p(-31),
      fill_price: null,
      stop_loss: p(-42),
      take_profit: p(-8),
      ticket: null,
      error_code: 'NO_MONEY',
      error_message: 'TRADE_RETCODE_NO_MONEY (10019): not enough money',
    }),
    row({
      id: 'ex-sig-0980',
      signal_id: 'sig-0980',
      status: 'closed',
      side: 'SELL',
      lots: 0.09,
      remaining_lots: 0,
      risk_amount: 99,
      requested_price: p(12),
      fill_price: p(11.9),
      stop_loss: p(23),
      take_profit: p(-22),
      tp1: p(-5),
      ticket: '4772',
      opened_at: at(72 * 60),
      closed_at: at(70 * 60),
      close_reason: 'sl',
      pnl: -99,
    }),
  ];
}

export function tradeRoutes({ resolvedFixture, priceNow, broadcast }) {
  return [
    [
      'GET',
      /^\/trades$/,
      async ({ query }) => {
        if (!isMockAdmin()) return error(403, 'FORBIDDEN', 'Admin only');
        let items = await allTrades(resolvedFixture, priceNow());
        if (query?.state) items = items.filter((t) => t.state === query.state);
        return ok({ items, total: items.length });
      },
    ],
    [
      'GET',
      /^\/trades\/external$/,
      () => ok({ items: [], total: 0, mode: 'paper', account: null }),
    ],
    [
      'POST',
      /^\/trades\/([\w-]+)\/close$/,
      async (_req, [, id]) => {
        const trade = (await allTrades(resolvedFixture, priceNow())).find((t) => t.id === id);
        if (!trade) return error(404, 'NOT_FOUND', 'Trade not found');
        if (trade.state !== 'open') return error(409, 'INVALID_STATE', '');
        if (!trade.entered) return error(409, 'NOT_ENTERED', '');
        const closed = {
          ...trade,
          state: 'closed',
          remaining: 0,
          realized_r: trade.result_r,
          close_price: round(priceNow(), 2),
          close_reason: 'manual',
          closed_at: new Date().toISOString(),
        };
        closedManually.set(id, closed);
        broadcast('trade.closed', 'trades', closed);
        return ok(closed);
      },
    ],
    [
      'GET',
      /^\/account$/,
      async () => {
        if (!isMockAdmin()) return error(403, 'FORBIDDEN', 'Admin only');
        const trades = await allTrades(resolvedFixture, priceNow());
        const open = trades.filter((t) => t.state === 'open');
        const floating = open.reduce((sum, t) => sum + (t.pnl ?? 0), 0);
        const realized = trades
          .filter((t) => t.state === 'closed')
          .reduce((sum, t) => sum + t.pnl, 0);
        const today = [...closedManually.values()].reduce((sum, t) => sum + t.pnl, 0);
        const balance = 10000 + realized;
        const headroom = (realizedPart, pct) => {
          const limit = round(((balance - realizedPart) * pct) / 100, 2);
          const used = Math.max(0, -(realizedPart + floating));
          return {
            limit,
            used: round(used, 2),
            remaining: round(Math.max(0, limit - used), 2),
            percent: pct,
          };
        };
        // localStorage mock_prop=1: a funded demo account with the firm's limits (app.risk.prop).
        const funded = load('mock_prop') === '1';
        return ok({
          mode: funded ? 'demo' : 'paper',
          broker_account: funded ? '5039874@MetaQuotes-Demo' : null,
          prop: funded ? MOCK_PROP : null,
          balance: round(balance, 2),
          equity: round(balance + floating, 2),
          floating: round(floating, 2),
          realized_today: round(today, 2),
          realized_week: round(realized, 2),
          open_positions: open.length,
          max_open_trades: 2,
          risk_percent: 0.5,
          daily: headroom(today, 3),
          weekly: headroom(realized, 6),
          price_live: true,
        });
      },
    ],
  ];
}

// ---------------------------------------------------------------------------
// Performance: a deterministic paper history (same maths as app.signals.performance)
// ---------------------------------------------------------------------------

function hash01(n) {
  let t = (n + 0x6d2b79f5) | 0;
  t = Math.imul(t ^ (t >>> 15), t | 1);
  t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
}

const STRATEGIES = ['london_breakout', 'london_breakout', 'london_breakout', 'sr_bounce'];
const OUTCOME_R = [-1, -1, 0, 0.75, 1.5, 2.25];

function history(now = Date.now()) {
  const day = 86400000;
  const trades = [];
  for (let i = 0; i < 90; i++) {
    const at = now - (400 - i * 4.3) * day;
    const r = OUTCOME_R[Math.floor(hash01(i * 31) * OUTCOME_R.length)];
    trades.push({
      closed_at: new Date(at).toISOString(),
      r,
      pnl: round(r * 50, 2),
      strategy: STRATEGIES[i % STRATEGIES.length],
      direction: hash01(i * 7) > 0.5 ? 'BUY' : 'SELL',
    });
  }
  return trades;
}

function summary(trades, balance) {
  const pnl = trades.map((t) => t.pnl);
  const wins = pnl.filter((p) => p > 0);
  const losses = pnl.filter((p) => p <= 0);
  const gp = wins.reduce((a, b) => a + b, 0);
  const gl = -losses.reduce((a, b) => a + b, 0);
  let equity = balance;
  let peak = balance;
  let dd = 0;
  let streak = 0;
  let longest = 0;
  for (const p of pnl) {
    equity += p;
    peak = Math.max(peak, equity);
    dd = Math.max(dd, (peak - equity) / peak);
    streak = p <= 0 ? streak + 1 : 0;
    longest = Math.max(longest, streak);
  }
  const n = trades.length;
  const net = pnl.reduce((a, b) => a + b, 0);
  return {
    trades: n,
    net_profit: round(net, 2),
    return_pct: balance ? round((net / balance) * 100, 4) : 0,
    win_rate: n ? round(wins.length / n, 4) : null,
    profit_factor: gl ? round(gp / gl, 4) : null,
    avg_r: n ? round(trades.reduce((a, t) => a + t.r, 0) / n, 4) : null,
    max_drawdown_pct: round(dd * 100, 4),
    longest_losing_streak: longest,
    best: n ? Math.max(...pnl) : null,
    worst: n ? Math.min(...pnl) : null,
    gross_profit: round(gp, 2),
    gross_loss: round(gl, 2),
  };
}

export function performance(fromIso) {
  const balance = 10000;
  const from = fromIso ? new Date(fromIso).getTime() : 0;
  const trades = history().filter((t) => new Date(t.closed_at).getTime() >= from);
  const start = fromIso ?? trades[0]?.closed_at ?? new Date().toISOString();
  const equity = [{ time: Math.floor(new Date(start).getTime() / 1000), value: balance }];
  let value = balance;
  for (const t of trades) {
    value += t.pnl;
    const time = Math.max(
      Math.floor(new Date(t.closed_at).getTime() / 1000),
      equity.at(-1).time + 1,
    );
    equity.push({ time, value: round(value, 2) });
  }
  const months = new Map();
  for (const t of trades) {
    const key = t.closed_at.slice(0, 7);
    months.set(key, [...(months.get(key) ?? []), t]);
  }
  let eq = balance;
  const monthly = [...months.keys()].sort().map((month) => {
    const items = months.get(month);
    const net = items.reduce((a, t) => a + t.pnl, 0);
    const row = {
      month,
      trades: items.length,
      net: round(net, 2),
      win_rate: round(items.filter((t) => t.pnl > 0).length / items.length, 4),
      return_pct: round((net / eq) * 100, 4),
    };
    eq += net;
    return row;
  });
  const groups = new Map();
  for (const t of trades) groups.set(t.strategy, [...(groups.get(t.strategy) ?? []), t]);
  const byStrategy = [...groups.keys()].sort().map((name) => {
    const s = summary(groups.get(name), 0);
    return {
      strategy: name,
      trades: s.trades,
      net: s.net_profit,
      win_rate: s.win_rate,
      profit_factor: s.profit_factor,
      avg_r: s.avg_r,
    };
  });
  const backtests = {
    london_breakout: { trades: 433, win_rate: 0.4596, profit_factor: 1.1819, avg_r: 0.0931 },
  };
  return ok({
    mode: 'paper',
    initial_balance: balance,
    summary: summary(trades, balance),
    equity,
    monthly,
    by_strategy: byStrategy,
    comparison: byStrategy.map((s) => ({
      strategy: s.strategy,
      live: s,
      backtest: backtests[s.strategy]
        ? { run_id: 'bt-mock', mode: 'walk_forward', ...backtests[s.strategy] }
        : null,
    })),
  });
}

// ---------------------------------------------------------------------------
// Settings, strategies, telegram, admin
// ---------------------------------------------------------------------------

const state = { settings: null, configs: null, links: [], engine: null };

const DISABLED = {
  trend_pullback: 'NO_EDGE_P2',
  sr_bounce: 'NO_EDGE_P3',
  rsi_divergence: 'NO_EDGE_P3',
  ai_scalper: 'FAILED_ROBUSTNESS',
};

export async function currentSettings(fixture) {
  return (state.settings ??= await fixture('settings'));
}

/** GET /strategies as the API builds it: each strategy's rules with the settings page's changes
 *  (app.strategies.rules.backtest_rules), so a backtest starts from how it trades live. */
export async function liveStrategies(fixture) {
  const list = await fixture('strategies');
  return list.map((s) => {
    const c = state.configs?.find((x) => x.name === s.name);
    if (!c) return s;
    const changed = Object.entries(c.rules).filter(([k, v]) => v !== c.default_rules[k]);
    return changed.length
      ? { ...s, strategy_rules: { ...s.strategy_rules, ...Object.fromEntries(changed) } }
      : s;
  });
}

export function settingsRoutes(fixture) {
  const settings = () => currentSettings(fixture);
  // As app.strategies.rules: the code's rules, and the live ones the settings page may change.
  const testedRules = (s) => ({
    exit_mode: 'partial',
    partial_fraction: 0.5,
    trail_after_tp1: false,
    time_stop_bars: null,
    max_trades_per_day: null,
    max_consecutive_losses: null,
    ...Object.fromEntries(
      Object.entries(s.strategy_rules ?? {}).filter(([k]) => k !== 'signal_exit'),
    ),
  });
  const configs = async () =>
    (state.configs ??= (await fixture('strategies')).map((s) => ({
      name: s.name,
      timeframe: s.timeframe,
      enabled: !DISABLED[s.name],
      execution_enabled: false,
      weight: 1,
      params: { ...s.defaults },
      disabled_reason: DISABLED[s.name] ?? null,
      rules: testedRules(s),
      default_rules: testedRules(s),
    })));
  const fieldError = (field, msg) =>
    error(422, 'VALIDATION_ERROR', 'Invalid request', {
      fields: [{ loc: ['body', field], msg, type: 'value_error' }],
    });
  return [
    ['GET', /^\/settings$/, async () => ok(await settings())],
    [
      'PUT',
      /^\/settings$/,
      async ({ body }) => {
        const current = await settings();
        const risk = body?.risk_percent;
        if (risk !== undefined && !(typeof risk === 'number' && risk > 0 && risk <= 2))
          return fieldError('risk_percent', 'must be > 0 and ≤ 2');
        if (body?.allowed_sessions && !body.allowed_sessions.length)
          return fieldError('allowed_sessions', 'at least one');
        const daily = body?.daily_loss_limit_percent ?? current.daily_loss_limit_percent;
        const weekly = body?.weekly_loss_limit_percent ?? current.weekly_loss_limit_percent;
        if (weekly < daily) return error(422, 'LIMITS_INCONSISTENT', '');
        const next = { ...current, ...body };
        const levels = [[next.profit_lock_trigger_pips, next.profit_lock_pips]];
        if (next.profit_lock2_trigger_pips !== null)
          levels.push([next.profit_lock2_trigger_pips, next.profit_lock2_pips]);
        if (levelsProblem(levels)) return error(422, 'LOCK_INCONSISTENT', '');
        state.settings = next;
        return ok(state.settings);
      },
    ],
    ['GET', /^\/strategy-configs$/, async () => ok(await configs())],
    [
      'GET',
      /^\/strategy-configs\/(\w+)\/eligibility$/,
      async (_req, [, name]) => {
        const config = (await configs()).find((c) => c.name === name);
        return config ? ok(eligibility(config)) : error(404, 'NOT_FOUND', '');
      },
    ],
    [
      'PUT',
      /^\/strategy-configs\/(\w+)$/,
      async ({ body }, [, name]) => {
        const list = await configs();
        const config = list.find((c) => c.name === name);
        if (!config) return error(404, 'NOT_FOUND', '');
        if (body?.weight !== undefined && !(body.weight >= 0 && body.weight <= 5))
          return fieldError('weight', 'between 0 and 5');
        if (body?.execution_enabled) return error(409, 'NOT_ELIGIBLE', '', eligibility(config));
        const { rules, ...rest } = body ?? {};
        if (rules) {
          const next = { ...config.default_rules, ...rules };
          if (!(next.partial_fraction >= 0.1 && next.partial_fraction <= 0.9))
            return error(422, 'VALIDATION_ERROR', 'invalid strategy rules');
          if ((next.exit_mode === 'trail') !== (config.default_rules.exit_mode === 'trail'))
            return error(422, 'VALIDATION_ERROR', `${name} has no trailing-stop data`);
          config.rules = next;
        }
        Object.assign(config, rest);
        if (body?.enabled !== undefined) config.disabled_reason = body.enabled ? null : 'USER';
        return ok(config);
      },
    ],
    [
      'POST',
      /^\/telegram\/link$/,
      () =>
        ok({
          token: 'Qm9vLWdvbGQtMjAyNg',
          expires_in: 600,
          url: 'https://t.me/gold_signals_bot?start=Qm9vLWdvbGQtMjAyNg',
        }),
    ],
    ['GET', /^\/telegram\/links$/, () => ok(state.links)],
    ...engineRoutes(fixture),
  ];
}

/** No mock strategy has a backtest that passes the gate, like the real research so far. */
const MOCK_BACKTESTS = {
  // Same run as the performance comparison: 433 trades, PF 1.18 — under the 1.3 gate.
  london_breakout: {
    run_id: 'bt-mock',
    gate: {
      passed: false,
      checks: {
        profit_factor: { value: 1.1819, min: 1.3, ok: false },
        max_drawdown_pct: { value: 9.42, max: 15, ok: true },
        trades: { value: 433, min: 30, ok: true },
      },
    },
  },
};

function eligibility(config) {
  const record = {
    trades: config.name === 'london_breakout' ? 23 : 0,
    profit_factor: config.name === 'london_breakout' ? 1.42 : null,
    max_drawdown_pct: config.name === 'london_breakout' ? 2.1 : 0,
    passed: false,
    needed: 100,
  };
  const criteria = [
    { key: 'enabled', ok: config.enabled, value: config.enabled },
    { key: 'not_disabled', ok: !config.disabled_reason, value: config.disabled_reason },
    {
      key: 'proven',
      ok: false,
      value: { backtest: MOCK_BACKTESTS[config.name] ?? null, track_record: record },
    },
    { key: 'healthy', ok: true, value: true },
  ];
  return {
    strategy: config.name,
    eligible: false,
    eligible_unproven: criteria.every((c) => c.ok || c.key === 'proven'),
    demo_only: false,
    criteria,
  };
}

/** GET/PUT /engine/settings (app.api.v1.signals.EngineSettingsIO): the engine's full document. */
const ENGINE_EXTRA = {
  news_countries: 'USD',
  max_spread_multiple: 2,
  health_window: 40,
  health_min_profit_factor: 1,
};
const ENGINE_LIMITS = {
  min_confidence: [0, 1],
  news_filter_minutes: [0, 240],
  max_spread_multiple: [0, 20],
  risk_percent: [0, 2],
  daily_loss_limit_percent: [0, 10],
  weekly_loss_limit_percent: [0, 20],
  max_open_trades: [1, 10],
  min_risk_reward: [0, 10],
  account_balance: [0, 100000000],
  health_window: [10, 500],
  health_min_profit_factor: [0, 5],
};

function engineRoutes(fixture) {
  const view = async () => {
    const s = await currentSettings(fixture);
    state.engine ??= { ...ENGINE_EXTRA };
    return {
      ...Object.fromEntries(Object.keys(ENGINE_LIMITS).map((k) => [k, s[k] ?? state.engine[k]])),
      ...state.engine,
      allowed_sessions: s.allowed_sessions.join(','),
    };
  };
  return [
    ['GET', /^\/engine\/settings$/, async () => ok(await view())],
    [
      'PUT',
      /^\/engine\/settings$/,
      async ({ body }) => {
        const bad = (field) =>
          error(422, 'VALIDATION_ERROR', 'Invalid request', {
            fields: [{ loc: ['body', field], msg: 'out of range', type: 'value_error' }],
          });
        for (const [key, [min, max]] of Object.entries(ENGINE_LIMITS)) {
          const v = body?.[key];
          if (typeof v !== 'number' || v < min || v > max) return bad(key);
        }
        if (!/^[A-Z]{3}(,[A-Z]{3})*$/.test(body?.news_countries ?? ''))
          return bad('news_countries');
        const s = await currentSettings(fixture);
        for (const key of Object.keys(ENGINE_LIMITS)) if (key in s) s[key] = body[key];
        s.allowed_sessions = String(body.allowed_sessions).split(',');
        for (const key of Object.keys(ENGINE_EXTRA)) state.engine[key] = body[key];
        return ok(await view());
      },
    ],
  ];
}

const users = [
  {
    id: '5b1f0c9e-7c1a-4b53-9d2e-2f6c9d7b1a01',
    email: DEMO.email,
    role: 'admin',
    is_active: true,
    two_factor_enabled: true,
    created_at: '2026-09-01T08:00:00+00:00',
    last_login_at: null,
  },
  {
    id: '8f3c2a10-1d2e-4c3b-9a8f-7e6d5c4b3a21',
    email: 'analyst@example.com',
    role: 'user',
    is_active: true,
    two_factor_enabled: false,
    created_at: '2026-09-10T12:30:00+00:00',
    last_login_at: '2026-09-20T07:45:00+00:00',
  },
];

export function adminRoutes() {
  const ago = (s) => new Date(Date.now() - s * 1000).toISOString();
  return [
    [
      'GET',
      /^\/admin\/overview$/,
      () => {
        users[0].last_login_at = ago(60);
        return ok({
          generated_at: new Date().toISOString(),
          services: [
            { name: 'api', status: 'up', last_seen: ago(0), note: null },
            { name: 'database', status: 'up', last_seen: ago(0), note: null },
            { name: 'redis', status: 'up', last_seen: ago(0), note: null },
            { name: 'engine', status: 'up', last_seen: ago(12), note: null },
            { name: 'telegram', status: 'up', last_seen: ago(20), note: 'no_token' },
            { name: 'scheduler', status: 'down', last_seen: ago(900), note: null },
          ],
          data_sources: [
            { name: 'live_prices', last_update: ago(2) },
            { name: 'candles_m1', last_update: ago(65) },
            { name: 'fred', last_update: ago(86400).slice(0, 10) },
            { name: 'calendar', last_update: ago(4 * 3600) },
            { name: 'news', last_update: ago(300) },
          ],
          signals_24h: 3,
          users,
          ai: {
            month: new Date().toISOString().slice(0, 7),
            monthly_cost: 1.37,
            budget: 10,
            by_feature: {
              sentiment: { calls: 212, cost: 0.41, failed: 0 },
              explain: { calls: 18, cost: 0.52, failed: 1 },
              report: { calls: 12, cost: 0.44, failed: 0 },
            },
            configured: true,
            features: { sentiment: true, explain: true, report: true, macro_filter: false },
          },
          learning: learningSample(ago(2 * 86400)),
          integrations: {
            ai: {
              provider: 'openai',
              host: 'generativelanguage.googleapis.com',
              key_set: true,
              models: { fast: 'gemini-flash-lite-latest', smart: 'gemini-3.5-flash-lite' },
              fallbacks: ['gemini-3.5-flash-lite', 'gemini-3.8-flash'],
              today: { calls: 20, ok: 17 },
            },
            mt5: {
              login: 5012345,
              server: 'Broker-Demo',
              symbol: 'XAUUSD',
              mode: 'attach',
              trading_password_set: true,
              allow_live: false,
              account: {
                login: 5012345,
                server: 'Broker-Demo',
                company: 'Demo Broker Ltd',
                currency: 'USD',
                balance: 10000,
                equity: 10000,
                leverage: 500,
                demo: true,
                trade_allowed: true,
                at: ago(30),
              },
              matches: true,
            },
            keys: { fred: true, telegram: false },
          },
        });
      },
    ],
    [
      'PATCH',
      /^\/admin\/users\/([\w-]+)$/,
      ({ body }, [, id]) => {
        const user = users.find((u) => u.id === id);
        if (!user) return error(404, 'NOT_FOUND', '');
        if (user.email === DEMO.email) return error(409, 'SELF_CHANGE', '');
        Object.assign(user, body);
        return ok(user);
      },
    ],
    ['POST', /^\/admin\/learning-report$/, () => ok(learningSample(ago(0)))],
    ...brokerRoutes(ago),
  ];
}

// The broker account (app.api.v1.broker): .env until saved; the passwords are write-only.
const brokerState = {
  source: 'env',
  login: 5012345,
  server: 'Broker-Demo',
  symbol: 'XAUUSD',
  server_utc_offset: null,
  password_set: false,
  trading_password_set: true,
  prop: {
    initial_balance: 0,
    max_daily_loss: 0,
    max_total_loss: 0,
    buffer_percent: 20,
    profit_target: 0,
    min_trading_days: 0,
    consistency_percent: 0,
    consistency_min_day_profit: 0,
  },
  updated_at: null,
  updated_by: null,
};

function brokerRoutes(ago) {
  const view = () => ({
    ...brokerState,
    allow_live: false,
    terminal: { available: true, path: '/mt5-terminal/' },
    status: {
      feed: {
        account: {
          login: brokerState.login,
          server: brokerState.server,
          company: 'Demo Broker Ltd',
          currency: 'USD',
          balance: 10000,
          equity: 10000,
          leverage: 500,
          demo: true,
          trade_allowed: true,
          at: ago(20),
        },
        error: null,
      },
      execution: {
        connected: true,
        fresh: true,
        ready: true,
        account: `${brokerState.login}@${brokerState.server}`,
        currency: 'USD',
        balance: 10000,
        equity: 10000,
        demo: true,
        hedging: true,
        trade_allowed: true,
        error: null,
        at: ago(2),
      },
    },
  });
  const confirmed = (body) => body?.current_password === DEMO.password;
  return [
    ['GET', /^\/admin\/broker$/, () => ok(view())],
    [
      'PUT',
      /^\/admin\/broker$/,
      ({ body }) => {
        if (!confirmed(body)) return error(422, 'INVALID_PASSWORD', 'Wrong password');
        const same = body.login === brokerState.login && body.server === brokerState.server;
        const next = (value, set) => (value === null ? set && same : Boolean(value));
        Object.assign(brokerState, {
          source: 'database',
          login: body.login,
          server: body.server,
          symbol: body.symbol,
          server_utc_offset: body.server_utc_offset,
          password_set: next(body.password, brokerState.password_set),
          trading_password_set: next(body.trading_password, brokerState.trading_password_set),
          prop: { ...brokerState.prop, ...body.prop },
          updated_at: new Date().toISOString(),
          updated_by: DEMO.email,
        });
        return ok(view());
      },
    ],
    [
      'POST',
      /^\/admin\/broker\/reset$/,
      ({ body }) => {
        if (!confirmed(body)) return error(422, 'INVALID_PASSWORD', 'Wrong password');
        Object.assign(brokerState, { source: 'env', updated_at: null, updated_by: null });
        return ok(view());
      },
    ],
  ];
}

// The weekly learning report (app.ai.learning) as the admin page receives it.
function learningSample(generatedAt) {
  const none = 'لا توجد عينات كافية لاقتراح تغيير بعد. يُعاد التقييم الأسبوع القادم.';
  return {
    generated_at: generatedAt,
    suggestions: [none],
    text: [
      'قرار الدخول (نتيجة الإعداد بقواعده):',
      '• دخل هذا الأسبوع: 3 · ربح 67% · متوسط +0.41R',
      '• تخطّى هذا الأسبوع: 41 · ربح 46% · متوسط -0.08R',
      '',
      'الإغلاق المبكر مقارنة بإبقاء الصفقة:',
      '• إغلاق الذكاء الاصطناعي: 1 صفقة، حُسم منها 1، الفرق +0.35R',
      '',
      'اقتراحات (لا يُطبّق شيء تلقائياً):',
      `• ${none}`,
    ].join('\n'),
  };
}
