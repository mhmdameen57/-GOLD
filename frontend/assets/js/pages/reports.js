// Daily reports (GET /reports/daily): the archive on one side, the selected report beside it —
// its text and the facts it was written from (`data`). Admins can build today's report now
// (POST /reports/daily); a new report arrives live over the socket (`report.daily`).
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h, icon, onLanguageChange } from '../core/dom.js';
import { formatDateTime, formatNumber, formatPrice, formatR } from '../core/format.js';
import { getLanguage, hasKey, t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { bidiText, strategyName } from '../core/ui.js';

const { socket } = await boot();

const $ = (sel) => document.querySelector(sel);
const archive = $('[data-archive]');
const countEl = $('[data-count]');
const reader = $('[data-reader]');
const readerBody = $('[data-reader-body]');
const generateBtn = $('[data-generate]');
const announce = $('[data-announce]');

const isAdmin = store.get('user')?.role === 'admin';
const state = {
  items: null, // [] | 'error' | null while loading
  day: new URLSearchParams(location.search).get('day'),
};

// --- Dates -----------------------------------------------------------------------------------

const locale = () => (getLanguage() === 'ar' ? 'ar-u-nu-latn' : 'en-GB');
const atNoon = (ymd) => new Date(`${ymd}T12:00:00Z`);
const fmt = (opts, ymd) =>
  new Intl.DateTimeFormat(locale(), { ...opts, timeZone: 'UTC' }).format(atNoon(ymd));
const dayLong = (ymd) =>
  fmt({ weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' }, ymd);
const dayShort = (ymd) => fmt({ weekday: 'short', day: 'numeric', month: 'short' }, ymd);
const monthLabel = (ymd) => fmt({ month: 'long', year: 'numeric' }, ymd);

function sourceBadge(source) {
  return h(
    'status-badge',
    {
      tone: source === 'ai' ? 'info' : 'neutral',
      title: t(source === 'ai' ? 'report.source_ai' : 'report.source_template'),
    },
    t(source === 'ai' ? 'reports.source_ai_short' : 'reports.source_template_short'),
  );
}

// --- Archive ---------------------------------------------------------------------------------

function preview(text) {
  const lines = String(text ?? '')
    .split('\n')
    .filter((l) => l.trim());
  return lines[1] ?? lines[0] ?? '';
}

function renderArchive() {
  if (state.items === null) {
    archive.setAttribute('aria-busy', 'true');
    countEl.textContent = '';
    archive.replaceChildren(
      ...Array.from({ length: 6 }, () => h('span', { class: 'skeleton rp-skeleton' })),
    );
    return;
  }
  archive.removeAttribute('aria-busy');
  if (state.items === 'error') {
    countEl.textContent = '';
    archive.replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        t('reports.error'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadReports },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  countEl.textContent = t('reports.count', { count: state.items.length });
  if (!state.items.length) {
    archive.replaceChildren(h('p', { class: 'empty-state' }, t('report.none')));
    return;
  }
  const months = new Map();
  for (const r of state.items) {
    const key = r.day.slice(0, 7);
    if (!months.has(key)) months.set(key, []);
    months.get(key).push(r);
  }
  archive.replaceChildren(
    ...[...months].map(([key, list]) =>
      h(
        'section',
        { class: 'rp-month', 'aria-labelledby': `rp-month-${key}` },
        h('h3', { class: 'rp-month-title', id: `rp-month-${key}` }, monthLabel(`${key}-01`)),
        h(
          'ul',
          { class: 'rp-list', role: 'list' },
          list.map((r) =>
            h(
              'li',
              {},
              h(
                'button',
                {
                  type: 'button',
                  class: 'rp-item',
                  'aria-current': r.day === state.day ? 'true' : null,
                  dataset: { day: r.day },
                  onClick: () => select(r.day, { reveal: true }),
                },
                h(
                  'span',
                  { class: 'rp-item-head' },
                  h('span', { class: 'rp-item-day' }, dayShort(r.day)),
                  typeof r.data?.price === 'number'
                    ? h('span', { class: 'rp-item-price num' }, formatPrice(r.data.price))
                    : null,
                  sourceBadge(r.source),
                ),
                h('span', { class: 'rp-item-preview' }, bidiText(preview(r.text))),
              ),
            ),
          ),
        ),
      ),
    ),
  );
}

// Arrow keys move through the archive (a long list is tedious with Tab alone).
archive.addEventListener('keydown', (e) => {
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key) || !e.target.matches('.rp-item'))
    return;
  const items = [...archive.querySelectorAll('.rp-item')];
  const i = items.indexOf(e.target);
  const next = { ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: items.length - 1 }[e.key];
  if (items[next]) {
    e.preventDefault();
    items[next].focus();
  }
});

// --- Reader ----------------------------------------------------------------------------------

const signed = (v, digits = 2) =>
  typeof v === 'number' ? formatNumber(v, { digits, sign: true }) : '—';
const num = (text) => h('span', { class: 'num' }, text);

function kv(rows) {
  return h(
    'dl',
    { class: 'kv' },
    rows.flatMap(([label, value]) => [h('dt', {}, label), h('dd', {}, value)]),
  );
}

function factSection(titleKey, ...content) {
  return h(
    'section',
    { class: 'rp-facts-group' },
    h('h4', { class: 'rp-facts-title' }, t(titleKey)),
    content,
  );
}

function level(v) {
  if (!v) return h('span', { class: 'muted' }, '—');
  return h(
    'span',
    {},
    num(formatPrice(v.price)),
    ' ',
    h('span', { class: 'muted text-xs' }, t('reports.touches', { count: v.touches })),
  );
}

const trendLabel = (trend) => t(`reports.trend_${trend ?? 'none'}`);

function framesBlock(frames) {
  const entries = Object.entries(frames ?? {});
  if (!entries.length) return null;
  return factSection(
    'reports.f_frames',
    h(
      'div',
      { class: 'table-scroll', tabindex: '0', role: 'region', 'aria-label': t('reports.f_frames') },
      h(
        'table',
        { class: 'table rp-frames' },
        h(
          'thead',
          {},
          h(
            'tr',
            {},
            ['tf', 'trend', 'support', 'resistance'].map((k) =>
              h('th', { scope: 'col' }, t(`reports.col_${k}`)),
            ),
          ),
        ),
        h(
          'tbody',
          {},
          entries.map(([tf, fr]) =>
            h(
              'tr',
              {},
              h('th', { scope: 'row' }, tf),
              h(
                'td',
                {},
                h(
                  'span',
                  { class: 'rp-trend', dataset: { trend: fr?.trend ?? 'none' } },
                  trendLabel(fr?.trend),
                ),
              ),
              h('td', {}, level(fr?.support)),
              h('td', {}, level(fr?.resistance)),
            ),
          ),
        ),
      ),
    ),
  );
}

function eventsBlock(events) {
  if (!Array.isArray(events)) return null;
  return factSection(
    'reports.f_events',
    events.length
      ? h(
          'ul',
          { class: 'rp-events', role: 'list' },
          events.map((e) =>
            h(
              'li',
              {},
              h('span', { class: 'num rp-ev-time' }, e.time),
              h('span', { class: 'rp-ccy' }, e.country),
              h('span', { class: 'rp-ev-title', dir: 'ltr', lang: 'en' }, e.title),
              h(
                'span',
                { class: 'muted text-xs rp-ev-figs' },
                t('reports.forecast'),
                ' ',
                num(e.forecast ?? '—'),
                ' · ',
                t('reports.previous'),
                ' ',
                num(e.previous ?? '—'),
              ),
            ),
          ),
        )
      : h('p', { class: 'muted text-sm' }, t('reports.no_events')),
  );
}

function macroBlock(m) {
  if (!m || typeof m !== 'object') return null;
  return factSection(
    'reports.f_macro',
    kv([
      [t('reports.macro_score'), num(signed(m.score))],
      [t('reports.macro_dollar'), num(signed(m.dollar))],
      [t('reports.macro_real_yield'), num(signed(m.real_yield))],
      [t('reports.macro_news'), num(signed(m.news))],
    ]),
    h('p', { class: 'muted text-xs rp-note' }, t('reports.macro_note')),
  );
}

function sentimentBlock(s, present) {
  if (!present) return null;
  return factSection(
    'reports.f_sentiment',
    s
      ? kv([
          [t('reports.sent_score'), num(signed(s.score))],
          [t('reports.sent_count'), num(String(s.count))],
          [
            t('reports.sent_label'),
            hasKey(`reports.sent_${s.label}`)
              ? t(`reports.sent_${s.label}`)
              : String(s.label ?? '—'),
          ],
        ])
      : h('p', { class: 'muted text-sm' }, t('reports.sent_none')),
  );
}

function signalsBlock(sig) {
  if (!sig || typeof sig !== 'object') return null;
  const reasons = (sig.reject_reasons ?? []).map((r) =>
    hasKey(`reject.${r}`) ? t(`reject.${r}`) : r,
  );
  return factSection(
    'reports.f_signals',
    h(
      'dl',
      { class: 'figures rp-signal-figs' },
      [
        ['reports.sig_total', sig.total],
        ['reports.sig_approved', sig.approved],
        ['reports.sig_rejected', sig.rejected],
      ].map(([k, v]) =>
        h('div', {}, h('dt', {}, t(k)), h('dd', { class: 'num' }, String(v ?? '—'))),
      ),
    ),
    reasons.length
      ? h('p', { class: 'text-sm rp-reasons' }, t('reports.sig_reasons'), ' ', reasons.join('، '))
      : null,
    sig.results_r?.length
      ? h(
          'ul',
          { class: 'rp-results', role: 'list' },
          sig.results_r.map((r) =>
            h(
              'li',
              {},
              h('span', {}, strategyName(r.strategy)),
              h('span', { class: 'muted' }, t(`direction.${r.direction}`)),
              h(
                'span',
                { class: `num ${r.result_r > 0 ? 'pnl-pos' : r.result_r < 0 ? 'pnl-neg' : ''}` },
                formatR(r.result_r),
              ),
            ),
          ),
        )
      : null,
  );
}

const KNOWN = new Set([
  'generated_at',
  'timezone',
  'price',
  'frames',
  'events',
  'sentiment',
  'macro',
  'signals',
]);

/** Any other fact, shown as-is (the report builder may add keys later). */
function otherBlock(data) {
  const rest = Object.entries(data).filter(([k]) => !KNOWN.has(k));
  if (!rest.length) return null;
  return factSection(
    'reports.f_other',
    kv(
      rest.map(([k, v]) => [
        k,
        v !== null && typeof v === 'object'
          ? h('code', { class: 'rp-json', dir: 'ltr' }, JSON.stringify(v))
          : num(String(v ?? '—')),
      ]),
    ),
  );
}

function factsBlock(data) {
  if (!data || typeof data !== 'object' || !Object.keys(data).length) {
    return h('p', { class: 'muted text-sm' }, t('reports.no_facts'));
  }
  const head = [];
  if (typeof data.price === 'number') head.push(['reports.f_price', num(formatPrice(data.price))]);
  if (data.generated_at)
    head.push(['reports.f_generated', h('span', {}, formatDateTime(data.generated_at))]);
  if (data.timezone) head.push(['reports.f_timezone', h('span', { dir: 'ltr' }, data.timezone)]);
  return h(
    'div',
    { class: 'rp-facts' },
    head.length
      ? h(
          'dl',
          { class: 'figures rp-facts-head' },
          head.map(([k, v]) => h('div', {}, h('dt', {}, t(k)), h('dd', {}, v))),
        )
      : null,
    framesBlock(data.frames),
    eventsBlock(data.events),
    macroBlock(data.macro),
    sentimentBlock(data.sentiment, 'sentiment' in data),
    signalsBlock(data.signals),
    otherBlock(data),
  );
}

function renderReader({ focus = false } = {}) {
  const items = Array.isArray(state.items) ? state.items : [];
  const i = items.findIndex((r) => r.day === state.day);
  const r = items[i];
  reader.hidden = state.items === 'error' || (Array.isArray(state.items) && !items.length);
  if (state.items === null) {
    readerBody.setAttribute('aria-busy', 'true');
    readerBody.replaceChildren(
      ...Array.from({ length: 4 }, () => h('span', { class: 'skeleton rp-skeleton-lg' })),
    );
    return;
  }
  readerBody.removeAttribute('aria-busy');
  if (!r) {
    readerBody.replaceChildren(h('p', { class: 'empty-state' }, t('reports.pick')));
    return;
  }
  const newer = items[i - 1];
  const older = items[i + 1];
  const heading = h('h3', { class: 'rp-title', tabindex: '-1' }, dayLong(r.day));
  const nav = (target, key, iconName) =>
    h(
      'button',
      {
        type: 'button',
        class: 'btn btn-ghost btn-sm',
        disabled: !target,
        onClick: () => target && select(target.day, { focus: true }),
      },
      key === 'reports.newer'
        ? [icon(iconName, { flip: true }), t(key)]
        : [t(key), icon(iconName, { flip: true })],
    );
  readerBody.replaceChildren(
    h(
      'header',
      { class: 'rp-head' },
      h(
        'div',
        {},
        heading,
        h(
          'p',
          { class: 'muted text-sm rp-meta' },
          sourceBadge(r.source),
          ' ',
          t(r.source === 'ai' ? 'report.source_ai' : 'report.source_template'),
          r.created_at
            ? [' · ', t('reports.created', { time: formatDateTime(r.created_at) })]
            : null,
        ),
      ),
      h(
        'div',
        { class: 'rp-nav' },
        nav(newer, 'reports.newer', 'chevron-start'),
        nav(older, 'reports.older', 'chevron-end'),
      ),
    ),
    h(
      'section',
      { class: 'rp-body', 'aria-labelledby': 'rp-text-title' },
      h('h4', { class: 'rp-section-title', id: 'rp-text-title' }, t('reports.text_title')),
      h(
        'div',
        { class: 'rp-text', 'data-report-text': '' },
        String(r.text ?? '')
          .split('\n')
          .filter((line) => line.trim())
          .map((line) => h('p', {}, bidiText(line))),
      ),
    ),
    h(
      'section',
      { class: 'rp-body', 'aria-labelledby': 'rp-facts-title' },
      h('h4', { class: 'rp-section-title', id: 'rp-facts-title' }, t('reports.facts_title')),
      h('p', { class: 'muted text-xs' }, t('reports.facts_hint')),
      factsBlock(r.data),
    ),
  );
  if (focus) heading.focus();
}

function select(day, { reveal = false, focus = false } = {}) {
  state.day = day;
  const url = new URL(location.href);
  url.searchParams.set('day', day);
  history.replaceState(null, '', url);
  for (const b of archive.querySelectorAll('.rp-item')) {
    if (b.dataset.day === day) b.setAttribute('aria-current', 'true');
    else b.removeAttribute('aria-current');
  }
  // Stacked layout (tablet/phone): bring the reader into view and move focus to it.
  const stacked = matchMedia('(width <= 1024px)').matches;
  renderReader({ focus: focus || (reveal && stacked) });
  if (reveal && stacked) reader.scrollIntoView({ block: 'start' });
}

// --- Data ------------------------------------------------------------------------------------

async function loadReports() {
  state.items = null;
  renderArchive();
  renderReader();
  try {
    state.items = (await api.get('/reports/daily', { query: { limit: 60 } })).items;
  } catch {
    state.items = 'error';
  }
  if (Array.isArray(state.items) && !state.items.some((r) => r.day === state.day)) {
    state.day = state.items[0]?.day ?? null;
  }
  renderArchive();
  renderReader();
}

/** A new or rebuilt report: replace the same day, or add it on top. */
function upsert(report) {
  if (!Array.isArray(state.items)) state.items = [];
  state.items = [report, ...state.items.filter((r) => r.day !== report.day)].sort((a, b) =>
    b.day.localeCompare(a.day),
  );
  renderArchive();
}

generateBtn.hidden = !isAdmin;
generateBtn.addEventListener('click', async () => {
  const label = generateBtn.querySelector('span');
  generateBtn.disabled = true;
  generateBtn.setAttribute('aria-busy', 'true');
  label.textContent = t('reports.generating');
  try {
    const report = await api.post('/reports/daily');
    upsert(report);
    select(report.day);
    announce.textContent = t('reports.generated', { day: dayLong(report.day) });
  } catch {
    const { toast } = await import('../components/app-toast.js');
    toast(t('reports.generate_failed'), { type: 'error' });
  } finally {
    generateBtn.disabled = false;
    generateBtn.removeAttribute('aria-busy');
    label.textContent = t('reports.generate');
  }
});

socket?.on('report.daily', (report) => {
  if (!report?.day) return;
  const wasEmpty = !state.day;
  upsert(report);
  if (wasEmpty || state.day === report.day) select(report.day);
  announce.textContent = t('reports.arrived', { day: dayLong(report.day) });
});

onLanguageChange(() => {
  renderArchive();
  renderReader();
});

loadReports();
