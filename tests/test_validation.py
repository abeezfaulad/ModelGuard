from modelguard.validation import MetricConstraint, validate_candidate

def test_candidate_approved_within_thresholds():
 r=validate_candidate({"f1":.90,"latency":100},{"f1":.92,"latency":105},{"f1":MetricConstraint(minimum=.85,max_regression=.01),"latency":MetricConstraint(maximum=120,higher_is_better=False,max_regression=10)},candidate_sample_size=500,minimum_sample_size=100)
 assert r.status=="approved"

def test_candidate_rejected_for_regression():
 r=validate_candidate({"f1":.91},{"f1":.80},{"f1":MetricConstraint(minimum=.85,max_regression=.02)},candidate_sample_size=500,minimum_sample_size=100)
 assert r.status=="rejected" and "minimum_not_met:f1" in r.reasons

def test_insufficient_data_is_inconclusive():
 r=validate_candidate({"f1":.9},{"f1":.95},{"f1":MetricConstraint()},candidate_sample_size=5,minimum_sample_size=30)
 assert r.status=="inconclusive"
