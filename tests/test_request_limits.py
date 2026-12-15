import sqlite3

from fastapi.testclient import TestClient
import pytest

from modelguard.api import create_app


API_KEY = "request-limit-test-modelguard-key-32-bytes"


def test_api_rejects_oversized_json_before_model_validation(tmp_path):
    app = create_app(
        str(tmp_path / "request-limit.db"),
        api_key=API_KEY,
        max_request_body_bytes=1024,
    )
    client = TestClient(app)
    response = client.post(
        "/api/v1/models",
        headers={"Authorization": f"Bearer {API_KEY}"},
        json={
            "model_id": "large-model",
            "display_name": "Large model",
            "metadata": {"payload": "x" * 2048},
        },
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "request body exceeds configured limit"
    assert client.get("/health").status_code == 200


def test_request_body_limit_configuration_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="at least 1024"):
        create_app(
            str(tmp_path / "invalid-limit.db"),
            api_key=API_KEY,
            max_request_body_bytes=0,
        )

def test_empty_optional_oidc_environment_is_treated_as_unconfigured(tmp_path, monkeypatch):
    for name in (
        "MODELGUARD_OIDC_ISSUER",
        "MODELGUARD_OIDC_AUDIENCE",
        "MODELGUARD_OIDC_JWKS_URL",
    ):
        monkeypatch.setenv(name, "")

    app = create_app(
        str(tmp_path / "empty-oidc.db"),
        api_key=API_KEY,
    )
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}

def test_readiness_checks_event_store_and_lifecycle_ledger(tmp_path):
    app = create_app(
        str(tmp_path / "readiness.db"),
        api_key=API_KEY,
    )
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").json() == {"status": "ready"}

        def fail_readiness():
            raise sqlite3.OperationalError("database unavailable")

        app.state.event_store.health_check = fail_readiness
        response = client.get("/ready")
        assert response.status_code == 503
        assert response.json()["detail"] == "storage is not ready"

def test_api_rejects_oversized_chunked_body_without_content_length(tmp_path):
    app = create_app(
        str(tmp_path / "chunked-limit.db"),
        api_key=API_KEY,
        max_request_body_bytes=1024,
    )
    with TestClient(app) as client:
        def chunks():
            yield b'{"model_id":"chunked-model","metadata":{"payload":"'
            yield b"x" * 2048
            yield b'"}}'

        response = client.post(
            "/api/v1/models",
            headers={"Authorization": f"Bearer {API_KEY}"},
            content=chunks(),
        )
        assert response.status_code == 413
