// Settings (P4-T19). Each section saves on its own with a toast. Risk is validated here AND by
// the API (0.1–2%, cap enforced server-side too); only an admin may change engine settings.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { boot } from '../core/boot.js';
import { h, icon } from '../core/dom.js';
import { setFieldError, setFormError, whileBusy } from '../core/forms.js';
import {
  formatDateTime,
  formatMoney,
  formatNumber,
  formatUtcHour,
  getFormatTimeZone,
  setFormatTimeZone,
} from '../core/format.js';
import { getLanguage, hasKey, setLanguage, t } from '../core/i18n.js';
import { describeLock, levelsProblem, lockStep } from '../core/profit-lock.js';
import { store } from '../core/store.js';
import { setTheme } from '../core/theme.js';
import { badge, strategyName } from '../core/ui.js';

await boot();
const { toast } = await import('../components/app-toast.js');
const { confirmDialog } = await import('../components/app-modal.js');

const $ = (sel) => document.querySelector(sel);
let settings = null;

const RISK_FIELDS = [
  { name: 'risk_percent', label: 'settings.risk_percent', min: 0.1, max: 2, step: 0.05 },
  { name: 'daily_loss_limit_percent', label: 'settings.daily_loss', min: 0.5, max: 10, step: 0.5 },
  {
    name: 'weekly_loss_limit_percent',
    label: 'settings.weekly_loss',
    min: 0.5,
    max: 20,
    step: 0.5,
  },
  { name: 'max_open_trades', label: 'settings.max_open', min: 1, max: 10, step: 1 },
  { name: 'min_risk_reward', label: 'settings.min_rr', min: 0.5, max: 10, step: 0.1 },
  { name: 'news_filter_minutes', label: 'settings.news_minutes', min: 0, max: 240, step: 5 },
  { name: 'min_confidence', label: 'settings.min_confidence', min: 0, max: 1, step: 0.05 },
  {
    name: 'account_balance',
    label: 'settings.account_balance',
    min: 100,
    max: 100000000,
    step: 100,
  },
];

const TIMEZONES = [
  'UTC',
  'Asia/Riyadh',
  'Asia/Dubai',
  'Asia/Kuwait',
  'Africa/Cairo',
  'Asia/Amman',
  'Asia/Damascus',
  'Europe/London',
  'Europe/Berlin',
  'America/New_York',
];

/** Validate numeric inputs against their min/max; returns the parsed values or null. */
function readNumbers(form, fields) {
  const values = {};
  let first = null;
  for (const f of fields) {
    const input = form.elements[f.name];
    const value = Number(input.value);
    const ok =
      input.value.trim() !== '' && Number.isFinite(value) && value >= f.min && value <= f.max;
    setFieldError(input, ok ? null : t('settings.out_of_range', { min: f.min, max: f.max }));
    if (ok) values[f.name] = value;
    else first ??= input;
  }
  first?.focus();
  return first ? null : values;
}

async function save(form, body, { successKey = 'common.saved' } = {}) {
  const errorBox = form.querySelector('[data-error]');
  setFormError(errorBox, null);
  const button = form.querySelector('[type="submit"]');
  return whileBusy(button, 'common.saving', async () => {
    try {
      settings = await api.put('/settings', body);
      toast(t(successKey), { type: 'success' });
      return true;
    } catch (err) {
      const field = err.details?.fields?.[0]?.loc?.at(-1);
      const input = field && form.elements[field];
      if (input instanceof HTMLInputElement) {
        const spec = RISK_FIELDS.find((f) => f.name === field);
        setFieldError(input, spec ? t('settings.out_of_range', spec) : errorText(err));
        input.focus();
      }
      setFormError(errorBox, errorText(err));
      return false;
    }
  });
}

// --- Risk ----------------------------------------------------------------------------------

function renderRisk() {
  const box = $('[data-risk-fields]');
  const locked = !settings.can_edit_risk;
  box.replaceChildren(
    ...RISK_FIELDS.map((f) => {
      const id = `s-${f.name}`;
      const hint =
        f.name === 'risk_percent'
          ? t('settings.risk_range', { max: settings.max_risk_percent })
          : null;
      return h(
        'div',
        { class: 'field' },
        h('label', { for: id }, t(f.label)),
        h('input', {
          id,
          class: 'input num',
          type: 'number',
          name: f.name,
          min: f.min,
          max: f.name === 'risk_percent' ? settings.max_risk_percent : f.max,
          step: f.step,
          inputmode: 'decimal',
          value: String(settings[f.name]),
          disabled: locked,
          'aria-describedby': [hint ? `${id}-hint` : null, `${id}-error`].filter(Boolean).join(' '),
        }),
        hint ? h('p', { class: 'field-hint', id: `${id}-hint` }, hint) : null,
        h('p', { class: 'field-error', id: `${id}-error`, hidden: true }),
      );
    }),
  );
  const lockedBanner = $('[data-locked]');
  lockedBanner.hidden = !locked;
  lockedBanner.textContent = locked ? t('settings.risk_admin_only') : '';
  $('[data-risk-form] [type="submit"]').disabled = locked;
}

$('[data-risk-form]').addEventListener('submit', async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const values = readNumbers(
    form,
    RISK_FIELDS.map((f) =>
      f.name === 'risk_percent' ? { ...f, max: settings.max_risk_percent } : f,
    ),
  );
  if (!values) return;
  await save(form, values);
});

// --- Profit lock ---------------------------------------------------------------------------

const LOCK_FIELDS = [
  { name: 'profit_lock_trigger_pips', min: 1, max: 10000 },
  { name: 'profit_lock_pips', min: 0, max: 10000 },
];
const LOCK2_FIELDS = [
  { name: 'profit_lock2_trigger_pips', min: 1, max: 10000 },
  { name: 'profit_lock2_pips', min: 0, max: 10000 },
];
let ownLocks = []; // strategies with their own tested rule: [{ name, profit_lock }]

const usd = (pips) => formatMoney(pips * (settings.pip_size ?? 0.1));

/** The pip rule as typed in the form: { levels, unit: 'pips', trail }. */
function formLock(form) {
  const num = (name) => Number(form.elements[name].value);
  const levels = [[num('profit_lock_trigger_pips'), num('profit_lock_pips')]];
  if (form.elements.lock2_on.checked) {
    levels.push([num('profit_lock2_trigger_pips'), num('profit_lock2_pips')]);
  }
  return { levels, unit: 'pips', trail: form.elements.profit_lock_trail.checked };
}

function lockSummary(form) {
  const mode = form.elements.profit_lock_mode.value;
  if (mode === 'off') return t('settings.lock_summary_off');
  if (mode === 'pips')
    return t('settings.lock_summary_pips', { rule: describeLock(formLock(form)) });
  const rules = ownLocks
    .map((s) => `${strategyName(s.name)}: ${describeLock(s.profit_lock)}`)
    .join(' — ');
  return t('settings.lock_summary_strategy', { rules: rules || '—' });
}

function updateLock() {
  const form = $('[data-lock-form]');
  const pips = form.elements.profit_lock_mode.value === 'pips';
  const editable = settings.can_edit_risk && pips;
  const level2 = form.elements.lock2_on.checked;
  for (const f of [...LOCK_FIELDS, ...LOCK2_FIELDS]) {
    const input = form.elements[f.name];
    input.disabled = !editable || (LOCK2_FIELDS.includes(f) && !level2);
    const value = Number(input.value);
    form.querySelector(`[data-usd="${f.name}"]`).textContent =
      input.value !== '' && Number.isFinite(value)
        ? t('settings.lock_usd', { usd: usd(value) })
        : '';
  }
  form.elements.lock2_on.disabled = !editable;
  form.elements.profit_lock_trail.disabled = !editable;
  const lock = formLock(form);
  const step = lockStep(lock.levels);
  form.querySelector('[data-trail-hint]').textContent =
    Number.isFinite(step) && step > 0
      ? t('settings.lock_trail_hint', { step: `${formatNumber(step)} pip (${usd(step)})` })
      : '';
  form.querySelector('[data-lock-summary]').textContent =
    `${lockSummary(form)} ${t('settings.lock_new_trades')}`;
}

function renderLock() {
  const form = $('[data-lock-form]');
  for (const radio of form.elements.profit_lock_mode) {
    radio.checked = radio.value === settings.profit_lock_mode;
    radio.disabled = !settings.can_edit_risk;
  }
  form.elements.profit_lock_trigger_pips.value = String(settings.profit_lock_trigger_pips);
  form.elements.profit_lock_pips.value = String(settings.profit_lock_pips);
  const level2 = settings.profit_lock2_trigger_pips !== null;
  form.elements.lock2_on.checked = level2;
  // Without a saved level 2, suggest the next step of level 1 (e.g. 50 → 0 gives 100 → 50).
  const t1 = settings.profit_lock_trigger_pips;
  form.elements.profit_lock2_trigger_pips.value = String(
    level2 ? settings.profit_lock2_trigger_pips : t1 * 2,
  );
  form.elements.profit_lock2_pips.value = String(level2 ? settings.profit_lock2_pips : t1);
  form.elements.profit_lock_trail.checked = settings.profit_lock_trail;
  form.querySelector('[type="submit"]').disabled = !settings.can_edit_risk;
  updateLock();
}

$('[data-lock-form]').addEventListener('input', updateLock);
$('[data-lock-form]').addEventListener('change', updateLock);
$('[data-lock-form]').addEventListener('submit', async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const mode = form.elements.profit_lock_mode.value;
  const body = { profit_lock_mode: mode };
  if (mode === 'pips') {
    const level2 = form.elements.lock2_on.checked;
    const values = readNumbers(form, level2 ? [...LOCK_FIELDS, ...LOCK2_FIELDS] : LOCK_FIELDS);
    if (!values) return;
    const problem = levelsProblem(formLock(form).levels);
    if (problem) return setFormError(form.querySelector('[data-error]'), problem);
    Object.assign(body, values, {
      profit_lock_trail: form.elements.profit_lock_trail.checked,
      ...(level2 ? {} : { profit_lock2_trigger_pips: null, profit_lock2_pips: null }),
    });
  }
  if (await save(form, body)) renderLock();
});

async function loadOwnLocks() {
  try {
    ownLocks = (await api.get('/strategies')).filter((s) => s.profit_lock);
  } catch {
    ownLocks = [];
  }
  if (settings) updateLock();
}

// --- Trading hours -------------------------------------------------------------------------

// Session hours are fixed in UTC (app.signals.engine); shown in the user's display zone.
const SESSION_HOURS = { asia: [21, 7], london: [7, 12], new_york: [12, 21] };

function renderHours() {
  const form = $('[data-hours-form]');
  const hint = $('#hours-hint');
  hint.removeAttribute('data-i18n'); // the text carries the zone, not the static key
  hint.textContent = t('settings.hours_hint', { zone: getFormatTimeZone() });
  for (const [name, [from, to]] of Object.entries(SESSION_HOURS)) {
    const label = form.querySelector(`[value="${name}"] + span`);
    label.removeAttribute('data-i18n');
    label.textContent = t(`settings.session_${name}`, {
      from: formatUtcHour(from),
      to: formatUtcHour(to),
    });
  }
  for (const box of form.elements.sessions) {
    box.checked = settings.allowed_sessions.includes(box.value);
    box.disabled = !settings.can_edit_risk;
  }
  form.querySelector('[type="submit"]').disabled = !settings.can_edit_risk;
}

$('[data-hours-form]').addEventListener('submit', async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const chosen = [...form.elements.sessions].filter((b) => b.checked).map((b) => b.value);
  if (!chosen.length) {
    setFormError(form.querySelector('[data-error]'), t('settings.hours_required'));
    form.elements.sessions[0].focus();
    return;
  }
  await save(form, { allowed_sessions: chosen });
});

// --- Strategies ----------------------------------------------------------------------------

function paramLabel(key) {
  return hasKey(`param.${key}`) ? t(`param.${key}`) : key;
}

function strategyItem(config) {
  const admin = settings.can_edit_risk;
  const id = `st-${config.name}`;
  const enabled = h('input', {
    type: 'checkbox',
    name: 'enabled',
    checked: config.enabled,
    disabled: !admin,
  });
  const weight = h('input', {
    id: `${id}-weight`,
    class: 'input num',
    type: 'number',
    name: 'weight',
    min: 0,
    max: 5,
    step: 0.1,
    value: String(config.weight),
    disabled: !admin,
    'aria-describedby': `${id}-weight-error`,
  });
  const autoExec = h('input', {
    type: 'checkbox',
    name: 'execution_enabled',
    checked: config.execution_enabled,
    disabled: !admin,
    'aria-describedby': `${id}-auto-hint`,
  });
  const params = Object.entries(config.params).map(([key, value]) =>
    h(
      'div',
      { class: 'field' },
      h('label', { for: `${id}-${key}` }, paramLabel(key)),
      h('input', {
        id: `${id}-${key}`,
        class: 'input num',
        name: `param:${key}`,
        inputmode: 'decimal',
        value: String(value),
        disabled: !admin,
      }),
    ),
  );
  const errorBox = h('p', { class: 'form-error', role: 'alert', hidden: true, 'data-error': '' });
  const form = h(
    'form',
    { class: 'strategy-item', novalidate: true, dataset: { strategy: config.name } },
    h(
      'div',
      { class: 'strategy-head' },
      h('h3', { id: `${id}-title` }, strategyName(config.name)),
      config.disabled_reason
        ? badge(
            'warning',
            hasKey(`disabled_reason.${config.disabled_reason}`)
              ? t(`disabled_reason.${config.disabled_reason}`)
              : config.disabled_reason,
          )
        : badge('success', t('settings.s_enabled')),
    ),
    h(
      'div',
      { class: 'settings-grid' },
      h('label', { class: 'checkbox' }, enabled, t('settings.s_enabled')),
      h(
        'div',
        {},
        h('label', { class: 'checkbox' }, autoExec, t('settings.s_auto')),
        h('p', { class: 'field-hint', id: `${id}-auto-hint` }, t('settings.s_auto_hint')),
      ),
      h(
        'div',
        { class: 'field' },
        h('label', { for: `${id}-weight` }, t('settings.s_weight')),
        weight,
        h('p', { class: 'field-error', id: `${id}-weight-error`, hidden: true }),
      ),
    ),
    h(
      'details',
      {},
      h('summary', {}, t('settings.s_params')),
      h('div', { class: 'strategy-params' }, params),
    ),
    errorBox,
    admin
      ? h(
          'div',
          {},
          h('button', { type: 'submit', class: 'btn btn-secondary btn-sm' }, t('common.save')),
        )
      : null,
  );
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    setFormError(errorBox, null);
    const w = Number(weight.value);
    if (!(w >= 0 && w <= 5)) {
      setFieldError(weight, t('settings.out_of_range', { min: 0, max: 5 }));
      weight.focus();
      return;
    }
    setFieldError(weight, null);
    const body = {
      enabled: enabled.checked,
      execution_enabled: autoExec.checked,
      weight: w,
      params: {},
    };
    for (const input of form.querySelectorAll('[name^="param:"]')) {
      const value = Number(input.value);
      body.params[input.name.slice(6)] =
        Number.isFinite(value) && input.value.trim() !== '' ? value : input.value;
    }
    await whileBusy(form.querySelector('[type="submit"]'), 'common.saving', async () => {
      try {
        const updated = await api.put(`/strategy-configs/${encodeURIComponent(config.name)}`, body);
        form.replaceWith(strategyItem(updated));
        toast(t('settings.s_saved', { name: strategyName(config.name) }), { type: 'success' });
      } catch (err) {
        const failing = (err.details?.criteria ?? []).filter((c) => !c.ok);
        const why = failing.map((c) => t(`eligibility.${c.key}`)).join(' · ');
        setFormError(errorBox, why ? `${errorText(err)}: ${why}` : errorText(err));
      }
    });
  });
  return form;
}

async function loadStrategies() {
  const box = $('[data-strategies]');
  try {
    const configs = await api.get('/strategy-configs');
    box.replaceChildren(...configs.map(strategyItem));
  } catch (err) {
    box.replaceChildren(h('p', { class: 'muted' }, errorText(err)));
  } finally {
    box.removeAttribute('aria-busy');
  }
}

// --- Telegram ------------------------------------------------------------------------------

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast(t('common.copied'), { type: 'success' });
  } catch {
    // Clipboard blocked (permissions): the text stays visible to copy by hand.
  }
}

$('[data-telegram-generate]').addEventListener('click', async (e) => {
  await whileBusy(e.currentTarget, null, async () => {
    try {
      const link = await api.post('/telegram/link');
      const command = `/start ${link.token}`;
      const box = $('[data-telegram-code]');
      box.hidden = false;
      box.replaceChildren(
        h('p', { class: 'text-sm' }, t('settings.telegram_instructions')),
        h(
          'div',
          { class: 'code-line' },
          h('code', { dir: 'ltr', 'data-command': '' }, command),
          h(
            'button',
            {
              type: 'button',
              class: 'icon-btn',
              'aria-label': t('common.copy'),
              onClick: () => copy(command),
            },
            icon('copy'),
          ),
        ),
        link.url
          ? h(
              'a',
              { href: link.url, target: '_blank', rel: 'noopener noreferrer', class: 'link-btn' },
              t('settings.telegram_open'),
              ' ',
              icon('external', { flip: true }),
            )
          : null,
      );
    } catch (err) {
      toast(errorText(err), { type: 'error' });
    }
  });
});

async function loadTelegramLinks() {
  const list = $('[data-telegram-links]');
  try {
    const links = await api.get('/telegram/links');
    list.replaceChildren(
      ...(links.length
        ? links.map((l) =>
            h(
              'li',
              { class: l.active ? '' : 'muted' },
              l.username ? `@${l.username}` : String(l.chat_id),
              ` · ${formatDateTime(l.linked_at)}`,
              l.active ? '' : ` (${t('settings.telegram_inactive')})`,
            ),
          )
        : [h('li', { class: 'muted' }, t('settings.telegram_none'))]),
    );
  } catch {
    list.replaceChildren(h('li', { class: 'muted' }, t('common.error_generic')));
  }
}

// --- Execution mode and broker (P5) -------------------------------------------------------------

let broker = null; // GET /execution/status → broker

function brokerRow(labelKey, value) {
  return h('div', { class: 'broker-row' }, h('dt', {}, t(labelKey)), h('dd', {}, value));
}

function renderBroker() {
  const box = $('[data-broker]');
  if (!broker?.connected || !broker.fresh) {
    box.replaceChildren(
      h(
        'p',
        { class: 'row' },
        badge('neutral', t('settings.broker_off')),
        h('span', { class: 'muted text-sm' }, t('settings.broker_off_hint')),
      ),
    );
    return;
  }
  box.replaceChildren(
    h(
      'dl',
      { class: 'broker-list' },
      brokerRow(
        'settings.broker_account',
        h('span', { class: 'mono', dir: 'ltr' }, broker.account),
      ),
      brokerRow(
        'settings.broker_type',
        badge(
          broker.demo ? 'success' : 'danger',
          t(broker.demo ? 'settings.demo' : 'settings.live'),
        ),
      ),
      brokerRow(
        'settings.broker_balance',
        h('span', { class: 'num' }, formatMoney(broker.balance)),
      ),
      brokerRow('settings.broker_equity', h('span', { class: 'num' }, formatMoney(broker.equity))),
      brokerRow(
        'settings.broker_trading',
        broker.trade_allowed
          ? badge('success', t('settings.trade_allowed'))
          : badge('warning', t('settings.trade_blocked')),
      ),
    ),
  );
}

function renderExecution() {
  const form = $('[data-execution-form]');
  const admin = settings.can_edit_risk;
  const ready = Boolean(broker?.ready);
  for (const radio of form.elements.execution_mode) {
    radio.checked = radio.value === settings.execution_mode;
    radio.disabled = !admin || (radio.value !== 'signals_only' && !ready);
    radio.closest('label').classList.toggle('is-disabled', radio.disabled);
  }
  $('[data-mode-hint]').textContent = !admin
    ? t('settings.risk_admin_only')
    : ready
      ? t('settings.mode_ready')
      : t('settings.mode_needs_broker');
  renderBroker();
}

async function loadBroker() {
  try {
    broker = (await api.get('/execution/status')).broker;
  } catch {
    broker = null;
  }
  if (settings) renderExecution();
}

$('[data-execution-form]').addEventListener('change', async (e) => {
  const form = e.currentTarget;
  const mode = e.target.value;
  if (mode === 'auto') {
    const ok = await confirmDialog({
      title: t('settings.mode_auto'),
      body: t('settings.auto_confirm'),
      confirmText: t('common.confirm'),
      danger: true,
    });
    if (!ok) return renderExecution();
  }
  setFormError(form.querySelector('[data-error]'), null);
  try {
    settings = await api.put('/settings', { execution_mode: mode });
    toast(t('settings.mode_saved', { mode: t(`settings.mode_${mode}`) }), { type: 'success' });
  } catch (err) {
    setFormError(form.querySelector('[data-error]'), errorText(err));
  }
  renderExecution();
});

// --- 2FA -----------------------------------------------------------------------------------

function renderTwoFactor() {
  const user = store.get('user');
  const box = $('[data-twofa]');
  const on = Boolean(user?.two_factor_enabled);
  const status = h(
    'p',
    { class: 'row' },
    h('strong', {}, t('settings.twofa')),
    badge(on ? 'success' : 'neutral', t(on ? 'settings.twofa_on' : 'settings.twofa_off')),
  );
  if (!on) {
    const start = h(
      'button',
      { type: 'button', class: 'btn btn-secondary', 'data-twofa-setup': '' },
      t('settings.twofa_setup'),
    );
    start.addEventListener('click', () => startSetup(start));
    box.replaceChildren(status, h('div', {}, start));
    return;
  }
  const form = h(
    'form',
    { class: 'settings-form', novalidate: true, 'data-twofa-disable': '' },
    h(
      'div',
      { class: 'settings-grid' },
      h(
        'div',
        { class: 'field' },
        h('label', { for: 'tf-password' }, t('auth.password')),
        h('input', {
          id: 'tf-password',
          class: 'input',
          type: 'password',
          name: 'password',
          autocomplete: 'current-password',
          dir: 'ltr',
          required: true,
        }),
      ),
      h(
        'div',
        { class: 'field' },
        h('label', { for: 'tf-code' }, t('auth.code')),
        h('input', {
          id: 'tf-code',
          class: 'input num',
          name: 'code',
          inputmode: 'numeric',
          autocomplete: 'one-time-code',
          dir: 'ltr',
          required: true,
        }),
      ),
    ),
    h('p', { class: 'form-error', role: 'alert', hidden: true, 'data-error': '' }),
    h(
      'div',
      {},
      h('button', { type: 'submit', class: 'btn btn-danger' }, t('settings.twofa_disable')),
    ),
  );
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const errorBox = form.querySelector('[data-error]');
    setFormError(errorBox, null);
    await whileBusy(form.querySelector('[type="submit"]'), 'common.saving', async () => {
      try {
        const user = await api.post('/auth/2fa/disable', {
          password: form.elements.password.value,
          code: form.elements.code.value.trim(),
        });
        store.set('user', user);
        toast(t('settings.twofa_disabled'), { type: 'success' });
        renderTwoFactor();
      } catch (err) {
        setFormError(errorBox, errorText(err));
      }
    });
  });
  box.replaceChildren(status, form);
}

async function startSetup(button) {
  let setup;
  try {
    setup = await whileBusy(button, null, () => api.post('/auth/2fa/setup'));
  } catch (err) {
    toast(errorText(err), { type: 'error' });
    return;
  }
  const form = h(
    'form',
    { class: 'settings-form', novalidate: true, 'data-twofa-enable': '' },
    h(
      'div',
      { class: 'secret-box' },
      h('p', { class: 'text-sm' }, t('settings.twofa_secret')),
      h(
        'div',
        { class: 'code-line' },
        h('code', { dir: 'ltr', 'data-secret': '' }, setup.secret),
        h(
          'button',
          {
            type: 'button',
            class: 'icon-btn',
            'aria-label': t('common.copy'),
            onClick: () => copy(setup.secret),
          },
          icon('copy'),
        ),
      ),
      h('a', { href: setup.otpauth_url, class: 'link-btn' }, t('settings.twofa_link')),
    ),
    h(
      'div',
      { class: 'field' },
      h('label', { for: 'tf-new-code' }, t('auth.code')),
      h('input', {
        id: 'tf-new-code',
        class: 'input num',
        name: 'code',
        inputmode: 'numeric',
        autocomplete: 'one-time-code',
        maxlength: 6,
        dir: 'ltr',
        required: true,
      }),
    ),
    h('p', { class: 'form-error', role: 'alert', hidden: true, 'data-error': '' }),
    h('div', {}, h('button', { type: 'submit', class: 'btn' }, t('settings.twofa_enable'))),
  );
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const errorBox = form.querySelector('[data-error]');
    setFormError(errorBox, null);
    await whileBusy(form.querySelector('[type="submit"]'), 'common.saving', async () => {
      try {
        const res = await api.post('/auth/2fa/enable', { code: form.elements.code.value.trim() });
        store.set('user', { ...store.get('user'), two_factor_enabled: true });
        toast(t('settings.twofa_enabled'), { type: 'success' });
        showBackupCodes(res.backup_codes);
      } catch (err) {
        setFormError(errorBox, errorText(err));
        form.elements.code.select();
      }
    });
  });
  $('[data-twofa]').replaceChildren(form);
  form.elements.code.focus();
}

function showBackupCodes(codes) {
  const done = h('button', { type: 'button', class: 'btn' }, t('common.confirm'));
  done.addEventListener('click', renderTwoFactor);
  $('[data-twofa]').replaceChildren(
    h(
      'div',
      { class: 'secret-box', 'data-backup-codes': '' },
      h('h3', { class: 'text-sm' }, t('settings.twofa_backup')),
      h('p', { class: 'text-sm' }, t('settings.twofa_backup_hint')),
      h(
        'ul',
        { class: 'backup-codes', role: 'list', dir: 'ltr' },
        codes.map((c) => h('li', {}, c)),
      ),
      h(
        'div',
        { class: 'row' },
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary', onClick: () => copy(codes.join('\n')) },
          icon('copy'),
          t('common.copy'),
        ),
        done,
      ),
    ),
  );
  done.focus();
}

// --- Preferences ---------------------------------------------------------------------------

function renderPrefs() {
  const form = $('[data-prefs-form]');
  const zones = TIMEZONES.includes(settings.timezone)
    ? TIMEZONES
    : [settings.timezone, ...TIMEZONES];
  form.elements.timezone.replaceChildren(...zones.map((z) => h('option', { value: z }, z)));
  form.elements.language.value = getLanguage();
  form.elements.theme.value = settings.theme;
  form.elements.timezone.value = settings.timezone;
}

$('[data-prefs-form]').addEventListener('submit', async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const body = {
    language: form.elements.language.value,
    theme: form.elements.theme.value,
    timezone: form.elements.timezone.value,
  };
  if (await save(form, body)) {
    setTheme(body.theme);
    setFormatTimeZone(body.timezone);
    renderHours(); // its hours follow the zone
    if (body.language !== getLanguage()) await setLanguage(body.language);
  }
});

// --- Start ---------------------------------------------------------------------------------

function renderAll() {
  renderRisk();
  renderLock();
  renderHours();
  renderExecution();
  renderTwoFactor();
  renderPrefs();
}

// Section navigation: mark the section being read, so the long page keeps its bearings.
const sectionLinks = [...document.querySelectorAll('.settings-nav a[href^="#"]')];
const spy = new IntersectionObserver(
  (entries) => {
    const visible = entries.filter((e) => e.isIntersecting).map((e) => e.target.id);
    if (!visible.length) return;
    for (const a of sectionLinks) {
      // aria-current="" means false for assistive tech: give it a real value.
      if (a.getAttribute('href') === `#${visible[0]}`) a.setAttribute('aria-current', 'location');
      else a.removeAttribute('aria-current');
    }
  },
  { rootMargin: '-20% 0px -70% 0px' },
);
for (const a of sectionLinks) {
  const section = document.querySelector(a.getAttribute('href'));
  if (section) spy.observe(section);
}

document.addEventListener('languagechange', () => {
  if (settings) renderAll();
  loadStrategies();
  loadTelegramLinks();
});

try {
  settings = await api.get('/settings');
  renderAll();
} catch (err) {
  toast(errorText(err), { type: 'error' });
}
await Promise.all([loadStrategies(), loadTelegramLinks(), loadBroker(), loadOwnLocks()]);
setInterval(loadBroker, 15000); // the worker refreshes the status every few seconds
if (location.hash) document.querySelector(location.hash)?.scrollIntoView();
