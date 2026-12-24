import sqlite3

import pytest

from modelguard.api import create_app
from modelguard.storage.sqlite import SQLiteEventStore


TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _client(path):
    from fastapi.testclient import TestClient
    return TestClient(create_app(str(path), api_key=TEST_API_KEY))


def _headers():
    return {"Authorization": f"Bearer {TEST_API_KEY}"}


def _register(client):
    headers = _headers()
    assert client.post(
        "/api/v1/models",
        json={"model_id": "risk", "display_name": "Risk model"},
        headers=headers,
    ).status_code == 201
    assert client.post(
        "/api/v1/models/risk/versions",
        json={"version": "v1"},
        headers=headers,
    ).status_code == 201
    contract = {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification", "metric": "accuracy",
            "label_definition": "ground-truth binary outcome", "positive_label": "1",
        },
        "input": {
            "schema_fingerprint": "sha256:" + "1" * 64,
            "preprocessing_fingerprint": "sha256:" + "2" * 64,
        },
        "population": {
            "definition_fingerprint": "sha256:" + "3" * 64,
            "sampling_fingerprint": "sha256:" + "4" * 64,
        },
        "evaluation": {
            "protocol_version": "v1", "exclusions_fingerprint": "sha256:" + "5" * 64,
            "aggregation": "per_observation",
        },
    }
    assert client.post(
        "/api/v1/models/risk/evaluation-contracts",
        json={"contract_id": "eval-v1", "contract": contract},
        headers=headers,
    ).status_code == 201


def _seed(client, labels, operational_statuses=None):
    headers = _headers()
    for index, label in enumerate(labels):
        prediction = [1, 1, 0, 0][index]
        prediction_id = f"prediction-{index}"
        assert client.post(
            "/api/v1/predictions",
            json={
                "event_id": f"event-{index}", "model_id": "risk",
                "model_version": "v1", "prediction_id": prediction_id,
                "occurred_at": "2026-12-11T10:00:00Z", "prediction": prediction,
                "evaluation_contract_id": "eval-v1",
            },
            headers=headers,
        ).status_code == 200
        assert client.post(
            "/api/v1/labels",
            json={
                "model_id": "risk", "prediction_id": prediction_id,
                "label": label, "observed_at": "2026-12-12T10:00:00Z",
            },
            headers=headers,
        ).status_code == 200
    statuses = operational_statuses or ["ok", "ok", "failed", "ok"]
    for index, status in enumerate(statuses):
        assert client.post(
            "/api/v1/operational-events",
            json={
                "event_id": f"ops-{index}", "model_id": "risk",
                "model_version": "v1", "component": "inference-api",
                "status": status, "occurred_at": f"2026-12-11T10:0{index}:00Z",
                "latency_ms": 20 + index,
                "error_code": "UPSTREAM_TIMEOUT" if status == "failed" else None,
            },
            headers=headers,
        ).status_code == 201
    assert client.post(
        "/api/v1/models/risk/versions/v1/reference-profiles",
        json={
            "profile_id": "baseline",
            "features": {
                "amount": {"kind": "numeric", "edges": [0, 1, 2], "counts": [90, 10]},
            },
        },
        headers=headers,
    ).status_code == 201


def _policy(client, *, minimum_accuracy=0.75):
    return client.post(
        "/api/v1/models/risk/versions/v1/investigation-policies",
        json={
            "policy_id": "production", "policy_version": "1",
            "min_labeled_samples": 4, "min_operational_events": 4,
            "min_drift_samples": 4, "drift_warning_psi": 0.1,
            "drift_critical_psi": 0.25, "failure_rate_warning": 0.1,
            "failure_rate_critical": 0.5,
            "classification_min_accuracy": minimum_accuracy,
        },
        headers=_headers(),
    )


def _evaluate(client, investigation_id="case-001"):
    return client.post(
        "/api/v1/investigations/evaluate",
        json={
            "investigation_id": investigation_id, "model_id": "risk",
            "model_version": "v1", "policy_id": "production",
            "policy_version": "1", "profile_id": "baseline",
            "contract_id": "eval-v1", "performance_kind": "classification",
            "window_start": "2026-12-11T00:00:00Z",
            "window_end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "current_features": {
                "amount": {"kind": "numeric", "edges": [0, 1, 2], "counts": [10, 90]},
            },
        },
        headers=_headers(),
    )


def test_investigation_recomputes_persisted_evidence_and_records_audit(tmp_path):
    client = _client(tmp_path / "evidence.db")
    _register(client)
    # Predictions [1, 1, 0, 0] against labels [1, 0, 1, 0] yield 0.5 accuracy.
    _seed(client, [1, 0, 1, 0])

    created = _policy(client)
    assert created.status_code == 201
    assert created.json()["inserted"] is True
    replay_policy = _policy(client)
    assert replay_policy.status_code == 201
    assert replay_policy.json()["inserted"] is False

    result = _evaluate(client)
    assert result.status_code == 201
    body = result.json()
    assert body["inserted"] is True
    assert body["status"] == "degraded"
    evidence = body["evidence"]
    assert evidence["provenance"] == "server_recomputed_from_persisted_event_store_snapshot"
    assert evidence["performance"]["metrics"]["accuracy"] == pytest.approx(0.5)
    assert evidence["performance"]["decision_state"] == "degraded"
    assert evidence["drift"]["status"] == "drift_detected"
    assert evidence["operations"]["failure_rate"] == pytest.approx(0.25)
    assert evidence["decision"]["confidence"] == "not_statistically_calibrated"
    assert "does not authorize retraining" in " ".join(evidence["decision"]["limitations"])

    replay = _evaluate(client)
    assert replay.status_code == 201
    assert replay.json()["inserted"] is False
    investigations = client.get(
        "/api/v1/models/risk/versions/v1/investigations", headers=_headers(),
    )
    assert len(investigations.json()["investigations"]) == 1

    audit = client.get("/api/v1/models/risk/versions/v1/audit", headers=_headers())
    assert audit.status_code == 200
    assert [event["action"] for event in audit.json()["events"]] == [
        "investigation.evaluated", "investigation_policy.created",
    ]
    verified = client.get("/api/v1/audit/verify", headers=_headers())
    assert verified.json() == {"valid": True, "event_count": 2, "broken_at": None}


def test_drift_alone_can_only_create_warning_not_degraded(tmp_path):
    client = _client(tmp_path / "drift-only.db")
    _register(client)
    _seed(client, [1, 1, 0, 0], operational_statuses=["ok"] * 4)
    assert _policy(client).status_code == 201
    result = _evaluate(client, "case-drift-only")
    assert result.status_code == 201
    assert result.json()["status"] == "warning"
    assert result.json()["evidence"]["performance"]["decision_state"] == "healthy"
    assert result.json()["evidence"]["drift"]["status"] == "drift_detected"
    assert result.json()["evidence"]["operations"]["status"] == "healthy"


def test_investigation_fails_closed_when_policy_threshold_for_task_is_missing(tmp_path):
    client = _client(tmp_path / "missing-policy-threshold.db")
    _register(client)
    _seed(client, [1, 1, 0, 0], operational_statuses=["ok"] * 4)
    response = client.post(
        "/api/v1/models/risk/versions/v1/investigation-policies",
        json={
            "policy_id": "production", "policy_version": "1",
            "min_labeled_samples": 4, "min_operational_events": 4,
            "min_drift_samples": 4, "regression_max_mae": 1.0,
        },
        headers=_headers(),
    )
    assert response.status_code == 201
    result = _evaluate(client, "case-no-classification-threshold")
    assert result.status_code == 201
    # A measured drift signal warrants a warning, but missing task-specific
    # performance policy must remain explicitly insufficient, never healthy.
    assert result.json()["status"] == "warning"
    assert result.json()["evidence"]["performance"]["decision_state"] == "insufficient_evidence"
    assert result.json()["evidence"]["performance"]["reason"] == (
        "binary_classification_evidence_or_policy_threshold_missing"
    )


def test_policy_versions_are_immutable_and_threshold_order_is_validated(tmp_path):
    client = _client(tmp_path / "policy.db")
    _register(client)
    created = _policy(client)
    assert created.status_code == 201
    changed = _policy(client, minimum_accuracy=0.9)
    assert changed.status_code == 409
    invalid = client.post(
        "/api/v1/models/risk/versions/v1/investigation-policies",
        json={
            "policy_id": "bad", "policy_version": "1",
            "drift_warning_psi": 0.3, "drift_critical_psi": 0.2,
            "failure_rate_warning": 0.1, "failure_rate_critical": 0.2,
            "classification_min_accuracy": 0.8,
        },
        headers=_headers(),
    )
    assert invalid.status_code == 422


def test_audit_events_are_append_only_and_hash_chain_detects_tampering(tmp_path):
    store = SQLiteEventStore(tmp_path / "audit.db")
    store.register_model(
        model_id="m", display_name="Model", created_at="2026-12-11T00:00:00Z",
    )
    store.register_model_version(
        model_id="m", version="v1", created_at="2026-12-11T00:00:00Z",
    )
    store.save_investigation_policy(
        model_id="m", model_version="v1", policy_id="p", policy_version="1",
        created_at="2026-12-11T00:00:00Z",
        policy={"classification_min_accuracy": 0.9},
    )
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with store._connection:
            store._connection.execute("UPDATE investigation_policies SET policy_json = '{}'")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with store._connection:
            store._connection.execute("DELETE FROM investigation_policies")
    store.record_investigation(
        investigation_id="case", model_id="m", model_version="v1",
        created_at="2026-12-11T00:00:00Z",
        window_start="2026-12-10T00:00:00Z",
        window_end="2026-12-11T00:00:00Z",
        status="warning", rationale="drift signal",
        evidence={"provenance": "test"},
    )
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with store._connection:
            store._connection.execute("UPDATE investigations SET status = 'healthy'")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with store._connection:
            store._connection.execute("DELETE FROM investigations")
    store.record_audit_event(
        occurred_at="2026-12-11T00:00:00Z", actor="local_process",
        action="test.created", model_id="m", model_version="v1",
        entity_type="test", entity_id="one", details={"status": "ok"},
    )
    assert store.verify_audit_chain()["valid"] is True
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with store._connection:
            store._connection.execute("UPDATE audit_events SET action = 'tampered'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with store._connection:
            store._connection.execute("DELETE FROM audit_events")
    with store._connection:
        store._connection.execute("DROP TRIGGER audit_events_no_update")
        store._connection.execute("UPDATE audit_events SET action = 'tampered'")
    assert store.verify_audit_chain()["valid"] is False
    store.close()
