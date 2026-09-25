import { request } from '../core/api.js';

const LABELS = {
  database: 'قاعدة البيانات',
  redis: 'Redis',
};
const STATE_TEXT = {
  up: 'يعمل',
  down: 'متوقف',
  pending: 'جارٍ الفحص…',
};

const list = document.querySelector('[data-checks]');
const overall = document.querySelector('[data-overall]');
const version = document.querySelector('[data-version]');
const checkedAt = document.querySelector('[data-checked-at]');
const button = document.querySelector('[data-refresh]');

function row(name, state, latencyMs) {
  const li = document.createElement('li');
  const label = document.createElement('span');
  label.textContent = LABELS[name] ?? name;

  const badge = document.createElement('span');
  badge.className = 'badge';
  badge.dataset.state = state;
  badge.textContent = STATE_TEXT[state];
  if (state === 'up' && typeof latencyMs === 'number') {
    const ms = document.createElement('span');
    ms.className = 'num';
    ms.textContent = ` ${latencyMs} ms`;
    badge.append(ms);
  }

  li.append(label, badge);
  return li;
}

function setOverall(state, text) {
  overall.dataset.state = state;
  overall.textContent = text;
}

async function refresh() {
  button.disabled = true;
  setOverall('pending', STATE_TEXT.pending);
  try {
    const { data } = await request('/health', {
      timeoutMs: 8000,
      acceptStatuses: [503],
      raw: true,
    });
    list.replaceChildren(
      ...Object.entries(data.checks).map(([name, c]) => row(name, c.status, c.latency_ms)),
    );
    setOverall(
      data.status === 'ok' ? 'up' : 'down',
      data.status === 'ok' ? 'كل الخدمات تعمل' : 'بعض الخدمات متوقفة',
    );
    version.textContent = data.version;
  } catch {
    list.replaceChildren(row('api', 'down'));
    setOverall('down', 'تعذّر الوصول إلى الخادم');
  } finally {
    checkedAt.textContent = new Intl.DateTimeFormat('ar', { timeStyle: 'medium' }).format(
      new Date(),
    );
    button.disabled = false;
  }
}

button.addEventListener('click', refresh);
refresh();
