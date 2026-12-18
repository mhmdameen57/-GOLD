// Settings (P4-T19, redesign 2026-12): one section at a time. A vertical tab list on the
// inline-start side (a horizontal scroller on phones), the selected section beside it, the
// section in the URL hash, and a save bar that appears only when a section has unsaved changes.
// Risk is validated here AND by the API (0.1–2%, cap enforced server-side too); only an admin may
// change engine settings.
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
import { badge, bidiText, strategyName } from '../core/ui.js';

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

// --- Sections: tabs, hash, keyboard ------------------------------------------------------------

const SECTIONS = [
  'risk',
  'profit-lock',
  'strategies',
  'execution',
  'engine',
  'notifications',
  'security',
  'prefs',
];
// Older links (#hours, #profit_lock …) still land on the right section.
const ALIASES = {
  hours: 'risk',
  profit_lock: 'profit-lock',
  account: 'security',
  display: 'prefs',
};
const tablist = $('[role="tablist"]');
const tabs = [...tablist.querySelectorAll('[role="tab"]')];
const shown = new Set(); // sections opened at least once (lazy loads)
const onFirstShow = { strategies: () => loadAllEligibility() };

function sectionFromHash() {
  const name = decodeURIComponent(location.hash.slice(1));
  const section = ALIASES[name] ?? name;
  return SECTIONS.includes(section) ? section : SECTIONS[0];
}

function selectSection(name, { focus = false } = {}) {
  for (const tab of tabs) {
    const on = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', String(on));
    tab.tabIndex = on ? 0 : -1;
    document.getElementById(tab.getAttribute('aria-controls')).hidden = !on;
    if (on) {
      if (focus) tab.focus();
      tab.scrollIntoView({ block: 'nearest', inline: 'center' });
    }
  }
  if (location.hash !== `#${name}`) history.replaceState(null, '', `#${name}`);
  // Keep the top of the section in view when switching from far down a long one.
  const layout = $('.settings-layout');
  if (layout.getBoundingClientRect().top < 0) layout.scrollIntoView({ block: 'start' });
  if (!shown.has(name)) {
    shown.add(name);
    onFirstShow[name]?.();
  }
}

tablist.addEventListener('click', (e) => {
  const tab = e.target.closest('[role="tab"]');
  if (tab) selectSection(tab.dataset.tab);
});

tablist.addEventListener('keydown', (e) => {
  const i = tabs.indexOf(document.activeElement);
  if (i < 0) return;
  const rtl = document.documentElement.dir === 'rtl';
  const step = {
    ArrowDown: 1,
    ArrowUp: -1,
    ArrowRight: rtl ? -1 : 1,
    ArrowLeft: rtl ? 1 : -1,
  }[e.key];
  let next = null;
  if (step) next = (i + step + tabs.length) % tabs.length;
  else if (e.key === 'Home') next = 0;
  else if (e.key === 'End') next = tabs.length - 1;
  if (next === null) return;
  e.preventDefault();
  selectSection(tabs[next].dataset.tab, { focus: true });
});

addEventListener('hashchange', () => selectSection(sectionFromHash()));

// Phones and tablets: the list becomes a horizontal scroller.
const narrow = matchMedia('(width <= 1024px)');
const setOrientation = () =>
  tablist.setAttribute('aria-orientation', narrow.matches ? 'horizontal' : 'vertical');
narrow.addEventListener('change', setOrientation);
setOrientation();

/** The short line under each tab label: the current value of that section. */
function setMeta(name, text) {
  const el = tablist.querySelector(`[data-meta="${name}"]`);
  if (el) el.replaceChildren(...bidiText(text ?? ''));
}

function renderMeta() {
  if (!settings) return;
  setMeta(
    'risk',
    t('settings.meta_risk', {
      risk: formatNumber(settings.risk_percent),
      sessions: settings.allowed_sessions.length,
    }),
  );
  const lock = settings.profit_lock_mode;
  setMeta(
    'profit-lock',
    lock === 'pips'
      ? t('settings.meta_lock_pips', { pips: formatNumber(settings.profit_lock_trigger_pips) })
      : t(`settings.meta_lock_${lock}`),
  );
  setMeta('execution', t(`settings.mode_${settings.execution_mode}`));
  setMeta('prefs', `${getLanguage() === 'en' ? 'English' : 'العربية'} · ${settings.timezone}`);
  const user = store.get('user');
  setMeta(
    'security',
    t(user?.two_factor_enabled ? 'settings.meta_2fa_on' : 'settings.meta_2fa_off'),
  );
}

// --- Unsaved changes: each form compares itself with its last loaded state ---------------------

const cleanState = new WeakMap();

function formState(form) {
  return JSON.stringify(
    [...form.elements]
      .filter((el) => el.name && el.type !== 'submit' && el.type !== 'button')
      .map((el) => (el.type === 'checkbox' || el.type === 'radio' ? el.checked : el.value)),
  );
}

function refreshDirty(form) {
  const dirty = cleanState.has(form) && cleanState.get(form) !== formState(form);
  form.toggleAttribute('data-dirty', dirty);
  const bar = form.querySelector(':scope > [data-save-bar]');
  if (bar) bar.hidden = !dirty;
  const panel = form.closest('[role="tabpanel"]');
  const dot = panel && document.querySelector(`[aria-controls="${panel.id}"] [data-dirty-dot]`);
  if (dot) dot.hidden = !panel.querySelector('form[data-dirty]');
}

function markClean(form) {
  cleanState.set(form, formState(form));
  refreshDirty(form);
}

/** Track a form's changes; "Discard" puts back the last loaded values. */
function trackChanges(form, discard) {
  const update = () => refreshDirty(form);
  form.addEventListener('input', update);
  form.addEventListener('change', update);
  form.querySelector(':scope > [data-save-bar] [data-discard]')?.addEventListener('click', () => {
    for (const box of form.querySelectorAll('[data-error], .field-error')) box.hidden = true;
    for (const input of form.querySelectorAll('[aria-invalid="true"]')) setFieldError(input, null);
    discard();
  });
}

addEventListener('beforeunload', (e) => {
  if (document.querySelector('form[data-dirty]')) e.preventDefault();
});

/** A save bar for forms built in JS (strategies). */
function saveBar() {
  return h(
    'div',
    { class: 'save-bar', 'data-save-bar': '', hidden: true },
    h('p', { class: 'save-bar-text' }, t('settings.unsaved')),
    h(
      'button',
      { type: 'button', class: 'btn btn-ghost btn-sm', 'data-discard': '' },
      t('settings.discard'),
    ),
    h('button', { type: 'submit', class: 'btn btn-sm' }, t('common.save')),
  );
}

// --- Helpers ------------------------------------------------------------------------------------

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
      renderMeta();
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

const locked = () => !settings?.can_edit_risk;

// --- Trading & risk (limits + trading hours, one save) ------------------------------------------

// Session hours are fixed in UTC (app.signals.engine); shown in the user's display zone.
const SESSION_HOURS = { asia: [21, 7], london: [7, 12], new_york: [12, 21] };

function renderRisk() {
  const form = $('[data-risk-form]');
  $('[data-risk-fields]').replaceChildren(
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
          disabled: locked(),
          'aria-describedby': [hint ? `${id}-hint` : null, `${id}-error`].filter(Boolean).join(' '),
        }),
        hint ? h('p', { class: 'field-hint', id: `${id}-hint` }, hint) : null,
        h('p', { class: 'field-error', id: `${id}-error`, hidden: true }),
      );
    }),
  );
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
    box.disabled = locked();
  }
  const banner = $('[data-locked]');
  banner.hidden = !locked();
  banner.textContent = locked() ? t('settings.risk_admin_only') : '';
  form.removeAttribute('aria-busy');
  markClean(form);
}

trackChanges($('[data-risk-form]'), renderRisk);

$('[data-risk-form]').addEventListener('submit', async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  setFormError(form.querySelector('[data-error]'), null);
  const values = readNumbers(
    form,
    RISK_FIELDS.map((f) =>
      f.name === 'risk_percent' ? { ...f, max: settings.max_risk_percent } : f,
    ),
  );
  if (!values) return;
  const chosen = [...form.elements.sessions].filter((b) => b.checked).map((b) => b.value);
  if (!chosen.length) {
    setFormError(form.querySelector('[data-error]'), t('settings.hours_required'));
    form.elements.sessions[0].focus();
    return;
  }
  if (await save(form, { ...values, allowed_sessions: chosen })) renderRisk();
});

// --- Profit lock -------------------------------------------------------------------------------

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
  const editable = !locked() && pips;
  const level2 = form.elements.lock2_on.checked;
  form.querySelector('[data-lock-pips]').toggleAttribute('data-inactive', !pips);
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
    radio.disabled = locked();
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
  updateLock();
  markClean(form);
}

$('[data-lock-form]').addEventListener('input', updateLock);
$('[data-lock-form]').addEventListener('change', updateLock);
trackChanges($('[data-lock-form]'), renderLock);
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

// --- Strategies: a list, the selected strategy beside it, its auto-execution checklist ----------

let configs = null; // GET /strategy-configs
let selectedStrategy = null;
const eligibility = new Map(); // name → GET /strategy-configs/{name}/eligibility | 'error'
const strategyViews = new Map(); // name → { form, pick, eligBox, autoExec, autoHint }

function paramLabel(key) {
  return hasKey(`param.${key}`) ? t(`param.${key}`) : key;
}

function reasonText(reason) {
  return hasKey(`disabled_reason.${reason}`) ? t(`disabled_reason.${reason}`) : reason;
}

/** One line under the strategy name in the list: on/off, auto, eligibility. */
function pickStatus(config) {
  const e = eligibility.get(config.name);
  const parts = [config.enabled ? t('settings.s_enabled') : reasonText(config.disabled_reason)];
  if (config.execution_enabled) parts.push(t('settings.s_auto_on'));
  if (e && e !== 'error') {
    parts.push(t(e.eligible ? 'settings.elig_yes_short' : 'settings.elig_no_short'));
  }
  return parts.filter(Boolean).join(' · ');
}

function renderPick(config) {
  const view = strategyViews.get(config.name);
  const tone = !config.enabled ? 'off' : config.execution_enabled ? 'auto' : 'on';
  view.pick.dataset.tone = tone;
  view.pick.querySelector('[data-pick-status]').textContent = pickStatus(config);
}

function selectStrategy(name, { focus = false } = {}) {
  selectedStrategy = name;
  for (const [key, view] of strategyViews) {
    const on = key === name;
    view.form.hidden = !on;
    if (on) view.pick.setAttribute('aria-current', 'true');
    else view.pick.removeAttribute('aria-current');
  }
  if (focus) strategyViews.get(name)?.form.querySelector('h3')?.focus();
}

const fmt = (v, digits = 2) => (v === null || v === undefined ? '—' : formatNumber(v, { digits }));

/** A gate check as a small pass/fail chip: "PF 1.18 (> 1.3)". */
function checkChip(ok, text) {
  return h(
    'li',
    { class: 'check-chip', dataset: { ok: String(ok) } },
    icon(ok ? 'check' : 'close'),
    h('span', { class: 'visually-hidden' }, t(ok ? 'settings.elig_met' : 'settings.elig_unmet')),
    ...bidiText(text),
  );
}

function provenDetail(value) {
  const out = [];
  const run = value?.backtest;
  if (!run) out.push(h('p', { class: 'elig-detail' }, t('settings.elig_no_backtest')));
  else {
    const c = run.gate?.checks;
    out.push(
      h(
        'div',
        { class: 'elig-detail elig-backtest' },
        h(
          'a',
          { href: `/backtest.html?run=${encodeURIComponent(run.run_id)}` },
          t('settings.elig_backtest'),
        ),
        c
          ? h(
              'ul',
              { class: 'check-chips', role: 'list' },
              checkChip(
                c.profit_factor.ok,
                t('settings.elig_pf', {
                  value: fmt(c.profit_factor.value),
                  min: c.profit_factor.min,
                }),
              ),
              checkChip(
                c.max_drawdown_pct.ok,
                t('settings.elig_dd', {
                  value: fmt(c.max_drawdown_pct.value, 1),
                  max: c.max_drawdown_pct.max,
                }),
              ),
              checkChip(
                c.trades.ok,
                t('settings.elig_trades', { value: c.trades.value, min: c.trades.min }),
              ),
            )
          : null,
      ),
    );
  }
  const rec = value?.track_record;
  if (rec) {
    out.push(
      h(
        'p',
        { class: 'elig-detail' },
        ...bidiText(
          t('settings.elig_record', {
            trades: rec.trades ?? 0,
            needed: rec.needed ?? 100,
            pf: fmt(rec.profit_factor),
            dd: fmt(rec.max_drawdown_pct, 1),
          }),
        ),
      ),
    );
  }
  return out;
}

function criterionItem(c) {
  const detail =
    c.key === 'proven'
      ? provenDetail(c.value)
      : c.key === 'not_disabled' && c.value
        ? [h('p', { class: 'elig-detail' }, reasonText(c.value))]
        : [];
  return h(
    'li',
    { class: 'elig-item', dataset: { ok: String(c.ok), key: c.key } },
    h('span', { class: 'elig-mark' }, icon(c.ok ? 'check' : 'close')),
    h(
      'div',
      { class: 'elig-body' },
      h(
        'p',
        { class: 'elig-label' },
        h(
          'span',
          { class: 'visually-hidden' },
          `${t(c.ok ? 'settings.elig_met' : 'settings.elig_unmet')}: `,
        ),
        c.ok
          ? t(`settings.elig_ok_${c.key}`)
          : hasKey(`eligibility.${c.key}`)
            ? t(`eligibility.${c.key}`)
            : c.key,
      ),
      ...detail,
    ),
  );
}

function renderEligibility(name) {
  const view = strategyViews.get(name);
  const config = configs.find((c) => c.name === name);
  if (!view || !config) return;
  const e = eligibility.get(name);
  const box = view.eligBox;
  const admin = !locked();
  if (e === undefined) {
    box.setAttribute('aria-busy', 'true');
    box.replaceChildren(
      h('p', { class: 'muted text-sm' }, t('common.loading')),
      h('span', { class: 'skeleton elig-skeleton' }),
    );
  } else if (e === 'error') {
    box.removeAttribute('aria-busy');
    box.replaceChildren(
      h(
        'p',
        { class: 'row text-sm' },
        h('span', { class: 'muted' }, t('settings.elig_error')),
        h(
          'button',
          {
            type: 'button',
            class: 'btn btn-secondary btn-sm',
            onClick: () => loadEligibility(name),
          },
          t('common.retry'),
        ),
      ),
    );
  } else {
    box.removeAttribute('aria-busy');
    const tone = e.eligible ? (e.demo_only ? 'info' : 'success') : 'warning';
    const key = e.eligible
      ? e.demo_only
        ? 'settings.elig_demo_only'
        : 'settings.elig_yes'
      : 'settings.elig_no';
    box.replaceChildren(
      h('div', { class: 'elig-head' }, h('h4', {}, t('settings.elig_title')), badge(tone, t(key))),
      h('ul', { class: 'elig-list', role: 'list' }, e.criteria.map(criterionItem)),
      ...(e.demo_only ? [h('p', { class: 'field-hint' }, t('settings.elig_demo_hint'))] : []),
    );
  }
  // The toggle: off can always be chosen; on only when every criterion holds (the API refuses
  // otherwise with 409). Unknown eligibility (load failed) leaves the choice to the API.
  const ready = e === 'error' || Boolean(e?.eligible);
  view.autoExec.disabled =
    !admin || (!ready && !view.autoExec.checked && !config.execution_enabled);
  view.autoHint.textContent = !admin
    ? t('settings.risk_admin_only')
    : e === undefined
      ? t('settings.s_auto_checking')
      : ready
        ? t('settings.s_auto_ready')
        : t('settings.s_auto_locked');
  view.modeHint.hidden = settings?.execution_mode === 'auto';
  renderPick(config);
}

async function loadEligibility(name) {
  eligibility.delete(name);
  renderEligibility(name);
  try {
    eligibility.set(
      name,
      await api.get(`/strategy-configs/${encodeURIComponent(name)}/eligibility`),
    );
  } catch {
    eligibility.set(name, 'error');
  }
  renderEligibility(name);
}

// --- A strategy's live trading rules (exits, daily guards), as the API keeps them ----------------

const TF_MINUTES = { M1: 1, M5: 5, M15: 15, M30: 30, H1: 60, H4: 240, D1: 1440 };
const RULE_NUMBERS = [
  ['time_stop_bars', 10_000],
  ['max_trades_per_day', 100],
  ['max_consecutive_losses', 100],
];
const listText = (items) =>
  new Intl.ListFormat(document.documentElement.lang || 'ar').format(items);

function duration(minutes) {
  if (minutes < 60) return t('backtest.minutes', { n: formatNumber(minutes, { digits: 0 }) });
  if (minutes < 2 * 1440)
    return t('backtest.hours', { n: formatNumber(minutes / 60, { digits: 1 }) });
  return t('backtest.days', { n: formatNumber(minutes / 1440, { digits: 1 }) });
}

/** A rule's value in words, for the "differs from what was tested" note. */
function ruleText(key, v, timeframe) {
  if (key === 'exit_mode') return t(`backtest.exit_${v}`);
  if (key === 'partial_fraction') return `${formatNumber(v * 100, { digits: 0 })}%`;
  if (typeof v === 'boolean') return t(v ? 'common.yes' : 'common.no');
  if (v === null || v === undefined) return t('backtest.no_limit');
  if (key === 'time_stop_bars') {
    const time = duration(v * (TF_MINUTES[timeframe] ?? 1));
    return t('backtest.bars_value', { n: formatNumber(v, { digits: 0 }), time });
  }
  return formatNumber(v, { digits: 0 });
}

/**
 * The rules group of one strategy's form: what it trades with live, starting from what it was
 * tested with. Returns the group, a reader for the save (throws a message when a value is out
 * of range) and an updater for the "differs from the test" marks.
 */
function rulesGroup(config, id, admin) {
  const tested = config.default_rules;
  const current = config.rules;
  const fixedTrail = tested.exit_mode === 'trail'; // its own trailing stop: nothing else fits
  const modes = fixedTrail ? ['trail'] : ['partial', 'tp1', 'tp2'];
  const exit = h(
    'select',
    { id: `${id}-exit`, class: 'select', name: 'rule:exit_mode', disabled: !admin || fixedTrail },
    modes.map((m) =>
      h('option', { value: m, selected: current.exit_mode === m }, t(`backtest.exit_${m}`)),
    ),
  );
  const partial = h('input', {
    id: `${id}-partial`,
    class: 'input num',
    type: 'number',
    name: 'rule:partial_pct',
    min: 10,
    max: 90,
    step: 5,
    inputmode: 'numeric',
    value: String(Math.round(current.partial_fraction * 100)),
    disabled: !admin,
  });
  const trail = h('input', {
    type: 'checkbox',
    name: 'rule:trail_after_tp1',
    checked: current.trail_after_tp1,
    disabled: !admin,
  });
  const timeHint = h('p', { class: 'field-hint', id: `${id}-time-stop-hint` });
  const numbers = Object.fromEntries(
    RULE_NUMBERS.map(([key, max]) => [
      key,
      h('input', {
        id: `${id}-${key}`,
        class: 'input num',
        type: 'number',
        name: `rule:${key}`,
        min: 1,
        max,
        step: 1,
        inputmode: 'numeric',
        placeholder: t('backtest.no_limit'),
        value: current[key] ?? '',
        disabled: !admin,
        ...(key === 'time_stop_bars' ? { 'aria-describedby': `${id}-time-stop-hint` } : {}),
      }),
    ]),
  );
  const field = (key, control, ...extra) =>
    h(
      'div',
      { class: 'field', dataset: { rule: key } },
      h('label', { for: control.id }, t(`backtest.${key}`)),
      control,
      ...extra,
    );
  const partialRow = h(
    'div',
    { class: 'settings-grid', dataset: { partialOnly: '' } },
    field('partial_fraction', partial),
    h(
      'label',
      { class: 'checkbox rule-check', dataset: { rule: 'trail_after_tp1' } },
      trail,
      t('backtest.trail_after_tp1'),
    ),
  );
  const diff = h('p', { 'data-rules-diff': '' });
  const reset = h(
    'button',
    { type: 'button', class: 'btn btn-secondary btn-sm', hidden: !admin },
    t('settings.s_rules_reset'),
  );
  const note = h(
    'div',
    { class: 'banner banner-warning rules-note', role: 'status', hidden: true },
    h(
      'div',
      { class: 'rules-note-body' },
      diff,
      h(
        'div',
        { class: 'row' },
        reset,
        h('a', { href: '/backtest.html', class: 'text-sm' }, t('settings.s_rules_backtest')),
      ),
    ),
  );

  function read() {
    const rules = { exit_mode: exit.value, trail_after_tp1: trail.checked };
    const pct = Number(partial.value);
    if (!(Number.isInteger(pct) && pct >= 10 && pct <= 90)) {
      throw new Error(t('backtest.invalid_rule_pct', { name: t('backtest.partial_pct') }));
    }
    rules.partial_fraction = pct / 100;
    for (const [key, max] of RULE_NUMBERS) {
      const raw = numbers[key].value.trim();
      const n = Number(raw);
      if (raw !== '' && !(Number.isInteger(n) && n >= 1 && n <= max)) {
        throw new Error(t('backtest.invalid_rule', { name: t(`backtest.${key}`), max }));
      }
      rules[key] = raw === '' ? null : n;
    }
    return rules;
  }

  function update() {
    partialRow.hidden = exit.value !== 'partial';
    const bars = Number(numbers.time_stop_bars.value);
    timeHint.textContent =
      numbers.time_stop_bars.value.trim() && bars > 0
        ? `≈ ${duration(bars * (TF_MINUTES[config.timeframe] ?? 1))}`
        : t('backtest.empty_no_limit');
    let rules;
    try {
      rules = read();
    } catch {
      return; // the save says what is wrong
    }
    const changed = Object.keys(tested).filter(
      (k) =>
        rules[k] !== undefined &&
        (k === 'partial_fraction'
          ? Math.abs(rules[k] - tested[k]) > 1e-9
          : (rules[k] ?? null) !== (tested[k] ?? null)),
    );
    for (const el of group.querySelectorAll('[data-rule]')) {
      el.toggleAttribute('data-changed', changed.includes(el.dataset.rule));
    }
    note.hidden = !changed.length;
    diff.textContent = t('settings.s_rules_changed', {
      list: listText(
        changed.map((k) =>
          t('settings.s_rules_item', {
            name: t(`backtest.${k}`),
            value: ruleText(k, tested[k], config.timeframe),
          }),
        ),
      ),
    });
  }

  reset.addEventListener('click', () => {
    exit.value = tested.exit_mode;
    partial.value = String(Math.round(tested.partial_fraction * 100));
    trail.checked = tested.trail_after_tp1;
    for (const [key] of RULE_NUMBERS) numbers[key].value = tested[key] ?? '';
    exit.dispatchEvent(new Event('change', { bubbles: true })); // the form becomes dirty
    update();
  });

  const group = h(
    'fieldset',
    { class: 'settings-group rules-group', dataset: { rules: '' } },
    h('legend', {}, t('settings.s_rules')),
    h('p', { class: 'field-hint' }, t('settings.s_rules_hint')),
    h('div', { class: 'settings-grid' }, field('exit_mode', exit)),
    partialRow,
    h(
      'div',
      { class: 'settings-grid rules-numbers' },
      field('time_stop_bars', numbers.time_stop_bars, timeHint),
      field('max_trades_per_day', numbers.max_trades_per_day),
      field('max_consecutive_losses', numbers.max_consecutive_losses),
    ),
    note,
  );
  group.addEventListener('input', update);
  group.addEventListener('change', update);
  update();
  return { group, read };
}

function strategyItem(config) {
  const admin = !locked();
  const id = `st-${config.name}`;
  const rules = config.rules && config.default_rules ? rulesGroup(config, id, admin) : null;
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
    'aria-describedby': `${id}-weight-hint ${id}-weight-error`,
  });
  const autoExec = h('input', {
    type: 'checkbox',
    name: 'execution_enabled',
    checked: config.execution_enabled,
    disabled: true, // until the checklist is known
    'aria-describedby': `${id}-auto-hint ${id}-elig`,
  });
  const autoHint = h('p', { class: 'field-hint', id: `${id}-auto-hint` });
  const modeHint = h('p', { class: 'field-hint', hidden: true }, t('settings.s_auto_mode_hint'));
  const eligBox = h('section', {
    class: 'eligibility',
    id: `${id}-elig`,
    'data-eligibility': '',
    'aria-live': 'polite',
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
    {
      class: 'strategy-item settings-form',
      novalidate: true,
      dataset: { strategy: config.name },
      'aria-labelledby': `${id}-title`,
    },
    h(
      'div',
      { class: 'strategy-head' },
      h('h3', { id: `${id}-title`, tabindex: '-1' }, strategyName(config.name)),
      config.disabled_reason
        ? badge('warning', reasonText(config.disabled_reason))
        : badge('success', t('settings.s_enabled')),
    ),
    h(
      'div',
      { class: 'settings-grid' },
      h('label', { class: 'checkbox' }, enabled, t('settings.s_enabled')),
      h(
        'div',
        { class: 'field' },
        h('label', { for: `${id}-weight` }, t('settings.s_weight')),
        weight,
        h('p', { class: 'field-hint', id: `${id}-weight-hint` }, t('settings.s_weight_hint')),
        h('p', { class: 'field-error', id: `${id}-weight-error`, hidden: true }),
      ),
    ),
    h(
      'div',
      { class: 'settings-group auto-group' },
      eligBox,
      h(
        'div',
        { class: 'auto-toggle' },
        h('label', { class: 'checkbox' }, autoExec, t('settings.s_auto')),
        autoHint,
        modeHint,
      ),
    ),
    rules?.group ?? null,
    params.length
      ? h(
          'details',
          { class: 'strategy-params-box' },
          h('summary', {}, t('settings.s_params')),
          h('div', { class: 'strategy-params' }, params),
        )
      : null,
    errorBox,
    admin ? saveBar() : null,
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
    if (rules) {
      try {
        body.rules = rules.read();
      } catch (err) {
        setFormError(errorBox, err.message);
        return;
      }
    }
    await whileBusy(form.querySelector('[type="submit"]'), 'common.saving', async () => {
      try {
        const updated = await api.put(`/strategy-configs/${encodeURIComponent(config.name)}`, body);
        configs = configs.map((c) => (c.name === updated.name ? updated : c));
        mountStrategy(updated, form);
        toast(t('settings.s_saved', { name: strategyName(config.name) }), { type: 'success' });
        renderStrategiesMeta();
        loadEligibility(updated.name); // enabling / disabling changes the checklist
      } catch (err) {
        // The checklist above already explains it; this repeats the reason next to the button.
        const failing = (err.details?.criteria ?? []).filter((c) => !c.ok);
        if (err.details?.criteria) {
          eligibility.set(config.name, err.details);
          renderEligibility(config.name);
        }
        const why = failing.map((c) => t(`eligibility.${c.key}`)).join(' · ');
        setFormError(errorBox, why ? `${errorText(err)}: ${why}` : errorText(err));
      }
    });
  });
  trackChanges(form, () => {
    const current = configs.find((c) => c.name === config.name) ?? config;
    mountStrategy(current, form);
  });
  return { form, eligBox, autoExec, autoHint, modeHint };
}

/** Build (or rebuild in place) one strategy's form and keep its list entry in step. */
function mountStrategy(config, oldForm = null) {
  const view = strategyItem(config);
  const pick = strategyViews.get(config.name)?.pick ?? pickButton(config);
  strategyViews.set(config.name, { ...view, pick });
  if (oldForm) {
    view.form.hidden = oldForm.hidden;
    oldForm.replaceWith(view.form);
  }
  markClean(view.form);
  renderEligibility(config.name);
  return view.form;
}

function pickButton(config) {
  return h(
    'button',
    {
      type: 'button',
      class: 'strategy-pick',
      dataset: { strategyPick: config.name },
      onClick: () => selectStrategy(config.name),
    },
    h('span', { class: 'pick-dot', 'aria-hidden': 'true' }),
    h(
      'span',
      { class: 'pick-text' },
      h('span', { class: 'pick-name' }, strategyName(config.name)),
      h('span', { class: 'pick-status', 'data-pick-status': '' }),
    ),
  );
}

/** The checklists load when the section is first opened (one request per strategy). */
function loadAllEligibility() {
  for (const c of configs ?? []) loadEligibility(c.name);
}

function renderStrategiesMeta() {
  if (!configs) return;
  setMeta(
    'strategies',
    t('settings.meta_strategies', {
      on: configs.filter((c) => c.enabled).length,
      total: configs.length,
    }),
  );
}

function renderStrategies() {
  const list = $('[data-strategy-list]');
  const detail = $('[data-strategy-detail]');
  strategyViews.clear();
  if (!configs.length) {
    list.replaceChildren();
    detail.replaceChildren(h('p', { class: 'empty-state' }, t('settings.s_none')));
    return;
  }
  const forms = configs.map((c) => mountStrategy(c));
  list.replaceChildren(...configs.map((c) => h('li', {}, strategyViews.get(c.name).pick)));
  detail.replaceChildren(...forms);
  if (!configs.some((c) => c.name === selectedStrategy)) selectedStrategy = configs[0].name;
  selectStrategy(selectedStrategy);
  renderStrategiesMeta();
}

async function loadStrategies() {
  const box = $('[data-strategies]');
  box.setAttribute('aria-busy', 'true');
  try {
    configs = await api.get('/strategy-configs');
    renderStrategies();
    if (shown.has('strategies')) loadAllEligibility();
  } catch (err) {
    $('[data-strategy-list]').replaceChildren();
    $('[data-strategy-detail]').replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        h('p', {}, errorText(err)),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadStrategies },
          t('common.retry'),
        ),
      ),
    );
  } finally {
    box.removeAttribute('aria-busy');
  }
}

// --- Engine (GET/PUT /engine/settings: the fields /settings does not carry) ---------------------

const ENGINE_FIELDS = [
  { name: 'max_spread_multiple', min: 0, max: 20 },
  { name: 'health_window', min: 10, max: 500, integer: true },
  { name: 'health_min_profit_factor', min: 0, max: 5 },
];
const COUNTRIES_RE = /^[A-Z]{3}(,[A-Z]{3})*$/;
let engine = null;

function renderEngine() {
  const form = $('[data-engine-form]');
  for (const name of ['news_countries', ...ENGINE_FIELDS.map((f) => f.name)]) {
    form.elements[name].value = String(engine[name]);
    form.elements[name].disabled = locked();
  }
  const banner = $('[data-engine-locked]');
  banner.hidden = !locked();
  banner.textContent = locked() ? t('settings.engine_admin_only') : '';
  form.removeAttribute('aria-busy');
  form.hidden = false;
  $('[data-engine-state]').hidden = true;
  setMeta('engine', t('settings.meta_engine', { countries: engine.news_countries }));
  markClean(form);
}

async function loadEngine() {
  const form = $('[data-engine-form]');
  const state = $('[data-engine-state]');
  form.setAttribute('aria-busy', 'true');
  try {
    engine = await api.get('/engine/settings');
    renderEngine();
  } catch (err) {
    form.hidden = true;
    state.hidden = false;
    state.replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        h('p', {}, errorText(err)),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadEngine },
          t('common.retry'),
        ),
      ),
    );
  }
}

trackChanges($('[data-engine-form]'), renderEngine);

$('[data-engine-form]').addEventListener('submit', async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const errorBox = form.querySelector('[data-error]');
  setFormError(errorBox, null);
  const countries = form.elements.news_countries;
  const code = countries.value.toUpperCase().replace(/\s+/g, '');
  const countriesOk = COUNTRIES_RE.test(code);
  setFieldError(countries, countriesOk ? null : t('settings.e_news_countries_invalid'));
  const values = readNumbers(form, ENGINE_FIELDS);
  if (!countriesOk) countries.focus();
  if (!values || !countriesOk) return;
  for (const f of ENGINE_FIELDS) {
    if (f.integer && !Number.isInteger(values[f.name])) {
      setFieldError(form.elements[f.name], t('settings.whole_number'));
      form.elements[f.name].focus();
      return;
    }
  }
  await whileBusy(form.querySelector('[type="submit"]'), 'common.saving', async () => {
    try {
      // PUT replaces the whole document: start from the server's current values (risk may have
      // changed in another section) and change only this section's fields.
      const current = await api.get('/engine/settings');
      engine = await api.put('/engine/settings', { ...current, ...values, news_countries: code });
      toast(t('common.saved'), { type: 'success' });
      renderEngine();
    } catch (err) {
      const field = err.details?.fields?.[0]?.loc?.at(-1);
      const input = field && form.elements[field];
      if (input instanceof HTMLInputElement) {
        setFieldError(input, errorText(err));
        input.focus();
      }
      setFormError(errorBox, errorText(err));
    }
  });
});

// --- Telegram ----------------------------------------------------------------------------------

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
          : '', // replaceChildren() would print null
      );
    } catch (err) {
      toast(errorText(err), { type: 'error' });
    }
  });
});

async function loadTelegramLinks() {
  const list = $('[data-telegram-links]');
  list.setAttribute('aria-busy', 'true');
  try {
    const links = await api.get('/telegram/links');
    list.replaceChildren(
      ...(links.length
        ? links.map((l) =>
            h(
              'li',
              { class: 'link-row' },
              h(
                'span',
                { class: 'link-name', dir: 'auto' },
                l.username ? `@${l.username}` : String(l.chat_id),
              ),
              h('span', { class: 'muted text-xs num' }, formatDateTime(l.linked_at)),
              badge(
                l.active ? 'success' : 'neutral',
                t(l.active ? 'settings.telegram_active' : 'settings.telegram_inactive'),
              ),
            ),
          )
        : [h('li', { class: 'muted text-sm' }, t('settings.telegram_none'))]),
    );
    setMeta(
      'notifications',
      t('settings.meta_telegram', { n: links.filter((l) => l.active).length }),
    );
  } catch (err) {
    list.replaceChildren(
      h(
        'li',
        { class: 'row text-sm' },
        h('span', { class: 'muted' }, errorText(err)),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadTelegramLinks },
          t('common.retry'),
        ),
      ),
    );
  } finally {
    list.removeAttribute('aria-busy');
  }
}

// --- Execution mode and broker (P5) ------------------------------------------------------------

let broker = null; // GET /execution/status → broker
let brokerFailed = false;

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
        badge('neutral', t(brokerFailed ? 'settings.broker_unknown' : 'settings.broker_off')),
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
  const ready = Boolean(broker?.ready);
  for (const radio of form.elements.execution_mode) {
    radio.checked = radio.value === settings.execution_mode;
    radio.disabled = locked() || (radio.value !== 'signals_only' && !ready);
    radio.closest('label').classList.toggle('is-disabled', radio.disabled);
  }
  $('[data-mode-hint]').textContent = locked()
    ? t('settings.risk_admin_only')
    : ready
      ? t('settings.mode_ready')
      : t('settings.mode_needs_broker');
  renderBroker();
  for (const name of strategyViews.keys()) renderEligibility(name);
}

async function loadBroker() {
  try {
    broker = (await api.get('/execution/status')).broker;
    brokerFailed = false;
  } catch {
    broker = null;
    brokerFailed = true;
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
    renderMeta();
  } catch (err) {
    setFormError(form.querySelector('[data-error]'), errorText(err));
  }
  renderExecution();
});

// --- Account & 2FA -----------------------------------------------------------------------------

function renderAccount() {
  const user = store.get('user');
  if (!user) return;
  $('[data-account-info]').replaceChildren(
    h('dt', {}, t('auth.email')),
    h('dd', { dir: 'ltr' }, user.email),
    h('dt', {}, t('settings.role')),
    h('dd', {}, t(`admin.role_${user.role}`)),
  );
}

function renderTwoFactor() {
  const user = store.get('user');
  const box = $('[data-twofa]');
  const on = Boolean(user?.two_factor_enabled);
  renderMeta();
  const status = h(
    'p',
    { class: 'row' },
    badge(on ? 'success' : 'warning', t(on ? 'settings.twofa_on' : 'settings.twofa_off')),
    h(
      'span',
      { class: 'muted text-sm' },
      t(on ? 'settings.twofa_on_hint' : 'settings.twofa_off_hint'),
    ),
  );
  if (!on) {
    const start = h(
      'button',
      { type: 'button', class: 'btn', 'data-twofa-setup': '' },
      t('settings.twofa_setup'),
    );
    start.addEventListener('click', () => startSetup(start));
    box.replaceChildren(status, h('div', {}, start));
    return;
  }
  const form = h(
    'form',
    { class: 'settings-form', novalidate: true, 'data-twofa-disable': '' },
    h('p', { class: 'text-sm' }, t('settings.twofa_disable_hint')),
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
      'ol',
      { class: 'setup-steps' },
      h(
        'li',
        {},
        h('p', { class: 'text-sm' }, t('settings.twofa_secret')),
        h(
          'div',
          { class: 'secret-box' },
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
      ),
      h(
        'li',
        {},
        h(
          'div',
          { class: 'field' },
          h('label', { for: 'tf-new-code' }, t('auth.code')),
          h('input', {
            id: 'tf-new-code',
            class: 'input num code-field',
            name: 'code',
            inputmode: 'numeric',
            autocomplete: 'one-time-code',
            maxlength: 6,
            dir: 'ltr',
            required: true,
          }),
        ),
      ),
    ),
    h('p', { class: 'form-error', role: 'alert', hidden: true, 'data-error': '' }),
    h(
      'div',
      { class: 'row' },
      h('button', { type: 'submit', class: 'btn' }, t('settings.twofa_enable')),
      h(
        'button',
        { type: 'button', class: 'btn btn-ghost', onClick: renderTwoFactor },
        t('common.cancel'),
      ),
    ),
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
        renderMeta();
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
  const done = h('button', { type: 'button', class: 'btn' }, t('settings.twofa_saved_codes'));
  done.addEventListener('click', renderTwoFactor);
  $('[data-twofa]').replaceChildren(
    h(
      'div',
      { class: 'secret-box', 'data-backup-codes': '' },
      h('h4', { class: 'text-sm' }, t('settings.twofa_backup')),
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

// --- Display preferences -----------------------------------------------------------------------

function renderPrefs() {
  const form = $('[data-prefs-form]');
  const zones = TIMEZONES.includes(settings.timezone)
    ? TIMEZONES
    : [settings.timezone, ...TIMEZONES];
  form.elements.timezone.replaceChildren(...zones.map((z) => h('option', { value: z }, z)));
  form.elements.language.value = getLanguage();
  form.elements.theme.value = settings.theme;
  form.elements.timezone.value = settings.timezone;
  markClean(form);
}

trackChanges($('[data-prefs-form]'), renderPrefs);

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
    renderPrefs();
    if (!$('[data-risk-form]').hasAttribute('data-dirty')) renderRisk(); // its hours follow the zone
    if (body.language !== getLanguage()) await setLanguage(body.language);
  }
});

// --- Start -------------------------------------------------------------------------------------

function renderAll() {
  renderRisk();
  renderLock();
  renderExecution();
  renderAccount();
  renderTwoFactor();
  renderPrefs();
  renderMeta();
  if (engine) renderEngine();
  if (configs) renderStrategies();
}

document.addEventListener('languagechange', () => {
  if (settings) renderAll();
  loadTelegramLinks();
});

selectSection(sectionFromHash());

try {
  settings = await api.get('/settings');
  renderAll();
} catch (err) {
  const banner = $('[data-load-error]');
  banner.replaceChildren(
    h('span', {}, errorText(err)),
    h(
      'button',
      { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => location.reload() },
      t('common.retry'),
    ),
  );
  banner.hidden = false;
}
await Promise.all([
  loadTelegramLinks(),
  loadBroker(),
  loadOwnLocks(),
  loadStrategies(),
  loadEngine(),
]);
setInterval(loadBroker, 15000); // the worker refreshes the status every few seconds
