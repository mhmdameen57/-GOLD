// Public status page (P0-T05, redesign 2026-12): GET /health, no sign-in. One verdict at the top,
// then each dependency with its response time or error type. Re-checks every 30 s.
import { request } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import { formatNumber, formatTime } from '../core/format.js';
import { getLanguage, hasKey, setLanguage, t } from '../core/i18n.js';

await boot({ realtime: false, requireAuth: false });
const { badge } = await import('../core/ui.js');

const $ = (sel) => document.querySelector(sel);
const list = $('[data-checks]');
const overall = $('[data-overall]');
const hero = $('[data-overall-box]');
const button = $('[data-refresh]');
let last = null; // { state, data, at }

$('[data-lang]').addEventListener('click', () => setLanguage(getLanguage() === 'ar' ? 'en' : 'ar'));

function row(name, check) {
  const up = check.status === 'up';
  return h(
    'li',
    { class: 'check-row', dataset: { check: name, state: check.status } },
    h(
      'span',
      { class: 'check-name' },
      hasKey(`statuspage.svc_${name}`) ? t(`statuspage.svc_${name}`) : name,
    ),
    h(
      'span',
      { class: 'check-facts' },
      typeof check.latency_ms === 'number'
        ? h(
            'span',
            { class: 'muted text-sm num' },
            `${formatNumber(check.latency_ms, { digits: 1 })} ms`,
          )
        : null,
      check.error ? h('span', { class: 'muted text-xs mono', dir: 'ltr' }, check.error) : null,
      badge(up ? 'success' : 'danger', t(up ? 'statuspage.up' : 'statuspage.down')),
    ),
  );
}

function render() {
  const state = last?.state ?? 'pending';
  hero.dataset.state = state;
  overall.removeAttribute('data-i18n');
  const verdict = t(`statuspage.overall_${state}`);
  if (overall.textContent !== verdict) overall.textContent = verdict; // live region: changes only
  button.textContent = t('statuspage.recheck');
  if (!last) return;
  list.removeAttribute('aria-busy');
  if (last.data) {
    list.replaceChildren(...Object.entries(last.data.checks).map(([name, c]) => row(name, c)));
    $('[data-version]').textContent = last.data.version;
  } else {
    list.replaceChildren(row('api', { status: 'down' }));
  }
  $('[data-checked-at]').textContent = formatTime(last.at, { seconds: true });
}

async function refresh() {
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  try {
    const { data } = await request('/health', {
      timeoutMs: 8000,
      acceptStatuses: [503],
      raw: true,
    });
    last = { state: data.status === 'ok' ? 'up' : 'down', data, at: new Date() };
  } catch {
    last = { state: 'unreachable', data: null, at: new Date() };
  } finally {
    button.disabled = false;
    button.removeAttribute('aria-busy');
  }
  render();
}

document.addEventListener('languagechange', render);
button.addEventListener('click', refresh);
render();
await refresh();
setInterval(refresh, 30000);
