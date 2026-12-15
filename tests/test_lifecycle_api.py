from modelguard.api import create_app


API_KEY = "integration-test-modelguard-key-with-32-bytes"


def client_for(path):
    from fastapi.testclient import TestClient
    return TestClient(create_app(str(path), api_key=API_KEY))


def setup_model(client):
    headers = {"Authorization": f"Bearer {API_KEY}"}
    assert client.post("/api/v1/models", headers=headers,
                       json={"model_id": "risk", "display_name": "Risk"}).status_code == 201
    assert client.post("/api/v1/models/risk/versions", headers=headers,
                       json={"version": "1"}).status_code == 201
    return headers


def test_retention_api_enforces_expiry_and_preserves_audit(tmp_path):
    client = client_for(tmp_path / "retention-api.db")
    headers = setup_model(client)
    event = {
        "event_id": "old-event", "model_id": "risk", "model_version": "1",
        "prediction_id": "old-prediction", "occurred_at": "2020-01-01T00:00:00Z",
        "prediction": {"score": 0.8},
    }
    assert client.post("/api/v1/predictions", headers=headers, json=event).status_code == 200
    assert client.post("/api/v1/labels", headers=headers, json={
        "model_id": "risk", "prediction_id": "old-prediction",
        "label": 1, "observed_at": "2020-02-01T00:00:00Z",
    }).status_code == 200
    policy = client.post("/api/v1/retention/policies", headers=headers, json={
        "data_class": "prediction_events", "policy_version": "v1",
        "retention_days": 30, "enabled": True,
    })
    assert policy.status_code == 201
    result = client.post("/api/v1/retention/apply", headers=headers, json={
        "data_class": "prediction_events", "policy_version": "v1",
    })
    assert result.status_code == 200
    assert result.json()["deleted_count"] == 1
    assert client.get("/api/v1/security/audit/verify", headers=headers).json()["valid"] is True


def test_retraining_authorization_is_separate_and_requires_human_approval(tmp_path):
    client = client_for(tmp_path / "lifecycle-api.db")
    headers = setup_model(client)
    client.app.state.event_store.record_investigation(
        investigation_id="inv-1", model_id="risk", model_version="1",
        created_at="2026-12-14T12:00:00Z",
        window_start="2026-12-13T00:00:00Z",
        window_end="2026-12-14T00:00:00Z",
        status="degraded", rationale="persisted server evaluation",
        evidence={
            "provenance": "server_recomputed_from_persisted_event_store_snapshot",
            "performance": {"decision_state": "degraded", "labeled_count": 200},
        },
    )
    request = {
        "request_id": "train-1", "model_id": "risk", "model_version": "1",
        "investigation_id": "inv-1",
        "policy_id": "production", "policy_version": "4", "enabled": True,
        "min_labeled_samples": 100, "cooldown_seconds": 0,
    }
    authorized = client.post("/api/v1/lifecycle/retraining/authorize",
                             headers=headers, json=request)
    assert authorized.status_code == 201
    assert authorized.json()["status"] == "eligible_for_approval"
    assert client.post("/api/v1/lifecycle/retraining/train-1/approve",
                       headers=headers, json={"reason": "reviewed evidence"}).status_code == 200

    client.app.state.event_store.record_investigation(
        investigation_id="inv-drift", model_id="risk", model_version="1",
        created_at="2026-12-14T12:01:00Z",
        window_start="2026-12-13T00:00:00Z",
        window_end="2026-12-14T00:00:00Z", status="degraded",
        rationale="drift without performance regression",
        evidence={
            "provenance": "server_recomputed_from_persisted_event_store_snapshot",
            "performance": {"decision_state": "healthy", "labeled_count": 200},
        },
    )
    drift_only = dict(request, request_id="train-drift-only", investigation_id="inv-drift")
    denied = client.post("/api/v1/lifecycle/retraining/authorize",
                         headers=headers, json=drift_only)
    assert denied.status_code == 201
    assert denied.json()["status"] == "denied"
    assert "performance_degradation_required" in denied.json()["reasons"]




def test_candidate_validation_and_canary_never_authorize_promotion(tmp_path):
    client = client_for(tmp_path / "candidate-api.db")
    headers = setup_model(client)
    validation = client.post("/api/v1/lifecycle/candidates/validate", headers=headers, json={
        "candidate_id": "risk-v2", "model_id": "risk",
        "incumbent_metrics": {"f1": 0.9}, "candidate_metrics": {"f1": 0.93},
        "constraints": {"f1": {"minimum": 0.85, "max_regression": 0.02}},
        "candidate_sample_size": 500, "minimum_sample_size": 100,
    })
    assert validation.status_code == 201
    assert validation.json()["status"] == "approved"
    assert validation.json()["deployment_authorized"] is False

    canary = client.post("/api/v1/lifecycle/canary/check", headers=headers, json={
        "deployment_id": "deploy-1", "model_id": "risk",
        "minimum_requests": 100, "maximum_error_rate": 0.02,
        "maximum_p95_latency_ms": 200, "maximum_regression": 0.05,
        "requests": 20, "errors": 0, "p95_latency_ms": 50, "regression": 0,
    })
    assert canary.status_code == 201
    assert canary.json()["status"] == "inconclusive"
    assert canary.json()["promotion_authorized"] is False
    assert client.get("/api/v1/lifecycle/audit/verify", headers=headers).json()["valid"] is True


def test_feature_payload_retention_is_independent_and_respects_legal_holds(tmp_path):
    client = client_for(tmp_path / "feature-retention.db")
    headers = setup_model(client)
    schema = {
        "type": "object",
        "required": ["age"],
        "properties": {"age": {"type": "integer", "minimum": 0}},
        "additionalProperties": False,
    }
    registered = client.post(
        "/api/v1/models/risk/versions/1/feature-schemas",
        headers=headers,
        json={"schema_version": "features-v1", "schema": schema},
    )
    assert registered.status_code == 201

    for event_id, prediction_id in (
        ("feature-expire", "prediction-expire"),
        ("feature-held", "prediction-held"),
    ):
        response = client.post("/api/v1/predictions", headers=headers, json={
            "event_id": event_id, "model_id": "risk", "model_version": "1",
            "prediction_id": prediction_id, "occurred_at": "2020-01-01T00:00:00Z",
            "prediction": 1, "features": {"age": 42}, "schema_version": "features-v1",
        })
        assert response.status_code == 200

    hold = client.post("/api/v1/retention/holds", headers=headers, json={
        "event_id": "feature-held", "reason_code": "incident_hold",
    })
    assert hold.status_code == 201

    policy = client.post("/api/v1/retention/policies", headers=headers, json={
        "data_class": "feature_payloads", "policy_version": "features-v1",
        "retention_days": 30, "enabled": True,
    })
    assert policy.status_code == 201
    applied = client.post("/api/v1/retention/apply", headers=headers, json={
        "data_class": "feature_payloads", "policy_version": "features-v1",
    })
    assert applied.status_code == 200
    assert applied.json()["deleted_count"] == 1

    store = client.app.state.event_store
    expired = store._connection.execute(
        "SELECT features_json FROM prediction_events WHERE event_id='feature-expire'"
    ).fetchone()
    held = store._connection.execute(
        "SELECT features_json FROM prediction_events WHERE event_id='feature-held'"
    ).fetchone()
    assert expired["features_json"] is None
    assert held["features_json"] == '{"age":42}'
    # Feature expiry must not delete prediction events or their linked labels.
    total = store._connection.execute(
        "SELECT COUNT(*) FROM prediction_events WHERE event_id IN ('feature-expire','feature-held')"
    ).fetchone()[0]
    assert total == 2
    assert client.get("/api/v1/security/audit/verify", headers=headers).json()["valid"] is True
