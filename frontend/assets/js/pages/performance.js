// Performance (P4-T17, redesign v2): KPI strip, equity curve with its underwater (drawdown)
// chart, monthly-returns heatmap (years × months), and strategies with live vs backtest side by
// side — the paper account, or the broker account's real trades once connected. GET /performance.
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import {
  formatMoney,
  formatMonth,
  formatNumber,
  formatPercent,
  formatR,
  zonedDayStart,
} from '../core/format.js';
import { t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { bidiText, money, setModeBanner, strategyName } from '../core/ui.js';
import { fullDay, renderUnderwater } from './underwater.js';

const { socket } = await boot();

const $ = (sel) => document.querySelector(sel);
const tile = (name) => $(`[data-tile="${name}"]`);
const body = $('[data-body]');
const equityChart = $('[data-equity]');
const underwater = $('[data-underwater]');
const customForm = $('[data-custom]');
const params = new URLSearchParams(location.search);
let range = params.get('range') ?? 'all';
let custom = { from: params.get('from') ?? '', to: params.get('to') ?? '' };
let data = null;
let loading = null;

const isNil = (v) => v === null || v === undefined;
const pct = (v, digits = 2) => (isNil(v) ? '—' : formatPercent(v / 100, { digits }));
const signedPct = (v) => (isNil(v) ? '—' : formatPercent(v / 100, { digits: 2, sign: true }));
const pf = (v) => (isNil(v) ? '—' : formatNumber(v));
const toneOf = (v) => (!v ? 'flat' : v > 0 ? 'gain' : 'loss');
const num = (text, cls = '') => h('span', { class: `num ${cls}`.trim() }, text);

// --- KPIs and breakdown ----------------------------------------------------------------------

function renderTiles(s) {
  const set = (name, value, extra = {}) => {
    const el = tile(name);
    el.setAttribute('value', value);
    for (const attr of ['tone', 'delta', 'hint']) {
      if (extra[attr]) el.setAttribute(attr, extra[attr]);
      else el.removeAttribute(attr);
    }
  };
  set('net', formatMoney(s.net_profit, { sign: true }), {
    tone: s.net_profit > 0 ? 'positive' : s.net_profit < 0 ? 'negative' : 'neutral',
    delta: signedPct(s.return_pct),
  });
  set('win_rate', formatPercent(s.win_rate, { digits: 1 }));
  set('profit_factor', pf(s.profit_factor));
  set('avg_r', formatR(s.avg_r), {
    tone: s.avg_r > 0 ? 'positive' : s.avg_r < 0 ? 'negative' : 'neutral',
  });
  set('max_dd', pct(s.max_drawdown_pct), {
    hint: t('performance.streak_hint', { n: s.longest_losing_streak }),
  });
  set('trades', String(s.trades));
}

function renderBreakdown(s) {
  const end = data.equity.at(-1)?.value ?? data.initial_balance;
  const rows = [
    ['performance.gross_profit', money(s.gross_profit)],
    ['performance.gross_loss', money(isNil(s.gross_loss) ? null : -s.gross_loss)],
    ['performance.best', money(s.best)],
    ['performance.worst', money(s.worst)],
    ['performance.return', num(signedPct(s.return_pct))],
    ['performance.streak', num(String(s.longest_losing_streak))],
    ['performance.start_balance', num(formatMoney(data.initial_balance))],
    ['performance.end_balance', num(formatMoney(end))],
  ];
  $('[data-breakdown]').replaceChildren(
    ...rows.flatMap(([key, value]) => [h('dt', {}, t(key)), h('dd', {}, value)]),
  );
  const ratio = s.win_rate ?? 0;
  $('[data-win-text]').textContent = formatPercent(s.win_rate, { digits: 1 });
  $('[data-win-fill]').style.setProperty('inline-size', `${Math.round(ratio * 100)}%`);
  const wins = Math.round(ratio * s.trades);
  $('[data-win-foot]').textContent = s.trades
    ? t('performance.win_foot', { wins, losses: s.trades - wins })
    : '';
}

/** What the numbers leave out: trades still without a P/L, and the account's trades that the
 * platform did not open. */
function renderNote() {
  const parts = [];
  if (data.unknown_pnl) parts.push(t('performance.unknown_pnl', { count: data.unknown_pnl }));
  if (data.outside_pnl) {
    parts.push(
      t('performance.outside_pnl', { amount: formatMoney(data.outside_pnl, { sign: true }) }),
    );
  }
  const note = $('[data-perf-note]');
  note.hidden = !parts.length;
  note.replaceChildren(...bidiText(parts.join(' ')));
}

// --- Equity + underwater ---------------------------------------------------------------------

function renderCurve(empty) {
  const emptyBox = $('[data-empty]');
  emptyBox.hidden = !empty;
  emptyBox.textContent = empty ? t('performance.no_trades') : '';
  $('[data-chart-box]').hidden = empty;
  const points = empty ? [] : data.equity;
  equityChart.setSeries(
    empty ? [] : [{ label: t(sourceKey('equity_series')), points: data.equity }],
  );
  renderUnderwater(underwater, points, equityChart);
  const span = $('[data-curve-range]');
  span.textContent =
    points.length > 1 ? `${fullDay(points[0].time)} – ${fullDay(points.at(-1).time)}` : '';
}

// --- Monthly heatmap: years × 12 months, tinted by sign and size, values always written -------

function monthName(index) {
  return formatMonth(Date.UTC(2024, index, 15), { timeZone: 'UTC' });
}

function heatCell(tag, { net, ret, trades, winRate, scale, label }) {
  if (isNil(net)) {
    return h(
      tag,
      { class: 'hm-cell', dataset: { tone: 'none' } },
      h('span', { class: 'muted' }, '—'),
    );
  }
  const tone = toneOf(net);
  const cell = h(
    tag,
    {
      class: 'hm-cell',
      dataset: { tone },
      title: `${label}: ${t('performance.cell_detail', {
        trades,
        win: formatPercent(winRate, { digits: 0 }),
      })}`,
    },
    h('span', { class: 'hm-ret num' }, signedPct(ret)),
    h('span', { class: 'hm-net num' }, formatMoney(net, { sign: true })),
    h(
      'span',
      { class: 'visually-hidden' },
      ` (${t(`performance.${tone}`)}, ${t('performance.cell_detail', {
        trades,
        win: formatPercent(winRate, { digits: 0 }),
      })})`,
    ),
  );
  cell.style.setProperty('--i', String(Math.min(1, Math.abs(ret ?? 0) / scale).toFixed(3)));
  return cell;
}

function renderHeatmap() {
  const box = $('[data-monthly]');
  const months = data.monthly;
  if (!months.length) {
    box.replaceChildren(h('p', { class: 'empty-state' }, t('performance.no_trades')));
    return;
  }
  const byKey = new Map(months.map((m) => [m.month, m]));
  const years = [...new Set(months.map((m) => Number(m.month.slice(0, 4))))].sort((a, b) => b - a);
  const scale = Math.max(...months.map((m) => Math.abs(m.return_pct ?? 0)), 0.01);

  // A year's return is on its opening equity (the range's balance plus the earlier months).
  const opening = new Map();
  let equity = data.initial_balance;
  for (const m of months) {
    const y = Number(m.month.slice(0, 4));
    if (!opening.has(y)) opening.set(y, equity);
    equity += m.net;
  }
  const yearScale = Math.max(
    ...years.map((y) => {
      const net = months.filter((m) => m.month.startsWith(`${y}-`)).reduce((a, m) => a + m.net, 0);
      return Math.abs(opening.get(y) ? (net / opening.get(y)) * 100 : 0);
    }),
    0.01,
  );

  const names = Array.from({ length: 12 }, (_, i) => monthName(i));
  box.replaceChildren(
    h(
      'table',
      { class: 'table hm-table' },
      h('caption', { class: 'visually-hidden' }, t('performance.heatmap')),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', { scope: 'col' }, t('performance.year')),
          names.map((n) => h('th', { scope: 'col' }, n)),
          h('th', { scope: 'col', class: 'hm-total-head' }, t('performance.year_total')),
        ),
      ),
      h(
        'tbody',
        {},
        years.map((y) => {
          const items = months.filter((m) => m.month.startsWith(`${y}-`));
          const net = Math.round(items.reduce((a, m) => a + m.net, 0) * 100) / 100;
          const trades = items.reduce((a, m) => a + m.trades, 0);
          const wins = items.reduce((a, m) => a + (m.win_rate ?? 0) * m.trades, 0);
          const open = opening.get(y);
          return h(
            'tr',
            {},
            h('th', { scope: 'row' }, num(String(y))),
            names.map((name, i) => {
              const m = byKey.get(`${y}-${String(i + 1).padStart(2, '0')}`);
              return heatCell('td', {
                net: m?.net,
                ret: m?.return_pct,
                trades: m?.trades,
                winRate: m?.win_rate,
                scale,
                label: `${name} ${y}`,
              });
            }),
            heatCell('td', {
              net,
              ret: open ? (net / open) * 100 : null,
              trades,
              winRate: trades ? wins / trades : null,
              scale: yearScale,
              label: `${t('performance.year_total')} ${y}`,
            }),
          );
        }),
      ),
    ),
  );
  box.querySelectorAll('tbody tr').forEach((tr) => tr.lastElementChild.classList.add('hm-total'));
}

// --- Strategies: live row + backtest row, inline bars ----------------------------------------

function sourceKey(kind) {
  const paper = data?.mode === 'paper' || !data?.mode;
  if (kind === 'equity_series') return paper ? 'performance.equity_series' : 'performance.c_broker';
  return paper ? 'performance.c_live' : 'performance.c_broker';
}

function bar(value, max, tone = '') {
  const el = h('span', { class: 'sb-bar', 'aria-hidden': 'true', dataset: { tone } });
  el.style.setProperty('--v', String(max > 0 ? Math.min(1, Math.abs(value ?? 0) / max) : 0));
  return el;
}

function metric(text, value, max, tone = '') {
  return h('div', { class: 'sb-metric' }, h('span', { class: 'num' }, text), bar(value, max, tone));
}

function renderStrategies() {
  const rows = data.comparison?.length
    ? data.comparison
    : data.by_strategy.map((s) => ({ strategy: s.strategy, live: s, backtest: null }));
  const box = $('[data-by-strategy]');
  $('[data-strategy-hint]').textContent = t(
    data.mode === 'paper' ? 'performance.strategies_hint' : 'performance.strategies_hint_broker',
  );
  if (!rows.length) {
    box.replaceChildren(h('p', { class: 'empty-state' }, t('performance.no_trades')));
    return;
  }
  const all = rows.flatMap((r) => [r.live, r.backtest]).filter(Boolean);
  const max = (key) => Math.max(...all.map((m) => Math.abs(m[key] ?? 0)), 0);
  const maxTrades = max('trades');
  const maxPf = Math.max(max('profit_factor'), 2);
  const maxNet = Math.max(...rows.map((r) => Math.abs(r.live?.net ?? 0)), 0);
  const cols = 5;

  const liveRow = (r) => {
    const m = r.live;
    const source = h('td', { class: 'sb-source' }, t(sourceKey('row')));
    if (!m) {
      return [source, h('td', { class: 'muted', colspan: cols }, t('performance.no_trades'))];
    }
    return [
      source,
      h('td', {}, metric(String(m.trades), m.trades, maxTrades)),
      h(
        'td',
        {},
        h(
          'div',
          { class: 'sb-metric' },
          money(m.net),
          bar(m.net, maxNet, m.net > 0 ? 'gain' : m.net < 0 ? 'loss' : ''),
        ),
      ),
      h('td', {}, metric(formatPercent(m.win_rate, { digits: 1 }), m.win_rate, 1)),
      h('td', {}, metric(pf(m.profit_factor), m.profit_factor, maxPf)),
      h(
        'td',
        {},
        h(
          'span',
          { class: `num ${m.avg_r > 0 ? 'pnl-pos' : m.avg_r < 0 ? 'pnl-neg' : ''}` },
          formatR(m.avg_r),
        ),
      ),
    ];
  };

  const backtestRow = (r) => {
    const b = r.backtest;
    const source = h(
      'td',
      { class: 'sb-source' },
      b
        ? h(
            'a',
            { href: `/backtest.html?run=${encodeURIComponent(b.run_id)}`, class: 'link-btn' },
            t('performance.c_backtest'),
          )
        : t('performance.c_backtest'),
      b
        ? h(
            'span',
            { class: 'sb-mode muted' },
            t(b.mode === 'walk_forward' ? 'backtest.mode_wf' : 'backtest.mode_single'),
          )
        : null,
    );
    if (!b)
      return [source, h('td', { class: 'muted', colspan: cols }, t('performance.no_backtest'))];
    return [
      source,
      h('td', {}, metric(isNil(b.trades) ? '—' : String(b.trades), b.trades, maxTrades, 'bt')),
      h('td', { class: 'muted' }, h('span', { title: t('performance.bt_no_net') }, '—')),
      h('td', {}, metric(formatPercent(b.win_rate, { digits: 1 }), b.win_rate, 1, 'bt')),
      h('td', {}, metric(pf(b.profit_factor), b.profit_factor, maxPf, 'bt')),
      h(
        'td',
        {},
        h(
          'span',
          { class: `num ${b.avg_r > 0 ? 'pnl-pos' : b.avg_r < 0 ? 'pnl-neg' : ''}` },
          formatR(b.avg_r),
        ),
      ),
    ];
  };

  box.replaceChildren(
    h(
      'table',
      { class: 'table sb-table' },
      h('caption', { class: 'visually-hidden' }, t('performance.by_strategy')),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', { scope: 'col' }, t('signals.col_strategy')),
          h('th', { scope: 'col' }, t('performance.source')),
          h('th', { scope: 'col' }, t('performance.trades')),
          h('th', { scope: 'col' }, t('performance.net')),
          h('th', { scope: 'col' }, t('performance.win_rate')),
          h('th', { scope: 'col' }, t('performance.profit_factor')),
          h('th', { scope: 'col' }, t('performance.expectancy')),
        ),
      ),
      rows.map((r) =>
        h(
          'tbody',
          { class: 'sb-group' },
          h(
            'tr',
            { dataset: { source: 'live', strategy: r.strategy } },
            h('th', { scope: 'rowgroup', rowspan: 2 }, strategyName(r.strategy)),
            liveRow(r),
          ),
          h('tr', { dataset: { source: 'backtest', strategy: r.strategy } }, backtestRow(r)),
        ),
      ),
    ),
  );
}

// --- Load / render -------------------------------------------------------------------------

function render() {
  if (!data) return;
  setModeBanner($('[data-mode-banner]'), data.mode, data.account);
  const subtitle = $('[data-subtitle]');
  subtitle.removeAttribute('data-i18n'); // follows the account, not the static key
  subtitle.textContent = t(
    data.mode === 'paper' ? 'performance.subtitle' : 'performance.subtitle_broker',
  );
  renderTiles(data.summary);
  renderBreakdown(data.summary);
  renderNote();
  renderCurve(!data.summary.trades);
  renderHeatmap();
  renderStrategies();
}

function rangeQuery() {
  if (range === 'custom') {
    return {
      from: custom.from ? zonedDayStart(custom.from) : undefined,
      to: custom.to ? zonedDayStart(custom.to, { nextDay: true }) : undefined,
    };
  }
  if (range === 'all') return {};
  return { from: new Date(Date.now() - Number(range) * 86400000).toISOString() };
}

function showError(err) {
  const box = $('[data-error]');
  box.hidden = !err;
  if (err) $('[data-error-text]').textContent = err.message || t('performance.load_error');
}

async function load() {
  for (const b of document.querySelectorAll('[data-range] button'))
    b.setAttribute('aria-pressed', String(b.dataset.value === range));
  customForm.hidden = range !== 'custom';
  if (range === 'custom' && !custom.from) return; // waits for the dates
  body.setAttribute('aria-busy', 'true');
  const request = api.get('/performance', { query: rangeQuery() });
  loading = request;
  try {
    const result = await request;
    if (loading !== request) return; // a newer range replaced this one
    data = result;
    showError(null);
    body.hidden = false;
    render();
    $('[data-status]').textContent = t('performance.loaded', { count: data.summary.trades });
  } catch (err) {
    if (loading !== request) return;
    if (err.status === 403) {
      body.hidden = true;
      $('[data-forbidden]').hidden = false;
      return;
    }
    showError(err);
  } finally {
    if (loading === request) body.setAttribute('aria-busy', 'false');
  }
}

function setUrl() {
  const url = new URL(location.href);
  url.searchParams.set('range', range);
  for (const key of ['from', 'to']) {
    if (range === 'custom' && custom[key]) url.searchParams.set(key, custom[key]);
    else url.searchParams.delete(key);
  }
  history.replaceState(null, '', url);
}

for (const button of document.querySelectorAll('[data-range] button')) {
  button.addEventListener('click', () => {
    range = button.dataset.value;
    setUrl();
    load();
    if (range === 'custom') customForm.elements.from.focus();
  });
}

customForm.elements.from.value = custom.from;
customForm.elements.to.value = custom.to;
customForm.addEventListener('submit', (e) => {
  e.preventDefault();
  const from = customForm.elements.from.value;
  const to = customForm.elements.to.value;
  const error = $('[data-custom-error]');
  const bad = !from || (to && to < from);
  error.hidden = !bad;
  error.textContent = bad ? t(from ? 'backtest.invalid_dates' : 'performance.need_from') : '';
  customForm.elements.from.setAttribute('aria-invalid', String(!from));
  if (bad) return;
  custom = { from, to };
  setUrl();
  load();
});

$('[data-retry]').addEventListener('click', load);
$('[data-refresh]').addEventListener('click', load);
document.addEventListener('languagechange', render);

// A closed trade changes every figure: reload (once, even if several close together).
let reloadTimer = null;
socket?.on('trade.closed', () => {
  clearTimeout(reloadTimer);
  reloadTimer = setTimeout(load, 800);
});

if (store.get('user')?.role && store.get('user').role !== 'admin') {
  body.hidden = true;
  $('[data-forbidden]').hidden = false;
  body.setAttribute('aria-busy', 'false');
} else {
  await load();
}
