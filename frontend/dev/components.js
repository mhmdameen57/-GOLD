// Component gallery (P4-T09 acceptance page). Best viewed with ?mock=1.
import { api } from '/assets/js/core/api.js';
import { boot } from '/assets/js/core/boot.js';
import { h } from '/assets/js/core/dom.js';
import { formatDateTime, formatPrice } from '/assets/js/core/format.js';
import { t } from '/assets/js/core/i18n.js';

const { socket } = await boot();
const { confirmDialog } = await import('/assets/js/components/app-modal.js');
const { toast } = await import('/assets/js/components/app-toast.js');

// --- Badges -------------------------------------------------------------------
const badgeRow = document.querySelector('[data-badges]');
const STATUSES = ['active', 'open', 'partially_closed', 'closed', 'expired', 'rejected', 'failed'];
function renderBadges() {
  badgeRow.replaceChildren(
    ...STATUSES.map((s) => {
      const b = document.createElement('status-badge');
      b.status = s;
      return b;
    }),
  );
}
renderBadges();
document.addEventListener('languagechange', renderBadges);

// --- Signals, table, chart ------------------------------------------------------
const chart = document.querySelector('price-chart');
const table = document.querySelector('data-table');
const signalGrid = document.querySelector('[data-signals]');

const directionCell = (row) =>
  h(
    'span',
    { class: 'direction', dataset: { dir: row.direction } },
    t(`direction.${row.direction}`),
  );

table.columns = [
  {
    key: 'created_at',
    labelKey: 'gallery.col_time',
    sortable: true,
    // Dates contain Arabic words in Arabic: no forced-LTR `.num` wrapper.
    render: (r) => formatDateTime(r.created_at),
  },
  {
    key: 'direction',
    labelKey: 'gallery.col_direction',
    sortable: true,
    render: directionCell,
    searchValue: (r) => t(`direction.${r.direction}`),
  },
  {
    key: 'strategy',
    labelKey: 'gallery.col_strategy',
    sortable: true,
    render: (r) => t(`strategy.${r.strategies[0]?.name}`),
    sortValue: (r) => t(`strategy.${r.strategies[0]?.name}`),
    searchValue: (r) => t(`strategy.${r.strategies[0]?.name}`),
  },
  {
    key: 'entry',
    labelKey: 'gallery.col_entry',
    sortable: true,
    align: 'end',
    render: (r) => h('span', { class: 'num' }, formatPrice(r.entry)),
  },
  {
    key: 'status',
    labelKey: 'gallery.col_status',
    sortable: true,
    render: (r) => {
      const b = document.createElement('status-badge');
      b.status = r.status;
      return b;
    },
    searchValue: (r) => t(`status.${r.status}`),
  },
];
table.state = 'loading';

let signals = [];
async function loadSignals() {
  table.state = 'loading';
  try {
    ({ items: signals } = await api.get('/signals'));
    table.rows = signals;
    chart.setSignals(signals);
    signalGrid.replaceChildren(
      ...signals.slice(0, 4).map((s) => {
        const card = document.createElement('signal-card');
        card.setAttribute('interactive', '');
        card.signal = s;
        return card;
      }),
    );
  } catch {
    table.state = 'error';
  }
}
loadSignals();
table.addEventListener('retry', loadSignals);
table.addEventListener('row-select', (e) => chart.focusSignal(e.detail));
signalGrid.addEventListener('signal-select', (e) => {
  chart.focusSignal(e.detail);
  chart.scrollIntoView({ behavior: 'smooth', block: 'center' });
});

document.querySelector('[data-table-states]').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-state]');
  if (!btn) return;
  for (const b of e.currentTarget.querySelectorAll('button'))
    b.setAttribute('aria-pressed', String(b === btn));
  const state = btn.dataset.state;
  if (state === 'ready') table.rows = signals;
  else if (state === 'empty') table.rows = [];
  else table.state = state;
});

socket?.on('price.tick', (tick) => chart.applyTick(tick));
socket?.on('signal.created', (signal) => {
  signals = [signal, ...signals];
  table.rows = signals;
  chart.setSignals(signals);
  toast(
    `${t(`direction.${signal.direction}`)} ${signal.timeframe} · ${formatPrice(signal.entry)}`,
    { type: 'info' },
  );
});

// --- Feedback -------------------------------------------------------------------
document
  .querySelector('[data-action="toast"]')
  .addEventListener('click', () => toast(t('gallery.toast_info'), { type: 'success' }));
document
  .querySelector('[data-action="toast-error"]')
  .addEventListener('click', () => toast(t('gallery.toast_error'), { type: 'error' }));
document.querySelector('[data-action="modal"]').addEventListener('click', async () => {
  const confirmed = await confirmDialog({
    title: t('gallery.modal_title'),
    body: t('gallery.modal_body'),
  });
  toast(confirmed ? t('common.confirm') : t('common.cancel'));
});
