// Mock backtest API for ?mock=1: same validation rules and response shapes as the backend
// (app/api/v1/backtests.py). Runs go queued → running → done over ~2.5 s, and results are
// deterministic per run so screenshots and tests are stable.

const GATE = { pf: 1.3, dd: 15, trades: 30 };
const runs = new Map();
// Same defaults and limits as CostsIn (app/api/v1/backtests.py) + CostModel.
const COSTS = {
  spread_normal: 0.3,
  spread_wide: 0.6,
  wide_hours_utc: [21, 22, 23, 0],
  commission_per_lot: 7,
  max_slippage: 0.1,
  seed: 42,
};
const COST_MAX = { spread_normal: 10, spread_wide: 20, commission_per_lot: 100, max_slippage: 10 };
let seq = 0;

function rng(seed) {
  let t = seed >>> 0;
  return () => {
    t = (t + 0x6d2b79f5) >>> 0;
    let r = Math.imul(t ^ (t >>> 15), t | 1);
    r ^= r + Math.imul(r ^ (r >>> 7), r | 61);
    return ((r ^ (r >>> 14)) >>> 0) / 4294967296;
  };
}

export function eligibility(m) {
  if (!m) return null;
  const checks = {
    profit_factor: {
      value: m.profit_factor,
      min: GATE.pf,
      ok: m.profit_factor !== null && m.profit_factor !== undefined && m.profit_factor > GATE.pf,
    },
    max_drawdown_pct: { value: m.max_drawdown_pct, max: GATE.dd, ok: m.max_drawdown_pct < GATE.dd },
    trades: { value: m.trades, min: GATE.trades, ok: m.trades >= GATE.trades },
  };
  return { passed: Object.values(checks).every((c) => c.ok), checks };
}

/** A backtest is deterministic: the same effective settings give the same result. */
function settingsSeed(run) {
  const config = { ...run.config };
  delete config.strategy_rules;
  delete config.changed_from_strategy;
  const key = JSON.stringify([
    run.strategy,
    run.mode,
    run.start,
    run.end,
    run.params,
    run.costs,
    config,
  ]);
  let h = 2166136261;
  for (let i = 0; i < key.length; i++) h = Math.imul(h ^ key.charCodeAt(i), 16777619);
  return h >>> 0;
}

function simulate(run) {
  const seed = settingsSeed(run);
  const number = seed % 1000;
  const random = rng(seed);
  const start = Date.parse(run.start) / 1000;
  const end = Date.parse(run.end) / 1000;
  const n = 30 + Math.floor(random() * 60);
  const edge = number % 2 === 1 ? 0.12 : -0.05; // alternate "good" and "bad" runs
  const trades = [];
  let equity = run.config.initial_balance;
  const eq = { t: [start], v: [equity] };
  for (let i = 0; i < n; i++) {
    const roll = random() + edge;
    const [reason, r] =
      roll < 0.5
        ? ['sl', -1]
        : roll < 0.75
          ? ['tp1+be', 0.75]
          : roll < 0.93
            ? ['tp1+tp2', 2.25]
            : ['time', 0.2];
    const time = Math.round(start + ((i + 1) / (n + 1)) * (end - start));
    const risk = (equity * run.config.risk_percent) / 100;
    const pnl = Math.round(r * risk * 100) / 100;
    equity += pnl;
    eq.t.push(time);
    eq.v.push(Math.round(equity * 100) / 100);
    const buy = random() > 0.45;
    const entry = 2000 + Math.round(random() * 60000) / 100;
    trades.push({
      direction: buy ? 'BUY' : 'SELL',
      signal_time: new Date((time - 7200) * 1000).toISOString(),
      entry_time: new Date((time - 3600) * 1000).toISOString(),
      exit_time: new Date(time * 1000).toISOString(),
      entry_price: entry,
      stop_loss: buy ? entry - 8 : entry + 8,
      take_profits: buy ? [entry + 12, entry + 24] : [entry - 12, entry - 24],
      lots: Math.round((risk / 800) * 100) / 100,
      exit_reason: reason,
      pnl,
      r_multiple: r,
      reasons: [{ code: 'trend_up', params: { tf: 'H4' } }],
    });
  }
  const wins = trades.filter((t) => t.pnl > 0);
  const losses = trades.filter((t) => t.pnl <= 0);
  const gp = wins.reduce((s, t) => s + t.pnl, 0);
  const gl = -losses.reduce((s, t) => s + t.pnl, 0);
  let peak = eq.v[0];
  let dd = 0;
  let streak = 0;
  let longest = 0;
  for (const v of eq.v) {
    peak = Math.max(peak, v);
    dd = Math.max(dd, (peak - v) / peak);
  }
  for (const t of trades) {
    streak = t.pnl <= 0 ? streak + 1 : 0;
    longest = Math.max(longest, streak);
  }
  const metrics = {
    trades: n,
    net_profit: Math.round((equity - run.config.initial_balance) * 100) / 100,
    return_pct: ((equity - run.config.initial_balance) / run.config.initial_balance) * 100,
    win_rate: wins.length / n,
    profit_factor: gl > 0 ? gp / gl : null,
    avg_r: trades.reduce((s, t) => s + t.r_multiple, 0) / n,
    expectancy: (equity - run.config.initial_balance) / n,
    gross_profit: Math.round(gp * 100) / 100,
    gross_loss: Math.round(gl * 100) / 100,
    avg_win: wins.length ? gp / wins.length : null,
    avg_loss: losses.length ? -gl / losses.length : null,
    max_drawdown_pct: dd * 100,
    max_drawdown_days: 12 + Math.floor(random() * 60),
    sharpe: edge > 0 ? 1.1 : -0.4,
    longest_losing_streak: longest,
    long_trades: trades.filter((t) => t.direction === 'BUY').length,
    short_trades: trades.filter((t) => t.direction === 'SELL').length,
  };
  const windows =
    run.mode === 'walk_forward'
      ? [0, 1, 2].map((k) => ({
          train_start: new Date((start + (k / 4) * (end - start)) * 1000)
            .toISOString()
            .slice(0, 10),
          train_end: new Date((start + ((k + 1) / 4) * (end - start)) * 1000)
            .toISOString()
            .slice(0, 10),
          test_start: new Date((start + ((k + 1) / 4) * (end - start)) * 1000)
            .toISOString()
            .slice(0, 10),
          test_end: new Date((start + ((k + 2) / 4) * (end - start)) * 1000)
            .toISOString()
            .slice(0, 10),
          params: Object.fromEntries(
            Object.entries(run.grid?.values ?? {}).map(([p, vs]) => [p, vs[k % vs.length]]),
          ),
          test_metrics: {
            trades: Math.round(n / 3),
            profit_factor: 0.9 + k * 0.25,
            net_profit: (k - 1) * 180,
          },
        }))
      : null;
  return { trades, equity: eq, metrics, windows };
}

function view(run) {
  const age = Date.now() - run.createdMs;
  const status = age < 800 ? 'queued' : age < 2200 ? 'running' : 'done';
  if (status === 'done' && !run.result) run.result = simulate(run);
  const r = status === 'done' ? run.result : null;
  return {
    id: run.id,
    created_at: new Date(run.createdMs).toISOString(),
    status,
    mode: run.mode,
    strategy: run.strategy,
    start: run.start,
    end: run.end,
    metrics: r?.metrics ?? null,
    eligibility: eligibility(r?.metrics),
    error: null,
    started_at: status === 'queued' ? null : new Date(run.createdMs + 800).toISOString(),
    finished_at: r ? new Date(run.createdMs + 2200).toISOString() : null,
    params: run.params,
    grid: run.grid,
    costs: run.costs,
    config: run.config,
    stats: r ? { signals: r.trades.length + 3, skipped: { gap_through_stop: 1 } } : null,
    equity: r?.equity ?? null,
    windows: r?.windows ?? null,
    trade_count: r ? r.trades.length : 0,
  };
}

const invalid = (message) => ({
  status: 422,
  data: { error: { code: 'VALIDATION_ERROR', message, details: {} } },
});

/** Same as the API: the strategy's own lock in R, the given pips, or none. */
function lockConfig(config, strat) {
  const mode = config.profit_lock ?? 'strategy';
  if (mode === 'pips') {
    return {
      lock_levels: config.lock_levels ?? [[200, 100]],
      lock_unit: 'pips',
      lock_trail: Boolean(config.lock_trail),
    };
  }
  if (mode === 'strategy' && strat.profit_lock) {
    const { levels, unit, trail } = strat.profit_lock;
    return { lock_levels: levels, lock_unit: unit, lock_trail: trail };
  }
  return { lock_levels: null, lock_unit: 'R', lock_trail: false };
}

export function createRun(body, strategies) {
  const strat = strategies.find((s) => s.name === body?.strategy);
  if (!strat) return invalid(`unknown strategy ${body?.strategy}`);
  if (!(Date.parse(body.end) > Date.parse(body.start))) return invalid('end must be after start');
  const risk = body.config?.risk_percent ?? 1;
  if (!(risk > 0 && risk <= 2)) return invalid('risk_percent must be > 0 and ≤ 2');
  const unknown = Object.keys(body.params ?? {}).filter((k) => !(k in strat.defaults));
  if (unknown.length) return invalid(`unknown parameter ${unknown[0]}`);
  const combos = Object.values(body.grid ?? {}).reduce((n, vs) => n * vs.length, 1);
  const balance = body.config?.initial_balance ?? 10000;
  if (!(balance > 0 && balance <= 100_000_000)) return invalid('initial_balance out of range');
  const costs = { ...COSTS, ...(body.costs ?? {}) };
  for (const [k, max] of Object.entries(COST_MAX)) {
    if (!(costs[k] >= 0 && costs[k] <= max)) return invalid(`${k} must be between 0 and ${max}`);
  }
  if (body.mode === 'walk_forward' && combos > 50)
    return invalid(`${combos} parameter combinations > 50 (overfitting guard)`);

  // Same as the API: the strategy's live rules are the defaults, whatever is sent is run as sent,
  // and the live value of each rule the run changed is stored.
  const rules = strat.strategy_rules ?? {};
  const sent = Object.fromEntries(
    Object.entries(body.config ?? {}).filter(([, v]) => v !== undefined),
  );
  if (sent.exit_mode === 'trail' && rules.exit_mode !== 'trail')
    return invalid(`${body.strategy} has no trailing-stop data (exit_mode trail)`);
  if (sent.signal_exit && !rules.signal_exit) return invalid(`${body.strategy} has no exit signal`);
  const engine = {
    exit_mode: 'partial',
    partial_fraction: 0.5,
    max_hold_bars: null,
    time_stop_bars: null,
    max_trades_per_day: null,
    max_consecutive_losses: null,
    signal_exit: false,
    trail_after_tp1: null,
  };
  const pick = (keys) => Object.fromEntries(keys.filter((k) => k in sent).map((k) => [k, sent[k]]));
  const config = {
    ...engine,
    ...rules,
    ...pick(Object.keys(engine)),
    initial_balance: balance,
    risk_percent: risk,
    ...lockConfig(body.config ?? {}, strat),
  };
  const changed = Object.fromEntries(
    Object.entries(rules).filter(([k, v]) => k in sent && config[k] !== v),
  );

  seq += 1;
  const run = {
    id: `mock-${seq}-${Date.now().toString(36)}`,
    number: seq,
    createdMs: Date.now(),
    strategy: body.strategy,
    mode: body.mode ?? 'single',
    start: body.start,
    end: body.end,
    params: body.params ?? {},
    grid:
      body.mode === 'walk_forward'
        ? {
            values: body.grid ?? {},
            train_months: body.train_months ?? 12,
            test_months: body.test_months ?? 3,
          }
        : null,
    costs,
    config: { ...config, strategy_rules: rules, changed_from_strategy: changed },
  };
  runs.set(run.id, run);
  const { status, ...rest } = view(run);
  return { status: 202, data: { ...rest, status } };
}

export function listRuns(limit = 20) {
  return {
    status: 200,
    data: [...runs.values()]
      .reverse()
      .slice(0, limit)
      .map((r) => {
        const v = view(r);
        return {
          id: v.id,
          created_at: v.created_at,
          status: v.status,
          mode: v.mode,
          strategy: v.strategy,
          start: v.start,
          end: v.end,
          metrics: v.metrics,
          eligibility: v.eligibility,
          error: null,
        };
      }),
  };
}

export function getRun(id) {
  const run = runs.get(id);
  if (!run)
    return {
      status: 404,
      data: { error: { code: 'NOT_FOUND', message: 'Backtest not found', details: {} } },
    };
  return { status: 200, data: view(run) };
}

export function getTrades(id, offset = 0, limit = 200) {
  const run = runs.get(id);
  if (!run) return getRun(id);
  const items = view(run).status === 'done' ? run.result.trades : [];
  return { status: 200, data: { items: items.slice(offset, offset + limit), total: items.length } };
}
