"""Small, dependency-free evidence calculations for monitoring workflows.

These helpers report measured distribution and confidence changes. They do not
infer model degradation or authorize lifecycle actions.
"""
from __future__ import annotations

from math import isfinite, log
from typing import Mapping, Sequence


def distribution_drift(
    reference_counts: Sequence[int],
    current_counts: Sequence[int],
    *,
    smoothing: float = 0.5,
) -> dict[str, float | int]:
    """Compare aligned histogram counts with smoothed PSI and base-2 JS divergence."""
    if not reference_counts or len(reference_counts) != len(current_counts):
        raise ValueError("count vectors must have equal non-zero length")
    if any(type(value) is not int or value < 0 for value in (*reference_counts, *current_counts)):
        raise ValueError("counts must be non-negative integers")
    if smoothing <= 0 or not isfinite(smoothing):
        raise ValueError("smoothing must be finite and positive")
    reference_n = sum(reference_counts)
    current_n = sum(current_counts)
    if reference_n == 0 or current_n == 0:
        raise ValueError("both distributions must contain observations")
    width = len(reference_counts)
    p = [(value + smoothing) / (reference_n + smoothing * width) for value in reference_counts]
    q = [(value + smoothing) / (current_n + smoothing * width) for value in current_counts]
    psi = sum((b - a) * log(b / a) for a, b in zip(p, q, strict=True))
    midpoint = [(a + b) / 2 for a, b in zip(p, q, strict=True)]
    js = 0.0
    for left, right, middle in zip(p, q, midpoint, strict=True):
        js += 0.5 * left * log(left / middle, 2)
        js += 0.5 * right * log(right / middle, 2)
    return {
        "reference_count": reference_n,
        "current_count": current_n,
        "psi": psi,
        "js_divergence": js,
    }


def confidence_reliability(
    confidence: Sequence[float],
    correct: Sequence[bool],
    *,
    bins: int = 10,
) -> dict[str, object]:
    """Measure calibration of predicted-class confidence against correctness.

    This is confidence reliability, not positive-class probability calibration.
    """
    if not confidence or len(confidence) != len(correct):
        raise ValueError("confidence and correctness must be non-empty and equal length")
    if not 2 <= bins <= 100:
        raise ValueError("bins must be between 2 and 100")
    values = [float(value) for value in confidence]
    if any(not isfinite(value) or not 0 <= value <= 1 for value in values):
        raise ValueError("confidence values must be finite and between 0 and 1")
    if any(type(value) is not bool for value in correct):
        raise ValueError("correctness values must be booleans")
    bucket_counts = [0] * bins
    confidence_sums = [0.0] * bins
    correct_sums = [0] * bins
    for value, outcome in zip(values, correct, strict=True):
        index = min(int(value * bins), bins - 1)
        bucket_counts[index] += 1
        confidence_sums[index] += value
        correct_sums[index] += int(outcome)
    rows = []
    ece = 0.0
    for index, count in enumerate(bucket_counts):
        if not count:
            continue
        mean_confidence = confidence_sums[index] / count
        accuracy = correct_sums[index] / count
        ece += count / len(values) * abs(mean_confidence - accuracy)
        rows.append({
            "lower": index / bins,
            "upper": (index + 1) / bins,
            "count": count,
            "mean_confidence": mean_confidence,
            "accuracy": accuracy,
        })
    brier = sum((value - int(outcome)) ** 2 for value, outcome in zip(values, correct, strict=True)) / len(values)
    return {
        "count": len(values),
        "bins": rows,
        "expected_calibration_error": ece,
        "brier_score": brier,
    }


def correlate_evidence(signals: Mapping[str, str]) -> dict[str, object]:
    """Conservatively classify supplied, already-measured signal states.

    A healthy conclusion requires explicit healthy performance, drift and
    operational evidence. Drift alone can only produce a warning.
    """
    allowed = {
        "performance": {"healthy", "degraded", "warning", "insufficient_evidence"},
        "drift": {"within_threshold", "drift_detected", "insufficient_evidence"},
        "operations": {"healthy", "degraded", "failed", "insufficient_evidence"},
    }
    for name, state in signals.items():
        if name not in allowed or state not in allowed[name]:
            raise ValueError(f"unsupported evidence signal: {name}={state}")
    performance = signals.get("performance", "insufficient_evidence")
    drift = signals.get("drift", "insufficient_evidence")
    operations = signals.get("operations", "insufficient_evidence")
    if performance == "degraded" or operations == "failed":
        status = "degraded"
        rationale = "Outcome performance or operational evidence indicates a failure condition."
    elif performance == "warning" or drift == "drift_detected" or operations == "degraded":
        status = "warning"
        rationale = "At least one monitored signal warrants investigation; drift alone is not proof of degradation."
    elif performance == "healthy" and drift == "within_threshold" and operations == "healthy":
        status = "healthy"
        rationale = "All required evidence domains explicitly report healthy states."
    else:
        status = "insufficient_evidence"
        rationale = "Required evidence is missing, inconclusive, or below configured sample sufficiency."
    return {"status": status, "rationale": rationale, "signals": dict(signals)}


def compare_aggregate_profiles(
    reference_features: Mapping[str, object],
    current_features: Mapping[str, object],
    *,
    min_samples: int,
    warning_psi: float,
    critical_psi: float,
) -> dict[str, object]:
    """Compare privacy-safe, pre-aggregated feature histograms on fixed bins."""
    if type(min_samples) is not int or min_samples < 1:
        raise ValueError("min_samples must be a positive integer")
    if (
        not isfinite(warning_psi) or not isfinite(critical_psi)
        or warning_psi < 0 or critical_psi < warning_psi
    ):
        raise ValueError("drift thresholds must be finite and critical_psi >= warning_psi")
    if not isinstance(reference_features, Mapping) or not reference_features:
        raise ValueError("reference profile must contain features")
    if not isinstance(current_features, Mapping) or set(current_features) != set(reference_features):
        raise ValueError("current feature names must exactly match reference profile")
    results: dict[str, object] = {}
    for name, reference in reference_features.items():
        current = current_features[name]
        if not isinstance(reference, Mapping) or not isinstance(current, Mapping):
            raise ValueError(f"feature {name!r} must be an object")
        kind = reference.get("kind")
        if current.get("kind") != kind or kind not in {"numeric", "categorical"}:
            raise ValueError(f"feature {name!r} kind does not match reference")
        key = "edges" if kind == "numeric" else "categories"
        if current.get(key) != reference.get(key):
            raise ValueError(f"feature {name!r} must use the reference {key}")
        reference_counts = reference.get("counts")
        current_counts = current.get("counts")
        if (
            not isinstance(reference_counts, list) or not isinstance(current_counts, list)
            or len(reference_counts) != len(current_counts)
            or not reference_counts
        ):
            raise ValueError(f"feature {name!r} requires aligned count vectors")
        try:
            result = distribution_drift(reference_counts, current_counts)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"feature {name!r}: {exc}") from exc
        if result["reference_count"] < min_samples or result["current_count"] < min_samples:
            state = "insufficient_evidence"
        elif result["psi"] >= critical_psi:
            state = "high_shift"
        elif result["psi"] >= warning_psi:
            state = "drift_detected"
        else:
            state = "within_threshold"
        results[str(name)] = {**result, "status": state}
    states = [item["status"] for item in results.values()]
    overall = (
        "insufficient_evidence" if all(state == "insufficient_evidence" for state in states)
        else "drift_detected" if any(state in {"drift_detected", "high_shift"} for state in states)
        else "within_threshold" if all(state == "within_threshold" for state in states)
        else "mixed_evidence"
    )
    return {
        "status": overall,
        "thresholds": {
            "min_samples": min_samples,
            "warning_psi": warning_psi,
            "critical_psi": critical_psi,
        },
        "features": results,
        "interpretation": "distribution shift is not proof of model-quality degradation",
    }
