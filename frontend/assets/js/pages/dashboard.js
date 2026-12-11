// Dashboard (P4-T14): chart, market status, account tiles, active signals and open trades,
// all kept live by the WebSocket (a new signal shows on the chart and the list on arrival).
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h, icon } from '../core/dom.js';
import {
  formatMoney,
  formatNumber,
  formatPrice,
  formatRelative,
  formatTime,
} from '../core/format.js';
import { t } from '../core/i18n.js';
import { tradeResult } from '../core/pnl.js';
import { load, save } from '../core/storage.js';
import { store } from '../core/store.js';
import {
  bidiText,
  directionLabel,
  money,
  setBanner,
  setModeBanner,
  strategyName,
} from '../core/ui.js';

const { socket } = await boot();
const { toast } = await import('../components/app-toast.js');

const $ = (sel) => document.querySelector(sel);
const chart = $('price-chart');
const marketBox = $('[data-market]');
const signalsBox = $('[data-signals]');
const tradesTable = $('[data-trades]');
const tile = (name) => $(`[data-tile="${name}"]`);

const MAX_CARDS = 4;

// The chart opens on the timeframe chosen last time (M1…D1).
const savedTf = load('dashboard_tf');
if (savedTf && savedTf !== chart.timeframe) chart.setTimeframe(savedTf);
chart.addEventListener('timeframe-change', (e) => save('dashboard_tf', e.detail.timeframe));
let market = null;
let account = null;
let signals = [];
let recent = [];
let trades = [];
let lastTick = null;
const pnlCells = new Map(); // trade id → the <span> showing its live P/L

// --- Market status ------------------------------------------------------------------------

const TREND_ICON = { up: 'arrow-up', down: 'arrow-down', range: 'dot' };
const TREND_CLASS = { up: 'text-buy', down: 'text-sell', range: 'muted' };

function trendLabel(value) {
  if (!value) return '—';
  return h(
    'span',
    { class: `direction-label ${TREND_CLASS[value]}` },
    icon(TREND_ICON[value]),
    t(`dashboard.trend_${value}`),
  );
}

function row(label, value) {
  return [h('dt', {}, label), h('dd', {}, value)];
}

function renderMarket() {
  if (!market) return;
  const m = market;
  const price = lastTick?.price ?? m.last_price;
  const event = m.next_event
    ? `${m.next_event.title} (${m.next_event.country}) · ${formatRelative(m.next_event.time)}`
    : t('common.none');
  marketBox.removeAttribute('aria-busy');
  chart.setLevels(m.watch?.levels ?? []);
  const win = m.watch?.window;
  const watchRow = win
    ? row(t('dashboard.watch_window'), `${formatTime(win.from)}–${formatTime(win.to)}`)
    : [];
  const levelRows = (m.watch?.levels ?? []).flatMap((lv) =>
    row(t(`chart.${lv.kind}`), h('span', { class: 'num' }, formatPrice(lv.price))),
  );
  marketBox.replaceChildren(
    ...watchRow,
    ...levelRows,
    ...row(
      t('dashboard.last_price'),
      h('span', { class: 'num', 'data-last-price': '' }, formatPrice(price)),
    ),
    ...row(
      t('dashboard.session'),
      m.market_open ? t(`session.${m.session}`) : t('dashboard.market_closed'),
    ),
    ...Object.entries(m.trend).flatMap(([tf, v]) =>
      row(`${t('dashboard.trend')} ${tf}`, trendLabel(v)),
    ),
    ...row(
      t('dashboard.volatility'),
      m.volatility?.atr_h1 === null || m.volatility?.atr_h1 === undefined
        ? '—'
        : `${formatNumber(m.volatility.atr_h1)} · ${t(`dashboard.vol_${m.volatility.level}`)}`,
    ),
    ...row(t('dashboard.spread'), h('span', { class: 'num' }, formatNumber(m.spread))),
    ...row(t('dashboard.next_event'), event),
    ...row(t('dashboard.macro'), macroValue(m)),
    ...row(t('dashboard.sentiment'), sentimentValue(m.sentiment)),
  );
  setBanner($('[data-stale-banner]'), m.data_stale ? t('dashboard.stale_banner') : null);
}

/** Macro score with its parts (P6-T05); informational unless the filter is switched on. */
function macroValue(m) {
  const parts = m.macro ?? {};
  // Each signed number is its own LTR island, so "+0.31" never reads "0.31+" in Arabic.
  const part = (key, value) =>
    value === null || value === undefined
      ? null
      : h(
          'span',
          { class: 'macro-part' },
          `${t(key)} `,
          h('span', { class: 'num' }, formatNumber(value, { sign: true })),
        );
  const bits = [
    part('dashboard.macro_dollar', parts.dollar),
    part('dashboard.macro_real', parts.real_yield),
  ].filter(Boolean);
  return h(
    'span',
    { class: 'macro' },
    h('span', { class: 'num' }, formatNumber(m.macro_score, { sign: true })),
    bits.length ? h('span', { class: 'muted text-xs macro-parts' }, bits) : null,
  );
}

/** News sentiment of the last 24 h (P6-T02); needs the AI key. */
function sentimentValue(s) {
  if (!s) return h('span', { class: 'muted' }, t('dashboard.sentiment_off'));
  const tone = s.label === 'bullish' ? 'text-buy' : s.label === 'bearish' ? 'text-sell' : 'muted';
  return h(
    'span',
    { title: s.headlines?.map((x) => x.title).join('\n') ?? '' },
    h('span', { class: tone }, t(`dashboard.sentiment_${s.label}`)),
    h(
      'span',
      { class: 'muted text-xs macro-parts' },
      h('span', { class: 'num' }, formatNumber(s.score, { sign: true })),
      h('span', {}, t('dashboard.sentiment_count', { count: s.count })),
    ),
  );
}

// --- Daily report (P6-T04) ----------------------------------------------------------------

const reportBox = $('[data-report]');
const reportButton = $('[data-report-generate]');

function renderReport(r) {
  if (!r) {
    reportBox.replaceChildren(h('p', { class: 'muted' }, t('report.none')));
    return;
  }
  reportBox.replaceChildren(
    h(
      'p',
      { class: 'muted text-xs' },
      `${r.day} · ${t(r.source === 'ai' ? 'report.source_ai' : 'report.source_template')}`,
    ),
    h('p', { class: 'report-text', 'data-report-text': '' }, bidiText(r.text)),
  );
}

async function loadReport() {
  try {
    renderReport((await api.get('/reports/daily', { query: { limit: 1 } })).items[0]);
  } catch {
    reportBox.replaceChildren(h('p', { class: 'muted' }, t('common.error_generic')));
  }
}

reportButton.hidden = store.get('user')?.role !== 'admin';
reportButton.addEventListener('click', async () => {
  reportButton.disabled = true;
  try {
    renderReport(await api.post('/reports/daily'));
  } catch {
    toast(t('common.error_generic'), { type: 'error' });
  } finally {
    reportButton.disabled = false;
  }
});

async function loadMarket() {
  try {
    market = await api.get('/market/status');
    renderMarket();
  } catch {
    marketBox.removeAttribute('aria-busy');
    marketBox.replaceChildren(h('dd', { class: 'muted' }, t('common.error_generic')));
  }
}

// --- Account tiles ------------------------------------------------------------------------

// Paper until the execution worker is connected to a broker; then the tiles show that account.
function renderMode(a) {
  setModeBanner($('[data-mode-banner]'), a.mode, a.broker_account);
}

/** Funded-account limits as the execution worker measured them (app.risk.prop). */
function renderProp(p) {
  $('[data-prop]').hidden = !p;
  if (!p) return;
  const loss = (name, used, limit, cap) => {
    tile(name).setAttribute('value', formatMoney(used));
    tile(name).setAttribute('tone', used > 0 ? 'negative' : '');
    tile(name).setAttribute(
      'hint',
      t('dashboard.prop_limit_hint', { limit: formatMoney(limit), cap: formatMoney(cap) }),
    );
  };
  loss('prop-daily', p.daily_loss, p.daily_limit, p.daily_cap);
  loss('prop-total', p.total_loss, p.total_limit, p.total_cap);
  const profit = tile('prop-profit');
  profit.setAttribute('value', formatMoney(p.profit, { sign: true }));
  profit.setAttribute('tone', p.profit >= 0 ? 'positive' : 'negative');
  profit.setAttribute(
    'hint',
    p.day_profit_cap !== null
      ? t('dashboard.prop_day_cap_hint', {
          used: formatMoney(p.day_profit, { sign: true }),
          cap: formatMoney(p.day_profit_cap),
        })
      : p.profit_target
        ? t('dashboard.prop_target_hint', { target: formatMoney(p.profit_target) })
        : t('dashboard.prop_no_target'),
  );
  const days = tile('prop-days');
  days.setAttribute(
    'value',
    p.min_trading_days ? `${p.trading_days} / ${p.min_trading_days}` : String(p.trading_days),
  );
  days.setAttribute(
    'hint',
    p.min_trading_days
      ? t('dashboard.prop_days_min', { min: p.min_trading_days })
      : t('dashboard.prop_days_hint'),
  );
}

function renderAccount() {
  if (!account) return;
  const a = account;
  renderMode(a);
  renderProp(a.prop);
  tile('balance').setAttribute('value', formatMoney(a.balance));
  tile('balance').setAttribute('hint', t('dashboard.equity', { value: formatMoney(a.equity) }));
  const today = tile('today');
  today.setAttribute('value', formatMoney(a.realized_today, { sign: true }));
  today.setAttribute('tone', a.realized_today >= 0 ? 'positive' : 'negative');
  tile('daily').setAttribute('value', formatMoney(a.daily.remaining));
  tile('daily').setAttribute(
    'hint',
    t('dashboard.of_limit', { limit: formatMoney(a.daily.limit) }),
  );
  tile('open').setAttribute('value', `${a.open_positions} / ${a.max_open_trades}`);
  tile('open').setAttribute(
    'hint',
    t('dashboard.open_positions', { count: a.open_positions, max: a.max_open_trades }),
  );
}

async function loadAccount() {
  try {
    account = await api.get('/account');
    renderAccount();
  } catch {
    // Tiles keep their last values; the next refresh retries.
  }
}

// --- Signals ------------------------------------------------------------------------------

function renderSignals() {
  const active = signals.filter((s) => s.status === 'active');
  if (!active.length) {
    signalsBox.replaceChildren(
      h('p', { class: 'empty-state dash-signals-empty' }, t('dashboard.no_active_signals')),
    );
  } else {
    signalsBox.replaceChildren(
      ...active.slice(0, MAX_CARDS).map((s) => {
        const card = document.createElement('signal-card');
        card.setAttribute('interactive', '');
        card.signal = s;
        return card;
      }),
    );
  }
  // Markers for every recent signal (rejected and finished ones too): the chart shows what the
  // strategies decided, not only what is open now. Price lines follow the active one.
  chart.setSignals(recent.length ? recent : active);
}

async function loadSignals() {
  try {
    const [act, all] = await Promise.all([
      api.get('/signals', { query: { status: 'active', limit: 50 } }),
      api.get('/signals', { query: { limit: 100 } }),
    ]);
    signals = act.items;
    recent = all.items;
  } catch {
    signals = [];
  }
  renderSignals();
}

signalsBox.addEventListener('signal-select', (e) =>
  location.assign(`/signals.html?id=${encodeURIComponent(e.detail.id)}`),
);

// --- Open trades --------------------------------------------------------------------------

function pnlCell(trade) {
  const { pnl } = tradeResult(trade, lastTick);
  const cell = trade.entered ? money(pnl) : h('span', { class: 'muted' }, t('trades.waiting_fill'));
  pnlCells.set(trade.id, cell);
  return cell;
}

function updatePnl() {
  for (const trade of trades) {
    const cell = pnlCells.get(trade.id);
    if (!cell?.isConnected || !trade.entered) continue;
    const { pnl } = tradeResult(trade, lastTick);
    const fresh = money(pnl);
    cell.className = fresh.className;
    cell.textContent = fresh.textContent;
  }
}

tradesTable.setAttribute('empty-key', 'dashboard.no_open_trades');
tradesTable.columns = [
  {
    key: 'direction',
    labelKey: 'signals.col_direction',
    render: (r) => directionLabel(r.direction),
  },
  { key: 'strategy', labelKey: 'signals.col_strategy', render: (r) => strategyName(r.strategy) },
  {
    key: 'open_price',
    labelKey: 'trades.col_open',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, formatPrice(r.open_price)),
  },
  { key: 'pnl', labelKey: 'trades.col_pnl', align: 'end', render: pnlCell },
];

async function loadTrades() {
  tradesTable.state = trades.length ? 'ready' : 'loading';
  try {
    trades = (await api.get('/trades', { query: { state: 'open' } })).items;
    tradesTable.rows = trades;
  } catch {
    tradesTable.state = 'error';
  }
}
tradesTable.addEventListener('retry', loadTrades);

// --- Live updates -------------------------------------------------------------------------

store.subscribe(
  'killSwitch',
  (ks) => setBanner($('[data-kill-banner]'), ks?.active ? t('dashboard.killswitch_banner') : null),
  { immediate: true },
);

socket.on('price.tick', (tick) => {
  lastTick = tick;
  chart.applyTick(tick);
  const priceEl = marketBox.querySelector('[data-last-price]');
  if (priceEl) priceEl.textContent = formatPrice(tick.price);
  updatePnl();
});

socket.on('signal.created', (signal) => {
  if (signal.status !== 'active') return;
  recent = [signal, ...recent.filter((s) => s.id !== signal.id)];
  signals = [signal, ...signals.filter((s) => s.id !== signal.id)];
  renderSignals();
  toast(
    t('dashboard.new_signal', {
      direction: t(`direction.${signal.direction}`),
      tf: signal.timeframe,
    }),
    { type: 'info' },
  );
  loadAccount();
});

socket.on('signal.updated', (signal) => {
  signals = signals.map((s) => (s.id === signal.id ? signal : s));
  recent = recent.map((s) => (s.id === signal.id ? signal : s));
  renderSignals();
  if (signal.outcome && signal.outcome !== 'pending') {
    loadTrades();
    loadAccount();
  }
});

socket.on('report.daily', (r) => renderReport(r));

socket.on('trade.closed', () => {
  loadTrades();
  loadAccount();
});

document.addEventListener('languagechange', () => {
  renderMarket();
  renderAccount();
});

await Promise.all([loadMarket(), loadAccount(), loadSignals(), loadTrades(), loadReport()]);
setInterval(loadMarket, 60000);
setInterval(loadAccount, 30000);
