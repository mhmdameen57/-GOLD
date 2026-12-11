"""The five agents: what each one is asked and the JSON it must answer with.

Four analysts look at one approved signal from their own angle, each with its own facts and its
own model and key, and do not see each other. The judge then reads their four reports and
decides. Every analyst writes its checks BEFORE its verdict (`analysis` is the first key), and
scores how much its angle supports THIS trade, from -1 (against) to +1 (for).

What the agents cannot do: change the direction, the entry, the stop or the targets, or lift a
filter or a risk limit. The committee only sees signals that already passed every filter and
risk check, and its only power (in gate mode) is to veto one.
"""

from typing import Any, Final

ANALYSTS: Final = ("regime", "news", "setup", "risk")
STAGES: Final = (*ANALYSTS, "judge")

_COMMON = (
    "You are one analyst in a committee reviewing a single proposed trade on gold (XAU/USD). "
    "A rule-based strategy produced it and it already passed every filter (news window, spread, "
    "session) and every risk limit. You see only the facts for your own angle. Be calibrated: "
    "most setups are neither great nor terrible, so most scores should sit between -0.5 and "
    "+0.5; use the ends only for clear evidence in the facts. Never invent data that is not in "
    "the facts. Write `analysis` first (short English lines), then the verdict fields. "
    "`summary_ar` is one short Arabic sentence for the trader."
)

SYSTEMS: Final[dict[str, str]] = {
    "regime": (
        f"{_COMMON}\n\nYour angle: MARKET REGIME. From the trend and structure on several "
        "timeframes, volatility (atr_regime = ATR14 / ATR100; above 1.3 is expanding, below 0.8 "
        "quiet) and the session, classify the regime and judge whether the strategy's style "
        "(`strategy_style`) fits it: breakouts and trend styles want trending or expanding "
        "markets; bounces and reversals want ranges; everything suffers in a dead quiet market "
        "and right after a violent spike. Score: does the regime favour this trade's direction "
        "and style?"
    ),
    "news": (
        f"{_COMMON}\n\nYour angle: NEWS AND MACRO. From the coming and recent economic events "
        "(actual vs forecast), recent headlines with their sentiment, the US dollar and real "
        "yield readings, judge the event risk for the next few hours and the fundamental bias "
        "for gold. Gold usually falls on a stronger dollar and higher real yields, and rises on "
        "risk-off news, but the relation is noisy intraday. A high-impact US release (CPI, NFP, "
        "FOMC, PCE) within the trade's expected holding time is the main danger. Note: in our "
        "own tests the macro score had no measurable effect on signal results, so do not let a "
        "small macro reading dominate. Score: do events and news support this trade now?"
    ),
    "setup": (
        f"{_COMMON}\n\nYour angle: THE SETUP ITSELF. Check the entry, stop and targets against "
        "the chart facts: is the stop behind real structure (a swing or a zone) and at a sane "
        "distance in ATR; how much room is there to the nearest zone against the trade "
        "(`room_to_opposing_zone_atr`, null = none in view) compared with the distance to "
        "target 1; do momentum (last candles, RSI, EMA distances) and the higher-timeframe "
        "trend agree with the direction; is the reward/risk real after the spread? Score: how "
        "good is this setup as drawn?"
    ),
    "risk": (
        f"{_COMMON}\n\nYour angle: RISK CONTEXT. The hard limits already passed; judge what "
        "they do not cover: positions already open in the same direction (stacked exposure), "
        "how much of today's loss limit is used, the recent results of this strategy and of "
        "the account (a losing streak can mean the market changed), the spread now, and the "
        "time left in the session. Score: is it a reasonable moment to add this risk? "
        "`size` is your suggestion only (full, half or none); it is recorded, not applied."
    ),
    "judge": (
        "You are the judge of a committee reviewing one proposed trade on gold (XAU/USD). A "
        "rule-based strategy produced it, it passed every filter and risk limit, and four "
        "analysts reported on it: regime, news, setup and risk (a report may be missing when "
        "its agent was unavailable). First write the strongest case AGAINST the trade, then "
        "the strongest case FOR it, citing the reports. Then decide: `enter` keeps the trade, "
        "`skip` vetoes it. Skip only for a concrete, serious problem named in the reports (an "
        "imminent high-impact event, a setup that is broken as drawn, a regime that clearly "
        "contradicts the style, stacked same-direction risk), not for vague doubt: the "
        "strategy's own edge is measured over many trades, and every unnecessary skip costs "
        "that edge. `confidence` is your probability that target 1 is reached before the "
        "stop. `summary_ar`: two short Arabic sentences for the trader explaining the verdict."
    ),
}

_ANALYSIS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "3 to 6 short check lines, written before the verdict",
}
_SCORE = {"type": "number", "minimum": -1, "maximum": 1}
_SUMMARY = {"type": "string", "description": "one short Arabic sentence"}


def _analyst(extra: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "analysis": _ANALYSIS,
            **extra,
            "score": _SCORE,
            "flags": {"type": "array", "items": {"type": "string"}},
            "summary_ar": _SUMMARY,
        },
        "required": ["analysis", *required, "score", "summary_ar"],
    }


SCHEMAS: Final[dict[str, dict[str, Any]]] = {
    "regime": _analyst(
        {
            "regime": {
                "type": "string",
                "enum": ["trending_up", "trending_down", "ranging", "volatile", "quiet"],
            },
            "style_fit": {"type": "string", "enum": ["good", "neutral", "poor"]},
        },
        ["regime", "style_fit"],
    ),
    "news": _analyst(
        {
            "event_risk": {"type": "string", "enum": ["low", "medium", "high"]},
            "gold_bias": {"type": "string", "enum": ["bullish", "bearish", "neutral"]},
        },
        ["event_risk", "gold_bias"],
    ),
    "setup": _analyst(
        {"quality": {"type": "string", "enum": ["strong", "acceptable", "weak"]}},
        ["quality"],
    ),
    "risk": _analyst(
        {
            "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
            "size": {"type": "string", "enum": ["full", "half", "none"]},
        },
        ["risk_level", "size"],
    ),
    "judge": {
        "type": "object",
        "properties": {
            "case_against": {"type": "array", "items": {"type": "string"}},
            "case_for": {"type": "array", "items": {"type": "string"}},
            "decision": {"type": "string", "enum": ["enter", "skip"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "summary_ar": {"type": "string", "description": "two short Arabic sentences"},
        },
        "required": ["case_against", "case_for", "decision", "confidence", "summary_ar"],
    },
}

MAX_TOKENS: Final[dict[str, int]] = {
    "regime": 700,
    "news": 800,
    "setup": 800,
    "risk": 700,
    "judge": 1000,
}

# What the analysts' enums may hold; anything else in an answer is dropped as noise.
ENUMS: Final[dict[str, dict[str, tuple[str, ...]]]] = {
    stage: {
        key: tuple(spec["enum"])
        for key, spec in SCHEMAS[stage]["properties"].items()
        if isinstance(spec, dict) and "enum" in spec
    }
    for stage in STAGES
}


def clean(stage: str, answer: dict[str, Any]) -> dict[str, Any]:
    """Keep the schema's keys, clamp numbers, drop unknown enum values. Models (free tiers
    above all) sometimes return a score of 3 or a regime that is not in the list."""
    props = SCHEMAS[stage]["properties"]
    out: dict[str, Any] = {}
    for key, spec in props.items():
        if key not in answer:
            continue
        value = answer[key]
        if spec.get("type") == "number":
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            value = min(max(value, spec.get("minimum", value)), spec.get("maximum", value))
        elif spec.get("type") == "array":
            value = [str(v)[:300] for v in value][:8] if isinstance(value, list) else []
        elif "enum" in spec:
            if value not in spec["enum"]:
                continue
        else:
            value = str(value)[:600]
        out[key] = value
    return out


__all__ = ["ANALYSTS", "ENUMS", "MAX_TOKENS", "SCHEMAS", "STAGES", "SYSTEMS", "clean"]
