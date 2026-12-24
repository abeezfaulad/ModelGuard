"""Uncertainty-aware comparisons for independent historical evaluation windows.

These helpers report intervals for differences; they do not choose policy
thresholds, establish population comparability, or replace minimum-sample gates.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, sqrt
from random import Random
from statistics import NormalDist
from typing import Sequence


@dataclass(frozen=True)
class MetricComparison:
    """Current-minus-baseline metric difference and its confidence interval."""

    baseline_value: float
    current_value: float
    difference: float
    lower: float
    upper: float
    confidence: float
    method: str


def _validate_confidence(confidence: float) -> None:
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a finite number between 0.5 and 0.999")
    if not isfinite(confidence) or not 0.5 <= confidence <= 0.999:
        raise ValueError("confidence must be a finite number between 0.5 and 0.999")


def _validate_counts(successes: int, count: int, name: str) -> None:
    if type(successes) is not int or type(count) is not int:
        raise ValueError(f"{name} successes and count must be integers")
    if count <= 0 or successes < 0 or successes > count:
        raise ValueError(f"{name} requires 0 <= successes <= count and count > 0")


def _wilson_interval(successes: int, count: int, z: float) -> tuple[float, float]:
    proportion = successes / count
    z2 = z * z
    denominator = 1 + z2 / count
    center = (proportion + z2 / (2 * count)) / denominator
    half_width = (
        z * sqrt(proportion * (1 - proportion) / count + z2 / (4 * count * count))
        / denominator
    )
    return max(0.0, center - half_width), min(1.0, center + half_width)


def compare_accuracy(
    baseline_correct: int,
    baseline_count: int,
    current_correct: int,
    current_count: int,
    *,
    confidence: float = 0.95,
) -> MetricComparison:
    """Compare independent binary accuracy estimates using Newcombe-Wilson.

    The returned difference is current accuracy minus baseline accuracy.
    A negative interval wholly below a predeclared negative tolerance supports
    a regression conclusion; overlap with that boundary is inconclusive.
    """
    _validate_confidence(confidence)
    _validate_counts(baseline_correct, baseline_count, "baseline")
    _validate_counts(current_correct, current_count, "current")
    z = NormalDist().inv_cdf((1 + confidence) / 2)
    baseline = baseline_correct / baseline_count
    current = current_correct / current_count
    base_low, base_high = _wilson_interval(baseline_correct, baseline_count, z)
    current_low, current_high = _wilson_interval(current_correct, current_count, z)
    difference = current - baseline
    lower = difference - sqrt((current - current_low) ** 2 + (base_high - baseline) ** 2)
    upper = difference + sqrt((current_high - current) ** 2 + (baseline - base_low) ** 2)
    return MetricComparison(
        baseline, current, difference, max(-1.0, lower), min(1.0, upper),
        float(confidence), "newcombe_wilson_independent_proportions",
    )


def _finite_nonnegative(values: Sequence[float], name: str) -> list[float]:
    if isinstance(values, (str, bytes)) or not values:
        raise ValueError(f"{name} absolute errors must be a non-empty sequence")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values):
        raise ValueError(f"{name} absolute errors must be numeric, not booleans or strings")
    try:
        converted = [float(value) for value in values]
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} absolute errors must be finite numbers") from exc
    if any(not isfinite(value) or value < 0 for value in converted):
        raise ValueError(f"{name} absolute errors must be finite and non-negative")
    return converted


def _percentile(sorted_values: list[float], probability: float) -> float:
    position = probability * (len(sorted_values) - 1)
    lower_index = int(position)
    upper_index = min(lower_index + 1, len(sorted_values) - 1)
    fraction = position - lower_index
    return sorted_values[lower_index] * (1 - fraction) + sorted_values[upper_index] * fraction


def _mean_nonnegative(values: list[float]) -> float:
    # Divide before summing so a finite mean cannot overflow merely because
    # the unscaled sum of large, finite observations would overflow.
    return sum(value / len(values) for value in values)


def compare_mae(
    baseline_absolute_errors: Sequence[float],
    current_absolute_errors: Sequence[float],
    *,
    confidence: float = 0.95,
    resamples: int = 2000,
    seed: int = 0,
) -> MetricComparison:
    """Compare independent MAE samples with a deterministic percentile bootstrap.

    Inputs are per-observation absolute errors, not pre-aggregated MAE values.
    The bootstrap assumes independent observations within and across windows.
    It does not correct for temporal dependence or population shift.
    """
    _validate_confidence(confidence)
    baseline_errors = _finite_nonnegative(baseline_absolute_errors, "baseline")
    current_errors = _finite_nonnegative(current_absolute_errors, "current")
    if len(baseline_errors) < 2 or len(current_errors) < 2:
        raise ValueError("at least two observations are required in each window")
    if type(resamples) is not int or not 200 <= resamples <= 100000:
        raise ValueError("resamples must be an integer between 200 and 100000")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if resamples * (len(baseline_errors) + len(current_errors)) > 20_000_000:
        raise ValueError("bootstrap workload exceeds the 20 million draw safety limit")

    baseline = _mean_nonnegative(baseline_errors)
    current = _mean_nonnegative(current_errors)
    difference = current - baseline
    rng = Random(seed)
    samples: list[float] = []
    for _ in range(resamples):
        base_mean = _mean_nonnegative([rng.choice(baseline_errors) for _ in baseline_errors])
        current_mean = _mean_nonnegative([rng.choice(current_errors) for _ in current_errors])
        samples.append(current_mean - base_mean)
    samples.sort()
    tail = (1 - confidence) / 2
    return MetricComparison(
        baseline, current, difference,
        _percentile(samples, tail), _percentile(samples, 1 - tail),
        float(confidence), "independent_percentile_bootstrap_mae",
    )


def confirms_degradation(
    comparison: MetricComparison,
    *,
    tolerance: float,
    higher_is_better: bool,
) -> bool:
    """Return whether the entire interval exceeds a predeclared regression bound."""
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)):
        raise ValueError("tolerance must be a finite non-negative number")
    if not isfinite(tolerance) or tolerance < 0:
        raise ValueError("tolerance must be a finite non-negative number")
    if type(higher_is_better) is not bool:
        raise ValueError("higher_is_better must be a boolean")
    return comparison.upper < -tolerance if higher_is_better else comparison.lower > tolerance

def _compare_paired_values(
    baseline_values: Sequence[float], candidate_values: Sequence[float], *,
    confidence: float, resamples: int, seed: int, method: str,
) -> MetricComparison:
    _validate_confidence(confidence)
    if (
        isinstance(baseline_values, (str, bytes))
        or isinstance(candidate_values, (str, bytes))
        or len(baseline_values) != len(candidate_values)
        or len(baseline_values) < 2
    ):
        raise ValueError("paired comparison requires equal samples with at least two observations")
    if type(resamples) is not int or not 200 <= resamples <= 100000:
        raise ValueError("resamples must be an integer between 200 and 100000")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    count = len(baseline_values)
    if resamples * count > 20_000_000:
        raise ValueError("bootstrap workload exceeds the 20 million draw safety limit")
    baseline = [float(value) for value in baseline_values]
    candidate = [float(value) for value in candidate_values]
    if any(not isfinite(value) for value in (*baseline, *candidate)):
        raise ValueError("paired values must be finite")
    differences = [current - old for old, current in zip(baseline, candidate, strict=True)]
    baseline_mean = sum(value / count for value in baseline)
    candidate_mean = sum(value / count for value in candidate)
    difference = sum(value / count for value in differences)
    rng = Random(seed)
    samples = [
        sum(rng.choice(differences) / count for _ in range(count))
        for _ in range(resamples)
    ]
    samples.sort()
    tail = (1 - confidence) / 2
    return MetricComparison(
        baseline_mean, candidate_mean, difference,
        _percentile(samples, tail), _percentile(samples, 1 - tail),
        float(confidence), method,
    )


def compare_paired_accuracy(
    baseline_correct: Sequence[int], candidate_correct: Sequence[int], *,
    confidence: float = 0.95, resamples: int = 2000, seed: int = 0,
) -> MetricComparison:
    """Compare accuracy on the same cohort using a paired percentile bootstrap."""
    for values, name in ((baseline_correct, "baseline"), (candidate_correct, "candidate")):
        if isinstance(values, (str, bytes)) or any(
            type(value) is not int or value not in (0, 1) for value in values
        ):
            raise ValueError(f"{name} correctness values must be integer zero or one")
    return _compare_paired_values(
        baseline_correct, candidate_correct, confidence=confidence,
        resamples=resamples, seed=seed,
        method="paired_percentile_bootstrap_accuracy",
    )


def compare_paired_mae(
    baseline_absolute_errors: Sequence[float],
    candidate_absolute_errors: Sequence[float], *,
    confidence: float = 0.95, resamples: int = 2000, seed: int = 0,
) -> MetricComparison:
    """Compare per-observation absolute errors on the same cohort."""
    baseline = _finite_nonnegative(baseline_absolute_errors, "baseline")
    candidate = _finite_nonnegative(candidate_absolute_errors, "candidate")
    return _compare_paired_values(
        baseline, candidate, confidence=confidence,
        resamples=resamples, seed=seed,
        method="paired_percentile_bootstrap_mae",
    )
