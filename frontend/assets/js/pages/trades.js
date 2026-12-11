// Trades (P4-T16, UI v2): a summary strip (open positions, floating P/L live from the ticks,
// exposure in lots, realised today from the account), then tabs: open / closed with live P/L in $
// and R and a manual close with confirmation; the positions opened outside the platform (by hand
// in the broker terminal, read-only, refreshed from the execution worker's status); and the
// execution log (GET /executions, admins): every broker order with its fill or its error.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import { formatMoney, formatNumber, formatPercent, formatPrice } from '../core/format.js';
import { hasKey, t } from '../core/i18n.js';
import { tradeResult } from '../core/pnl.js';
import { store } from '../core/store.js';
import {
  badge,
  directionLabel,
  money,
  rMultiple,
  setBanner,
  setModeBanner,
  strategyName,
  timeAgo,
} from '../core/ui.js';

const { socket } = await boot();
const { toast } = await import('../components/app-toast.js');
const { confirmDialog } = await import('../components/app-modal.js');

const $ = (sel) => document.querySelector(sel);
const openTable = $('[data-open]');
const closedTable = $('[data-closed]');
const externalTable = $('[data-external]');
const logTable = $('[data-log]');
const tabs = [...document.querySelectorAll('[data-tab]')];
const EXTERNAL_REFRESH_MS = 5000;
const LOG_PAGE = 50;

let open = [];
let closed = [];
let external = [];
let lastTick = store.get('tick') ?? null;
const liveCells = new Map(); // trade id → { pnl, r } spans currently in the DOM

// --- Tabs (WAI-ARIA tabs pattern: arrows move, Enter/Space not needed with auto-activation) --
// The arrows follow the reading direction: in Arabic (RTL) the left arrow goes to the next tab.

/** On phones the tab row scrolls sideways: bring the selected tab into view (horizontally only). */
function revealTab(tab) {
  const row = tab.parentElement;
  const box = row.getBoundingClientRect();
  const r = tab.getBoundingClientRect();
  if (r.left < box.left) row.scrollBy({ left: r.left - box.left });
  else if (r.right > box.right) row.scrollBy({ left: r.right - box.right });
}

function selectTab(name, focus = false) {
  for (const tab of tabs) {
    const selected = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    document.getElementById(tab.getAttribute('aria-controls')).hidden = !selected;
    if (selected && focus) tab.focus();
    if (selected) revealTab(tab);
  }
  const url = new URL(location.href);
  url.searchParams.set('tab', name);
  history.replaceState(null, '', url);
}

for (const tab of tabs) {
  tab.addEventListener('click', () => selectTab(tab.dataset.tab));
  tab.addEventListener('keydown', (e) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
    e.preventDefault();
    const i = tabs.indexOf(tab);
    const rtl = getComputedStyle(tab).direction === 'rtl';
    const step = (e.key === 'ArrowLeft') === rtl ? 1 : -1;
    const next =
      e.key === 'Home'
        ? 0
        : e.key === 'End'
          ? tabs.length - 1
          : (i + step + tabs.length) % tabs.length;
    selectTab(tabs[next].dataset.tab, true);
  });
}

function renderTabLabels() {
  tabs[0].textContent = t('trades.tab_open', { count: open.length });
  tabs[1].textContent = t('trades.tab_closed', { count: closed.length });
  tabs[2].textContent = t('trades.tab_external', { count: external.length });
  tabs[3].textContent =
    logTotal === null ? t('trades.tab_log_plain') : t('trades.tab_log', { count: logTotal });
  revealTab(tabs.find((tab) => tab.getAttribute('aria-selected') === 'true'));
}

// --- Summary strip -------------------------------------------------------------------------

/** Set a tile attribute only when it changes (each change re-renders the tile). */
function setTile(name, { value, hint = '', sign = null }) {
  const tile = $(`[data-stat="${name}"]`);
  if (tile.getAttribute('value') !== value) tile.setAttribute('value', value);
  if ((tile.getAttribute('hint') ?? '') !== hint) tile.setAttribute('hint', hint);
  if (sign) tile.dataset.sign = sign;
  else delete tile.dataset.sign;
}

const signOf = (v) => (typeof v !== 'number' || v === 0 ? null : v > 0 ? 'pos' : 'neg');

function renderSummary() {
  const account = store.get('account');
  const entered = open.filter((x) => x.entered);
  const openHint = [
    account?.max_open_trades ? t('trades.s_open_max', { max: account.max_open_trades }) : null,
    external.length ? t('trades.s_open_external', { count: external.length }) : null,
  ];
  setTile('open', {
    value: formatNumber(open.length, { digits: 0 }),
    hint: openHint.filter(Boolean).join(' · '),
  });

  renderFloating();

  const lots = { BUY: 0, SELL: 0 };
  for (const x of entered) lots[x.direction] += x.lot * (x.remaining ?? 1);
  setTile('exposure', {
    value: t('trades.s_exposure_value', { lots: formatNumber(lots.BUY + lots.SELL) }),
    hint: t('trades.s_exposure_hint', {
      buy: formatNumber(lots.BUY),
      sell: formatNumber(lots.SELL),
    }),
  });

  const realized = account?.realized_today;
  setTile(
    'realized',
    typeof realized === 'number'
      ? {
          value: formatMoney(realized, { sign: true }),
          hint: t('trades.s_realized_hint'),
          sign: signOf(realized),
        }
      : { value: '—', hint: t('trades.s_unavailable') },
  );
}

/** Floating P/L of the open trades at the last tick: the same maths as the P/L column. */
function renderFloating() {
  const entered = open.filter((x) => x.entered);
  if (!entered.length) {
    setTile('floating', {
      value: formatMoney(0, { sign: true }),
      hint: t('trades.s_floating_hint'),
    });
    return;
  }
  if (!lastTick) {
    setTile('floating', { value: '—', hint: t('trades.s_no_price') });
    return;
  }
  const total = entered.reduce((sum, x) => sum + (tradeResult(x, lastTick).pnl ?? 0), 0);
  const rounded = Math.round(total * 100) / 100;
  setTile('floating', {
    value: formatMoney(rounded, { sign: true }),
    hint: t('trades.s_floating_hint'),
    sign: signOf(rounded),
  });
}

// --- Columns -------------------------------------------------------------------------------

const price = (v) => h('span', { class: 'num' }, formatPrice(v));

function livePnl(trade) {
  if (!trade.entered) {
    liveCells.delete(trade.id);
    return h('span', { class: 'muted' }, t('trades.waiting_fill'));
  }
  const { pnl, r } = tradeResult(trade, lastTick);
  const cells = { pnl: money(pnl), r: rMultiple(r) };
  liveCells.set(trade.id, cells);
  return h('span', { class: 'stack-sm', 'data-pnl': trade.id }, cells.pnl, cells.r);
}

function updateLive() {
  for (const trade of open) {
    const cells = liveCells.get(trade.id);
    if (!cells?.pnl.isConnected) continue;
    const { pnl, r } = tradeResult(trade, lastTick);
    for (const [el, fresh] of [
      [cells.pnl, money(pnl)],
      [cells.r, rMultiple(r)],
    ]) {
      el.className = fresh.className;
      el.textContent = fresh.textContent;
    }
  }
}

const common = [
  {
    key: 'direction',
    labelKey: 'signals.col_direction',
    render: (r) => directionLabel(r.direction),
  },
  {
    key: 'strategy',
    labelKey: 'signals.col_strategy',
    sortable: true,
    render: (r) => strategyName(r.strategy),
  },
  {
    key: 'lot',
    labelKey: 'trades.col_lot',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, formatNumber(r.lot)),
  },
  {
    key: 'open_price',
    labelKey: 'trades.col_open',
    align: 'end',
    render: (r) => price(r.open_price),
  },
];

openTable.columns = [
  {
    key: 'opened_at',
    labelKey: 'trades.col_opened',
    sortable: true,
    render: (r) => timeAgo(r.opened_at),
  },
  ...common,
  {
    key: 'stop_loss',
    labelKey: 'trades.col_sl',
    align: 'end',
    render: (r) =>
      h(
        'span',
        { class: 'stack-sm' },
        price(r.stop_loss),
        r.remaining < 1
          ? h(
              'span',
              { class: 'muted text-xs' },
              t('trades.partial', { part: formatPercent(1 - r.remaining, { digits: 0 }) }),
            )
          : null,
      ),
  },
  {
    key: 'take_profit',
    labelKey: 'trades.col_tp',
    align: 'end',
    render: (r) => price(r.take_profit),
  },
  { key: 'pnl', labelKey: 'trades.col_pnl', align: 'end', render: livePnl },
  {
    key: 'actions',
    labelKey: 'trades.col_actions',
    align: 'end',
    render: (r) =>
      r.entered
        ? h(
            'button',
            {
              type: 'button',
              class: 'btn btn-secondary btn-sm',
              'data-close': r.id,
              'aria-label': t('trades.close_label', {
                direction: t(`direction.${r.direction}`),
                strategy: strategyName(r.strategy),
              }),
              onClick: (e) => closeTrade(r, e.currentTarget),
            },
            t('trades.close'),
          )
        : '',
  },
];

closedTable.columns = [
  {
    key: 'closed_at',
    labelKey: 'trades.col_closed',
    sortable: true,
    render: (r) => timeAgo(r.closed_at),
  },
  ...common,
  {
    key: 'close_price',
    labelKey: 'trades.col_close',
    align: 'end',
    render: (r) => price(r.close_price),
  },
  {
    key: 'close_reason',
    labelKey: 'trades.col_reason',
    render: (r) => (r.close_reason ? t(`outcome.${r.close_reason}`) : '—'),
  },
  {
    key: 'pnl',
    labelKey: 'trades.col_pnl',
    align: 'end',
    sortable: true,
    render: (r) => h('span', { class: 'stack-sm' }, money(r.pnl), rMultiple(r.result_r)),
  },
];

externalTable.columns = [
  {
    key: 'opened_at',
    labelKey: 'trades.col_opened',
    sortable: true,
    render: (r) => (r.opened_at ? timeAgo(r.opened_at) : '—'),
  },
  { key: 'symbol', labelKey: 'trades.col_symbol', sortable: true },
  {
    key: 'direction',
    labelKey: 'signals.col_direction',
    render: (r) => directionLabel(r.direction),
  },
  {
    key: 'lot',
    labelKey: 'trades.col_lot',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, formatNumber(r.lot)),
  },
  {
    key: 'open_price',
    labelKey: 'trades.col_open',
    align: 'end',
    render: (r) => price(r.open_price),
  },
  {
    key: 'stop_loss',
    labelKey: 'trades.col_sl',
    align: 'end',
    // No stop = unbounded worst case: the funded-account guard refuses new trades meanwhile.
    render: (r) =>
      r.stop_loss === null
        ? h('span', { class: 'pnl-neg' }, t('trades.no_stop'))
        : price(r.stop_loss),
  },
  {
    key: 'take_profit',
    labelKey: 'trades.col_tp',
    align: 'end',
    render: (r) => (r.take_profit === null ? '—' : price(r.take_profit)),
  },
  {
    key: 'pnl',
    labelKey: 'trades.col_pnl',
    align: 'end',
    sortable: true,
    render: (r) => money(r.pnl),
  },
  {
    key: 'ticket',
    labelKey: 'trades.col_ticket',
    align: 'end',
    render: (r) => h('span', { class: 'num muted' }, r.ticket),
  },
];

// --- Data ----------------------------------------------------------------------------------

async function load() {
  if (!open.length) openTable.state = 'loading';
  if (!closed.length) closedTable.state = 'loading';
  try {
    const [o, c] = await Promise.all([
      api.get('/trades', { query: { state: 'open' } }),
      api.get('/trades', { query: { state: 'closed', limit: 500 } }),
    ]);
    open = o.items;
    closed = c.items;
    // Paper until the execution worker is connected; then the broker's real positions.
    setModeBanner($('[data-mode-banner]'), o.mode, o.account);
    openTable.rows = open;
    closedTable.rows = closed;
    renderTabLabels();
    renderSummary();
  } catch {
    openTable.state = 'error';
    closedTable.state = 'error';
  }
}
openTable.addEventListener('retry', load);
closedTable.addEventListener('retry', load);

let externalShown = null; // what the table holds, so an unchanged poll does not re-render it
async function loadExternal() {
  try {
    const { items } = await api.get('/trades/external');
    const fresh = JSON.stringify(items);
    if (fresh === externalShown) return;
    externalShown = fresh;
    external = items;
    externalTable.rows = external;
    renderTabLabels();
    renderSummary();
  } catch {
    if (externalShown === null) externalTable.state = 'error';
  }
}
externalTable.addEventListener('retry', loadExternal);

async function closeTrade(trade, opener) {
  const { pnl } = tradeResult(trade, lastTick);
  const ok = await confirmDialog({
    title: t('trades.close_title'),
    body: t('trades.close_body', { pnl: formatMoney(pnl, { sign: true }) }),
    confirmText: t('trades.close'),
    danger: true,
    opener,
  });
  if (!ok) return;
  try {
    const result = await api.post(`/trades/${encodeURIComponent(trade.id)}/close`);
    if (result.close_requested) {
      // A real position: the broker closes it; its P/L arrives with the update.
      toast(t('trades.close_sent'), { type: 'info' });
    } else {
      toast(t('trades.closed_ok', { pnl: formatMoney(result.pnl, { sign: true }) }), {
        type: result.pnl >= 0 ? 'success' : 'warning',
      });
    }
    await load();
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  }
}

// --- Execution log (GET /executions, admins) -----------------------------------------------

let logTotal = null;
let logOffset = 0;
let logItems = [];

const EXEC_TONES = {
  pending: 'info',
  open: 'success',
  partial: 'success',
  closed: 'neutral',
  failed: 'danger',
};

/** "auto", "user:<email>" or "telegram:<chat>" (app.api.deps.actor) as a readable name. */
function actorLabel(actor) {
  if (!actor) return '—';
  if (actor === 'auto') return t('trades.actor_auto');
  const [kind, ...rest] = actor.split(':');
  const who = rest.join(':');
  if (kind === 'telegram') return `${t('trades.actor_telegram')} · ${who}`;
  return who || actor;
}

const label = (group, code) => (hasKey(`${group}.${code}`) ? t(`${group}.${code}`) : code);

function execStatus(e) {
  const failed = e.status === 'failed';
  return h(
    'div',
    { class: 'exec-status', dataset: failed ? { failed: '' } : undefined },
    badge(EXEC_TONES[e.status] ?? 'neutral', t(`execution_status.${e.status}`)),
    e.stage >= 1 && e.status !== 'closed' && !failed
      ? h('span', { class: 'muted text-xs' }, t('trades.stage_tp1'))
      : null,
    e.close_reason ? h('span', { class: 'muted text-xs' }, label('outcome', e.close_reason)) : null,
    failed && e.error_code
      ? h('span', { class: 'exec-error' }, label('errors', e.error_code))
      : null,
    failed && e.error_message
      ? h('span', { class: 'exec-error-detail', dir: 'auto' }, e.error_message)
      : null,
  );
}

const dash = () => h('span', { class: 'muted' }, '—');

logTable.columns = [
  {
    key: 'opened_at',
    labelKey: 'trades.col_time',
    render: (e) => timeAgo(e.closed_at ?? e.opened_at),
  },
  { key: 'side', labelKey: 'signals.col_direction', render: (e) => directionLabel(e.side) },
  { key: 'status', labelKey: 'trades.col_status', render: execStatus },
  {
    key: 'lots',
    labelKey: 'trades.col_lots',
    align: 'end',
    render: (e) =>
      h(
        'span',
        { class: 'stack-sm' },
        h('span', { class: 'num' }, formatNumber(e.lots)),
        e.remaining_lots !== null && e.remaining_lots !== e.lots && e.status !== 'closed'
          ? h(
              'span',
              { class: 'muted text-xs' },
              t('trades.remaining', { lots: formatNumber(e.remaining_lots) }),
            )
          : null,
      ),
  },
  {
    key: 'fill_price',
    labelKey: 'trades.col_price',
    align: 'end',
    render: (e) =>
      h(
        'span',
        { class: 'stack-sm' },
        e.requested_price === null
          ? dash()
          : h('span', { class: 'num muted' }, formatPrice(e.requested_price)),
        e.fill_price === null ? dash() : price(e.fill_price),
      ),
  },
  {
    key: 'stop_loss',
    labelKey: 'trades.col_levels',
    align: 'end',
    render: (e) =>
      h(
        'span',
        { class: 'stack-sm' },
        price(e.stop_loss),
        e.take_profit === null ? dash() : price(e.take_profit),
      ),
  },
  {
    key: 'ticket',
    labelKey: 'trades.col_ticket',
    align: 'end',
    render: (e) => (e.ticket ? h('span', { class: 'num muted' }, `#${e.ticket}`) : dash()),
  },
  {
    key: 'actor',
    labelKey: 'trades.col_actor',
    render: (e) => h('span', { class: 'text-xs', dir: 'auto' }, actorLabel(e.actor)),
  },
  {
    key: 'pnl',
    labelKey: 'trades.col_pnl',
    align: 'end',
    render: (e) => (e.pnl === null || e.pnl === undefined ? dash() : money(e.pnl)),
  },
];

function renderLogFoot() {
  const foot = $('[data-log-foot]');
  foot.hidden = !logTotal;
  if (!logTotal) return;
  $('[data-log-range]').textContent = t('trades.page_range', {
    from: formatNumber(logOffset + 1, { digits: 0 }),
    to: formatNumber(logOffset + logItems.length, { digits: 0 }),
    total: formatNumber(logTotal, { digits: 0 }),
  });
  const prev = $('[data-log-prev]');
  const next = $('[data-log-next]');
  prev.hidden = logTotal <= LOG_PAGE;
  next.hidden = logTotal <= LOG_PAGE;
  prev.disabled = logOffset === 0;
  next.disabled = logOffset + logItems.length >= logTotal;
}

let logSeq = 0;
async function loadLog(offset = logOffset) {
  const seq = ++logSeq;
  if (!logItems.length || offset !== logOffset) logTable.state = 'loading';
  try {
    const data = await api.get('/executions', { query: { limit: LOG_PAGE, offset } });
    if (seq !== logSeq) return;
    logOffset = offset;
    logItems = data.items;
    logTotal = data.total;
    logTable.rows = logItems;
  } catch (err) {
    if (seq !== logSeq) return;
    if (err.status === 403) {
      // Not an admin: say so instead of an error whose retry cannot succeed.
      $('[data-log-forbidden]').hidden = false;
      logTable.hidden = true;
    } else if (!logItems.length) {
      logTable.state = 'error';
    }
  }
  renderTabLabels();
  renderLogFoot();
}
logTable.addEventListener('retry', () => loadLog());
$('[data-log-prev]').addEventListener('click', () => loadLog(Math.max(0, logOffset - LOG_PAGE)));
$('[data-log-next]').addEventListener('click', () => loadLog(logOffset + LOG_PAGE));

// --- Live ----------------------------------------------------------------------------------

let staleTimer = null;
function markPriceMissing() {
  setBanner($('[data-no-price]'), open.some((x) => x.entered) ? t('trades.no_price') : null);
}
staleTimer = setTimeout(markPriceMissing, 15000);

socket.on('price.tick', (tick) => {
  lastTick = tick;
  clearTimeout(staleTimer);
  setBanner($('[data-no-price]'), null);
  staleTimer = setTimeout(markPriceMissing, 15000);
  updateLive();
  renderFloating();
});
socket.on('trade.closed', load);
// Real positions: opened, partially closed / stop moved, closed at the broker.
socket.on('trade.opened', load);
socket.on('trade.updated', load);
for (const event of ['execution.result', 'trade.opened', 'trade.closed', 'trade.updated']) {
  socket.on(event, () => loadLog());
}
store.subscribe('account', renderSummary);
socket.on('signal.created', load);
socket.on('signal.updated', (s) => {
  if (s.outcome && s.outcome !== 'pending') load();
});
document.addEventListener('languagechange', () => {
  renderTabLabels();
  renderSummary();
  renderLogFoot();
});

const wanted = new URLSearchParams(location.search).get('tab');
selectTab(tabs.some((tab) => tab.dataset.tab === wanted) ? wanted : 'open');
externalTable.state = 'loading';
logTable.state = 'loading';
renderSummary();
await Promise.all([load(), loadExternal(), loadLog()]);
// The broker sends no event for a position opened by hand: poll what the worker last saw.
setInterval(loadExternal, EXTERNAL_REFRESH_MS);
