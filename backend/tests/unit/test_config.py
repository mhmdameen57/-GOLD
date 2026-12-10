import pytest
from pydantic import ValidationError

from app.config import DEV_SECRET_KEY, Settings

STRONG = "x" * 48


def settings(**kw):  # type: ignore[no-untyped-def]
    return Settings(_env_file=None, **kw)  # never the machine's backend/.env


def test_development_falls_back_to_the_dev_key_when_nothing_can_trade() -> None:
    assert settings(app_env="development", secret_key="").secret_key == DEV_SECRET_KEY


@pytest.mark.parametrize(
    "trading",
    [{"mt5_trading_password": "master"}, {"execution_allow_live": True}],
)
@pytest.mark.parametrize("key", ["", DEV_SECRET_KEY, "short"])
def test_a_machine_that_can_place_orders_refuses_a_public_or_weak_key(trading, key) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValidationError, match="can place orders"):
        settings(app_env="development", secret_key=key, **trading)


def test_a_strong_key_lets_the_trading_machine_start() -> None:
    s = settings(app_env="development", secret_key=STRONG, mt5_trading_password="master")
    assert s.can_place_orders and s.secret_key == STRONG


@pytest.mark.parametrize("key", ["", DEV_SECRET_KEY, "short"])
def test_a_publicly_served_deployment_refuses_a_public_or_weak_key(key) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValidationError, match="reachable from the network"):
        settings(app_env="development", secret_key=key, served_publicly=True)


def test_a_publicly_served_deployment_starts_with_a_strong_key() -> None:
    assert settings(app_env="development", secret_key=STRONG, served_publicly=True).served_publicly


def test_production_still_refuses_a_weak_key() -> None:
    with pytest.raises(ValidationError, match="production"):
        settings(app_env="production", secret_key=DEV_SECRET_KEY)
