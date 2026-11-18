// Page bootstrap: every app page starts with `const { socket } = await boot();`
// The auth pages use `boot({ realtime: false, requireAuth: false })`.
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
