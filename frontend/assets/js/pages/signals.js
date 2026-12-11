// Signals (P4-T15, UI v2): master–detail. On the left a dense list (one row per signal) with its
// filters (status chips + selects, kept in the URL query); beside it the selected signal: levels
// ladder, reasons, AI explanation, votes, broker execution, decision log, and the admin actions
// (P5: execute in semi-auto, cancel), and the agents committee's verdict. The selection is the URL hash (#<id>), so it can be shared
// and survives a reload. At ≤1024px the details open in a drawer instead.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h, icon } from '../core/dom.js';
import {
  formatDateTime,
  formatMoney,
  formatNumber,
  formatPercent,
  formatPrice,
  zonedDayStart,
} from '../core/format.js';
import { hasKey, t } from '../core/i18n.js';
import { store } from '../core/store.js';
import {
  badge,
  bidiText,
  directionLabel,
  rMultiple,
  statusBadge,
  strategyName,
  timeAgo,
} from '../core/ui.js';

const { socket } = await boot();
const { toast } = await import('../components/app-toast.js');
const { confirmDialog } = await import('../components/app-modal.js');

const $ = (sel) => document.querySelector(sel);
const form = $('[data-filters]');
const chipsEl = $('[data-status-chips]');
const list = $('[data-list]');
const listState = $('[data-list-state]');
const listFoot = $('[data-list-foot]');
const detailBody = $('[data-detail-body]');
const drawer = $('[data-drawer]');
// Same breakpoint as .split in patterns.css: below it the list is full width.
const narrow = matchMedia('(max-width: 1024px)');

// Every status a signal can have (app.models.signals.SIGNAL_STATUSES, but the transient
// "candidate"), in lifecycle order.
const STATUSES = [
  'active',
  'rejected',
  'expired',
  'cancelled',
  'executed',
  'open',
  'partially_closed',
  'closed',
  'failed',
];
// Statuses whose levels are still live against the market (the ladder shows the price now).
const LIVE_STATUSES = new Set(['active', 'executed', 'open', 'partially_closed']);
const FIELDS = ['strategy', 'direction', 'from', 'to'];
const PAGE = 50;
const MAX_LIMIT = 200; // GET /signals caps `limit` at 200
const NEW_MS = 60000; // a signal that arrived live stays marked as new for a minute

// Filled from GET /strategies: every registered strategy, not a fixed list.
let strategies = [];
const statusFilter = new Set();

let items = [];
let total = 0;
let loadSeq = 0;
let selectedId = null;
let detailSeq = 0;
let current = null; // { signal, execution } shown in the details
let ladderHost = null; // the ladder's container in the details, updated on every tick
let closingDrawer = false; // the page closes the drawer itself (viewport grew): keep the selection
const arrivedAt = new Map(); // id → time a live signal.created arrived
// The agents committee's verdict on the selected signal (GET /agents/reviews), loaded after the
// details so a slow or failing request never holds them up.
let agents = { id: null, state: 'loading', review: null }; // state: loading | ready | error
let agentsHost = null;
let agentsSeq = 0;

let execMode = null;
let broker = null;
let riskPercent = null;
const isAdmin = () => store.get('user')?.role === 'admin';

// --- Filters <-> URL -----------------------------------------------------------------------

function option(value, label) {
  return h('option', { value }, label);
}

function renderFilterOptions() {
  const keep = readFilters();
  form.elements.strategy.replaceChildren(
    option('', t('common.all')),
    ...strategies
      .map((s) => [s, strategyName(s)])
      .sort((a, b) => a[1].localeCompare(b[1]))
      .map(([s, label]) => option(s, label)),
  );
  form.elements.direction.replaceChildren(
    option('', t('common.all')),
    option('BUY', t('direction.BUY')),
    option('SELL', t('direction.SELL')),
  );
  writeFilters(keep);
  renderChips();
}

function chip(value, label, pressed) {
  return h(
    'button',
    {
      type: 'button',
      class: 'chip',
      'aria-pressed': String(pressed),
      dataset: { status: value },
      onClick: () => toggleStatus(value),
    },
    label,
  );
}

function renderChips() {
  chipsEl.replaceChildren(
    chip('', t('common.all'), statusFilter.size === 0),
    ...STATUSES.map((s) => chip(s, t(`status.${s}`), statusFilter.has(s))),
  );
}

function toggleStatus(value) {
  if (!value) statusFilter.clear();
  else if (statusFilter.has(value)) statusFilter.delete(value);
  else statusFilter.add(value);
  renderChips();
  // Keep the keyboard on the chip that was pressed (the row was rebuilt).
  chipsEl.querySelector(`[data-status="${value}"]`)?.focus();
  filtersChanged();
}

function readFilters() {
  return {
    status: STATUSES.filter((s) => statusFilter.has(s)).join(','),
    ...Object.fromEntries(FIELDS.map((k) => [k, form.elements[k].value])),
  };
}

function writeFilters(values) {
  statusFilter.clear();
  for (const s of (values.status ?? '').split(',')) if (STATUSES.includes(s)) statusFilter.add(s);
  for (const k of FIELDS) form.elements[k].value = values[k] ?? '';
  limitDates();
}

const hasFilters = () => Object.values(readFilters()).some(Boolean);

/** The "to" date can never be before the "from" date (and the reverse). */
function limitDates() {
  form.elements.to.min = form.elements.from.value;
  form.elements.from.max = form.elements.to.value;
}

/** Filters in the query, the selected signal in the hash. */
function syncUrl() {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(readFilters())) if (v) params.set(k, v);
  const qs = params.toString();
  const hash = selectedId ? `#${encodeURIComponent(selectedId)}` : '';
  history.replaceState(null, '', `${location.pathname}${qs ? `?${qs}` : ''}${hash}`);
}

function filtersChanged() {
  syncUrl();
  load();
}

form.addEventListener('change', (e) => {
  // A range typed backwards: move the other end instead of returning nothing.
  const { from, to } = form.elements;
  if (from.value && to.value && from.value > to.value) {
    if (e.target === from) to.value = from.value;
    else from.value = to.value;
  }
  limitDates();
  filtersChanged();
});
form.addEventListener('reset', () =>
  setTimeout(() => {
    statusFilter.clear();
    renderChips();
    limitDates();
    filtersChanged();
  }),
);

// --- List ----------------------------------------------------------------------------------

/** The last second of ymd in the user's zone (the API's `to` is inclusive). */
function lastSecondOf(ymd) {
  const next = zonedDayStart(ymd, { nextDay: true });
  return next && new Date(Date.parse(next) - 1000).toISOString();
}

function query(offset, limit) {
  const f = readFilters();
  return {
    status: f.status || undefined,
    strategy: f.strategy || undefined,
    direction: f.direction || undefined,
    // Whole days in the user's time zone (Settings), not UTC days.
    from: f.from ? zonedDayStart(f.from) : undefined,
    to: f.to ? lastSecondOf(f.to) : undefined,
    offset,
    limit,
  };
}

/**
 * (Re)load the list. `quiet` keeps the rows on screen while it loads (live updates);
 * `more` appends the next page.
 */
async function load({ quiet = false, more = false } = {}) {
  const seq = ++loadSeq;
  if (!quiet && !more) {
    items = [];
    renderList('loading');
  }
  const button = $('[data-more]');
  if (more) button.disabled = true;
  try {
    const limit = more ? PAGE : Math.min(MAX_LIMIT, Math.max(PAGE, items.length));
    const data = await api.get('/signals', { query: query(more ? items.length : 0, limit) });
    if (seq !== loadSeq) return;
    items = more ? [...items, ...data.items] : data.items;
    total = data.total;
    renderList('ready');
  } catch {
    if (seq !== loadSeq) return;
    if (quiet && items.length) return; // keep what is shown; the next event retries
    renderList('error');
  } finally {
    button.disabled = false;
  }
}

function skeletonRow() {
  return h(
    'li',
    { class: 'signal-skeleton', 'aria-hidden': 'true' },
    h('span', { class: 'skeleton' }),
    h('span', { class: 'skeleton' }),
    h('span', { class: 'skeleton' }),
  );
}

function rowFor(s) {
  const isBuy = s.direction === 'BUY';
  const dataset = { id: s.id };
  if (Date.now() - (arrivedAt.get(s.id) ?? 0) < NEW_MS) dataset.new = '';
  const hasResult = s.result_r !== null && s.result_r !== undefined;
  return h(
    'li',
    {},
    h(
      'a',
      {
        href: `#${encodeURIComponent(s.id)}`,
        class: 'signal-row',
        tabindex: '-1',
        dataset,
        'aria-current': s.id === selectedId ? 'true' : null,
      },
      h(
        'span',
        { class: 'dir-pill', dataset: { dir: s.direction } },
        icon(isBuy ? 'arrow-up' : 'arrow-down'),
        t(`direction.${s.direction}`),
      ),
      h(
        'span',
        { class: 'row-cell row-main' },
        h('span', { class: 'row-title' }, strategyName(s.strategy)),
        h(
          'span',
          { class: 'row-sub' },
          h('span', { class: 'num' }, s.timeframe),
          ' · ',
          t(`entry_type.${s.entry_type}`),
          dataset.new === '' ? h('span', { class: 'new-tag' }, t('signals.new')) : null,
        ),
      ),
      h(
        'span',
        { class: 'row-cell row-price' },
        h('span', { class: 'num row-entry' }, formatPrice(s.entry)),
        h(
          'span',
          { class: 'row-sub' },
          t('signals.conf_short'),
          ' ',
          h('span', { class: 'num' }, formatPercent(s.confidence, { digits: 0 })),
        ),
      ),
      h(
        'span',
        { class: 'row-cell row-state' },
        h(
          'span',
          { class: 'row-status' },
          statusBadge(s.status),
          hasResult ? rMultiple(s.result_r) : null,
        ),
        h('span', { class: 'row-sub' }, timeAgo(s.created_at)),
      ),
    ),
  );
}

function stateView(kind) {
  if (kind === 'error') {
    return h(
      'div',
      { class: 'empty-state', role: 'alert' },
      icon('warning'),
      h('p', {}, t('table.error')),
      h(
        'button',
        { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => load() },
        t('common.retry'),
      ),
    );
  }
  const filtered = hasFilters();
  return h(
    'div',
    { class: 'empty-state', 'data-empty': '' },
    icon('signal'),
    h('p', {}, t(filtered ? 'signals.empty_filtered' : 'signals.empty_none')),
    filtered
      ? h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => form.reset() },
          t('signals.clear_filters'),
        )
      : null,
  );
}

let listView = 'loading'; // what the list shows: loading | ready | error

function renderList(state) {
  listView = state;
  const focusedId = document.activeElement?.closest?.('.signal-row')?.dataset.id;
  list.setAttribute('aria-busy', String(state === 'loading'));
  $('[data-count]').textContent = state === 'ready' ? t('signals.count', { count: total }) : '';
  if (state === 'loading') {
    list.replaceChildren(...Array.from({ length: 6 }, skeletonRow));
    listState.replaceChildren();
    listFoot.hidden = true;
    return;
  }
  if (state === 'error' || !items.length) {
    list.replaceChildren();
    listState.replaceChildren(stateView(state));
    listFoot.hidden = true;
    return;
  }
  listState.replaceChildren();
  list.replaceChildren(...items.map(rowFor));
  const rows = [...list.querySelectorAll('.signal-row')];
  const keep = rows.find((r) => r.dataset.id === focusedId);
  const home = rows.find((r) => r.dataset.id === selectedId) ?? rows[0];
  home.tabIndex = 0;
  if (keep) focusRow(keep);
  listFoot.hidden = false;
  $('[data-shown]').textContent = t('signals.showing', {
    shown: formatNumber(items.length, { digits: 0 }),
    total: formatNumber(total, { digits: 0 }),
  });
  $('[data-more]').hidden = items.length >= total;
}

function focusRow(row) {
  for (const r of list.querySelectorAll('.signal-row')) r.tabIndex = -1;
  row.tabIndex = 0;
  row.focus();
}

// Roving focus: one tab stop for the whole list, arrows move inside it, Enter opens.
list.addEventListener('keydown', (e) => {
  const rows = [...list.querySelectorAll('.signal-row')];
  const i = rows.indexOf(document.activeElement);
  if (i < 0) return;
  const next = {
    ArrowDown: Math.min(i + 1, rows.length - 1),
    ArrowUp: Math.max(i - 1, 0),
    Home: 0,
    End: rows.length - 1,
  }[e.key];
  if (next === undefined) return;
  e.preventDefault();
  focusRow(rows[next]);
});

// A click on the row already open in the drawer (no hash change) opens it again.
list.addEventListener('click', (e) => {
  const row = e.target.closest('.signal-row');
  if (row && row.dataset.id === selectedId && narrow.matches && !drawer.isOpen) {
    e.preventDefault();
    openDetails(selectedId);
  }
});

$('[data-more]').addEventListener('click', () => load({ more: true }));

function markSelected() {
  for (const row of list.querySelectorAll('.signal-row')) {
    if (row.dataset.id === selectedId) row.setAttribute('aria-current', 'true');
    else row.removeAttribute('aria-current');
  }
}

// --- Selection (URL hash) ------------------------------------------------------------------

function hashId() {
  const raw = location.hash.slice(1);
  try {
    return raw ? decodeURIComponent(raw) : null;
  } catch {
    return null;
  }
}

function select(id) {
  selectedId = id;
  markSelected();
  if (id) openDetails(id);
  else clearDetails();
}

window.addEventListener('hashchange', () => {
  const id = hashId();
  if (id !== selectedId) select(id);
});

function clearDetails() {
  detailSeq++;
  current = null;
  ladderHost = null;
  if (drawer.isOpen) {
    closingDrawer = true;
    drawer.close();
  }
  detailBody.replaceChildren(
    h(
      'div',
      { class: 'empty-state detail-empty' },
      icon('signal'),
      h('p', { class: 'detail-empty-title' }, t('signals.select_title')),
      h('p', {}, t('signals.select_prompt')),
    ),
  );
}

/** Put content where the details live now: the side panel, or the drawer on small screens. */
function showDetail(content) {
  if (!narrow.matches) {
    detailBody.replaceChildren(content);
    return;
  }
  detailBody.replaceChildren();
  if (drawer.isOpen) {
    drawer.update(content, t('signals.details'));
    return;
  }
  drawer.open({ title: t('signals.details'), content }).then(() => {
    if (closingDrawer) {
      closingDrawer = false;
      return;
    }
    // Closed by the user: nothing is selected any more.
    selectedId = null;
    current = null;
    ladderHost = null;
    markSelected();
    syncUrl();
  });
}

narrow.addEventListener('change', () => {
  if (!selectedId) return clearDetails();
  if (!narrow.matches && drawer.isOpen) {
    closingDrawer = true;
    drawer.close();
  }
  if (current) showDetail(details(current.signal, current.execution));
  else openDetails(selectedId);
});

// --- Details -------------------------------------------------------------------------------

function section(titleKey, ...content) {
  return h('section', { class: 'detail-section' }, h('h4', {}, t(titleKey)), content);
}

function actionLabel(action) {
  const key = `audit_action.${action.replace(/\./g, '_')}`;
  return hasKey(key) ? t(key) : action;
}

function reasonLabel(reason) {
  if (!reason) return '—';
  for (const group of ['reject', 'outcome']) {
    if (hasKey(`${group}.${reason}`)) return t(`${group}.${reason}`);
  }
  return reason;
}

function reasonText(r) {
  const params = { ...(r.params ?? {}) };
  if (params.session) params.session = t(`session.${params.session}`);
  if (params.side) params.side = t(`side.${params.side}`);
  return t(`reason.${r.code}`, params);
}

function errorLabel(code) {
  return hasKey(`errors.${code}`) ? t(`errors.${code}`) : code;
}

/**
 * Price levels top to bottom (highest first), each with its distance from the entry in price
 * and in R; the live price joins them while the signal can still trade.
 */
function ladder(s, tick) {
  const levels = [
    ...(s.take_profits ?? []).map((price, i) => ({
      kind: 'tp',
      label: t('signal.take_profit', { n: i + 1 }),
      price,
    })),
    { kind: 'entry', label: t('signal.entry'), price: s.entry },
    { kind: 'sl', label: t('signal.stop_loss'), price: s.stop_loss },
  ];
  if (LIVE_STATUSES.has(s.status) && typeof tick?.price === 'number') {
    levels.push({ kind: 'now', label: t('signals.price_now'), price: tick.price });
  }
  levels.sort((a, b) => b.price - a.price);
  const risk = Math.abs(s.entry - s.stop_loss);
  const sign = s.direction === 'BUY' ? 1 : -1;
  return h(
    'ol',
    { class: 'ladder', 'aria-label': t('signals.ladder') },
    levels.map((l) =>
      h(
        'li',
        { class: 'rung', dataset: { kind: l.kind } },
        h('span', { class: 'rung-mark', 'aria-hidden': 'true' }),
        h('span', { class: 'rung-label' }, l.label),
        h('span', { class: 'rung-price num' }, formatPrice(l.price)),
        h(
          'span',
          { class: 'rung-dist' },
          l.kind === 'entry'
            ? h('span', { class: 'muted text-xs' }, t(`entry_type.${s.entry_type}`))
            : [
                h('span', { class: 'num muted' }, formatNumber(l.price - s.entry, { sign: true })),
                risk ? rMultiple((sign * (l.price - s.entry)) / risk) : null,
              ],
        ),
      ),
    ),
  );
}

store.subscribe('tick', (tick) => {
  if (!ladderHost?.isConnected || !current || !LIVE_STATUSES.has(current.signal.status)) return;
  ladderHost.replaceChildren(ladder(current.signal, tick));
});

function figures(s) {
  const rows = [
    ['signal.risk_reward', h('span', { class: 'num' }, formatNumber(s.risk_reward))],
    ['signal.confidence', h('span', { class: 'num' }, formatPercent(s.confidence, { digits: 0 }))],
  ];
  if (s.lots) {
    rows.push([
      'signals.sizing',
      t('signals.lots', { lots: formatNumber(s.lots), amount: formatMoney(s.risk_amount) }),
    ]);
  }
  if (s.status === 'active' && s.valid_until) {
    rows.push(['signal.valid_until', h('span', { class: 'num' }, formatDateTime(s.valid_until))]);
  }
  if (s.outcome && s.outcome !== 'pending') {
    rows.push([
      'signals.outcome',
      h(
        'span',
        {},
        t(`outcome.${s.outcome}`),
        s.result_r !== null && s.result_r !== undefined ? [' · ', rMultiple(s.result_r)] : null,
      ),
    ]);
  }
  return h(
    'dl',
    { class: 'figures detail-figures' },
    rows.map(([k, v]) => h('div', {}, h('dt', {}, t(k)), h('dd', {}, v))),
  );
}

function executionSection(e) {
  const rows = [
    ['signals.x_status', t(`execution_status.${e.status}`)],
    ['signals.x_account', h('span', { class: 'mono', dir: 'ltr' }, e.account ?? '—')],
    ['signals.x_ticket', h('span', { class: 'num' }, e.ticket ? `#${e.ticket}` : '—')],
    ['signals.x_lots', h('span', { class: 'num' }, formatNumber(e.remaining_lots ?? e.lots))],
    ['signals.x_fill', h('span', { class: 'num' }, e.fill_price ? formatPrice(e.fill_price) : '—')],
    ['signals.x_stop', h('span', { class: 'num' }, formatPrice(e.stop_loss))],
  ];
  if (e.pnl !== null && e.pnl !== undefined)
    rows.push(['signals.x_pnl', h('span', { class: 'num' }, formatMoney(e.pnl))]);
  if (e.error_code) rows.push(['signals.x_error', errorLabel(e.error_code)]);
  return section(
    'signals.execution',
    h(
      'dl',
      { class: 'broker-list', 'data-execution': '' },
      rows.map(([k, v]) => h('div', { class: 'broker-row' }, h('dt', {}, t(k)), h('dd', {}, v))),
    ),
  );
}

function miniTable(attrs, headKeys, rows) {
  return h(
    'div',
    { class: 'mini-scroll' },
    h(
      'table',
      { class: 'mini-table', ...attrs },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          headKeys.map((k) => h('th', { scope: 'col' }, t(k))),
        ),
      ),
      h('tbody', {}, rows),
    ),
  );
}

function actions(s, execution) {
  if (!isAdmin() || s.status !== 'active') return null;
  const canExecute = execMode && execMode !== 'signals_only' && !execution;
  return h(
    'div',
    { class: 'detail-actions' },
    canExecute
      ? h(
          'button',
          {
            type: 'button',
            class: 'btn btn-primary btn-sm',
            'data-execute': '',
            onClick: () => execute(s),
          },
          t('signals.execute'),
        )
      : null,
    h(
      'button',
      {
        type: 'button',
        class: 'btn btn-danger btn-sm',
        'data-cancel': '',
        onClick: () => cancel(s),
      },
      t('signals.cancel'),
    ),
  );
}

function details(s, execution = null) {
  ladderHost = h('div', { class: 'ladder-host' }, ladder(s, store.get('tick')));
  const parts = [
    h(
      'header',
      { class: 'detail-head' },
      h(
        'div',
        { class: 'detail-title-row' },
        h(
          'span',
          { class: 'dir-pill', dataset: { dir: s.direction } },
          icon(s.direction === 'BUY' ? 'arrow-up' : 'arrow-down'),
          t(`direction.${s.direction}`),
        ),
        h(
          'h3',
          { class: 'detail-title' },
          strategyName(s.strategy),
          ' · ',
          h('span', { class: 'num' }, s.timeframe),
        ),
        statusBadge(s.status),
      ),
      h(
        'p',
        { class: 'muted text-sm detail-meta' },
        h('span', { class: 'num' }, formatDateTime(s.created_at)),
        ' · ',
        timeAgo(s.created_at),
      ),
      actions(s, execution),
    ),
    figures(s),
  ];
  if (s.status === 'rejected' && s.reject_reason) {
    parts.push(
      section(
        'signals.reject_reason',
        h('p', { class: 'reject-box' }, t(`reject.${s.reject_reason}`)),
      ),
    );
  }
  parts.push(section('signals.ladder', ladderHost));
  if (s.reasons?.length) {
    parts.push(
      section(
        'signals.reasons',
        h(
          'ul',
          { class: 'reason-list' },
          s.reasons.map((r) => h('li', {}, reasonText(r))),
        ),
      ),
    );
  }
  parts.push(
    section(
      'signals.explanation',
      h(
        'p',
        { class: s.explanation ? 'explanation' : 'muted' },
        // Only active signals get an explanation; a rejected one shows its reason instead.
        s.explanation ??
          t(s.status === 'rejected' ? 'signals.no_explanation_rejected' : 'signals.no_explanation'),
      ),
    ),
  );
  agentsHost = h('div', { class: 'agents', 'data-agents': '' });
  renderAgents(s);
  parts.push(section('agents.title', agentsHost));
  if (execution) parts.push(executionSection(execution));
  if (s.strategies?.length) {
    parts.push(
      section(
        'signals.votes',
        miniTable(
          {},
          [
            'signals.col_strategy',
            'signals.col_direction',
            'signals.v_weight',
            'signals.col_confidence',
          ],
          s.strategies.map((v) =>
            h(
              'tr',
              {},
              h('td', {}, strategyName(v.name)),
              h('td', {}, directionLabel(v.direction ?? s.direction)),
              h('td', { class: 'num' }, formatNumber(v.weight)),
              h('td', { class: 'num' }, formatPercent(v.confidence, { digits: 0 })),
            ),
          ),
        ),
      ),
    );
  }
  if (s.audit?.length) {
    parts.push(
      section(
        'signals.audit',
        miniTable(
          { 'data-audit': '' },
          ['signals.a_time', 'signals.a_action', 'signals.a_actor', 'signals.a_reason'],
          s.audit.map((a) =>
            h(
              'tr',
              {},
              h('td', { class: 'num' }, formatDateTime(a.time)),
              h('td', {}, actionLabel(a.action)),
              h('td', { class: 'mono text-xs' }, a.actor),
              h('td', {}, reasonLabel(a.reason)),
            ),
          ),
        ),
      ),
    );
  }
  return h('div', { class: 'detail', 'data-signal-detail': s.id }, parts);
}

function detailLoading() {
  return h(
    'div',
    { class: 'detail detail-loading', 'aria-busy': 'true' },
    h('span', { class: 'visually-hidden' }, t('common.loading')),
    h('span', { class: 'skeleton skeleton-title' }),
    h('span', { class: 'skeleton' }),
    h('span', { class: 'skeleton skeleton-block' }),
    h('span', { class: 'skeleton' }),
  );
}

function detailError(err, id) {
  const missing = err.status === 404;
  return h(
    'div',
    { class: 'empty-state', role: 'alert' },
    icon(missing ? 'info' : 'warning'),
    h('p', {}, missing ? t('signals.not_found') : errorText(err)),
    missing
      ? null
      : h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => openDetails(id) },
          t('common.retry'),
        ),
  );
}

async function openDetails(id, { quiet = false } = {}) {
  const seq = ++detailSeq;
  if (!quiet || !current) showDetail(detailLoading());
  const admin = isAdmin();
  try {
    const [signal, executions, status, settings] = await Promise.all([
      api.get(`/signals/${encodeURIComponent(id)}`),
      admin
        ? api.get('/executions', { query: { signal_id: id } }).catch(() => ({ items: [] }))
        : { items: [] },
      admin ? api.get('/execution/status').catch(() => null) : null,
      admin && riskPercent === null ? api.get('/settings').catch(() => null) : null,
    ]);
    if (seq !== detailSeq) return;
    execMode = status?.mode ?? null;
    broker = status?.broker ?? null;
    riskPercent ??= settings?.risk_percent ?? null;
    current = { signal, execution: executions.items[0] ?? null };
    showDetail(details(current.signal, current.execution));
    loadAgents(id);
  } catch (err) {
    if (seq !== detailSeq) return;
    current = null;
    ladderHost = null;
    showDetail(detailError(err, id));
  }
}

// --- Agents committee (GET /agents/reviews?signal_id) ----------------------------------------

const ANALYSTS = ['regime', 'news', 'setup', 'risk'];
// Each analyst's own verdict fields (app.ai.agents.stages), shown translated beside its score.
const AGENT_FIELDS = {
  regime: ['regime', 'style_fit'],
  news: ['event_risk', 'gold_bias'],
  setup: ['quality'],
  risk: ['risk_level', 'size'],
};
const DECISION_TONE = { enter: 'success', skip: 'danger', unavailable: 'neutral' };
const AGENT_ERRORS = new Set([
  'no_key',
  'timeout',
  'budget',
  'daily_cap',
  'api_error',
  'bad_output',
  'no_facts',
]);

async function loadAgents(id) {
  const seq = ++agentsSeq;
  // A quiet reload of the same signal keeps the verdict on screen.
  if (agents.id !== id || agents.state !== 'ready') {
    agents = { id, state: 'loading', review: null };
    renderAgents();
  }
  try {
    const data = await api.get('/agents/reviews', { query: { signal_id: id, limit: 1 } });
    if (seq !== agentsSeq) return;
    agents = { id, state: 'ready', review: data.items?.[0] ?? null };
  } catch {
    if (seq !== agentsSeq || (agents.id === id && agents.state === 'ready')) return;
    agents = { id, state: 'error', review: null };
  }
  renderAgents();
}

/** The stage's error code in words (known codes), else a generic "internal error". */
function agentError(code) {
  return t(AGENT_ERRORS.has(code) ? `agents.err_${code}` : 'agents.err_other');
}

function stanceOf(score) {
  if (score > 0) return 'for';
  if (score < 0) return 'against';
  return 'neutral';
}

/** Score −1..+1 as a bar diverging from the middle, the signed number and the stance in words. */
function agentScore(score) {
  const stance = stanceOf(score);
  const value = formatNumber(score, { digits: 2, sign: true });
  return h(
    'span',
    { class: 'agent-score', dataset: { stance }, title: t('agents.score_aria', { score: value }) },
    h(
      'span',
      { class: 'score-bar', 'aria-hidden': 'true' },
      h('span', {
        class: 'score-fill',
        style: { '--score': String(Math.min(1, Math.abs(score))) },
      }),
    ),
    h('span', { class: 'num' }, value),
    h('span', { class: 'agent-stance' }, t(`agents.stance_${stance}`)),
  );
}

/** The model's own lines (English), as a left-to-right note even inside an Arabic page. */
function notes(items) {
  return h(
    'div',
    { class: 'agent-notes', lang: 'en', dir: 'ltr' },
    h(
      'ul',
      { class: 'agent-lines' },
      items.map((line) => h('li', {}, line)),
    ),
  );
}

function analystRow(stage, st) {
  const name = h('h6', { class: 'agent-name' }, t(`agents.stage_${stage}`));
  if (!st?.ok) {
    return h(
      'li',
      { class: 'agent-row', dataset: { stage, stance: 'unavailable' } },
      h('div', { class: 'agent-top' }, name, badge('neutral', t('agents.no_answer'))),
      h('p', { class: 'agent-summary muted' }, agentError(st?.error)),
    );
  }
  const a = st.answer ?? {};
  const facts = (AGENT_FIELDS[stage] ?? [])
    .filter((f) => a[f])
    .map((f) =>
      h(
        'li',
        { dataset: { field: f } },
        h('span', { class: 'muted' }, t(`agents.f_${f}`)),
        ' ',
        t(`agents.v_${f}_${a[f]}`),
      ),
    );
  const analysis = a.analysis ?? [];
  const flags = a.flags ?? [];
  return h(
    'li',
    { class: 'agent-row', dataset: { stage, stance: stanceOf(a.score ?? 0) } },
    h(
      'div',
      { class: 'agent-top' },
      name,
      typeof a.score === 'number' ? agentScore(a.score) : null,
    ),
    facts.length || flags.length
      ? h(
          'ul',
          { class: 'agent-facts', role: 'list' },
          facts,
          flags.map((f) =>
            h(
              'li',
              { class: 'agent-flag', lang: 'en', dir: 'auto' },
              icon('warning', { label: t('agents.flags') }),
              f,
            ),
          ),
        )
      : null,
    a.summary_ar
      ? h('p', { class: 'agent-summary', lang: 'ar', dir: 'auto' }, ...bidiText(a.summary_ar))
      : null,
    analysis.length
      ? h(
          'details',
          { class: 'agent-more' },
          h('summary', {}, t('agents.details')),
          notes(analysis),
        )
      : null,
  );
}

/** What the verdict did to the signal: nothing in shadow mode; in gate mode, let it through or not. */
function modeNote(review, s) {
  if (review.mode === 'gate') {
    if (review.decision !== 'unavailable') return t(`agents.gate_note_${review.decision}`);
    return t(
      s?.reject_reason === 'AGENT_VETO'
        ? 'agents.gate_note_unavailable_blocked'
        : 'agents.gate_note_unavailable_passed',
    );
  }
  return t('agents.shadow_note');
}

function verdictBlock(review, s) {
  const judge = review.stages?.judge;
  const answer = judge?.ok ? (judge.answer ?? {}) : {};
  const caseFor = answer.case_for ?? [];
  const caseAgainst = answer.case_against ?? [];
  const decision = DECISION_TONE[review.decision] ? review.decision : 'unavailable';
  const summary = review.summary ?? answer.summary_ar;
  return h(
    'div',
    { class: 'agents-verdict', dataset: { decision, mode: review.mode } },
    h(
      'div',
      { class: 'agents-verdict-head' },
      h('h5', { class: 'agents-judge' }, t('agents.stage_judge')),
      badge(DECISION_TONE[decision], t(`agents.decision_${decision}`)),
      typeof review.confidence === 'number'
        ? h(
            'span',
            { class: 'agents-confidence text-sm' },
            h('span', { class: 'muted' }, t('agents.confidence')),
            ' ',
            h('span', { class: 'num' }, formatPercent(review.confidence, { digits: 0 })),
          )
        : null,
      badge(review.mode === 'gate' ? 'warning' : 'info', t(`agents.mode_${review.mode}`)),
    ),
    summary
      ? h('p', { class: 'agents-summary', lang: 'ar', dir: 'auto' }, ...bidiText(summary))
      : decision === 'unavailable'
        ? h(
            'p',
            { class: 'agents-summary muted' },
            t('agents.judge_unavailable', { reason: agentError(judge?.error) }),
          )
        : null,
    h(
      'p',
      { class: 'agents-mode-note', 'data-mode-note': '' },
      icon('info'),
      h('span', {}, modeNote(review, s)),
    ),
    caseFor.length || caseAgainst.length
      ? h(
          'details',
          { class: 'agent-more' },
          h('summary', {}, t('agents.judge_details')),
          h(
            'div',
            { class: 'agents-cases' },
            caseFor.length
              ? h(
                  'div',
                  { dataset: { case: 'for' } },
                  h('h6', {}, t('agents.case_for')),
                  notes(caseFor),
                )
              : null,
            caseAgainst.length
              ? h(
                  'div',
                  { dataset: { case: 'against' } },
                  h('h6', {}, t('agents.case_against')),
                  notes(caseAgainst),
                )
              : null,
          ),
        )
      : null,
  );
}

/** Fill the committee section of the open details from `agents` (loading, none, error, verdict). */
function renderAgents(s = current?.signal) {
  if (!agentsHost) return;
  const mine = s && agents.id === s.id;
  const state = mine ? agents.state : 'loading';
  agentsHost.setAttribute('aria-busy', String(state === 'loading'));
  agentsHost.dataset.state = state === 'ready' && !agents.review ? 'none' : state;
  if (state === 'loading') {
    agentsHost.replaceChildren(
      h('span', { class: 'visually-hidden' }, t('common.loading')),
      h('span', { class: 'skeleton' }),
      h('span', { class: 'skeleton' }),
    );
    return;
  }
  if (state === 'error') {
    agentsHost.replaceChildren(
      h(
        'div',
        { class: 'agents-message', role: 'alert' },
        icon('warning'),
        h('span', {}, t('agents.error')),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => loadAgents(s.id) },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  const review = agents.review;
  if (!review) {
    agentsHost.replaceChildren(
      h('p', { class: 'agents-message muted' }, icon('info'), h('span', {}, t('agents.none'))),
    );
    return;
  }
  const hasDetails = ANALYSTS.some((stage) => review.stages?.[stage]?.answer?.analysis?.length);
  agentsHost.replaceChildren(
    verdictBlock(review, s),
    h('h5', { class: 'agents-sub' }, t('agents.analysts')),
    h(
      'ul',
      { class: 'agent-list', role: 'list' },
      ANALYSTS.map((stage) => analystRow(stage, review.stages?.[stage])),
    ),
    h(
      'p',
      { class: 'agents-foot muted text-xs' },
      typeof review.elapsed_ms === 'number'
        ? h(
            'span',
            {},
            ...bidiText(
              t('agents.elapsed', { s: formatNumber(review.elapsed_ms / 1000, { digits: 1 }) }),
            ),
          )
        : null,
      hasDetails ? h('span', {}, t('agents.models_note')) : null,
    ),
  );
}

/**
 * Approximate size on the broker's equity — same rule as app.risk.sizing: risk % of equity over
 * the stop distance (100 oz per lot), rounded down to 0.01 lot. The worker recomputes it exactly
 * at the fill price.
 */
function liveSize(s) {
  const equity = broker?.equity ?? broker?.balance;
  const stop = Math.abs(s.entry - s.stop_loss);
  if (!equity || !stop || !riskPercent) return null;
  const lots = Math.floor((equity * riskPercent) / 100 / (stop * 100) / 0.01) * 0.01;
  return { lots, risk: lots * stop * 100 };
}

async function execute(s) {
  const size = liveSize(s);
  if (size && size.lots < 0.01) {
    toast(t('reject.RISK_BELOW_MIN_LOT'), { type: 'error' });
    return;
  }
  const body = size
    ? t('signals.execute_body', {
        lots: formatNumber(size.lots),
        risk: formatMoney(size.risk),
        account: broker?.account ?? '',
      })
    : t('signals.execute_body_simple', { account: broker?.account ?? '' });
  const ok = await confirmDialog({
    title: t('signals.execute_title'),
    body,
    confirmText: t('signals.execute'),
  });
  if (!ok) return;
  try {
    await api.post(`/signals/${encodeURIComponent(s.id)}/execute`);
    toast(t('signals.execute_sent'), { type: 'info' });
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  }
}

async function cancel(s) {
  const ok = await confirmDialog({
    title: t('signals.cancel_title'),
    body: t('signals.cancel_body'),
    confirmText: t('signals.cancel'),
    danger: true,
  });
  if (!ok) return;
  try {
    await api.post(`/signals/${encodeURIComponent(s.id)}/cancel`);
    toast(t('signals.cancelled'), { type: 'success' });
    await load({ quiet: true });
    if (selectedId === s.id) openDetails(s.id, { quiet: true });
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  }
}

// --- Live ----------------------------------------------------------------------------------

socket.on('execution.result', (r) => {
  if (r.ok)
    toast(t('signals.execute_done', { ticket: r.execution?.ticket ?? '' }), { type: 'success' });
  else
    toast(hasKey(`errors.${r.code}`) ? errorLabel(r.code) : t('common.error_generic'), {
      type: 'error',
    });
  if (selectedId && r.signal_id === selectedId) openDetails(selectedId, { quiet: true });
  load({ quiet: true });
});

// New signals join the top of the list; the selection and the keyboard focus stay where they are.
// The events carry the whole signal (signal_to_dict), so no reload is needed for a new one.
function matchesFilters(s) {
  const f = readFilters();
  const time = Date.parse(s.candle_time ?? s.created_at);
  if (statusFilter.size && !statusFilter.has(s.status)) return false;
  if (f.strategy && s.strategy !== f.strategy) return false;
  if (f.direction && s.direction !== f.direction) return false;
  if (f.from && time < Date.parse(zonedDayStart(f.from))) return false;
  if (f.to && time > Date.parse(lastSecondOf(f.to))) return false;
  return true;
}

socket.on('signal.created', (s) => {
  if (!s?.id || items.some((x) => x.id === s.id)) return;
  arrivedAt.set(s.id, Date.now());
  if (listView === 'loading' || !matchesFilters(s)) return;
  items = [s, ...items];
  total += 1;
  renderList('ready');
});

let reloadTimer = null;
socket.on('signal.updated', (s) => {
  if (!s?.id) return;
  // Patch the row now; a quiet reload then re-applies the filters (a status may have changed).
  const i = items.findIndex((x) => x.id === s.id);
  if (i >= 0) {
    items = items.with(i, { ...items[i], ...s });
    renderList('ready');
  }
  clearTimeout(reloadTimer);
  reloadTimer = setTimeout(() => load({ quiet: true }), 300);
  if (selectedId && s.id === selectedId) openDetails(selectedId, { quiet: true });
});

// Relative ages ("12 min ago") and the "new" marks age with the clock.
setInterval(() => {
  if (items.length) renderList('ready');
}, 60000);

document.addEventListener('languagechange', () => {
  renderFilterOptions();
  if (listView !== 'loading') renderList(listView);
  if (current) showDetail(details(current.signal, current.execution));
  else if (!selectedId) clearDetails();
});

// --- Start ---------------------------------------------------------------------------------

strategies = await api
  .get('/strategies')
  .then((list) => list.map((s) => s.name))
  .catch(() => []);
const params = new URLSearchParams(location.search);
writeFilters(Object.fromEntries(['status', ...FIELDS].map((k) => [k, params.get(k) ?? ''])));
renderFilterOptions();
// The selection: the hash, or ?id= from older links (the dashboard, Telegram).
const initial = hashId() ?? params.get('id');
if (initial && !location.hash) {
  history.replaceState(
    null,
    '',
    `${location.pathname}${location.search}#${encodeURIComponent(initial)}`,
  );
}
selectedId = initial;
if (initial) openDetails(initial);
else clearDetails();
await load();
// Wide screens: open the newest signal instead of an empty detail panel (phones keep the list,
// where the detail would cover it in a drawer).
if (!selectedId && !narrow.matches && items.length) {
  history.replaceState(
    null,
    '',
    `${location.pathname}${location.search}#${encodeURIComponent(items[0].id)}`,
  );
  select(items[0].id);
}
