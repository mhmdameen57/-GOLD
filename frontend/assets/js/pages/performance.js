// Performance (P4-T17): equity, summary, months (tinted cell + signed text), strategies, and live vs
// backtest per strategy — the paper account, or the broker account's real trades once connected.
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h } from '../core/dom.js';
import { formatMoney, formatNumber, formatPercent, formatR } from '../core/format.js';
import { t } from '../core/i18n.js';
import { money, rMultiple, setModeBanner, strategyName } from '../core/ui.js';

await boot();

const $ = (sel) => document.querySelector(sel);
const tile = (name) => $(`[data-tile="${name}"]`);
const equityChart = $('[data-equity]');
const monthlyTable = $('[data-monthly]');
const strategyTable = $('[data-by-strategy]');
let range = new URLSearchParams(location.search).get('range') ?? 'all';
let data = null;

const pct = (v) => (v === null || v === undefined ? '—' : formatPercent(v / 100, { digits: 2 }));
const pf = (v) => (v === null || v === undefined ? '—' : formatNumber(v));

function toneOf(value) {
  if (!value) return 'flat';
  return value > 0 ? 'gain' : 'loss';
}

/** Coloured cell + signed amount + a word, so the result never depends on colour alone. */
function toneCell(value) {
  const tone = toneOf(value);
  return h(
    'span',
    { class: 'cell-tone num', dataset: { tone } },
    formatMoney(value, { sign: true }),
    h('span', { class: 'visually-hidden' }, ` (${t(`performance.${tone}`)})`),
  );
}

monthlyTable.setAttribute('empty-key', 'performance.no_trades');
monthlyTable.columns = [
  {
    key: 'month',
    labelKey: 'performance.month',
    sortable: true,
    render: (r) => h('span', { class: 'num' }, r.month),
  },
  {
    key: 'trades',
    labelKey: 'performance.trades',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, r.trades),
  },
  {
    key: 'net',
    labelKey: 'performance.net',
    align: 'end',
    sortable: true,
    render: (r) => toneCell(r.net),
  },
  {
    key: 'return_pct',
    labelKey: 'performance.return',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, pct(r.return_pct)),
  },
  {
    key: 'win_rate',
    labelKey: 'performance.win_rate',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, formatPercent(r.win_rate, { digits: 0 })),
  },
];

strategyTable.setAttribute('empty-key', 'performance.no_trades');
strategyTable.columns = [
  { key: 'strategy', labelKey: 'signals.col_strategy', render: (r) => strategyName(r.strategy) },
  {
    key: 'trades',
    labelKey: 'performance.trades',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, r.trades),
  },
  {
    key: 'net',
    labelKey: 'performance.net',
    align: 'end',
    sortable: true,
    render: (r) => money(r.net),
  },
  {
    key: 'win_rate',
    labelKey: 'performance.win_rate',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, formatPercent(r.win_rate, { digits: 0 })),
  },
  {
    key: 'profit_factor',
    labelKey: 'performance.profit_factor',
    align: 'end',
    render: (r) => h('span', { class: 'num' }, pf(r.profit_factor)),
  },
  { key: 'avg_r', labelKey: 'performance.avg_r', align: 'end', render: (r) => rMultiple(r.avg_r) },
];

function renderTiles(s) {
  tile('net').setAttribute('value', formatMoney(s.net_profit, { sign: true }));
  tile('net').setAttribute('tone', s.net_profit >= 0 ? 'positive' : 'negative');
  tile('win_rate').setAttribute('value', formatPercent(s.win_rate, { digits: 1 }));
  tile('profit_factor').setAttribute('value', pf(s.profit_factor));
  tile('max_dd').setAttribute('value', pct(s.max_drawdown_pct));
  tile('avg_r').setAttribute('value', formatR(s.avg_r));
  tile('trades').setAttribute('value', String(s.trades));
  tile('return').setAttribute('value', pct(s.return_pct));
  tile('streak').setAttribute('value', String(s.longest_losing_streak));
}

/** What the numbers leave out: trades still without a P/L, and the account's trades that the
 * platform did not open. */
function renderNote() {
  const parts = [];
  if (data.unknown_pnl) parts.push(t('performance.unknown_pnl', { count: data.unknown_pnl }));
  if (data.outside_pnl) {
    parts.push(
      t('performance.outside_pnl', { amount: formatMoney(data.outside_pnl, { sign: true }) }),
    );
  }
  const note = $('[data-perf-note]');
  note.hidden = !parts.length;
  note.textContent = parts.join(' ');
}

function renderComparison(rows) {
  const metric = (m, key, fmt) => (m ? fmt(m[key]) : '—');
  const fmts = [
    ['performance.trades', 'trades', (v) => (v ?? '—').toString()],
    ['performance.win_rate', 'win_rate', (v) => formatPercent(v, { digits: 1 })],
    ['performance.profit_factor', 'profit_factor', pf],
    ['performance.avg_r', 'avg_r', formatR],
  ];
  if (!rows.length) {
    $('[data-comparison]').replaceChildren(
      h('p', { class: 'empty-state' }, t('performance.no_trades')),
    );
    return;
  }
  const box = $('[data-comparison]');
  box.tabIndex = 0;
  box.setAttribute('role', 'region');
  box.setAttribute('aria-label', t('performance.comparison'));
  box.replaceChildren(
    h(
      'table',
      { class: 'table compare-table' },
      h('caption', { class: 'visually-hidden' }, t('performance.comparison')),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', { scope: 'col', rowspan: 2 }, t('signals.col_strategy')),
          h(
            'th',
            { scope: 'colgroup', colspan: fmts.length },
            t(data.mode === 'paper' ? 'performance.c_live' : 'performance.c_broker'),
          ),
          h('th', { scope: 'colgroup', colspan: fmts.length }, t('performance.c_backtest')),
        ),
        h(
          'tr',
          {},
          [...fmts, ...fmts].map(([key]) =>
            h('th', { scope: 'col', dataset: { align: 'end' } }, t(key)),
          ),
        ),
      ),
      h(
        'tbody',
        {},
        rows.map((row) =>
          h(
            'tr',
            {},
            h('th', { scope: 'row' }, strategyName(row.strategy)),
            fmts.map(([, key, fmt]) =>
              h('td', { class: 'num', dataset: { align: 'end' } }, metric(row.live, key, fmt)),
            ),
            row.backtest
              ? fmts.map(([, key, fmt]) =>
                  h(
                    'td',
                    { class: 'num', dataset: { align: 'end' } },
                    metric(row.backtest, key, fmt),
                  ),
                )
              : h('td', { class: 'muted', colspan: fmts.length }, t('performance.no_backtest')),
          ),
        ),
      ),
    ),
  );
}

function render() {
  if (!data) return;
  setModeBanner($('[data-mode-banner]'), data.mode, data.account);
  const subtitle = $('[data-subtitle]');
  subtitle.removeAttribute('data-i18n'); // follows the account, not the static key
  subtitle.textContent = t(
    data.mode === 'paper' ? 'performance.subtitle' : 'performance.subtitle_broker',
  );
  const compareTitle = $('#perf-compare');
  compareTitle.removeAttribute('data-i18n');
  compareTitle.textContent = t(
    data.mode === 'paper' ? 'performance.comparison' : 'performance.comparison_broker',
  );
  renderTiles(data.summary);
  renderNote();
  const empty = !data.summary.trades;
  const emptyBox = $('[data-empty]');
  emptyBox.hidden = !empty;
  emptyBox.textContent = empty ? t('performance.no_trades') : '';
  equityChart.hidden = empty;
  equityChart.setSeries(
    empty ? [] : [{ label: t('performance.equity_series'), points: data.equity }],
  );
  monthlyTable.rows = [...data.monthly].reverse();
  strategyTable.rows = data.by_strategy;
  renderComparison(data.comparison);
}

async function load() {
  for (const b of document.querySelectorAll('[data-range] button'))
    b.setAttribute('aria-pressed', String(b.dataset.value === range));
  monthlyTable.state = 'loading';
  strategyTable.state = 'loading';
  const from =
    range === 'all' ? undefined : new Date(Date.now() - Number(range) * 86400000).toISOString();
  try {
    data = await api.get('/performance', { query: { from } });
    render();
  } catch {
    monthlyTable.state = 'error';
    strategyTable.state = 'error';
  }
}

for (const button of document.querySelectorAll('[data-range] button')) {
  button.addEventListener('click', () => {
    range = button.dataset.value;
    const url = new URL(location.href);
    url.searchParams.set('range', range);
    history.replaceState(null, '', url);
    load();
  });
}
monthlyTable.addEventListener('retry', load);
strategyTable.addEventListener('retry', load);
document.addEventListener('languagechange', render);

await load();
