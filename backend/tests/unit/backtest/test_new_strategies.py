"""P3-T16: S/R bounce and RSI divergence — causality, pre-filter consistency, votes, translations."""

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.backtest.costs import CostModel
from app.backtest.engine import EngineConfig, run_backtest
from app.data.resample import resample
from app.data.types import TF_DELTA
from app.strategies import RSIDivergence, SRBounce
from app.strategies.base import BarContext, FeatureView, Strategy
from tests.unit.analysis.helpers import random_walk

FREE = CostModel(spread_normal=0, spread_wide=0, commission_per_lot=0, max_slippage=0)
I18N = Path(__file__).resolve().parents[4] / "frontend" / "assets" / "i18n"


def frames_for(strategy: type[Strategy], n: int = 12000, seed: int = 4) -> dict:  # type: ignore[type-arg]
    h1 = random_walk(n, seed=seed)
    h1.index = pd.date_range("2022-01-03", periods=n, freq="1h", tz="UTC", name="time")
    return {"H1": h1, "H4": resample(h1, "H4")}


CASES = [SRBounce, RSIDivergence]


@pytest.fixture(params=CASES, ids=lambda c: c.name)
def strategy_cls(request: pytest.FixtureRequest) -> type[Strategy]:
    return request.param  # type: ignore[no-any-return]


def votes_of(strategy: Strategy, frames: dict):  # type: ignore[no-untyped-def, type-arg]
    feats = strategy.prepare(frames)
    view = FeatureView(feats)
    mask = strategy.candidates(feats)
    return (
        feats,
        view,
        mask,
        [v for i in np.flatnonzero(mask) if (v := strategy.evaluate(BarContext(view, i)))],
    )


def test_produces_consistent_votes(strategy_cls: type[Strategy]) -> None:
    s = strategy_cls()
    _, _, _, votes = votes_of(s, frames_for(strategy_cls))
    assert len(votes) >= 5, "a long random walk should produce signals"
    for v in votes:
        sign = 1 if v.direction == "BUY" else -1
        assert sign * (v.entry - v.stop_loss) > 0
        assert v.take_profits[0] == pytest.approx(v.entry + sign * 1.5 * v.risk, abs=2e-3)
        assert 0.6 <= v.confidence <= 0.8


def test_prefilter_never_hides_a_trade(strategy_cls: type[Strategy]) -> None:
    s = strategy_cls()
    feats, view, mask, _ = votes_of(s, frames_for(strategy_cls, n=4000, seed=8))
    for i in range(s.warmup, len(feats)):
        if not mask[i]:
            assert s.evaluate(BarContext(view, i)) is None


def test_no_lookahead(strategy_cls: type[Strategy]) -> None:
    frames = frames_for(strategy_cls, n=8000, seed=6)
    cut = frames["H1"].index[6000]
    s = strategy_cls()
    base = run_backtest(s, s.prepare(frames), FREE, EngineConfig())
    changed = frames["H1"].copy()
    changed.loc[cut:, ["open", "high", "low", "close"]] *= 1.05
    other = run_backtest(
        s, s.prepare({"H1": changed, "H4": resample(changed, "H4")}), FREE, EngineConfig()
    )
    bar = TF_DELTA[s.timeframe]  # an H4 exit bar can straddle the cut, so compare closed bars
    before = lambda r: [t.to_dict() for t in r.trades if t.exit_time + bar <= cut]  # noqa: E731
    assert before(base) and before(base) == before(other)


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_every_emitted_reason_is_translated(lang: str) -> None:
    reasons = json.loads((I18N / f"{lang}.json").read_text(encoding="utf-8"))["reason"]
    codes: set[str] = set()
    for cls in CASES:
        for seed in (4, 5):
            _, _, _, votes = votes_of(cls(), frames_for(cls, seed=seed))
            codes |= {r.code for v in votes for r in v.reasons}
    assert codes >= {"support_touch", "rsi_divergence"}
    assert codes <= set(reasons), f"missing in {lang}.json: {codes - set(reasons)}"


def test_divergence_logic_on_a_drawn_pattern() -> None:
    """Lower low in price with a higher RSI low → a bullish vote on the confirmation bar."""
    down1 = np.linspace(2100, 2000, 30)
    bounce = np.linspace(2000, 2040, 12)
    down2 = np.linspace(2040, 1995, 8)  # slower, shallower drop: RSI low is higher
    up = np.linspace(1995, 2010, 6)
    closes = np.concatenate([np.full(60, 2100.0), down1, bounce, down2, up])
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="4h", tz="UTC", name="time")
    opens = np.concatenate([[closes[0]], closes[:-1]])
    df = pd.DataFrame(
        {
            "open": opens,
            "high": np.maximum(opens, closes) + 0.5,
            "low": np.minimum(opens, closes) - 0.5,
            "close": closes,
        },
        index=idx,
    )
    s = RSIDivergence()
    _, _, _, votes = votes_of(s, {"H4": df})
    assert any(v.direction == "BUY" for v in votes)
