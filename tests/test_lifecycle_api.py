from modelguard.api import create_app


API_KEY = "integration-test-modelguard-key-with-32-bytes"


def client_for(path, *, retraining_policy_enabled=True, retraining_cooldown_seconds=0):
    from fastapi.testclient import TestClient
    return TestClient(create_app(
        str(path), api_key=API_KEY,
        retraining_policy_id="integration-managed",
        retraining_policy_version="test-1",
        retraining_policy_enabled=retraining_policy_enabled,
        retraining_min_labeled_samples=4,
        retraining_cooldown_seconds=retraining_cooldown_seconds,
    ))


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
    # Caller-supplied policy identity/thresholds in the request are ignored;
    # the returned identity is the deployment-owned policy frozen at startup.
    assert authorized.json()["policy_id"] == "integration-managed"
    assert authorized.json()["policy_version"] == "test-1"
    self_approval = client.post(
        "/api/v1/lifecycle/retraining/train-1/approve",
        headers=headers, json={"reason": "requester cannot approve"},
    )
    assert self_approval.status_code == 409

    issued = client.post(
        "/api/v1/security/api-keys", headers=headers, json={"role": "admin"},
    )
    assert issued.status_code == 201
    approver_headers = {
        "Authorization": f"Bearer {issued.json()['api_key']}",
    }
    approval = client.post(
        "/api/v1/lifecycle/retraining/train-1/approve",
        headers=approver_headers, json={"reason": "independent review completed"},
    )
    assert approval.status_code == 200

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



def test_retraining_cannot_be_enabled_by_authorization_caller(tmp_path):
    client = client_for(
        tmp_path / "lifecycle-disabled.db", retraining_policy_enabled=False,
    )
    headers = setup_model(client)
    client.app.state.event_store.record_investigation(
        investigation_id="inv-disabled", model_id="risk", model_version="1",
        created_at="2026-12-14T12:00:00Z",
        window_start="2026-12-13T00:00:00Z",
        window_end="2026-12-14T00:00:00Z", status="degraded",
        rationale="persisted server evaluation",
        evidence={
            "provenance": "server_recomputed_from_persisted_event_store_snapshot",
            "performance": {"decision_state": "degraded", "labeled_count": 500},
        },
    )
    response = client.post("/api/v1/lifecycle/retraining/authorize", headers=headers, json={
        "request_id": "caller-enable-attempt", "model_id": "risk",
        "model_version": "1", "investigation_id": "inv-disabled",
        "policy_id": "attacker-policy", "policy_version": "999",
        "enabled": True, "min_labeled_samples": 1, "cooldown_seconds": 0,
    })
    assert response.status_code == 201
    assert response.json()["status"] == "denied"
    assert "retraining_disabled" in response.json()["reasons"]
    assert response.json()["policy_id"] == "integration-managed"
    assert response.json()["policy_version"] == "test-1"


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
    assert validation.json()["decision_context"]["evidence_source"] == "caller_supplied_metrics"
    assert validation.json()["decision_context"]["minimum_sample_size"] == 100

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


def test_public_api_evidence_to_retraining_and_candidate_gates_end_to_end(tmp_path):
    """Exercise the real ingestion -> evaluation -> authorization API path."""
    client = client_for(tmp_path / "evidence-to-lifecycle.db")
    headers = setup_model(client)

    policy = {
        "policy_id": "production",
        "policy_version": "v1",
        "min_labeled_samples": 4,
        "min_operational_events": 1,
        "min_drift_samples": 1,
        "drift_warning_psi": 0.1,
        "drift_critical_psi": 0.25,
        "failure_rate_warning": 0.05,
        "failure_rate_critical": 0.2,
        "max_p95_latency_ms": 1000,
        "classification_min_accuracy": 0.9,
    }
    created_policy = client.post(
        "/api/v1/models/risk/versions/1/investigation-policies",
        headers=headers, json=policy,
    )
    assert created_policy.status_code == 201

    baseline = {
        "amount": {
            "kind": "numeric", "edges": [0, 10, 20], "counts": [50, 50],
        },
    }
    profile = client.post(
        "/api/v1/models/risk/versions/1/reference-profiles",
        headers=headers, json={"profile_id": "baseline-v1", "features": baseline},
    )
    assert profile.status_code == 201

    def add_window(window_id, start_date, end_date, labels, predictions):
        start = f"{start_date}T00:00:00Z"
        end = f"{end_date}T00:00:00Z"
        for index, (prediction, label) in enumerate(zip(predictions, labels)):
            occurred = f"{start_date}T10:{index:02d}:00Z"
            observed = f"{end_date}T10:{index:02d}:00Z"
            event = {
                "event_id": f"{window_id}-event-{index}",
                "model_id": "risk", "model_version": "1",
                "prediction_id": f"{window_id}-prediction-{index}",
                "occurred_at": occurred, "prediction": prediction,
                "confidence": 0.8,
            }
            accepted = client.post("/api/v1/predictions", headers=headers, json=event)
            assert accepted.status_code == 200
            attached = client.post("/api/v1/labels", headers=headers, json={
                "model_id": "risk",
                "prediction_id": event["prediction_id"],
                "label": label, "observed_at": observed,
            })
            assert attached.status_code == 200

        operational = client.post("/api/v1/operational-events", headers=headers, json={
            "event_id": f"{window_id}-operation",
            "model_id": "risk", "model_version": "1",
            "component": "inference", "status": "ok",
            "occurred_at": f"{start_date}T11:00:00Z",
            "latency_ms": 30,
        })
        assert operational.status_code == 201
        return start, end, f"{end_date}T23:59:59Z"

    def evaluate(investigation_id, window, current_features):
        start, end, labels_as_of = window
        response = client.post("/api/v1/investigations/evaluate", headers=headers, json={
            "investigation_id": investigation_id,
            "model_id": "risk", "model_version": "1",
            "policy_id": "production", "policy_version": "v1",
            "profile_id": "baseline-v1",
            "performance_kind": "classification",
            "window_start": start, "window_end": end,
            "labels_as_of": labels_as_of,
            "current_features": current_features,
        })
        assert response.status_code == 201
        assert response.json()["evidence"]["provenance"] == (
            "server_recomputed_from_persisted_event_store_snapshot"
        )
        return response.json()

    def authorize(investigation_id, request_id):
        return client.post("/api/v1/lifecycle/retraining/authorize", headers=headers, json={
            "request_id": request_id,
            "model_id": "risk", "model_version": "1",
            "investigation_id": investigation_id,
            "policy_id": "retraining", "policy_version": "v1",
            "enabled": True, "min_labeled_samples": 4,
            "cooldown_seconds": 0,
        })

    # Confirmed performance degradation from public ingestion and label APIs.
    degraded_window = add_window(
        "degraded", "2026-12-10", "2026-12-11",
        labels=[0, 1, 0, 1], predictions=[1, 0, 1, 0],
    )
    degraded = evaluate("inv-degraded", degraded_window, baseline)
    assert degraded["status"] == "degraded"
    assert degraded["evidence"]["performance"]["decision_state"] == "degraded"
    assert degraded["evidence"]["drift"]["status"] == "within_threshold"
    assert degraded["evidence"]["operations"]["status"] == "healthy"

    eligible = authorize("inv-degraded", "train-degraded")
    assert eligible.status_code == 201
    assert eligible.json()["status"] == "eligible_for_approval"
    issued = client.post(
        "/api/v1/security/api-keys", headers=headers, json={"role": "admin"},
    )
    assert issued.status_code == 201
    approver_headers = {"Authorization": f"Bearer {issued.json()['api_key']}"}
    approved = client.post(
        "/api/v1/lifecycle/retraining/train-degraded/approve",
        headers=approver_headers, json={"reason": "independent review of persisted degraded evidence"},
    )
    assert approved.status_code == 200

    # A candidate can pass validation and a canary check, but neither promotes it.
    validation = client.post("/api/v1/lifecycle/candidates/validate", headers=headers, json={
        "candidate_id": "risk-candidate-e2e", "model_id": "risk",
        "incumbent_metrics": {"f1": 0.90},
        "candidate_metrics": {"f1": 0.94},
        "constraints": {"f1": {"minimum": 0.85, "max_regression": 0.02}},
        "candidate_sample_size": 500, "minimum_sample_size": 100,
    })
    assert validation.status_code == 201
    assert validation.json()["status"] == "approved"
    assert validation.json()["deployment_authorized"] is False
    canary = client.post("/api/v1/lifecycle/canary/check", headers=headers, json={
        "deployment_id": "risk-canary-e2e", "model_id": "risk",
        "minimum_requests": 100, "maximum_error_rate": 0.02,
        "maximum_p95_latency_ms": 200, "maximum_regression": 0.05,
        "requests": 100, "errors": 0, "p95_latency_ms": 50, "regression": 0,
    })
    assert canary.status_code == 201
    assert canary.json()["promotion_authorized"] is False

    # Drift without task-performance degradation must not authorize retraining.
    drift_window = add_window(
        "drift-only", "2026-12-12", "2026-12-13",
        labels=[0, 1, 0, 1], predictions=[0, 1, 0, 1],
    )
    shifted = {"amount": {
        "kind": "numeric", "edges": [0, 10, 20], "counts": [0, 100],
    }}
    drift_only = evaluate("inv-drift-only", drift_window, shifted)
    assert drift_only["evidence"]["performance"]["decision_state"] == "healthy"
    assert drift_only["evidence"]["drift"]["status"] in {"drift_detected", "mixed_evidence"}
    assert drift_only["status"] == "warning"
    denied_drift = authorize("inv-drift-only", "train-drift-only")
    assert denied_drift.status_code == 201
    assert denied_drift.json()["status"] == "denied"

    # Insufficient delayed-label evidence also fails closed.
    insufficient_window = add_window(
        "insufficient", "2026-12-14", "2026-12-15",
        labels=[1], predictions=[1],
    )
    insufficient = evaluate("inv-insufficient", insufficient_window, baseline)
    assert insufficient["evidence"]["performance"]["decision_state"] == "insufficient_evidence"
    denied_insufficient = authorize("inv-insufficient", "train-insufficient")
    assert denied_insufficient.status_code == 201
    assert denied_insufficient.json()["status"] == "denied"

    assert client.get("/api/v1/audit/verify", headers=headers).json()["valid"] is True
    assert client.get("/api/v1/lifecycle/audit/verify", headers=headers).json()["valid"] is True

def test_retraining_cooldown_is_rechecked_when_approving_previously_eligible_requests(tmp_path):
    client = client_for(
        tmp_path / "approval-cooldown.db", retraining_cooldown_seconds=3600,
    )
    headers = setup_model(client)
    for investigation_id in ("inv-first", "inv-second"):
        client.app.state.event_store.record_investigation(
            investigation_id=investigation_id, model_id="risk", model_version="1",
            created_at="2026-12-14T12:00:00Z",
            window_start="2026-12-13T00:00:00Z",
            window_end="2026-12-14T00:00:00Z", status="degraded",
            rationale="server-evaluated performance degradation",
            evidence={
                "provenance": "server_recomputed_from_persisted_event_store_snapshot",
                "performance": {"decision_state": "degraded", "labeled_count": 200},
            },
        )

    def authorize(request_id, investigation_id):
        return client.post(
            "/api/v1/lifecycle/retraining/authorize",
            headers=headers,
            json={
                "request_id": request_id, "model_id": "risk", "model_version": "1",
                "investigation_id": investigation_id,
            },
        )

    first = authorize("train-first", "inv-first")
    second = authorize("train-second", "inv-second")
    assert first.json()["status"] == "eligible_for_approval"
    assert second.json()["status"] == "eligible_for_approval"

    issued = client.post(
        "/api/v1/security/api-keys", headers=headers, json={"role": "admin"},
    )
    approver_headers = {"Authorization": f"Bearer {issued.json()['api_key']}"}
    approved = client.post(
        "/api/v1/lifecycle/retraining/train-first/approve",
        headers=approver_headers, json={"reason": "first independent approval"},
    )
    assert approved.status_code == 200

    blocked = client.post(
        "/api/v1/lifecycle/retraining/train-second/approve",
        headers=approver_headers, json={"reason": "must be blocked by cooldown"},
    )
    assert blocked.status_code == 409
    assert "cooldown" in blocked.json()["detail"]

def test_api_candidate_and_canary_gates_reject_invalid_numeric_types(tmp_path):
    client = client_for(tmp_path / "strict-gates.db")
    headers = setup_model(client)

    invalid_direction = client.post(
        "/api/v1/lifecycle/candidates/validate",
        headers=headers,
        json={
            "candidate_id": "bad-direction", "model_id": "risk",
            "incumbent_metrics": {"f1": 0.9}, "candidate_metrics": {"f1": 0.95},
            "constraints": {"f1": {"higher_is_better": "false"}},
            "candidate_sample_size": 100, "minimum_sample_size": 10,
        },
    )
    assert invalid_direction.status_code == 422

    boolean_sample = client.post(
        "/api/v1/lifecycle/candidates/validate",
        headers=headers,
        json={
            "candidate_id": "boolean-sample", "model_id": "risk",
            "incumbent_metrics": {"f1": 0.9}, "candidate_metrics": {"f1": 0.95},
            "constraints": {"f1": {}},
            "candidate_sample_size": True, "minimum_sample_size": 10,
        },
    )
    assert boolean_sample.status_code == 422

    boolean_metric = client.post(
        "/api/v1/lifecycle/candidates/validate",
        headers=headers,
        json={
            "candidate_id": "boolean-metric", "model_id": "risk",
            "incumbent_metrics": {"f1": True}, "candidate_metrics": {"f1": 0.95},
            "constraints": {"f1": {}},
            "candidate_sample_size": 100, "minimum_sample_size": 10,
        },
    )
    assert boolean_metric.status_code == 422

    infinite_latency = client.post(
        "/api/v1/lifecycle/canary/check",
        headers={**headers, "Content-Type": "application/json"},
        content=(
            '{"deployment_id":"infinite-latency-policy","model_id":"risk",'
            '"minimum_requests":10,"maximum_error_rate":0.02,'
            '"maximum_p95_latency_ms":1e309,"maximum_regression":0.05,'
            '"requests":10,"errors":0,"p95_latency_ms":10,"regression":0}'
        ),
    )
    assert infinite_latency.status_code == 422
