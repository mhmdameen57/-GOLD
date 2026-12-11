"""AI client (P6-T01): any provider, one place for timeouts, retries, cost logging and budgets.

Providers
  anthropic          the official SDK (ANTHROPIC_API_KEY)
  openai-compatible  any server speaking the OpenAI chat API (AI_BASE_URL + AI_API_KEY):
                     Groq, OpenRouter, Google Gemini, Together, Mistral, DeepSeek, or a local
                     Ollama / LM Studio (no key). Free tiers work; prices default to 0.
Two tiers, mapped to concrete models by configuration: "fast" (classification, trade review)
and "smart" (Arabic writing).

Every call — successful or not — writes an `ai_usage` row (feature, model, tokens, cost).
Non-essential calls are refused (AIUnavailableError) when this month's cost reaches
AI_MONTHLY_BUDGET_USD or today's calls reach AI_MAX_CALLS_PER_DAY (free tiers are rate limited);
one `ai.budget_exceeded` alert is published per month. Every AI feature has a non-AI fallback,
so a refusal degrades the output, never breaks it.
"""

import asyncio
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, Protocol

import httpx
import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.events import publish
from app.models.ai import AiUsage

log = structlog.get_logger()

Tier = Literal["fast", "smart"]
HAIKU = "claude-haiku-4-5-20251001"  # Anthropic defaults per tier
SONNET = "claude-sonnet-5"
# USD per million tokens (input, output) for known models, Anthropic list prices as of 2026-11;
# anything else uses the configured AI_PRICE_IN_USD / AI_PRICE_OUT_USD (0 for free tiers).
# Haiku 5.5's price is for prompts up to 100K tokens (our review packets are a few thousand).
PRICES: dict[str, tuple[Decimal, Decimal]] = {
    HAIKU: (Decimal("1"), Decimal("5")),
    "claude-haiku-4-5": (Decimal("1"), Decimal("5")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
    SONNET: (Decimal("2"), Decimal("10")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10")),
    "claude-opus-5-5": (Decimal("4"), Decimal("20")),
}
BUDGET_ALERT_KEY = "ai:budget_alert:{month}"
RETRIES = 3
RETRY_DELAY = 2.0  # seconds, grows per attempt
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})  # free tiers answer these under load


class AIUnavailableError(Exception):
    """No provider, feature off, budget reached, or the API failed: use the fallback."""

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason


@dataclass(frozen=True)
class Completion:
    text: str
    data: dict[str, Any] | None  # structured answer, when a schema was given
    input_tokens: int
    output_tokens: int
    model: str = ""  # the model that answered (set by AIClient; a fallback may have answered)


class Backend(Protocol):
    async def complete(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        max_tokens: int,
        schema: dict[str, Any] | None,
    ) -> Completion: ...


class MessagesAPI(Protocol):
    async def create(self, **kwargs: Any) -> Any: ...


class AnthropicLike(Protocol):
    @property
    def messages(self) -> MessagesAPI: ...


# JSON-schema keywords structured outputs refuse; the callers clamp these values themselves.
UNSUPPORTED_SCHEMA_KEYS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
    }
)


def structured_schema(schema: Any) -> Any:
    """`schema` as structured outputs accept it: unsupported constraints removed and every
    object closed (`additionalProperties: false` is required)."""
    if isinstance(schema, list):
        return [structured_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: structured_schema(v) for k, v in schema.items() if k not in UNSUPPORTED_SCHEMA_KEYS}
    if out.get("type") == "object":
        out["additionalProperties"] = False
    return out


class AnthropicBackend:
    """Structured output through `output_config.format` (JSON outputs): the reply is JSON
    matching the schema. It replaced a forced tool call (`tool_choice: tool`), which Claude
    Opus 5.5, Sonnet 5.5 and Fable 5.1/5.2 refuse with a 400: configuring one of them stopped
    every AI review silently. Needs a model with structured outputs (Haiku 4.5 or later)."""

    def __init__(self, api: AnthropicLike) -> None:
        self.api = api

    async def complete(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        max_tokens: int,
        schema: dict[str, Any] | None,
    ) -> Completion:
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        if schema is not None:
            kwargs["output_config"] = {
                "format": {"type": "json_schema", "schema": structured_schema(schema)}
            }
        response = await self.api.messages.create(**kwargs)
        tokens = _usage(response)
        text = _text(response)
        if not text and getattr(response, "stop_reason", None) == "max_tokens":
            # A thinking model spent the budget before answering: once more with room to answer.
            response = await self.api.messages.create(**{**kwargs, "max_tokens": max_tokens * 4})
            more = _usage(response)
            tokens = (tokens[0] + more[0], tokens[1] + more[1])  # every attempt is paid for
            text = _text(response)
        data = _parse_json(text) if schema is not None else None
        return Completion(text, data, tokens[0], tokens[1])


def _text(response: Any) -> str:
    """The text blocks of a Messages response (thinking blocks are skipped)."""
    return "".join(
        getattr(b, "text", "") for b in response.content if getattr(b, "type", None) == "text"
    ).strip()


def _usage(response: Any) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    return (
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
    )


class OpenAICompatibleBackend:
    """POST {base_url}/chat/completions. JSON mode when the server supports it; the schema is
    also given in the system prompt and the reply is parsed leniently (fenced JSON is fine)."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        api_key: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.http, self.base_url, self.api_key = http, base_url.rstrip("/"), api_key
        self.extra = extra or {}  # e.g. {"reasoning_effort": "low"} for thinking models

    async def _post(self, body: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        """429/503 and dropped connections are retried with backoff, then given up on."""
        url = f"{self.base_url}/chat/completions"
        for attempt in range(RETRIES):
            try:
                r = await self.http.post(url, json=body, headers=headers)
            except httpx.TransportError:
                await asyncio.sleep(RETRY_DELAY * (attempt + 1))
                continue
            if r.status_code not in RETRY_STATUS:
                return r
            await asyncio.sleep(RETRY_DELAY * (attempt + 1))
        return await self.http.post(url, json=body, headers=headers)

    async def complete(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        max_tokens: int,
        schema: dict[str, Any] | None,
    ) -> Completion:
        if schema is not None:
            system = (
                f"{system}\n\nAnswer with a single JSON object only, no prose, matching this "
                f"JSON schema:\n{json.dumps(schema)}"
            )
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            **self.extra,
        }
        if schema is not None:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        r = await self._post(body, headers)
        if r.status_code == 400 and schema is not None and "response_format" in r.text:
            body.pop("response_format")  # server without JSON mode: rely on the prompt
            r = await self._post(body, headers)
        _raise_for_status(r)
        payload = r.json()
        choice = payload["choices"][0]
        text = str(choice["message"].get("content") or "").strip()
        usage = payload.get("usage") or {}
        if not text and choice.get("finish_reason") == "length":
            # A thinking model used the whole budget on reasoning: once more with room to answer.
            body["max_tokens"] = max_tokens * 4
            text = await self._again(body, headers, usage)
        data = _parse_json(text) if schema is not None else None
        if schema is not None and data is None:
            # Broken JSON (Gemini Flash Lite: a third of trade reviews on 2026-10-07, e.g.
            # `"reasoning": [...] + []}`) is a sampling accident: asking again usually fixes it.
            text = await self._again(body, headers, usage)
            data = _parse_json(text)
        return Completion(
            text,
            data,
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
        )

    async def _again(
        self, body: dict[str, Any], headers: dict[str, str], usage: dict[str, Any]
    ) -> str:
        """One more request; its tokens are added to `usage` (every attempt is paid for)."""
        r = await self._post(body, headers)
        _raise_for_status(r)
        payload = r.json()
        for k in ("prompt_tokens", "completion_tokens"):
            usage[k] = int(usage.get(k) or 0) + int((payload.get("usage") or {}).get(k) or 0)
        return str(payload["choices"][0]["message"].get("content") or "").strip()


def _raise_for_status(r: httpx.Response) -> None:
    """raise_for_status with the provider's message: a bare "400 Bad Request" hid
    "User location is not supported" (Gemini without the VPN) for hours."""
    if r.is_error:
        detail = " ".join(r.text.split())[:300]
        raise httpx.HTTPStatusError(
            f"{r.status_code} {r.reason_phrase}: {detail}", request=r.request, response=r
        )


def _parse_json(text: str) -> dict[str, Any] | None:
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        candidates.insert(0, fenced.group(1))
    brace = re.search(r"\{.*\}", text, re.S)
    if brace:
        candidates.append(brace.group(0))
    for c in candidates:
        try:
            value = json.loads(c)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    start = text.find("{")
    if start >= 0:  # a complete object followed by junk, e.g. a stray "}" or "\r}"
        try:
            value, _ = json.JSONDecoder().raw_decode(text, start)
        except ValueError:
            return None
        if isinstance(value, dict):
            return value
    return None


def resolve_provider(s: Any) -> str:
    """ "auto" → anthropic when its key is set, else an OpenAI-compatible server when
    AI_BASE_URL is set, else none."""
    if s.ai_provider != "auto":
        return str(s.ai_provider)
    return "anthropic" if s.anthropic_api_key else "openai" if s.ai_base_url else "none"


def cost_of(
    model: str,
    input_tokens: int,
    output_tokens: int,
    prices: tuple[Decimal, Decimal] | None = None,
) -> Decimal:
    price_in, price_out = PRICES.get(model) or prices or (Decimal(0), Decimal(0))
    return (price_in * input_tokens + price_out * output_tokens) / Decimal(1_000_000)


def month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def month_cost(session: AsyncSession, now: datetime) -> Decimal:
    total = await session.scalar(
        select(func.coalesce(func.sum(AiUsage.cost_usd), 0)).where(
            AiUsage.created_at >= month_start(now)
        )
    )
    return Decimal(str(total or 0))


async def calls_today(session: AsyncSession, now: datetime) -> int:
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(await session.scalar(select(func.count()).where(AiUsage.created_at >= day)) or 0)


@dataclass
class AIClient:
    sessions: async_sessionmaker[AsyncSession]
    redis: Redis
    api: Any  # AnthropicLike | Backend | None (None = no provider configured)
    monthly_budget_usd: float = 10.0
    models: dict[str, str] = field(default_factory=lambda: {"fast": HAIKU, "smart": SONNET})
    prices: tuple[Decimal, Decimal] = (Decimal(0), Decimal(0))
    max_calls_per_day: int = 2000
    provider: str = "anthropic"
    fallbacks: tuple[str, ...] = ()  # models tried in order when the tier's model fails

    @classmethod
    def from_settings(cls, sessions: async_sessionmaker[AsyncSession], redis: Redis) -> "AIClient":
        from app.config import get_settings

        s = get_settings()
        provider = resolve_provider(s)
        api: Any = None
        models = {"fast": HAIKU, "smart": SONNET}
        if provider == "anthropic" and s.anthropic_api_key:
            from anthropic import AsyncAnthropic

            api = AsyncAnthropic(
                api_key=s.anthropic_api_key, timeout=s.ai_timeout_seconds, max_retries=2
            )
            models = {"fast": s.ai_model_fast or HAIKU, "smart": s.ai_model_smart or SONNET}
        elif provider == "openai" and s.ai_base_url:
            api = OpenAICompatibleBackend(
                httpx.AsyncClient(timeout=s.ai_timeout_seconds),
                s.ai_base_url,
                s.ai_api_key,
                {"reasoning_effort": s.ai_reasoning_effort} if s.ai_reasoning_effort else None,
            )
            fast = s.ai_model_fast or "llama-3.1-8b-instant"
            models = {"fast": fast, "smart": s.ai_model_smart or fast}
        else:
            provider = "none"
        return cls(
            sessions,
            redis,
            api,
            s.ai_monthly_budget_usd,
            models,
            (Decimal(str(s.ai_price_in_usd)), Decimal(str(s.ai_price_out_usd))),
            s.ai_max_calls_per_day,
            provider,
            tuple(m.strip() for m in s.ai_model_fallback.split(",") if m.strip()),
        )

    @property
    def available(self) -> bool:
        return self.api is not None

    def model_for(self, tier: str) -> str:
        return self.models.get(tier, self.models["fast"])

    def _backend(self) -> Backend:
        if hasattr(self.api, "complete"):
            return self.api  # type: ignore[no-any-return]
        return AnthropicBackend(self.api)

    async def _check_budget(self, essential: bool) -> None:
        if self.api is None:
            raise AIUnavailableError("no_key", "no AI provider configured")
        if essential:
            return
        now = datetime.now(UTC)
        async with self.sessions() as s:
            spent = await month_cost(s, now)
            calls = await calls_today(s, now)
        if calls >= self.max_calls_per_day:
            raise AIUnavailableError("daily_cap", f"{calls} calls today")
        if spent >= Decimal(str(self.monthly_budget_usd)):
            key = BUDGET_ALERT_KEY.format(month=now.strftime("%Y-%m"))
            try:
                first = await self.redis.set(key, "1", nx=True, ex=40 * 86400)
                if first:
                    await publish(
                        self.redis,
                        "system",
                        "ai.budget_exceeded",
                        {"spent": float(spent), "budget": self.monthly_budget_usd},
                    )
            except RedisError:
                pass
            raise AIUnavailableError("budget", f"${spent:.2f} of ${self.monthly_budget_usd}")

    async def _log(
        self, feature: str, model: str, tokens: tuple[int, int], ok: bool, error: str | None
    ) -> None:
        async with self.sessions() as s:
            s.add(
                AiUsage(
                    feature=feature,
                    model=model,
                    input_tokens=tokens[0],
                    output_tokens=tokens[1],
                    cost_usd=cost_of(model, tokens[0], tokens[1], self.prices),
                    ok=ok,
                    error=error,
                )
            )
            await s.commit()

    async def _complete(
        self,
        feature: str,
        tier: str,
        system: str,
        prompt: str,
        max_tokens: int,
        schema: dict[str, Any] | None,
        essential: bool,
        deadline: float | None = None,
    ) -> Completion:
        """`deadline`: seconds for the whole answer — every retry, fallback model and repair
        included (None = no limit). Past it the call is abandoned and logged as failed."""
        await self._check_budget(essential)
        primary = self.model_for(tier)
        models = [primary, *(m for m in self.fallbacks if m != primary)]
        model = primary
        try:
            async with asyncio.timeout(deadline):
                for i, model in enumerate(models):
                    try:
                        out = await self._backend().complete(
                            model=model,
                            system=system,
                            prompt=prompt,
                            max_tokens=max_tokens,
                            schema=schema,
                        )
                    except Exception as exc:  # SDK/HTTP errors after their retries, network
                        error = f"{type(exc).__name__}: {exc}"
                        await self._log(feature, model, (0, 0), False, error)
                        log.warning("ai_call_failed", feature=feature, model=model, error=str(exc))
                        if i == len(models) - 1:
                            raise AIUnavailableError("api_error", str(exc)) from exc
                        continue
                    tokens = (out.input_tokens, out.output_tokens)
                    await self._log(feature, model, tokens, True, None)
                    return replace(out, model=model)
        except TimeoutError as exc:
            await self._log(feature, model, (0, 0), False, f"deadline: {deadline}s")
            log.warning("ai_call_deadline", feature=feature, model=model, deadline=deadline)
            raise AIUnavailableError("timeout", f"no answer within {deadline}s") from exc
        raise AssertionError("unreachable: models is never empty")  # pragma: no cover

    async def structured(
        self,
        *,
        feature: str,
        system: str,
        prompt: str,
        schema: dict[str, Any],
        tier: str = "fast",
        max_tokens: int = 2000,
        essential: bool = False,
    ) -> dict[str, Any]:
        """JSON matching `schema` (the model is asked for it; callers still validate values)."""
        return (
            await self.structured_with_model(
                feature=feature,
                system=system,
                prompt=prompt,
                schema=schema,
                tier=tier,
                max_tokens=max_tokens,
                essential=essential,
            )
        )[0]

    async def structured_with_model(
        self,
        *,
        feature: str,
        system: str,
        prompt: str,
        schema: dict[str, Any],
        tier: str = "fast",
        max_tokens: int = 2000,
        essential: bool = False,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any], str]:
        """`structured`, plus the name of the model that answered (for decision records).
        `deadline`: seconds for the whole answer, retries and fallbacks included."""
        out = await self._complete(
            feature, tier, system, prompt, max_tokens, schema, essential, deadline
        )
        if out.data is None:
            raise AIUnavailableError("bad_output", "no JSON in the answer")
        return out.data, out.model

    async def text(
        self,
        *,
        feature: str,
        system: str,
        prompt: str,
        tier: str = "smart",
        max_tokens: int = 800,
        essential: bool = False,
    ) -> str:
        out = await self._complete(feature, tier, system, prompt, max_tokens, None, essential)
        if not out.text:
            raise AIUnavailableError("bad_output", "empty text")
        return out.text


ClaudeClient = AIClient  # the P6-T01 name; kept for callers written against it


async def usage_summary(session: AsyncSession, now: datetime, budget: float) -> dict[str, Any]:
    """This month's AI cost for the admin page."""
    start = month_start(now)
    rows = (
        await session.execute(
            select(
                AiUsage.feature,
                func.count(),
                func.coalesce(func.sum(AiUsage.cost_usd), 0),
                func.sum(case((AiUsage.ok.is_(False), 1), else_=0)),
            )
            .where(AiUsage.created_at >= start)
            .group_by(AiUsage.feature)
        )
    ).all()
    by_feature = {
        f: {"calls": int(n), "cost": round(float(c), 4), "failed": int(e or 0)}
        for f, n, c, e in rows
    }
    total = sum(v["cost"] for v in by_feature.values())
    return {
        "month": start.strftime("%Y-%m"),
        "monthly_cost": round(total, 4),
        "budget": budget,
        "calls_today": await calls_today(session, now),
        "by_feature": by_feature,
        "since": (now - timedelta(days=0)).isoformat(),
    }
