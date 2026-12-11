import pytest


def _test_client(database, key="secret"):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    return TestClient(create_app(str(database), api_key=key))


def test_prediction_ingestion_and_delayed_label(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    event = {
        "event_id": "evt-1", "model_id": "fraud", "model_version": "1",
        "prediction_id": "pred-1", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1, "confidence": 0.9,
    }
    assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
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


def test_api_rejects_missing_credentials(tmp_path):
    client = _test_client(tmp_path / "events.db")
    assert client.post("/api/v1/predictions", json={}).status_code == 401
