from modelguard.decision import Signal,evaluate_signals

def test_drift_warning_does_not_trigger_retraining():
 assert evaluate_signals([Signal("input_drift","warning","PSI=.3")],retraining_enabled=True).action=="open_investigation"

def test_degraded_performance_opens_investigation_by_default():
 assert evaluate_signals([Signal("recall","degraded","confirmed")]).action=="open_investigation"

def test_retraining_requires_explicit_enablement():
 assert evaluate_signals([Signal("recall","degraded","confirmed")],retraining_enabled=True).action=="create_retraining_job"

def test_unknown_signal_preserves_uncertainty():
 r=evaluate_signals([Signal("labels","unknown","delayed")]); assert r.action=="insufficient_evidence" and r.unknown_signals==("labels",)


def test_empty_or_invalid_evidence_never_defaults_to_healthy():
    import pytest
    assert evaluate_signals([]).action == "insufficient_evidence"
    with pytest.raises(ValueError):
        evaluate_signals([Signal("drift", "greenish", "unrecognized status")])
