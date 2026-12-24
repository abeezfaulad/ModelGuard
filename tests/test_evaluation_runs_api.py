import pytest

TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _client(database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    return TestClient(create_app(str(database), api_key=TEST_API_KEY))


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
    cohort_member_fingerprints=None,
):
    predictions = predictions or [(1, 1), (0, 0), (1, 0), (0, 0)]
    for index, (prediction, label) in enumerate(predictions):
        event = {
            "event_id": f"{version}-event-{index}",
            "model_id": "risk", "model_version": version,
            "prediction_id": f"{version}-prediction-{index}",
            "occurred_at": f"2026-12-11T10:{index:02d}:00Z",
            "prediction": prediction,
        }
        if bound:
            event["evaluation_contract_id"] = "eval-v1"
        if cohort_member_fingerprints is not None:
            event["cohort_member_fingerprint"] = cohort_member_fingerprints[index]
        assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
        assert client.post("/api/v1/labels", json={
            "model_id": "risk", "prediction_id": event["prediction_id"],
            "label": label, "observed_at": f"2026-12-12T10:{index:02d}:00Z",
        }, headers=headers).status_code == 200


def _create_run(client, headers, run_id, version="incumbent"):
    return client.post(
        "/api/v1/models/risk/evaluation-runs",
        headers=headers,
        json={
            "run_id": run_id, "model_version": version, "contract_id": "eval-v1",
            "performance_kind": "classification",
            "window_start": "2026-12-11T00:00:00Z",
            "window_end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "minimum_sample_size": 4,
        },
    )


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
    assert "cohort_identity_caller_declared_unverified" in body["reasons"]
    assert "evaluation_execution_provenance_unverified" in body["reasons"]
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
