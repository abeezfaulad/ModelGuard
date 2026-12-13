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


def test_monitoring_performance_window_respects_label_as_of_and_reports_sufficiency(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    _register_model(client, headers)
    event = {
        "event_id": "evt-window", "model_id": "fraud", "model_version": "1",
        "prediction_id": "pred-window", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1, "confidence": 0.9,
    }
    assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
    label = {
        "model_id": "fraud", "prediction_id": "pred-window", "label": 0,
        "observed_at": "2026-12-12T10:00:00Z",
    }
    assert client.post("/api/v1/labels", json=label, headers=headers).status_code == 200
    correction = {**label, "label": 1, "observed_at": "2026-12-14T10:00:00Z", "source": "correction"}
    assert client.post("/api/v1/labels", json=correction, headers=headers).status_code == 200

    url = "/api/v1/models/fraud/versions/1/monitoring/performance"
    params = {
        "start": "2026-12-11T00:00:00Z",
        "end": "2026-12-12T00:00:00Z",
        "labels_as_of": "2026-12-13T00:00:00Z",
        "min_samples": 1,
    }
    response = client.get(url, params=params, headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "measured"
    assert body["prediction_count"] == 1
    assert body["labeled_count"] == 1
    assert body["metrics"]["accuracy"] == 0.0
    assert body["metrics"]["false_positive"] == 1

    insufficient = client.get(
        url, params={**params, "min_samples": 2}, headers=headers
    ).json()
    assert insufficient["status"] == "insufficient_evidence"
    assert insufficient["metrics"] is None
    assert insufficient["unlabeled_count"] == 0


def test_monitoring_performance_requires_timezone_aware_window(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    _register_model(client, headers)
    response = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/performance",
        params={
            "start": "2026-12-11T00:00:00",
            "end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
        },
        headers=headers,
    )
    assert response.status_code == 422


def test_monitoring_performance_fails_closed_on_multiclass_labels(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    _register_model(client, headers)
    for index, (prediction, label) in enumerate([(0, 0), (1, 1), (2, 2)]):
        event = {
            "event_id": f"evt-multi-{index}", "model_id": "fraud",
            "model_version": "1", "prediction_id": f"pred-multi-{index}",
            "occurred_at": f"2026-12-11T10:0{index}:00Z",
            "prediction": prediction,
        }
        assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
        observed = {
            "model_id": "fraud", "prediction_id": f"pred-multi-{index}",
            "label": label, "observed_at": "2026-12-12T10:00:00Z",
        }
        assert client.post("/api/v1/labels", json=observed, headers=headers).status_code == 200

    response = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/performance",
        params={
            "start": "2026-12-11T00:00:00Z",
            "end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "min_samples": 3,
        },
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["status"] == "insufficient_evidence"
    assert response.json()["metrics"] is None
    assert response.json()["reason"] == "incompatible_or_invalid_binary_classification_labels"


def test_monitoring_performance_distinguishes_unknown_version_from_empty_window(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": "Bearer secret"}
    _register_model(client, headers)
    response = client.get(
        "/api/v1/models/fraud/versions/does-not-exist/monitoring/performance",
        params={
            "start": "2026-12-11T00:00:00Z",
            "end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
        },
        headers=headers,
    )
    assert response.status_code == 404


def test_api_refuses_to_start_without_authentication_by_default(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from modelguard.api import create_app

    monkeypatch.delenv("MODELGUARD_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="authentication is not configured"):
        create_app(str(tmp_path / "events.db"))


def test_unauthenticated_mode_requires_explicit_opt_in(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app

    monkeypatch.delenv("MODELGUARD_API_KEY", raising=False)
    client = TestClient(create_app(
        str(tmp_path / "events.db"), allow_unauthenticated=True,
    ))
    assert client.get("/api/v1/models").status_code == 200
