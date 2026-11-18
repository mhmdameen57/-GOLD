// Signals (P4-T15): filterable table (filters live in the URL), details drawer with reasons,
// votes, sizing, virtual outcome and the decision log from the audit trail. P5: an "execute"
// button (semi-auto) with a confirmation sized on the live broker balance, and the execution.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import {
  formatDateTime,
  formatMoney,
  formatNumber,
  formatPercent,
  formatPrice,
  zonedDayStart,
} from '../core/format.js';
import { hasKey, t } from '../core/i18n.js';
import { directionLabel, rMultiple, statusBadge, strategyName, timeAgo } from '../core/ui.js';

const { socket } = await boot();
const { toast } = await import('../components/app-toast.js');
const { confirmDialog } = await import('../components/app-modal.js');

const $ = (sel) => document.querySelector(sel);
const form = $('[data-filters]');
const table = $('[data-table]');
const drawer = $('[data-drawer]');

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
// Filled from GET /strategies: every registered strategy, not a fixed list.
let strategies = [];
const FILTERS = ['status', 'strategy', 'direction', 'from', 'to'];
let openId = null;
let total = 0;

// --- Filters <-> URL -----------------------------------------------------------------------

function option(value, label) {
  return h('option', { value }, label);
}

function renderFilterOptions() {
  const keep = readFilters();
  form.elements.status.replaceChildren(
    option('', t('common.all')),
    ...STATUSES.map((s) => option(s, t(`status.${s}`))),
  );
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
}

function readFilters() {
  return Object.fromEntries(FILTERS.map((k) => [k, form.elements[k].value]));
}

function writeFilters(values) {
  for (const k of FILTERS) form.elements[k].value = values[k] ?? '';
  limitDates();
}

/** The "to" date can never be before the "from" date (and the reverse). */
function limitDates() {
  form.elements.to.min = form.elements.from.value;
  form.elements.from.max = form.elements.to.value;
}

function syncUrl() {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(readFilters())) if (v) params.set(k, v);
  if (openId) params.set('id', openId);
  const qs = params.toString();
  history.replaceState(null, '', qs ? `?${qs}` : location.pathname);
}

// --- Table ---------------------------------------------------------------------------------

function outcomeCell(s) {
  if (s.result_r !== null && s.result_r !== undefined) return rMultiple(s.result_r);
  if (s.outcome && s.outcome !== 'pending') return t(`outcome.${s.outcome}`);
  return h('span', { class: 'muted' }, '—');
}

table.setAttribute('empty-key', 'table.empty');
table.columns = [
  {
    key: 'candle_time',
    labelKey: 'signals.col_time',
    sortable: true,
    render: (s) => timeAgo(s.created_at),
  },
  {
    key: 'timeframe',
    labelKey: 'signals.col_tf',
    render: (s) => h('span', { class: 'num' }, s.timeframe),
  },
  {
    key: 'direction',
    labelKey: 'signals.col_direction',
    sortable: true,
    render: (s) => directionLabel(s.direction),
  },
  {
    key: 'strategy',
    labelKey: 'signals.col_strategy',
    sortable: true,
    render: (s) => strategyName(s.strategy),
  },
  {
    key: 'entry',
    labelKey: 'signals.col_entry',
    align: 'end',
    render: (s) => h('span', { class: 'num' }, formatPrice(s.entry)),
  },
  {
    key: 'stop_loss',
    labelKey: 'signals.col_sl',
    align: 'end',
    render: (s) => h('span', { class: 'num' }, formatPrice(s.stop_loss)),
  },
  {
    key: 'risk_reward',
    labelKey: 'signals.col_rr',
    align: 'end',
    sortable: true,
    render: (s) => h('span', { class: 'num' }, formatNumber(s.risk_reward)),
  },
  {
    key: 'confidence',
    labelKey: 'signals.col_confidence',
    align: 'end',
    sortable: true,
    render: (s) => h('span', { class: 'num' }, formatPercent(s.confidence, { digits: 0 })),
  },
  {
    key: 'status',
    labelKey: 'signals.col_status',
    sortable: true,
    render: (s) => statusBadge(s.status),
  },
  { key: 'result_r', labelKey: 'signals.col_result', align: 'end', render: outcomeCell },
];

/** The last second of ymd in the user's zone (the API's `to` is inclusive). */
function lastSecondOf(ymd) {
  const next = zonedDayStart(ymd, { nextDay: true });
  return next && new Date(Date.parse(next) - 1000).toISOString();
}

async function load() {
  const f = readFilters();
  table.state = 'loading';
  try {
    const data = await api.get('/signals', {
      query: {
        status: f.status,
        strategy: f.strategy,
        direction: f.direction,
        // Whole days in the user's time zone (Settings), not UTC days.
        from: f.from ? zonedDayStart(f.from) : undefined,
        to: f.to ? lastSecondOf(f.to) : undefined,
        limit: 200,
      },
    });
    table.rows = data.items;
    total = data.total;
    $('[data-count]').textContent = t('signals.count', { count: total });
  } catch {
    table.state = 'error';
  }
}

form.addEventListener('change', (e) => {
  // A range typed backwards: move the other end instead of returning nothing.
  const { from, to } = form.elements;
  if (from.value && to.value && from.value > to.value) {
    if (e.target === from) to.value = from.value;
    else from.value = to.value;
  }
  limitDates();
  syncUrl();
  load();
});
form.addEventListener('reset', () =>
  setTimeout(() => {
    limitDates();
    syncUrl();
    load();
  }),
);
table.addEventListener('retry', load);
table.addEventListener('row-select', (e) => openDetails(e.detail.id));

// --- Details drawer ------------------------------------------------------------------------

function section(titleKey, ...content) {
  return h('section', { class: 'drawer-section' }, h('h3', {}, t(titleKey)), content);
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
  if (e.error_code)
    rows.push([
      'signals.x_error',
      hasKey(`errors.${e.error_code}`) ? t(`errors.${e.error_code}`) : e.error_code,
    ]);
  return section(
    'signals.execution',
    h(
      'dl',
      { class: 'broker-list', 'data-execution': '' },
      rows.map(([k, v]) => h('div', { class: 'broker-row' }, h('dt', {}, t(k)), h('dd', {}, v))),
    ),
  );
}

function details(s, execution = null) {
  const card = document.createElement('signal-card');
  card.signal = s;
  const parts = [card];

  if (s.status === 'rejected' && s.reject_reason) {
    parts.push(
      section(
        'signals.reject_reason',
        h('p', { class: 'reject-box' }, t(`reject.${s.reject_reason}`)),
      ),
    );
  }
  if (s.lots) {
    parts.push(
      section(
        'signals.sizing',
        h(
          'p',
          { class: 'num' },
          t('signals.lots', { lots: formatNumber(s.lots), amount: formatMoney(s.risk_amount) }),
        ),
      ),
    );
  }
  if (s.outcome && s.outcome !== 'pending') {
    parts.push(
      section(
        'signals.outcome',
        h(
          'p',
          {},
          t(`outcome.${s.outcome}`),
          s.result_r !== null && s.result_r !== undefined ? ' · ' : '',
          s.result_r !== null && s.result_r !== undefined ? rMultiple(s.result_r) : '',
        ),
      ),
    );
  }
  parts.push(
    section(
      'signals.explanation',
      h(
        'p',
        { class: s.explanation ? '' : 'muted' },
        // Only active signals get an explanation; a rejected one shows its reason instead.
        s.explanation ??
          t(s.status === 'rejected' ? 'signals.no_explanation_rejected' : 'signals.no_explanation'),
      ),
    ),
  );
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
  if (s.strategies?.length) {
    parts.push(
      section(
        'signals.votes',
        h(
          'table',
          { class: 'mini-table' },
          h(
            'thead',
            {},
            h(
              'tr',
              {},
              h('th', { scope: 'col' }, t('signals.col_strategy')),
              h('th', { scope: 'col' }, t('signals.col_direction')),
              h('th', { scope: 'col' }, t('signals.v_weight')),
              h('th', { scope: 'col' }, t('signals.col_confidence')),
            ),
          ),
          h(
            'tbody',
            {},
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
      ),
    );
  }
  if (s.audit?.length) {
    parts.push(
      section(
        'signals.audit',
        h(
          'table',
          { class: 'mini-table', 'data-audit': '' },
          h(
            'thead',
            {},
            h(
              'tr',
              {},
              h('th', { scope: 'col' }, t('signals.a_time')),
              h('th', { scope: 'col' }, t('signals.a_action')),
              h('th', { scope: 'col' }, t('signals.a_actor')),
              h('th', { scope: 'col' }, t('signals.a_reason')),
            ),
          ),
          h(
            'tbody',
            {},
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
      ),
    );
  }
  if (execution) parts.push(executionSection(execution));
  if (s.status === 'active') {
    const canExecute = execMode && execMode !== 'signals_only' && !execution;
    parts.push(
      h(
        'div',
        { class: 'row' },
        canExecute
          ? h(
              'button',
              { type: 'button', class: 'btn', 'data-execute': '', onClick: () => execute(s) },
              t('signals.execute'),
            )
          : null,
        h(
          'button',
          { type: 'button', class: 'btn btn-danger', 'data-cancel': '', onClick: () => cancel(s) },
          t('signals.cancel'),
        ),
      ),
    );
  }
  return h('div', { class: 'stack' }, parts);
}

function reasonText(r) {
  const params = { ...(r.params ?? {}) };
  if (params.session) params.session = t(`session.${params.session}`);
  if (params.side) params.side = t(`side.${params.side}`);
  return t(`reason.${r.code}`, params);
}

async function openDetails(id) {
  openId = id;
  syncUrl();
  const loading = h('p', { class: 'muted' }, t('common.loading'));
  if (!drawer.isOpen) {
    drawer.open({ title: t('signals.details'), content: loading }).then(() => {
      openId = null;
      syncUrl();
    });
  } else {
    drawer.update(loading);
  }
  try {
    const [signal, executions, status, settings] = await Promise.all([
      api.get(`/signals/${encodeURIComponent(id)}`),
      api.get('/executions', { query: { signal_id: id } }).catch(() => ({ items: [] })),
      api.get('/execution/status').catch(() => null),
      riskPercent === null ? api.get('/settings').catch(() => null) : null,
    ]);
    execMode = status?.mode ?? null;
    broker = status?.broker ?? null;
    riskPercent ??= settings?.risk_percent ?? null;
    drawer.update(details(signal, executions.items[0] ?? null));
  } catch (err) {
    drawer.update(
      h('p', { class: 'muted' }, err.status === 404 ? t('signals.not_found') : errorText(err)),
    );
  }
}

let execMode = null;
let broker = null;
let riskPercent = null;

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

socket.on('execution.result', (r) => {
  if (r.ok)
    toast(t('signals.execute_done', { ticket: r.execution?.ticket ?? '' }), { type: 'success' });
  else
    toast(hasKey(`errors.${r.code}`) ? t(`errors.${r.code}`) : t('common.error_generic'), {
      type: 'error',
    });
  if (openId && r.signal_id === openId) openDetails(openId);
  load();
});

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
    await load();
    if (openId === s.id) openDetails(s.id);
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  }
}

// --- Live ----------------------------------------------------------------------------------

let reloadTimer = null;
function scheduleReload(signal) {
  clearTimeout(reloadTimer);
  reloadTimer = setTimeout(load, 300);
  if (openId && signal?.id === openId) openDetails(openId);
}
socket.on('signal.created', scheduleReload);
socket.on('signal.updated', scheduleReload);

document.addEventListener('languagechange', () => {
  renderFilterOptions();
  if (openId) openDetails(openId);
  const count = $('[data-count]');
  if (table.rows) count.textContent = t('signals.count', { count: total });
});

// --- Start ---------------------------------------------------------------------------------

strategies = await api
  .get('/strategies')
  .then((list) => list.map((s) => s.name))
  .catch(() => []);
renderFilterOptions();
const params = new URLSearchParams(location.search);
writeFilters(Object.fromEntries(FILTERS.map((k) => [k, params.get(k) ?? ''])));
await load();
if (params.get('id')) openDetails(params.get('id'));
