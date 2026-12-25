import pytest

from modelguard.monitoring.block_bootstrap import compare_paired_block_bootstrap


def test_block_bootstrap_is_deterministic_and_preserves_ordered_pairs():
    baseline = [0.0] * 12
    candidate = [float(index // 3) for index in range(12)]
    first = compare_paired_block_bootstrap(
        baseline, candidate, block_length=3, resamples=500, seed=19,
    )
    second = compare_paired_block_bootstrap(
        baseline, candidate, block_length=3, resamples=500, seed=19,
    )
    assert first == second
    assert first.difference == pytest.approx(sum(candidate) / len(candidate))
    assert first.method == "paired_circular_block_percentile_bootstrap"
    assert first.sample_count == 12
    assert first.block_length == 3
    assert first.lower <= first.difference <= first.upper


def test_block_bootstrap_rejects_mismatched_and_invalid_inputs():
    with pytest.raises(ValueError, match="equal paired lengths"):
        compare_paired_block_bootstrap([1, 2], [1, 2, 3], block_length=2)
    with pytest.raises(ValueError, match="block_length"):
        compare_paired_block_bootstrap([1, 2], [1, 2], block_length=0)
    with pytest.raises(ValueError, match="cannot exceed"):
        compare_paired_block_bootstrap([1, 2], [1, 2], block_length=3)
    with pytest.raises(ValueError, match="booleans"):
        compare_paired_block_bootstrap([1, True], [1, 2], block_length=2)
    with pytest.raises(ValueError, match="finite"):
        compare_paired_block_bootstrap([1, float("nan")], [1, 2], block_length=2)


def test_block_bootstrap_rejects_unsafe_workload():
    with pytest.raises(ValueError, match="20 million"):
        compare_paired_block_bootstrap(
            [0.0] * 201, [1.0] * 201,
            block_length=2, resamples=100000,
        )


def test_block_length_one_is_paired_iid_bootstrap():
    result = compare_paired_block_bootstrap(
        [0.0, 1.0, 0.0, 1.0], [1.0, 1.0, 0.0, 0.0],
        block_length=1, resamples=200, seed=7,
    )
    assert result.block_length == 1
    assert result.sample_count == 4



def test_block_bootstrap_rejects_boolean_confidence():
    with pytest.raises(ValueError, match="confidence"):
        compare_paired_block_bootstrap(
            [0.0, 1.0], [1.0, 1.0], block_length=1, confidence=True,
        )
