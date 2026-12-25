import base64
import hashlib
import json

import pytest

TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _client(database, *, rate_limit_requests=300):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    return TestClient(create_app(
        str(database), api_key=TEST_API_KEY,
        rate_limit_requests=rate_limit_requests,
    ))


def _contract():
    return {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification",
            "metric": "accuracy",
            "label_definition": "ground-truth binary outcome",
            "positive_label": "1",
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
            "protocol_version": "v1",
            "exclusions_fingerprint": "sha256:" + "5" * 64,
            "aggregation": "per_observation",
        },
    }


def _setup(client, headers):
    assert client.post(
        "/api/v1/models",
        json={"model_id": "risk", "display_name": "Risk model"},
        headers=headers,
    ).status_code == 201
    assert client.post(
        "/api/v1/models/risk/versions",
        json={"version": "incumbent"}, headers=headers,
    ).status_code == 201
    assert client.post(
        "/api/v1/models/risk/versions",
        json={"version": "candidate"}, headers=headers,
    ).status_code == 201
    registered = client.post(
        "/api/v1/models/risk/evaluation-contracts",
        json={"contract_id": "eval-v1", "contract": _contract()},
        headers=headers,
    )
    assert registered.status_code == 201
    return registered.json()["fingerprint"]


def _ingest_window(
    client, headers, *, version="incumbent", bound=True, predictions=None,
    cohort_member_fingerprints=None, window_tag=None,
    window_start="2026-12-11T00:00:00Z",
    window_end="2026-12-12T00:00:00Z",
):
    predictions = predictions or [(1, 1), (0, 0), (1, 0), (0, 0)]
    tag = window_tag or version
    start_day = window_start[:10]
    end_day = window_end[:10]
    for index, (prediction, label) in enumerate(predictions):
        event = {
            "event_id": f"{tag}-event-{index}",
            "model_id": "risk", "model_version": version,
            "prediction_id": f"{tag}-prediction-{index}",
            "occurred_at": f"{start_day}T{index // 3600:02d}:{(index // 60) % 60:02d}:{index % 60:02d}Z",
            "prediction": prediction,
        }
        if bound:
            event["evaluation_contract_id"] = "eval-v1"
        if cohort_member_fingerprints is not None:
            event["cohort_member_fingerprint"] = cohort_member_fingerprints[index]
        assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
        assert client.post("/api/v1/labels", json={
            "model_id": "risk", "prediction_id": event["prediction_id"],
            "label": label, "observed_at": f"{end_day}T{index // 3600:02d}:{(index // 60) % 60:02d}:{index % 60:02d}Z",
        }, headers=headers).status_code == 200


def _create_run(
    client, headers, run_id, version="incumbent", execution_attestation=None, *,
    window_start="2026-12-11T00:00:00Z",
    window_end="2026-12-12T00:00:00Z",
    labels_as_of="2026-12-13T00:00:00Z",
    minimum_sample_size=4,
):
    body = {
        "run_id": run_id, "model_version": version, "contract_id": "eval-v1",
        "performance_kind": "classification",
        "window_start": window_start,
        "window_end": window_end,
        "labels_as_of": labels_as_of,
        "minimum_sample_size": minimum_sample_size,
    }
    if execution_attestation is not None:
        body["execution_attestation"] = execution_attestation
    return client.post(
        "/api/v1/models/risk/evaluation-runs",
        headers=headers,
        json=body,
    )

def _deployment_model_key(model_id, workspace_id="default"):
    workspace_digest = hashlib.sha256(workspace_id.encode("utf-8")).hexdigest()[:16]
    model_digest = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:24]
    return f"{workspace_digest}-{model_digest}"


def _upload_model_artifact(client, headers, version):
    response = client.post(
        f"/api/v1/models/risk/versions/{version}/artifact",
        headers={**headers, "Content-Type": "application/octet-stream"},
        content=f"test-artifact-{version}".encode(),
    )
    assert response.status_code == 201, response.text
    return response.json()["sha256"]


def _trusted_attestation(
    client, *, contract_fingerprint, run_id, version, cohort_members, monkeypatch,
    window_start="2026-12-11T00:00:00Z",
    window_end="2026-12-12T00:00:00Z",
    labels_as_of="2026-12-13T00:00:00Z",
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from modelguard.attestation import canonical_attestation_message

    events = client.app.state.event_store.prediction_window(
        model_id="risk", model_version=version,
        start=window_start, end=window_end,
        labels_as_of=labels_as_of,
    )
    labeled = [event for event in events if event["label"] is not None]
    snapshot = [
        {
            "event_id": event["event_id"],
            "prediction_id": event["prediction_id"],
            "occurred_at": event["occurred_at"],
            "label_revision": event["label_revision"],
            "label_observed_at": event["label_observed_at"],
            "prediction": event["prediction"],
            "label": event["label"],
            "contract_fingerprint": event["contract_fingerprint"],
            "cohort_member_fingerprint": event["cohort_member_fingerprint"],
        }
        for event in labeled
    ]
    snapshot_json = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False)
    snapshot_fingerprint = "sha256:" + hashlib.sha256(snapshot_json.encode()).hexdigest()
    cohort_json = json.dumps(sorted(cohort_members), separators=(",", ":"))
    cohort_fingerprint = "sha256:" + hashlib.sha256(cohort_json.encode()).hexdigest()
    evaluator_version = "1.0.0"
    image_digest = "sha256:" + "a" * 64
    artifact_digest = client.app.state.deployment_controller.artifact_digest(
        _deployment_model_key("risk"), version,
    )
    assert artifact_digest is not None
    fields = {
        "schema_version": 1,
        "workspace_id": "default",
        "model_id": "risk",
        "model_version": version,
        "run_id": run_id,
        "contract_fingerprint": contract_fingerprint,
        "performance_kind": "classification",
        "window_start": window_start,
        "window_end": window_end,
        "labels_as_of": labels_as_of,
        "sample_count": len(labeled),
        "snapshot_fingerprint": snapshot_fingerprint,
        "cohort_fingerprint": cohort_fingerprint,
        "evaluator_version": evaluator_version,
        "evaluator_image_digest": image_digest,
        "model_artifact_sha256": "sha256:" + artifact_digest,
    }
    if hasattr(monkeypatch, "_modelguard_private_key"):
        private_key = monkeypatch._modelguard_private_key
    else:
        private_key = Ed25519PrivateKey.generate()
        public_key = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        monkeypatch.setenv("MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON", json.dumps({
            "default": {"test-evaluator": base64.b64encode(public_key).decode("ascii")}
        }))
        monkeypatch.setattr(monkeypatch, "_modelguard_private_key", private_key, raising=False)
    signature = base64.b64encode(
        private_key.sign(canonical_attestation_message(fields))
    ).decode("ascii")
    return {
        "key_id": "test-evaluator",
        "signature": signature,
        "evaluator_version": evaluator_version,
        "evaluator_image_digest": image_digest,
    }


def test_evaluation_run_is_server_recomputed_immutable_and_idempotent(tmp_path):
    client = _client(tmp_path / "evaluation-runs.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    _ingest_window(client, headers)

    created = _create_run(client, headers, "incumbent-run")
    assert created.status_code == 201
    body = created.json()
    assert body["inserted"] is True
    run = body["run"]
    assert run["sample_count"] == 4
    assert run["metrics"]["accuracy"] == pytest.approx(0.75)
    assert run["provenance"] == "server_recomputed_from_persisted_prediction_label_events"
    assert run["contract_execution_verified"] is False
    assert run["cohort_fingerprint"] is None
    assert run["cohort_identity_provenance"] == "missing"
    assert run["snapshot_fingerprint"].startswith("sha256:")

    replay = _create_run(client, headers, "incumbent-run")
    assert replay.status_code == 201
    assert replay.json()["inserted"] is False
    assert replay.json()["run"]["snapshot_fingerprint"] == run["snapshot_fingerprint"]

    # A later eligible label revision changes the data snapshot; reusing the
    # immutable run ID for the changed result must conflict.
    revised = client.post("/api/v1/labels", headers=headers, json={
        "model_id": "risk", "prediction_id": "incumbent-prediction-0",
        "label": 0, "observed_at": "2026-12-12T12:30:00Z",
    })
    assert revised.status_code == 200
    changed_replay = _create_run(client, headers, "incumbent-run")
    assert changed_replay.status_code == 409
    assert client.get("/api/v1/audit/verify", headers=headers).json()["valid"] is True


def test_evaluation_run_rejects_unbound_or_insufficient_window_evidence(tmp_path):
    client = _client(tmp_path / "evaluation-runs-incomplete.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    _ingest_window(client, headers, bound=False)

    unbound = _create_run(client, headers, "unbound-run")
    assert unbound.status_code == 422
    assert "fully bound" in unbound.json()["detail"]

    _ingest_window(client, headers, version="candidate", bound=True)
    insufficient = client.post(
        "/api/v1/models/risk/evaluation-runs",
        headers=headers,
        json={
            "run_id": "insufficient-run", "model_version": "candidate",
            "contract_id": "eval-v1", "performance_kind": "classification",
            "window_start": "2026-12-11T00:00:00Z",
            "window_end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "minimum_sample_size": 5,
        },
    )
    assert insufficient.status_code == 422
    assert "insufficient labeled samples" in insufficient.json()["detail"]


def test_signed_evaluation_run_requires_registered_model_artifact(tmp_path):
    client = _client(tmp_path / "signed-run-artifact-required.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    _ingest_window(client, headers)
    response = client.post(
        "/api/v1/models/risk/evaluation-runs",
        headers=headers,
        json={
            "run_id": "signed-without-artifact", "model_version": "incumbent",
            "contract_id": "eval-v1", "performance_kind": "classification",
            "window_start": "2026-12-11T00:00:00Z",
            "window_end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "minimum_sample_size": 4,
            "execution_attestation": {
                "key_id": "test-evaluator", "signature": base64.b64encode(b"x" * 64).decode(),
                "evaluator_version": "1.0.0",
                "evaluator_image_digest": "sha256:" + "a" * 64,
            },
        },
    )
    assert response.status_code == 422
    assert "require an immutable registered model artifact" in response.json()["detail"]


def test_evaluation_run_is_workspace_scoped(tmp_path):
    client = _client(tmp_path / "evaluation-runs-workspace.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, owner)
    _ingest_window(client, owner)
    created = client.post(
        "/api/v1/workspaces", json={"workspace_id": "team-b", "name": "Team B"},
        headers=owner,
    )
    team_b = {"Authorization": f"Bearer {created.json()['initial_admin_api_key']}"}
    foreign = _create_run(client, team_b, "foreign-run")
    assert foreign.status_code in {403, 404}



def test_candidate_comparison_uses_persisted_runs_and_keeps_execution_gate(tmp_path):
    client = _client(tmp_path / "candidate-runs.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    cohort_ids = [f"sha256:{index + 1:064x}" for index in range(4)]
    _ingest_window(
        client, headers, version="incumbent",
        cohort_member_fingerprints=cohort_ids,
    )
    _ingest_window(
        client, headers, version="candidate",
        predictions=[(1, 1), (0, 0), (0, 0), (0, 0)],
        cohort_member_fingerprints=cohort_ids,
    )
    assert _create_run(client, headers, "incumbent-run").status_code == 201
    assert _create_run(client, headers, "candidate-run", version="candidate").status_code == 201

    validated = client.post(
        "/api/v1/lifecycle/candidates/validate",
        headers=headers,
        json={
            "candidate_id": "risk-v2",
            "model_id": "risk",
            "incumbent_run_id": "incumbent-run",
            "candidate_run_id": "candidate-run",
            "constraints": {"accuracy": {"minimum": 0.7, "max_regression": 0.05}},
            "minimum_sample_size": 4,
        },
    )
    assert validated.status_code == 201
    body = validated.json()
    assert body["status"] == "inconclusive"
    assert "trusted_execution_attestation_required" in body["reasons"]
    assert "trusted_execution_attestation_required" in body["reasons"]
    assert body["comparisons"]["accuracy"]["incumbent"] == pytest.approx(0.75)
    assert body["comparisons"]["accuracy"]["candidate"] == pytest.approx(1.0)
    assert body["evaluation_run_ids"] == ["incumbent-run", "candidate-run"]
    assert body["deployment_authorized"] is False
    assert client.get("/api/v1/lifecycle/audit/verify", headers=headers).json()["valid"] is True


def test_candidate_comparison_rejects_matching_contract_without_cohort_identity(tmp_path):
    client = _client(tmp_path / "candidate-runs-no-cohort.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    _ingest_window(client, headers, version="incumbent")
    _ingest_window(
        client, headers, version="candidate",
        predictions=[(1, 1), (0, 0), (0, 0), (0, 0)],
    )
    assert _create_run(client, headers, "incumbent-run").status_code == 201
    assert _create_run(client, headers, "candidate-run", version="candidate").status_code == 201

    response = client.post(
        "/api/v1/lifecycle/candidates/validate",
        headers=headers,
        json={
            "candidate_id": "risk-v2-no-cohort", "model_id": "risk",
            "incumbent_run_id": "incumbent-run", "candidate_run_id": "candidate-run",
            "constraints": {"accuracy": {"minimum": 0.7}},
            "minimum_sample_size": 4,
        },
    )
    assert response.status_code == 201
    assert response.json()["status"] == "inconclusive"
    assert "evaluation_runs_not_comparable" in response.json()["reasons"]
    assert response.json()["comparisons"] == {}


def test_trusted_evaluator_attestation_unlocks_candidate_qualification(tmp_path, monkeypatch):
    client = _client(tmp_path / "attested-candidate-runs.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    contract_fingerprint = _setup(client, headers)
    members = ["sha256:" + f"{index + 1:064x}" for index in range(4)]
    _upload_model_artifact(client, headers, "incumbent")
    _upload_model_artifact(client, headers, "candidate")
    _ingest_window(client, headers, version="incumbent", cohort_member_fingerprints=members)
    _ingest_window(
        client, headers, version="candidate",
        predictions=[(1, 1), (0, 0), (0, 0), (0, 0)],
        cohort_member_fingerprints=members,
    )

    incumbent_attestation = _trusted_attestation(
        client, contract_fingerprint=contract_fingerprint,
        run_id="attested-incumbent", version="incumbent", cohort_members=members, monkeypatch=monkeypatch,
    )
    incumbent = _create_run(
        client, headers, "attested-incumbent", execution_attestation=incumbent_attestation,
    )
    assert incumbent.status_code == 201, incumbent.text
    assert incumbent.json()["run"]["execution_attestation_verified"] is True
    assert incumbent.json()["run"]["cohort_identity_verified"] is True

    candidate_attestation = _trusted_attestation(
        client, contract_fingerprint=contract_fingerprint,
        run_id="attested-candidate", version="candidate", cohort_members=members, monkeypatch=monkeypatch,
    )
    candidate = _create_run(
        client, headers, "attested-candidate", version="candidate",
        execution_attestation=candidate_attestation,
    )
    assert candidate.status_code == 201, candidate.text

    validated = client.post(
        "/api/v1/lifecycle/candidates/validate",
        headers=headers,
        json={
            "candidate_id": "risk-v2-attested", "model_id": "risk",
            "incumbent_run_id": "attested-incumbent",
            "candidate_run_id": "attested-candidate",
            "constraints": {"accuracy": {"minimum": 0.7, "max_regression": 0.05}},
            "minimum_sample_size": 4,
            "temporal_policy": "ordered_blocks",
            "block_length": 2,
            "multiple_testing_family_id": "release-candidate-family",
            "multiple_testing_family_size": 2,
        },
    )
    assert validated.status_code == 201, validated.text
    assert validated.json()["status"] == "approved"
    assert validated.json()["deployment_authorized"] is False
    comparison = validated.json()["comparisons"]["accuracy"]
    assert comparison["block_length"] == 2.0
    assert comparison["multiple_testing_family_size"] == 2.0
    assert comparison["confidence"] == pytest.approx(0.975)
    assert "multiple_testing_family:release-candidate-family" in validated.json()["reasons"]


def test_execution_attestation_rejects_untrusted_or_tampered_signature(tmp_path, monkeypatch):
    client = _client(tmp_path / "attestation-invalid.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    contract_fingerprint = _setup(client, headers)
    members = ["sha256:" + f"{index + 1:064x}" for index in range(4)]
    _upload_model_artifact(client, headers, "incumbent")
    _ingest_window(client, headers, cohort_member_fingerprints=members)
    attestation = _trusted_attestation(
        client, contract_fingerprint=contract_fingerprint,
        run_id="tampered-run", version="incumbent", cohort_members=members, monkeypatch=monkeypatch,
    )
    attestation["signature"] = base64.b64encode(b"x" * 64).decode("ascii")
    response = _create_run(
        client, headers, "tampered-run", execution_attestation=attestation,
    )
    assert response.status_code == 422
    assert "signature is invalid" in response.json()["detail"]

def test_historical_comparison_requires_attested_runs_for_degradation_conclusion(tmp_path, monkeypatch):
    client = _client(tmp_path / "attested-historical-comparison.db", rate_limit_requests=1000)
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    _upload_model_artifact(client, headers, "incumbent")
    members = ["sha256:" + f"{index + 1:064x}" for index in range(100)]
    baseline_start, baseline_end = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
    current_start, current_end = "2026-12-03T00:00:00Z", "2026-12-04T00:00:00Z"
    labels_as_of = "2026-12-05T00:00:00Z"
    _ingest_window(
        client, headers, version="incumbent", window_tag="historical-baseline",
        window_start=baseline_start, window_end=baseline_end,
        predictions=[(0, 0)] * 100, cohort_member_fingerprints=members,
    )
    _ingest_window(
        client, headers, version="incumbent", window_tag="historical-current",
        window_start=current_start, window_end=current_end,
        predictions=[(1, 0)] * 50 + [(0, 0)] * 50,
        cohort_member_fingerprints=members,
    )
    contract = client.app.state.event_store.get_evaluation_contract(
        workspace_id="default", model_id="risk", contract_id="eval-v1",
    )
    baseline_attestation = _trusted_attestation(
        client, contract_fingerprint=contract["fingerprint"],
        run_id="historical-baseline-run", version="incumbent",
        cohort_members=members, monkeypatch=monkeypatch,
        window_start=baseline_start, window_end=baseline_end,
        labels_as_of=labels_as_of,
    )
    current_attestation = _trusted_attestation(
        client, contract_fingerprint=contract["fingerprint"],
        run_id="historical-current-run", version="incumbent",
        cohort_members=members, monkeypatch=monkeypatch,
        window_start=current_start, window_end=current_end,
        labels_as_of=labels_as_of,
    )
    assert _create_run(
        client, headers, "historical-baseline-run",
        execution_attestation=baseline_attestation,
        window_start=baseline_start, window_end=baseline_end,
        labels_as_of=labels_as_of, minimum_sample_size=30,
    ).status_code == 201
    assert _create_run(
        client, headers, "historical-current-run",
        execution_attestation=current_attestation,
        window_start=current_start, window_end=current_end,
        labels_as_of=labels_as_of, minimum_sample_size=30,
    ).status_code == 201

    params = {
        "baseline_start": baseline_start, "baseline_end": baseline_end,
        "current_start": current_start, "current_end": current_end,
        "labels_as_of": labels_as_of, "performance_kind": "classification",
        "min_samples": 30, "tolerance": 0.05,
        "baseline_run_id": "historical-baseline-run",
        "current_run_id": "historical-current-run",
    }
    trusted = client.get(
        "/api/v1/models/risk/versions/incumbent/monitoring/compare",
        headers=headers, params=params,
    )
    assert trusted.status_code == 200, trusted.text
    body = trusted.json()
    assert body["status"] == "measured"
    assert body["population_comparability"] == "attested_contract_and_population_match"
    assert body["contract_comparability"]["execution_verified"] is True
    assert body["degradation_supported"] is True
    assert body["interpretation"] == "attested_historical_degradation_supported"

    descriptive = client.get(
        "/api/v1/models/risk/versions/incumbent/monitoring/compare",
        headers=headers, params={
            key: value for key, value in params.items()
            if key not in {"baseline_run_id", "current_run_id"}
        },
    )
    assert descriptive.status_code == 200
    assert descriptive.json()["degradation_supported"] is None
    assert descriptive.json()["interpretation"] == "descriptive_metric_difference_only_execution_provenance_unverified"


def test_attested_historical_comparison_rejects_different_cohorts(tmp_path, monkeypatch):
    client = _client(tmp_path / "attested-historical-cohort-mismatch.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    _upload_model_artifact(client, headers, "incumbent")
    baseline_members = ["sha256:" + f"{index + 1:064x}" for index in range(4)]
    current_members = ["sha256:" + f"{index + 101:064x}" for index in range(4)]
    baseline_start, baseline_end = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
    current_start, current_end = "2026-12-03T00:00:00Z", "2026-12-04T00:00:00Z"
    labels_as_of = "2026-12-05T00:00:00Z"
    _ingest_window(
        client, headers, version="incumbent", window_tag="cohort-baseline",
        window_start=baseline_start, window_end=baseline_end,
        cohort_member_fingerprints=baseline_members,
    )
    _ingest_window(
        client, headers, version="incumbent", window_tag="cohort-current",
        window_start=current_start, window_end=current_end,
        cohort_member_fingerprints=current_members,
    )
    contract = client.app.state.event_store.get_evaluation_contract(
        workspace_id="default", model_id="risk", contract_id="eval-v1",
    )
    baseline_attestation = _trusted_attestation(
        client, contract_fingerprint=contract["fingerprint"],
        run_id="cohort-baseline-run", version="incumbent",
        cohort_members=baseline_members, monkeypatch=monkeypatch,
        window_start=baseline_start, window_end=baseline_end,
        labels_as_of=labels_as_of,
    )
    current_attestation = _trusted_attestation(
        client, contract_fingerprint=contract["fingerprint"],
        run_id="cohort-current-run", version="incumbent",
        cohort_members=current_members, monkeypatch=monkeypatch,
        window_start=current_start, window_end=current_end,
        labels_as_of=labels_as_of,
    )
    assert _create_run(
        client, headers, "cohort-baseline-run",
        execution_attestation=baseline_attestation,
        window_start=baseline_start, window_end=baseline_end,
        labels_as_of=labels_as_of,
    ).status_code == 201
    assert _create_run(
        client, headers, "cohort-current-run",
        execution_attestation=current_attestation,
        window_start=current_start, window_end=current_end,
        labels_as_of=labels_as_of,
    ).status_code == 201

    response = client.get(
        "/api/v1/models/risk/versions/incumbent/monitoring/compare",
        headers=headers, params={
            "baseline_start": baseline_start, "baseline_end": baseline_end,
            "current_start": current_start, "current_end": current_end,
            "labels_as_of": labels_as_of, "performance_kind": "classification",
            "min_samples": 2, "baseline_run_id": "cohort-baseline-run",
            "current_run_id": "cohort-current-run",
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "incomparable"
    assert response.json()["degradation_supported"] is None
    assert response.json()["reason"] == "attested_population_artifact_or_evaluator_identity_differs"


def test_candidate_validation_requires_explicit_temporal_and_family_policy(tmp_path):
    client = _client(tmp_path / "candidate-temporal-policy.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _setup(client, headers)
    base = {
        "candidate_id": "risk-v2-policy", "model_id": "risk",
        "incumbent_metrics": {"accuracy": 0.8},
        "candidate_metrics": {"accuracy": 0.85},
        "baseline_sample_size": 40, "candidate_sample_size": 40,
        "constraints": {"accuracy": {"minimum": 0.7}},
        "minimum_sample_size": 4,
    }
    missing_block = client.post(
        "/api/v1/lifecycle/candidates/validate", headers=headers,
        json={**base, "temporal_policy": "ordered_blocks"},
    )
    assert missing_block.status_code == 422
    assert "explicit block_length" in missing_block.json()["detail"]

    missing_family = client.post(
        "/api/v1/lifecycle/candidates/validate", headers=headers,
        json={**base, "multiple_testing_family_size": 2},
    )
    assert missing_family.status_code == 422
    assert "multiple_testing_family_id" in missing_family.json()["detail"]


    boolean_confidence = client.post(
        "/api/v1/lifecycle/candidates/validate", headers=headers,
        json={**base, "confidence": True},
    )
    assert boolean_confidence.status_code == 422

    boolean_resamples = client.post(
        "/api/v1/lifecycle/candidates/validate", headers=headers,
        json={**base, "bootstrap_resamples": True},
    )
    assert boolean_resamples.status_code == 422


def test_candidate_validation_uses_ordered_paired_block_bootstrap_and_family_adjustment(
    tmp_path, monkeypatch,
):
    client = _client(tmp_path / "paired-block-candidate.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    contract_fingerprint = _setup(client, headers)
    members = ["sha256:" + f"{index + 1:064x}" for index in range(4)]
    _upload_model_artifact(client, headers, "incumbent")
    _upload_model_artifact(client, headers, "candidate")
    _ingest_window(client, headers, version="incumbent", cohort_member_fingerprints=members)
    _ingest_window(
        client, headers, version="candidate",
        predictions=[(1, 1), (0, 0), (1, 0), (1, 0)],
        cohort_member_fingerprints=members,
    )
    incumbent_attestation = _trusted_attestation(
        client, contract_fingerprint=contract_fingerprint,
        run_id="block-incumbent", version="incumbent",
        cohort_members=members, monkeypatch=monkeypatch,
    )
    candidate_attestation = _trusted_attestation(
        client, contract_fingerprint=contract_fingerprint,
        run_id="block-candidate", version="candidate",
        cohort_members=members, monkeypatch=monkeypatch,
    )
    assert _create_run(
        client, headers, "block-incumbent",
        execution_attestation=incumbent_attestation,
    ).status_code == 201
    assert _create_run(
        client, headers, "block-candidate", version="candidate",
        execution_attestation=candidate_attestation,
    ).status_code == 201

    validated = client.post(
        "/api/v1/lifecycle/candidates/validate", headers=headers,
        json={
            "candidate_id": "risk-v2-block", "model_id": "risk",
            "incumbent_run_id": "block-incumbent",
            "candidate_run_id": "block-candidate",
            "constraints": {"accuracy": {"minimum": 0.4, "max_regression": 0.3}},
            "minimum_sample_size": 4, "confidence": 0.95,
            "bootstrap_resamples": 1000,
            "temporal_policy": "ordered_blocks", "block_length": 2,
            "multiple_testing_family_id": "candidate-release-v1",
            "multiple_testing_family_size": 2,
        },
    )
    assert validated.status_code == 201, validated.text
    assert validated.json()["status"] == "inconclusive"
    assert (
        "statistical_uncertainty_overlaps_regression_tolerance:accuracy"
        in validated.json()["reasons"]
    )
    comparison = validated.json()["comparisons"]["accuracy"]
    assert comparison["method"] == "paired_circular_block_percentile_bootstrap"
    assert comparison["block_length"] == 2
    assert comparison["confidence"] == pytest.approx(0.975)
    assert comparison["paired_sample_count"] == 4
