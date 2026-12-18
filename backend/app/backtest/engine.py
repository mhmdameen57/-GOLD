"""Event-driven backtest engine (P2-T09).

Bar-by-bar, with the *same* Strategy.evaluate() used live (FR-BT-07). Conventions:

- Candles are BID prices (Dukascopy). Buys fill at ASK = bid + spread; sells at BID. A long
  position's stop/targets trigger on BID; a short's on ASK (= bid high/low + spread).
- A signal on bar i (just closed) fills at the OPEN of bar i+1 (market order) — never at a
  price the strategy could not have traded. Entry and stop fills get random adverse slippage.
- If one bar touches both the stop and a target, the STOP is assumed first (conservative).
  With `intrabar` (M1 candles, config.intrabar), an open position is managed minute by minute
  inside each bar instead, so the order of a bar's high and low is known (to the minute).
- A stop that gaps is filled at the (worse) open. Targets fill exactly at the target.
- exit_mode "partial": close `partial_fraction` at TP1, move the stop to break-even from the
  next bar, and exit the rest at TP2 (a position too small to split keeps every lot, with the
  same break-even stop, as the live monitor does). "tp1"/"tp2": whole position at that target.
  A strategy with `trail_after_tp1` trades the rest as it does live (app.execution.monitor
  _trail): no TP2; at each bar's close the stop moves to the best price since TP1 (bid high for
  a long, ask low for a short) minus the initial risk, from the next bar, only ever tightening
  and never below break-even. The live monitor moves it in steps of at least 10 % of the risk,
  so live it trails slightly looser than here.
- Exits at market (time stop, end of data) pay the same adverse slippage as a stop.
- Size = app.risk.sizing.position_size on current equity (compounding). Trades too small for
  the minimum lot are skipped and counted.
- One position at a time. Anything still open at the end closes at the last close.
- While a trade is open, the equity is also marked to market at every bar close (`marked`), so
  the drawdown sees floating losses as well as closed ones.
- time_stop_bars: a position that has not reached TP1 (stage 0) within N bars closes at market.
- lock_levels: as a bar reaches each level's trigger in profit (in `lock_unit`: R or pips), the
  stop moves to entry + that level's locked profit from the next bar, stepping on past the last
  level with lock_trail — only ever toward profit (app.risk.profit_lock).
- Daily guards (trading day = 17:00 New York): no new entry after max_trades_per_day entries,
  after max_consecutive_losses losing trades in a row, or once the day's closed P/L reaches
  -daily_loss_limit_pct of the equity at the day's first signal. Counted per entry day.
- signal_exit: when the strategy's `exit_signal` feature column is true at a bar's close (its
  signal changed), the open position closes at the next bar's OPEN, and that same bar's signal
  may open the next position at the same open (a rebalance, e.g. time-series momentum).
- Swap (CostModel.swap_*): each closed part pays the overnight financing for the rollovers it
  was held through; the marked equity accrues it too, so a long hold's drawdown includes it.
"""

from collections import Counter
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Literal

import numpy as np
import pandas as pd

from app.backtest.costs import CostModel
from app.data.market_hours import to_server_wall
from app.risk.profit_lock import Level, LockUnit, ProfitLock, tightened
from app.risk.sizing import XAUUSD, position_size, to_decimal
from app.strategies.base import BarContext, FeatureView, Strategy, Vote

# "trail": no fixed target; the stop follows the strategy's `trail_long` / `trail_short` feature
# columns (e.g. the lowest low of the last N bars), moved at each bar close and only ever toward
# profit. Trend-following systems earn their edge from the few trends this lets run.
ExitMode = Literal["partial", "tp1", "tp2", "trail"]
CONTRACT = float(XAUUSD.contract_size)
LOT_STEP = float(XAUUSD.lot_step)


@dataclass(frozen=True)
class EngineConfig:
    initial_balance: float = 10_000.0
    risk_percent: float = 1.0
    exit_mode: ExitMode = "partial"
    partial_fraction: float = 0.5
    max_hold_bars: int | None = None
    time_stop_bars: int | None = None
    max_trades_per_day: int | None = None
    max_consecutive_losses: int | None = None
    daily_loss_limit_pct: float | None = None
    lock_levels: tuple[Level, ...] | None = None
    lock_unit: LockUnit = "R"
    lock_trail: bool = False
    intrabar: bool = False  # manage open positions on M1 candles (the runner loads them)
    signal_exit: bool = False  # exit at the next open when features["exit_signal"] is true
    # After TP1 the rest trails instead of aiming at TP2 (exit_mode "partial" only). None: as the
    # strategy trades live (its `trail_after_tp1`); a backtest may switch it either way.
    trail_after_tp1: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Exit:
    time: pd.Timestamp
    price: float
    lots: float
    reason: str  # sl | be | tp1 | tp2 | trail | signal | time | end


@dataclass
class Trade:
    direction: str
    signal_time: pd.Timestamp
    entry_time: pd.Timestamp
    entry_price: float
    stop_loss: float
    take_profits: tuple[float, ...]
    lots: float
    risk_amount: float
    confidence: float
    reasons: list[dict[str, Any]]
    exits: list[Exit] = field(default_factory=list)
    pnl: float = 0.0
    commission: float = 0.0
    swap: float = 0.0  # overnight financing paid (negative = earned), already in pnl

    @property
    def exit_time(self) -> pd.Timestamp:
        return self.exits[-1].time

    @property
    def r_multiple(self) -> float:
        return self.pnl / self.risk_amount if self.risk_amount else 0.0

    @property
    def exit_reason(self) -> str:
        return "+".join(e.reason for e in self.exits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "signal_time": self.signal_time.isoformat(),
            "entry_time": self.entry_time.isoformat(),
            "exit_time": self.exit_time.isoformat(),
            "entry_price": round(self.entry_price, 3),
            "stop_loss": self.stop_loss,
            "take_profits": list(self.take_profits),
            "lots": self.lots,
            "exits": [
                {
                    "time": e.time.isoformat(),
                    "price": round(e.price, 3),
                    "lots": e.lots,
                    "reason": e.reason,
                }
                for e in self.exits
            ],
            "exit_reason": self.exit_reason,
            "pnl": round(self.pnl, 2),
            "commission": round(self.commission, 2),
            "swap": round(self.swap, 2),
            "r_multiple": round(self.r_multiple, 3),
            "confidence": self.confidence,
            "reasons": self.reasons,
        }


@dataclass
class BacktestResult:
    trades: list[Trade]
    equity: pd.Series  # equity after each closed trade, indexed by exit time (first point = start)
    initial_balance: float
    start: pd.Timestamp
    end: pd.Timestamp
    signals: int
    skipped: dict[str, int]
    # Equity marked to market at each bar close while a trade is open (realised part + the open
    # lots at the closing bid/ask): the floating drawdown the closed-trade curve does not see.
    marked: pd.Series = field(default_factory=lambda: pd.Series(dtype=float, name="marked"))


@dataclass
class _Position:
    trade: Trade
    remaining: float
    stop: float
    stage: int  # 0 = before TP1, 1 = after partial TP1
    entry_index: int
    entry_roll: float = 0.0  # CostModel.rollovers at the entry time


def _round_lots(x: float) -> float:
    return round(float(np.floor(x / LOT_STEP + 1e-9)) * LOT_STEP, 2)


def run_backtest(
    strategy: Strategy,
    features: pd.DataFrame,
    costs: CostModel | None = None,
    config: EngineConfig | None = None,
    *,
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
    intrabar: pd.DataFrame | None = None,
    entries_until: pd.Timestamp | None = None,
) -> BacktestResult:
    """`intrabar`: M1 OHLC (bid) to manage open positions minute by minute inside each bar.

    `entries_until`: no signal at or after it opens a trade, but a trade already open is still
    managed to its own exit (up to `end`). A walk-forward test window uses it, so its boundary
    does not cut a trade the strategy would have let run."""
    costs = costs or CostModel()
    config = config or EngineConfig()
    view = FeatureView(features)
    times = features.index
    lo = 0 if start is None else int(times.searchsorted(start))
    hi = len(times) if end is None else int(times.searchsorted(end))
    o, h, lo_, c = (features[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
    spreads = costs.spreads(pd.DatetimeIndex(times))
    trailing = config.exit_mode == "trail"
    # After TP1 the rest trails at the initial risk, as live (no fixed TP2).
    trail_after = config.exit_mode == "partial" and bool(
        getattr(strategy, "trail_after_tp1", False)
        if config.trail_after_tp1 is None
        else config.trail_after_tp1
    )
    if trailing and not {"trail_long", "trail_short"} <= set(features.columns):
        raise ValueError("exit_mode='trail' needs trail_long/trail_short feature columns")
    trail_long = features["trail_long"].to_numpy(dtype=float) if trailing else None
    trail_short = features["trail_short"].to_numpy(dtype=float) if trailing else None
    if config.signal_exit and "exit_signal" not in features.columns:
        raise ValueError("signal_exit needs an exit_signal feature column")
    exit_signal = features["exit_signal"].to_numpy(dtype=bool) if config.signal_exit else None
    swap_on = costs.has_swap
    rolls = costs.rollovers(pd.DatetimeIndex(times)) if swap_on else np.zeros(len(times))
    rng = np.random.default_rng(costs.seed)
    lock = (
        ProfitLock(tuple(config.lock_levels), config.lock_unit, config.lock_trail)
        if config.lock_levels
        else None
    )
    # M1 bars [sub_start[i], sub_end[i]) lie inside bar i (trailing exits keep the bar logic).
    m_times = pd.DatetimeIndex([], tz="UTC")
    mo = mh = ml = m_spreads = m_rolls = np.empty(0)
    sub_start = sub_end = None
    if intrabar is not None and not intrabar.empty and not trailing:
        m_times = pd.DatetimeIndex(intrabar.index)
        mo, mh, ml = (intrabar[k].to_numpy(dtype=float) for k in ("open", "high", "low"))
        m_spreads = np.asarray(costs.spreads(m_times), dtype=float)
        m_rolls = costs.rollovers(m_times) if swap_on else np.zeros(len(m_times))
        sub_start = m_times.searchsorted(times)
        sub_end = np.append(sub_start[1:], len(m_times))

    last_entry = hi if entries_until is None else min(hi, int(times.searchsorted(entries_until)))
    candidates = np.flatnonzero(strategy.candidates(features))
    candidates = candidates[(candidates >= lo) & (candidates < last_entry)]

    equity = config.initial_balance
    curve_t: list[pd.Timestamp] = [times[lo] if lo < len(times) else pd.Timestamp.now(tz="UTC")]
    curve_v: list[float] = [equity]
    trades: list[Trade] = []
    skipped: Counter[str] = Counter()
    signals = 0
    pos: _Position | None = None

    def slip() -> float:
        return float(rng.uniform(0, costs.max_slippage)) if costs.max_slippage > 0 else 0.0

    def market_exit(buy: bool, i: int) -> float:
        """A market close at bar i's close: bid for a long, ask for a short, with the same adverse
        slippage as a stop (B9: time and end exits had none)."""
        return float(c[i] - slip() if buy else c[i] + spreads[i] + slip())

    def close(
        p: _Position, when: pd.Timestamp, price: float, lots: float, reason: str, roll: float
    ) -> None:
        """`roll`: CostModel.rollovers at `when` (the swap nights are roll - entry_roll)."""
        t = p.trade
        sign = 1 if t.direction == "BUY" else -1
        t.pnl += sign * (price - t.entry_price) * CONTRACT * lots
        fee = costs.commission_per_lot * lots
        t.commission += fee
        t.pnl -= fee
        if swap_on:
            swap = costs.swap(t.direction, roll - p.entry_roll, t.entry_price, CONTRACT * lots)
            t.swap += swap
            t.pnl -= swap
        t.exits.append(Exit(when, price, round(lots, 2), reason))
        p.remaining = round(p.remaining - lots, 2)

    def open_position(vote: Vote, i: int) -> _Position | None:
        j = i + 1
        if j >= hi:
            skipped["no_next_bar"] += 1
            return None
        buy = vote.direction == "BUY"
        fill = o[j] + spreads[j] + slip() if buy else o[j] - slip()
        # Judged at the size's precision: a fill within 0.0005 of the stop rounds onto it, and
        # a zero stop distance cannot be sized (SizingError).
        at = round(fill, 3)
        if (buy and at <= vote.stop_loss) or (not buy and at >= vote.stop_loss):
            skipped["gap_through_stop"] += 1
            return None
        tps = vote.take_profits
        # The target the whole position aims for in "tp2" mode is TP2 (B9); partial and tp1
        # take something at TP1, which an entry beyond it has already passed.
        first = tps[1] if config.exit_mode == "tp2" and len(tps) > 1 else tps[0]
        if not trailing and ((buy and fill >= first) or (not buy and fill <= first)):
            skipped["gap_through_target"] += 1
            return None
        lots = position_size(
            to_decimal(round(equity, 2)),
            to_decimal(config.risk_percent),
            to_decimal(round(fill, 3)),
            to_decimal(vote.stop_loss),
        )
        if lots == Decimal(0):
            skipped["below_min_lot"] += 1
            return None
        lots_f = float(lots)
        trade = Trade(
            direction=vote.direction,
            signal_time=times[i],
            entry_time=times[j],
            entry_price=float(fill),
            stop_loss=vote.stop_loss,
            take_profits=vote.take_profits,
            lots=lots_f,
            risk_amount=abs(fill - vote.stop_loss) * CONTRACT * lots_f,
            confidence=vote.confidence,
            reasons=[{"code": r.code, "params": r.params} for r in vote.reasons],
        )
        return _Position(trade, lots_f, vote.stop_loss, 0, j, float(rolls[j]))

    def target(p: _Position) -> tuple[float, str] | None:
        """The next target, or None once the rest trails after TP1."""
        tps = p.trade.take_profits
        if trail_after and p.stage == 1:
            return None
        if config.exit_mode == "tp2" and len(tps) > 1:
            return tps[1], "tp2"
        if config.exit_mode == "partial" and p.stage == 1 and len(tps) > 1:
            return tps[1], "tp2"
        return tps[0], "tp1"

    def trail(p: _Position, best: float) -> None:
        """After TP1: the stop to `best` (bid high / ask low of the bar) minus the initial risk,
        known at the bar's close and so applied from the next bar; only ever tightening."""
        entry, buy = p.trade.entry_price, p.trade.direction == "BUY"
        risk = abs(entry - p.trade.stop_loss)
        level = best - risk if buy else best + risk
        p.stop = max(p.stop, level) if buy else min(p.stop, level)

    def on_bar(
        p: _Position,
        when: pd.Timestamp,
        bid_open: float,
        bid_high: float,
        bid_low: float,
        sp: float,
        roll: float,
    ) -> bool:
        """Stop, targets and profit lock on one bar (a strategy bar, or one M1 bar inside it).
        Returns True when fully closed."""
        buy = p.trade.direction == "BUY"
        bar_open, bar_high, bar_low = (
            (bid_open, bid_high, bid_low) if buy else (bid_open + sp, bid_high + sp, bid_low + sp)
        )
        stop_reason = "be" if p.stage == 1 or p.stop != p.trade.stop_loss else "sl"
        if trail_after and p.stage == 1 and p.stop != p.trade.entry_price:
            stop_reason = "trail"
        if (buy and bar_low <= p.stop) or (not buy and bar_high >= p.stop):
            fill = (min(p.stop, bar_open) - slip()) if buy else (max(p.stop, bar_open) + slip())
            close(p, when, fill, p.remaining, stop_reason, roll)
            return True
        nxt = target(p)
        if nxt is None:  # trailing after TP1
            trail(p, bar_high if buy else bar_low)
            return False
        tp, tp_reason = nxt
        if (buy and bar_high >= tp) or (not buy and bar_low <= tp):
            if config.exit_mode == "partial" and p.stage == 0 and len(p.trade.take_profits) > 1:
                part = _round_lots(p.remaining * config.partial_fraction)
                if part >= LOT_STEP and p.remaining - part >= LOT_STEP - 1e-9:
                    close(p, when, tp, part, "tp1", roll)
                # Too small to split (0.01 lot): as the live monitor does, nothing closes, but
                # TP1 counts as reached: break-even stop, the whole position on to TP2 (B9).
                p.stage = 1
                # Break-even from the next bar, unless a profit is already locked above it.
                entry = p.trade.entry_price
                p.stop = max(p.stop, entry) if buy else min(p.stop, entry)
                after = target(p)
                if after is None:  # the rest trails from this bar's extreme
                    trail(p, bar_high if buy else bar_low)
                    return False
                tp2 = after[0]
                if (buy and bar_high >= tp2) or (not buy and bar_low <= tp2):
                    close(p, when, tp2, p.remaining, "tp2", roll)
                    return True
                return False
            close(p, when, tp, p.remaining, tp_reason, roll)
            return True
        if lock is not None:
            # Known at this bar's close, so the new stop applies from the next bar.
            entry = p.trade.entry_price
            p.stop = tightened(
                p.stop,
                entry,
                buy,
                lock,
                abs(entry - p.trade.stop_loss),
                bar_high if buy else bar_low,
            )
        return False

    def step(p: _Position, i: int) -> bool:
        """Process bar i for an open position. Returns True when fully closed."""
        buy = p.trade.direction == "BUY"
        sp = spreads[i]
        if trailing:
            assert trail_long is not None and trail_short is not None  # noqa: S101
            bar_open, bar_high, bar_low = (
                (o[i], h[i], lo_[i]) if buy else (o[i] + sp, h[i] + sp, lo_[i] + sp)
            )
            if (buy and bar_low <= p.stop) or (not buy and bar_high >= p.stop):
                reason = "trail" if p.stop != p.trade.stop_loss else "sl"
                fill = (min(p.stop, bar_open) - slip()) if buy else (max(p.stop, bar_open) + slip())
                close(p, times[i], fill, p.remaining, reason, rolls[i])
                return True
            if config.max_hold_bars is not None and i - p.entry_index + 1 >= config.max_hold_bars:
                close(p, times[i], market_exit(buy, i), p.remaining, "time", rolls[i])
                return True
            # Known at this bar's close, so it applies from the next bar (no lookahead).
            level = trail_long[i] if buy else trail_short[i] + sp
            if not np.isnan(level):
                p.stop = max(p.stop, level) if buy else min(p.stop, level)
            return signal_exit(p, i)
        if sub_start is not None and sub_end is not None and sub_end[i] > sub_start[i]:
            for j in range(int(sub_start[i]), int(sub_end[i])):
                if on_bar(p, m_times[j], mo[j], mh[j], ml[j], m_spreads[j], m_rolls[j]):
                    return True
        elif on_bar(p, times[i], o[i], h[i], lo_[i], sp, rolls[i]):
            return True
        held = i - p.entry_index + 1
        if (config.max_hold_bars is not None and held >= config.max_hold_bars) or (
            config.time_stop_bars is not None and p.stage == 0 and held >= config.time_stop_bars
        ):
            close(p, times[i], market_exit(buy, i), p.remaining, "time", rolls[i])
            return True
        return signal_exit(p, i)

    def signal_exit(p: _Position, i: int) -> bool:
        """The strategy's signal changed at bar i's close: close at bar i+1's open (bid for a
        long, ask for a short, adverse slippage), where the next position may open too. The
        last bar has no next open: the position runs to the end-of-data exit."""
        if exit_signal is None or not exit_signal[i] or i + 1 >= hi:
            return False
        j = i + 1
        buy = p.trade.direction == "BUY"
        fill = o[j] - slip() if buy else o[j] + spreads[j] + slip()
        close(p, times[j], float(fill), p.remaining, "signal", rolls[j])
        return True

    guarded = any(
        v is not None
        for v in (
            config.max_trades_per_day,
            config.max_consecutive_losses,
            config.daily_loss_limit_pct,
        )
    )
    day_of: np.ndarray[Any, np.dtype[np.int64]] | None = None
    if guarded:
        day_of = np.asarray(
            to_server_wall(pd.DatetimeIndex(times)).normalize().asi8, dtype=np.int64
        )
    day_stats: dict[int, list[float]] = {}  # day → [entries, loss streak, pnl, start equity]

    def blocked(i: int) -> bool:
        if day_of is None:
            return False
        st = day_stats.setdefault(int(day_of[i]), [0, 0, 0.0, equity])
        return (
            (config.max_trades_per_day is not None and st[0] >= config.max_trades_per_day)
            or (
                config.max_consecutive_losses is not None and st[1] >= config.max_consecutive_losses
            )
            or (
                config.daily_loss_limit_pct is not None
                and st[2] <= -config.daily_loss_limit_pct / 100 * st[3]
            )
        )

    mark_t: list[pd.Timestamp] = []
    mark_v: list[float] = []

    def mark(p: _Position, i: int) -> None:
        t = p.trade
        buy = t.direction == "BUY"
        exit_price = c[i] if buy else c[i] + spreads[i]
        sign = 1 if buy else -1
        floating = sign * (exit_price - t.entry_price) * CONTRACT * p.remaining
        if swap_on:  # accrued on the open lots, paid when they close
            floating -= costs.swap(
                t.direction, rolls[i] - p.entry_roll, t.entry_price, CONTRACT * p.remaining
            )
        mark_t.append(times[i])
        mark_v.append(equity + t.pnl + floating)

    def record(p: _Position) -> None:
        if day_of is None:
            return
        st = day_stats.setdefault(int(day_of[p.entry_index]), [0, 0, 0.0, equity])
        st[1] = st[1] + 1 if p.trade.pnl < 0 else 0
        st[2] += p.trade.pnl

    i = lo
    while i < hi:
        if pos is None:
            if equity <= 0:  # the account is gone: the run ends here, not in a SizingError (B9)
                skipped["account_blown"] += 1
                break
            k = int(np.searchsorted(candidates, i))
            if k >= len(candidates):
                break
            i = int(candidates[k])
            vote = strategy.evaluate(BarContext(view, i))
            if vote is not None:
                signals += 1
                if blocked(i):
                    skipped["daily_limit"] += 1
                else:
                    pos = open_position(vote, i)
                    if pos is not None and day_of is not None:
                        # The entry bar can open the next trading day (a signal on the day's
                        # last bar, e.g. a strategy trading through the 17:00 NY rollover).
                        day = int(day_of[pos.entry_index])
                        day_stats.setdefault(day, [0, 0, 0.0, equity])[0] += 1
            i += 1
            continue
        if step(pos, i):
            record(pos)
            trades.append(pos.trade)
            equity += pos.trade.pnl
            curve_t.append(times[i])
            curve_v.append(equity)
            pos = None
            continue  # bar i may itself produce the next signal
        mark(pos, i)
        i += 1

    if pos is not None:
        last = hi - 1
        price = market_exit(pos.trade.direction == "BUY", last)
        close(pos, times[last], price, pos.remaining, "end", rolls[last])
        trades.append(pos.trade)
        equity += pos.trade.pnl
        curve_t.append(times[last])
        curve_v.append(equity)

    return BacktestResult(
        trades=trades,
        equity=pd.Series(curve_v, index=pd.DatetimeIndex(curve_t), name="equity"),
        initial_balance=config.initial_balance,
        start=times[lo] if lo < len(times) else pd.NaT,
        end=times[hi - 1] if hi > 0 else pd.NaT,
        signals=signals,
        skipped=dict(skipped),
        marked=pd.Series(mark_v, index=pd.DatetimeIndex(mark_t), name="marked", dtype=float),
    )
