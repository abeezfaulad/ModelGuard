import pytest


TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _test_client(database, key=TEST_API_KEY):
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


def _post_prediction(client, headers, *, event_id, prediction_id, prediction, confidence=None, model="fraud", version="1"):
    payload = {
        "event_id": event_id,
        "model_id": model,
        "model_version": version,
        "prediction_id": prediction_id,
        "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": prediction,
    }
    if confidence is not None:
        payload["confidence"] = confidence
    assert client.post("/api/v1/predictions", json=payload, headers=headers).status_code == 200


def _post_label(client, headers, *, prediction_id, label, model="fraud"):
    assert client.post(
        "/api/v1/labels",
        json={
            "model_id": model,
            "prediction_id": prediction_id,
            "label": label,
            "observed_at": "2026-12-12T10:00:00Z",
        },
        headers=headers,
    ).status_code == 200


def test_regression_and_confidence_monitoring_end_to_end(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)

    for index, (prediction, label, confidence) in enumerate([
        (1, 1, 0.9), (1, 1, 0.8), (0, 1, 0.2), (0, 1, 0.1),
    ]):
        prediction_id = f"cal-{index}"
        _post_prediction(
            client, headers, event_id=f"cal-event-{index}",
            prediction_id=prediction_id, prediction=prediction, confidence=confidence,
        )
        _post_label(client, headers, prediction_id=prediction_id, label=label)

    common = {
        "start": "2026-12-11T00:00:00Z",
        "end": "2026-12-12T00:00:00Z",
        "labels_as_of": "2026-12-13T00:00:00Z",
        "min_samples": 4,
    }
    calibration = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/confidence",
        params={**common, "bins": 5}, headers=headers,
    )
    assert calibration.status_code == 200
    assert calibration.json()["status"] == "measured"
    assert calibration.json()["metrics"]["expected_calibration_error"] == pytest.approx(0.15)
    assert "not positive-class probability calibration" in calibration.json()["interpretation"]


def test_regression_monitoring_requires_numeric_finite_evidence(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    model = client.post(
        "/api/v1/models", json={"model_id": "reg", "display_name": "Regressor"},
        headers=headers,
    )
    assert model.status_code == 201
    version = client.post("/api/v1/models/reg/versions", json={"version": "v1"}, headers=headers)
    assert version.status_code == 201
    for index, (prediction, label) in enumerate([(1.0, 1.5), (2.0, 2.0), (3.0, 2.5)]):
        _post_prediction(
            client, headers, event_id=f"reg-event-{index}",
            prediction_id=f"reg-{index}", prediction=prediction, model="reg", version="v1",
        )
        _post_label(client, headers, prediction_id=f"reg-{index}", label=label, model="reg")
    result = client.get(
        "/api/v1/models/reg/versions/v1/monitoring/regression",
        params={
            "start": "2026-12-11T00:00:00Z", "end": "2026-12-12T00:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z", "min_samples": 3,
        },
        headers=headers,
    )
    assert result.status_code == 200
    assert result.json()["status"] == "measured"
    assert result.json()["metrics"]["mae"] == pytest.approx(1 / 3)


def test_reference_profile_drift_operations_and_investigation_workflow(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)

    profile = {
        "profile_id": "baseline-2026-12",
        "features": {
            "amount": {"kind": "numeric", "edges": [0, 1, 2], "counts": [90, 10]},
        },
    }
    created = client.post(
        "/api/v1/models/fraud/versions/1/reference-profiles",
        json=profile, headers=headers,
    )
    assert created.status_code == 201 and created.json()["inserted"] is True
    replay = client.post(
        "/api/v1/models/fraud/versions/1/reference-profiles",
        json=profile, headers=headers,
    )
    assert replay.status_code == 201 and replay.json()["inserted"] is False

    drift = client.post(
        "/api/v1/models/fraud/versions/1/monitoring/drift",
        json={
            "profile_id": "baseline-2026-12",
            "current_features": {
                "amount": {"kind": "numeric", "edges": [0, 1, 2], "counts": [10, 90]},
            },
            "min_samples": 10,
            "warning_psi": 0.1,
            "critical_psi": 0.25,
        },
        headers=headers,
    )
    assert drift.status_code == 200
    assert drift.json()["status"] == "drift_detected"
    assert drift.json()["features"]["amount"]["status"] == "high_shift"
    assert "not proof" in drift.json()["interpretation"]

    for index, status in enumerate(["ok", "failed"]):
        event = {
            "event_id": f"ops-{index}", "model_id": "fraud", "model_version": "1",
            "component": "inference-api", "status": status,
            "occurred_at": f"2026-12-11T10:0{index}:00Z",
            "latency_ms": 25 if status == "ok" else 250,
            "error_code": "UPSTREAM_TIMEOUT" if status == "failed" else None,
        }
        assert client.post("/api/v1/operational-events", json=event, headers=headers).status_code == 201
    operations = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/operations",
        params={
            "start": "2026-12-11T00:00:00Z", "end": "2026-12-12T00:00:00Z",
            "min_events": 2, "failure_rate_threshold": 0.1,
        },
        headers=headers,
    )
    assert operations.status_code == 200
    assert operations.json()["status"] == "failed"
    assert operations.json()["failed_count"] == 1

    investigation_payload = {
        "investigation_id": "investigation-001",
        "model_id": "fraud", "model_version": "1",
        "window_start": "2026-12-11T00:00:00Z",
        "window_end": "2026-12-12T00:00:00Z",
        "signals": {
            "performance": "healthy",
            "drift": "drift_detected",
            "operations": "failed",
        },
        "evidence_refs": ["baseline-2026-12", "ops-1"],
    }
    investigation = client.post(
        "/api/v1/investigations", json=investigation_payload, headers=headers,
    )
    assert investigation.status_code == 201
    assert investigation.json()["status"] == "degraded"
    replay = client.post(
        "/api/v1/investigations", json=investigation_payload, headers=headers,
    )
    assert replay.status_code == 201
    assert replay.json()["inserted"] is False
    listed = client.get(
        "/api/v1/models/fraud/versions/1/investigations", headers=headers,
    )
    assert listed.status_code == 200
    assert listed.json()["investigations"][0]["investigation_id"] == "investigation-001"

    unsafe_reference = {**investigation_payload, "investigation_id": "investigation-unsafe",
                        "evidence_refs": ["operator@example.com"]}
    rejected = client.post(
        "/api/v1/investigations", json=unsafe_reference, headers=headers,
    )
    assert rejected.status_code == 422


def test_operational_events_are_idempotent_and_bound_error_code_length(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    event = {
        "event_id": "ops-idem", "model_id": "fraud", "model_version": "1",
        "component": "batch-loader", "status": "degraded",
        "occurred_at": "2026-12-11T10:00:00Z", "latency_ms": 12.5,
        "error_code": "SOURCE_LAG",
    }
    first = client.post("/api/v1/operational-events", json=event, headers=headers)
    second = client.post("/api/v1/operational-events", json=event, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()["inserted"] is True
    assert second.json()["inserted"] is False
    invalid = {**event, "event_id": "ops-raw", "error_code": "user@example.com"}
    assert client.post("/api/v1/operational-events", json=invalid, headers=headers).status_code == 422


def test_reference_profile_rejects_unhashable_categorical_categories(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    response = client.post(
        "/api/v1/models/fraud/versions/1/reference-profiles",
        json={
            "profile_id": "bad-categories",
            "features": {
                "segment": {
                    "kind": "categorical",
                    "categories": [["not-a-string"]],
                    "counts": [10],
                },
            },
        },
        headers=headers,
    )
    assert response.status_code == 422


def test_operational_event_timestamp_must_be_timezone_aware(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    response = client.post(
        "/api/v1/operational-events",
        json={
            "event_id": "ops-bad-time", "model_id": "fraud", "model_version": "1",
            "component": "loader", "status": "ok",
            "occurred_at": "2026-12-11T10:00:00",
        },
        headers=headers,
    )
    assert response.status_code == 422
