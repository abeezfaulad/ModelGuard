import pytest

from modelguard.monitoring.performance import classification_metrics, regression_metrics


def test_binary_classification_metrics():
    result = classification_metrics([1, 0, 1, 0], [1, 1, 0, 0])
    assert result.count == 4
    assert result.accuracy == 0.5
    assert result.precision == 0.5
    assert result.recall == 0.5
    assert result.f1 == 0.5
    assert (result.true_positive, result.false_positive, result.true_negative, result.false_negative) == (1, 1, 1, 1)


def test_zero_division_is_explicit_zero():
    result = classification_metrics([0, 0], [0, 0])
    assert result.precision == result.recall == result.f1 == 0.0


def test_regression_metrics():
    result = regression_metrics([1, 2, 3], [2, 2, 1])
    assert result.mae == pytest.approx(1.0)
    assert result.mse == pytest.approx(5 / 3)
    assert result.rmse == pytest.approx((5 / 3) ** 0.5)


@pytest.mark.parametrize("values", [([], []), ([1], []), ([float("nan")], [1])])
def test_invalid_regression_input(values):
    with pytest.raises(ValueError):
        regression_metrics(*values)


def test_regression_metrics_reject_finite_inputs_that_overflow_errors():
    with pytest.raises(ValueError, match="finite"):
        regression_metrics([1e308], [-1e308])
