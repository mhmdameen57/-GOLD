"""Paper-account performance (P4-T25): equity curve, summary, months, strategies.

Pure functions over closed trades so the numbers can be checked by hand. Equity does not compound
(each trade's P/L is its stored risk amount × R), the same convention as the backtest reports.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class ClosedTrade:
    closed_at: datetime
    pnl: float
    r: float
    strategy: str
    direction: str


def _ratio(num: float, den: float) -> float | None:
    return round(num / den, 4) if den else None


def summary(trades: Sequence[ClosedTrade], initial_balance: float) -> dict[str, Any]:
    pnl = [t.pnl for t in trades]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    gross_profit, gross_loss = sum(wins), -sum(losses)

    equity = peak = initial_balance
    max_dd = 0.0
    streak = longest = 0
    for p in pnl:
        equity += p
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak)
        streak = streak + 1 if p <= 0 else 0
        longest = max(longest, streak)

    n = len(trades)
    return {
        "trades": n,
        "net_profit": round(sum(pnl), 2),
        "return_pct": round(sum(pnl) / initial_balance * 100, 4) if initial_balance else 0.0,
        "win_rate": _ratio(len(wins), n),
        "profit_factor": _ratio(gross_profit, gross_loss),
        "avg_r": round(sum(t.r for t in trades) / n, 4) if n else None,
        "max_drawdown_pct": round(max_dd * 100, 4),
        "longest_losing_streak": longest,
        "best": round(max(pnl), 2) if pnl else None,
        "worst": round(min(pnl), 2) if pnl else None,
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
    }


def equity_curve(
    trades: Sequence[ClosedTrade], initial_balance: float, start: datetime
) -> list[dict[str, float]]:
    """Points {time (unix s), value}; one per trade, starting at `start` with the balance."""
    points = [{"time": int(start.timestamp()), "value": initial_balance}]
    value = initial_balance
    for t in trades:
        value += t.pnl
        time = max(int(t.closed_at.timestamp()), int(points[-1]["time"]) + 1)  # strictly rising
        points.append({"time": time, "value": round(value, 2)})
    return points


def monthly(trades: Sequence[ClosedTrade], initial_balance: float) -> list[dict[str, Any]]:
    """Per calendar month (UTC): trades, net, win rate and return on the month's opening equity."""
    by_month: dict[str, list[ClosedTrade]] = defaultdict(list)
    for t in trades:
        by_month[t.closed_at.strftime("%Y-%m")].append(t)
    out = []
    equity = initial_balance
    for month in sorted(by_month):
        items = by_month[month]
        net = sum(t.pnl for t in items)
        out.append(
            {
                "month": month,
                "trades": len(items),
                "net": round(net, 2),
                "win_rate": _ratio(sum(1 for t in items if t.pnl > 0), len(items)),
                "return_pct": round(net / equity * 100, 4) if equity else None,
            }
        )
        equity += net
    return out


def by_strategy(trades: Iterable[ClosedTrade]) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[ClosedTrade]] = defaultdict(list)
    for t in trades:
        groups[t.strategy].append(t)
    out = {}
    for name, items in sorted(groups.items()):
        s = summary(items, 0.0)
        out[name] = {
            "strategy": name,
            "trades": s["trades"],
            "net": s["net_profit"],
            "win_rate": s["win_rate"],
            "profit_factor": s["profit_factor"],
            "avg_r": s["avg_r"],
        }
    return out
