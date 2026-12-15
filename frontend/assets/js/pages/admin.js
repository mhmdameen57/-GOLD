// Admin (P4-T20, redesign 2026-12): a system health board. Services and data sources as a status
// grid (state, response time from /health, last heartbeat, note), AI usage against the monthly
// budget with the per-feature breakdown and feature switches, the weekly learning report with its
// suggestions, the agents committee (mode, keys, and how its verdicts turned out), connections and
// keys, and users. The API enforces the admin role; the page only
// reflects a 403.
import { api, request } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h, icon } from '../core/dom.js';
import { formatDateTime, formatMoney, formatNumber, formatPercent } from '../core/format.js';
import { hasKey, t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { badge, bidiText, rMultiple, timeAgo } from '../core/ui.js';

await boot();
const { toast } = await import('../components/app-toast.js');
const { confirmDialog } = await import('../components/app-modal.js');

const $ = (sel) => document.querySelector(sel);
const users = $('[data-users]');
const TONES = { up: 'success', down: 'danger', unknown: 'neutral' };
let last = null; // the last overview that loaded
let health = null; // GET /health: response time and error per dependency

const label = (prefix, name) => (hasKey(`${prefix}${name}`) ? t(`${prefix}${name}`) : name);

// --- Services and data sources ------------------------------------------------------------------

function fact(key, value) {
  return h('div', {}, h('dt', {}, t(key)), h('dd', {}, value));
}

function serviceCell(s) {
  const probe = health?.checks?.[s.name];
  const note =
    probe?.error ??
    (s.note ? (hasKey(`admin.note_${s.note}`) ? t(`admin.note_${s.note}`) : s.note) : null);
  return h(
    'li',
    { class: 'health-cell', dataset: { service: s.name, state: s.status } },
    h(
      'div',
      { class: 'health-top' },
      h('h3', { class: 'health-name' }, label('admin.svc_', s.name)),
      badge(TONES[s.status] ?? 'neutral', t(`admin.${s.status}`)),
    ),
    h(
      'dl',
      { class: 'health-facts' },
      fact('admin.last_seen', timeAgo(s.last_seen)),
      probe
        ? fact(
            'admin.latency',
            h('span', { class: 'num' }, `${formatNumber(probe.latency_ms, { digits: 1 })} ms`),
          )
        : null,
    ),
    note ? h('p', { class: 'health-note' }, icon('info'), h('span', {}, note)) : null,
  );
}

function sourceRow(s) {
  return h(
    'li',
    { class: 'source-row', dataset: { source: s.name, state: s.last_update ? 'ok' : 'none' } },
    h('span', { class: 'source-name' }, label('admin.ds_', s.name)),
    s.last_update
      ? h(
          'span',
          { class: 'source-age' },
          timeAgo(s.last_update),
          h('span', { class: 'muted text-xs' }, formatDateTime(s.last_update)),
        )
      : badge('warning', t('admin.no_data')),
  );
}

function renderHealth(data) {
  const up = data.services.filter((s) => s.status === 'up').length;
  const total = data.services.length;
  const servicesTile = $('[data-tile="services"]');
  servicesTile.setAttribute('value', `${up}/${total}`);
  servicesTile.setAttribute(
    'hint',
    up === total ? t('admin.all_up') : t('admin.some_down', { n: total - up }),
  );
  $('[data-services-summary]').replaceChildren(
    badge(up === total ? 'success' : 'danger', t('admin.up_of', { up, total })),
  );
  const grid = $('[data-services]');
  grid.replaceChildren(...data.services.map(serviceCell));
  grid.removeAttribute('aria-busy');
  const list = $('[data-sources]');
  list.replaceChildren(...data.data_sources.map(sourceRow));
  list.removeAttribute('aria-busy');
}

// --- AI usage ----------------------------------------------------------------------------------

function renderAi(ai = {}) {
  const box = $('[data-ai]');
  box.removeAttribute('aria-busy');
  $('[data-ai-provider]').replaceChildren(
    ai.configured
      ? badge('success', ai.provider ?? t('admin.set'))
      : badge('neutral', t('admin.ai_not_configured')),
  );
  const tile = $('[data-tile="ai"]');
  const features = Object.entries(ai.by_feature ?? {});
  const calls = features.reduce((n, [, f]) => n + f.calls, 0);
  tile.setAttribute('value', formatMoney(ai.monthly_cost ?? 0));
  tile.setAttribute(
    'hint',
    ai.configured
      ? t('admin.ai_hint', { budget: formatMoney(ai.budget ?? 0), calls })
      : t('admin.ai_off'),
  );

  const cost = ai.monthly_cost ?? 0;
  const budget = ai.budget ?? 0;
  const ratio = budget > 0 ? cost / budget : 0;
  const fill = h('div', { class: 'meter-fill' });
  const meter = h(
    'div',
    {
      class: 'meter',
      dataset: ratio >= 1 ? { level: 'danger' } : ratio >= 0.8 ? { level: 'warning' } : {},
    },
    h(
      'div',
      { class: 'meter-head' },
      h('span', {}, ...bidiText(t('admin.ai_month', { month: ai.month ?? '' }))),
      h(
        'span',
        { class: 'num' },
        budget > 0 ? `${formatMoney(cost)} / ${formatMoney(budget)}` : formatMoney(cost),
      ),
    ),
    h(
      'div',
      {
        class: 'meter-track',
        role: 'meter',
        'aria-label': t('admin.ai_budget_used'),
        'aria-valuemin': '0',
        'aria-valuemax': String(budget),
        'aria-valuenow': String(cost),
        'aria-valuetext':
          budget > 0 ? `${formatMoney(cost)} / ${formatMoney(budget)}` : formatMoney(cost),
        style: { '--value': String(Math.min(1, ratio)) },
      },
      fill,
    ),
    h(
      'p',
      { class: 'meter-foot' },
      budget > 0
        ? t('admin.ai_budget_left', {
            pct: formatNumber(ratio * 100, { digits: 0 }),
            left: formatMoney(Math.max(0, budget - cost)),
          })
        : t('admin.ai_no_budget'),
      ai.calls_today !== undefined ? ` · ${t('admin.ai_calls_today', { n: ai.calls_today })}` : '',
    ),
  );

  const table = features.length
    ? h(
        'div',
        { class: 'table-scroll ai-table' },
        h(
          'table',
          { class: 'table' },
          h('caption', { class: 'visually-hidden' }, t('admin.ai_by_feature')),
          h(
            'thead',
            {},
            h(
              'tr',
              {},
              h('th', { scope: 'col' }, t('admin.ai_feature')),
              h('th', { scope: 'col', 'data-align': 'end' }, t('admin.ai_calls')),
              h('th', { scope: 'col', 'data-align': 'end' }, t('admin.ai_failed')),
              h('th', { scope: 'col', 'data-align': 'end' }, t('admin.ai_cost')),
            ),
          ),
          h(
            'tbody',
            {},
            features
              .sort((a, b) => b[1].cost - a[1].cost)
              .map(([name, f]) =>
                h(
                  'tr',
                  { dataset: { feature: name } },
                  h('th', { scope: 'row' }, label('admin.feat_', name)),
                  h('td', { 'data-align': 'end', class: 'num' }, String(f.calls)),
                  h(
                    'td',
                    { 'data-align': 'end', class: `num${f.failed ? ' text-sell' : ''}` },
                    String(f.failed),
                  ),
                  h('td', { 'data-align': 'end', class: 'num' }, formatMoney(f.cost)),
                ),
              ),
          ),
        ),
      )
    : h('p', { class: 'muted text-sm' }, t('admin.ai_no_calls'));

  const flags = Object.entries(ai.features ?? {});
  box.replaceChildren(
    meter,
    h('div', {}, h('h3', { class: 'group-title' }, t('admin.ai_by_feature')), table),
    flags.length
      ? h(
          'div',
          {},
          h('h3', { class: 'group-title' }, t('admin.ai_flags')),
          h(
            'ul',
            { class: 'flag-list', role: 'list' },
            flags.map(([name, on]) =>
              h(
                'li',
                { dataset: { flag: name } },
                h('span', {}, label('admin.feat_', name)),
                badge(on ? 'success' : 'neutral', t(on ? 'admin.flag_on' : 'admin.flag_off')),
              ),
            ),
          ),
          h('p', { class: 'muted text-xs' }, t('admin.ai_flags_note')),
        )
      : '',
  );
}

// --- Users ---------------------------------------------------------------------------------------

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
    render: (u) =>
      badge(
        u.two_factor_enabled ? 'success' : 'warning',
        t(u.two_factor_enabled ? 'common.yes' : 'common.no'),
      ),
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

function renderUsers(list) {
  users.rows = list;
  const admins = list.filter((u) => u.role === 'admin').length;
  const active = list.filter((u) => u.is_active).length;
  $('[data-users-count]').textContent = t('admin.users_count', {
    n: list.length,
    admins,
    active,
  });
  $('[data-tile="users"]').setAttribute('value', String(list.length));
  $('[data-tile="users"]').setAttribute('hint', t('admin.users_hint', { admins, active }));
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
  box.removeAttribute('aria-busy');
  if (!integ) {
    box.replaceChildren(h('p', { class: 'muted text-sm' }, t('admin.none')));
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
      acc && [
        'admin.i_balance',
        h('span', { class: 'num' }, `${formatMoney(acc.balance)} ${acc.currency}`),
      ],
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
  const list = $('[data-learning-suggestions]');
  const text = $('[data-learning]');
  const at = $('[data-learning-at]');
  const full = $('.learning-full');
  if (!report) {
    list.replaceChildren(h('li', { class: 'muted' }, t('admin.learning_empty')));
    text.textContent = '';
    full.hidden = true;
    at.textContent = '';
    return;
  }
  const suggestions = report.suggestions ?? [];
  list.replaceChildren(
    ...(suggestions.length
      ? suggestions.map((s) => h('li', { dir: 'auto' }, ...bidiText(s)))
      : [h('li', { class: 'muted' }, t('admin.learning_no_suggestions'))]),
  );
  full.hidden = !report.text;
  text.replaceChildren(...bidiText(report.text));
  // t() interpolates strings: pass the label, not the <time> element ("[object HTMLTimeElement]").
  at.textContent = t('admin.learning_at', { when: timeAgo(report.generated_at).textContent });
}

$('[data-learning-run]').addEventListener('click', async (e) => {
  const button = e.currentTarget;
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  try {
    renderLearning(await api.post('/admin/learning-report', {}));
    toast(t('admin.learning_done'), { type: 'success' });
  } catch (err) {
    toast(errorText(err), { type: 'error' });
  } finally {
    button.disabled = false;
    button.removeAttribute('aria-busy');
  }
});

// --- Agents committee (GET /agents/config + /agents/report) -------------------------------------

const AGENT_STAGES = ['regime', 'news', 'setup', 'risk', 'judge'];
const AGENT_ANALYSTS = AGENT_STAGES.slice(0, 4);
const MODE_TONES = { off: 'neutral', shadow: 'info', gate: 'warning' };
const DECISION_TONES = { enter: 'success', skip: 'danger', unavailable: 'neutral' };
const GATE_SAMPLE = 100; // resolved verdicts before gate mode is worth judging (app.ai.agents.report)
let agentsData = null; // { config, report } from the last load

/** A table whose cells also carry their column name: on phones each row becomes a small card. */
function agentTable(caption, head, rows) {
  for (const row of rows) {
    [...row.children].forEach((cell, i) => {
      if (cell.tagName === 'TD') cell.dataset.label = t(head[i][0]);
    });
  }
  return h(
    'div',
    { class: 'table-scroll agents-table' },
    h(
      'table',
      { class: 'table' },
      h('caption', { class: 'visually-hidden' }, caption),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          head.map(([key, end]) =>
            h('th', { scope: 'col', 'data-align': end ? 'end' : null }, t(key)),
          ),
        ),
      ),
      h('tbody', {}, rows),
    ),
  );
}

const num = (text) => h('td', { 'data-align': 'end' }, h('span', { class: 'num' }, text));
const seconds = (ms) =>
  typeof ms === 'number' ? t('agents.seconds', { s: formatNumber(ms / 1000, { digits: 1 }) }) : '—';

function keyBadge(st) {
  if (!st?.has_key) return badge('danger', t('agents.key_none'));
  return st.own_key
    ? badge('success', t('agents.key_own'))
    : badge('neutral', t('agents.key_shared'));
}

function agentStagesTable(config, report) {
  const byStage = Object.fromEntries((config.stages ?? []).map((st) => [st.stage, st]));
  return agentTable(
    t('agents.stages_title'),
    [
      ['agents.col_agent'],
      ['agents.col_model'],
      ['agents.col_key'],
      ['agents.col_availability', true],
      ['agents.col_latency', true],
    ],
    AGENT_STAGES.map((stage) => {
      const st = byStage[stage];
      const use = report?.stages?.[stage];
      return h(
        'tr',
        { dataset: { agentStage: stage } },
        h('th', { scope: 'row' }, t(`agents.stage_${stage}`)),
        h('td', {}, st?.model ? h('span', { class: 'mono text-xs', dir: 'ltr' }, st.model) : '—'),
        h('td', {}, keyBadge(st)),
        h(
          'td',
          { 'data-align': 'end' },
          h('span', { class: 'num' }, formatPercent(use?.availability ?? null, { digits: 0 })),
          use?.answered
            ? h(
                'span',
                { class: 'muted text-xs' },
                ' · ',
                t('agents.answered', { n: use.answered }),
              )
            : null,
        ),
        num(seconds(use?.avg_ms)),
      );
    }),
  );
}

function decisionTable(report) {
  return agentTable(
    t('agents.results_title'),
    [
      ['agents.col_decision'],
      ['agents.col_reviews', true],
      ['agents.col_resolved', true],
      ['agents.col_win', true],
      ['agents.col_avg_r', true],
      ['agents.col_pf', true],
    ],
    ['enter', 'skip', 'unavailable'].map((d) => {
      const g = report.by_decision?.[d] ?? {};
      return h(
        'tr',
        { dataset: { decision: d } },
        h('th', { scope: 'row' }, badge(DECISION_TONES[d], t(`agents.decision_${d}`))),
        num(formatNumber(g.reviews ?? 0, { digits: 0 })),
        num(formatNumber(g.resolved ?? 0, { digits: 0 })),
        num(formatPercent(g.win_rate ?? null, { digits: 0 })),
        h('td', { 'data-align': 'end' }, rMultiple(g.avg_r ?? null)),
        num(formatNumber(g.profit_factor ?? null)),
      );
    }),
  );
}

/** Enter − skip average R in plain words, and how far the sample is from a judgeable size. */
function edgeBlock(report) {
  const edge = report.selection_edge_r;
  const resolved =
    (report.by_decision?.enter?.resolved ?? 0) + (report.by_decision?.skip?.resolved ?? 0);
  let line = 'agents.edge_none';
  if (typeof edge === 'number') {
    line = edge > 0 ? 'agents.edge_pos' : edge < 0 ? 'agents.edge_neg' : 'agents.edge_zero';
  }
  const ratio = Math.min(1, resolved / GATE_SAMPLE);
  return h(
    'div',
    {
      class: 'agents-edge',
      dataset: { edge: typeof edge === 'number' ? Math.sign(edge) : 'none' },
    },
    h(
      'div',
      { class: 'agents-edge-head' },
      h('h4', { class: 'group-title' }, t('agents.edge_title')),
      h('span', { class: 'agents-edge-value', 'data-edge-value': '' }, rMultiple(edge ?? null)),
    ),
    h('p', { class: 'text-sm' }, t(line)),
    h(
      'div',
      { class: 'meter', dataset: resolved < GATE_SAMPLE ? { level: 'warning' } : {} },
      h(
        'div',
        { class: 'meter-head' },
        h('span', {}, t('agents.edge_progress')),
        h('span', { class: 'num' }, `${resolved} / ${GATE_SAMPLE}`),
      ),
      h(
        'div',
        {
          class: 'meter-track',
          role: 'meter',
          'aria-label': t('agents.edge_progress'),
          'aria-valuemin': '0',
          'aria-valuemax': String(GATE_SAMPLE),
          'aria-valuenow': String(Math.min(resolved, GATE_SAMPLE)),
          'aria-valuetext': `${resolved} / ${GATE_SAMPLE}`,
          style: { '--value': String(ratio) },
        },
        h('div', { class: 'meter-fill' }),
      ),
      h(
        'p',
        { class: 'meter-foot', 'data-gate-advice': '' },
        t(resolved < GATE_SAMPLE ? 'agents.edge_wait' : 'agents.edge_ready'),
      ),
    ),
  );
}

function analystCell(g) {
  return h(
    'td',
    { 'data-align': 'end' },
    rMultiple(g?.avg_r ?? null),
    h('span', { class: 'muted text-xs' }, ' · ', t('agents.resolved_n', { n: g?.resolved ?? 0 })),
  );
}

function analystsTable(report) {
  return agentTable(
    t('agents.analysts_title'),
    [['agents.col_agent'], ['agents.col_supported', true], ['agents.col_not_supported', true]],
    AGENT_ANALYSTS.map((stage) => {
      const a = report.analysts?.[stage] ?? {};
      return h(
        'tr',
        { dataset: { analyst: stage } },
        h('th', { scope: 'row' }, t(`agents.stage_${stage}`)),
        analystCell(a.supported),
        analystCell(a.not_supported),
      );
    }),
  );
}

function renderAgents() {
  const board = $('[data-agents-board]');
  board.removeAttribute('aria-busy');
  const { config, report } = agentsData;
  const mode = config?.mode ?? 'off';
  $('[data-agents-mode]').replaceChildren(
    badge(MODE_TONES[mode] ?? 'neutral', t(`agents.mode_${mode}`)),
  );
  const facts = h(
    'dl',
    { class: 'agents-facts' },
    h(
      'div',
      { class: 'agents-mode', 'data-agents-mode-note': '' },
      h('dt', {}, t('agents.mode')),
      h('dd', {}, h('strong', {}, t(`agents.mode_${mode}`)), ' — ', t(`agents.mode_${mode}_note`)),
    ),
    h(
      'div',
      {},
      h('dt', {}, t('agents.fail_open')),
      h('dd', {}, t(config?.fail_open ? 'agents.fail_open_yes' : 'agents.fail_open_no')),
    ),
    h(
      'div',
      {},
      h('dt', {}, t('agents.deadline')),
      h('dd', { class: 'num' }, t('agents.seconds', { s: config?.deadline_seconds ?? '—' })),
    ),
  );
  const empty = !report?.reviews;
  const results = empty
    ? h(
        'div',
        { class: 'empty-state agents-empty', 'data-agents-empty': '' },
        icon('sparkles'),
        h('p', {}, t('agents.empty')),
      )
    : h('div', { class: 'stack' }, decisionTable(report), edgeBlock(report));
  board.replaceChildren(
    facts,
    h(
      'section',
      { class: 'agents-col', 'aria-labelledby': 'agents-stages-title' },
      h('h3', { class: 'group-title', id: 'agents-stages-title' }, t('agents.stages_title')),
      agentStagesTable(config ?? {}, report),
    ),
    h(
      'div',
      { class: 'agents-cols' },
      h(
        'section',
        { class: 'agents-col', 'aria-labelledby': 'agents-results-title' },
        h(
          'div',
          { class: 'agents-col-head' },
          h('h3', { class: 'group-title', id: 'agents-results-title' }, t('agents.results_title')),
          empty
            ? null
            : h(
                'span',
                { class: 'muted text-xs' },
                t('agents.reviews_total', { n: report.reviews }),
              ),
        ),
        results,
      ),
      empty
        ? null
        : h(
            'section',
            { class: 'agents-col', 'aria-labelledby': 'agents-analysts-title' },
            h(
              'h3',
              { class: 'group-title', id: 'agents-analysts-title' },
              t('agents.analysts_title'),
            ),
            h('p', { class: 'muted text-xs' }, t('agents.analysts_note')),
            analystsTable(report),
          ),
    ),
  );
}

function agentsError(err) {
  const board = $('[data-agents-board]');
  board.removeAttribute('aria-busy');
  board.replaceChildren(
    h(
      'div',
      { class: 'empty-state', role: 'alert' },
      icon('warning'),
      h('p', {}, t('agents.load_error'), ' ', errorText(err)),
      h(
        'button',
        { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadAgents },
        t('common.retry'),
      ),
    ),
  );
}

let agentsLoading = false;
async function loadAgents() {
  if (agentsLoading) return;
  agentsLoading = true;
  if (!agentsData) $('[data-agents-board]').setAttribute('aria-busy', 'true');
  try {
    const [config, report] = await Promise.all([
      api.get('/agents/config'),
      api.get('/agents/report'),
    ]);
    agentsData = { config, report };
    renderAgents();
  } catch (err) {
    // A failed refresh keeps the last figures; the page-level 403 banner covers non-admins.
    if (!agentsData && err.status !== 403) agentsError(err);
  } finally {
    agentsLoading = false;
  }
}

function agentsSkeleton() {
  $('[data-agents-board]').replaceChildren(
    h('span', { class: 'visually-hidden' }, t('common.loading')),
    h('span', { class: 'skeleton' }),
    h('span', { class: 'skeleton skeleton-block' }),
  );
}

// --- Load ----------------------------------------------------------------------------------------

function render(data) {
  renderHealth(data);
  renderUsers(data.users);
  renderAi(data.ai);
  renderIntegrations(data.integrations);
  renderLearning(data.learning);
  $('[data-tile="signals"]').setAttribute('value', String(data.signals_24h ?? 0));
  $('[data-generated-at]').replaceChildren(t('admin.updated'), ' ', timeAgo(data.generated_at));
}

function showStale(err) {
  const banner = $('[data-stale]');
  banner.replaceChildren(
    h(
      'span',
      {},
      t('admin.stale', { when: timeAgo(last.generated_at).textContent }),
      ' — ',
      errorText(err),
    ),
    h(
      'button',
      { type: 'button', class: 'btn btn-secondary btn-sm', onClick: load },
      t('common.retry'),
    ),
  );
  banner.hidden = false;
}

function showError(err) {
  for (const sel of ['[data-services]', '[data-sources]', '[data-ai]', '[data-integrations]']) {
    const box = $(sel);
    box.removeAttribute('aria-busy');
    box.replaceChildren(
      h(
        sel === '[data-services]' || sel === '[data-sources]' ? 'li' : 'div',
        { class: 'empty-state' },
        h('p', {}, errorText(err)),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: load },
          t('common.retry'),
        ),
      ),
    );
  }
  users.state = 'error';
}

function skeletons() {
  const cells = (n, cls) =>
    Array.from({ length: n }, () => h('li', { class: cls }, h('span', { class: 'skeleton' })));
  $('[data-services]').replaceChildren(...cells(6, 'health-cell is-loading'));
  $('[data-sources]').replaceChildren(...cells(5, 'source-row is-loading'));
  users.state = 'loading';
}

async function loadHealth() {
  try {
    const res = await request('/health', { timeoutMs: 8000, acceptStatuses: [503], raw: true });
    health = res.data;
  } catch {
    health = null; // the board still shows the heartbeats; only the response times are missing
  }
}

let loading = false;
async function load() {
  if (loading) return;
  loading = true;
  const button = $('[data-refresh]');
  button.disabled = true;
  try {
    const [data] = await Promise.all([api.get('/admin/overview'), loadHealth()]);
    last = data;
    $('[data-stale]').hidden = true;
    render(data);
  } catch (err) {
    if (err.status === 403) {
      $('[data-content]').hidden = true;
      $('[data-refresh]').hidden = true;
      const banner = $('[data-forbidden]');
      banner.textContent = t('admin.forbidden');
      banner.hidden = false;
      return;
    }
    if (last) showStale(err);
    else showError(err);
  } finally {
    loading = false;
    button.disabled = false;
  }
}

users.addEventListener('retry', load);
$('[data-refresh]').addEventListener('click', () => {
  load();
  loadAgents();
});
document.addEventListener('languagechange', () => {
  if (last) render(last);
  if (agentsData) renderAgents();
});
skeletons();
agentsSkeleton();
loadAgents();
const { initBroker, loadBroker } = await import('./admin-broker.js');
initBroker({ toast, confirmDialog });
loadBroker();
await load();
// The alerts bell links to #admin-learning: the card exists only now that the data is in.
if (location.hash) document.querySelector(location.hash)?.scrollIntoView();
setInterval(load, 30000);
