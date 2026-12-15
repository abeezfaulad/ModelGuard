from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Mapping


@dataclass(frozen=True)
class MetricConstraint:
    minimum: float | None = None
    maximum: float | None = None
    higher_is_better: bool = True
    max_regression: float = 0.0

    def __post_init__(self) -> None:
        if type(self.higher_is_better) is not bool:
            raise ValueError("higher_is_better must be a boolean")
        for name, value in (
            ("minimum", self.minimum),
            ("maximum", self.maximum),
            ("max_regression", self.max_regression),
        ):
            if value is None and name != "max_regression":
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        if self.max_regression < 0:
            raise ValueError("max_regression must be non-negative")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum exceeds maximum")


@dataclass(frozen=True)
class ValidationResult:
    status: str
    reasons: tuple[str, ...]
    comparisons: Mapping[str, Mapping[str, float]]


def validate_candidate(
    incumbent: Mapping[str, float],
    candidate: Mapping[str, float],
    constraints: Mapping[str, MetricConstraint],
    *,
    candidate_sample_size: int,
    minimum_sample_size: int,
) -> ValidationResult:
    """Evaluate candidate eligibility only; never deploys a candidate."""
    if (
        not isinstance(candidate_sample_size, int)
        or isinstance(candidate_sample_size, bool)
        or not isinstance(minimum_sample_size, int)
        or isinstance(minimum_sample_size, bool)
        or minimum_sample_size < 1
        or candidate_sample_size < 0
    ):
        raise ValueError("sample sizes must be integers with minimum >= 1 and candidate >= 0")
    if candidate_sample_size < minimum_sample_size:
        return ValidationResult("inconclusive", ("insufficient_validation_samples",), {})
    reasons: list[str] = []
    comparisons: dict[str, dict[str, float]] = {}
    for name, rule in constraints.items():
        limits = (rule.minimum, rule.maximum, rule.max_regression)
        if any(value is not None and not isfinite(value) for value in limits):
            raise ValueError(f"non-finite constraint for metric: {name}")
        if rule.max_regression < 0:
            raise ValueError("max_regression must be non-negative")
        if rule.minimum is not None and rule.maximum is not None and rule.minimum > rule.maximum:
            raise ValueError(f"minimum exceeds maximum for metric: {name}")
        if name not in candidate or name not in incumbent:
            return ValidationResult("inconclusive", (f"missing_metric:{name}",), comparisons)
        raw_old, raw_new = incumbent[name], candidate[name]
        if (
            isinstance(raw_old, bool) or not isinstance(raw_old, (int, float))
            or isinstance(raw_new, bool) or not isinstance(raw_new, (int, float))
        ):
            return ValidationResult("inconclusive", (f"invalid_metric:{name}",), comparisons)
        old, new = float(raw_old), float(raw_new)
        if not isfinite(old) or not isfinite(new):
            return ValidationResult("inconclusive", (f"non_finite_metric:{name}",), comparisons)
        change = new - old if rule.higher_is_better else old - new
        comparisons[name] = {
            "incumbent": old, "candidate": new, "directional_change": change
        }
        if rule.minimum is not None and new < rule.minimum:
            reasons.append(f"minimum_not_met:{name}")
        if rule.maximum is not None and new > rule.maximum:
            reasons.append(f"maximum_exceeded:{name}")
        if change < -rule.max_regression:
            reasons.append(f"regression_tolerance_exceeded:{name}")
    return ValidationResult("rejected" if reasons else "approved", tuple(reasons), comparisons)
