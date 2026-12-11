// Economic calendar (GET /events): the next high-impact release counting down, then a day-grouped
// agenda with impact/country filters. Times are in the user's display zone.
import { api } from '../core/api.js';
import { boot } from '../core/boot.js';
import { h, icon, onLanguageChange } from '../core/dom.js';
import { formatDateTime, formatTime, getFormatTimeZone, zonedDayStart } from '../core/format.js';
import { getLanguage, t } from '../core/i18n.js';
import { load, save } from '../core/storage.js';

await boot();

const $ = (sel) => document.querySelector(sel);
const agenda = $('[data-agenda]');
const countEl = $('[data-count]');
const chipsBox = $('[data-impact-chips]');
const countrySelect = $('[data-country]');
const hidePastBox = $('[data-hide-past]');
const rangeGroup = $('[data-range]');
const nextCard = $('[data-next]');
const nextBody = $('[data-next-body]');
const newsBanner = $('[data-news-filter]');

const IMPACTS = ['high', 'medium', 'low', 'holiday'];
const IMPACT_TONE = { high: 'danger', medium: 'warning', low: 'neutral', holiday: 'info' };
const RANGES = ['today', 'week', 'next'];

const state = {
  range: RANGES.includes(load('calendar_range')) ? load('calendar_range') : 'week',
  impacts: new Set(load('calendar_impacts') ?? IMPACTS),
  country: '',
  hidePast: load('calendar_hide_past') === true,
  events: null, // [] | 'error' | null while loading
  next: undefined, // event | null (none ahead) | 'error' | undefined while loading
  newsMinutes: null,
};

// --- Days in the display zone ----------------------------------------------------------------

const zone = () => getFormatTimeZone();
const ymdOf = (date) =>
  new Intl.DateTimeFormat('en-CA', {
    timeZone: zone(),
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(date);
function addDays(ymd, n) {
  const [y, m, d] = ymd.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10);
}
const weekday = (ymd) => new Date(`${ymd}T12:00:00Z`).getUTCDay(); // 0 = Sunday

function rangeBounds(range) {
  const today = ymdOf(new Date());
  if (range === 'today') return [today, addDays(today, 1)];
  const monday = addDays(today, -((weekday(today) + 6) % 7));
  return range === 'week'
    ? [monday, addDays(monday, 7)]
    : [addDays(monday, 7), addDays(monday, 14)];
}

function dayLabel(ymd) {
  const locale = getLanguage() === 'ar' ? 'ar-u-nu-latn' : 'en-GB';
  return new Intl.DateTimeFormat(locale, {
    weekday: 'long',
    day: 'numeric',
    month: 'long',
    timeZone: 'UTC',
  }).format(new Date(`${ymd}T12:00:00Z`));
}

// --- Values: actual against forecast ---------------------------------------------------------

const MULT = { K: 1e3, M: 1e6, B: 1e9, T: 1e12 };

/** "215K" → [215000, "K"], "0.3%" → [0.3, "%"]; null when it is not a plain number. */
function parseValue(s) {
  const m = typeof s === 'string' ? s.trim().match(/^(-?\d+(?:\.\d+)?)\s*([KMBT%]?)$/i) : null;
  if (!m) return null;
  const unit = m[2].toUpperCase();
  return [Number(m[1]) * (MULT[unit] ?? 1), unit];
}

/** 'above' | 'below' | 'inline' when both values exist and are comparable, else null. */
function compareToForecast(actual, forecast) {
  const a = parseValue(actual);
  const f = parseValue(forecast);
  if (!a || !f || a[1] !== f[1]) return null;
  if (Math.abs(a[0] - f[0]) < 1e-9) return 'inline';
  return a[0] > f[0] ? 'above' : 'below';
}

function actualCell(e) {
  if (!e.actual) return h('span', { class: 'muted' }, '—');
  const cmp = compareToForecast(e.actual, e.forecast);
  return h(
    'span',
    { class: 'cal-actual' },
    h('span', { class: 'num' }, e.actual),
    cmp
      ? h(
          'span',
          { class: 'cal-cmp', dataset: { cmp } },
          cmp === 'inline' ? null : icon(cmp === 'above' ? 'arrow-up' : 'arrow-down'),
          t(`calendar.cmp_${cmp}`),
        )
      : null,
  );
}

const value = (v) => (v ? h('span', { class: 'num' }, v) : h('span', { class: 'muted' }, '—'));

function impactBadge(impact) {
  return h(
    'status-badge',
    { tone: IMPACT_TONE[impact] ?? 'neutral' },
    t(`calendar.impact_${impact}`),
  );
}

// --- Filters ---------------------------------------------------------------------------------

function visibleEvents() {
  if (!Array.isArray(state.events)) return [];
  const now = Date.now();
  return state.events.filter(
    (e) =>
      state.impacts.has(e.impact) &&
      (!state.country || e.country === state.country) &&
      !(state.hidePast && new Date(e.time).getTime() < now),
  );
}

function renderChips() {
  const base = Array.isArray(state.events)
    ? state.events.filter((e) => !state.country || e.country === state.country)
    : [];
  chipsBox.replaceChildren(
    ...IMPACTS.map((impact) =>
      h(
        'button',
        {
          type: 'button',
          class: 'chip',
          'aria-pressed': String(state.impacts.has(impact)),
          dataset: { impact },
          onClick: () => {
            if (state.impacts.has(impact)) state.impacts.delete(impact);
            else state.impacts.add(impact);
            save('calendar_impacts', [...state.impacts]);
            renderChips();
            renderAgenda();
          },
        },
        h('span', { class: 'cal-chip-dot', dataset: { impact }, 'aria-hidden': 'true' }),
        t(`calendar.impact_${impact}`),
        h(
          'span',
          { class: 'num cal-chip-count' },
          String(base.filter((e) => e.impact === impact).length),
        ),
      ),
    ),
  );
}

function renderCountries() {
  const countries = [
    ...new Set((Array.isArray(state.events) ? state.events : []).map((e) => e.country)),
  ].sort();
  if (state.country && !countries.includes(state.country)) countries.unshift(state.country);
  countrySelect.replaceChildren(
    h('option', { value: '' }, t('calendar.all_countries')),
    ...countries.map((c) => h('option', { value: c }, c)),
  );
  countrySelect.value = state.country;
}

countrySelect.addEventListener('change', () => {
  state.country = countrySelect.value;
  renderChips();
  renderAgenda();
});

hidePastBox.checked = state.hidePast;
hidePastBox.addEventListener('change', () => {
  state.hidePast = hidePastBox.checked;
  save('calendar_hide_past', state.hidePast);
  renderAgenda();
});

function resetFilters() {
  state.impacts = new Set(IMPACTS);
  state.country = '';
  state.hidePast = false;
  hidePastBox.checked = false;
  save('calendar_impacts', IMPACTS);
  save('calendar_hide_past', false);
  renderCountries();
  renderChips();
  renderAgenda();
}

// --- Agenda ----------------------------------------------------------------------------------

const COLS = ['time', 'impact', 'country', 'event', 'actual', 'forecast', 'previous'];

function eventRow(e, now) {
  const at = new Date(e.time).getTime();
  const past = at < now;
  const label = (k) => t(`calendar.col_${k}`);
  return h(
    'tr',
    { class: 'cal-ev', dataset: { impact: e.impact, past: past ? 'true' : 'false' } },
    h(
      'td',
      { class: 'cal-time', 'data-label': label('time') },
      h(
        'time',
        { class: 'num', datetime: e.time, title: formatDateTime(e.time) },
        formatTime(e.time),
      ),
      past ? h('span', { class: 'visually-hidden' }, ` (${t('calendar.past')})`) : null,
    ),
    h('td', { class: 'cal-impact', 'data-label': label('impact') }, impactBadge(e.impact)),
    h(
      'td',
      { class: 'cal-country', 'data-label': label('country') },
      h('span', { class: 'cal-ccy' }, e.country),
    ),
    h(
      'td',
      { class: 'cal-title', 'data-label': label('event') },
      h('span', { class: 'cal-en', lang: 'en' }, e.title),
    ),
    h(
      'td',
      { class: 'cal-fig', 'data-label': label('actual'), dataset: { align: 'end' } },
      actualCell(e),
    ),
    h(
      'td',
      { class: 'cal-fig', 'data-label': label('forecast'), dataset: { align: 'end' } },
      value(e.forecast),
    ),
    h(
      'td',
      { class: 'cal-fig', 'data-label': label('previous'), dataset: { align: 'end' } },
      value(e.previous),
    ),
  );
}

function renderAgenda() {
  if (state.events === null) {
    agenda.setAttribute('aria-busy', 'true');
    countEl.textContent = '';
    agenda.replaceChildren(
      ...Array.from({ length: 5 }, () => h('span', { class: 'skeleton cal-skeleton' })),
    );
    return;
  }
  agenda.removeAttribute('aria-busy');
  if (state.events === 'error') {
    countEl.textContent = '';
    agenda.replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        t('calendar.error'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: () => loadEvents() },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  const events = visibleEvents();
  countEl.textContent = t('calendar.count', { count: events.length, total: state.events.length });
  if (!state.events.length) {
    agenda.replaceChildren(h('p', { class: 'empty-state' }, t('calendar.empty_range')));
    return;
  }
  if (!events.length) {
    agenda.replaceChildren(
      h(
        'div',
        { class: 'empty-state' },
        t('calendar.empty_filtered'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: resetFilters },
          t('calendar.reset'),
        ),
      ),
    );
    return;
  }

  const now = Date.now();
  const today = ymdOf(new Date(now));
  const days = new Map();
  for (const e of events) {
    const ymd = ymdOf(new Date(e.time));
    if (!days.has(ymd)) days.set(ymd, []);
    days.get(ymd).push(e);
  }
  const bodies = [...days].map(([ymd, list]) => {
    const highs = list.filter((e) => e.impact === 'high').length;
    const rows = [];
    let marked = ymd !== today;
    for (const e of list) {
      if (!marked && new Date(e.time).getTime() >= now) {
        rows.push(
          h(
            'tr',
            { class: 'cal-now', 'aria-hidden': 'true' },
            h(
              'td',
              { colspan: COLS.length },
              h('span', { class: 'cal-now-label' }, t('calendar.now', { time: formatTime(now) })),
            ),
          ),
        );
        marked = true;
      }
      rows.push(eventRow(e, now));
    }
    return h(
      'tbody',
      {
        dataset: {
          day: ymd,
          today: ymd === today ? 'true' : 'false',
          past: ymd < today ? 'true' : 'false',
        },
      },
      h(
        'tr',
        { class: 'cal-day' },
        h(
          'th',
          { colspan: COLS.length, scope: 'colgroup' },
          h('span', { class: 'cal-day-name' }, dayLabel(ymd)),
          ymd === today ? h('status-badge', { tone: 'info' }, t('calendar.today')) : null,
          h(
            'span',
            { class: 'cal-day-meta' },
            t('calendar.day_count', { count: list.length }),
            highs ? ` · ${t('calendar.day_high', { count: highs })}` : '',
          ),
        ),
      ),
      rows,
    );
  });
  agenda.replaceChildren(
    h(
      'div',
      { class: 'cal-scroll' },
      h(
        'table',
        { class: 'table cal-table' },
        h('caption', { class: 'visually-hidden' }, t('calendar.agenda_title')),
        h(
          'thead',
          {},
          h(
            'tr',
            {},
            COLS.map((k) =>
              h(
                'th',
                {
                  scope: 'col',
                  dataset: { align: ['actual', 'forecast', 'previous'].includes(k) ? 'end' : '' },
                },
                t(`calendar.col_${k}`),
              ),
            ),
          ),
        ),
        bodies,
      ),
    ),
  );
}

/** `silent`: a background refresh keeps the current list on screen (and on failure). */
async function loadEvents({ silent = false } = {}) {
  if (!silent) {
    state.events = null;
    renderAgenda();
  }
  const [from, to] = rangeBounds(state.range);
  try {
    const res = await api.get('/events', {
      query: {
        from: zonedDayStart(from),
        to: new Date(new Date(zonedDayStart(to)).getTime() - 1000).toISOString(),
      },
    });
    state.events = res.items;
  } catch {
    if (!silent || !Array.isArray(state.events)) state.events = 'error';
  }
  renderCountries();
  renderChips();
  renderAgenda();
}

function selectRange(range) {
  state.range = range;
  save('calendar_range', range);
  for (const b of rangeGroup.querySelectorAll('button'))
    b.setAttribute('aria-pressed', String(b.dataset.rangeValue === range));
  loadEvents();
}

rangeGroup.addEventListener('click', (e) => {
  const b = e.target.closest('button[data-range-value]');
  if (b && b.dataset.rangeValue !== state.range) selectRange(b.dataset.rangeValue);
});

// --- Next high-impact event ------------------------------------------------------------------

const pad = (n) => String(n).padStart(2, '0');

function countdownText(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  const d = Math.floor(s / 86400);
  const hms = `${pad(Math.floor((s % 86400) / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
  return d ? t('calendar.countdown_days', { days: d, time: hms }) : hms;
}

let countdownEl = null;
let reloadingNext = false;

function renderNext() {
  countdownEl = null;
  const e = state.next;
  if (e === undefined) {
    nextCard.setAttribute('aria-busy', 'true');
    nextBody.replaceChildren(h('span', { class: 'skeleton cal-next-skeleton' }));
    return;
  }
  nextCard.removeAttribute('aria-busy');
  if (e === 'error') {
    nextBody.replaceChildren(
      h(
        'div',
        { class: 'cal-next-state' },
        t('calendar.next_error'),
        h(
          'button',
          { type: 'button', class: 'btn btn-secondary btn-sm', onClick: loadNext },
          t('common.retry'),
        ),
      ),
    );
    return;
  }
  if (e === null) {
    nextBody.replaceChildren(h('p', { class: 'cal-next-state' }, t('calendar.next_none')));
    return;
  }
  countdownEl = h('span', {
    class: 'cal-countdown num',
    role: 'timer',
    'aria-label': t('calendar.countdown_label'),
  });
  const at = new Date(e.time).getTime();
  const pause =
    state.newsMinutes > 0
      ? h(
          'p',
          { class: 'cal-pause text-sm' },
          icon('shield'),
          t('calendar.pause_window', {
            from: formatTime(at - state.newsMinutes * 60000),
            to: formatTime(at + state.newsMinutes * 60000),
          }),
        )
      : null;
  nextBody.replaceChildren(
    h(
      'div',
      { class: 'cal-next-main' },
      h(
        'div',
        { class: 'cal-next-what' },
        h(
          'div',
          { class: 'cal-next-tags' },
          impactBadge(e.impact),
          h('span', { class: 'cal-ccy' }, e.country),
        ),
        h('p', { class: 'cal-next-title' }, h('span', { class: 'cal-en', lang: 'en' }, e.title)),
        h('p', { class: 'muted text-sm' }, h('time', { datetime: e.time }, formatDateTime(e.time))),
      ),
      h(
        'div',
        { class: 'cal-next-clock' },
        h('span', { class: 'cal-next-in' }, t('calendar.starts_in')),
        countdownEl,
      ),
    ),
    h(
      'dl',
      { class: 'figures cal-next-figs' },
      h('div', {}, h('dt', {}, t('calendar.col_forecast')), h('dd', {}, value(e.forecast))),
      h('div', {}, h('dt', {}, t('calendar.col_previous')), h('dd', {}, value(e.previous))),
    ),
    ...(pause ? [pause] : []),
  );
  tickCountdown();
}

function tickCountdown() {
  if (!countdownEl || !state.next || typeof state.next !== 'object') return;
  const left = new Date(state.next.time).getTime() - Date.now();
  countdownEl.textContent = left > 0 ? countdownText(left) : t('calendar.released_now');
  // A minute after the release, move on to the next one.
  if (left < -60_000 && !reloadingNext) {
    reloadingNext = true;
    loadNext().finally(() => {
      reloadingNext = false;
    });
  }
}
setInterval(tickCountdown, 1000);

async function loadNext() {
  state.next = undefined;
  renderNext();
  const now = Date.now();
  try {
    const res = await api.get('/events', {
      query: {
        impact: 'high',
        from: new Date(now - 60_000).toISOString(),
        to: new Date(now + 14 * 86400000).toISOString(),
      },
    });
    state.next = res.items.find((e) => new Date(e.time).getTime() > now - 60_000) ?? null;
  } catch {
    state.next = 'error';
  }
  renderNext();
}

// --- News filter line ------------------------------------------------------------------------

function renderNewsBanner() {
  const m = state.newsMinutes;
  newsBanner.textContent =
    m === null
      ? t('calendar.news_filter_generic')
      : m > 0
        ? t('calendar.news_filter', { minutes: m })
        : t('calendar.news_filter_off');
}

async function loadSettings() {
  try {
    const s = await api.get('/settings');
    state.newsMinutes = Number.isFinite(s.news_filter_minutes) ? s.news_filter_minutes : null;
  } catch {
    state.newsMinutes = null;
  }
  renderNewsBanner();
  renderNext();
}

// --- Start -----------------------------------------------------------------------------------

onLanguageChange(() => {
  renderNewsBanner();
  renderChips();
  renderCountries();
  renderAgenda();
  renderNext();
});

// Past/future and the "now" line move with the clock; new actual values arrive every few minutes.
setInterval(renderAgenda, 60_000);
setInterval(() => loadEvents({ silent: true }), 5 * 60_000);

renderNewsBanner();
for (const b of rangeGroup.querySelectorAll('button'))
  b.setAttribute('aria-pressed', String(b.dataset.rangeValue === state.range));
loadSettings();
loadNext();
loadEvents();
