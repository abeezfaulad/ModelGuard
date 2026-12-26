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
                raise ValueError(f"invalid constraint: {name} must be a finite number")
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
    baseline_sample_size: int | None = None,
) -> ValidationResult:
    """Evaluate candidate eligibility only; never deploys a candidate."""
    if (
        type(minimum_sample_size) is not int or type(candidate_sample_size) is not int
        or minimum_sample_size < 1 or candidate_sample_size < 0
    ):
        raise ValueError("invalid sample sizes")
    if baseline_sample_size is None:
        return ValidationResult("inconclusive", ("baseline_sample_size_missing_or_invalid",), {})
    if type(baseline_sample_size) is not int or baseline_sample_size < 0:
        raise ValueError("invalid sample sizes")
    if baseline_sample_size < minimum_sample_size:
        return ValidationResult("inconclusive", ("insufficient_incumbent_validation_samples",), {})
    if candidate_sample_size < minimum_sample_size:
        return ValidationResult("inconclusive", ("insufficient_candidate_validation_samples",), {})
    if not constraints:
        return ValidationResult("inconclusive", ("no_metric_constraints_configured",), {})
    reasons: list[str] = []
    comparisons: dict[str, dict[str, float]] = {}
    for name, rule in constraints.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(rule, MetricConstraint):
            raise ValueError("each metric requires a named MetricConstraint")
        limits = (rule.minimum, rule.maximum, rule.max_regression)
        if any(
            value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
                or not isfinite(value)
            )
            for value in limits
        ):
            raise ValueError(f"invalid constraint for metric: {name}")
        if type(rule.higher_is_better) is not bool:
            raise ValueError(f"higher_is_better must be a boolean for metric: {name}")
        if rule.max_regression < 0:
            raise ValueError("max_regression must be non-negative")
        if rule.minimum is not None and rule.maximum is not None and rule.minimum > rule.maximum:
            raise ValueError(f"minimum exceeds maximum for metric: {name}")
        if name not in candidate or name not in incumbent:
            return ValidationResult("inconclusive", (f"missing_metric:{name}",), comparisons)
        old_value, new_value = incumbent[name], candidate[name]
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            for value in (old_value, new_value)
        ):
            return ValidationResult("inconclusive", (f"invalid_metric_value:{name}",), comparisons)
        try:
            old, new = float(old_value), float(new_value)
        except (OverflowError, TypeError, ValueError):
            return ValidationResult("inconclusive", (f"non_finite_metric:{name}",), comparisons)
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
