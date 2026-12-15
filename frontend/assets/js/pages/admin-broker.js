// Admin → broker account (app.api.v1.broker): which MT5 account the platform trades on, the
// funded-account rules, and the terminal's web desktop for the first login to a new broker.
// Saving needs the admin's password again (and the 2FA code when on); the passwords are written
// only, never shown. The price feed and the execution worker reconnect by themselves after a save,
// so the status box is polled more often for a minute to show the result.
import { api } from '../core/api.js';
import { errorText } from '../core/auth.js';
import { h } from '../core/dom.js';
import { clearFieldErrors, setFieldError, setFormError, whileBusy } from '../core/forms.js';
import { formatMoney } from '../core/format.js';
import { t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { badge, timeAgo } from '../core/ui.js';

const PROP_FIELDS = [
  'initial_balance',
  'max_daily_loss',
  'max_total_loss',
  'profit_target',
  'min_trading_days',
  'buffer_percent',
  'consistency_percent',
  'consistency_min_day_profit',
];
const STATUS_EVERY = 30000;
const AFTER_SAVE_EVERY = 3000;
const AFTER_SAVE_FOR = 90000;

const $ = (sel) => document.querySelector(sel);
const ltr = (text) => h('span', { dir: 'ltr' }, text);

let data = null; // the last GET /admin/broker
let poll = null;

function row(key, value) {
  return h('div', {}, h('dt', {}, t(key)), h('dd', {}, value));
}

// A connection error is long English text from the terminal: plain text that wraps (a badge
// never breaks its line and ran over the form beside it).
const errorLine = (message) =>
  h('span', { class: 'broker-error-text', dir: 'auto' }, t('broker.s_error', { error: message }));

function feedRow(feed) {
  const acc = feed.account;
  if (feed.error) return errorLine(feed.error);
  if (!acc) return badge('neutral', t('broker.s_not_running'));
  const expected = acc.login === data.login && (!data.server || acc.server === data.server);
  return expected
    ? ltr(`${acc.login} @ ${acc.server}${acc.company ? ` — ${acc.company}` : ''}`)
    : badge('warning', t('broker.s_other', { account: `${acc.login}@${acc.server}` }));
}

function executionRow(ex) {
  if (ex.connected && ex.fresh) return ltr(String(ex.account ?? ''));
  if (ex.error) return errorLine(ex.error);
  return badge('neutral', t('broker.s_not_running'));
}

function renderStatus() {
  const box = $('[data-broker-status]');
  box.removeAttribute('aria-busy');
  const { feed, execution: ex } = data.status;
  const acc = feed.account;
  const connected = ex.connected && ex.fresh;
  box.replaceChildren(
    h('h3', {}, t('broker.status')),
    h(
      'dl',
      {},
      row('broker.s_feed', feedRow(feed)),
      row('broker.s_execution', executionRow(ex)),
      connected || acc
        ? row(
            'broker.s_type',
            badge(
              (connected ? ex.demo : acc.demo) ? 'neutral' : 'danger',
              t((connected ? ex.demo : acc.demo) ? 'settings.demo' : 'settings.live'),
            ),
          )
        : null,
      connected
        ? row(
            'broker.s_balance',
            h('span', { class: 'num' }, `${formatMoney(ex.balance)} ${ex.currency ?? ''}`),
          )
        : null,
      connected
        ? row(
            'broker.s_hedging',
            badge(ex.hedging ? 'success' : 'danger', t(ex.hedging ? 'common.yes' : 'common.no')),
          )
        : null,
      connected
        ? row(
            'broker.s_trading',
            badge(
              ex.trade_allowed ? 'success' : 'danger',
              t(ex.trade_allowed ? 'settings.trade_allowed' : 'settings.trade_blocked'),
            ),
          )
        : null,
      row(
        'broker.s_live',
        badge(
          data.allow_live ? 'danger' : 'success',
          t(data.allow_live ? 'admin.live_allowed' : 'admin.live_blocked'),
        ),
      ),
    ),
  );
}

function renderSource() {
  const el = $('[data-broker-source]');
  if (data.source === 'database') {
    el.replaceChildren(
      t('broker.source_db', { by: data.updated_by ?? '—' }),
      ' ',
      timeAgo(data.updated_at),
    );
  } else {
    el.textContent = t('broker.source_env');
  }
  $('[data-broker-reset]').hidden = data.source !== 'database';
  const terminal = $('[data-terminal-open]');
  terminal.hidden = !data.terminal?.available;
  terminal.href = data.terminal?.path ?? '/mt5-terminal/';
}

function passwordHints() {
  for (const el of document.querySelectorAll('[data-password-state]')) {
    const set = data[`${el.dataset.passwordState}_set`];
    el.textContent = t(set ? 'broker.password_saved' : 'broker.password_none');
  }
}

/** The form from the server's values (after a load, a save or a reset — never mid-edit). */
function fill() {
  const form = $('[data-broker-form]');
  form.elements.login.value = data.login ?? '';
  form.elements.server.value = data.server ?? '';
  form.elements.symbol.value = data.symbol ?? 'XAUUSD';
  form.elements.server_utc_offset.value = data.server_utc_offset ?? '';
  for (const name of PROP_FIELDS) form.elements[name].value = data.prop?.[name] ?? 0;
  form.elements.trading_password.value = '';
  form.elements.clear_passwords.checked = false;
  form.elements.current_password.value = '';
  form.elements.code.value = '';
  passwordHints();
}

function render() {
  if (!data) return;
  renderSource();
  renderStatus();
}

async function refresh() {
  try {
    const fresh = await api.get('/admin/broker');
    data = { ...fresh };
    render();
  } catch {
    // the rest of the admin page shows connection problems; the status keeps its last value
  }
}

function pollFast() {
  clearInterval(poll);
  const until = Date.now() + AFTER_SAVE_FOR;
  poll = setInterval(() => {
    refresh();
    if (Date.now() > until) {
      clearInterval(poll);
      poll = setInterval(refresh, STATUS_EVERY);
    }
  }, AFTER_SAVE_EVERY);
}

const number = (v) => (v === '' || v === null ? null : Number(v));

function readForm(form) {
  const el = form.elements;
  // One master password for both services: the terminal is shared, and a price feed logged in
  // with the investor password would take the trading permission away from execution.
  let master = el.trading_password.value || null; // null = keep the stored one
  if (el.clear_passwords.checked) master = '';
  const prop = Object.fromEntries(PROP_FIELDS.map((n) => [n, number(el[n].value) ?? 0]));
  return {
    login: number(el.login.value),
    server: el.server.value.trim(),
    symbol: el.symbol.value.trim(),
    server_utc_offset: number(el.server_utc_offset.value),
    password: master,
    trading_password: master,
    prop,
    current_password: el.current_password.value,
    code: el.code.value.trim() || null,
  };
}

function validate(form, body) {
  const el = form.elements;
  let ok = true;
  const need = (input, bad, key) => {
    if (bad) {
      setFieldError(input, t(key));
      ok = false;
    }
  };
  need(el.login, !Number.isInteger(body.login) || body.login <= 0, 'broker.e_login');
  need(el.server, !body.server, 'broker.e_server');
  need(el.symbol, !/^[A-Za-z0-9._#+-]{1,32}$/.test(body.symbol), 'broker.e_symbol');
  need(
    el.server_utc_offset,
    body.server_utc_offset !== null &&
      (body.server_utc_offset < -12 || body.server_utc_offset > 14),
    'broker.e_offset',
  );
  need(el.current_password, !body.current_password, 'broker.e_current');
  const twoFactor = store.get('user')?.two_factor_enabled;
  need(el.code, twoFactor && !body.code, 'broker.e_code');
  return ok;
}

function showServerError(form, err) {
  if (err.code === 'INVALID_PASSWORD') {
    setFieldError(form.elements.current_password, t('errors.INVALID_PASSWORD'));
    form.elements.current_password.focus();
    return;
  }
  if (err.code === 'INVALID_CODE') {
    setFieldError(form.elements.code, t('errors.INVALID_CODE'));
    form.elements.code.focus();
    return;
  }
  setFormError($('[data-broker-error]'), errorText(err));
}

export function initBroker({ toast, confirmDialog }) {
  const form = $('[data-broker-form]');
  const saveBtn = $('[data-broker-save]');
  const resetBtn = $('[data-broker-reset]');
  $('[data-code-field]').hidden = !store.get('user')?.two_factor_enabled;

  // The terminal opens in a new tab through nginx, which checks the session: renew it first so
  // an expired access token does not bounce the tab back here.
  $('[data-terminal-open]').addEventListener('click', async (event) => {
    event.preventDefault();
    const { href } = event.currentTarget;
    try {
      await api.get('/admin/broker'); // a 401 here refreshes the session first
    } catch {
      // opened anyway: nginx sends a signed-out tab back to this page
    }
    window.open(href, '_blank', 'noopener,noreferrer');
  });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    clearFieldErrors(form);
    setFormError($('[data-broker-error]'), null);
    const body = readForm(form);
    if (!validate(form, body)) {
      form.querySelector('[aria-invalid="true"]')?.focus();
      return;
    }
    const account = `${body.login}@${body.server}`;
    const switching = data && `${data.login}@${data.server}` !== account;
    const ok = await confirmDialog({
      title: t(switching ? 'broker.confirm_switch_title' : 'broker.confirm_save_title'),
      body: t(switching ? 'broker.confirm_switch' : 'broker.confirm_save', { account }),
      confirmText: t('broker.save'),
      danger: switching,
      opener: saveBtn,
    });
    if (!ok) return;
    await whileBusy(saveBtn, 'common.saving', async () => {
      try {
        data = await api.put('/admin/broker', body);
        fill();
        render();
        toast(t('broker.saved'), { type: 'success' });
        pollFast();
      } catch (err) {
        showServerError(form, err);
      }
    });
  });

  resetBtn.addEventListener('click', async () => {
    clearFieldErrors(form);
    setFormError($('[data-broker-error]'), null);
    const el = form.elements;
    const body = {
      current_password: el.current_password.value,
      code: el.code.value.trim() || null,
    };
    if (!body.current_password) {
      setFieldError(el.current_password, t('broker.e_current'));
      el.current_password.focus();
      return;
    }
    const ok = await confirmDialog({
      title: t('broker.reset'),
      body: t('broker.confirm_reset'),
      confirmText: t('broker.reset'),
      danger: true,
      opener: resetBtn,
    });
    if (!ok) return;
    await whileBusy(resetBtn, null, async () => {
      try {
        data = await api.post('/admin/broker/reset', body);
        fill();
        render();
        toast(t('broker.reset_done'), { type: 'success' });
        pollFast();
      } catch (err) {
        showServerError(form, err);
      }
    });
  });

  document.addEventListener('languagechange', () => {
    render();
    if (data) passwordHints();
  });
}

export async function loadBroker() {
  try {
    data = await api.get('/admin/broker');
    fill();
    render();
    poll = setInterval(refresh, STATUS_EVERY);
  } catch (err) {
    if (err.status === 403) return; // the page shows the forbidden banner
    const box = $('[data-broker-status]');
    box.removeAttribute('aria-busy');
    box.replaceChildren(h('p', { class: 'muted text-sm' }, errorText(err)));
  }
}
