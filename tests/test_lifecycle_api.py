import sqlite3

from modelguard.api import create_app


API_KEY = "integration-test-modelguard-key-with-32-bytes"


def client_for(path, *, retraining_policy_enabled=True, training_adapters=None):
    from fastapi.testclient import TestClient
    return TestClient(create_app(
        str(path), api_key=API_KEY,
        training_adapters=training_adapters,
        retraining_policy_id="integration-managed",
        retraining_policy_version="test-1",
        retraining_policy_enabled=retraining_policy_enabled,
        retraining_min_labeled_samples=4,
        retraining_cooldown_seconds=0,
    ))


def _evaluation_contract():
    return {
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


def setup_model(client):
    headers = {"Authorization": f"Bearer {API_KEY}"}
    assert client.post("/api/v1/models", headers=headers,
                       json={"model_id": "risk", "display_name": "Risk"}).status_code == 201
    assert client.post("/api/v1/models/risk/versions", headers=headers,
                       json={"version": "1"}).status_code == 201
    assert client.post(
        "/api/v1/models/risk/evaluation-contracts", headers=headers,
        json={"contract_id": "eval-v1", "contract": _evaluation_contract()},
    ).status_code == 201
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
            "evaluation_contract": {"status": "bound", "contract_id": "eval-v1"},
            "performance": {"decision_state": "degraded", "labeled_count": 200, "contract_bound": True},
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
    approver_headers = {"Authorization": f"Bearer {issued.json()['api_key']}"}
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
            "evaluation_contract": {"status": "bound", "contract_id": "eval-v1"},
            "performance": {"decision_state": "healthy", "labeled_count": 200, "contract_bound": True},
        },
    )
    drift_only = dict(request, request_id="train-drift-only", investigation_id="inv-drift")
    denied = client.post("/api/v1/lifecycle/retraining/authorize",
                         headers=headers, json=drift_only)
    assert denied.status_code == 201
    assert denied.json()["status"] == "denied"
    assert "performance_degradation_required" in denied.json()["reasons"]



def test_retraining_approval_rechecks_contract_bound_evidence(tmp_path):
    from modelguard.lifecycle import RetrainingPolicy

    client = client_for(tmp_path / "approval-revalidation.db")
    headers = setup_model(client)
    client.app.state.event_store.record_investigation(
        investigation_id="legacy-unbound-approval", model_id="risk", model_version="1",
        created_at="2026-12-14T12:00:00Z",
        window_start="2026-12-13T00:00:00Z",
        window_end="2026-12-14T00:00:00Z",
        status="degraded", rationale="legacy persisted evidence",
        evidence={
            "provenance": "server_recomputed_from_persisted_event_store_snapshot",
            "performance": {"decision_state": "degraded", "labeled_count": 200},
        },
    )
    decision = client.app.state.lifecycle_ledger.authorize_retraining(
        request_id="legacy-unbound-request", workspace_id="default",
        model_id="risk", investigation_id="legacy-unbound-approval",
        requested_by="bootstrap",
        policy=RetrainingPolicy("integration-managed", "test-1", True, 4, cooldown_seconds=0),
        investigation_status="degraded", performance_status="degraded",
        labeled_samples=200,
    )
    assert decision.status == "eligible_for_approval"

    approval = client.post(
        "/api/v1/lifecycle/retraining/legacy-unbound-request/approve",
        headers=headers, json={"reason": "attempt legacy approval"},
    )
    assert approval.status_code == 409
    assert "bound to one registered evaluation contract" in approval.json()["detail"]
    request = client.app.state.lifecycle_ledger.get_retraining_request(
        "legacy-unbound-request", workspace_id="default",
    )
    assert request["status"] == "eligible_for_approval"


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
            "evaluation_contract": {"status": "bound", "contract_id": "eval-v1"},
            "performance": {"decision_state": "degraded", "labeled_count": 500, "contract_bound": True},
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
        "baseline_sample_size": 500, "candidate_sample_size": 500, "minimum_sample_size": 100,
    })
    assert validation.status_code == 201
    assert validation.json()["status"] == "inconclusive"
    assert "trusted_execution_attestation_required" in validation.json()["reasons"]
    assert validation.json()["deployment_authorized"] is False
    assert validation.json()["decision_context"]["evidence_source"] == "caller_supplied_metrics"
    assert validation.json()["decision_context"]["minimum_sample_size"] == 100

    # Unsigned caller-supplied telemetry is not accepted as canary evidence.
    canary = client.post("/api/v1/lifecycle/canary/check", headers=headers, json={
        "deployment_id": "deploy-1", "model_id": "risk", "model_version": "1",
        "window_start": "2026-12-11T00:00:00Z", "window_end": "2026-12-11T01:00:00Z",
        "minimum_requests": 100, "maximum_error_rate": 0.02,
        "maximum_p95_latency_ms": 200, "maximum_regression": 0.05,
        "requests": 20, "errors": 0, "p95_latency_ms": 50, "regression": 0,
    })
    assert canary.status_code == 422
    assert client.get("/api/v1/lifecycle/audit/verify", headers=headers).json()["valid"] is True

def test_signed_evaluation_and_canary_evidence_enable_local_pointer_promotion(tmp_path, monkeypatch):
    import base64
    import hashlib
    import json
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from modelguard.attestation import canonical_attestation_message

    client = client_for(tmp_path / "signed-local-deployment.db")
    headers = setup_model(client)
    assert client.post(
        "/api/v1/models/risk/versions", headers=headers, json={"version": "2"},
    ).status_code == 201

    artifact_digests = {}
    for version, artifact_bytes in (
        ("1", b"trusted-incumbent-artifact-v1"),
        ("2", b"trusted-candidate-artifact-v2"),
    ):
        uploaded_artifact = client.post(
            f"/api/v1/models/risk/versions/{version}/artifact",
            headers={**headers, "Content-Type": "application/octet-stream"},
            content=artifact_bytes,
        )
        assert uploaded_artifact.status_code == 201, uploaded_artifact.text
        artifact_digests[version] = uploaded_artifact.json()["sha256"]

    evaluation_key = Ed25519PrivateKey.generate()
    evaluation_public = evaluation_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw,
    )
    monkeypatch.setenv("MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON", json.dumps({
        "default": {"eval-key": base64.b64encode(evaluation_public).decode("ascii")}
    }))
    members = ["sha256:" + f"{index + 1:064x}" for index in range(4)]
    contract = client.app.state.event_store.get_evaluation_contract(
        workspace_id="default", model_id="risk", contract_id="eval-v1",
    )
    assert contract is not None

    def create_run(version, run_id, predictions):
        for index, prediction in enumerate(predictions):
            prediction_id = f"{version}-prediction-{index}"
            accepted = client.post("/api/v1/predictions", headers=headers, json={
                "event_id": f"{version}-event-{index}",
                "model_id": "risk", "model_version": version,
                "prediction_id": prediction_id,
                "occurred_at": f"2026-12-11T10:0{index}:00Z",
                "prediction": prediction, "evaluation_contract_id": "eval-v1",
                "cohort_member_fingerprint": members[index],
            })
            assert accepted.status_code == 200
            labeled = client.post("/api/v1/labels", headers=headers, json={
                "model_id": "risk", "prediction_id": prediction_id,
                "label": 0, "observed_at": f"2026-12-12T10:0{index}:00Z",
            })
            assert labeled.status_code == 200

        events = client.app.state.event_store.prediction_window(
            model_id="risk", model_version=version,
            start="2026-12-11T00:00:00Z", end="2026-12-12T00:00:00Z",
            labels_as_of="2026-12-13T00:00:00Z",
        )
        labeled_events = [event for event in events if event["label"] is not None]
        snapshot = [{
            "event_id": event["event_id"],
            "prediction_id": event["prediction_id"],
            "occurred_at": event["occurred_at"],
            "label_revision": event["label_revision"],
            "label_observed_at": event["label_observed_at"],
            "prediction": event["prediction"], "label": event["label"],
            "contract_fingerprint": event["contract_fingerprint"],
            "cohort_member_fingerprint": event["cohort_member_fingerprint"],
        } for event in labeled_events]
        snapshot_fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
        cohort_fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(sorted(members), separators=(",", ":")).encode()
        ).hexdigest()
        evaluator_version = "1.0.0"
        evaluator_image_digest = "sha256:" + "a" * 64
        fields = {
            "schema_version": 1, "workspace_id": "default", "model_id": "risk",
            "model_version": version, "run_id": run_id,
            "contract_fingerprint": contract["fingerprint"],
            "performance_kind": "classification",
            "window_start": "2026-12-11T00:00:00Z",
            "window_end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "sample_count": len(labeled_events),
            "snapshot_fingerprint": snapshot_fingerprint,
            "cohort_fingerprint": cohort_fingerprint,
            "model_artifact_sha256": artifact_digests[version],
            "evaluator_version": evaluator_version,
            "evaluator_image_digest": evaluator_image_digest,
        }
        signature = base64.b64encode(
            evaluation_key.sign(canonical_attestation_message(fields))
        ).decode("ascii")
        response = client.post(
            "/api/v1/models/risk/evaluation-runs", headers=headers,
            json={
                "run_id": run_id, "model_version": version,
                "contract_id": "eval-v1", "performance_kind": "classification",
                "window_start": "2026-12-11T00:00:00Z",
                "window_end": "2026-12-12T00:00:00Z",
                "labels_as_of": "2026-12-13T00:00:00Z",
                "minimum_sample_size": 4,
                "execution_attestation": {
                    "key_id": "eval-key", "signature": signature,
                    "evaluator_version": evaluator_version,
                    "evaluator_image_digest": evaluator_image_digest,
                },
            },
        )
        assert response.status_code == 201, response.text
        assert response.json()["run"]["execution_attestation_verified"] is True

    create_run("1", "incumbent-run", [1, 0, 1, 0])
    create_run("2", "candidate-run", [0, 0, 0, 0])
    validation = client.post("/api/v1/lifecycle/candidates/validate", headers=headers, json={
        "candidate_id": "risk-v2-trusted", "model_id": "risk",
        "incumbent_run_id": "incumbent-run", "candidate_run_id": "candidate-run",
        "constraints": {"accuracy": {"minimum": 0.9, "max_regression": 0.05}},
        "minimum_sample_size": 4,
    })
    assert validation.status_code == 201, validation.text
    assert validation.json()["status"] == "approved"

    artifact_digest = artifact_digests["2"]

    # Establish a previously serving incumbent through the same trusted local
    # controller gates so the API acceptance journey can verify a real rollback.
    controller = client.app.state.deployment_controller
    deployment_model = f"{hashlib.sha256(b'default').hexdigest()[:16]}-{hashlib.sha256(b'risk').hexdigest()[:24]}"
    controller.record_verified_candidate_validation(
        deployment_model, "1", status="approved", reasons=(),
        comparisons={"accuracy": {"incumbent": 0.75, "candidate": 1.0}},
        evidence_refs=("incumbent-run", "candidate-run"), validated_by="bootstrap-operator",
    )
    controller.record_canary(
        deployment_model, "1", deployment_id="incumbent-seed-canary",
        checked_by="bootstrap-operator", requests=200, errors=0,
        p95_latency_ms=50, regression=0, minimum_requests=100,
        maximum_error_rate=0.02, maximum_p95_latency_ms=200,
        maximum_regression=0.05,
        attestation_fingerprint="sha256:" + "d" * 64,
        window_start="2026-12-11T00:00:00Z",
        window_end="2026-12-11T01:00:00Z",
    )
    seed_approval = controller.approve_candidate(
        deployment_model, "1", canary_deployment_id="incumbent-seed-canary",
        approved_by="bootstrap-operator", reason="seed trusted incumbent pointer",
    )
    assert controller.promote(
        deployment_model, "1", approval_id=seed_approval,
    )["current_version"] == "1"

    canary_key = Ed25519PrivateKey.generate()
    canary_public = canary_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw,
    )
    monkeypatch.setenv("MODELGUARD_CANARY_TRUSTED_KEYS_JSON", json.dumps({
        "default": {"canary-agent": base64.b64encode(canary_public).decode("ascii")}
    }))
    from datetime import datetime, timedelta, timezone
    canary_end = datetime.now(timezone.utc).replace(microsecond=0)
    canary_start = canary_end - timedelta(hours=1)
    canary_window_start = canary_start.isoformat().replace("+00:00", "Z")
    canary_window_end = canary_end.isoformat().replace("+00:00", "Z")
    telemetry_fields = {
        "schema_version": 1, "workspace_id": "default",
        "deployment_id": "risk-v2-canary", "model_id": "risk", "model_version": "2",
        "window_start": canary_window_start,
        "window_end": canary_window_end,
        "requests": 200, "errors": 0, "p95_latency_ms": 50.0, "regression": 0.0,
        "minimum_requests": 100, "maximum_error_rate": 0.02,
        "maximum_p95_latency_ms": 200.0, "maximum_regression": 0.05,
        "agent_version": "1.0.0", "agent_image_digest": "sha256:" + "b" * 64,
        "artifact_sha256": artifact_digest,
    }
    telemetry_signature = base64.b64encode(
        canary_key.sign(canonical_attestation_message(telemetry_fields))
    ).decode("ascii")
    canary = client.post("/api/v1/lifecycle/canary/check", headers=headers, json={
        "deployment_id": "risk-v2-canary", "model_id": "risk", "model_version": "2",
        "window_start": telemetry_fields["window_start"],
        "window_end": telemetry_fields["window_end"],
        "minimum_requests": 100, "maximum_error_rate": 0.02,
        "maximum_p95_latency_ms": 200, "maximum_regression": 0.05,
        "requests": 200, "errors": 0, "p95_latency_ms": 50, "regression": 0,
        "telemetry_attestation": {
            "key_id": "canary-agent", "signature": telemetry_signature,
            "agent_version": "1.0.0", "agent_image_digest": "sha256:" + "b" * 64,
        },
    })
    assert canary.status_code == 201, canary.text
    assert canary.json()["status"] == "passed"
    assert canary.json()["telemetry_attestation_verified"] is True

    deployment_controller = client.app.state.deployment_controller
    workspace_digest = hashlib.sha256(b"default").hexdigest()[:16]
    model_digest = hashlib.sha256(b"risk").hexdigest()[:24]
    scoped_model = f"{workspace_digest}-{model_digest}"
    artifact_row = deployment_controller.db.execute(
        "SELECT path FROM artifacts WHERE model_id=? AND version=?",
        (scoped_model, "2"),
    ).fetchone()
    artifact_path = deployment_controller._artifact_path(artifact_row["path"])
    original_artifact = artifact_path.read_bytes()
    artifact_path.write_bytes(b"tampered-artifact")
    rejected_tamper = client.post("/api/v1/lifecycle/deployments/approve", headers=headers, json={
        "candidate_id": "risk-v2-trusted", "model_id": "risk", "model_version": "2",
        "canary_deployment_id": "risk-v2-canary",
        "reason": "attempt with tampered candidate bytes",
    })
    assert rejected_tamper.status_code == 409
    artifact_path.write_bytes(original_artifact)

    approved = client.post("/api/v1/lifecycle/deployments/approve", headers=headers, json={
        "candidate_id": "risk-v2-trusted", "model_id": "risk", "model_version": "2",
        "canary_deployment_id": "risk-v2-canary",
        "reason": "signed candidate evaluation and canary evidence passed",
    })
    assert approved.status_code == 201, approved.text
    promoted = client.post("/api/v1/lifecycle/deployments/promote", headers=headers, json={
        "model_id": "risk", "model_version": "2",
        "approval_id": approved.json()["approval_id"],
    })
    assert promoted.status_code == 201, promoted.text
    assert promoted.json()["serving_runtime_changed"] is False
    state = client.get("/api/v1/lifecycle/deployments/risk", headers=headers)
    assert state.status_code == 200
    assert state.json()["current"]["version"] == "2"
    assert "artifact_path" not in state.json()["current"]
    rolled_back = client.post(
        "/api/v1/lifecycle/deployments/risk/rollback", headers=headers,
        json={"reason": "acceptance test: verify checksum-protected rollback"},
    )
    assert rolled_back.status_code == 201, rolled_back.text
    assert rolled_back.json()["model_version"] == "1"
    assert rolled_back.json()["rollback_version"] == "2"
    assert rolled_back.json()["serving_runtime_changed"] is False
    restored_state = client.get("/api/v1/lifecycle/deployments/risk", headers=headers)
    assert restored_state.status_code == 200
    assert restored_state.json()["current"]["version"] == "1"
    deployment_audit = client.get(
        "/api/v1/lifecycle/deployments/risk/audit", headers=headers,
    )
    assert deployment_audit.status_code == 200
    assert {event["action"] for event in deployment_audit.json()["events"]} >= {
        "validate", "canary", "approve", "promote", "rollback",
    }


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

    def add_window(window_id, start_date, end_date, labels, predictions, bound=True):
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
            if bound:
                event["evaluation_contract_id"] = "eval-v1"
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
            "profile_id": "baseline-v1", "contract_id": "eval-v1",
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
        "baseline_sample_size": 500, "candidate_sample_size": 500, "minimum_sample_size": 100,
    })
    assert validation.status_code == 201
    assert validation.json()["status"] == "inconclusive"
    assert "trusted_execution_attestation_required" in validation.json()["reasons"]
    assert validation.json()["deployment_authorized"] is False
    unsigned_canary = client.post("/api/v1/lifecycle/canary/check", headers=headers, json={
        "deployment_id": "risk-canary-e2e", "model_id": "risk", "model_version": "1",
        "window_start": "2026-12-11T00:00:00Z", "window_end": "2026-12-11T01:00:00Z",
        "minimum_requests": 100, "maximum_error_rate": 0.02,
        "maximum_p95_latency_ms": 200, "maximum_regression": 0.05,
        "requests": 100, "errors": 0, "p95_latency_ms": 50, "regression": 0,
    })
    assert unsigned_canary.status_code == 422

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

    # Fully labeled legacy events without a contract binding cannot authorize retraining.
    unbound_window = add_window(
        "unbound", "2026-12-15", "2026-12-16",
        labels=[0, 1, 0, 1], predictions=[1, 0, 1, 0], bound=False,
    )
    unbound = evaluate("inv-unbound", unbound_window, baseline)
    assert unbound["evidence"]["evaluation_contract"]["status"] == "coverage_missing_or_mixed"
    assert unbound["evidence"]["performance"]["decision_state"] == "insufficient_evidence"
    denied_unbound = authorize("inv-unbound", "train-unbound")
    assert denied_unbound.status_code == 422
    assert "registered evaluation contract" in denied_unbound.json()["detail"]

    assert client.get("/api/v1/audit/verify", headers=headers).json()["valid"] is True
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


def test_candidate_and_canary_api_reject_boolean_or_fractional_counts(tmp_path):
    client = client_for(tmp_path / "strict-lifecycle-inputs.db")
    headers = setup_model(client)
    invalid_candidate = client.post(
        "/api/v1/lifecycle/candidates/validate",
        headers=headers,
        json={
            "candidate_id": "bool-sample", "model_id": "risk",
            "incumbent_metrics": {"accuracy": 0.9},
            "candidate_metrics": {"accuracy": 0.95},
            "constraints": {"accuracy": {"minimum": 0.8}},
            "candidate_sample_size": True, "minimum_sample_size": 10,
        },
    )
    assert invalid_candidate.status_code == 422
    invalid_canary = client.post(
        "/api/v1/lifecycle/canary/check",
        headers=headers,
        json={
            "deployment_id": "fractional-requests", "model_id": "risk",
            "model_version": "1", "window_start": "2026-12-14T00:00:00Z",
            "window_end": "2026-12-15T00:00:00Z", "minimum_requests": 1,
            "maximum_error_rate": 0.1, "maximum_p95_latency_ms": 100,
            "maximum_regression": 0.1, "requests": 1.5, "errors": 0,
            "p95_latency_ms": 10, "regression": 0,
            "telemetry_attestation": {
                "key_id": "not-used", "signature": "not-used",
                "agent_version": "test", "agent_image_digest": "sha256:" + "a" * 64,
            },
        },
    )
    assert invalid_canary.status_code == 422


def test_retraining_authorization_binds_exact_dataset_and_adapter_plan(tmp_path):
    class Adapter:
        adapter_id = "cpu-tabular"
        version = "1.0"
        isolation_mode = "container"
        network_access = False
        enforces_resource_limits = True

        def run(self, **kwargs):
            raise AssertionError("API authorization test must not execute a trainer")

    client = client_for(
        tmp_path / "training-plan-api.db",
        training_adapters={"cpu-tabular": Adapter()},
    )
    headers = setup_model(client)
    snapshot = client.post("/api/v1/training/datasets", headers=headers, json={
        "snapshot_id": "risk-dataset-1", "model_id": "risk", "model_version": "1",
        "source_id": "warehouse/risk/2026-12-14",
        "content_sha256": "sha256:" + "d" * 64, "sample_count": 250,
        "window_start": "2026-12-01T00:00:00Z",
        "window_end": "2026-12-14T00:00:00Z",
        "label_cutoff": "2026-12-20T00:00:00Z",
        "evaluation_contract_id": "eval-v1",
    })
    assert snapshot.status_code == 201
    client.app.state.event_store.record_investigation(
        investigation_id="inv-plan", model_id="risk", model_version="1",
        created_at="2026-12-14T12:00:00Z",
        window_start="2026-12-13T00:00:00Z",
        window_end="2026-12-14T00:00:00Z", status="degraded",
        rationale="persisted contract-bound performance degradation",
        evidence={
            "provenance": "server_recomputed_from_persisted_event_store_snapshot",
            "evaluation_contract": {"status": "bound", "contract_id": "eval-v1"},
            "performance": {"decision_state": "degraded", "labeled_count": 200, "contract_bound": True},
        },
    )
    authorization = client.post("/api/v1/lifecycle/retraining/authorize", headers=headers, json={
        "request_id": "train-plan-1", "model_id": "risk", "model_version": "1",
        "investigation_id": "inv-plan",
        "training_plan": {
            "snapshot_id": "risk-dataset-1", "adapter_id": "cpu-tabular",
            "candidate_version": "2", "config": {"max_depth": 3},
        },
    })
    assert authorization.status_code == 201
    assert authorization.json()["training_plan_bound"] is True
    issued = client.post(
        "/api/v1/security/api-keys", headers=headers, json={"role": "admin"},
    )
    assert issued.status_code == 201
    approver_headers = {"Authorization": f"Bearer {issued.json()['api_key']}"}
    approved = client.post(
        "/api/v1/lifecycle/retraining/train-plan-1/approve",
        headers=approver_headers, json={"reason": "approve exact training plan"},
    )
    assert approved.status_code == 200
    queued = client.post(
        "/api/v1/lifecycle/retraining/train-plan-1/jobs", headers=headers,
        json={
            "snapshot_id": "risk-dataset-1", "adapter_id": "cpu-tabular",
            "candidate_version": "2", "idempotency_key": "risk-plan-job-1",
            "config": {"max_depth": 3},
        },
    )
    assert queued.status_code == 202
    assert queued.json()["status"] == "queued"
    changed = client.post(
        "/api/v1/lifecycle/retraining/train-plan-1/jobs", headers=headers,
        json={
            "snapshot_id": "risk-dataset-1", "adapter_id": "cpu-tabular",
            "candidate_version": "2", "idempotency_key": "risk-plan-job-2",
            "config": {"max_depth": 4},
        },
    )
    assert changed.status_code == 409
    stored = client.app.state.lifecycle_ledger.get_retraining_request(
        "train-plan-1", workspace_id="default",
    )
    assert stored["training_plan"]["config"] == {"max_depth": 3}
    try:
        client.app.state.lifecycle_ledger.db.execute(
            "UPDATE retraining_requests SET training_plan_json='{}' "
            "WHERE request_id='train-plan-1'"
        )
        raise AssertionError("approved training plan must be immutable")
    except sqlite3.IntegrityError as exc:
        assert "immutable" in str(exc)
    finally:
        client.app.state.lifecycle_ledger.db.rollback()
    assert client.app.state.lifecycle_ledger.verify_audit_chain() is True
