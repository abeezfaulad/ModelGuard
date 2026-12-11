import pytest

from modelguard.monitoring.statistics import kolmogorov_smirnov_statistic, wasserstein_1d


def test_ks_identical_and_separated_samples():
    assert kolmogorov_smirnov_statistic([1, 2, 3], [1, 2, 3]) == 0
    assert kolmogorov_smirnov_statistic([0, 0], [1, 1]) == 1


def test_wasserstein_shift():
    assert wasserstein_1d([0, 1], [1, 2]) == pytest.approx(1)
    assert wasserstein_1d([0, 10], [0, 0]) == pytest.approx(5)


def test_statistics_reject_empty_and_infinite():
    with pytest.raises(ValueError):
        kolmogorov_smirnov_statistic([], [1])
    with pytest.raises(ValueError):
        wasserstein_1d([float("inf")], [1])
