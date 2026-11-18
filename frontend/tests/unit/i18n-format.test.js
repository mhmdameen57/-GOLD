import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import {
  formatMoney,
  formatNumber,
  formatPercent,
  formatPrice,
  formatR,
  formatRelative,
  formatUtcHour,
  setFormatLanguage,
  setFormatTimeZone,
  zonedDayStart,
} from '../../assets/js/core/format.js';
import { _setDictionary, getDirection, interpolate, lookup, t } from '../../assets/js/core/i18n.js';

const ar = JSON.parse(readFileSync(new URL('../../assets/i18n/ar.json', import.meta.url), 'utf8'));

test('lookup resolves dotted keys and rejects non-strings', () => {
  assert.equal(lookup({ a: { b: 'x' } }, 'a.b'), 'x');
  assert.equal(lookup({ a: { b: 'x' } }, 'a'), undefined);
  assert.equal(lookup({}, 'missing.key'), undefined);
});

test('interpolate replaces known placeholders and keeps unknown ones', () => {
  assert.equal(interpolate('Page {page} of {pages}', { page: 2, pages: 5 }), 'Page 2 of 5');
  assert.equal(interpolate('Hi {name}', {}), 'Hi {name}');
});

test('t falls back to the key when missing', () => {
  _setDictionary('ar', ar);
  assert.equal(t('nav.signals'), 'الإشارات');
  assert.equal(t('signal.take_profit', { n: 2 }), 'الهدف 2');
  assert.equal(t('does.not.exist'), 'does.not.exist');
});

test('direction follows language', () => {
  assert.equal(getDirection('ar'), 'rtl');
  assert.equal(getDirection('en'), 'ltr');
});

test('prices always use Latin digits, 2 decimals and no grouping — in Arabic too', () => {
  setFormatLanguage('ar');
  assert.equal(formatPrice(2650.4), '2650.40');
  assert.equal(formatPrice(12345.678), '12345.68');
  assert.equal(formatMoney(10250), '$10,250.00'); // same in Arabic: no "US$"
  assert.equal(formatMoney(-42.1), '-$42.10');
  assert.doesNotMatch(formatMoney(10250) + formatPercent(0.5), /[٠-٩]/);
  setFormatLanguage('en');
  assert.equal(formatMoney(10250.5), '$10,250.50');
  assert.equal(formatMoney(120.5, { sign: true }), '+$120.50');
});

test('percent, R-multiple and missing values', () => {
  setFormatLanguage('en');
  assert.equal(formatPercent(0.724), '72.4%');
  assert.equal(formatPercent(0.72, { digits: 0 }), '72%');
  assert.equal(formatR(2.3), '+2.3R');
  assert.equal(formatR(-1), '-1R');
  assert.equal(formatNumber(1.5), '1.5');
  for (const fn of [formatPrice, formatMoney, formatPercent, formatR, formatNumber]) {
    assert.equal(fn(null), '—');
    assert.equal(fn(Number.NaN), '—');
  }
});

test('relative time picks a sensible unit', () => {
  setFormatLanguage('en');
  const now = Date.UTC(2026, 8, 24, 12);
  assert.equal(formatRelative(now + 5 * 60_000, now), 'in 5 minutes');
  assert.equal(formatRelative(now - 3 * 3600_000, now), '3 hours ago');
  assert.equal(formatRelative('not a date', now), '—');
});

test('date filters cover whole days in the display zone, DST included', () => {
  setFormatTimeZone('Asia/Damascus'); // UTC+3 all year
  assert.equal(zonedDayStart('2026-10-05'), '2026-10-04T21:00:00.000Z');
  assert.equal(zonedDayStart('2026-10-05', { nextDay: true }), '2026-10-05T21:00:00.000Z');
  assert.equal(formatUtcHour(21), '00:00');
  setFormatTimeZone('America/New_York');
  assert.equal(zonedDayStart('2026-11-01'), '2026-11-01T04:00:00.000Z'); // still summer time
  assert.equal(zonedDayStart('2026-03-08'), '2026-03-08T05:00:00.000Z'); // still winter time
  assert.equal(zonedDayStart('not-a-date'), undefined);
  setFormatTimeZone(undefined);
});
