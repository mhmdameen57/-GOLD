from functools import lru_cache
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET_KEY = "dev-only-insecure-secret-change-me-0000"  # noqa: S105 — refused in production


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
    ai_sentiment_enabled: bool = True
    ai_explain_enabled: bool = True
    ai_report_enabled: bool = True  # the AI-written narrative; the data report runs regardless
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
    # P5 execution: the MASTER password (orders); the investor password above is read-only.
    mt5_trading_password: str = ""
    execution_max_deviation_r: float = 0.3  # max entry drift, as a share of the stop distance
    execution_allow_live: bool = False  # real-money accounts are refused until P7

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

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @model_validator(mode="after")
    def _production_secret(self) -> "Settings":
        if not self.secret_key and not self.is_production:  # `SECRET_KEY=` left empty in .env
            self.secret_key = DEV_SECRET_KEY
        if self.is_production and (
            len(self.secret_key) < 32 or self.secret_key.startswith("dev-only")
        ):
            raise ValueError("SECRET_KEY must be a random value of >= 32 chars in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
