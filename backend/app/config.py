from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET_KEY = "dev-only-insecure-secret-change-me-0000"  # noqa: S105 — refused in production
# Most of the equity the minimum-lot opt-in may risk on one trade: above the 2 % the risk
# settings allow, as that opt-in intends, but never a fraction of the account (E9).
MIN_LOT_RISK_CAP = 3.0


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://gold:change-me@localhost:5432/gold"
    redis_url: str = "redis://127.0.0.1:6379/0"  # not localhost: ::1 first on Windows

    # Timeout for each dependency probe in /health.
    health_timeout_seconds: float = 2.0

    # Market data (P1)
    symbol: str = "XAUUSD"
    fred_api_key: str = ""
    news_feeds: list[str] = []  # empty → app.data.sources.news.DEFAULT_FEEDS

    # Telegram (P3-T11). Create a bot with @BotFather; without a token the bot service idles.
    telegram_bot_token: str = ""
    telegram_bot_username: str = ""  # for deep links t.me/<username>?start=<token>
    telegram_admin_chat_ids: list[int] = []  # also receive system alerts

    # Public sign-up (POST /auth/register). Off: accounts come from `python -m app.users
    # create-admin` and the admin page. A sign-up is always a plain user, never an admin.
    registration_enabled: bool = False

    # AI layer (P6). Without a provider every AI feature falls back to its non-AI version.
    # Provider "auto": Anthropic when ANTHROPIC_API_KEY is set, else any OpenAI-compatible server
    # when AI_BASE_URL is set (Groq, OpenRouter, Gemini, Together, DeepSeek, local Ollama…).
    ai_provider: Literal["auto", "anthropic", "openai", "none"] = "auto"
    anthropic_api_key: str = ""
    ai_base_url: str = ""  # e.g. https://api.groq.com/openai/v1 or http://localhost:11434/v1
    ai_api_key: str = ""  # the OpenAI-compatible provider's key (empty for a local server)
    ai_model_fast: str = ""  # classification, trade review (e.g. llama-3.1-8b-instant)
    ai_model_smart: str = ""  # Arabic writing (e.g. llama-3.3-70b-versatile); defaults to fast
    # Comma-separated models tried in order when the tier's model fails (503 overload, timeout):
    # free tiers overload one model at a time, so a second model often still answers.
    ai_model_fallback: str = ""
    ai_price_in_usd: float = 0.0  # per million tokens, for the budget (0 on free tiers)
    ai_price_out_usd: float = 0.0
    ai_max_calls_per_day: int = 2000  # free tiers are rate limited; stops non-essential calls
    # Thinking models spend the token budget on reasoning and may return empty text; "none" or
    # "low" keeps answers fast and cheap (sent as OpenAI `reasoning_effort` when set).
    ai_reasoning_effort: str = ""
    ai_monthly_budget_usd: float = 10.0  # non-essential calls stop when this month's cost hits it
    ai_timeout_seconds: float = 30.0
    # The whole answer of a decision taken on a bar close (entry review, open-trade check):
    # retries and fallback models included. The engine waits for it, and the signal's entry is
    # that bar's close: a late answer is no answer (no trade / hold).
    ai_decision_deadline_seconds: float = Field(default=20.0, gt=0, le=120)
    ai_sentiment_enabled: bool = True
    ai_explain_enabled: bool = True
    # The model re-checks open trades of `ai_manage` strategies and may close them
    # (app.ai.trade_manager). False = the trades run on their stop, target and time stop only.
    ai_trade_manage_enabled: bool = True
    # The setup memory (app.ai.memory): the AI sees how similar setups ended before.
    ai_memory_enabled: bool = True
    ai_report_enabled: bool = True  # the AI-written narrative; the data report runs regardless
    # Agents committee (app.ai.agents): five model calls per approved signal — four analysts
    # (regime, news, setup, risk) in parallel, then a judge. Each stage has its own key and
    # model, on any OpenAI-compatible server (default: Gemini's). AGENTS_API_KEY is the key
    # for any stage without its own. Modes: off; shadow = record and measure only (default);
    # gate = a judge "skip" rejects the signal (AGENT_VETO). Gate only after shadow has shown
    # an edge: `python -m app.ai.agents.report`.
    agents_mode: Literal["off", "shadow", "gate"] = "shadow"
    agents_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    agents_api_key: str = ""
    agent_regime_api_key: str = ""
    agent_news_api_key: str = ""
    agent_setup_api_key: str = ""
    agent_risk_api_key: str = ""
    agent_judge_api_key: str = ""
    agents_model: str = "gemini-flash-lite-latest"  # any stage without its own model
    agent_regime_model: str = ""
    agent_news_model: str = ""
    agent_setup_model: str = ""
    agent_risk_model: str = ""
    agent_judge_model: str = "gemini-flash-latest"
    # Seconds per stage (analysts run together, then the judge). In gate mode the signal waits.
    agents_deadline_seconds: float = Field(default=15.0, gt=0, le=60)
    # Gate mode with no verdict (no key, error, timeout): issue the signal (true) or reject it.
    agents_fail_open: bool = True
    report_hour: int = 7  # daily report, local hour in report_timezone
    report_timezone: str = "Asia/Kuwait"
    # Macro score in signal confidence (±10 %): off until a backtest shows it helps (P6-T05).
    macro_filter_enabled: bool = False

    # MetaTrader 5 live feed (ADR 001, Windows only). Use the read-only *investor* password for
    # prices; the master password is only needed for execution (P5).
    mt5_login: int | None = None
    mt5_password: str = ""
    mt5_server: str = ""
    mt5_path: str = ""  # terminal64.exe; empty = let the package find the running terminal
    mt5_symbol: str = "XAUUSD"  # the broker's name for gold (XAUUSD, GOLD, XAUUSD.m, …)
    # False: attach only to a terminal the user has open, never start one (closing MT5 then
    # pauses prices/execution until it is reopened). True: start the terminal when it is closed.
    mt5_auto_launch: bool = False
    # The broker's server clock when it is fixed all year (e.g. 2 for UTC+2). Empty = the common
    # NY+7 convention (UTC+2 winter / UTC+3 summer). The feed refuses to start on a mismatch.
    mt5_server_utc_offset: float | None = None
    # Linux: the terminal runs under Wine in the `mt5` container and is reached over its RPyC
    # bridge (app.mt5_bridge), e.g. "10.250.77.10:8001" (docker-compose.yml). Empty = the
    # MetaTrader5 package on Windows.
    mt5_bridge: str = ""
    # The bridge's shared secret (M1-T17): the same value for the mt5 container and its clients.
    mt5_bridge_token: str = ""
    # P5 execution: the MASTER password (orders); the investor password above is read-only.
    mt5_trading_password: str = ""
    # The terminal's web desktop in the `mt5` container (KasmVNC), opened from the admin page at
    # /mt5-terminal/ through nginx, which asks the API for the login (app.api.v1.broker). The
    # same MT5_WEB_PASSWORD the container uses; the user name is the container's CUSTOM_USER.
    mt5_web_user: str = "gold"
    mt5_web_password: str = ""
    execution_max_deviation_r: float = 0.3  # max entry drift, as a share of the stop distance
    execution_allow_live: bool = False  # real-money accounts are refused until P7
    # Opt-ins for an account too small for the risk budget, both off by default: trade the
    # minimum lot when its risk stays within this % of equity (0 = refuse, RISK_BELOW_MIN_LOT),
    # and strategies the owner allows to execute automatically before they are proven — on a
    # real account too (normally demo only, or not at all); every other criterion still applies.
    # E9: capped. It was open-ended, so a typo (50 for 0.5) let one trade risk half the account.
    execution_min_lot_max_risk_percent: float = Field(default=0.0, ge=0.0, le=MIN_LOT_RISK_CAP)
    execution_live_unproven: list[str] = []
    # Coordination between strategies (app.risk.exposure): a trade never opens against another
    # open position on the symbol (ours or by hand), and the money at risk on one side stays
    # within this % of the balance (0 = no cap; positions at break-even or better count 0).
    max_direction_risk_percent: float = Field(default=1.0, ge=0.0, le=5.0)
    # Funded (prop-firm) account: the firm's loss limits in account currency, 0 = off. Judged on
    # the broker's numbers, every position on the account included, stopping `prop_buffer_percent`
    # short of each limit (app.risk.prop). The total loss is measured from PROP_INITIAL_BALANCE.
    prop_initial_balance: float = 0.0
    prop_max_daily_loss: float = 0.0
    prop_max_total_loss: float = 0.0
    prop_buffer_percent: float = 20.0
    # Consistency score (best day ÷ net profit) the firm requires for withdrawals, 0 = off; a day
    # may always earn at least prop_consistency_min_day_profit.
    prop_consistency_percent: float = 0.0
    prop_consistency_min_day_profit: float = 0.0
    # Evaluation phase: the profit target (0 = funded, none) and the minimum trading days.
    prop_profit_target: float = 0.0
    prop_min_trading_days: int = 0

    # Authentication (P4-T23). SECRET_KEY signs JWTs and encrypts TOTP secrets; it must be set
    # (>= 32 chars) in production. The development default is public and only for local use.
    secret_key: str = DEV_SECRET_KEY
    access_token_minutes: int = 15
    refresh_token_days: int = 7
    cookie_secure: bool = True  # browsers accept Secure cookies on http://localhost too
    login_max_attempts: int = 5
    login_window_minutes: int = 15

    # Development only: run backtests inside the API process instead of Celery (no Redis needed).
    backtest_inline: bool = False

    # The services are reachable beyond this machine's loopback. Set by the container image (the
    # API listens on 0.0.0.0 there), so a server whose .env forgot APP_ENV=production still
    # refuses the public development SECRET_KEY.
    served_publicly: bool = False

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def can_place_orders(self) -> bool:
        """This machine is set up to send real broker orders (demo or live)."""
        return bool(self.mt5_trading_password) or self.execution_allow_live

    @model_validator(mode="after")
    def _production_secret(self) -> "Settings":
        if not self.secret_key and not self.is_production:  # `SECRET_KEY=` left empty in .env
            self.secret_key = DEV_SECRET_KEY
        weak = len(self.secret_key) < 32 or self.secret_key.startswith("dev-only")
        if self.is_production and weak:
            raise ValueError("SECRET_KEY must be a random value of >= 32 chars in production")
        # The development key is public (it is in the repository): with it anyone who can reach
        # the API can sign a session, a Telegram execute button or decrypt TOTP secrets. A machine
        # that can place orders, or that others can reach, must never run with it, whatever
        # APP_ENV says.
        if weak and self.served_publicly and self.app_env != "test":
            raise ValueError(
                "SECRET_KEY must be a random value of >= 32 chars when the services are reachable "
                "from the network (SERVED_PUBLICLY, set by the container image). Generate one "
                'with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        if weak and self.can_place_orders and self.app_env != "test":
            raise ValueError(
                "SECRET_KEY must be a random value of >= 32 chars on a machine that can place "
                "orders (MT5_TRADING_PASSWORD or EXECUTION_ALLOW_LIVE is set). Generate one with: "
                'python -c "import secrets; print(secrets.token_urlsafe(48))" — changing the key '
                "signs everyone out, and 2FA must be set up again "
                "(python -m app.users reset-password <email> --disable-2fa)."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
