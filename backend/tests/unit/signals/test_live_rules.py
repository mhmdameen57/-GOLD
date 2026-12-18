"""Live trading rules changed from the settings page (app.strategies.rules): stored per strategy,
validated, and read by the signal engine, the paper record and the backtest page."""

from datetime import UTC, datetime, timedelta

import fakeredis
import pytest

from app.api.v1.signals import redis_dep
from app.db import get_session
from app.models.signals import StrategyConfig
from app.signals.config import ensure_defaults
from app.signals.engine import SignalEngine
from app.signals.outcomes import OutcomeState, step
from app.signals.tracking import fix_exit_rules
from app.strategies import REGISTRY
from app.strategies.base import Vote
from app.strategies.rules import RulesError, changed_rules, default_rules, live_rules

SCALPER = REGISTRY["ai_scalper"]
LONDON = REGISTRY["london_breakout"]
TSMOM = REGISTRY["tsmom"]


@pytest.fixture
async def api(app, client, sessions, redis):  # type: ignore[no-untyped-def]
    async def session_override():  # type: ignore[no-untyped-def]
        async with sessions() as s:
            yield s

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[redis_dep] = lambda: redis
    return client


def test_the_codes_rules_are_the_default() -> None:
    assert default_rules(SCALPER) == {
        "exit_mode": "partial",
        "partial_fraction": 0.5,
        "trail_after_tp1": True,
        "time_stop_bars": 36,
        "max_trades_per_day": None,
        "max_consecutive_losses": 2,
    }
    assert live_rules(SCALPER, {}) == default_rules(SCALPER)
    assert live_rules(LONDON)["exit_mode"] == "partial"


def test_only_what_differs_from_the_code_is_stored() -> None:
    stored = changed_rules(SCALPER, {**default_rules(SCALPER), "time_stop_bars": None})
    assert stored == {"time_stop_bars": None}
    assert live_rules(SCALPER, stored)["time_stop_bars"] is None
    assert changed_rules(SCALPER, default_rules(SCALPER)) == {}  # back to the code: nothing


def test_bad_rules_are_refused_and_old_bad_values_ignored() -> None:
    with pytest.raises(ValueError):
        changed_rules(SCALPER, {"partial_fraction": 0.95})
    with pytest.raises(RulesError):
        changed_rules(SCALPER, {"typo": 1})
    with pytest.raises(RulesError):
        changed_rules(LONDON, {"exit_mode": "trail"})  # no trailing-stop data
    with pytest.raises(RulesError):
        changed_rules(TSMOM, {"exit_mode": "tp1"})  # exits on its own trailing stop only
    # A stored value that no longer validates falls back to the code's.
    assert live_rules(SCALPER, {"partial_fraction": 7, "exit_mode": "trail"}) == default_rules(
        SCALPER
    )


async def test_the_settings_page_changes_and_resets_a_strategys_rules(api) -> None:  # type: ignore[no-untyped-def]
    configs = {c["name"]: c for c in (await api.get("/api/v1/strategy-configs")).json()}
    assert configs["ai_scalper"]["rules"] == configs["ai_scalper"]["default_rules"]

    res = await api.put(
        "/api/v1/strategy-configs/ai_scalper",
        json={"rules": {"exit_mode": "tp2", "max_consecutive_losses": None}},
    )
    assert res.status_code == 200
    rules = res.json()["rules"]
    assert rules["exit_mode"] == "tp2" and rules["max_consecutive_losses"] is None
    assert rules["time_stop_bars"] == 36  # left as it was
    audit = (await api.get("/api/v1/audit", params={"entity": "strategy"})).json()
    assert audit[0]["payload"]["after"]["rules"]["exit_mode"] == "tp2"

    # The backtest page starts from the live rules: the change shows there too.
    info = {s["name"]: s for s in (await api.get("/api/v1/strategies")).json()}
    assert info["ai_scalper"]["strategy_rules"]["exit_mode"] == "tp2"

    reset = await api.put("/api/v1/strategy-configs/ai_scalper", json={"rules": {}})
    assert reset.json()["rules"] == reset.json()["default_rules"]

    for bad in ({"partial_fraction": 0}, {"exit_mode": "trail"}, {"nope": 1}):
        r = await api.put("/api/v1/strategy-configs/ai_scalper", json={"rules": bad})
        assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_the_paper_record_takes_the_live_rules() -> None:
    state = OutcomeState()
    rules = live_rules(SCALPER, {"exit_mode": "tp2", "time_stop_bars": None})
    fix_exit_rules(state, "ai_scalper", rules)
    assert (state.exit_mode, state.trail, state.time_stop_minutes) == ("tp2", False, None)

    other = OutcomeState()
    fix_exit_rules(other, "london_breakout", live_rules(LONDON, {"partial_fraction": 0.3}))
    assert other.partial == 0.3 and other.exit_mode == "partial"


SIG_CLOSE = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)


def _run(state: OutcomeState, bars: list[tuple[float, float, float, float]]):  # type: ignore[no-untyped-def]
    for i, (o, h, lo, c) in enumerate(bars):
        res = step(
            state,
            direction="BUY",
            stop_loss=99.0,
            take_profits=[101.5, 103.0],
            signal_close=SIG_CLOSE,
            candle_time=SIG_CLOSE + timedelta(minutes=i),
            o=o,
            h=h,
            lo=lo,
            c=c,
            spread=0.0,
        )
        if res:
            return res
    return None


def test_paper_exits_follow_the_mode_and_the_part() -> None:
    up = [(100, 101.6, 99.9, 101.5), (101.5, 103.1, 101.4, 103)]
    # tp2: the whole trade at the last target, nothing at TP1
    res = _run(OutcomeState(exit_mode="tp2"), up)
    assert res is not None and res.outcome == "tp2" and res.result_r == pytest.approx(3.0)
    # tp1: the whole trade at the first target
    res = _run(OutcomeState(exit_mode="tp1"), up)
    assert res is not None and res.outcome == "tp1" and res.result_r == pytest.approx(1.5)
    # partial 0.3 at TP1, the rest at TP2: 0.3 × 1.5 + 0.7 × 3
    res = _run(OutcomeState(partial=0.3), up)
    assert res is not None and res.result_r == pytest.approx(0.45 + 2.1)


def test_the_risk_check_reads_the_live_exit() -> None:
    vote = Vote("BUY", 100.0, 99.0, (101.0, 102.5), 0.7, ())
    assert SCALPER.signal_risk_reward(vote) == pytest.approx(1.0)  # trails: TP1 only
    no_trail = live_rules(SCALPER, {"trail_after_tp1": False})
    assert SCALPER.signal_risk_reward(vote, no_trail) == pytest.approx(1.75)  # the blend
    tp2 = live_rules(LONDON, {"exit_mode": "tp2"})
    assert LONDON.signal_risk_reward(vote, tp2) == pytest.approx(2.5)
    assert SCALPER.min_risk_reward(1.5, no_trail) == 1.5
    assert SCALPER.min_risk_reward(1.5) == 0.8


async def test_the_engine_applies_the_live_daily_guards(sessions) -> None:  # type: ignore[no-untyped-def]
    from app.models.signals import Signal

    engine = SignalEngine(sessions, fakeredis.FakeAsyncRedis(decode_responses=True), "XAUUSD")
    now = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
    async with sessions() as s:
        await ensure_defaults(s)
        for i, r in enumerate([-1.0, -0.5]):
            s.add(
                Signal(
                    timeframe="M15",
                    candle_time=now - timedelta(minutes=15 * (i + 1)),
                    direction="BUY",
                    entry=2000,
                    stop_loss=1995,
                    take_profits={"values": [2010.0]},
                    risk_reward=2,
                    confidence=0.7,
                    strategy="london_breakout",
                    votes={"items": []},
                    reasons={"items": []},
                    status="closed",
                    valid_until=now,
                    outcome="sl",
                    result_r=r,
                    outcome_at=now - timedelta(minutes=5 * (2 - i)),
                )
            )
        await s.commit()
    async with sessions() as s:
        assert await engine._held_back(s, "london_breakout", now) is None  # no guard in code
        guarded = live_rules(LONDON, {"max_consecutive_losses": 2})
        assert await engine._held_back(s, "london_breakout", now, guarded) == (
            "STRATEGY_LOSS_STREAK"
        )
        capped = live_rules(LONDON, {"max_trades_per_day": 2})
        assert await engine._held_back(s, "london_breakout", now, capped) == "STRATEGY_DAILY_CAP"


async def test_a_new_strategy_row_has_no_changed_rules(sessions) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        await ensure_defaults(s)
        assert (await s.get(StrategyConfig, "ai_scalper")).rules == {}
