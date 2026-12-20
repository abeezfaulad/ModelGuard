import pytest

TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _client(database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    return TestClient(create_app(str(database), api_key=TEST_API_KEY))


def _contract(population_digit="3"):
    return {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification",
            "metric": "accuracy",
            "label_definition": "label observed within 30 days",
            "positive_label": "1",
        },
        "input": {
            "schema_fingerprint": "sha256:" + "1" * 64,
            "preprocessing_fingerprint": "sha256:" + "2" * 64,
        },
        "population": {
            "definition_fingerprint": "sha256:" + population_digit * 64,
            "sampling_fingerprint": "sha256:" + "4" * 64,
        },
        "evaluation": {
            "protocol_version": "v1",
            "exclusions_fingerprint": "sha256:" + "5" * 64,
            "aggregation": "per_observation",
        },
    }


def _setup(client):
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    model = client.post(
        "/api/v1/models",
        json={"model_id": "fraud", "display_name": "Fraud detector"},
        headers=headers,
    )
    assert model.status_code == 201
    version = client.post(
        "/api/v1/models/fraud/versions",
        json={"version": "1"},
        headers=headers,
    )
    assert version.status_code == 201
    return headers


def _register_contract(client, headers, contract_id, contract):
    response = client.post(
        "/api/v1/models/fraud/evaluation-contracts",
        json={"contract_id": contract_id, "contract": contract},
        headers=headers,
    )
    assert response.status_code == 201
    return response.json()["fingerprint"]


def _prediction(client, headers, event_id, prediction_id, occurred_at, contract_id=None):
    event = {
        "event_id": event_id,
        "model_id": "fraud",
        "model_version": "1",
        "prediction_id": prediction_id,
        "occurred_at": occurred_at,
        "prediction": 1,
    }
    if contract_id is not None:
        event["evaluation_contract_id"] = contract_id
    response = client.post("/api/v1/predictions", json=event, headers=headers)
    assert response.status_code == 200


def _label(client, headers, prediction_id, observed_at):
    response = client.post(
        "/api/v1/labels",
        json={
            "model_id": "fraud",
            "prediction_id": prediction_id,
            "label": 1,
            "observed_at": observed_at,
        },
        headers=headers,
    )
    assert response.status_code == 200


def _compare(client, headers, performance_kind="classification"):
    return client.get(
        "/api/v1/models/fraud/versions/1/monitoring/compare",
        params={
            "baseline_start": "2026-12-01T00:00:00Z",
            "baseline_end": "2026-12-02T00:00:00Z",
            "current_start": "2026-12-02T00:00:00Z",
            "current_end": "2026-12-03T00:00:00Z",
            "labels_as_of": "2026-12-04T00:00:00Z",
            "min_samples": 2,
            "performance_kind": performance_kind,
        },
        headers=headers,
    )


def test_comparison_fails_closed_for_legacy_unbound_events(tmp_path):
    client = _client(tmp_path / "legacy.db")
    headers = _setup(client)
    _prediction(client, headers, "e1", "p1", "2026-12-01T12:00:00Z")
    _prediction(client, headers, "e2", "p2", "2026-12-02T12:00:00Z")

    response = _compare(client, headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "insufficient_evidence"
    assert body["population_comparability"] == "insufficient_evidence"
    assert body["reason"] == "contract_provenance_missing_or_invalid"
    assert body["contract_comparability"]["baseline"]["unbound_count"] == 1
    assert body["contract_comparability"]["current"]["unbound_count"] == 1
    assert body["degradation_supported"] is None


def test_comparison_rejects_different_contracts_before_metric_calculation(tmp_path):
    client = _client(tmp_path / "mismatch.db")
    headers = _setup(client)
    _register_contract(client, headers, "eval-a", _contract("3"))
    _register_contract(client, headers, "eval-b", _contract("6"))
    _prediction(client, headers, "e1", "p1", "2026-12-01T12:00:00Z", "eval-a")
    _prediction(client, headers, "e2", "p2", "2026-12-02T12:00:00Z", "eval-b")

    response = _compare(client, headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "incomparable"
    assert body["population_comparability"] == "incomparable"
    assert body["reason"] == "declared_evaluation_contract_fingerprints_differ"
    assert body["comparison"] is None
    assert body["degradation_supported"] is None


def test_matching_contract_allows_descriptive_metrics_only(tmp_path):
    client = _client(tmp_path / "matching.db")
    headers = _setup(client)
    _register_contract(client, headers, "eval-a", _contract())
    for index, day in enumerate(("2026-12-01", "2026-12-01", "2026-12-02", "2026-12-02"), start=1):
        prediction_id = f"p{index}"
        _prediction(
            client, headers, f"e{index}", prediction_id,
            f"{day}T12:00:00Z", "eval-a",
        )
        _label(client, headers, prediction_id, "2026-12-04T00:00:00Z")

    response = _compare(client, headers)
    assert response.status_code == 200
    body = response.json()
    assert body["population_comparability"] == "declared_contract_match_execution_unverified"
    assert body["contract_comparability"]["execution_verified"] is False
    assert body["degradation_supported"] is None
    assert body["interpretation"] == "descriptive_metric_difference_only_execution_provenance_unverified"



def test_comparison_rejects_contract_task_mismatch(tmp_path):
    client = _client(tmp_path / "task-mismatch.db")
    headers = _setup(client)
    _register_contract(client, headers, "eval-a", _contract("3"))
    _prediction(client, headers, "e1", "p1", "2026-12-01T12:00:00Z", "eval-a")
    _prediction(client, headers, "e2", "p2", "2026-12-02T12:00:00Z", "eval-a")

    response = _compare(client, headers, performance_kind="regression")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "incomparable"
    assert body["population_comparability"] == "incomparable"
    assert body["reason"] == "evaluation_contract_task_does_not_match_requested_performance_kind"
    assert body["comparison"] is None
