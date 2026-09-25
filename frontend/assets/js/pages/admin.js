// Admin (P4-T20): service heartbeats, data freshness, users. The API enforces the admin role;
// the page only reflects a 403.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import { formatMoney } from '../core/format.js';
import { t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { badge, timeAgo } from '../core/ui.js';

await boot();
const { toast } = await import('../components/app-toast.js');

const $ = (sel) => document.querySelector(sel);
const services = $('[data-services]');
const sources = $('[data-sources]');
const users = $('[data-users]');
const TONES = { up: 'success', down: 'danger', unknown: 'neutral' };

services.columns = [
  { key: 'name', labelKey: 'admin.services', render: (s) => t(`admin.svc_${s.name}`) },
  {
    key: 'status',
    labelKey: 'signals.col_status',
    render: (s) =>
      h(
        'span',
        { class: 'stack-sm' },
        badge(TONES[s.status] ?? 'neutral', t(`admin.${s.status}`)),
        s.note === 'no_token'
          ? h('span', { class: 'muted text-xs' }, t('admin.note_no_token'))
          : null,
      ),
  },
  { key: 'last_seen', labelKey: 'admin.last_seen', render: (s) => timeAgo(s.last_seen) },
];

sources.columns = [
  { key: 'name', labelKey: 'admin.data', render: (s) => t(`admin.ds_${s.name}`) },
  {
    key: 'last_update',
    labelKey: 'admin.last_update',
    render: (s) =>
      s.last_update ? timeAgo(s.last_update) : h('span', { class: 'muted' }, t('common.never')),
  },
];

function userActions(u) {
  const me = store.get('user');
  if (u.email === me?.email) return h('span', { class: 'muted text-xs' }, t('admin.you'));
  return h(
    'button',
    {
      type: 'button',
      class: 'btn btn-secondary btn-sm',
      'aria-label': `${t(u.is_active ? 'admin.deactivate' : 'admin.activate')} ${u.email}`,
      onClick: () => toggleUser(u),
    },
    t(u.is_active ? 'admin.deactivate' : 'admin.activate'),
  );
}

users.columns = [
  {
    key: 'email',
    labelKey: 'admin.u_email',
    sortable: true,
    render: (u) => h('span', { dir: 'ltr' }, u.email),
  },
  { key: 'role', labelKey: 'admin.u_role', render: (u) => t(`admin.role_${u.role}`) },
  {
    key: 'two_factor_enabled',
    labelKey: 'admin.u_2fa',
    render: (u) => t(u.two_factor_enabled ? 'common.yes' : 'common.no'),
  },
  { key: 'last_login_at', labelKey: 'admin.u_last_login', render: (u) => timeAgo(u.last_login_at) },
  {
    key: 'is_active',
    labelKey: 'admin.u_active',
    render: (u) =>
      badge(
        u.is_active ? 'success' : 'neutral',
        t(u.is_active ? 'admin.active' : 'admin.disabled'),
      ),
  },
  { key: 'actions', labelKey: 'trades.col_actions', align: 'end', render: userActions },
];

async function toggleUser(u) {
  try {
    await api.patch(`/admin/users/${encodeURIComponent(u.id)}`, { is_active: !u.is_active });
    toast(t('admin.user_updated'), { type: 'success' });
    await load();
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  }
}

async function load() {
  for (const table of [services, sources, users]) table.state = 'loading';
  try {
    const data = await api.get('/admin/overview');
    services.rows = data.services;
    sources.rows = data.data_sources;
    users.rows = data.users;
    $('[data-tile="signals"]').setAttribute('value', String(data.signals_24h ?? 0));
    $('[data-tile="users"]').setAttribute('value', String(data.users.length));
    const ai = data.ai ?? {};
    const tile = $('[data-tile="ai"]');
    tile.setAttribute('value', formatMoney(ai.monthly_cost ?? 0));
    const calls = Object.values(ai.by_feature ?? {}).reduce((n, f) => n + f.calls, 0);
    tile.setAttribute(
      'hint',
      ai.configured
        ? t('admin.ai_hint', { budget: formatMoney(ai.budget ?? 0), calls })
        : t('admin.ai_off'),
    );
  } catch (err) {
    if (err.status === 403) {
      $('[data-content]').hidden = true;
      const banner = $('[data-forbidden]');
      banner.textContent = t('admin.forbidden');
      banner.hidden = false;
      return;
    }
    for (const table of [services, sources, users]) table.state = 'error';
  }
}

for (const table of [services, sources, users]) table.addEventListener('retry', load);
$('[data-refresh]').addEventListener('click', load);
await load();
setInterval(load, 30000);
