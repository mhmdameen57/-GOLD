import assert from 'node:assert/strict';
import { test } from 'node:test';

import { generateCandles, priceAt, resolveRelative } from '../../assets/js/core/mock.js';

test('price model is deterministic and stays in a realistic gold range', () => {
  const t = 1_790_000_000;
  assert.equal(priceAt(t), priceAt(t));
  for (let i = 0; i < 2000; i++) {
    const p = priceAt(t + i * 3571);
    assert.ok(p > 2500 && p < 2800, `price ${p} out of range`);
  }
});

test('candles are valid OHLC, ordered, weekend-free, and window-independent', () => {
  const to = Date.UTC(2026, 8, 23, 12) / 1000; // a Wednesday
  const a = generateCandles('H1', { to, limit: 300 });
  assert.equal(a.length, 300);
  for (let i = 0; i < a.length; i++) {
    const c = a[i];
    assert.ok(c.high >= Math.max(c.open, c.close) && c.low <= Math.min(c.open, c.close));
    if (i) assert.ok(c.time > a[i - 1].time);
    const d = new Date(c.time * 1000);
    assert.notEqual(d.getUTCDay(), 6, 'no Saturday candles');
  }
  // Paging back from the first candle returns exactly the preceding bars.
  const older = generateCandles('H1', { to: a[100].time - 1, limit: 100 });
  assert.deepEqual(older, a.slice(0, 100));
});

test('relative fixture values resolve to times and prices', () => {
  const now = Date.UTC(2026, 8, 24, 12);
  const out = resolveRelative(
    { at: '-35m', until: '+2h', entry: '@-2.5', list: ['@+10'], keep: 'H1' },
    now,
    2650,
  );
  assert.equal(out.at, new Date(now - 35 * 60_000).toISOString());
  assert.equal(out.until, new Date(now + 2 * 3600_000).toISOString());
  assert.equal(out.entry, 2647.5);
  assert.deepEqual(out.list, [2660]);
  assert.equal(out.keep, 'H1');
});
