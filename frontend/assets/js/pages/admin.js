// Admin (P4-T20): service heartbeats, data freshness, users (status and role), and which keys
// and accounts are connected. The API enforces the admin role; the page only reflects a 403.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import { formatMoney } from '../core/format.js';
import { t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { badge, bidiText, timeAgo } from '../core/ui.js';

await boot();
const { toast } = await import('../components/app-toast.js');
const { confirmDialog } = await import('../components/app-modal.js');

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
  const roleKey = u.role === 'admin' ? 'admin.make_user' : 'admin.make_admin';
  return h(
    'span',
    { class: 'user-actions' },
    h(
      'button',
      {
        type: 'button',
        class: 'btn btn-secondary btn-sm',
        'aria-label': `${t(roleKey)} ${u.email}`,
        onClick: (e) => changeRole(u, e.currentTarget),
      },
      t(roleKey),
    ),
    h(
      'button',
      {
        type: 'button',
        class: 'btn btn-secondary btn-sm',
        'aria-label': `${t(u.is_active ? 'admin.deactivate' : 'admin.activate')} ${u.email}`,
        onClick: () => toggleUser(u),
      },
      t(u.is_active ? 'admin.deactivate' : 'admin.activate'),
    ),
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

async function changeRole(u, opener) {
  const role = u.role === 'admin' ? 'user' : 'admin';
  const ok = await confirmDialog({
    title: t('admin.role_title', { email: u.email }),
    body: t(role === 'admin' ? 'admin.role_to_admin' : 'admin.role_to_user'),
    confirmText: t(role === 'admin' ? 'admin.make_admin' : 'admin.make_user'),
    danger: role === 'admin',
    opener,
  });
  if (!ok) return;
  try {
    await api.patch(`/admin/users/${encodeURIComponent(u.id)}`, { role });
    toast(t('admin.user_updated'), { type: 'success' });
    await load();
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  }
}

// --- Connections and keys (read-only: the values stay in backend/.env) ------------------------

const setBadge = (on) => badge(on ? 'success' : 'neutral', t(on ? 'admin.set' : 'admin.not_set'));

function group(titleKey, rows) {
  return h(
    'section',
    { class: 'integration' },
    h('h3', {}, t(titleKey)),
    h(
      'dl',
      {},
      ...rows
        .filter(Boolean)
        .map(([key, value]) => h('div', {}, h('dt', {}, t(key)), h('dd', {}, value))),
    ),
  );
}

const ltr = (text) => h('span', { dir: 'ltr' }, text);

function renderIntegrations(integ) {
  const box = $('[data-integrations]');
  if (!integ) {
    box.replaceChildren();
    return;
  }
  const { ai, mt5, keys } = integ;
  const rate = ai.today.calls ? ai.today.ok / ai.today.calls : 1;
  const acc = mt5.account;
  let connected;
  if (!acc) connected = badge('danger', t('admin.i_not_connected'));
  else if (!mt5.matches) connected = badge('warning', t('admin.i_mismatch'));
  else connected = ltr(`${acc.login} @ ${acc.server}${acc.company ? ` — ${acc.company}` : ''}`);

  box.replaceChildren(
    group('admin.i_ai', [
      ['admin.i_provider', ltr(ai.host ? `${ai.provider} · ${ai.host}` : ai.provider)],
      ['admin.i_key', setBadge(ai.key_set)],
      ['admin.i_model_fast', ltr(ai.models.fast)],
      ['admin.i_model_smart', ltr(ai.models.smart)],
      ['admin.i_fallbacks', ai.fallbacks.length ? ltr(ai.fallbacks.join(', ')) : t('admin.none')],
      [
        'admin.i_today',
        badge(
          rate >= 0.8 ? 'success' : rate >= 0.5 ? 'warning' : 'danger',
          t('admin.i_today_value', { ok: ai.today.ok, calls: ai.today.calls }),
        ),
      ],
    ]),
    group('admin.i_mt5', [
      ['admin.i_expected', ltr(mt5.login ? `${mt5.login} @ ${mt5.server}` : t('admin.not_set'))],
      ['admin.i_connected', connected],
      acc && [
        'admin.i_type',
        badge(acc.demo ? 'neutral' : 'danger', t(acc.demo ? 'settings.demo' : 'settings.live')),
      ],
      acc && ['admin.i_balance', `${formatMoney(acc.balance)} ${acc.currency}`],
      acc && ['admin.i_leverage', ltr(`1:${acc.leverage}`)],
      acc && [
        'admin.i_trading',
        badge(
          acc.trade_allowed ? 'success' : 'neutral',
          t(acc.trade_allowed ? 'settings.trade_allowed' : 'settings.trade_blocked'),
        ),
      ],
      ['admin.i_mode', t(`admin.mode_${mt5.mode}`)],
      ['admin.i_exec_password', setBadge(mt5.trading_password_set)],
      [
        'admin.i_live',
        badge(
          mt5.allow_live ? 'danger' : 'success',
          t(mt5.allow_live ? 'admin.live_allowed' : 'admin.live_blocked'),
        ),
      ],
    ]),
    group('admin.i_other', [
      ['admin.i_fred', setBadge(keys.fred)],
      ['admin.i_telegram', setBadge(keys.telegram)],
    ]),
  );
}

// --- Weekly learning report (app.ai.learning) ---------------------------------------------------

function renderLearning(report) {
  const box = $('[data-learning]');
  const at = $('[data-learning-at]');
  if (!report) {
    box.textContent = t('admin.learning_empty');
    at.textContent = '';
    return;
  }
  box.replaceChildren(...bidiText(report.text));
  // t() interpolates strings: pass the label, not the <time> element ("[object HTMLTimeElement]").
  at.textContent = t('admin.learning_at', { when: timeAgo(report.generated_at).textContent });
}

$('[data-learning-run]').addEventListener('click', async (e) => {
  const button = e.currentTarget;
  button.disabled = true;
  try {
    renderLearning(await api.post('/admin/learning-report', {}));
    toast(t('admin.learning_done'), { type: 'success' });
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  } finally {
    button.disabled = false;
  }
});

async function load() {
  for (const table of [services, sources, users]) table.state = 'loading';
  try {
    const data = await api.get('/admin/overview');
    services.rows = data.services;
    sources.rows = data.data_sources;
    users.rows = data.users;
    renderIntegrations(data.integrations);
    renderLearning(data.learning);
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
