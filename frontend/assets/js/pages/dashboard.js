// Dashboard as a trading desk (UI v2): market pulse, the chart beside the next action and the
// risk room left today, the trading sessions, then a dock with open trades / active signals /
// the daily report. Everything stays live over the WebSocket (ticks, signals, trades, report).
import { refreshAccount } from '../core/account.js';
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h, icon } from '../core/dom.js';
import {
  formatMoney,
  formatNumber,
  formatPercent,
  formatPrice,
  formatRelative,
  formatUtcHour,
  getFormatTimeZone,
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
const isAdmin = store.get('user')?.role === 'admin';
// /account and /trades are admin-only on the server: other users never see those parts.
for (const el of document.querySelectorAll('[data-admin-only]')) el.hidden = !isAdmin;

const chart = $('price-chart');
$('[data-chart-title]').textContent = t('chart.label', { symbol: t('app.symbol') });
const pulseBox = $('[data-market]');
const nextBox = $('[data-next]');
const signalsTable = $('[data-signals]');
const tradesTable = $('[data-trades]');

// The chart opens on the timeframe chosen last time (M1…D1).
const savedTf = load('dashboard_tf');
if (savedTf && savedTf !== chart.timeframe) chart.setTimeframe(savedTf);
chart.addEventListener('timeframe-change', (e) => save('dashboard_tf', e.detail.timeframe));

let market = null;
let marketFailed = false;
let signals = [];
let signalsState = 'loading'; // loading | ready | error
let recent = [];
let trades = [];
let lastTick = null;
const pnlCells = new Map(); // trade id → the <span> showing its live P/L

const num = (text) => h('span', { class: 'num' }, text);

/** "in 1h 52m" / "in 8m"; a day or more falls back to the relative date. */
function countdown(iso) {
  const ms = new Date(iso).getTime() - Date.now();
  if (!(ms > 0)) return t('dashboard.now');
  const minutes = Math.ceil(ms / 60000);
  if (minutes >= 1440) return formatRelative(iso);
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  const span = !hours
    ? t('dashboard.in_m', { m: rest })
    : rest
      ? t('dashboard.in_hm', { h: hours, m: rest })
      : t('dashboard.in_h', { h: hours });
  return t('dashboard.event_in', { time: span });
}

// --- Market pulse (GET /market/status) ------------------------------------------------------

const TREND_ICON = { up: 'arrow-up', down: 'arrow-down', range: 'dot' };
const TREND_CLASS = { up: 'text-buy', down: 'text-sell', range: 'muted' };

function pulseCell(key, label, value, wide = false) {
  return h(
    'div',
    { class: wide ? 'pulse-cell pulse-wide' : 'pulse-cell', dataset: { cell: key } },
    h('dt', {}, label),
    h('dd', {}, value),
  );
}

/** D1 ▲ H4 ▲ H1 •: the arrow's shape and its label carry the trend, not the colour alone. */
function trendValue(trend) {
  return h(
    'span',
    { class: 'pulse-trend' },
    Object.entries(trend ?? {}).map(([tf, v]) =>
      h(
        'span',
        {
          class: `pulse-trend-item ${v ? TREND_CLASS[v] : 'muted'}`,
          title: v ? t(`dashboard.trend_${v}`) : '',
        },
        num(tf),
        v ? icon(TREND_ICON[v], { label: t(`dashboard.trend_${v}`) }) : '—',
      ),
    ),
  );
}

function sessionValue(m) {
  if (!m.market_open) return h('span', { class: 'muted' }, t('dashboard.market_closed'));
  return h(
    'span',
    { class: 'pulse-session' },
    h('span', { class: 'pulse-live', 'aria-hidden': 'true' }),
    t(`session.${m.session}`),
  );
}

function volatilityValue(v) {
  if (v?.atr_h1 === null || v?.atr_h1 === undefined) return '—';
  return [
    num(formatNumber(v.atr_h1)),
    h('span', { class: 'pulse-sub' }, t(`dashboard.vol_${v.level}`)),
  ];
}

function eventValue(e) {
  if (!e) return h('span', { class: 'muted' }, t('common.none'));
  return h(
    'span',
    { class: 'pulse-event' },
    h('span', { class: 'pulse-event-title', title: e.title }, e.title),
    h('span', { class: 'pulse-sub' }, e.country),
    h(
      'span',
      { class: 'pulse-countdown', 'data-event-countdown': '' },
      bidiText(countdown(e.time)),
    ),
  );
}

/** Macro score with its parts (P6-T05); informational unless the filter is switched on. */
function macroValue(m) {
  const parts = m.macro ?? {};
  // Each signed number is its own LTR island, so "+0.31" never reads "0.31+" in Arabic.
  const part = (key, value) =>
    value === null || value === undefined
      ? null
      : h('span', { class: 'macro-part' }, `${t(key)} `, num(formatNumber(value, { sign: true })));
  const bits = [
    part('dashboard.macro_dollar', parts.dollar),
    part('dashboard.macro_real', parts.real_yield),
  ].filter(Boolean);
  return h(
    'span',
    { class: 'macro' },
    num(formatNumber(m.macro_score, { sign: true })),
    bits.length ? h('span', { class: 'pulse-sub macro-parts' }, bits) : null,
  );
}

/** News sentiment of the last 24 h (P6-T02); needs the AI key. */
function sentimentValue(s) {
  if (!s) return h('span', { class: 'muted pulse-off' }, t('dashboard.sentiment_off'));
  const tone = s.label === 'bullish' ? 'text-buy' : s.label === 'bearish' ? 'text-sell' : 'muted';
  return h(
    'span',
    { class: 'pulse-group', title: s.headlines?.map((x) => x.title).join('\n') ?? '' },
    h('span', { class: tone }, t(`dashboard.sentiment_${s.label}`)),
    h(
      'span',
      { class: 'pulse-sub macro-parts' },
      num(formatNumber(s.score, { sign: true })),
      h('span', {}, t('dashboard.sentiment_count', { count: s.count })),
    ),
  );
}

function renderMarket() {
  if (marketFailed && !market) {
    pulseBox.removeAttribute('aria-busy');
    pulseBox.replaceChildren(
      h(
        'div',
        { class: 'pulse-cell pulse-error' },
        h('dt', { class: 'visually-hidden' }, t('dashboard.pulse')),
        h(
          'dd',
          {},
          t('dashboard.market_error'),
          h(
            'button',
            { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadMarket },
            t('common.retry'),
          ),
        ),
      ),
    );
    return;
  }
  if (!market) {
    pulseBox.replaceChildren(
      ...Array.from({ length: 7 }, () =>
        h(
          'div',
          { class: 'pulse-cell' },
          h('dt', {}, h('span', { class: 'skeleton' })),
          h('dd', {}, h('span', { class: 'skeleton' })),
        ),
      ),
    );
    return;
  }
  const m = market;
  pulseBox.removeAttribute('aria-busy');
  chart.setLevels(m.watch?.levels ?? []);
  pulseBox.replaceChildren(
    pulseCell('session', t('dashboard.session'), sessionValue(m)),
    pulseCell('trend', t('dashboard.trend'), trendValue(m.trend)),
    pulseCell('volatility', t('dashboard.volatility'), volatilityValue(m.volatility)),
    pulseCell('spread', t('dashboard.spread'), num(formatNumber(m.spread))),
    pulseCell('event', t('dashboard.next_event'), eventValue(m.next_event), true),
    pulseCell('sentiment', t('dashboard.sentiment'), sentimentValue(m.sentiment)),
    pulseCell('macro', t('dashboard.macro'), macroValue(m)),
  );
  setBanner($('[data-stale-banner]'), m.data_stale ? t('dashboard.stale_banner') : null);
  renderSessions();
}

async function loadMarket() {
  try {
    market = await api.get('/market/status');
    marketFailed = false;
  } catch {
    marketFailed = true;
  }
  renderMarket();
  updateNextPrice(); // the distance to entry uses the last price until the first tick
}

// --- Trading sessions (fixed UTC hours, app.signals.filters.trading_session) ----------------

const SESSION_HOURS = { asia: [21, 7], london: [7, 12], new_york: [12, 21] };
const DAY_MIN = 1440;

function sessionAt(date) {
  const hour = date.getUTCHours();
  if (hour >= 7 && hour < 12) return 'london';
  if (hour >= 12 && hour < 21) return 'new_york';
  return 'asia';
}

/** Minutes the display zone is ahead of UTC at `date`. */
function zoneOffset(date) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat('en-US', {
      timeZone: getFormatTimeZone(),
      hourCycle: 'h23',
      year: 'numeric',
      month: 'numeric',
      day: 'numeric',
      hour: 'numeric',
      minute: 'numeric',
    })
      .formatToParts(date)
      .map((p) => [p.type, Number(p.value)]),
  );
  const wall = Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute);
  return Math.round((wall - Math.floor(date.getTime() / 60000) * 60000) / 60000);
}

/** A time of day (minutes, display zone) → bar pieces on the 24 h track, split at midnight. */
function pieces(start, length) {
  const from = ((start % DAY_MIN) + DAY_MIN) % DAY_MIN;
  const end = from + length;
  return end <= DAY_MIN
    ? [[from, length]]
    : [
        [from, DAY_MIN - from],
        [0, end - DAY_MIN],
      ];
}

function track(segments, kind) {
  return h(
    'span',
    { class: 'sess-track', 'aria-hidden': 'true' },
    segments.map(([from, length]) => {
      const bar = h('span', { class: `sess-bar sess-bar-${kind}` });
      bar.style.setProperty('--from', String(from / DAY_MIN));
      bar.style.setProperty('--len', String(length / DAY_MIN));
      return bar;
    }),
  );
}

const sessionsBox = $('[data-sessions]');

/** "08:15" in the display zone, 24 h like the session hours (formatUtcHour). */
const hhmm = (date) =>
  new Intl.DateTimeFormat('en-GB', {
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
    timeZone: getFormatTimeZone(),
  }).format(date);

function sessionName(name, hours) {
  return h(
    'span',
    { class: 'sess-name' },
    h('span', { class: 'sess-name-text' }, name),
    h('span', { class: 'sess-hours num' }, hours),
  );
}

function renderSessions() {
  const now = new Date();
  const offset = zoneOffset(now);
  const localMin = (date) => date.getUTCHours() * 60 + date.getUTCMinutes() + offset;
  const current = sessionAt(now);
  const open = market ? market.market_open : true;

  $('[data-sessions-zone]').textContent = t('dashboard.sessions_zone', {
    zone: getFormatTimeZone(),
  });

  const rows = Object.entries(SESSION_HOURS).map(([name, [from, to]]) => {
    const length = (((to - from) % 24) + 24) % 24;
    const live = open && name === current;
    return h(
      'li',
      { class: 'sess-row', dataset: live ? { session: name, current: '' } : { session: name } },
      sessionName(
        [t(`session.${name}`), live ? h('span', { class: 'sess-now' }, t('dashboard.now')) : null],
        `${formatUtcHour(from)}–${formatUtcHour(to)}`,
      ),
      track(pieces(from * 60 + offset, length * 60), live ? 'live' : name),
    );
  });

  // The London breakout window the strategy watches today (GET /market/status → watch).
  const win = market?.watch?.window;
  if (win) {
    const from = new Date(win.from);
    const to = new Date(win.to);
    rows.push(
      h(
        'li',
        { class: 'sess-row sess-row-watch', dataset: { session: 'watch' } },
        sessionName(t('dashboard.watch_window'), `${hhmm(from)}–${hhmm(to)}`),
        track(pieces(localMin(from), Math.max(0, (to - from) / 60000)), 'watch'),
      ),
    );
  }

  // The hour scale under the tracks: midnight to midnight in the display zone.
  rows.push(
    h(
      'li',
      { class: 'sess-axis', 'aria-hidden': 'true' },
      h('span'),
      h(
        'span',
        { class: 'sess-ticks num' },
        [0, 6, 12, 18, 24].map((hour) => h('span', {}, String(hour).padStart(2, '0'))),
      ),
    ),
  );
  const list = h('ul', { class: 'sess-list' }, rows);
  list.style.setProperty(
    '--now',
    String((((localMin(now) % DAY_MIN) + DAY_MIN) % DAY_MIN) / DAY_MIN),
  );

  let status;
  if (!open) status = t('dashboard.session_closed');
  else {
    const end = new Date(now);
    end.setUTCHours(SESSION_HOURS[current][1], 0, 0, 0);
    if (end <= now) end.setUTCDate(end.getUTCDate() + 1);
    status = t('dashboard.session_now', {
      session: t(`session.${current}`),
      time: countdown(end.toISOString()),
    });
  }

  const levels = (market?.watch?.levels ?? []).map((lv) =>
    h('div', {}, h('dt', {}, t(`chart.${lv.kind}`)), h('dd', {}, num(formatPrice(lv.price)))),
  );

  sessionsBox.replaceChildren(
    h('p', { class: 'sess-status' }, bidiText(status)),
    list,
    ...(levels.length ? [h('dl', { class: 'figures sess-levels' }, levels)] : []),
  );
}

// --- Next action: the active signal with the highest confidence -----------------------------

function liveSignals() {
  const now = Date.now();
  return signals
    .filter((s) => s.status === 'active' && new Date(s.valid_until).getTime() > now)
    .sort((a, b) => b.confidence - a.confidence || new Date(b.created_at) - new Date(a.created_at));
}

function currentPrice() {
  return lastTick?.price ?? market?.last_price ?? null;
}

function distanceText(s) {
  const price = currentPrice();
  if (typeof price !== 'number') return null;
  return t('dashboard.from_entry', { diff: formatNumber(price - s.entry, { sign: true }) });
}

function level(label, value, cls = '') {
  return h('div', {}, h('dt', {}, label), h('dd', { class: cls }, value));
}

function renderNext() {
  nextBox.removeAttribute('aria-busy');
  if (signalsState === 'loading') {
    nextBox.setAttribute('aria-busy', 'true');
    nextBox.replaceChildren(
      h(
        'div',
        { class: 'stack-sm' },
        h('span', { class: 'skeleton' }),
        h('span', { class: 'skeleton' }),
        h('span', { class: 'skeleton' }),
      ),
    );
    return;
  }
  if (signalsState === 'error') {
    nextBox.replaceChildren(
      h(
        'div',
        { class: 'empty-state desk-empty' },
        t('dashboard.next_error'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadSignals },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  const live = liveSignals();
  const s = live[0];
  if (!s) {
    nextBox.replaceChildren(
      h(
        'div',
        { class: 'empty-state desk-empty' },
        icon('signal'),
        h('p', {}, t('dashboard.next_none')),
        h('a', { class: 'link-btn', href: '/signals.html' }, t('dashboard.next_history')),
      ),
    );
    return;
  }
  const buy = s.direction === 'BUY';
  const price = currentPrice();
  const more = live.length - 1;
  nextBox.replaceChildren(
    h(
      'article',
      { class: `next ${buy ? 'next-buy' : 'next-sell'}`, 'data-next-signal': s.id },
      h(
        'div',
        { class: 'next-head' },
        h('span', { class: 'next-direction' }, directionLabel(s.direction)),
        h('span', { class: 'next-meta' }, num(s.timeframe), ' · ', strategyName(s.strategy)),
        h(
          'span',
          { class: 'next-confidence' },
          h('span', { class: 'muted' }, t('signal.confidence')),
          num(formatPercent(s.confidence, { digits: 0 })),
        ),
      ),
      h(
        'dl',
        { class: 'next-levels' },
        level(
          `${t('signal.entry')} · ${t(`entry_type.${s.entry_type}`)}`,
          num(formatPrice(s.entry)),
        ),
        level(t('signal.stop_loss'), num(formatPrice(s.stop_loss)), 'text-sell'),
        ...s.take_profits.map((tp, i) =>
          level(t('signal.take_profit', { n: i + 1 }), num(formatPrice(tp)), 'text-buy'),
        ),
        level(t('signal.risk_reward'), num(formatNumber(s.risk_reward))),
      ),
      h(
        'p',
        { class: 'next-foot' },
        h(
          'span',
          { 'data-next-expiry': '' },
          icon('clock'),
          bidiText(t('signal.expires', { time: formatRelative(s.valid_until) })),
        ),
        typeof price === 'number'
          ? h(
              'span',
              {},
              `${t('dashboard.price_now')} `,
              h('span', { class: 'num', 'data-next-price': '' }, formatPrice(price)),
              ' · ',
              h('span', { 'data-next-distance': '' }, bidiText(distanceText(s))),
            )
          : null,
      ),
      h(
        'div',
        { class: 'next-actions' },
        h(
          'a',
          { class: 'btn btn-primary', href: `/signals.html?id=${encodeURIComponent(s.id)}` },
          t('dashboard.next_open'),
          icon('chevron-end', { flip: true }),
        ),
        more > 0
          ? h(
              'button',
              { type: 'button', class: 'link-btn', onClick: () => selectTab('signals', true) },
              more === 1 ? t('dashboard.next_more_one') : t('dashboard.next_more', { count: more }),
            )
          : null,
      ),
    ),
  );
}

/** Only the numbers that move with the price, never the whole card (no live-region noise). */
function updateNextPrice() {
  const s = liveSignals()[0];
  const card = nextBox.querySelector('[data-next-signal]');
  if (!s || card?.dataset.nextSignal !== s.id) return;
  const distance = card.querySelector('[data-next-distance]');
  if (!distance) return renderNext(); // the first price for this card
  distance.replaceChildren(...bidiText(distanceText(s)));
  card.querySelector('[data-next-price]').textContent = formatPrice(currentPrice());
}

let shownIds = '';

/** Once a minute: drop expired signals (re-render only when the set changed), refresh the
 *  countdown texts in place so focus inside the dock or the card is never lost. */
function tickMinute() {
  const ids = liveSignals()
    .map((s) => s.id)
    .join();
  if (ids !== shownIds) renderSignals();
  const s = liveSignals()[0];
  const expiry = nextBox.querySelector('[data-next-expiry]');
  if (s && expiry) {
    expiry.replaceChildren(
      icon('clock'),
      ...bidiText(t('signal.expires', { time: formatRelative(s.valid_until) })),
    );
  }
}

// --- Active signals table + chart markers ---------------------------------------------------

const price = (v) => num(formatPrice(v));

signalsTable.setAttribute('empty-key', 'dashboard.no_active_signals');
signalsTable.columns = [
  {
    key: 'direction',
    labelKey: 'signals.col_direction',
    render: (r) => directionLabel(r.direction),
  },
  { key: 'timeframe', labelKey: 'signals.col_tf', render: (r) => num(r.timeframe) },
  { key: 'strategy', labelKey: 'signals.col_strategy', render: (r) => strategyName(r.strategy) },
  { key: 'entry', labelKey: 'signals.col_entry', align: 'end', render: (r) => price(r.entry) },
  { key: 'stop_loss', labelKey: 'signals.col_sl', align: 'end', render: (r) => price(r.stop_loss) },
  {
    key: 'take_profits',
    labelKey: 'trades.col_tp',
    align: 'end',
    render: (r) => price(r.take_profits[0]),
  },
  {
    key: 'risk_reward',
    labelKey: 'signals.col_rr',
    align: 'end',
    render: (r) => num(formatNumber(r.risk_reward)),
  },
  {
    key: 'confidence',
    labelKey: 'signals.col_confidence',
    align: 'end',
    render: (r) => num(formatPercent(r.confidence, { digits: 0 })),
  },
  {
    key: 'valid_until',
    labelKey: 'dashboard.col_expires',
    render: (r) => h('time', { datetime: r.valid_until }, formatRelative(r.valid_until)),
  },
];
signalsTable.addEventListener('row-select', (e) =>
  location.assign(`/signals.html?id=${encodeURIComponent(e.detail.id)}`),
);
signalsTable.addEventListener('retry', () => loadSignals());

function renderSignals() {
  const live = liveSignals();
  shownIds = live.map((s) => s.id).join();
  if (signalsState === 'error') signalsTable.state = 'error';
  else if (signalsState === 'loading') signalsTable.state = 'loading';
  else signalsTable.rows = live;
  renderNext();
  renderTabLabels();
  // Markers for every recent signal (rejected and finished ones too): the chart shows what the
  // strategies decided, not only what is open now. Price lines follow the active one.
  chart.setSignals(recent.length ? recent : live);
}

async function loadSignals() {
  signalsState = 'loading';
  renderSignals();
  try {
    const [act, all] = await Promise.all([
      api.get('/signals', { query: { status: 'active', limit: 50 } }),
      api.get('/signals', { query: { limit: 100 } }),
    ]);
    signals = act.items;
    recent = all.items;
    signalsState = 'ready';
  } catch {
    signalsState = 'error';
  }
  renderSignals();
}

// --- Risk room (store 'account' ← GET /account, admins) --------------------------------------

const riskBody = $('[data-risk-body]');
const propBox = $('[data-prop]');
const propBody = $('[data-prop-body]');
let accountTried = false;

/** A labelled usage bar; the numbers and the words carry the level, the colour only repeats it. */
function meter({ label, value, used, max, foot, tone = 'risk', name }) {
  const ratio = max > 0 ? Math.min(1, Math.max(0, used / max)) : 0;
  const levelName =
    tone === 'risk' ? (ratio >= 0.8 ? 'danger' : ratio >= 0.5 ? 'warning' : null) : null;
  const fill = h('div', { class: 'meter-fill' });
  const trackEl = h(
    'div',
    {
      class: 'meter-track',
      role: 'meter',
      'aria-label': label,
      'aria-valuemin': '0',
      'aria-valuemax': String(max),
      'aria-valuenow': String(Math.min(Math.max(used, 0), max)),
      'aria-valuetext': typeof value === 'string' ? value : null,
    },
    fill,
  );
  trackEl.style.setProperty('--value', String(ratio));
  return h(
    'div',
    { class: 'meter', 'data-level': levelName, 'data-meter': name },
    h(
      'div',
      { class: 'meter-head' },
      h('span', {}, label),
      h('span', { class: 'meter-value' }, typeof value === 'string' ? num(value) : value),
    ),
    trackEl,
    foot ? h('div', { class: 'meter-foot' }, foot) : null,
  );
}

// "0.5%" built by hand: bidiText then isolates it whole (Intl adds a mark before % in Arabic).
const pct = (p) => `${formatNumber(p, { digits: 2 })}%`;

function lossMeter(name, label, part) {
  const reached = part.limit > 0 && part.remaining <= 0;
  return meter({
    name,
    label,
    used: part.used,
    max: part.limit,
    value: `${formatMoney(part.used)} / ${formatMoney(part.limit)}`,
    foot: bidiText(
      reached
        ? t('dashboard.risk_reached')
        : t('dashboard.risk_left', { amount: formatMoney(part.remaining), pct: pct(part.percent) }),
    ),
  });
}

function renderAccount(a = store.get('account')) {
  if (!isAdmin) return;
  if (!a) {
    if (!accountTried) {
      riskBody.setAttribute('aria-busy', 'true');
      riskBody.replaceChildren(
        h('span', { class: 'skeleton' }),
        h('span', { class: 'skeleton' }),
        h('span', { class: 'skeleton' }),
      );
      return;
    }
    riskBody.removeAttribute('aria-busy');
    riskBody.replaceChildren(
      h(
        'div',
        { class: 'empty-state desk-empty' },
        t('dashboard.account_error'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: retryAccount },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  setModeBanner($('[data-mode-banner]'), a.mode, a.broker_account);
  riskBody.removeAttribute('aria-busy');
  $('[data-risk-note]').replaceChildren(
    ...bidiText(t('dashboard.risk_per_trade', { pct: pct(a.risk_percent) })),
  );
  const full = a.open_positions >= a.max_open_trades;
  riskBody.replaceChildren(
    ...[
      lossMeter('daily', t('dashboard.risk_daily'), a.daily),
      a.weekly ? lossMeter('weekly', t('dashboard.risk_weekly'), a.weekly) : null,
      meter({
        name: 'positions',
        label: t('dashboard.risk_positions'),
        used: a.open_positions,
        max: a.max_open_trades,
        value: `${a.open_positions} / ${a.max_open_trades}`,
        foot: full
          ? t('dashboard.positions_full')
          : t('dashboard.positions_room', { count: a.max_open_trades - a.open_positions }),
        tone: full ? 'risk' : 'count',
      }),
      a.price_live === false ? h('p', { class: 'meter-foot' }, t('trades.no_price')) : null,
    ].filter(Boolean),
  );
  renderProp(a.prop);
}

/** Funded-account limits as the execution worker measured them (app.risk.prop.report). */
function renderProp(p) {
  propBox.hidden = !p;
  if (!p) return;
  const loss = (name, label, used, limit, cap) =>
    limit > 0
      ? meter({
          name,
          label,
          used,
          max: cap,
          value: `${formatMoney(used)} / ${formatMoney(cap)}`,
          foot: bidiText(
            t('dashboard.prop_limit_hint', { limit: formatMoney(limit), cap: formatMoney(cap) }),
          ),
        })
      : null;
  const profitFoot =
    p.day_profit_cap !== null && p.day_profit_cap !== undefined
      ? t('dashboard.prop_day_cap_hint', {
          used: formatMoney(p.day_profit, { sign: true }),
          cap: formatMoney(p.day_profit_cap),
        })
      : null;
  const profit = p.profit_target
    ? meter({
        name: 'prop-profit',
        label: t('dashboard.prop_target'),
        used: Math.max(0, p.profit),
        max: p.profit_target,
        value: `${formatMoney(p.profit, { sign: true })} / ${formatMoney(p.profit_target)}`,
        foot: profitFoot ? bidiText(profitFoot) : null,
        tone: 'progress',
      })
    : h(
        'div',
        { class: 'meter', dataset: { meter: 'prop-profit' } },
        h(
          'div',
          { class: 'meter-head' },
          h('span', {}, t('dashboard.prop_profit')),
          money(p.profit),
        ),
        h('div', { class: 'meter-foot' }, bidiText(profitFoot ?? t('dashboard.prop_no_target'))),
      );
  const days = p.min_trading_days
    ? meter({
        name: 'prop-days',
        label: t('dashboard.prop_days_value'),
        used: Math.min(p.trading_days, p.min_trading_days),
        max: p.min_trading_days,
        value: `${p.trading_days} / ${p.min_trading_days}`,
        foot: t('dashboard.prop_days_min', { min: p.min_trading_days }),
        tone: 'progress',
      })
    : h(
        'div',
        { class: 'meter', dataset: { meter: 'prop-days' } },
        h(
          'div',
          { class: 'meter-head' },
          h('span', {}, t('dashboard.prop_days_value')),
          num(String(p.trading_days)),
        ),
        h('div', { class: 'meter-foot' }, t('dashboard.prop_days_hint')),
      );
  propBody.replaceChildren(
    ...[
      loss('prop-daily', t('dashboard.prop_daily'), p.daily_loss, p.daily_limit, p.daily_cap),
      loss('prop-total', t('dashboard.prop_total'), p.total_loss, p.total_limit, p.total_cap),
      profit,
      days,
    ].filter(Boolean),
  );
}

async function retryAccount() {
  accountTried = false;
  renderAccount();
  await refreshAccount();
  accountTried = true;
  renderAccount();
}

// --- Open trades ----------------------------------------------------------------------------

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
    render: (r) => price(r.open_price),
  },
  { key: 'stop_loss', labelKey: 'trades.col_sl', align: 'end', render: (r) => price(r.stop_loss) },
  { key: 'pnl', labelKey: 'trades.col_pnl', align: 'end', render: pnlCell },
];

async function loadTrades() {
  if (!isAdmin) return;
  if (!trades.length) tradesTable.state = 'loading';
  try {
    trades = (await api.get('/trades', { query: { state: 'open' } })).items;
    tradesTable.rows = trades;
  } catch {
    tradesTable.state = 'error';
  }
  renderTabLabels();
}
tradesTable.addEventListener('retry', loadTrades);

// --- Daily report (P6-T04) ------------------------------------------------------------------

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
      num(r.day),
      ` · ${t(r.source === 'ai' ? 'report.source_ai' : 'report.source_template')}`,
    ),
    h('p', { class: 'report-text', 'data-report-text': '' }, bidiText(r.text)),
  );
}

async function loadReport() {
  try {
    renderReport((await api.get('/reports/daily', { query: { limit: 1 } })).items[0]);
  } catch {
    reportBox.replaceChildren(
      h(
        'div',
        { class: 'empty-state desk-empty' },
        t('common.error_generic'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadReport },
          t('common.retry'),
        ),
      ),
    );
  }
}

reportButton.hidden = !isAdmin;
reportButton.addEventListener('click', async () => {
  reportButton.disabled = true;
  reportButton.setAttribute('aria-busy', 'true');
  try {
    renderReport(await api.post('/reports/daily'));
  } catch {
    toast(t('common.error_generic'), { type: 'error' });
  } finally {
    reportButton.disabled = false;
    reportButton.removeAttribute('aria-busy');
  }
});

// --- Dock tabs (WAI-ARIA tabs: arrows follow the reading direction, Home/End) ---------------

const tabs = [...document.querySelectorAll('.desk-dock [role="tab"]')].filter((tab) => !tab.hidden);

function selectTab(name, focus = false) {
  for (const tab of tabs) {
    const selected = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    document.getElementById(tab.getAttribute('aria-controls')).hidden = !selected;
    if (selected && focus) tab.focus();
  }
  save('dashboard_tab', name);
}

for (const tab of tabs) {
  tab.addEventListener('click', () => selectTab(tab.dataset.tab));
  tab.addEventListener('keydown', (e) => {
    const rtl = document.documentElement.dir === 'rtl';
    const step = { ArrowRight: rtl ? -1 : 1, ArrowLeft: rtl ? 1 : -1 }[e.key];
    const i = tabs.indexOf(tab);
    let next = null;
    if (step) next = (i + step + tabs.length) % tabs.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = tabs.length - 1;
    if (next === null) return;
    e.preventDefault();
    selectTab(tabs[next].dataset.tab, true);
  });
}

function renderTabLabels() {
  const label = { trades: () => t('dashboard.tab_trades', { count: trades.length }) };
  label.signals = () => t('dashboard.tab_signals', { count: liveSignals().length });
  label.report = () => t('dashboard.tab_report');
  for (const tab of tabs) tab.textContent = label[tab.dataset.tab]();
}

const savedTab = load('dashboard_tab');
selectTab(tabs.some((tab) => tab.dataset.tab === savedTab) ? savedTab : tabs[0].dataset.tab);
renderTabLabels();

// --- Live updates ---------------------------------------------------------------------------

store.subscribe(
  'killSwitch',
  (ks) => setBanner($('[data-kill-banner]'), ks?.active ? t('dashboard.killswitch_banner') : null),
  { immediate: true },
);
store.subscribe('account', (a) => renderAccount(a));

socket.on('price.tick', (tick) => {
  lastTick = tick;
  chart.applyTick(tick);
  updatePnl();
  updateNextPrice();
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
  if (isAdmin) refreshAccount();
});

socket.on('signal.updated', (signal) => {
  signals = signals.map((s) => (s.id === signal.id ? signal : s));
  recent = recent.map((s) => (s.id === signal.id ? signal : s));
  renderSignals();
  if (signal.outcome && signal.outcome !== 'pending') {
    loadTrades();
    if (isAdmin) refreshAccount();
  }
});

socket.on('report.daily', (r) => renderReport(r));

socket.on('trade.closed', () => loadTrades()); // the account itself is refreshed by boot()

document.addEventListener('languagechange', () => {
  renderMarket();
  renderSignals();
  renderAccount();
  renderSessions();
});

// Countdowns (event, session end, signal expiry) and the "now" marker move once a minute; an
// expired signal drops out of the next action without waiting for the server.
setInterval(() => {
  renderSessions();
  tickMinute();
  const el = pulseBox.querySelector('[data-event-countdown]');
  if (el && market?.next_event) el.replaceChildren(...bidiText(countdown(market.next_event.time)));
}, 60000);

renderMarket();
renderSessions();
renderAccount();
// boot() already polls /account for the market bar; this first fetch tells "loading" from
// "failed" for the risk card.
if (isAdmin) {
  refreshAccount().then(() => {
    accountTried = true;
    renderAccount();
  });
}
await Promise.all([loadMarket(), loadSignals(), loadTrades(), loadReport()]);
setInterval(loadMarket, 60000);
