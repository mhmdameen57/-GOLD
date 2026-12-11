"""Performance metrics (P2-T10).

Drawdown is measured on the closed-trade equity together with the equity marked to market at
each bar close while a trade is open (B6): a trade that sinks deep before it recovers is a real
drawdown for the account, though its closed result never shows it.

Sharpe uses one return per trading day, the day that starts at 17:00 New York (B5): gold opens
on Sunday evening New York time, and a UTC-dated day dropped that session's results.
"""

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd

from app.backtest.engine import Trade
from app.data.market_hours import to_server_wall

TRADING_DAYS = 252


@dataclass
class Metrics:
    trades: int
    net_profit: float
    return_pct: float
    win_rate: float | None
    profit_factor: float | None  # None when there is no losing trade
    avg_r: float | None
    expectancy: float | None  # average PnL per trade
    max_drawdown_pct: float
    max_drawdown_days: float
    sharpe: float | None
    longest_losing_streak: int
    gross_profit: float
    gross_loss: float
    avg_win: float | None
    avg_loss: float | None
    long_trades: int
    short_trades: int

    def to_dict(self) -> dict[str, Any]:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in asdict(self).items()}


def _drawdown(equity: pd.Series) -> tuple[float, float]:
    if equity.empty:
        return 0.0, 0.0
    peak = equity.cummax()
    dd = (equity - peak) / peak
    max_dd = float(-dd.min())
    # Longest time spent below a previous peak (until recovery or the end).
    longest = pd.Timedelta(0)
    peak_time = equity.index[0]
    for t, v, p in zip(equity.index, equity.to_numpy(), peak.to_numpy(), strict=True):
        if v >= p:
            peak_time = t
        else:
            longest = max(longest, t - peak_time)
    return max_dd * 100, longest.total_seconds() / 86400


def trading_day_closes(equity: pd.Series) -> pd.Series:
    """Equity at the end of each trading day (server-clock date: 17:00 New York to 17:00), every
    weekday included: a day with no closed trade is flat."""
    days = to_server_wall(pd.DatetimeIndex(equity.index)).normalize()
    closes = pd.Series(equity.to_numpy(dtype=float), index=days).groupby(level=0).last()
    full = pd.bdate_range(closes.index[0], closes.index[-1]).union(closes.index)
    return closes.reindex(full).ffill()


def _sharpe(equity: pd.Series) -> float | None:
    if len(equity) < 3:
        return None
    returns = trading_day_closes(equity).pct_change().dropna()
    std = returns.std(ddof=1)
    if len(returns) < 2 or not std or np.isnan(std):
        return None
    return float(returns.mean() / std * np.sqrt(TRADING_DAYS))


def with_marks(equity: pd.Series, marked: pd.Series | None) -> pd.Series:
    """The closed-trade curve with the marked-to-market points between, in time order."""
    if marked is None or marked.empty:
        return equity
    return pd.concat([equity, marked]).sort_index(kind="mergesort")


def compute_metrics(
    trades: Sequence[Trade],
    equity: pd.Series,
    initial_balance: float,
    marked: pd.Series | None = None,
) -> Metrics:
    """`marked`: BacktestResult.marked, so the drawdown includes the floating losses."""
    pnl = np.array([t.pnl for t in trades], dtype=float)
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    gross_profit = float(wins.sum())
    gross_loss = float(-losses.sum())

    streak = longest = 0
    for x in pnl:
        streak = streak + 1 if x <= 0 else 0
        longest = max(longest, streak)

    dd_pct, dd_days = _drawdown(with_marks(equity, marked))
    n = len(trades)
    return Metrics(
        trades=n,
        net_profit=float(pnl.sum()),
        return_pct=float(pnl.sum() / initial_balance * 100) if initial_balance else 0.0,
        win_rate=float(len(wins) / n) if n else None,
        profit_factor=(gross_profit / gross_loss) if gross_loss > 0 else None,
        avg_r=float(np.mean([t.r_multiple for t in trades])) if n else None,
        expectancy=float(pnl.mean()) if n else None,
        max_drawdown_pct=dd_pct,
        max_drawdown_days=dd_days,
        sharpe=_sharpe(equity),
        longest_losing_streak=longest,
        gross_profit=gross_profit,
        gross_loss=gross_loss,
        avg_win=float(wins.mean()) if len(wins) else None,
        avg_loss=float(losses.mean()) if len(losses) else None,
        long_trades=sum(1 for t in trades if t.direction == "BUY"),
        short_trades=sum(1 for t in trades if t.direction == "SELL"),
    )


def equity_from_trades(
    trades: Sequence[Trade], initial_balance: float, start: pd.Timestamp
) -> pd.Series:
    """Non-compounding equity from a list of trades (used to combine walk-forward windows)."""
    times = [start, *(t.exit_time for t in trades)]
    values = np.concatenate(
        [[initial_balance], initial_balance + np.cumsum([t.pnl for t in trades])]
    )
    return pd.Series(values, index=pd.DatetimeIndex(times), name="equity")


# Gate for moving a strategy forward (BUILD_PLAN P2 exit / SRS §7.2).
GATE_MIN_PROFIT_FACTOR = 1.3
GATE_MAX_DRAWDOWN_PCT = 15.0
GATE_MIN_TRADES = 30


def eligibility(metrics: dict[str, Any] | None) -> dict[str, Any] | None:
    """Each criterion with its value and pass/fail; `passed` only when all hold."""
    if not metrics:
        return None
    pf = metrics.get("profit_factor")
    dd = metrics.get("max_drawdown_pct")
    trades = metrics.get("trades", 0)
    checks = {
        "profit_factor": {
            "value": pf,
            "min": GATE_MIN_PROFIT_FACTOR,
            "ok": pf is not None and pf > GATE_MIN_PROFIT_FACTOR,
        },
        "max_drawdown_pct": {
            "value": dd,
            "max": GATE_MAX_DRAWDOWN_PCT,
            "ok": dd is not None and dd < GATE_MAX_DRAWDOWN_PCT,
        },
        "trades": {"value": trades, "min": GATE_MIN_TRADES, "ok": trades >= GATE_MIN_TRADES},
    }
    return {"passed": all(c["ok"] for c in checks.values()), "checks": checks}
