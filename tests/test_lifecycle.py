from datetime import datetime, timedelta, timezone
import sqlite3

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
                                  approved_by="reviewer", reason="reviewed")
    with pytest.raises(LifecyclePolicyError):
        ledger.approve_retraining("r2", workspace_id="w1",
                                  approved_by="", reason="reviewed")
    ledger.approve_retraining("r2", workspace_id="w1",
                              approved_by="reviewer", reason="evidence reviewed")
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
