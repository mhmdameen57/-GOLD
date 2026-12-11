// Backtest lab (P4-T18, redesign v2): a sticky configuration panel (form generated from each
// strategy's JSON schema, risk, profit lock, costs) beside the results — tabs Summary (verdict +
// KPIs + run settings), Equity (+ underwater), Trades and Walk-forward folds, only those the run
// returns — with polling while queued/running, history to reopen or reuse runs, and comparison.
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import {
  formatDateTime,
  formatMoney,
  formatNumber,
  formatPercent,
  formatPrice,
  formatR,
} from '../core/format.js';
import { hasKey, t } from '../core/i18n.js';
import { describeLock, levelsProblem } from '../core/profit-lock.js';
import { bidiText, timeAgo } from '../core/ui.js';
import { renderUnderwater } from './underwater.js';

const MAX_GRID = 50;
const MAX_COMPARE = 4;
const POLL_MS = 1500;
const MAX_POLL_RETRIES = 10; // consecutive timeouts/network errors before giving up on a run

await boot();
const { toast } = await import('../components/app-toast.js');

const $ = (sel) => document.querySelector(sel);
const form = $('[data-form]');
const strategySelect = $('#bt-strategy');
const paramsBox = $('[data-params]');
const combosText = $('[data-combos]');
const formError = $('[data-form-error]');
const submitBtn = $('[data-submit]');
const resultBox = $('[data-result]');
const runStatus = $('[data-run-status]');
const historyTable = $('[data-history]');
const compareBtn = $('[data-compare]');
const compareCard = $('[data-compare-card]');

let strategies = [];
let mode = 'single';
let current = null; // last loaded run detail
let pollTimer = null;
let historyRows = [];
let activeTab = 'summary';
const selected = new Set();
const COSTS = ['spread_normal', 'spread_wide', 'commission_per_lot', 'max_slippage'];
const phone = matchMedia('(width <= 1024px)');

// --- Helpers ----------------------------------------------------------------------

const isoDate = (d) => d.toISOString().slice(0, 10);
const isNil = (v) => v === null || v === undefined;
const strategyName = (name) => t(`strategy.${name}`);
const statusTone = { queued: 'neutral', running: 'info', done: 'success', failed: 'danger' };

function statusBadge(status) {
  const b = document.createElement('status-badge');
  b.setAttribute('tone', statusTone[status] ?? 'neutral');
  b.toggleAttribute('pulse', status === 'queued' || status === 'running');
  b.textContent = t(`backtest.status_${status}`);
  return b;
}

function signed(value, formatter) {
  const cls = value > 0 ? 'pnl-pos' : value < 0 ? 'pnl-neg' : '';
  return h('span', { class: `num ${cls}` }, formatter(value));
}

function period(run) {
  return `${run.start.slice(0, 10)} → ${run.end.slice(0, 10)}`;
}

/** The run's profit lock, as stored in its config ("off" when it had none). */
function lockOf(run) {
  const c = run.config ?? {};
  return describeLock({ levels: c.lock_levels, unit: c.lock_unit, trail: c.lock_trail });
}

// --- Form ------------------------------------------------------------------------------

/** The pip levels typed in the form. */
function formLock() {
  const num = (name) => Number(form.elements[name].value);
  const levels = [[num('lock_trigger_pips'), num('lock_pips')]];
  if (form.elements.lock2_on.checked) levels.push([num('lock2_trigger_pips'), num('lock2_pips')]);
  return { levels, unit: 'pips', trail: form.elements.lock_trail.checked };
}

function updateLock() {
  const s = strategies.find((x) => x.name === strategySelect.value);
  const mode = form.elements.profit_lock.value;
  $('[data-lock-pips]').hidden = mode !== 'pips';
  for (const name of ['lock2_trigger_pips', 'lock2_pips']) {
    form.elements[name].disabled = !form.elements.lock2_on.checked;
  }
  $('[data-lock-hint]').textContent =
    mode === 'pips'
      ? describeLock(formLock())
      : mode === 'strategy'
        ? s?.profit_lock
          ? describeLock(s.profit_lock)
          : t('backtest.lock_none')
        : '';
}

function renderParams() {
  const s = strategies.find((x) => x.name === strategySelect.value);
  if (!s) return;
  updateLock();
  const props = s.params_schema.properties ?? {};
  paramsBox.replaceChildren(
    ...Object.entries(s.defaults).map(([key, value]) => {
      const id = `bt-param-${key}`;
      const type = props[key]?.type ?? 'number';
      // Yes/no parameters get a select, text ones a plain input; only numbers accept a
      // comma-separated list (the walk-forward grid).
      const control =
        type === 'boolean'
          ? h(
              'select',
              { id, class: 'select', name: key, dataset: { type }, onChange: updateCombos },
              h('option', { value: 'true', selected: value === true }, t('common.yes')),
              h('option', { value: 'false', selected: value === false }, t('common.no')),
            )
          : h('input', {
              id,
              class: type === 'string' ? 'input' : 'input num',
              name: key,
              dir: 'ltr',
              inputmode: type === 'string' ? 'text' : 'decimal',
              autocomplete: 'off',
              value: String(value),
              dataset: { type },
              onInput: updateCombos,
            });
      return h(
        'div',
        { class: 'field' },
        h('label', { for: id, 'data-i18n': `param.${key}` }, t(`param.${key}`)),
        control,
      );
    }),
  );
  updateCombos();
}

function readParams() {
  const params = {};
  const grid = {};
  for (const input of paramsBox.querySelectorAll('input, select')) {
    const type = input.dataset.type;
    if (type === 'boolean') {
      params[input.name] = input.value === 'true';
      continue;
    }
    if (type === 'string') {
      if (!input.value.trim()) throw new Error(`${t(`param.${input.name}`)}: —`);
      params[input.name] = input.value.trim();
      continue;
    }
    const values = input.value
      .split(',')
      .map((v) => v.trim())
      .filter(Boolean)
      .map(Number);
    if (!values.length || values.some((v) => !Number.isFinite(v))) {
      throw new Error(`${t(`param.${input.name}`)}: ${input.value}`);
    }
    if (mode === 'walk_forward' && values.length > 1) grid[input.name] = values;
    else params[input.name] = values[0];
  }
  return { params, grid };
}

function comboCount() {
  try {
    return Object.values(readParams().grid).reduce((n, vs) => n * vs.length, 1);
  } catch {
    return NaN;
  }
}

function updateCombos() {
  const wf = mode === 'walk_forward';
  combosText.hidden = !wf;
  if (!wf) return;
  const n = comboCount();
  combosText.textContent = t('backtest.combos', {
    count: Number.isNaN(n) ? '—' : n,
    max: MAX_GRID,
  });
  combosText.classList.toggle('field-error', n > MAX_GRID);
}

function setMode(next) {
  mode = next;
  for (const b of document.querySelectorAll('[data-mode] button')) {
    b.setAttribute('aria-pressed', String(b.dataset.value === mode));
  }
  for (const el of document.querySelectorAll('[data-wf-only]')) el.hidden = mode !== 'walk_forward';
  updateCombos();
}

function showFormError(message) {
  formError.textContent = message ?? '';
  formError.hidden = !message;
}

async function submit(event) {
  event.preventDefault();
  showFormError(null);
  const data = new FormData(form);
  const start = data.get('start');
  const end = data.get('end');
  const risk = Number(data.get('risk'));
  if (!start || !end || end <= start) return showFormError(t('backtest.invalid_dates'));
  if (!(risk >= 0.1 && risk <= 2)) return showFormError(t('backtest.invalid_risk'));
  const lockMode = data.get('profit_lock');
  const lock = formLock();
  if (lockMode === 'pips') {
    const problem = lock.levels.flat().some((v) => !Number.isFinite(v))
      ? t('errors.LOCK_INCONSISTENT')
      : levelsProblem(lock.levels);
    if (problem) return showFormError(problem);
  }

  const balance = Number(data.get('initial_balance'));
  if (!(balance > 0 && balance <= 100_000_000)) return showFormError(t('backtest.invalid_balance'));
  const costs = {};
  for (const name of COSTS) {
    const input = form.elements[name];
    const value = Number(input.value);
    if (input.value === '' || !(value >= Number(input.min) && value <= Number(input.max))) {
      input.closest('details').open = true;
      return showFormError(
        t('backtest.invalid_cost', { name: t(`backtest.cost_${name}`), max: input.max }),
      );
    }
    costs[name] = value;
  }

  let params;
  let grid;
  try {
    ({ params, grid } = readParams());
  } catch (err) {
    return showFormError(err.message);
  }
  if (mode === 'walk_forward' && comboCount() > MAX_GRID) {
    return showFormError(t('backtest.too_many', { max: MAX_GRID }));
  }

  const body = {
    strategy: data.get('strategy'),
    mode,
    start: `${start}T00:00:00Z`,
    end: `${end}T00:00:00Z`,
    params,
    costs,
    config: {
      initial_balance: balance,
      risk_percent: risk,
      exit_mode: data.get('exit_mode'),
      profit_lock: lockMode,
      ...(lockMode === 'pips' ? { lock_levels: lock.levels, lock_trail: lock.trail } : {}),
    },
  };
  if (mode === 'walk_forward') {
    Object.assign(body, {
      grid,
      train_months: Number(data.get('train_months')),
      test_months: Number(data.get('test_months')),
    });
  }

  submitBtn.disabled = true;
  submitBtn.setAttribute('aria-busy', 'true');
  submitBtn.textContent = t('backtest.submitting');
  try {
    const run = await api.post('/backtests', body);
    await loadHistory();
    activeTab = 'summary';
    showRun(run.id);
    // On a phone the form sits above the results: fold it away and show the run.
    if (phone.matches) {
      setConfigOpen(false);
      $('.bt-result-card').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  } catch (err) {
    showFormError(err.message || t('common.error_generic'));
  } finally {
    submitBtn.disabled = false;
    submitBtn.removeAttribute('aria-busy');
    submitBtn.textContent = t('backtest.run');
  }
}

// --- Result ------------------------------------------------------------------------------

function gateView(run) {
  const e = run.eligibility;
  if (!e) return null;
  const limits = { profit_factor: 'min', max_drawdown_pct: 'max', trades: 'min' };
  const badge = document.createElement('status-badge');
  badge.setAttribute('tone', e.passed ? 'success' : 'warning');
  badge.textContent = t(e.passed ? 'backtest.eligible' : 'backtest.not_eligible');
  return h(
    'div',
    { class: 'bt-gate', dataset: { gate: e.passed ? 'passed' : 'failed' } },
    h('div', { class: 'row' }, h('strong', {}, t('backtest.eligibility')), badge),
    h(
      'ul',
      { role: 'list' },
      Object.entries(e.checks).map(([key, c]) =>
        h(
          'li',
          { dataset: { ok: String(c.ok) } },
          h('span', { class: 'gate-mark', 'aria-hidden': 'true' }, c.ok ? '✓' : '✗'),
          h('span', {}, t(`backtest.check_${key}`, { limit: c[limits[key]] })),
          h('span', { class: 'muted num' }, `(${isNil(c.value) ? '—' : formatNumber(c.value)})`),
        ),
      ),
    ),
  );
}

function metricTiles(m) {
  const tile = (key, value, tone) => {
    const el = document.createElement('stat-tile');
    el.setAttribute('label-key', `backtest.${key}`);
    el.setAttribute('value', value);
    if (tone) el.setAttribute('tone', tone);
    return el;
  };
  const toneOf = (v) => (v > 0 ? 'positive' : v < 0 ? 'negative' : 'neutral');
  return h(
    'div',
    { class: 'stat-strip bt-metrics' },
    tile('m_trades', formatNumber(m.trades, { digits: 0 })),
    tile('m_win_rate', formatPercent(m.win_rate)),
    tile('m_profit_factor', isNil(m.profit_factor) ? '—' : formatNumber(m.profit_factor)),
    tile('m_avg_r', formatR(m.avg_r)),
    tile('m_net_profit', formatMoney(m.net_profit, { sign: true }), toneOf(m.net_profit)),
    tile('m_max_dd', `${formatNumber(m.max_drawdown_pct, { digits: 1 })}%`),
    tile('m_sharpe', isNil(m.sharpe) ? '—' : formatNumber(m.sharpe)),
    tile('m_streak', formatNumber(m.longest_losing_streak, { digits: 0 })),
  );
}

function equitySeries(run, label) {
  const eq = run.equity ?? { t: [], v: [] };
  return { label, points: eq.t.map((time, i) => ({ time, value: eq.v[i] })) };
}

function windowsTable(windows) {
  const table = document.createElement('data-table');
  table.setAttribute('page-size', '12');
  table.setAttribute('caption-key', 'backtest.windows');
  table.dataset.windows = '';
  table.columns = [
    {
      key: 'train_start',
      labelKey: 'backtest.w_train',
      render: (w) =>
        w.train_start ? h('span', { class: 'num' }, `${w.train_start} → ${w.train_end}`) : '—',
    },
    {
      key: 'test_start',
      labelKey: 'backtest.w_period',
      render: (w) => h('span', { class: 'num' }, `${w.test_start} → ${w.test_end}`),
    },
    {
      key: 'params',
      labelKey: 'backtest.w_params',
      render: (w) =>
        h(
          'span',
          { class: 'num text-xs' },
          Object.entries(w.params)
            .map(([k, v]) => `${k}=${v}`)
            .join(', ') || '—',
        ),
    },
    {
      key: 'trades',
      labelKey: 'backtest.m_trades',
      align: 'end',
      render: (w) => h('span', { class: 'num' }, String(w.test_metrics.trades)),
    },
    {
      key: 'pf',
      labelKey: 'backtest.m_profit_factor',
      align: 'end',
      render: (w) =>
        h(
          'span',
          { class: 'num' },
          isNil(w.test_metrics.profit_factor) ? '—' : formatNumber(w.test_metrics.profit_factor),
        ),
    },
    {
      key: 'net',
      labelKey: 'backtest.m_net_profit',
      align: 'end',
      render: (w) => signed(w.test_metrics.net_profit, (v) => formatMoney(v, { sign: true })),
    },
  ];
  table.rows = windows;
  return table;
}

function tradesTable(trades) {
  const table = document.createElement('data-table');
  table.setAttribute('page-size', '10');
  table.setAttribute('caption-key', 'backtest.trades');
  table.columns = [
    {
      key: 'entry_time',
      labelKey: 'backtest.t_entry',
      sortable: true,
      // Dates contain Arabic words in Arabic: no forced-LTR `.num` wrapper.
      render: (x) => formatDateTime(x.entry_time),
    },
    {
      key: 'direction',
      labelKey: 'gallery.col_direction',
      sortable: true,
      render: (x) =>
        h(
          'span',
          { class: 'direction', dataset: { dir: x.direction } },
          t(`direction.${x.direction}`),
        ),
    },
    {
      key: 'entry_price',
      labelKey: 'backtest.t_entry_price',
      align: 'end',
      render: (x) => h('span', { class: 'num' }, formatPrice(x.entry_price)),
    },
    {
      key: 'exit_time',
      labelKey: 'backtest.t_exit',
      sortable: true,
      render: (x) => formatDateTime(x.exit_time),
    },
    {
      key: 'lots',
      labelKey: 'backtest.t_lots',
      align: 'end',
      render: (x) => h('span', { class: 'num' }, isNil(x.lots) ? '—' : formatNumber(x.lots)),
    },
    {
      key: 'exit_reason',
      labelKey: 'backtest.t_reason',
      render: (x) =>
        x.exit_reason
          .split('+')
          .map((r) => t(`exit.${r}`))
          .join(' + '),
    },
    {
      key: 'r_multiple',
      labelKey: 'backtest.m_avg_r',
      sortable: true,
      align: 'end',
      render: (x) => signed(x.r_multiple, formatR),
    },
    {
      key: 'pnl',
      labelKey: 'backtest.t_pnl',
      sortable: true,
      align: 'end',
      render: (x) => signed(x.pnl, (v) => formatMoney(v, { sign: true })),
    },
  ];
  table.rows = trades;
  return table;
}

// --- Tabs ----------------------------------------------------------------------------------

const tabList = $('[data-tabs]');
const tabs = [...tabList.querySelectorAll('[role="tab"]')];

function visibleTabs() {
  return tabs.filter((tab) => !tab.hidden);
}

function selectTab(name, focus = false) {
  if (!visibleTabs().some((tab) => tab.dataset.tab === name)) name = 'summary';
  activeTab = name;
  for (const tab of tabs) {
    const on = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', String(on));
    tab.tabIndex = on ? 0 : -1;
    const box = document.getElementById(tab.getAttribute('aria-controls'));
    if (box) box.hidden = !on;
    if (on && focus) tab.focus();
  }
  // The chart is drawn once its panel is visible: a hidden canvas has no size to fit into.
  if (name === 'equity') drawEquity();
}

for (const tab of tabs) {
  tab.addEventListener('click', () => selectTab(tab.dataset.tab));
  tab.addEventListener('keydown', (e) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
    e.preventDefault();
    const list = visibleTabs();
    const i = list.indexOf(tab);
    // Arrow keys follow the reading direction: in RTL the next tab is on the left.
    const forward = (e.key === 'ArrowLeft') === (document.documentElement.dir === 'rtl');
    const next =
      e.key === 'Home'
        ? 0
        : e.key === 'End'
          ? list.length - 1
          : (i + (forward ? 1 : -1) + list.length) % list.length;
    selectTab(list[next].dataset.tab, true);
  });
}

function panel(name, ...children) {
  return h(
    'div',
    {
      class: 'bt-panel',
      role: 'tabpanel',
      id: `bt-panel-${name}`,
      'aria-labelledby': `bt-tab-${name}`,
      tabindex: '0',
      dataset: { panel: name },
      hidden: true,
    },
    ...children,
  );
}

// --- Result --------------------------------------------------------------------------------

function modeName(run) {
  return t(run.mode === 'walk_forward' ? 'backtest.mode_wf' : 'backtest.mode_single');
}

function setStatus(run) {
  runStatus.hidden = false;
  runStatus.setAttribute('tone', statusTone[run.status] ?? 'neutral');
  runStatus.toggleAttribute('pulse', run.status === 'queued' || run.status === 'running');
  runStatus.textContent = t(`backtest.status_${run.status}`);
  const meta = $('[data-run-meta]');
  meta.hidden = false;
  meta.replaceChildren(
    `${strategyName(run.strategy)} · ${modeName(run)} · `,
    h('span', { class: 'num bt-nowrap' }, period(run)),
  );
  $('[data-reuse]').hidden = !run.config;
}

/** Queued → running → done, with the time since it was queued (the API gives no percentage). */
function progressView(run) {
  const steps = ['queued', 'running', 'done'];
  const at = steps.indexOf(run.status);
  return h(
    'div',
    { class: 'bt-progress', dataset: { status: run.status } },
    h(
      'ol',
      { class: 'bt-steps', role: 'list' },
      steps.map((step, i) =>
        h(
          'li',
          {
            dataset: { state: i < at ? 'done' : i === at ? 'current' : 'todo' },
            'aria-current': i === at ? 'step' : null,
          },
          h('span', { class: 'bt-step-dot', 'aria-hidden': 'true' }),
          t(`backtest.status_${step}`),
        ),
      ),
    ),
    h('div', {
      class: 'bt-progress-bar',
      role: 'progressbar',
      'aria-label': t(`backtest.status_${run.status}`),
    }),
    h(
      'p',
      { class: 'muted text-sm' },
      t('backtest.queued_at'),
      ' ',
      timeAgo(run.created_at),
      ' · ',
      t('backtest.polling'),
    ),
  );
}

function figures(rows) {
  return h(
    'dl',
    { class: 'kv bt-kv' },
    rows.filter(Boolean).flatMap(([key, value]) => [h('dt', {}, t(key)), h('dd', {}, value)]),
  );
}

const moneyText = (v) => h('span', { class: 'num' }, formatMoney(v));
const plain = (v) => h('span', { class: 'num' }, isNil(v) ? '—' : String(v));
/** A row only when the API returned the value. */
const opt = (key, value, render) => (isNil(value) ? null : [key, render(value)]);

function lockData(run) {
  return {
    lock: run.config?.lock_unit ?? 'R',
    locked: String(Boolean(run.config?.lock_levels?.length)),
  };
}

function settingsView(run) {
  const c = run.config ?? {};
  const costs = run.costs ?? {};
  const params = Object.entries(run.params ?? {});
  const grid = Object.entries(run.grid?.values ?? {});
  return figures([
    ['backtest.h_period', h('span', { class: 'num bt-nowrap' }, period(run))],
    opt('backtest.initial_balance', c.initial_balance, moneyText),
    opt('backtest.risk', c.risk_percent, plain),
    opt('backtest.exit_mode', c.exit_mode, (v) => t(`backtest.exit_${v}`)),
    ['backtest.lock', h('span', { dataset: lockData(run) }, lockOf(run))],
    [
      'backtest.g_costs',
      h(
        'span',
        {},
        ...bidiText(
          t('backtest.costs_value', {
            spread: formatNumber(costs.spread_normal),
            wide: formatNumber(costs.spread_wide),
            commission: formatMoney(costs.commission_per_lot),
            slippage: formatNumber(costs.max_slippage),
          }),
        ),
      ),
    ],
    run.grid
      ? ['backtest.wf_months', plain(`${run.grid.train_months} / ${run.grid.test_months}`)]
      : null,
    [
      'backtest.params',
      h('span', { class: 'num text-xs' }, params.map(([k, v]) => `${k}=${v}`).join(', ') || '—'),
    ],
    grid.length
      ? [
          'backtest.grid',
          h(
            'span',
            { class: 'num text-xs' },
            grid.map(([k, v]) => `${k}=${[].concat(v).join('|')}`).join(', '),
          ),
        ]
      : null,
  ]);
}

function statsView(run) {
  const m = run.metrics ?? {};
  const s = run.stats ?? {};
  const skipped = Object.entries(s.skipped ?? {}).filter(([, n]) => n);
  const signedMoney = (v) => signed(v, (x) => formatMoney(x, { sign: true }));
  return figures([
    opt('backtest.m_return', m.return_pct, (v) =>
      signed(v, (x) => formatPercent(x / 100, { digits: 2, sign: true })),
    ),
    opt('backtest.m_expectancy', m.expectancy, signedMoney),
    opt('backtest.m_gross_profit', m.gross_profit, moneyText),
    opt('backtest.m_gross_loss', m.gross_loss, moneyText),
    opt('backtest.m_avg_win', m.avg_win, moneyText),
    opt('backtest.m_avg_loss', m.avg_loss, moneyText),
    opt('backtest.m_dd_days', m.max_drawdown_days, (v) =>
      h('span', {}, ...bidiText(t('backtest.days', { n: formatNumber(v, { digits: 0 }) }))),
    ),
    isNil(m.long_trades)
      ? null
      : ['backtest.m_long_short', plain(`${m.long_trades} / ${m.short_trades}`)],
    opt('backtest.s_signals', s.signals, plain),
    skipped.length
      ? [
          'backtest.s_skipped',
          h('span', {}, ...bidiText(skipped.map(([k, n]) => `${skipName(k)}: ${n}`).join(' · '))),
        ]
      : null,
  ]);
}

/** Known skip reasons are translated; an unknown one (newer engine) shows its code. */
function skipName(code) {
  const key = `backtest.skip_${code}`;
  return hasKey(key) ? t(key) : code;
}

let equityDrawn = null; // run id whose equity is on the chart

function drawEquity() {
  const run = current;
  if (!run || run.status !== 'done' || equityDrawn === run.id) return;
  const water = resultBox.querySelector('[data-run-underwater]');
  if (!water) return;
  equityDrawn = run.id;
  // Created in the visible panel and filled a frame later, once the chart has its size:
  // fitted while hidden (no width) the curve would be squeezed to one edge.
  const chart = document.createElement('equity-chart');
  chart.dataset.runEquity = '';
  water.before(chart);
  const series = equitySeries(run, strategyName(run.strategy));
  requestAnimationFrame(() => {
    if (!chart.isConnected) return;
    chart.setSeries([series]);
    renderUnderwater(water, series.points, chart);
  });
}

async function renderResult(run) {
  setStatus(run);
  equityDrawn = null;

  if (run.status === 'failed') {
    tabList.hidden = true;
    resultBox.replaceChildren(
      h(
        'p',
        { class: 'banner banner-danger', role: 'alert' },
        `${t('backtest.status_failed')}: ${run.error ?? ''}`,
      ),
      h('p', { class: 'muted text-sm bt-after' }, t('backtest.failed_hint')),
    );
    return;
  }
  if (run.status !== 'done') {
    tabList.hidden = true;
    resultBox.replaceChildren(progressView(run));
    return;
  }

  const wf = Boolean(run.windows?.length);
  tabs.find((tab) => tab.dataset.tab === 'wf').hidden = !wf;
  tabs.find((tab) => tab.dataset.tab === 'trades').textContent =
    `${t('backtest.trades')} (${run.trade_count})`;
  tabList.hidden = false;

  const summary = panel(
    'summary',
    run.mode === 'walk_forward'
      ? h('p', { class: 'banner banner-info' }, t('backtest.oos_note'))
      : null,
    gateView(run),
    metricTiles(run.metrics),
    h(
      'div',
      { class: 'bt-columns' },
      h(
        'section',
        { class: 'bt-sub' },
        h('h3', { class: 'bt-section-title' }, t('backtest.more_figures')),
        statsView(run),
      ),
      h(
        'section',
        { class: 'bt-sub' },
        h('h3', { class: 'bt-section-title' }, t('backtest.run_settings')),
        settingsView(run),
      ),
    ),
  );

  const equity = panel(
    'equity',
    h(
      'div',
      { class: 'bt-chart' },
      h('div', { class: 'underwater', dataset: { runUnderwater: '' }, hidden: true }),
    ),
  );

  const tradesHost = h('div', { 'aria-busy': 'true' }, h('span', { class: 'skeleton' }));
  const parts = [summary, equity, panel('trades', tradesHost)];
  if (wf) {
    parts.push(
      panel(
        'wf',
        h('p', { class: 'muted text-sm bt-after' }, t('backtest.wf_hint')),
        windowsTable(run.windows),
      ),
    );
  }
  resultBox.replaceChildren(...parts);
  selectTab(activeTab);

  try {
    const page = await api.get(`/backtests/${run.id}/trades`, { query: { limit: 1000 } });
    if (current?.id !== run.id) return;
    tradesHost.removeAttribute('aria-busy');
    tradesHost.replaceChildren(
      page.items.length
        ? tradesTable(page.items)
        : h('p', { class: 'empty-state' }, t('backtest.no_trades')),
      page.total > page.items.length
        ? h(
            'p',
            { class: 'muted text-xs' },
            t('backtest.trades_capped', { shown: page.items.length, total: page.total }),
          )
        : '',
    );
  } catch {
    tradesHost.removeAttribute('aria-busy');
    tradesHost.replaceChildren(
      h(
        'div',
        { class: 'banner banner-danger bt-retry', role: 'alert' },
        h('span', {}, t('table.error')),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => renderResult(run) },
          t('common.retry'),
        ),
      ),
    );
  }
}

async function showRun(id, retries = 0) {
  clearTimeout(pollTimer);
  const url = new URL(location.href);
  url.searchParams.set('run', id);
  window.history.replaceState(null, '', url);
  try {
    const run = await api.get(`/backtests/${id}`);
    const finishedNow = current?.id === id && current.status !== 'done' && run.status === 'done';
    if (current?.id !== id || current.status !== run.status) {
      $('[data-live]').textContent =
        `${strategyName(run.strategy)}: ${t(`backtest.status_${run.status}`)}`;
    }
    current = run;
    await renderResult(run);
    if (run.status === 'queued' || run.status === 'running') {
      pollTimer = setTimeout(() => showRun(id), POLL_MS);
    } else if (finishedNow) {
      loadHistory();
      toast(`${strategyName(run.strategy)} · ${t(`backtest.status_${run.status}`)}`, {
        type: 'success',
      });
    }
  } catch (err) {
    // A busy server (a long run loading data) or a dropped connection: keep waiting a while
    // instead of abandoning a run that is still going.
    const transient = err.code === 'TIMEOUT' || err.code === 'NETWORK_ERROR';
    if (transient && retries < MAX_POLL_RETRIES) {
      pollTimer = setTimeout(() => showRun(id, retries + 1), POLL_MS * 2);
      return;
    }
    tabList.hidden = true;
    resultBox.replaceChildren(
      h(
        'div',
        { class: 'banner banner-danger bt-retry', role: 'alert' },
        h('span', {}, err.message || t('common.error_generic')),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => showRun(id) },
          t('common.retry'),
        ),
      ),
    );
  }
}

// --- Reuse a run's settings in the form ------------------------------------------------------

function applyRun(run) {
  const el = form.elements;
  const c = run.config ?? {};
  if (strategies.some((s) => s.name === run.strategy)) strategySelect.value = run.strategy;
  renderParams();
  setMode(run.mode === 'walk_forward' ? 'walk_forward' : 'single');
  el.start.value = run.start.slice(0, 10);
  el.end.value = run.end.slice(0, 10);
  if (!isNil(c.risk_percent)) el.risk.value = String(c.risk_percent);
  if (c.exit_mode) el.exit_mode.value = c.exit_mode;
  if (!isNil(c.initial_balance)) el.initial_balance.value = String(c.initial_balance);
  for (const name of COSTS) if (!isNil(run.costs?.[name])) el[name].value = String(run.costs[name]);
  // The stored lock is resolved: pip levels, the strategy's own R levels, or none.
  if (c.lock_unit === 'pips' && c.lock_levels?.length) {
    el.profit_lock.value = 'pips';
    const [[t1, a1], second] = c.lock_levels;
    el.lock_trigger_pips.value = String(t1);
    el.lock_pips.value = String(a1);
    el.lock2_on.checked = Boolean(second);
    if (second) {
      el.lock2_trigger_pips.value = String(second[0]);
      el.lock2_pips.value = String(second[1]);
    }
    el.lock_trail.checked = Boolean(c.lock_trail);
  } else {
    el.profit_lock.value = c.lock_levels?.length ? 'strategy' : 'off';
  }
  for (const [key, value] of Object.entries(run.params ?? {})) {
    const input = paramsBox.querySelector(`[name="${CSS.escape(key)}"]`);
    if (input) input.value = String(value);
  }
  for (const [key, values] of Object.entries(run.grid?.values ?? {})) {
    const input = paramsBox.querySelector(`[name="${CSS.escape(key)}"]`);
    if (input) input.value = [].concat(values).join(', ');
  }
  if (run.grid) {
    el.train_months.value = String(run.grid.train_months);
    el.test_months.value = String(run.grid.test_months);
  }
  updateLock();
  updateCombos();
  updateCostsSummary();
  setConfigOpen(true);
  showFormError(null);
  strategySelect.focus();
  toast(t('backtest.reused'), { type: 'success' });
}

// --- Config panel: collapsible on phones, costs summary --------------------------------------

const config = $('[data-config]');
const toggle = $('[data-config-toggle]');

function setConfigOpen(open) {
  config.dataset.collapsed = String(!open);
  toggle.setAttribute('aria-expanded', String(open));
  const label = toggle.querySelector('[data-toggle-text]');
  label.dataset.i18n = open ? 'backtest.hide_setup' : 'backtest.show_setup';
  label.textContent = t(label.dataset.i18n);
}

function updateCostsSummary() {
  const el = form.elements;
  $('[data-costs-summary]').replaceChildren(
    ...bidiText(
      t('backtest.costs_value', {
        spread: el.spread_normal.value || '—',
        wide: el.spread_wide.value || '—',
        commission: `$${el.commission_per_lot.value || '—'}`,
        slippage: el.max_slippage.value || '—',
      }),
    ),
  );
}

// --- History & compare ---------------------------------------------------------------------

function toggleSelected(id, checked, input) {
  if (checked && selected.size >= MAX_COMPARE) {
    input.checked = false;
    toast(t('backtest.compare_hint'), { type: 'warning' });
    return;
  }
  if (checked) selected.add(id);
  else selected.delete(id);
  compareBtn.disabled = selected.size < 2;
}

function renderHistory() {
  historyTable.columns = [
    {
      key: 'select',
      label: '',
      render: (r) =>
        h('input', {
          type: 'checkbox',
          'aria-label': t('backtest.select_run', {
            name: `${strategyName(r.strategy)} ${r.created_at.slice(0, 16)}`,
          }),
          checked: selected.has(r.id),
          disabled: r.status !== 'done',
          onClick: (e) => e.stopPropagation(),
          onChange: (e) => toggleSelected(r.id, e.target.checked, e.target),
        }),
    },
    {
      key: 'created_at',
      labelKey: 'backtest.h_date',
      sortable: true,
      render: (r) => formatDateTime(r.created_at),
    },
    {
      key: 'strategy',
      labelKey: 'backtest.strategy',
      sortable: true,
      render: (r) => strategyName(r.strategy),
    },
    {
      key: 'mode',
      labelKey: 'backtest.mode',
      render: (r) => t(r.mode === 'walk_forward' ? 'backtest.mode_wf' : 'backtest.mode_single'),
    },
    {
      key: 'period',
      labelKey: 'backtest.h_period',
      render: (r) => h('span', { class: 'num' }, period(r)),
    },
    {
      key: 'trades',
      labelKey: 'backtest.m_trades',
      align: 'end',
      sortValue: (r) => r.metrics?.trades,
      render: (r) => h('span', { class: 'num' }, r.metrics ? String(r.metrics.trades) : '—'),
    },
    {
      key: 'pf',
      labelKey: 'backtest.m_profit_factor',
      align: 'end',
      sortable: true,
      sortValue: (r) => r.metrics?.profit_factor,
      render: (r) =>
        h(
          'span',
          { class: 'num' },
          isNil(r.metrics?.profit_factor) ? '—' : formatNumber(r.metrics.profit_factor),
        ),
    },
    { key: 'status', labelKey: 'gallery.col_status', render: (r) => statusBadge(r.status) },
  ];
  historyTable.rows = historyRows;
}

async function loadHistory() {
  try {
    historyRows = await api.get('/backtests', { query: { limit: 50 } });
    renderHistory();
  } catch {
    historyTable.state = 'error';
  }
}

async function compare() {
  const ids = [...selected];
  const runs = await Promise.all(ids.map((id) => api.get(`/backtests/${id}`)));
  const label = (r, i) => `${i + 1}. ${strategyName(r.strategy)}`;
  compareCard.hidden = false;
  $('[data-compare-chart]').setSeries(runs.map((r, i) => equitySeries(r, label(r, i))));

  const rows = [
    ['backtest.h_period', (r) => period(r)],
    ['backtest.lock', lockOf],
    ['backtest.m_trades', (r) => formatNumber(r.metrics.trades, { digits: 0 })],
    ['backtest.m_win_rate', (r) => formatPercent(r.metrics.win_rate)],
    [
      'backtest.m_profit_factor',
      (r) => (isNil(r.metrics.profit_factor) ? '—' : formatNumber(r.metrics.profit_factor)),
    ],
    ['backtest.m_avg_r', (r) => formatR(r.metrics.avg_r)],
    ['backtest.m_net_profit', (r) => formatMoney(r.metrics.net_profit, { sign: true })],
    ['backtest.m_max_dd', (r) => `${formatNumber(r.metrics.max_drawdown_pct, { digits: 1 })}%`],
    ['backtest.m_streak', (r) => formatNumber(r.metrics.longest_losing_streak, { digits: 0 })],
    [
      'backtest.eligibility',
      (r) => t(r.eligibility?.passed ? 'backtest.eligible' : 'backtest.not_eligible'),
    ],
  ];
  $('[data-compare-table]').replaceChildren(
    h(
      'table',
      { class: 'table' },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', { scope: 'col' }, ''),
          runs.map((r, i) => h('th', { scope: 'col' }, label(r, i))),
        ),
      ),
      h(
        'tbody',
        {},
        rows.map(([key, fn]) =>
          h(
            'tr',
            {},
            h('th', { scope: 'row' }, t(key)),
            runs.map((r) => h('td', { class: 'num' }, fn(r))),
          ),
        ),
      ),
    ),
  );
  compareCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// --- Init --------------------------------------------------------------------------------------

async function init() {
  const today = new Date();
  form.elements.end.value = isoDate(today);
  form.elements.start.value = isoDate(
    new Date(today.getFullYear() - 2, today.getMonth(), today.getDate()),
  );

  const [list, settings] = await Promise.all([
    api.get('/strategies'),
    api.get('/settings').catch(() => null), // the profit lock defaults to the settings page's
  ]);
  strategies = list;
  strategySelect.replaceChildren(
    ...strategies.map((s) =>
      h('option', { value: s.name }, `${strategyName(s.name)} (${s.timeframe})`),
    ),
  );
  if (settings) {
    const el = form.elements;
    el.profit_lock.value = settings.profit_lock_mode;
    el.lock_trigger_pips.value = String(settings.profit_lock_trigger_pips);
    el.lock_pips.value = String(settings.profit_lock_pips);
    el.lock2_on.checked = settings.profit_lock2_trigger_pips !== null;
    if (el.lock2_on.checked) {
      el.lock2_trigger_pips.value = String(settings.profit_lock2_trigger_pips);
      el.lock2_pips.value = String(settings.profit_lock2_pips);
    }
    el.lock_trail.checked = settings.profit_lock_trail;
  }
  for (const name of [
    'profit_lock',
    'lock_trigger_pips',
    'lock_pips',
    'lock2_on',
    'lock2_trigger_pips',
    'lock2_pips',
    'lock_trail',
  ]) {
    form.elements[name].addEventListener('input', updateLock);
    form.elements[name].addEventListener('change', updateLock);
  }
  renderParams();

  strategySelect.addEventListener('change', renderParams);
  document.querySelector('[data-mode]').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-value]');
    if (b) setMode(b.dataset.value);
  });
  form.addEventListener('submit', submit);
  for (const name of COSTS) form.elements[name].addEventListener('input', updateCostsSummary);
  updateCostsSummary();
  $('[data-reuse]').addEventListener('click', () => current && applyRun(current));
  toggle.addEventListener('click', () =>
    setConfigOpen(toggle.getAttribute('aria-expanded') !== 'true'),
  );
  historyTable.addEventListener('row-select', (e) => showRun(e.detail.id));
  compareBtn.addEventListener('click', compare);
  document.addEventListener('languagechange', () => {
    for (const opt of strategySelect.options)
      opt.textContent = `${strategyName(opt.value)} (${strategies.find((s) => s.name === opt.value)?.timeframe})`;
    updateCombos();
    updateLock();
    updateCostsSummary();
    setConfigOpen(toggle.getAttribute('aria-expanded') === 'true');
    renderHistory();
    if (current) renderResult(current);
  });

  historyTable.state = 'loading';
  await loadHistory();
  const fromUrl = new URLSearchParams(location.search).get('run');
  if (fromUrl) {
    if (phone.matches) setConfigOpen(false); // opened to read a run: results first
    showRun(fromUrl);
  }
}

init().catch((err) => {
  resultBox.replaceChildren(
    h(
      'div',
      { class: 'banner banner-danger bt-retry', role: 'alert' },
      h('span', {}, err.message || t('common.error_generic')),
      h(
        'button',
        { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => location.reload() },
        t('common.retry'),
      ),
    ),
  );
});
