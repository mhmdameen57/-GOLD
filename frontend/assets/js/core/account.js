// Account summary shared by every page (the market bar shows balance, equity and today's P/L).
// One poll for the whole page: pages read store 'account' instead of fetching /account again.
import { api } from './api.js';
import { store } from './store.js';

const REFRESH_MS = 30000;
let timer = null;

export async function refreshAccount() {
  try {
    store.set('account', await api.get('/account'));
  } catch {
    // Keep the last values; the next refresh retries.
  }
  return store.get('account');
}

/** Start polling once (boot() calls this); safe to call again. */
export function watchAccount() {
  if (timer) return;
  refreshAccount();
  timer = setInterval(refreshAccount, REFRESH_MS);
}
