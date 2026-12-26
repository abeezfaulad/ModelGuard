import pytest

from modelguard.validation import MetricConstraint, validate_candidate

def test_candidate_approved_within_thresholds():
 r=validate_candidate({"f1":.90,"latency":100},{"f1":.92,"latency":105},{"f1":MetricConstraint(minimum=.85,max_regression=.01),"latency":MetricConstraint(maximum=120,higher_is_better=False,max_regression=10)},candidate_sample_size=500,minimum_sample_size=100,baseline_sample_size=500)
 assert r.status=="approved"

def test_candidate_rejected_for_regression():
 r=validate_candidate({"f1":.91},{"f1":.80},{"f1":MetricConstraint(minimum=.85,max_regression=.02)},candidate_sample_size=500,minimum_sample_size=100,baseline_sample_size=500)
 assert r.status=="rejected" and "minimum_not_met:f1" in r.reasons

def test_insufficient_data_is_inconclusive():
 r=validate_candidate({"f1":.9},{"f1":.95},{"f1":MetricConstraint()},candidate_sample_size=5,minimum_sample_size=30,baseline_sample_size=5)
 assert r.status=="inconclusive"


def test_non_finite_or_contradictory_policy_is_rejected():
    import pytest
    with pytest.raises(ValueError):
        validate_candidate({"f1": 0.9}, {"f1": 0.95},
                           {"f1": MetricConstraint(minimum=0.9, maximum=0.8)},
                           candidate_sample_size=100, minimum_sample_size=10, baseline_sample_size=100)
    with pytest.raises(ValueError):
        validate_candidate({"f1": 0.9}, {"f1": 0.95},
                           {"f1": MetricConstraint(max_regression=float("nan"))},
                           candidate_sample_size=100, minimum_sample_size=10, baseline_sample_size=100)


def test_candidate_validation_requires_sufficient_incumbent_samples():
    result = validate_candidate(
        {"f1": 0.9}, {"f1": 0.95}, {"f1": MetricConstraint()},
        candidate_sample_size=100, minimum_sample_size=30, baseline_sample_size=5,
    )
    assert result.status == "inconclusive"
    assert result.reasons == ("insufficient_incumbent_validation_samples",)


def test_candidate_validation_missing_incumbent_sample_count_fails_closed():
    result = validate_candidate(
        {"f1": 0.9}, {"f1": 0.95}, {"f1": MetricConstraint()},
        candidate_sample_size=100, minimum_sample_size=30,
    )
    assert result.status == "inconclusive"
    assert result.reasons == ("baseline_sample_size_missing_or_invalid",)


def test_candidate_validation_rejects_boolean_and_non_integer_sample_counts():
    import pytest
    for kwargs in (
        {"candidate_sample_size": True, "baseline_sample_size": 100, "minimum_sample_size": 10},
        {"candidate_sample_size": 100, "baseline_sample_size": True, "minimum_sample_size": 10},
        {"candidate_sample_size": 100, "baseline_sample_size": 100, "minimum_sample_size": True},
    ):
        with pytest.raises(ValueError, match="sample sizes"):
            validate_candidate(
                {"f1": 0.9}, {"f1": 0.95}, {"f1": MetricConstraint()}, **kwargs,
            )


def test_candidate_validation_rejects_boolean_metrics():
    result = validate_candidate(
        {"f1": True}, {"f1": 0.95}, {"f1": MetricConstraint()},
        candidate_sample_size=100, minimum_sample_size=10, baseline_sample_size=100,
    )
    assert result.status == "inconclusive"
    assert result.reasons == ("invalid_metric_value:f1",)


def test_candidate_validation_requires_at_least_one_metric_constraint():
    result = validate_candidate(
        {"f1": 0.9}, {"f1": 0.95}, {},
        candidate_sample_size=100, minimum_sample_size=10, baseline_sample_size=100,
    )
    assert result.status == "inconclusive"
    assert result.reasons == ("no_metric_constraints_configured",)


def test_candidate_validation_rejects_boolean_policy_thresholds():
    import pytest
    with pytest.raises(ValueError, match="invalid constraint"):
        validate_candidate(
            {"f1": 0.9}, {"f1": 0.95}, {"f1": MetricConstraint(max_regression=True)},
            candidate_sample_size=100, minimum_sample_size=10, baseline_sample_size=100,
        )


def test_metric_constraints_reject_non_boolean_direction_and_boolean_limits():
    with pytest.raises(ValueError, match="higher_is_better"):
        MetricConstraint(higher_is_better="false")
    with pytest.raises(ValueError, match="minimum"):
        MetricConstraint(minimum=True)


def test_candidate_validation_rejects_boolean_sample_sizes_and_metrics():
    with pytest.raises(ValueError, match="sample sizes"):
        validate_candidate(
            {"f1": 0.9}, {"f1": 0.95}, {"f1": MetricConstraint()},
            candidate_sample_size=True, minimum_sample_size=10,
        )
    result = validate_candidate(
        {"f1": True}, {"f1": 0.95}, {"f1": MetricConstraint()},
        candidate_sample_size=100, minimum_sample_size=10, baseline_sample_size=100,
    )
    assert result.status == "inconclusive"
    assert "invalid_metric_value:f1" in result.reasons
