import pytest

from modelguard.evaluation import assess_window_contract_comparability


FINGERPRINT_A = "sha256:" + "a" * 64
FINGERPRINT_B = "sha256:" + "b" * 64


def _events(*fingerprints):
    return [{"contract_fingerprint": value} for value in fingerprints]


def test_matching_fingerprints_are_only_declared_match_not_verified_execution():
    result = assess_window_contract_comparability(
        _events(FINGERPRINT_A, FINGERPRINT_A), _events(FINGERPRINT_A),
    )
    assert result["status"] == "declared_contract_match_execution_unverified"
    assert result["execution_verified"] is False
    assert result["baseline"]["coverage_ratio"] == 1.0
    assert result["current"]["fingerprints"] == [FINGERPRINT_A]


@pytest.mark.parametrize(
    ("baseline", "current", "reason"),
    [
        (_events(None), _events(FINGERPRINT_A), "contract_provenance_missing_or_invalid"),
        (_events(FINGERPRINT_A), _events(None), "contract_provenance_missing_or_invalid"),
        (_events("not-a-digest"), _events(FINGERPRINT_A), "contract_provenance_missing_or_invalid"),
        ([], _events(FINGERPRINT_A), "one_or_both_windows_have_no_predictions"),
        (_events(FINGERPRINT_A), [], "one_or_both_windows_have_no_predictions"),
    ],
)
def test_missing_invalid_or_empty_window_fails_closed(baseline, current, reason):
    result = assess_window_contract_comparability(baseline, current)
    assert result["status"] == "insufficient_evidence"
    assert result["reason"] == reason


def test_different_window_contracts_are_incomparable():
    result = assess_window_contract_comparability(
        _events(FINGERPRINT_A), _events(FINGERPRINT_B),
    )
    assert result["status"] == "incomparable"
    assert result["reason"] == "declared_evaluation_contract_fingerprints_differ"


def test_mixed_contracts_inside_a_window_are_not_pooled():
    result = assess_window_contract_comparability(
        _events(FINGERPRINT_A, FINGERPRINT_B),
        _events(FINGERPRINT_A, FINGERPRINT_B),
    )
    assert result["status"] == "incomparable"
    assert result["reason"] == "multiple_declared_contracts_within_a_window"


def test_coverage_counts_are_explicit_for_mixed_legacy_window():
    result = assess_window_contract_comparability(
        _events(FINGERPRINT_A, None), _events(FINGERPRINT_A),
    )
    assert result["baseline"]["prediction_count"] == 2
    assert result["baseline"]["bound_count"] == 1
    assert result["baseline"]["unbound_count"] == 1
    assert result["baseline"]["coverage_ratio"] == 0.5
