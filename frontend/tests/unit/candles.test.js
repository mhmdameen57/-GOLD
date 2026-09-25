import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  applyTick,
  bucketStart,
  candleTimeAt,
  ema,
  mergeCandles,
} from '../../assets/js/core/candles.js';

const H1 = 3600;
const T0 = Date.UTC(2026, 8, 24, 10) / 1000; // 10:00 UTC

test('bucketStart floors to the timeframe; weekly buckets start on Monday', () => {
  assert.equal(bucketStart(T0 + 1799, H1), T0);
  const thursday = Date.UTC(2026, 8, 24, 15) / 1000; // 2026-09-24 is a Thursday
  const monday = Date.UTC(2026, 8, 21) / 1000;
  assert.equal(bucketStart(thursday, 604800), monday);
  assert.equal(new Date(bucketStart(thursday, 604800) * 1000).getUTCDay(), 1);
});

test('tick inside the current candle updates high/low/close only', () => {
  const last = { time: T0, open: 10, high: 12, low: 9, close: 11 };
  const up = applyTick(last, { time: T0 + 60, price: 13 }, H1);
  assert.equal(up.isNew, false);
  assert.deepEqual(up.candle, { time: T0, open: 10, high: 13, low: 9, close: 13 });
  const down = applyTick(up.candle, { time: T0 + 120, price: 8 }, H1);
  assert.deepEqual(down.candle, { time: T0, open: 10, high: 13, low: 8, close: 8 });
});

test('tick in the next bucket opens a new candle', () => {
  const last = { time: T0, open: 10, high: 12, low: 9, close: 11 };
  const r = applyTick(last, { time: T0 + H1 + 5, price: 11.5 }, H1);
  assert.equal(r.isNew, true);
  assert.deepEqual(r.candle, { time: T0 + H1, open: 11.5, high: 11.5, low: 11.5, close: 11.5 });
});

test('buckets continue from the server-aligned last candle, not UTC midnight', () => {
  const D1 = 86400;
  const sessionOpen = Date.UTC(2024, 0, 2, 22) / 1000; // D1 opens 17:00 New York = 22:00 UTC (winter)
  const last = { time: sessionOpen, open: 1, high: 1, low: 1, close: 1 };
  const sameDay = applyTick(last, { time: sessionOpen + D1 - 60, price: 2 }, D1);
  assert.equal(sameDay.isNew, false); // 21:59 UTC next day is still the same session
  const next = applyTick(last, { time: sessionOpen + D1, price: 3 }, D1);
  assert.equal(next.isNew, true);
  assert.equal(next.candle.time, sessionOpen + D1);
  // A tick after a gap (e.g. the weekend) lands in the right bucket.
  const later = applyTick(last, { time: sessionOpen + 3 * D1 + 100, price: 4 }, D1);
  assert.equal(later.candle.time, sessionOpen + 3 * D1);
});

test('candleTimeAt snaps a time to the candle that contains it', () => {
  const candles = [{ time: 100 }, { time: 200 }, { time: 400 }];
  assert.equal(candleTimeAt(candles, 99), null);
  assert.equal(candleTimeAt(candles, 100), 100);
  assert.equal(candleTimeAt(candles, 399), 200); // gap: still the last opened candle
  assert.equal(candleTimeAt(candles, 1000), 400);
  assert.equal(candleTimeAt([], 5), null);
});

test('stale tick is ignored', () => {
  const last = { time: T0, open: 10, high: 12, low: 9, close: 11 };
  const r = applyTick(last, { time: T0 - 10, price: 100 }, H1);
  assert.equal(r.candle, last);
  assert.equal(r.isNew, false);
});

test('ema: seeded with SMA, then exponential', () => {
  const candles = [1, 2, 3, 4, 5].map((close, i) => ({ time: i, close }));
  const out = ema(candles, 3);
  assert.equal(out.length, 3);
  assert.deepEqual(out[0], { time: 2, value: 2 }); // SMA(1,2,3)
  assert.equal(out[1].value, 3); // 4*0.5 + 2*0.5
  assert.equal(out[2].value, 4); // 5*0.5 + 3*0.5
  assert.deepEqual(ema(candles, 10), []);
});

test('mergeCandles prepends older bars without duplicates', () => {
  const current = [{ time: 3 }, { time: 4 }];
  const older = [{ time: 1 }, { time: 2 }, { time: 3 }];
  assert.deepEqual(
    mergeCandles(older, current).map((c) => c.time),
    [1, 2, 3, 4],
  );
});
