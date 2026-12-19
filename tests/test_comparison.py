import pytest

from modelguard.monitoring.comparison import (
    compare_accuracy,
    compare_mae,
    confirms_degradation,
)


def test_accuracy_comparison_uses_independent_wilson_intervals():
    result = compare_accuracy(95, 100, 70, 100)
    assert result.baseline_value == 0.95
    assert result.current_value == 0.70
    assert result.difference == pytest.approx(-0.25)
    assert result.lower < result.difference < result.upper
    assert result.method == "newcombe_wilson_independent_proportions"
    assert confirms_degradation(result, tolerance=0.05, higher_is_better=True)


def test_accuracy_comparison_does_not_confirm_small_uncertain_change():
    result = compare_accuracy(90, 100, 88, 100)
    assert not confirms_degradation(result, tolerance=0.05, higher_is_better=True)


@pytest.mark.parametrize(
    "baseline_correct,baseline_count,current_correct,current_count",
    [(0, 10, 0, 10), (10, 10, 10, 10), (0, 10, 10, 10)],
)
def test_accuracy_comparison_handles_proportion_boundaries(
    baseline_correct, baseline_count, current_correct, current_count
):
    result = compare_accuracy(
        baseline_correct, baseline_count, current_correct, current_count
    )
    assert -1 <= result.lower <= result.upper <= 1


def test_mae_comparison_is_reproducible_and_detects_clear_regression():
    baseline = [0.1, 0.2, 0.1, 0.3, 0.2, 0.1, 0.2, 0.2]
    current = [0.8, 0.9, 0.7, 1.0, 0.9, 0.8, 0.7, 0.9]
    first = compare_mae(baseline, current, resamples=500, seed=42)
    second = compare_mae(baseline, current, resamples=500, seed=42)
    assert first == second
    assert first.lower < first.difference < first.upper
    assert confirms_degradation(first, tolerance=0.1, higher_is_better=False)


def test_mae_comparison_does_not_confirm_overlapping_tolerance():
    result = compare_mae([0.1, 0.3, 0.2], [0.2, 0.2, 0.3], resamples=500)
    assert not confirms_degradation(result, tolerance=0.1, higher_is_better=False)


@pytest.mark.parametrize(
    "baseline,current",
    [([], [1, 2]), ([1], [1, 2]), ([float("nan"), 1], [2, 3]), ([1, -1], [2, 3])],
)
def test_mae_comparison_rejects_invalid_samples(baseline, current):
    with pytest.raises(ValueError):
        compare_mae(baseline, current, resamples=200)


def test_comparison_rejects_invalid_counts_and_thresholds():
    with pytest.raises(ValueError):
        compare_accuracy(True, 10, 8, 10)
    with pytest.raises(ValueError):
        compare_accuracy(8, 10, 8, 10, confidence=1.0)
    result = compare_accuracy(8, 10, 8, 10)
    with pytest.raises(ValueError):
        confirms_degradation(result, tolerance=float("nan"), higher_is_better=True)


def test_mae_comparison_keeps_large_finite_means_finite():
    result = compare_mae([1e308, 1e308], [1e308, 1e308], resamples=200)
    assert result.baseline_value == 1e308
    assert result.current_value == 1e308
    assert result.difference == 0.0
    assert result.lower == result.upper == 0.0

@pytest.mark.parametrize("values", [([True, 1], [1, 2]), (["1", "2"], [1, 2]), ([10**1000, 1], [1, 2])])
def test_mae_comparison_rejects_boolean_string_and_overflowing_integer_samples(values):
    with pytest.raises(ValueError):
        compare_mae(*values, resamples=200)

def test_mae_comparison_bounds_bootstrap_workload():
    values = [0.1] * 101
    with pytest.raises(ValueError, match="workload"):
        compare_mae(values, values, resamples=100000)
