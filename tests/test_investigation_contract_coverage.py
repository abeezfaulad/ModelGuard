from modelguard.evaluation import summarize_evaluation_contract_coverage


FINGERPRINT_A = "sha256:" + "a" * 64
FINGERPRINT_B = "sha256:" + "b" * 64


def test_single_contract_coverage_is_declared_but_not_execution_verified():
    result = summarize_evaluation_contract_coverage([
        {"contract_fingerprint": FINGERPRINT_A},
        {"contract_fingerprint": FINGERPRINT_A},
    ])
    assert result["status"] == "declared_contract_present_execution_unverified"
    assert result["prediction_count"] == 2
    assert result["bound_count"] == 2
    assert result["coverage_ratio"] == 1.0
    assert result["execution_verified"] is False


def test_legacy_events_reduce_coverage_without_being_backfilled():
    result = summarize_evaluation_contract_coverage([
        {"contract_fingerprint": FINGERPRINT_A},
        {"contract_fingerprint": None},
    ])
    assert result["status"] == "incomplete"
    assert result["bound_count"] == 1
    assert result["unbound_count"] == 1
    assert result["coverage_ratio"] == 0.5


def test_mixed_contract_window_is_marked_mixed():
    result = summarize_evaluation_contract_coverage([
        {"contract_fingerprint": FINGERPRINT_A},
        {"contract_fingerprint": FINGERPRINT_B},
    ])
    assert result["status"] == "mixed"
    assert result["fingerprints"] == [FINGERPRINT_A, FINGERPRINT_B]


def test_empty_window_has_no_coverage_claim():
    result = summarize_evaluation_contract_coverage([])
    assert result["status"] == "insufficient_evidence"
    assert result["coverage_ratio"] is None
