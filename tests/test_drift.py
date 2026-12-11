import pytest
from modelguard.monitoring.drift import categorical_drift, jensen_shannon_divergence, numeric_drift


def test_identical_numeric_samples_have_zero_psi():
    assert numeric_drift([1,2,3,4,5],[1,2,3,4,5],bins=3).psi == pytest.approx(0)


def test_shifted_numeric_samples_raise_psi():
    assert numeric_drift(list(range(100)),list(range(100,200))).psi > 0.1


def test_categorical_shift_is_detected():
    result=categorical_drift(['a']*80+['b']*20,['a']*20+['c']*80)
    assert result.psi > 0.1 and result.js_divergence > 0


def test_js_divergence_symmetric_and_bounded():
    p=[0.8,0.2]; q=[0.2,0.8]
    assert jensen_shannon_divergence(p,q) == pytest.approx(jensen_shannon_divergence(q,p))
    assert 0 <= jensen_shannon_divergence(p,q) <= 1


def test_invalid_samples_rejected():
    with pytest.raises(ValueError): numeric_drift([], [1])
    with pytest.raises(ValueError): numeric_drift([float('inf')], [1])


def test_constant_reference_detects_values_outside_reference_support():
    result = numeric_drift([5, 5, 5, 5], [-10, 5, 5, 20])
    assert result.psi > 0


def test_js_divergence_rejects_non_finite_probabilities():
    import pytest
    with pytest.raises(ValueError):
        jensen_shannon_divergence([float("nan"), 0.0], [0.5, 0.5])
