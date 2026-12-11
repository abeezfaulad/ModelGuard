from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class Signal:
    name: str
    status: str
    evidence: str


@dataclass(frozen=True)
class Decision:
    action: str
    reasons: tuple[str, ...]
    unknown_signals: tuple[str, ...]


def evaluate_signals(
    signals: Sequence[Signal], *, retraining_enabled: bool = False
) -> Decision:
    """Drift warnings never authorize retraining; unknown states stay explicit."""
    if not signals:
        return Decision("insufficient_evidence", (), ("no_signals",))
    allowed = {"healthy", "warning", "degraded", "unknown"}
    invalid = tuple(s.name for s in signals if s.status not in allowed)
    if invalid:
        raise ValueError(f"unsupported signal status for: {', '.join(invalid)}")
    unknown = tuple(s.name for s in signals if s.status == "unknown")
    degraded = tuple(s.name for s in signals if s.status == "degraded")
    warnings = tuple(s.name for s in signals if s.status == "warning")
    if degraded:
        action = "create_retraining_job" if retraining_enabled else "open_investigation"
        return Decision(action, tuple(f"degraded:{n}" for n in degraded), unknown)
    if warnings:
        return Decision("open_investigation", tuple(f"warning:{n}" for n in warnings), unknown)
    if unknown:
        return Decision("insufficient_evidence", (), unknown)
    return Decision("continue_monitoring", (), ())
