// Live P/L of an open paper trade from a price tick (same formula as app.signals.trades.open_r).
// A long position exits at the bid, a short one at the ask.

/** R if the trade were closed at this tick, or null when unknown (not filled / no price). */
export function liveR(trade, tick) {
  if (!trade?.entered || !trade.risk_per_unit || !tick) return null;
  const buy = trade.direction === 'BUY';
  const exit = buy ? (tick.bid ?? tick.price) : (tick.ask ?? tick.price);
  if (typeof exit !== 'number') return null;
  const sign = buy ? 1 : -1;
  return (
    trade.realized_r + trade.remaining * sign * ((exit - trade.open_price) / trade.risk_per_unit)
  );
}

/** { r, pnl } for an open trade at `tick`, or the stored result for a closed one. */
export function tradeResult(trade, tick) {
  if (trade.state === 'closed') return { r: trade.result_r, pnl: trade.pnl };
  const r = liveR(trade, tick);
  if (r === null) return { r: trade.result_r ?? null, pnl: trade.pnl ?? null };
  return { r, pnl: Math.round(r * trade.risk_amount * 100) / 100 };
}
