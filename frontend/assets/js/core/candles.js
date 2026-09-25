// Pure candle helpers shared by the chart and the mock feed. Times are UNIX seconds (UTC).

/** Start of the candle bucket that contains `time` for a timeframe of `tfSeconds`. */
export function bucketStart(time, tfSeconds) {
  if (tfSeconds === 604800) {
    // Weekly candles open on Monday 00:00 UTC (the Unix epoch was a Thursday).
    const MONDAY_OFFSET = 4 * 86400;
    return Math.floor((time - MONDAY_OFFSET) / tfSeconds) * tfSeconds + MONDAY_OFFSET;
  }
  return Math.floor(time / tfSeconds) * tfSeconds;
}

/**
 * Apply a price tick to the last candle.
 * Returns `{ candle, isNew }`: the updated last candle, or a new one if the tick opens a new bucket.
 * Ticks older than the last candle are ignored (returns the last candle unchanged, isNew=false).
 *
 * Buckets continue from the last candle's own open time rather than from UTC midnight, because
 * the server aligns H4/D1/W1 to broker "server time" (17:00 New York), not to UTC.
 */
export function applyTick(last, tick, tfSeconds) {
  const fresh = (time) => ({
    candle: { time, open: tick.price, high: tick.price, low: tick.price, close: tick.price },
    isNew: true,
  });
  if (!last) return fresh(bucketStart(tick.time, tfSeconds));
  if (tick.time < last.time) return { candle: last, isNew: false };
  const steps = Math.floor((tick.time - last.time) / tfSeconds);
  if (steps > 0) return fresh(last.time + steps * tfSeconds);
  return {
    candle: {
      ...last,
      high: Math.max(last.high, tick.price),
      low: Math.min(last.low, tick.price),
      close: tick.price,
    },
    isNew: false,
  };
}

/** Exponential moving average over candle closes → [{ time, value }] (starts after `period` bars). */
export function ema(candles, period) {
  if (candles.length < period) return [];
  const k = 2 / (period + 1);
  let value = candles.slice(0, period).reduce((sum, c) => sum + c.close, 0) / period;
  const out = [{ time: candles[period - 1].time, value }];
  for (let i = period; i < candles.length; i++) {
    value = candles[i].close * k + value * (1 - k);
    out.push({ time: candles[i].time, value });
  }
  return out;
}

/** Time of the last candle opening at or before `time` (binary search), or null if none. */
export function candleTimeAt(candles, time) {
  let lo = 0;
  let hi = candles.length - 1;
  let found = null;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (candles[mid].time <= time) {
      found = candles[mid].time;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

/** Merge older candles in front of existing ones, dropping duplicates by time. */
export function mergeCandles(older, current) {
  const firstTime = current.length ? current[0].time : Infinity;
  return [...older.filter((c) => c.time < firstTime), ...current];
}
