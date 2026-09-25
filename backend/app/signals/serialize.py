"""Signal JSON shared by the API, WebSocket events and Telegram.

Same shape as frontend/mocks/signals.json, so the UI works identically against mock and real data.
"""

from typing import Any

from app.data.types import as_utc
from app.models.signals import Signal


def signal_to_dict(s: Signal) -> dict[str, Any]:
    return {
        "id": str(s.id),
        "created_at": as_utc(s.created_at).isoformat() if s.created_at else None,
        "candle_time": as_utc(s.candle_time).isoformat(),
        "symbol": s.symbol,
        "timeframe": s.timeframe,
        "direction": s.direction,
        "entry_type": s.entry_type,
        "entry": float(s.entry),
        "stop_loss": float(s.stop_loss),
        "take_profits": [float(x) for x in s.take_profits.get("values", [])],
        "risk_reward": float(s.risk_reward),
        "confidence": float(s.confidence),
        "strategy": s.strategy,
        "strategies": [
            {
                "name": v["strategy"],
                "weight": v["weight"],
                "confidence": v["confidence"],
                "direction": v["direction"],
            }
            for v in s.votes.get("items", [])
        ],
        "reasons": s.reasons.get("items", []),
        "macro_score": s.macro_score,
        "explanation": s.explanation,
        "status": s.status,
        "reject_reason": s.reject_reason,
        "valid_until": as_utc(s.valid_until).isoformat(),
        "lots": float(s.lots) if s.lots is not None else None,
        "risk_amount": float(s.risk_amount) if s.risk_amount is not None else None,
        "outcome": s.outcome,
        "result_r": s.result_r,
        "outcome_at": as_utc(s.outcome_at).isoformat() if s.outcome_at else None,
    }
