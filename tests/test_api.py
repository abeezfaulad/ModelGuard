import pytest


def _test_client(database, key="secret"):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    return TestClient(create_app(str(database), api_key=key))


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


def test_model_registry_prediction_ingestion_and_delayed_label(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    _register_model(client, headers)
    registry = client.get("/api/v1/models", headers=headers)
    assert registry.status_code == 200
    assert registry.json()["models"][0]["versions"][0]["version"] == "1"

    event = {
        "event_id": "evt-1", "model_id": "fraud", "model_version": "1",
        "prediction_id": "pred-1", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1, "confidence": 0.9,
    }
    assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
    replay = client.post("/api/v1/predictions", json=event, headers=headers)
    assert replay.status_code == 401
    replay = client.post("/api/v1/predictions", json=event, headers=headers)
    assert replay.status_code == 200 and replay.json()["inserted"] is False
    label = {
        "model_id": "fraud", "prediction_id": "pred-1", "label": 0,
        "observed_at": "2026-12-12T10:00:00Z",
    }
    assert client.post("/api/v1/labels", json=label, headers=headers).status_code == 200
    result = client.get(
        "/api/v1/models/fraud/predictions/pred-1/label", headers=headers
    )
    assert result.status_code == 200 and result.json()["label"] == 0


def test_prediction_requires_registered_model_version(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    event = {
        "event_id": "evt-1", "model_id": "fraud", "model_version": "unknown",
        "prediction_id": "pred-1", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1,
    }
    assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 409


def test_registry_rejects_conflicting_model_identity(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    _register_model(client, headers)
    response = client.post(
        "/api/v1/models",
        json={"model_id": "fraud", "display_name": "Different model"},
        headers=headers,
    )
    assert response.status_code == 409


def test_api_rejects_missing_credentials(tmp_path):
    client = _test_client(tmp_path / "events.db")
    assert client.post("/api/v1/predictions", json={}).status_code == 401
