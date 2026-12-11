// Page bootstrap: every app page starts with `const { socket } = await boot();`
// The auth pages use `boot({ realtime: false, requireAuth: false })`.
import { refreshAccount, watchAccount } from './account.js';
import { describeAlert, watchAlerts } from './alerts.js';
import { api } from './api.js';
import { isMockEnabled } from './config.js';
import { setFormatTimeZone } from './format.js';
import { initI18n } from './i18n.js';
import { store } from './store.js';
import { initTheme } from './theme.js';
import { connectSocket } from './ws.js';

/**
 * `requireAuth` (default): wait for /me. Without a session api.js sends the browser to the login
 * page, and boot() never resolves so the page script stops instead of firing more requests.
 */
export async function boot({ realtime = true, requireAuth = true } = {}) {
  store.set('mock', isMockEnabled());
  initTheme();
  await initI18n();

  // Check the session before any component renders and starts its own requests.
  if (requireAuth) {
    try {
      const user = await api.get('/me');
      store.set('user', user);
      setFormatTimeZone(user.timezone); // every time on the page in the user's zone
    } catch (err) {
      if (err.status === 401) return new Promise(() => {});
      throw err;
    }
  }

  // Define components only after the dictionary is loaded.
  await import('../components/index.js');

  let socket = null;
  if (realtime) {
    socket = await connectSocket();
    socket.subscribe('prices', 'signals', 'trades', 'system');
    // The market bar (app-shell) shows the live quote on every page, and the account to admins
    // (the account and trade endpoints are admin-only on the server).
    socket.on('price.tick', (tick) => store.set('tick', tick));
    if (store.get('user')?.role === 'admin') {
      for (const event of ['trade.opened', 'trade.closed', 'trade.updated']) {
        socket.on(event, refreshAccount);
      }
      watchAccount();
    }
    // System alerts go to the bell in the top bar; urgent ones also raise a toast (not the kill
    // switch: its state is always visible in the top bar, and its own button already confirms).
    const { toast } = await import('../components/app-toast.js');
    watchAlerts(socket, (alert) => {
      const { tone, text } = describeAlert(alert);
      if (alert.type !== 'killswitch.changed' && (tone === 'danger' || tone === 'warning')) {
        toast(text, { type: tone === 'danger' ? 'error' : 'warning' });
      }
    });
    socket.on('killswitch.changed', (data) =>
      store.set('killSwitch', {
        active: data.active,
        changed_at: data.changed_at,
        changed_by: data.changed_by,
      }),
    );
  }
  return { socket };
}
