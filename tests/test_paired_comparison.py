import pytest

from modelguard.monitoring.comparison import (
    compare_paired_accuracy,
    compare_paired_mae,
)


def test_paired_accuracy_bootstrap_uses_observation_pairs():
    comparison = compare_paired_accuracy(
        [1, 1, 0, 1, 1, 0], [1, 1, 1, 1, 1, 1],
        confidence=0.95, resamples=1000, seed=7,
    )
    assert comparison.method == "paired_percentile_bootstrap_accuracy"
    assert comparison.difference == pytest.approx(2 / 6)
    assert comparison.lower >= 0
    assert comparison.upper >= comparison.lower


def test_paired_mae_bootstrap_preserves_pairing_and_direction():
    comparison = compare_paired_mae(
        [1.0, 2.0, 3.0, 4.0], [0.5, 1.0, 2.0, 2.0],
        confidence=0.95, resamples=1000, seed=11,
    )
    assert comparison.method == "paired_percentile_bootstrap_mae"
    assert comparison.difference < 0
    assert comparison.upper <= 0


def test_paired_bootstrap_rejects_invalid_pairs_and_workload():
    with pytest.raises(ValueError, match="equal samples"):
        compare_paired_accuracy([1, 0], [1])
    with pytest.raises(ValueError, match="zero or one"):
        compare_paired_accuracy([1, True], [1, 0])
    with pytest.raises(ValueError, match="non-negative"):
        compare_paired_mae([0.2, -0.1], [0.1, 0.1])



def test_paired_bootstrap_rejects_boolean_confidence_and_excessive_workload():
    with pytest.raises(ValueError, match="confidence"):
        compare_paired_accuracy([1, 0], [1, 1], confidence=True)
    with pytest.raises(ValueError, match="workload"):
        compare_paired_accuracy(
            [1] * 201, [1] * 201, resamples=100000,
        )
