// Trades (P4-T16): open / closed tabs, live P/L in $ and R from price ticks (no reload),
// manual close with confirmation.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import { formatMoney, formatNumber, formatPercent, formatPrice } from '../core/format.js';
import { t } from '../core/i18n.js';
import { tradeResult } from '../core/pnl.js';
import { directionLabel, money, rMultiple, setBanner, strategyName, timeAgo } from '../core/ui.js';

const { socket } = await boot();
const { toast } = await import('../components/app-toast.js');
const { confirmDialog } = await import('../components/app-modal.js');

const $ = (sel) => document.querySelector(sel);
const openTable = $('[data-open]');
const closedTable = $('[data-closed]');
const tabs = [...document.querySelectorAll('[data-tab]')];

let open = [];
let closed = [];
let lastTick = null;
const liveCells = new Map(); // trade id → { pnl, r } spans currently in the DOM

// --- Tabs (WAI-ARIA tabs pattern: arrows move, Enter/Space not needed with auto-activation) --

function selectTab(name, focus = false) {
  for (const tab of tabs) {
    const selected = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    document.getElementById(tab.getAttribute('aria-controls')).hidden = !selected;
    if (selected && focus) tab.focus();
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
    const next = e.key === 'Home' ? 0 : e.key === 'End' ? tabs.length - 1 : (i + 1) % tabs.length;
    selectTab(tabs[next].dataset.tab, true);
  });
}

function renderTabLabels() {
  tabs[0].textContent = t('trades.tab_open', { count: open.length });
  tabs[1].textContent = t('trades.tab_closed', { count: closed.length });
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
    openTable.rows = open;
    closedTable.rows = closed;
    renderTabLabels();
  } catch {
    openTable.state = 'error';
    closedTable.state = 'error';
  }
}
openTable.addEventListener('retry', load);
closedTable.addEventListener('retry', load);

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
    toast(t('trades.closed_ok', { pnl: formatMoney(result.pnl, { sign: true }) }), {
      type: result.pnl >= 0 ? 'success' : 'warning',
    });
    await load();
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  }
}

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
});
socket.on('trade.closed', load);
socket.on('signal.created', load);
socket.on('signal.updated', (s) => {
  if (s.outcome && s.outcome !== 'pending') load();
});
document.addEventListener('languagechange', renderTabLabels);

selectTab(new URLSearchParams(location.search).get('tab') === 'closed' ? 'closed' : 'open');
await load();
