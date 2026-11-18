"""Signal state machine (P3-T01) — mirrors WORKFLOW.md §6. Any other transition is a bug."""

from typing import Final

TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "candidate": frozenset({"rejected", "active"}),
    "active": frozenset({"expired", "cancelled", "executed"}),
    # cancelled: a LIMIT/STOP order resting at the broker removed before it filled
    "executed": frozenset({"open", "failed", "cancelled"}),
    "open": frozenset({"partially_closed", "closed"}),
    "partially_closed": frozenset({"closed"}),
    "rejected": frozenset(),
    "expired": frozenset(),
    "cancelled": frozenset(),
    "failed": frozenset(),
    "closed": frozenset(),
}
TERMINAL: Final = frozenset(s for s, nxt in TRANSITIONS.items() if not nxt)


class InvalidTransitionError(ValueError):
    def __init__(self, current: str, target: str) -> None:
        super().__init__(f"signal cannot go from {current!r} to {target!r}")
        self.current, self.target = current, target


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, frozenset())


def check_transition(current: str, target: str) -> None:
    if not can_transition(current, target):
        raise InvalidTransitionError(current, target)
