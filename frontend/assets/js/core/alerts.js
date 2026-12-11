// System alerts from the WebSocket `system` channel, kept for this browser session (newest first).
// The server has no alert history endpoint, so the list is honest about its scope: what arrived
// while the app was open. Telegram receives the same alerts.
import { formatMoney } from './format.js';
import { t } from './i18n.js';
import { store } from './store.js';

const KEY = 'alerts';
const MAX = 50;

// type -> severity and a function that builds the message from the event data.
const ticketList = (d) => (d.tickets ?? []).map((n) => `#${n}`).join('، ');
const strategy = (d) => (d.strategy ? t(`strategy.${d.strategy}`) : '—');
export const ALERT_TYPES = {
  'data.stale': {
    tone: 'danger',
    text: (d) => t('alerts.data_stale', { symbol: d.symbol ?? 'XAUUSD' }),
  },
  'data.recovered': {
    tone: 'success',
    text: (d) => t('alerts.data_recovered', { symbol: d.symbol ?? 'XAUUSD' }),
  },
  'killswitch.changed': {
    tone: (d) => (d.active ? 'danger' : 'success'),
    text: (d) => t(d.active ? 'alerts.kill_on' : 'alerts.kill_off', { by: d.changed_by ?? '—' }),
  },
  'strategy.unhealthy': {
    tone: 'warning',
    text: (d) =>
      t('alerts.strategy_unhealthy', {
        strategy: strategy(d),
        pf: d.profit_factor,
        window: d.window,
        min: d.min_profit_factor,
      }),
  },
  'strategy.recovered': {
    tone: 'success',
    text: (d) => t('alerts.strategy_recovered', { strategy: strategy(d), pf: d.profit_factor }),
  },
  'risk.limit_reached': {
    tone: 'danger',
    text: (d) => t('alerts.risk_limit', { reason: t(`reject.${d.reason}`) }),
  },
  'execution.failed': {
    tone: 'danger',
    text: (d) => t('alerts.execution_failed', { message: d.message ?? d.reason ?? d.code ?? '—' }),
  },
  'execution.orphan': {
    tone: 'warning',
    text: (d) => t('alerts.execution_orphan', { tickets: ticketList(d) }),
  },
  'execution.kill_close_failed': {
    tone: 'danger',
    text: (d) => t('alerts.kill_close_failed', { tickets: ticketList(d) }),
  },
  'execution.worker_error': {
    tone: 'danger',
    text: (d) => t('alerts.worker_error', { error: String(d.error ?? '').slice(0, 200) }),
  },
  'ai.budget_exceeded': {
    tone: 'warning',
    text: (d) =>
      t('alerts.ai_budget', {
        spent: formatMoney(d.spent ?? 0),
        budget: formatMoney(d.budget ?? 0),
      }),
  },
  'report.daily': { tone: 'info', text: () => t('alerts.report_daily'), href: '/reports.html' },
  'report.learning': {
    tone: 'info',
    text: () => t('alerts.report_learning'),
    href: '/admin.html#admin-learning',
  },
};

function read() {
  try {
    return JSON.parse(sessionStorage.getItem(KEY)) ?? [];
  } catch {
    return [];
  }
}

function write(list) {
  try {
    sessionStorage.setItem(KEY, JSON.stringify(list));
  } catch {
    // Storage blocked: the list still lives in the store for this page.
  }
  store.set('alerts', list);
}

/** Message and tone for a stored alert, rendered in the current language. */
export function describeAlert(alert) {
  const spec = ALERT_TYPES[alert.type];
  if (!spec) return { tone: 'info', text: alert.type };
  const tone = typeof spec.tone === 'function' ? spec.tone(alert.data) : spec.tone;
  return { tone, text: spec.text(alert.data ?? {}), href: spec.href };
}

export function markAlertsRead() {
  write(read().map((a) => ({ ...a, read: true })));
}

export function clearAlerts() {
  write([]);
}

/** Listen on the socket for every alert type. `onNew` gets each new alert (for a toast). */
export function watchAlerts(socket, onNew) {
  store.set('alerts', read());
  for (const type of Object.keys(ALERT_TYPES)) {
    socket.on(type, (data) => {
      const alert = {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
        type,
        data,
        at: new Date().toISOString(),
        read: false,
      };
      write([alert, ...read()].slice(0, MAX));
      onNew?.(alert);
    });
  }
}
