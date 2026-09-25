// Session helpers for the auth pages and the shell (P4-T13). The session itself lives in
// httpOnly cookies set by the API; JS only ever sees the CSRF token.
import { api } from './api.js';
import { hasKey, t } from './i18n.js';

/** Only same-origin paths are allowed as a post-login destination (no open redirect). */
export function safeNext(raw) {
  if (typeof raw !== 'string' || !raw.startsWith('/') || raw.startsWith('//')) return '/';
  if (raw.includes('\\') || /^\/(login|register)(\.html)?(\?|$)/.test(raw)) return '/';
  return raw;
}

export async function logout() {
  try {
    await api.post('/auth/logout');
  } catch {
    // The cookies expire anyway; leave the page regardless.
  }
  globalThis.location.assign('/login.html?logged_out=1');
}

/** A user-facing message for an ApiError: its code translated when we know it. */
export function errorText(err) {
  const code = err?.code;
  if (code === 'RATE_LIMITED') {
    const minutes = Math.max(1, Math.ceil((err.details?.retry_after ?? 60) / 60));
    return t('errors.RATE_LIMITED', { minutes });
  }
  if (code && hasKey(`errors.${code}`)) return t(`errors.${code}`);
  return t('common.error_generic');
}
