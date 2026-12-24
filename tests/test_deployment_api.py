import base64
import sqlite3

import pytest
from fastapi.testclient import TestClient

from modelguard.api import create_app
from modelguard.deployment import DeploymentError


API_KEY = "deployment-api-test-key-with-at-least-32-characters"


def _client(path):
    return TestClient(create_app(str(path), api_key=API_KEY))


def _headers():
    return {"Authorization": f"Bearer {API_KEY}"}


def _setup(client):
    headers = _headers()
    assert client.post(
        "/api/v1/models", headers=headers,
        json={"model_id": "risk", "display_name": "Risk model"},
    ).status_code == 201
    for version in ("incumbent", "candidate"):
        assert client.post(
            "/api/v1/models/risk/versions", headers=headers,
            json={"version": version},
        ).status_code == 201
    return headers


def _upload(client, headers, version, content):
    return client.post(
        "/api/v1/deployments/artifacts", headers=headers,
        json={
            "model_id": "risk", "version": version,
            "artifact_base64": base64.b64encode(content).decode("ascii"),
            "config": {"runtime": "test"},
        },
    )


def test_local_deployment_api_requires_validation_canary_and_one_use_approval(tmp_path):
    client = _client(tmp_path / "deployment-api.db")
    headers = _setup(client)
    incumbent = _upload(client, headers, "incumbent", b"incumbent-model-bytes")
    candidate = _upload(client, headers, "candidate", b"candidate-model-bytes")
    assert incumbent.status_code == 201, incumbent.text
    assert candidate.status_code == 201, candidate.text
    assert len(candidate.json()["sha256"]) == 64
    assert "artifact_path" not in candidate.json()
    artifact_audit = client.app.state.deployment_controller.db.execute(
        "SELECT actor FROM deployment_audit WHERE action=? AND to_version=?",
        ("register_artifact", "candidate"),
    ).fetchone()
    assert artifact_audit["actor"] == "bootstrap"
    changed_config = client.post(
        "/api/v1/deployments/artifacts", headers=headers,
        json={
            "model_id": "risk", "version": "candidate",
            "artifact_base64": base64.b64encode(b"candidate-model-bytes").decode("ascii"),
            "config": {"runtime": "different"},
        },
    )
    assert changed_config.status_code == 422
    assert "immutable" in changed_config.json()["detail"]

    # Establish the incumbent as the currently deployed version first.
    controller = client.app.state.deployment_controller
    controller.record_candidate_validation_result(
        "risk", "incumbent", status="approved", reasons=(),
        comparisons={}, validated_by="initial-release-operator",
    )
    incumbent_canary = client.post(
        "/api/v1/deployments/risk/incumbent/canary", headers=headers,
        json={
            "deployment_id": "risk-incumbent-canary",
            "minimum_requests": 10, "maximum_error_rate": 0.05,
            "maximum_p95_latency_ms": 200, "maximum_regression": 0.05,
            "requests": 20, "errors": 0, "p95_latency_ms": 40, "regression": 0,
        },
    )
    assert incumbent_canary.status_code == 201
    incumbent_approval = client.post(
        "/api/v1/deployments/risk/incumbent/approve", headers=headers,
        json={"canary_deployment_id": "risk-incumbent-canary", "reason": "initial incumbent release"},
    )
    assert incumbent_approval.status_code == 201, incumbent_approval.text
    incumbent_promotion = client.post(
        "/api/v1/deployments/risk/incumbent/promote", headers=headers,
        json={"approval_id": incumbent_approval.json()["approval_id"]},
    )
    assert incumbent_promotion.status_code == 200, incumbent_promotion.text
    assert incumbent_promotion.json()["current_version"] == "incumbent"

    # Approval is blocked until the lifecycle API has persisted an approved,
    # trusted evaluation-run comparison for this exact model version.
    canary = client.post(
        "/api/v1/deployments/risk/candidate/canary", headers=headers,
        json={
            "deployment_id": "risk-candidate-canary",
            "minimum_requests": 10, "maximum_error_rate": 0.05,
            "maximum_p95_latency_ms": 200, "maximum_regression": 0.05,
            "requests": 20, "errors": 0, "p95_latency_ms": 40, "regression": 0,
        },
    )
    assert canary.status_code == 201, canary.text
    assert canary.json()["status"] == "passed"
    assert canary.json()["telemetry_provenance"] == "operator_submitted_not_independently_probed"
    blocked = client.post(
        "/api/v1/deployments/risk/candidate/approve", headers=headers,
        json={"canary_deployment_id": "risk-candidate-canary", "reason": "release gate"},
    )
    assert blocked.status_code == 409
    assert "passing validation" in blocked.json()["detail"]

    client.app.state.deployment_controller.record_candidate_validation_result(
        "risk", "candidate", status="approved", reasons=(),
        comparisons={"accuracy": {"incumbent": 0.8, "candidate": 0.9}},
        validated_by="test-trusted-evaluator",
    )
    approved = client.post(
        "/api/v1/deployments/risk/candidate/approve", headers=headers,
        json={"canary_deployment_id": "risk-candidate-canary", "reason": "signed evaluation and passing canary"},
    )
    assert approved.status_code == 201, approved.text
    approval_id = approved.json()["approval_id"]

    promoted = client.post(
        "/api/v1/deployments/risk/candidate/promote", headers=headers,
        json={"approval_id": approval_id},
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["current_version"] == "candidate"
    assert promoted.json()["rollback_version"] == "incumbent"
    assert promoted.json()["deployment_mode"] == "local_pointer_only"

    reused = client.post(
        "/api/v1/deployments/risk/candidate/promote", headers=headers,
        json={"approval_id": approval_id},
    )
    assert reused.status_code == 409

    current = client.get("/api/v1/deployments/risk/current", headers=headers)
    assert current.status_code == 200
    assert current.json()["version"] == "candidate"
    assert "artifact_path" not in current.json()

    rollback = client.post(
        "/api/v1/deployments/risk/rollback", headers=headers,
        json={"reason": "rollback verification"},
    )
    assert rollback.status_code == 200, rollback.text
    assert rollback.json()["current_version"] == "incumbent"
    assert rollback.json()["rollback_version"] == "candidate"
    audit = client.get("/api/v1/deployments/risk/audit", headers=headers)
    assert audit.status_code == 200, audit.text
    actions = {event["action"] for event in audit.json()["events"]}
    assert {"register_artifact", "validate", "canary", "approve", "promote", "rollback"} <= actions
    try:
        client.app.state.deployment_controller.db.execute(
            "UPDATE deployment_audit SET reason='tampered' WHERE model_id='risk'"
        )
    except sqlite3.IntegrityError as exc:
        assert "append-only" in str(exc)
    else:
        raise AssertionError("deployment audit rows must reject mutation")


def test_local_deployment_api_rejects_bad_artifacts_and_failed_canaries(tmp_path):
    client = _client(tmp_path / "deployment-api-invalid.db")
    headers = _setup(client)
    invalid = client.post(
        "/api/v1/deployments/artifacts", headers=headers,
        json={"model_id": "risk", "version": "candidate", "artifact_base64": "not base64"},
    )
    assert invalid.status_code == 422

    unknown = _upload(client, headers, "unregistered-version", b"not-a-model-version")
    assert unknown.status_code == 404
    assert _upload(client, headers, "candidate", b"candidate-model-bytes").status_code == 201
    failed = client.post(
        "/api/v1/deployments/risk/candidate/canary", headers=headers,
        json={
            "deployment_id": "risk-candidate-canary-failed",
            "minimum_requests": 10, "maximum_error_rate": 0.01,
            "maximum_p95_latency_ms": 100, "maximum_regression": 0.01,
            "requests": 20, "errors": 5, "p95_latency_ms": 250, "regression": 0.1,
        },
    )
    assert failed.status_code == 201
    assert failed.json()["status"] == "failed"
    blocked = client.post(
        "/api/v1/deployments/risk/candidate/approve", headers=headers,
        json={"canary_deployment_id": "risk-candidate-canary-failed", "reason": "must not approve"},
    )
    assert blocked.status_code == 409



def test_local_deployment_state_is_physically_isolated_per_workspace(tmp_path):
    client = _client(tmp_path / "workspace-isolation.db")
    app = client.app
    workspace_a = app.state.deployment_controller_for("workspace-a")
    workspace_b = app.state.deployment_controller_for("workspace-b")

    digest = workspace_a.register_artifact_bytes(
        "risk", "candidate", b"workspace-a-artifact",
    )
    assert len(digest) == 64
    assert workspace_a.current("risk") is None
    assert workspace_b.current("risk") is None
    assert workspace_a.db.execute(
        "SELECT COUNT(*) FROM artifacts"
    ).fetchone()[0] == 1
    assert workspace_b.db.execute(
        "SELECT COUNT(*) FROM artifacts"
    ).fetchone()[0] == 0
    assert workspace_a.root != workspace_b.root
    assert workspace_a.root.parent == workspace_b.root.parent

    workspace_a.record_candidate_validation_result(
        "risk", "candidate", status="approved", reasons=(),
        comparisons={}, validated_by="workspace-a-operator",
    )
    workspace_a.record_canary(
        "risk", "candidate", deployment_id="workspace-a-canary",
        checked_by="workspace-a-operator", requests=20, errors=0,
        p95_latency_ms=40, regression=0, minimum_requests=10,
        maximum_error_rate=0.05, maximum_p95_latency_ms=200,
        maximum_regression=0.05,
    )
    approval_id = workspace_a.approve_candidate(
        "risk", "candidate", canary_deployment_id="workspace-a-canary",
        approved_by="workspace-a-operator", reason="workspace A approval",
    )
    with pytest.raises(DeploymentError):
        workspace_b.promote("risk", "candidate", approval_id=approval_id)
    promoted = workspace_a.promote("risk", "candidate", approval_id=approval_id)
    assert promoted["current_version"] == "candidate"
    assert workspace_b.current("risk") is None
