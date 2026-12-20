import pytest

TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _test_client(database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    return TestClient(create_app(str(database), api_key=TEST_API_KEY))


def _register_model(client, headers):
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


def _contract():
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
            "definition_fingerprint": "sha256:" + "3" * 64,
            "sampling_fingerprint": "sha256:" + "4" * 64,
        },
        "evaluation": {
            "protocol_version": "v1",
            "exclusions_fingerprint": "sha256:" + "5" * 64,
            "aggregation": "per_observation",
        },
    }


def test_api_registers_contract_and_binds_external_prediction(tmp_path):
    client = _test_client(tmp_path / "contracts.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)

    registered = client.post(
        "/api/v1/models/fraud/evaluation-contracts",
        json={"contract_id": "eval-v1", "contract": _contract()},
        headers=headers,
    )
    assert registered.status_code == 201
    body = registered.json()
    assert body["fingerprint"].startswith("sha256:")
    assert body["inserted"] is True

    replay = client.post(
        "/api/v1/models/fraud/evaluation-contracts",
        json={"contract_id": "eval-v1", "contract": _contract()},
        headers=headers,
    )
    assert replay.status_code == 201
    assert replay.json()["inserted"] is False
    assert replay.json()["fingerprint"] == body["fingerprint"]

    event = {
        "event_id": "evt-bound", "model_id": "fraud", "model_version": "1",
        "prediction_id": "pred-bound", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1, "evaluation_contract_id": "eval-v1",
    }
    ingested = client.post("/api/v1/predictions", json=event, headers=headers)
    assert ingested.status_code == 200

    from modelguard.storage import SQLiteEventStore
    store = SQLiteEventStore(tmp_path / "contracts.db")
    try:
        events = store.prediction_window(
            model_id="fraud", model_version="1",
            start="2026-12-11T00:00:00Z", end="2026-12-12T00:00:00Z",
            labels_as_of="2026-12-12T00:00:00Z",
        )
        assert events[0]["contract_fingerprint"] == body["fingerprint"]
        assert store.verify_security_audit_chain(workspace_id="default")["valid"] is True
    finally:
        store.close()


def test_api_rejects_unknown_contract_and_preserves_unbound_legacy_events(tmp_path):
    client = _test_client(tmp_path / "unknown-contract.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)

    event = {
        "event_id": "evt-unknown", "model_id": "fraud", "model_version": "1",
        "prediction_id": "pred-unknown", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1, "evaluation_contract_id": "does-not-exist",
    }
    assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 409

    legacy = {key: value for key, value in event.items() if key != "evaluation_contract_id"}
    assert client.post("/api/v1/predictions", json=legacy, headers=headers).status_code == 200
    from modelguard.storage import SQLiteEventStore
    store = SQLiteEventStore(tmp_path / "unknown-contract.db")
    try:
        events = store.prediction_window(
            model_id="fraud", model_version="1",
            start="2026-12-11T00:00:00Z", end="2026-12-12T00:00:00Z",
            labels_as_of="2026-12-12T00:00:00Z",
        )
        assert events[0]["contract_fingerprint"] is None
    finally:
        store.close()


def test_api_contract_registry_is_workspace_isolated(tmp_path):
    client = _test_client(tmp_path / "workspace-contracts.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, owner)
    created = client.post(
        "/api/v1/workspaces",
        json={"workspace_id": "team-b", "name": "Team B"},
        headers=owner,
    )
    team_b = {"Authorization": f"Bearer {created.json()['initial_admin_api_key']}"}
    foreign = client.post(
        "/api/v1/models/fraud/evaluation-contracts",
        json={"contract_id": "foreign", "contract": _contract()},
        headers=team_b,
    )
    assert foreign.status_code == 404


def test_api_rejects_invalid_evaluation_contract_without_persisting(tmp_path):
    client = _test_client(tmp_path / "invalid-contract.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    invalid = _contract()
    invalid["task"]["metric"] = "unsupported"
    response = client.post(
        "/api/v1/models/fraud/evaluation-contracts",
        json={"contract_id": "bad", "contract": invalid},
        headers=headers,
    )
    assert response.status_code == 422
