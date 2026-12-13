import pytest

from modelguard.monitoring.evidence import (
    confidence_reliability,
    correlate_evidence,
    distribution_drift,
)


def test_identical_histograms_have_zero_drift():
    result = distribution_drift([10, 20, 30], [10, 20, 30])
    assert result["psi"] == pytest.approx(0)
    assert result["js_divergence"] == pytest.approx(0)


def test_histogram_shift_is_measured_without_calling_it_degradation():
    result = distribution_drift([90, 10], [10, 90])
    assert result["psi"] > 0.1
    assert result["js_divergence"] > 0
    assert "degraded" not in result


@pytest.mark.parametrize(
    "reference,current",
    [([], [1]), ([1], []), ([1, 2], [1]), ([0, 0], [1, 1]), ([1.0], [1])],
)
def test_invalid_histogram_inputs_fail_closed(reference, current):
    with pytest.raises(ValueError):
        distribution_drift(reference, current)


def test_confidence_reliability_reports_bins_ece_and_brier():
    result = confidence_reliability([0.9, 0.8, 0.2, 0.1], [True, True, False, False], bins=5)
    assert result["count"] == 4
    assert result["expected_calibration_error"] == pytest.approx(0.15)
    assert result["brier_score"] == pytest.approx(0.025)
    assert sum(row["count"] for row in result["bins"]) == 4


def test_confidence_reliability_rejects_non_finite_and_invalid_outcomes():
    with pytest.raises(ValueError):
        confidence_reliability([float("nan")], [True])
    with pytest.raises(ValueError):
        confidence_reliability([0.5], [1])


def test_drift_alone_never_classifies_model_as_degraded():
    result = correlate_evidence({
        "performance": "healthy",
        "drift": "drift_detected",
        "operations": "healthy",
    })
    assert result["status"] == "warning"
    assert "not proof" in result["rationale"]


def test_healthy_requires_all_three_evidence_domains():
    assert correlate_evidence({
        "performance": "healthy", "drift": "within_threshold", "operations": "healthy",
    })["status"] == "healthy"
    assert correlate_evidence({"performance": "healthy"})["status"] == "insufficient_evidence"


def test_failed_operations_or_degraded_performance_is_degraded():
    assert correlate_evidence({"operations": "failed"})["status"] == "degraded"
    assert correlate_evidence({"performance": "degraded"})["status"] == "degraded"


def test_unknown_signal_states_are_rejected():
    with pytest.raises(ValueError):
        correlate_evidence({"drift": "degraded"})
