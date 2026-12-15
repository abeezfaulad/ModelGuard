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


def evaluate_signals(signals: Sequence[Signal]) -> Decision:
    """Classify supplied signals and recommend investigation, never lifecycle execution.

    Retraining authorization belongs to a separate policy-controlled orchestrator
    that can verify persisted evidence, sample sufficiency, approval and audit state.
    """
    if not signals:
        return Decision("insufficient_evidence", (), ("no_signals",))

    allowed = {"healthy", "warning", "degraded", "unknown"}
    invalid = tuple(signal.name for signal in signals if signal.status not in allowed)
    if invalid:
        raise ValueError(f"unsupported signal status for: {', '.join(invalid)}")

    unknown = tuple(signal.name for signal in signals if signal.status == "unknown")
    degraded = tuple(signal.name for signal in signals if signal.status == "degraded")
    warnings = tuple(signal.name for signal in signals if signal.status == "warning")

    if degraded:
        return Decision(
            "open_investigation",
            tuple(f"degraded:{name}" for name in degraded),
            unknown,
        )
    if warnings:
        return Decision(
            "open_investigation",
            tuple(f"warning:{name}" for name in warnings),
            unknown,
        )
    if unknown:
        return Decision("insufficient_evidence", (), unknown)
    return Decision("continue_monitoring", (), ())
