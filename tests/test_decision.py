import pytest

from modelguard.decision import Signal, evaluate_signals


def test_drift_warning_opens_investigation_without_authorizing_retraining():
    result = evaluate_signals([Signal("input_drift", "warning", "PSI=0.3")])

    assert result.action == "open_investigation"
    assert result.reasons == ("warning:input_drift",)


def test_degraded_performance_opens_investigation_not_retraining():
    result = evaluate_signals([Signal("recall", "degraded", "measured below policy")])

    assert result.action == "open_investigation"
    assert result.reasons == ("degraded:recall",)
    assert result.action != "create_retraining_job"


def test_drift_only_degradation_cannot_authorize_retraining():
    result = evaluate_signals([Signal("input_drift", "degraded", "PSI=0.8")])

    assert result.action == "open_investigation"
    assert result.action != "create_retraining_job"


def test_unknown_signal_preserves_uncertainty():
    result = evaluate_signals([Signal("labels", "unknown", "delayed")])

    assert result.action == "insufficient_evidence"
    assert result.unknown_signals == ("labels",)


def test_empty_or_invalid_evidence_never_defaults_to_healthy():
    assert evaluate_signals([]).action == "insufficient_evidence"

    with pytest.raises(ValueError):
        evaluate_signals([Signal("drift", "greenish", "unrecognized status")])


def test_all_healthy_signals_continue_monitoring():
    result = evaluate_signals([
        Signal("performance", "healthy", "within policy"),
        Signal("operations", "healthy", "within policy"),
    ])

    assert result.action == "continue_monitoring"
