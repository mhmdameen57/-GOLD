// Audit log (GET /audit, admins only): who did what, when, to which entity — filters, quick
// presets (kill switch history, failed logins…) and each entry's payload on demand.
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h, icon, onLanguageChange } from '../core/dom.js';
import { formatDateTime } from '../core/format.js';
import { hasKey, t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { timeAgo } from '../core/ui.js';

await boot();

const $ = (sel) => document.querySelector(sel);
const denied = $('[data-denied]');
const logCard = $('[data-log]');
const form = $('[data-filters]');
const results = $('[data-results]');
const countEl = $('[data-count]');
const presetsBox = $('[data-presets]');

const ENTITIES = [
  'system',
  'signal',
  'user',
  'settings',
  'engine_settings',
  'strategy',
  'telegram_link',
];
const ACTIONS = [
  'killswitch.activated',
  'killswitch.deactivated',
  'execution.kill_close',
  'execution.prop_limit',
  'signal.created',
  'signal.created_manually',
  'signal.rejected',
  'signal.expired',
  'signal.cancelled',
  'signal.outcome',
  'execution.queued',
  'execution.requested',
  'execution.order_placed',
  'execution.opened',
  'execution.refused',
  'execution.failed',
  'execution.unknown',
  'execution.modified',
  'execution.modify_refused',
  'execution.close_requested',
  'execution.cancel_requested',
  'trade.closed_manually',
  'trade.cancel_requested',
  'strategy.updated',
  'strategy.unhealthy',
  'strategy.recovered',
  'settings.updated',
  'user.updated',
  'auth.login',
  'auth.login_failed',
  'auth.2fa_failed',
  'auth.2fa_enabled',
  'auth.2fa_disabled',
  'auth.registered',
  'auth.logout',
  'auth.refresh_reuse',
  'telegram.linked',
];
const PRESETS = {
  kill_switch: { entity: 'system', entity_id: 'kill_switch' },
  failed_logins: { action: 'auth.login_failed' },
  rejected: { action: 'signal.rejected' },
  engine_settings: { entity: 'engine_settings' },
};
const LIMITS = ['100', '200', '500'];

const state = { rows: null, filters: {}, open: new Set() }; // rows: [] | 'error' | null

// --- Labels ----------------------------------------------------------------------------------

function actionLabel(action) {
  const key = String(action).replaceAll('.', '_');
  if (hasKey(`audit_action.${key}`)) return t(`audit_action.${key}`);
  if (hasKey(`audit.act.${key}`)) return t(`audit.act.${key}`);
  return null;
}

function actionCell(action) {
  const label = actionLabel(action);
  return h(
    'span',
    { class: 'au-action', dataset: { group: String(action).split('.')[0] } },
    label ? h('span', { class: 'au-action-label' }, label) : null,
    h('code', { class: 'au-code', dir: 'ltr' }, action),
  );
}

const entityLabel = (e) => (hasKey(`audit.entity.${e}`) ? t(`audit.entity.${e}`) : e);

function actorCell(actor) {
  const [kind, ...rest] = String(actor ?? '').split(':');
  const who = rest.join(':');
  const known = ['user', 'system', 'telegram', 'anonymous'].includes(kind);
  return h(
    'span',
    { class: 'au-actor' },
    h(
      'span',
      { class: 'au-actor-kind', dataset: { kind: known ? kind : 'other' } },
      known ? t(`audit.actor_${kind}`) : kind,
    ),
    who ? h('span', { class: 'au-code', dir: 'ltr' }, who) : null,
  );
}

function reasonCell(reason) {
  if (!reason) return h('span', { class: 'muted' }, '—');
  return h(
    'span',
    { class: 'au-reason' },
    hasKey(`reject.${reason}`) ? h('span', {}, t(`reject.${reason}`)) : null,
    h('code', { class: 'au-code', dir: 'ltr' }, reason),
  );
}

// --- Payload ---------------------------------------------------------------------------------

const show = (v) => (v !== null && typeof v === 'object' ? JSON.stringify(v) : String(v ?? '—'));

/** Field-by-field changes when the payload carries before/after (or settings' `changes`). */
function diffRows(payload) {
  if (payload?.before && payload?.after && typeof payload.before === 'object') {
    const keys = [...new Set([...Object.keys(payload.before), ...Object.keys(payload.after)])];
    return keys
      .filter((k) => JSON.stringify(payload.before[k]) !== JSON.stringify(payload.after[k]))
      .map((k) => [k, payload.before[k], payload.after[k]]);
  }
  if (payload?.changes && typeof payload.changes === 'object') {
    return Object.entries(payload.changes).map(([k, v]) =>
      Array.isArray(v) && v.length === 2 ? [k, v[0], v[1]] : [k, undefined, v],
    );
  }
  return null;
}

function payloadView(payload) {
  const diff = diffRows(payload);
  const parts = [];
  if (diff?.length) {
    parts.push(
      h(
        'table',
        { class: 'table au-diff' },
        h('caption', { class: 'visually-hidden' }, t('audit.changes')),
        h(
          'thead',
          {},
          h(
            'tr',
            {},
            h('th', { scope: 'col' }, t('audit.field')),
            h('th', { scope: 'col' }, t('audit.before')),
            h('th', { scope: 'col' }, t('audit.after')),
          ),
        ),
        h(
          'tbody',
          {},
          diff.map(([k, before, after]) =>
            h(
              'tr',
              {},
              h('th', { scope: 'row' }, h('code', { class: 'au-code', dir: 'ltr' }, k)),
              h('td', {}, h('code', { class: 'au-code au-before', dir: 'ltr' }, show(before))),
              h('td', {}, h('code', { class: 'au-code au-after', dir: 'ltr' }, show(after))),
            ),
          ),
        ),
      ),
    );
  }
  parts.push(
    h(
      'details',
      { class: 'au-raw', open: diff?.length ? null : true },
      h('summary', {}, t('audit.raw')),
      h('pre', { class: 'au-pre', dir: 'ltr', tabindex: '0' }, JSON.stringify(payload, null, 2)),
    ),
  );
  return parts;
}

// --- Table -----------------------------------------------------------------------------------

const COLS = ['time', 'actor', 'action', 'target', 'reason', 'details'];

function rowsFor(entry) {
  const hasPayload = entry.payload !== null && entry.payload !== undefined;
  const isOpen = state.open.has(entry.id);
  const detailId = `au-detail-${entry.id}`;
  const label = (k) => t(`audit.col_${k}`);
  const toggle = hasPayload
    ? h(
        'button',
        {
          type: 'button',
          class: 'btn btn-ghost btn-sm au-toggle',
          'aria-expanded': String(isOpen),
          'aria-controls': detailId,
          onClick: () => {
            if (state.open.has(entry.id)) state.open.delete(entry.id);
            else state.open.add(entry.id);
            const open = state.open.has(entry.id);
            toggle.setAttribute('aria-expanded', String(open));
            document.getElementById(detailId).hidden = !open;
          },
        },
        icon('chevron-end', { flip: true }),
        h('span', {}, t('audit.payload')),
      )
    : h('span', { class: 'muted' }, '—');
  const main = h(
    'tr',
    { class: 'au-row', dataset: { id: String(entry.id), entity: entry.entity ?? '' } },
    h(
      'td',
      { class: 'au-time', 'data-label': label('time') },
      h('bdi', {}, formatDateTime(entry.time)),
      h('span', { class: 'muted text-xs au-ago' }, timeAgo(entry.time)),
    ),
    h('td', { 'data-label': label('actor') }, actorCell(entry.actor)),
    h('td', { 'data-label': label('action') }, actionCell(entry.action)),
    h(
      'td',
      { 'data-label': label('target') },
      h(
        'span',
        { class: 'au-target' },
        h('span', {}, entry.entity ? entityLabel(entry.entity) : '—'),
        entry.entity_id ? h('code', { class: 'au-code', dir: 'ltr' }, entry.entity_id) : null,
      ),
    ),
    h('td', { 'data-label': label('reason') }, reasonCell(entry.reason)),
    h('td', { class: 'au-details', 'data-label': label('details') }, toggle),
  );
  if (!hasPayload) return [main];
  const detail = h(
    'tr',
    { class: 'au-detail', id: detailId, hidden: !isOpen },
    h(
      'td',
      { colspan: COLS.length },
      h('div', { class: 'au-detail-body' }, payloadView(entry.payload)),
    ),
  );
  return [main, detail];
}

function renderResults() {
  if (state.rows === null) {
    results.setAttribute('aria-busy', 'true');
    countEl.textContent = '';
    results.replaceChildren(
      ...Array.from({ length: 6 }, () => h('span', { class: 'skeleton au-skeleton' })),
    );
    return;
  }
  results.removeAttribute('aria-busy');
  if (state.rows === 'error') {
    countEl.textContent = '';
    results.replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        t('audit.error'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: load },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  const limit = Number(state.filters.limit ?? 100);
  countEl.textContent = t('audit.count', { count: state.rows.length });
  if (!state.rows.length) {
    const filtered = ['entity', 'entity_id', 'action'].some((k) => state.filters[k]);
    results.replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        t(filtered ? 'audit.empty_filtered' : 'audit.empty'),
        filtered
          ? h(
              'button',
              { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => apply({}) },
              t('audit.reset'),
            )
          : null,
      ),
    );
    return;
  }
  results.replaceChildren(
    ...(state.rows.length >= limit
      ? [h('p', { class: 'banner banner-info au-limit' }, t('audit.limit_hit', { limit }))]
      : []),
    h(
      'div',
      {
        class: 'table-scroll au-scroll',
        tabindex: '0',
        role: 'region',
        'aria-label': t('audit.log_title'),
      },
      h(
        'table',
        { class: 'table au-table' },
        h('caption', { class: 'visually-hidden' }, t('audit.log_title')),
        h(
          'thead',
          {},
          h(
            'tr',
            {},
            COLS.map((k) =>
              h(
                'th',
                { scope: 'col' },
                k === 'details'
                  ? h('span', { class: 'visually-hidden' }, t('audit.col_details'))
                  : t(`audit.col_${k}`),
              ),
            ),
          ),
        ),
        h('tbody', {}, state.rows.flatMap(rowsFor)),
      ),
    ),
  );
}

// --- Filters ---------------------------------------------------------------------------------

function renderFilterControls() {
  form.entity.replaceChildren(
    h('option', { value: '' }, t('audit.all_entities')),
    ...ENTITIES.map((e) => h('option', { value: e }, entityLabel(e))),
  );
  form.entity.value = state.filters.entity ?? '';
  $('[data-actions]').replaceChildren(
    ...ACTIONS.map((a) => h('option', { value: a }, actionLabel(a) ?? a)),
  );
  form.entity_id.value = state.filters.entity_id ?? '';
  form.action.value = state.filters.action ?? '';
  form.limit.value = LIMITS.includes(String(state.filters.limit))
    ? String(state.filters.limit)
    : '100';
  renderPresets();
}

function presetMatches(preset) {
  return ['entity', 'entity_id', 'action'].every(
    (k) => (state.filters[k] ?? '') === (preset[k] ?? ''),
  );
}

function renderPresets() {
  presetsBox.replaceChildren(
    ...Object.entries(PRESETS).map(([name, preset]) => {
      const pressed = presetMatches(preset);
      return h(
        'button',
        {
          type: 'button',
          class: 'chip',
          'aria-pressed': String(pressed),
          dataset: { preset: name },
          onClick: () =>
            apply(
              pressed ? { limit: state.filters.limit } : { ...preset, limit: state.filters.limit },
            ),
        },
        name === 'kill_switch' ? icon('power') : null,
        t(`audit.preset_${name}`),
      );
    }),
  );
}

function readUrl() {
  const p = new URLSearchParams(location.search);
  const f = {};
  for (const k of ['entity', 'entity_id', 'action', 'limit']) if (p.get(k)) f[k] = p.get(k);
  return f;
}

function writeUrl() {
  const url = new URL(location.href);
  for (const k of ['entity', 'entity_id', 'action', 'limit']) {
    if (state.filters[k] && !(k === 'limit' && String(state.filters[k]) === '100'))
      url.searchParams.set(k, state.filters[k]);
    else url.searchParams.delete(k);
  }
  history.replaceState(null, '', url);
}

function apply(filters) {
  state.filters = Object.fromEntries(
    Object.entries(filters).filter(([, v]) => v !== '' && v !== undefined && v !== null),
  );
  state.open.clear();
  writeUrl();
  renderFilterControls();
  load();
}

form.addEventListener('submit', (e) => {
  e.preventDefault();
  apply({
    entity: form.entity.value,
    entity_id: form.entity_id.value.trim(),
    action: form.action.value.trim(),
    limit: form.limit.value,
  });
});
$('[data-reset]').addEventListener('click', () => apply({}));

async function load() {
  state.rows = null;
  renderResults();
  try {
    state.rows = await api.get('/audit', {
      query: { ...state.filters, limit: state.filters.limit ?? 100 },
    });
  } catch (err) {
    if (err.status === 403) return showDenied();
    state.rows = 'error';
  }
  renderResults();
}

function showDenied() {
  logCard.hidden = true;
  denied.hidden = false;
}

// --- Start -----------------------------------------------------------------------------------

if (store.get('user')?.role !== 'admin') {
  showDenied();
} else {
  logCard.hidden = false;
  state.filters = readUrl();
  renderFilterControls();
  onLanguageChange(() => {
    renderFilterControls();
    renderResults();
  });
  load();
}
