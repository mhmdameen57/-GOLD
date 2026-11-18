"""Moving the stop/targets of an open trade, and refusals that say what would pass."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import mcp_server
from app.execution.monitor import Monitor
from app.execution.service import ExecutionRefusedError, execution_to_dict
from app.execution.worker import ExecutionWorker
from app.models.audit import AuditLog
from app.models.execution import Execution
from app.risk.limits import AccountSnapshot, RiskSettings, explain
from tests.unit.execution.test_execution import add_signal, get, service_config

D = Decimal


async def opened(service, sessions):  # type: ignore[no-untyped-def]
    """BUY filled at 2000.3 (market 2000.0/2000.3), stop 1995, TP1 2010, final 2020, 0.09 lots."""
    return await service.execute(await add_signal(sessions), "user:test")


async def modify(service, e, **levels):  # type: ignore[no-untyped-def]
    return await Monitor(service).modify(str(e.id), "user:test", **levels)


async def test_stop_moved_at_the_broker_and_audited(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await opened(service, sessions)
    code, why = await modify(service, e, stop_loss=D("1998"))
    assert code is None and why == "stop_loss 1995 → 1998"
    assert broker.open[e.ticket].sl == D("1998") and broker.open[e.ticket].tp == D("2020.0")
    assert (await get(sessions, Execution, e.signal_id)).stop_loss == D("1998")
    async with sessions() as s:
        actions = (await s.scalars(select(AuditLog.action))).all()
    assert "execution.modified" in actions


async def test_targets_final_at_the_broker_tp1_on_the_platform(service, sessions, broker) -> None:  # type: ignore[no-untyped-def]
    e = await opened(service, sessions)
    assert (await modify(service, e, take_profit=D("2030"), tp1=D("2005")))[0] is None
    assert broker.open[e.ticket].tp == D("2030")
    row = await get(sessions, Execution, e.signal_id)
    assert (row.tp1, row.take_profit) == (D("2005"), D("2030"))
    broker.set_price(2005.5)
    assert (await Monitor(service).run_once())["partial"] == 1  # the new TP1 is used


@pytest.mark.parametrize(
    ("levels", "code"),
    [
        ({"stop_loss": D("2001")}, "INVALID_STOPS"),  # above the bid: would close at once
        ({"stop_loss": D("1990")}, "STOP_WIDENED"),  # beyond the 1995 the lot was sized on
        ({"take_profit": D("1999")}, "INVALID_STOPS"),
        ({"tp1": D("2025")}, "BAD_TARGETS"),  # after the final 2020
        ({}, "NOTHING_TO_CHANGE"),
    ],
)
async def test_bad_levels_refused_and_nothing_sent(service, sessions, broker, levels, code) -> None:  # type: ignore[no-untyped-def]
    e = await opened(service, sessions)
    got, why = await modify(service, e, **levels)
    assert got == code and why
    pos = broker.open[e.ticket]
    assert (pos.sl, pos.tp) == (D("1995.0"), D("2020.0"))


async def test_after_tp1_the_stop_may_go_back_within_the_original(
    service, sessions, broker
) -> None:  # type: ignore[no-untyped-def]
    e = await opened(service, sessions)
    broker.set_price(2010.5)
    await Monitor(service).run_once()  # half closed, stop at break-even
    assert (await modify(service, e, tp1=D("2012")))[0] == "NO_TP1"
    assert (await modify(service, e, stop_loss=D("1997")))[0] is None


async def test_modify_command_through_the_worker(sessions, redis, broker, service) -> None:  # type: ignore[no-untyped-def]
    e = await opened(service, sessions)
    worker = ExecutionWorker(sessions, redis, broker, service_config())
    await worker.handle(
        {"op": "modify", "execution_id": str(e.id), "actor": "user:test", "stop_loss": 1999.5}
    )
    assert broker.open[e.ticket].sl == D("1999.5")


# --- refusals that explain themselves ----------------------------------------------------------


async def test_risk_refusal_names_the_limit(service, sessions) -> None:  # type: ignore[no-untyped-def]
    await opened(service, sessions)
    await opened(service, sessions)
    with pytest.raises(ExecutionRefusedError) as info:
        await service.execute(await add_signal(sessions), "user:test")
    assert info.value.code == "RISK_MAX_OPEN"
    assert "2 trades or pending orders are open, the maximum is 2" in info.value.message


def test_explain_daily_limit_and_min_lot() -> None:
    limits = RiskSettings(D("0.5"), D("4"), D("8"), 3, D("1.5"))
    account = AccountSnapshot(D("9600"), D("-400"), D("-400"), D("0"), 0)
    now = datetime(2026, 10, 8, 12, tzinfo=UTC)
    daily = explain("RISK_DAILY_LIMIT", account, limits, now=now, entry=D(1), stop=D(0),
                    risk_reward=D(2))  # fmt: skip
    assert "daily loss 400.00" in daily and "4% limit of 400.00" in daily
    assert "2026-10-08T21:00:00+00:00" in daily  # 17:00 New York
    small = AccountSnapshot(D("100"), D(0), D(0), D(0), 0)
    tiny = explain("RISK_BELOW_MIN_LOT", small, limits, now=now, entry=D("2000"),
                   stop=D("1980"), risk_reward=D(2))  # fmt: skip
    assert "0.5% of 100.00 is 0.50" in tiny and "(20.00)" in tiny


async def test_risk_budget_shows_the_lot_rounding(service, sessions) -> None:  # type: ignore[no-untyped-def]
    data = execution_to_dict(await opened(service, sessions))
    # 0.5 % of 10 000 = 50; 0.09 lot × 5.30 × 100 = 47.70 (0.0943 rounded down)
    assert data["risk_budget"] == 50.0 and data["risk_amount"] == 47.7


def test_min_rr_refusal_gives_the_levels_that_pass() -> None:
    # This morning's sell: 4088 as the final target was refused at 1.45 < 1.5.
    got = mcp_server._min_rr_refusal("SELL", 4131.54, 4153, [4112, 4088], 1.45, 1.5)
    assert got["code"] == "RISK_MIN_RR"
    assert got["needed"] == {
        "single_target": 4099.35,
        "stop_for_these_targets": 4152.57,
        "final_target_keeping_tp1": 4086.7,
    }
    assert "move the final target to 4086.7 or below" in got["message"]


async def test_a_missing_result_is_asked_for_again(service, sessions, broker, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.execution import monitor as monitor_module

    e = await opened(service, sessions)
    real = broker.realized_pnl
    lagging = {"on": True}

    async def history(ticket: str):  # type: ignore[no-untyped-def]
        return None if lagging["on"] else await real(ticket)

    monkeypatch.setattr(broker, "realized_pnl", history)
    monkeypatch.setattr(monitor_module, "PNL_RETRY", timedelta(0))
    broker.set_price(1994.0)  # the broker's stop closes it; its deal is not in the history yet
    monitor = Monitor(service)
    assert (await monitor.run_once())["closed"] == 1
    assert (await get(sessions, Execution, e.signal_id)).pnl is None
    lagging["on"] = False
    assert (await monitor.run_once())["settled"] == 1
    assert (await get(sessions, Execution, e.signal_id)).pnl < 0
