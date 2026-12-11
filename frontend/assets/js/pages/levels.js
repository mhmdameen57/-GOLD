// Levels & indicators: a price ladder of the support/resistance levels around the live price
// (GET /levels), the daily/weekly floor pivots, and the latest indicator row per timeframe
// (GET /indicators). Every reading on this page is a direct comparison of the numbers shown.
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h, icon, onLanguageChange } from '../core/dom.js';
import {
  formatDateTime,
  formatMoney,
  formatNumber,
  formatPercent,
  formatPrice,
  formatTime,
} from '../core/format.js';
import { t } from '../core/i18n.js';
import { load, save } from '../core/storage.js';
import { store } from '../core/store.js';
import { bidiText, timeAgo } from '../core/ui.js';

await boot();

const $ = (sel) => document.querySelector(sel);
const ladder = $('[data-ladder]');
const pivotsBox = $('[data-pivots]');
const indPanel = $('[data-ind-panel]');
const indAsOf = $('[data-ind-asof]');
const staleBanner = $('[data-stale]');
const tfGroup = $('[data-level-tf]');
const indTabs = [...document.querySelectorAll('[data-ind-tabs] [role="tab"]')];
const q = (name) => document.querySelector(`[data-q="${name}"]`);

const STALE_AFTER_MS = 90_000;
const IND_TTL_MS = 60_000;

const state = {
  levelTf: load('levels_tf') ?? 'H4',
  indTf: load('levels_ind_tf') ?? 'H1',
  levels: null, // { timeframe, levels, pivots } | 'error'
  price: null,
  priceAt: null, // ms of the last price received
  ind: new Map(), // tf → { at, data } | { at, error }
};

// --- Price -----------------------------------------------------------------------------------

function setPrice(price, atMs) {
  if (typeof price !== 'number') return;
  state.price = price;
  state.priceAt = atMs;
  renderQuote();
  updateLadder();
  renderPivots();
  renderIndicators();
}

store.subscribe('tick', (tick) => tick && setPrice(tick.price, tick.time * 1000));
store.subscribe('connection', () => renderStale());

function renderStale() {
  const conn = store.get('connection');
  const age = state.priceAt ? Date.now() - state.priceAt : 0;
  let text = '';
  if (conn !== 'open' && conn !== 'connecting' && conn !== 'idle') {
    text = t('levels.stale_disconnected', {
      time: state.priceAt ? formatTime(state.priceAt) : '—',
    });
  } else if (state.priceAt && age > STALE_AFTER_MS) {
    text = t('levels.stale_old', { time: formatTime(state.priceAt) });
  }
  staleBanner.hidden = !text;
  if (text) staleBanner.textContent = text;
}
setInterval(renderStale, 15_000);

/** Signed distance from the live price: "+$12.40 · +0.47%". */
function distance(level) {
  if (state.price === null) return '—';
  const d = level - state.price;
  return `${formatMoney(d, { sign: true })} · ${formatPercent(d / state.price, { digits: 2, sign: true })}`;
}

function nearest() {
  const levels = Array.isArray(state.levels?.levels) ? state.levels.levels : [];
  if (state.price === null) return { above: null, below: null };
  let above = null;
  let below = null;
  for (const lv of levels) {
    if (lv.price > state.price && (!above || lv.price < above.price)) above = lv;
    if (lv.price <= state.price && (!below || lv.price > below.price)) below = lv;
  }
  return { above, below };
}

function renderQuote() {
  q('price').textContent = formatPrice(state.price);
  q('price-at').replaceChildren(
    state.priceAt ? timeAgo(new Date(state.priceAt).toISOString()) : '',
  );
  const { above, below } = nearest();
  q('above').textContent = above ? formatPrice(above.price) : '—';
  q('above-dist').textContent = above ? distance(above.price) : '';
  q('below').textContent = below ? formatPrice(below.price) : '—';
  q('below-dist').textContent = below ? distance(below.price) : '';
  const p = state.levels?.pivots?.daily?.P;
  q('pivot').textContent = formatPrice(p);
  q('pivot-side').textContent =
    typeof p === 'number' && state.price !== null
      ? t(state.price >= p ? 'levels.price_above' : 'levels.price_below')
      : '';
}

// --- Ladder ----------------------------------------------------------------------------------

const rungs = new Map(); // level price → { li, dist }
let nowRung = null;

function skeletonRows(n) {
  return Array.from({ length: n }, () =>
    h('li', { class: 'rung rung-skeleton' }, h('span', { class: 'skeleton' })),
  );
}

function stateBlock(text, retry) {
  return h(
    'li',
    { class: 'empty-state ladder-state' },
    h('span', {}, text),
    retry
      ? h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: retry },
          t('common.retry'),
        )
      : null,
  );
}

function renderLadder() {
  rungs.clear();
  nowRung = null;
  const data = state.levels;
  if (data === null) {
    ladder.setAttribute('aria-busy', 'true');
    ladder.replaceChildren(...skeletonRows(6));
    return;
  }
  ladder.removeAttribute('aria-busy');
  if (data === 'error') {
    ladder.replaceChildren(stateBlock(t('levels.error'), loadLevels));
    return;
  }
  if (!data.levels.length) {
    ladder.replaceChildren(stateBlock(t('levels.empty', { tf: data.timeframe })));
    return;
  }
  const maxTouches = Math.max(...data.levels.map((l) => l.touches));
  const sorted = [...data.levels].sort((a, b) => b.price - a.price);
  const items = sorted.map((lv) => {
    const dist = h('span', { class: 'rung-dist num' });
    const tag = h('span', { class: 'rung-tag', hidden: true });
    const bar = h(
      'span',
      { class: 'rung-bar', 'aria-hidden': 'true' },
      h('span', { class: 'rung-bar-fill' }),
    );
    bar.style.setProperty('--strength', String(lv.touches / maxTouches));
    const li = h(
      'li',
      { class: 'rung', dataset: { kind: lv.kind, price: String(lv.price) } },
      h('span', { class: 'rung-price num' }, formatPrice(lv.price)),
      h(
        'span',
        { class: 'rung-kind' },
        h(
          'status-badge',
          { tone: lv.kind === 'support' ? 'success' : 'danger' },
          t(`levels.kind_${lv.kind}`),
        ),
      ),
      h(
        'span',
        { class: 'rung-strength' },
        bar,
        h('span', { class: 'rung-touches' }, t('levels.touches', { count: lv.touches })),
      ),
      dist,
      h(
        'span',
        { class: 'rung-meta' },
        t('levels.last_touch'),
        ' ',
        timeAgo(lv.last_touch),
        h(
          'span',
          { class: 'visually-hidden' },
          ` · ${t('levels.first_touch')} ${formatDateTime(lv.first_touch)}`,
        ),
      ),
      tag,
    );
    li.title = `${t('levels.first_touch')}: ${formatDateTime(lv.first_touch)} · ${t('levels.last_touch')}: ${formatDateTime(lv.last_touch)}`;
    rungs.set(lv.price, { li, dist, tag, price: lv.price });
    return li;
  });
  nowRung = h(
    'li',
    { class: 'rung-now' },
    h('span', { class: 'rung-now-label' }, icon('dot'), t('levels.price_now')),
    h('span', { class: 'rung-now-price num' }),
  );
  ladder.replaceChildren(...items);
  updateLadder();
}

/** Distances, the live price marker and the nearest level on each side — on every tick. */
function updateLadder() {
  if (!nowRung) return;
  const { above, below } = nearest();
  for (const r of rungs.values()) {
    r.dist.textContent = distance(r.price);
    const side = r.price === above?.price ? 'above' : r.price === below?.price ? 'below' : '';
    if (side) r.li.dataset.nearest = side;
    else delete r.li.dataset.nearest;
    r.tag.hidden = !side;
    if (side)
      r.tag.textContent = t(side === 'above' ? 'levels.nearest_above' : 'levels.nearest_below');
  }
  nowRung.querySelector('.rung-now-price').textContent = formatPrice(state.price);
  if (state.price === null) {
    nowRung.remove();
    return;
  }
  // The marker sits under the lowest level above the price.
  const first = [...ladder.children].find(
    (li) => li !== nowRung && Number(li.dataset.price) <= state.price,
  );
  if (first) {
    if (first.previousElementSibling !== nowRung) ladder.insertBefore(nowRung, first);
  } else if (ladder.lastElementChild !== nowRung) ladder.append(nowRung);
}

async function loadLevels() {
  state.levels = null;
  renderLadder();
  renderPivots();
  try {
    state.levels = await api.get('/levels', { query: { tf: state.levelTf } });
  } catch {
    state.levels = 'error';
  }
  renderLadder();
  renderPivots();
  renderQuote();
}

function selectLevelTf(tf) {
  state.levelTf = tf;
  save('levels_tf', tf);
  for (const b of tfGroup.querySelectorAll('button'))
    b.setAttribute('aria-pressed', String(b.dataset.tf === tf));
  loadLevels();
}

tfGroup.addEventListener('click', (e) => {
  const b = e.target.closest('button[data-tf]');
  if (b && b.dataset.tf !== state.levelTf) selectLevelTf(b.dataset.tf);
});

// --- Pivots ----------------------------------------------------------------------------------

const PIVOT_ROWS = ['R3', 'R2', 'R1', 'P', 'S1', 'S2', 'S3'];

/** "Between S1 and P" for one period, from the live price. */
function bracket(pv) {
  if (state.price === null) return null;
  const sorted = PIVOT_ROWS.map((k) => [k, pv[k]])
    .filter(([, v]) => typeof v === 'number')
    .sort((a, b) => a[1] - b[1]);
  if (!sorted.length) return null;
  if (state.price < sorted[0][1]) return t('levels.pivot_below_all', { name: sorted[0][0] });
  if (state.price >= sorted.at(-1)[1])
    return t('levels.pivot_above_all', { name: sorted.at(-1)[0] });
  const i = sorted.findIndex(([, v]) => v > state.price);
  return t('levels.pivot_between', { low: sorted[i - 1][0], high: sorted[i][0] });
}

let pivotKey = '';

function renderPivots() {
  const data = state.levels;
  if (data === null) {
    pivotKey = '';
    pivotsBox.setAttribute('aria-busy', 'true');
    pivotsBox.replaceChildren(h('span', { class: 'skeleton lv-pivots-skeleton' }));
    return;
  }
  pivotsBox.removeAttribute('aria-busy');
  if (data === 'error') {
    pivotKey = 'error';
    pivotsBox.replaceChildren(h('p', { class: 'empty-state' }, t('levels.error')));
    return;
  }
  const periods = ['daily', 'weekly'].filter((p) => data.pivots?.[p]);
  if (!periods.length) {
    pivotKey = 'empty';
    pivotsBox.replaceChildren(h('p', { class: 'empty-state' }, t('levels.pivots_empty')));
    return;
  }
  // Rebuild only when the price moves to another pivot band (not on every tick).
  const brackets = periods.map((p) => bracket(data.pivots[p]));
  const key = `${data.timeframe}|${brackets.join('|')}|${document.documentElement.lang}`;
  if (key === pivotKey) return;
  pivotKey = key;
  const table = h(
    'table',
    { class: 'table lv-pivots' },
    h('caption', { class: 'visually-hidden' }, t('levels.pivots_title')),
    h(
      'thead',
      {},
      h(
        'tr',
        {},
        h('th', { scope: 'col' }, t('levels.pivot_level')),
        periods.map((p) =>
          h('th', { scope: 'col', dataset: { align: 'end' } }, t(`levels.period_${p}`)),
        ),
      ),
    ),
    h(
      'tbody',
      {},
      PIVOT_ROWS.map((k) =>
        h(
          'tr',
          { dataset: { pivot: k[0] } },
          h(
            'th',
            { scope: 'row' },
            h('span', { class: 'lv-pivot-name' }, k),
            ' ',
            h('span', { class: 'muted text-xs' }, t(`levels.pivot_${k[0]}`)),
          ),
          periods.map((p) =>
            h('td', { dataset: { align: 'end' }, class: 'num' }, formatPrice(data.pivots[p][k])),
          ),
        ),
      ),
    ),
  );
  const notes = periods
    .map((p, i) =>
      brackets[i] ? h('li', {}, h('strong', {}, t(`levels.period_${p}`)), ': ', brackets[i]) : null,
    )
    .filter(Boolean);
  pivotsBox.replaceChildren(
    h(
      'div',
      {
        class: 'table-scroll',
        tabindex: '0',
        role: 'region',
        'aria-label': t('levels.pivots_title'),
      },
      table,
    ),
    ...(notes.length ? [h('ul', { class: 'lv-pivot-notes text-sm' }, notes)] : []),
  );
}

// --- Indicators ------------------------------------------------------------------------------

function selectIndTab(tf, focus = false) {
  state.indTf = tf;
  save('levels_ind_tf', tf);
  for (const tab of indTabs) {
    const selected = tab.dataset.tf === tf;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    if (selected) indPanel.setAttribute('aria-labelledby', tab.id);
    if (selected && focus) tab.focus();
  }
  const cached = state.ind.get(tf);
  if (!cached || Date.now() - cached.at > IND_TTL_MS) loadIndicators(tf);
  else renderIndicators();
}

for (const tab of indTabs) {
  tab.addEventListener('click', () => selectIndTab(tab.dataset.tf));
  tab.addEventListener('keydown', (e) => {
    const rtl = document.documentElement.dir === 'rtl';
    const step = { ArrowRight: rtl ? -1 : 1, ArrowLeft: rtl ? 1 : -1 }[e.key];
    const i = indTabs.indexOf(tab);
    let next = null;
    if (step) next = (i + step + indTabs.length) % indTabs.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = indTabs.length - 1;
    if (next === null) return;
    e.preventDefault();
    selectIndTab(indTabs[next].dataset.tf, true);
  });
}

async function loadIndicators(tf) {
  state.ind.delete(tf);
  renderIndicators();
  try {
    const data = await api.get('/indicators', { query: { tf, limit: 1 } });
    state.ind.set(tf, { at: Date.now(), data });
  } catch {
    state.ind.set(tf, { at: Date.now(), error: true });
  }
  if (tf === state.indTf) renderIndicators();
}

/** The latest row as { column: value }. */
function latestRow(data) {
  const row = data?.rows?.at(-1);
  if (!row) return null;
  return Object.fromEntries(data.columns.map((c, i) => [c, row[i]]));
}

const isNum = (v) => typeof v === 'number' && Number.isFinite(v);

function reading(text, tone = 'neutral') {
  return h('span', { class: 'ind-reading', dataset: { tone } }, bidiText(text));
}

/** One label/value row; `below` (a gauge) sits under the value, inside the same <dd>. */
function figure(label, value, extra, below) {
  return h(
    'div',
    { class: 'ind-fig' },
    h('dt', {}, label),
    h('dd', {}, h('span', { class: 'num' }, value), extra ? [' ', extra] : null, below ?? null),
  );
}

function emaBlock(r) {
  const price = state.price;
  const rows = [20, 50, 200].map((p) => {
    const v = r[`ema${p}`];
    let read = null;
    if (isNum(v) && price !== null) {
      const above = price >= v;
      read = reading(
        t(above ? 'levels.price_above_ema' : 'levels.price_below_ema', {
          dist: formatMoney(price - v, { sign: true }),
        }),
        above ? 'up' : 'down',
      );
    }
    return figure(`EMA ${p}`, formatPrice(v), read);
  });
  let order = null;
  if ([r.ema20, r.ema50, r.ema200].every(isNum)) {
    if (r.ema20 > r.ema50 && r.ema50 > r.ema200) order = reading(t('levels.ema_order_up'), 'up');
    else if (r.ema20 < r.ema50 && r.ema50 < r.ema200)
      order = reading(t('levels.ema_order_down'), 'down');
    else order = reading(t('levels.ema_order_mixed'));
  }
  return group('levels.g_trend', rows, order);
}

function gauge(value, low, high, label) {
  const g = h(
    'div',
    { class: 'ind-gauge', role: 'img', 'aria-label': label },
    h('span', { class: 'ind-gauge-zone ind-gauge-low' }),
    h('span', { class: 'ind-gauge-zone ind-gauge-high' }),
    h('span', { class: 'ind-gauge-mark' }),
  );
  g.style.setProperty('--low', String(low / 100));
  g.style.setProperty('--high', String(high / 100));
  g.style.setProperty('--value', String(Math.min(Math.max(value, 0), 100) / 100));
  return g;
}

function zone(value, low, high) {
  if (value >= high) return ['levels.zone_overbought', 'warn'];
  if (value <= low) return ['levels.zone_oversold', 'warn'];
  return ['levels.zone_neutral', 'neutral'];
}

function momentumBlock(r) {
  const parts = [];
  if (isNum(r.rsi14)) {
    const [key, tone] = zone(r.rsi14, 30, 70);
    parts.push(
      figure(
        'RSI 14',
        formatNumber(r.rsi14, { digits: 1 }),
        reading(t(key), tone),
        gauge(
          r.rsi14,
          30,
          70,
          t('levels.rsi_gauge', { value: formatNumber(r.rsi14, { digits: 1 }) }),
        ),
      ),
    );
  } else parts.push(figure('RSI 14', '—'));
  if (isNum(r.stoch_k)) {
    const [key, tone] = zone(r.stoch_k, 20, 80);
    const cross = isNum(r.stoch_d)
      ? t(r.stoch_k >= r.stoch_d ? 'levels.k_above_d' : 'levels.k_below_d')
      : '';
    parts.push(
      figure(
        t('levels.stoch'),
        `${formatNumber(r.stoch_k, { digits: 1 })} / ${formatNumber(r.stoch_d, { digits: 1 })}`,
        reading([t(key), cross].filter(Boolean).join(' · '), tone),
        gauge(
          r.stoch_k,
          20,
          80,
          t('levels.stoch_gauge', { value: formatNumber(r.stoch_k, { digits: 1 }) }),
        ),
      ),
    );
  }
  if (isNum(r.macd) && isNum(r.macd_signal)) {
    const above = r.macd >= r.macd_signal;
    parts.push(
      figure(
        'MACD',
        `${formatNumber(r.macd, { digits: 2, sign: true })} / ${formatNumber(r.macd_signal, { digits: 2, sign: true })}`,
        reading(
          [
            t(above ? 'levels.macd_above' : 'levels.macd_below'),
            t(r.macd >= 0 ? 'levels.macd_pos' : 'levels.macd_neg'),
          ].join(' · '),
          above ? 'up' : 'down',
        ),
      ),
    );
  }
  return group('levels.g_momentum', parts);
}

function volatilityBlock(r) {
  const parts = [];
  const price = state.price;
  if (isNum(r.atr14)) {
    const pct = price ? formatPercent(r.atr14 / price, { digits: 2 }) : null;
    parts.push(
      figure(
        'ATR 14',
        formatMoney(r.atr14),
        reading(pct ? t('levels.atr_read', { pct }) : t('levels.atr_hint')),
      ),
    );
  }
  if ([r.bb_upper, r.bb_mid, r.bb_lower].every(isNum)) {
    let read = null;
    if (price !== null) {
      if (price > r.bb_upper) read = reading(t('levels.bb_above'), 'warn');
      else if (price < r.bb_lower) read = reading(t('levels.bb_below'), 'warn');
      else read = reading(t(price >= r.bb_mid ? 'levels.bb_upper_half' : 'levels.bb_lower_half'));
    }
    parts.push(
      figure(
        t('levels.bollinger'),
        `${formatPrice(r.bb_upper)} / ${formatPrice(r.bb_mid)} / ${formatPrice(r.bb_lower)}`,
        read,
      ),
    );
  }
  return group('levels.g_volatility', parts);
}

function group(titleKey, figures, footer) {
  return h(
    'section',
    { class: 'ind-group' },
    h('h3', { class: 'ind-group-title' }, t(titleKey)),
    h('dl', { class: 'ind-figs' }, figures),
    footer ? h('p', { class: 'ind-foot' }, footer) : null,
  );
}

let indKey = '';

function renderIndicators() {
  const entry = state.ind.get(state.indTf);
  if (!entry) {
    indKey = '';
    indPanel.setAttribute('aria-busy', 'true');
    indAsOf.textContent = '';
    indPanel.replaceChildren(
      ...Array.from({ length: 3 }, () => h('span', { class: 'skeleton ind-skeleton' })),
    );
    return;
  }
  indPanel.removeAttribute('aria-busy');
  if (entry.error) {
    indKey = '';
    indAsOf.textContent = '';
    indPanel.replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        t('levels.ind_error'),
        h(
          'button',
          {
            type: 'button',
            class: 'btn btn-secondary btn-sm',
            onClick: () => loadIndicators(state.indTf),
          },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  const r = latestRow(entry.data);
  if (!r) {
    indKey = '';
    indAsOf.textContent = '';
    indPanel.replaceChildren(h('p', { class: 'empty-state' }, t('levels.ind_empty')));
    return;
  }
  // Re-render on a tick only when a price-based reading could change (rounded to the cent).
  const key = `${state.indTf}|${r.time}|${state.price === null ? '' : state.price.toFixed(2)}|${document.documentElement.lang}`;
  if (key === indKey) return;
  indKey = key;
  indAsOf.replaceChildren(
    t('levels.ind_asof', { tf: state.indTf }),
    ' ',
    h('bdi', {}, formatDateTime(r.time * 1000)),
  );
  indPanel.replaceChildren(
    emaBlock(r),
    momentumBlock(r),
    volatilityBlock(r),
    h('p', { class: 'muted text-xs ind-note' }, t('levels.ind_note')),
  );
}

// --- Start -----------------------------------------------------------------------------------

async function loadAll() {
  state.ind.clear();
  const levels = loadLevels();
  selectIndTab(state.indTf);
  await levels;
}

$('[data-refresh]').addEventListener('click', loadAll);

onLanguageChange(() => {
  pivotKey = '';
  indKey = '';
  renderLadder();
  renderQuote();
  renderPivots();
  renderIndicators();
  renderStale();
});

// Restore the saved choices, then load. Until the first tick arrives, the last M1 close stands in.
if (!['H1', 'H4', 'D1'].includes(state.levelTf)) state.levelTf = 'H4';
if (!indTabs.some((tab) => tab.dataset.tf === state.indTf)) state.indTf = 'H1';
for (const b of tfGroup.querySelectorAll('button'))
  b.setAttribute('aria-pressed', String(b.dataset.tf === state.levelTf));
const tick = store.get('tick');
if (tick) setPrice(tick.price, tick.time * 1000);
else {
  api
    .get('/candles', { query: { tf: 'M1', limit: 1 } })
    .then((res) => {
      const c = res.candles?.at(-1);
      if (c && state.price === null) setPrice(c.close, c.time * 1000);
    })
    .catch(() => {});
}
loadAll();
