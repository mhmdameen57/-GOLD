// Number/date formatting. Digits are always Latin (0-9) — also in Arabic — so prices read the
// same everywhere and match the broker platform (BUILD_PLAN §1.2).

let currentLang = 'ar';
let currentTimeZone; // the user's display zone (Settings → time zone); undefined = the browser's
const cache = new Map();

export function setFormatLanguage(lang) {
  currentLang = lang;
}

/** Every date and time on the pages is shown in this IANA zone (e.g. "Asia/Damascus"). */
export function setFormatTimeZone(zone) {
  try {
    new Intl.DateTimeFormat('en', { timeZone: zone });
    currentTimeZone = zone || undefined;
  } catch {
    currentTimeZone = undefined; // unknown zone: keep the browser's
  }
}

export function getFormatTimeZone() {
  return currentTimeZone ?? Intl.DateTimeFormat().resolvedOptions().timeZone;
}

function locale() {
  return currentLang === 'ar' ? 'ar-u-nu-latn' : 'en-US';
}

function numberFormat(options) {
  const key = `n|${locale()}|${JSON.stringify(options)}`;
  if (!cache.has(key)) cache.set(key, new Intl.NumberFormat(locale(), options));
  return cache.get(key);
}

function dateFormat(options) {
  const key = `d|${locale()}|${JSON.stringify(options)}`;
  if (!cache.has(key)) cache.set(key, new Intl.DateTimeFormat(locale(), options));
  return cache.get(key);
}

const DASH = '—';
const isNum = (v) => typeof v === 'number' && Number.isFinite(v);

/** Gold price: fixed 2 decimals, no grouping (2650.40). */
export function formatPrice(value, digits = 2) {
  if (!isNum(value)) return DASH;
  return numberFormat({
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    useGrouping: false,
  }).format(value);
}

export function formatNumber(value, { digits = 2, sign = false } = {}) {
  if (!isNum(value)) return DASH;
  return numberFormat({
    minimumFractionDigits: 0,
    maximumFractionDigits: digits,
    signDisplay: sign ? 'exceptZero' : 'auto',
  }).format(value);
}

/** Money in USD with grouping: $10,250.00 / +$120.50 when `sign`. */
/**
 * Money: "$10,250.00", "-$42.10", "+$120.50" (with `sign`) — the same in every language.
 * Built by hand because Arabic locale data renders USD as "US$" even with narrowSymbol.
 */
export function formatMoney(value, { sign = false } = {}) {
  if (!isNum(value)) return DASH;
  const amount = numberFormat({ minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(
    Math.abs(value),
  );
  const prefix = value < 0 ? '-' : sign && value > 0 ? '+' : '';
  return `${prefix}$${amount}`;
}

/** `ratio` is a fraction: 0.724 → 72.4%. */
export function formatPercent(ratio, { digits = 1, sign = false } = {}) {
  if (!isNum(ratio)) return DASH;
  return numberFormat({
    style: 'percent',
    minimumFractionDigits: 0,
    maximumFractionDigits: digits,
    signDisplay: sign ? 'exceptZero' : 'auto',
  }).format(ratio);
}

/** Risk multiple: 2.3R / -1R. */
export function formatR(value) {
  if (!isNum(value)) return DASH;
  return `${formatNumber(value, { digits: 2, sign: true })}R`;
}

function toDate(value) {
  const d = value instanceof Date ? value : new Date(value);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function formatDateTime(value, { timeZone = currentTimeZone } = {}) {
  const d = toDate(value);
  if (!d) return DASH;
  return dateFormat({ dateStyle: 'medium', timeStyle: 'short', timeZone }).format(d);
}

export function formatTime(value, { timeZone = currentTimeZone, seconds = false } = {}) {
  const d = toDate(value);
  if (!d) return DASH;
  return dateFormat({ timeStyle: seconds ? 'medium' : 'short', timeZone }).format(d);
}

/** Short date ("5 Oct"), in the display zone — chart axis labels. */
export function formatDay(value, { timeZone = currentTimeZone } = {}) {
  const d = toDate(value);
  if (!d) return DASH;
  return dateFormat({ day: 'numeric', month: 'short', timeZone }).format(d);
}

/** Month name ("Oct" / "أكتوبر"), in the display zone — equity chart axis labels. */
export function formatMonth(value, { timeZone = currentTimeZone } = {}) {
  const d = toDate(value);
  if (!d) return DASH;
  return dateFormat({ month: 'short', timeZone }).format(d);
}

/**
 * ISO UTC instant of 00:00 on `ymd` ("2026-10-05", a date input's value) in the display zone,
 * or of the next day's 00:00 with `nextDay` — date filters follow the user's day, not UTC's.
 */
export function zonedDayStart(ymd, { nextDay = false, timeZone = getFormatTimeZone() } = {}) {
  const [y, m, d] = ymd.split('-').map(Number);
  if (!y || !m || !d) return undefined;
  const wall = Date.UTC(y, m - 1, d + (nextDay ? 1 : 0));
  // The zone's offset at that moment, read back from its wall clock (twice: DST edges).
  const offsetAt = (instant) => {
    const p = Object.fromEntries(
      new Intl.DateTimeFormat('en-US', {
        timeZone,
        hourCycle: 'h23',
        year: 'numeric',
        month: 'numeric',
        day: 'numeric',
        hour: 'numeric',
        minute: 'numeric',
        second: 'numeric',
      })
        .formatToParts(instant)
        .map((x) => [x.type, Number(x.value)]),
    );
    return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - instant;
  };
  let instant = wall - offsetAt(wall);
  instant = wall - offsetAt(instant);
  return new Date(instant).toISOString();
}

/** "HH:MM" (24 h) of a UTC hour today in the display zone — fixed UTC session hours. */
export function formatUtcHour(hour, { timeZone = currentTimeZone } = {}) {
  const d = new Date();
  d.setUTCHours(hour, 0, 0, 0);
  return dateFormat({ hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone }).format(d);
}

/** "in 5 minutes" / "3 hours ago" relative to `now`. */
export function formatRelative(value, now = Date.now()) {
  const d = toDate(value);
  if (!d) return DASH;
  const diffSec = Math.round((d.getTime() - now) / 1000);
  const abs = Math.abs(diffSec);
  const [amount, unit] =
    abs < 60
      ? [diffSec, 'second']
      : abs < 3600
        ? [Math.round(diffSec / 60), 'minute']
        : abs < 86400
          ? [Math.round(diffSec / 3600), 'hour']
          : [Math.round(diffSec / 86400), 'day'];
  const key = `r|${locale()}`;
  if (!cache.has(key)) cache.set(key, new Intl.RelativeTimeFormat(locale(), { numeric: 'auto' }));
  return cache.get(key).format(amount, unit);
}
