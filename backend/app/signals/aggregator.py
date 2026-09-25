"""Combine strategy votes on the same closed bar into one decision (P3-T02).

    confidence = Σ(weight · conf · dir) / Σ weight        dir = +1 BUY, −1 SELL

computed over every strategy that voted on this bar. Opposing votes cancel out. The side with
the positive net score wins; its entry/stop/targets come from that side's highest-confidence
vote. A decision is issued only when |confidence| ≥ min_confidence. The macro score (P6) can
shift confidence by at most ±MACRO_MAX_SHIFT.
"""

from dataclasses import dataclass

from app.strategies.base import Direction, Reason, Vote

MACRO_MAX_SHIFT = 0.10


@dataclass(frozen=True)
class WeightedVote:
    strategy: str
    weight: float
    vote: Vote


@dataclass(frozen=True)
class Decision:
    direction: Direction
    confidence: float
    primary: WeightedVote  # the vote whose levels are used
    votes: tuple[WeightedVote, ...]
    reasons: tuple[Reason, ...]
    macro_score: float

    @property
    def vote(self) -> Vote:
        return self.primary.vote


def aggregate(
    votes: list[WeightedVote], min_confidence: float, macro_score: float = 0.0
) -> Decision | None:
    active = [v for v in votes if v.weight > 0]
    total_weight = sum(v.weight for v in active)
    if not active or total_weight <= 0:
        return None

    score = (
        sum(v.weight * v.vote.confidence * (1 if v.vote.direction == "BUY" else -1) for v in active)
        / total_weight
    )
    if score == 0:
        return None
    direction: Direction = "BUY" if score > 0 else "SELL"
    # Macro: positive favours gold (BUY). Clamp its effect.
    macro = max(-1.0, min(1.0, macro_score))
    shift = MACRO_MAX_SHIFT * macro * (1 if direction == "BUY" else -1)
    confidence = round(min(1.0, max(0.0, abs(score) + shift)), 3)
    if confidence < min_confidence:
        return None

    same_side = [v for v in active if v.vote.direction == direction]
    primary = max(same_side, key=lambda v: (v.vote.confidence * v.weight, v.vote.confidence))
    reasons: list[Reason] = []
    for v in sorted(same_side, key=lambda v: -v.vote.confidence * v.weight):
        for r in v.vote.reasons:
            if r not in reasons:
                reasons.append(r)
    return Decision(direction, confidence, primary, tuple(active), tuple(reasons), macro)
