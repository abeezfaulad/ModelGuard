from datetime import datetime, timedelta, timezone
import sqlite3
import json

import pytest

from modelguard.lifecycle import (
    CanaryPolicy, LifecycleLedger, LifecyclePolicyError, RetrainingPolicy,
)


def test_drift_only_cannot_authorize_retraining(tmp_path):
    ledger = LifecycleLedger(tmp_path / "lifecycle.db")
    policy = RetrainingPolicy("prod", "1", True, 100)
    result = ledger.authorize_retraining(
        request_id="r1", workspace_id="w1", model_id="m1",
        investigation_id="i1", requested_by="operator", policy=policy,
        investigation_status="degraded", performance_status="healthy",
        labeled_samples=500,
    )
    assert result.status == "denied"
    assert "performance_degradation_required" in result.reasons
    ledger.close()


def test_retraining_requires_policy_evidence_and_explicit_approval(tmp_path):
    ledger = LifecycleLedger(tmp_path / "lifecycle.db")
    policy = RetrainingPolicy("prod", "3", True, 100)
    result = ledger.authorize_retraining(
        request_id="r2", workspace_id="w1", model_id="m1",
        investigation_id="i2", requested_by="operator", policy=policy,
        investigation_status="degraded", performance_status="degraded",
        labeled_samples=250,
    )
    assert result.status == "eligible_for_approval"
    with pytest.raises(LifecyclePolicyError):
        ledger.approve_retraining("r2", workspace_id="w2",
                                  approved_by="reviewer", reason="reviewed", policy=policy)
    with pytest.raises(LifecyclePolicyError):
        ledger.approve_retraining("r2", workspace_id="w1",
                                  approved_by="", reason="reviewed", policy=policy)
    ledger.approve_retraining("r2", workspace_id="w1",
                              approved_by="reviewer", reason="evidence reviewed", policy=policy)
    assert ledger.verify_audit_chain()
    ledger.close()


def test_retraining_cooldown_and_unknown_evidence_fail_closed(tmp_path):
    ledger = LifecycleLedger(tmp_path / "lifecycle.db")
    policy = RetrainingPolicy("prod", "1", True, 20, cooldown_seconds=3600)
    last = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    result = ledger.authorize_retraining(
        request_id="r3", workspace_id="w1", model_id="m1",
        investigation_id="i3", requested_by="operator", policy=policy,
        investigation_status="degraded", performance_status="unknown",
        labeled_samples=100, last_retraining_at=last,
    )
    assert result.status == "denied"
    assert "performance_evidence_unknown" in result.reasons
    assert "retraining_cooldown_active" in result.reasons
    ledger.close()


def test_drift_only_policy_cannot_be_configured(tmp_path):
    with pytest.raises(LifecyclePolicyError):
        RetrainingPolicy("unsafe", "1", True, 10, allow_drift_only=True)


def test_canary_requires_sample_sufficiency_and_checks_health(tmp_path):
    ledger = LifecycleLedger(tmp_path / "lifecycle.db")
    policy = CanaryPolicy(100, 0.02, 200, 0.05)
    small = ledger.record_canary(
        deployment_id="d1", workspace_id="w1", model_id="m1",
        checked_by="monitor", policy=policy, requests=20, errors=0,
        p95_latency_ms=50, regression=0,
    )
    assert small.status == "inconclusive"
    failed = ledger.record_canary(
        deployment_id="d2", workspace_id="w1", model_id="m1",
        checked_by="monitor", policy=policy, requests=200, errors=10,
        p95_latency_ms=250, regression=0.1,
    )
    assert failed.status == "failed"
    assert len(failed.reasons) == 3
    passed = ledger.record_canary(
        deployment_id="d3", workspace_id="w1", model_id="m1",
        checked_by="monitor", policy=policy, requests=200, errors=1,
        p95_latency_ms=100, regression=0.01,
    )
    assert passed.status == "passed"
    assert ledger.verify_audit_chain()
    ledger.close()


def test_audit_chain_detects_tampering(tmp_path):
    path = tmp_path / "lifecycle.db"
    ledger = LifecycleLedger(path)
    ledger.record_canary(
        deployment_id="d1", workspace_id="w1", model_id="m1",
        checked_by="monitor", policy=CanaryPolicy(1, 0.1, 100),
        requests=10, errors=0, p95_latency_ms=10, regression=0,
    )
    ledger.close()
    connection = sqlite3.connect(path)
    connection.execute("UPDATE lifecycle_audit SET action='tampered'")
    connection.commit()
    connection.close()
    verifier = LifecycleLedger(path)
    assert not verifier.verify_audit_chain()
    verifier.close()

def test_retraining_approval_requires_separation_of_duties_and_rechecks_cooldown(tmp_path):
    ledger = LifecycleLedger(tmp_path / "approval-gates.db")
    policy = RetrainingPolicy("prod", "7", True, 10, cooldown_seconds=3600)

    for request_id in ("first", "second"):
        result = ledger.authorize_retraining(
            request_id=request_id, workspace_id="w1", model_id="m1",
            investigation_id=f"investigation-{request_id}", requested_by="requester",
            policy=policy, investigation_status="degraded",
            performance_status="degraded", labeled_samples=100,
        )
        assert result.status == "eligible_for_approval"

    with pytest.raises(LifecyclePolicyError, match="cannot approve their own"):
        ledger.approve_retraining(
            "first", workspace_id="w1", approved_by="requester",
            reason="self approval attempt", policy=policy,
        )

    ledger.approve_retraining(
        "first", workspace_id="w1", approved_by="independent-reviewer",
        reason="reviewed evidence", policy=policy,
    )

    # This request was eligible before the first approval. The cooldown must
    # therefore be rechecked atomically at approval time, not only at request time.
    with pytest.raises(LifecyclePolicyError, match="cooldown is active"):
        ledger.approve_retraining(
            "second", workspace_id="w1", approved_by="independent-reviewer",
            reason="second approval inside cooldown", policy=policy,
        )

    assert ledger.verify_audit_chain()
    ledger.close()


def test_retraining_approval_rejects_stale_or_disabled_policy(tmp_path):
    ledger = LifecycleLedger(tmp_path / "stale-policy.db")
    original = RetrainingPolicy("prod", "7", True, 10, cooldown_seconds=0)
    result = ledger.authorize_retraining(
        request_id="stale", workspace_id="w1", model_id="m1",
        investigation_id="investigation-stale", requested_by="requester",
        policy=original, investigation_status="degraded",
        performance_status="degraded", labeled_samples=100,
    )
    assert result.status == "eligible_for_approval"

    changed = RetrainingPolicy("prod", "8", True, 10, cooldown_seconds=0)
    with pytest.raises(LifecyclePolicyError, match="different deployment policy"):
        ledger.approve_retraining(
            "stale", workspace_id="w1", approved_by="reviewer",
            reason="stale policy", policy=changed,
        )

    disabled = RetrainingPolicy("prod", "7", False, 10, cooldown_seconds=0)
    with pytest.raises(LifecyclePolicyError, match="disabled"):
        ledger.approve_retraining(
            "stale", workspace_id="w1", approved_by="reviewer",
            reason="policy disabled", policy=disabled,
        )
    ledger.close()

def test_lifecycle_policies_reject_non_finite_and_non_integer_thresholds(tmp_path):
    with pytest.raises(LifecyclePolicyError, match="minimum_requests"):
        CanaryPolicy(1.5, 0.1, 100)
    with pytest.raises(LifecyclePolicyError, match="finite"):
        CanaryPolicy(100, 0.1, float("inf"))
    with pytest.raises(LifecyclePolicyError, match="invalid policy thresholds"):
        RetrainingPolicy("prod", "1", True, True)

    ledger = LifecycleLedger(tmp_path / "invalid-canary.db")
    with pytest.raises(LifecyclePolicyError, match="finite"):
        ledger.record_canary(
            deployment_id="invalid", workspace_id="w1", model_id="m1",
            checked_by="operator", policy=CanaryPolicy(1, 0.1, 100),
            requests=10, errors=0, p95_latency_ms=float("inf"), regression=0,
        )
    ledger.close()


def test_candidate_validation_record_binds_policy_and_sample_context(tmp_path):
    ledger = LifecycleLedger(tmp_path / "candidate-context.db")
    common = {
        "candidate_id": "candidate-1", "workspace_id": "w1", "model_id": "m1",
        "status": "approved", "reasons": (),
        "comparisons": {"f1": {"incumbent": 0.9, "candidate": 0.95, "directional_change": 0.05}},
        "validated_by": "reviewer",
    }
    context = {
        "evidence_source": "caller_supplied_metrics",
        "candidate_sample_size": 500,
        "minimum_sample_size": 100,
        "constraints": {"f1": {"minimum": 0.85, "maximum": None, "higher_is_better": True, "max_regression": 0.02}},
    }
    ledger.record_candidate_validation(**common, decision_context=context)
    with pytest.raises(LifecyclePolicyError, match="immutable"):
        ledger.record_candidate_validation(
            **common,
            decision_context={**context, "constraints": {
                "f1": {"minimum": 0.90, "maximum": None, "higher_is_better": True, "max_regression": 0.02},
            }},
        )
    row = ledger.db.execute(
        "SELECT decision_context_json FROM candidate_validations WHERE candidate_id='candidate-1'",
    ).fetchone()
    assert json.loads(row["decision_context_json"]) == context
    assert ledger.verify_audit_chain()
    ledger.close()


def test_canary_record_binds_policy_and_marks_caller_supplied_metrics(tmp_path):
    ledger = LifecycleLedger(tmp_path / "canary-context.db")
    policy = CanaryPolicy(100, 0.02, 200, 0.05)
    ledger.record_canary(
        deployment_id="canary-1", workspace_id="w1", model_id="m1",
        checked_by="operator", policy=policy, requests=100, errors=0,
        p95_latency_ms=50, regression=0,
    )
    row = ledger.db.execute(
        "SELECT metrics_json FROM canary_checks WHERE deployment_id='canary-1'",
    ).fetchone()
    stored = json.loads(row["metrics_json"])
    assert stored["evidence_source"] == "caller_supplied_metrics"
    assert stored["policy"]["maximum_p95_latency_ms"] == 200
    assert stored["observed"]["requests"] == 100
    assert ledger.verify_audit_chain()
    ledger.close()


def test_approval_rejects_changed_policy_values_even_when_version_is_reused(tmp_path):
    ledger = LifecycleLedger(tmp_path / "policy-snapshot.db")
    original = RetrainingPolicy("prod", "same-version", True, 10, cooldown_seconds=0)
    ledger.authorize_retraining(
        request_id="snapshot", workspace_id="w1", model_id="m1",
        investigation_id="i1", requested_by="requester", policy=original,
        investigation_status="degraded", performance_status="degraded",
        labeled_samples=100,
    )
    changed_without_version_bump = RetrainingPolicy(
        "prod", "same-version", True, 20, cooldown_seconds=0,
    )
    with pytest.raises(LifecyclePolicyError, match="configuration changed"):
        ledger.approve_retraining(
            "snapshot", workspace_id="w1", approved_by="reviewer",
            reason="attempt with changed policy", policy=changed_without_version_bump,
        )
    ledger.close()
