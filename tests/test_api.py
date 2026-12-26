import sqlite3

import pytest


TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _test_client(database, key=TEST_API_KEY, **app_options):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    return TestClient(create_app(str(database), api_key=key, **app_options))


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
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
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
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    event = {
        "event_id": "evt-1", "model_id": "fraud", "model_version": "unknown",
        "prediction_id": "pred-1", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1,
    }
    # Unknown and foreign-workspace model identities are deliberately indistinguishable.
    assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 404


def test_registry_rejects_conflicting_model_identity(tmp_path):
    client = _test_client(tmp_path / "events.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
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
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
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
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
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
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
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
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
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


def test_scoped_api_key_role_permissions_and_revocation(tmp_path):
    client = _test_client(tmp_path / "security.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, owner)

    issued = client.post(
        "/api/v1/security/api-keys",
        json={"role": "ingestor"},
        headers=owner,
    )
    assert issued.status_code == 201
    body = issued.json()
    key = body["api_key"]
    credential_id = body["credential_id"]
    ingestor = {"Authorization": f"Bearer {key}"}

    # A scoped ingestor can submit telemetry for its workspace but cannot
    # mutate the model registry or mint further credentials.
    event = {
        "event_id": "evt-ingestor", "model_id": "fraud", "model_version": "1",
        "prediction_id": "pred-ingestor", "occurred_at": "2026-12-11T10:00:00Z",
        "prediction": 1,
    }
    assert client.post("/api/v1/predictions", json=event, headers=ingestor).status_code == 200
    assert client.post(
        "/api/v1/models",
        json={"model_id": "blocked", "display_name": "Blocked"},
        headers=ingestor,
    ).status_code == 403
    assert client.post(
        "/api/v1/security/api-keys", json={"role": "owner"}, headers=ingestor,
    ).status_code == 403

    revoked = client.delete(
        f"/api/v1/security/api-keys/{credential_id}", headers=owner,
    )
    assert revoked.status_code == 200
    assert client.get("/api/v1/models", headers=ingestor).status_code == 401


def test_workspace_isolation_hides_foreign_models_and_filters_registry(tmp_path):
    client = _test_client(tmp_path / "workspaces.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    created = client.post(
        "/api/v1/workspaces",
        json={"workspace_id": "team-b", "name": "Team B"},
        headers=owner,
    )
    assert created.status_code == 201
    team_b_key = created.json()["initial_admin_api_key"]
    team_b = {"Authorization": f"Bearer {team_b_key}"}

    model = client.post(
        "/api/v1/models",
        json={"model_id": "team-b-model", "display_name": "Team B model"},
        headers=team_b,
    )
    assert model.status_code == 201
    assert [item["model_id"] for item in client.get("/api/v1/models", headers=team_b).json()["models"]] == ["team-b-model"]
    assert client.get("/api/v1/models/team-b-model/predictions/nope/label", headers=owner).status_code == 404
    assert client.get("/api/v1/models", headers=owner).json()["models"] == []


def test_api_key_secret_is_not_persisted_in_plaintext(tmp_path):
    from modelguard.storage import SQLiteEventStore

    database = tmp_path / "hashed-keys.db"
    client = _test_client(database)
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    response = client.post(
        "/api/v1/security/api-keys",
        json={"role": "reader"},
        headers=owner,
    )
    assert response.status_code == 201
    plaintext = response.json()["api_key"]
    store = SQLiteEventStore(database)
    try:
        rows = store._connection.execute(
            "SELECT key_hash FROM api_credentials"
        ).fetchall()
        assert plaintext not in [row["key_hash"] for row in rows]
        assert all(len(row["key_hash"]) == 64 for row in rows)
    finally:
        store.close()


def test_expired_api_key_cannot_authenticate(tmp_path):
    client = _test_client(tmp_path / "expired.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    issued = client.post(
        "/api/v1/security/api-keys",
        json={"role": "reader", "expires_at": "2000-01-01T00:00:00Z"},
        headers=owner,
    )
    assert issued.status_code == 422


def test_admin_cannot_revoke_higher_privilege_owner_credential(tmp_path):
    client = _test_client(tmp_path / "credential-hierarchy.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    issued_owner = client.post(
        "/api/v1/security/api-keys", json={"role": "owner"}, headers=owner,
    )
    assert issued_owner.status_code == 201
    owner_id = issued_owner.json()["credential_id"]

    issued_admin = client.post(
        "/api/v1/security/api-keys", json={"role": "admin"}, headers=owner,
    )
    assert issued_admin.status_code == 201
    admin = {"Authorization": f"Bearer {issued_admin.json()['api_key']}"}
    response = client.delete(
        f"/api/v1/security/api-keys/{owner_id}", headers=admin,
    )
    assert response.status_code == 403


def test_model_id_cannot_be_claimed_by_another_workspace(tmp_path):
    client = _test_client(tmp_path / "model-collision.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, owner)
    created = client.post(
        "/api/v1/workspaces",
        json={"workspace_id": "other", "name": "Other"},
        headers=owner,
    )
    other = {"Authorization": f"Bearer {created.json()['initial_admin_api_key']}"}
    response = client.post(
        "/api/v1/models",
        json={"model_id": "fraud", "display_name": "Fraud detector"},
        headers=other,
    )
    assert response.status_code == 409


def test_security_credential_events_are_audited_and_chain_verifies(tmp_path):
    client = _test_client(tmp_path / "security-audit.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    issued = client.post(
        "/api/v1/security/api-keys", json={"role": "reader"}, headers=owner,
    )
    assert issued.status_code == 201
    credential_id = issued.json()["credential_id"]
    revoked = client.delete(
        f"/api/v1/security/api-keys/{credential_id}", headers=owner,
    )
    assert revoked.status_code == 200

    events = client.get("/api/v1/security/audit", headers=owner)
    assert events.status_code == 200
    actions = [event["action"] for event in events.json()["events"]]
    assert actions == ["credential.revoked", "credential.created"]
    verified = client.get("/api/v1/security/audit/verify", headers=owner)
    assert verified.status_code == 200
    assert verified.json()["valid"] is True


def test_security_audit_events_are_append_only(tmp_path):
    from modelguard.storage import SQLiteEventStore

    database = tmp_path / "security-audit-immutable.db"
    client = _test_client(database)
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    response = client.post(
        "/api/v1/security/api-keys", json={"role": "reader"}, headers=owner,
    )
    assert response.status_code == 201

    store = SQLiteEventStore(database)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            store._connection.execute(
                "UPDATE security_audit_events SET action = 'forged' WHERE audit_id = 1"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            store._connection.execute(
                "DELETE FROM security_audit_events WHERE audit_id = 1"
            )
    finally:
        store.close()


def test_authenticated_api_requests_are_rate_limited_per_credential(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app

    client = TestClient(create_app(
        str(tmp_path / "rate-limit.db"),
        api_key=TEST_API_KEY,
        rate_limit_requests=2,
        rate_limit_window_seconds=60,
    ))
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    assert client.get("/api/v1/models", headers=headers).status_code == 200
    assert client.get("/api/v1/models", headers=headers).status_code == 200
    limited = client.get("/api/v1/models", headers=headers)
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1


def test_unauthenticated_api_requests_are_rate_limited_by_client_ip(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app

    client = TestClient(create_app(
        str(tmp_path / "unauth-rate-limit.db"),
        api_key=TEST_API_KEY,
        unauthenticated_rate_limit_requests=2,
        rate_limit_window_seconds=60,
    ))
    assert client.get("/api/v1/models").status_code == 401
    assert client.get("/api/v1/models").status_code == 401
    assert client.get("/api/v1/models").status_code == 429


def test_rate_limit_configuration_rejects_invalid_values(tmp_path):
    pytest.importorskip("fastapi")
    from modelguard.api import create_app

    with pytest.raises(ValueError, match="positive integers"):
        create_app(
            str(tmp_path / "bad-rate-limit.db"),
            api_key=TEST_API_KEY,
            rate_limit_requests=0,
        )


def test_generated_api_key_is_verified_against_its_credential_id(tmp_path):
    client = _test_client(tmp_path / "key-id-verification.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    issued = client.post(
        "/api/v1/security/api-keys", json={"role": "reader"}, headers=owner,
    )
    assert issued.status_code == 201
    key = issued.json()["api_key"]
    assert client.get("/api/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == 200

    prefix, credential_id, secret = key.split("_", 2)
    replacement = "A" if secret[-1] != "A" else "B"
    tampered = f"{prefix}_{credential_id}_{secret[:-1]}{replacement}"
    assert client.get(
        "/api/v1/models", headers={"Authorization": f"Bearer {tampered}"},
    ).status_code == 401


def test_api_rejects_short_bootstrap_secret(tmp_path):
    pytest.importorskip("fastapi")
    from modelguard.api import create_app

    with pytest.raises(ValueError, match="at least 32 characters"):
        create_app(str(tmp_path / "weak-bootstrap.db"), api_key="short-secret")


def test_oidc_identity_requires_workspace_membership_and_respects_role(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    import modelguard.api as api

    class FakeVerifier:
        def __init__(self, **kwargs):
            self.issuer = kwargs["issuer"]

        def verify(self, token):
            if token != "signed-test-access-token":
                from modelguard.oidc import OIDCAuthenticationError
                raise OIDCAuthenticationError("invalid")
            return {"iss": self.issuer, "sub": "user-123"}

    monkeypatch.setattr(api, "OIDCVerifier", FakeVerifier)
    client = TestClient(api.create_app(
        str(tmp_path / "oidc.db"),
        api_key=TEST_API_KEY,
        oidc_issuer="https://identity.example.test/",
        oidc_audience="modelguard-api",
        oidc_jwks_url="https://identity.example.test/.well-known/jwks.json",
    ))
    owner = {
        "Authorization": f"Bearer {TEST_API_KEY}",
        "X-ModelGuard-Workspace": "default",
    }
    granted = client.post(
        "/api/v1/identity/memberships",
        json={"subject": "user-123", "role": "reader"},
        headers=owner,
    )
    assert granted.status_code == 201
    user_headers = {
        "Authorization": "Bearer signed-test-access-token",
        "X-ModelGuard-Workspace": "default",
    }
    assert client.get("/api/v1/models", headers=user_headers).status_code == 200
    assert client.post(
        "/api/v1/models",
        json={"model_id": "denied", "display_name": "Denied"},
        headers=user_headers,
    ).status_code == 403
    assert client.get(
        "/api/v1/models",
        headers={"Authorization": "Bearer signed-test-access-token"},
    ).status_code == 401
    assert client.get(
        "/api/v1/models",
        headers={**user_headers, "X-ModelGuard-Workspace": "other"},
    ).status_code == 401
    revoked = client.delete(
        "/api/v1/identity/memberships?subject=user-123",
        headers=owner,
    )
    assert revoked.status_code == 200
    assert client.get("/api/v1/models", headers=user_headers).status_code == 401


def test_oidc_membership_role_grants_are_limited_by_actor_permissions(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    import modelguard.api as api

    class FakeVerifier:
        def __init__(self, **kwargs):
            self.issuer = kwargs["issuer"]

        def verify(self, token):
            return {"iss": self.issuer, "sub": "admin-user"}

    monkeypatch.setattr(api, "OIDCVerifier", FakeVerifier)
    client = TestClient(api.create_app(
        str(tmp_path / "oidc-role.db"),
        api_key=TEST_API_KEY,
        oidc_issuer="https://identity.example.test/",
        oidc_audience="modelguard-api",
        oidc_jwks_url="https://identity.example.test/jwks",
    ))
    owner = {"Authorization": f"Bearer {TEST_API_KEY}", "X-ModelGuard-Workspace": "default"}
    assert client.post(
        "/api/v1/identity/memberships",
        json={"subject": "admin-user", "role": "analyst"},
        headers=owner,
    ).status_code == 201
    analyst = {"Authorization": "Bearer any-token", "X-ModelGuard-Workspace": "default"}
    assert client.post(
        "/api/v1/identity/memberships",
        json={"subject": "other-user", "role": "owner"},
        headers=analyst,
    ).status_code == 403


def test_oidc_membership_admin_requires_oidc_configuration(tmp_path):
    client = _test_client(tmp_path / "no-oidc.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    result = client.post(
        "/api/v1/identity/memberships",
        json={"subject": "user-1", "role": "reader"},
        headers=headers,
    )
    assert result.status_code == 503



def test_foreign_workspace_cannot_ingest_label_or_probe_prediction_existence(tmp_path):
    client = _test_client(tmp_path / "workspace-probe.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    created = client.post(
        "/api/v1/workspaces",
        json={"workspace_id": "isolated-team", "name": "Isolated team"},
        headers=owner,
    )
    assert created.status_code == 201
    isolated = {"Authorization": f"Bearer {created.json()['initial_admin_api_key']}"}
    _register_model(client, isolated)

    foreign_event = {
        "event_id": "foreign-event", "model_id": "fraud", "model_version": "1",
        "prediction_id": "secret-prediction", "occurred_at": "2026-12-14T10:00:00Z",
        "prediction": 1,
    }
    # All foreign-resource operations use the same not-found boundary. The
    # response must not reveal whether a model or prediction exists elsewhere.
    assert client.post(
        "/api/v1/predictions", json=foreign_event, headers=owner,
    ).status_code == 404
    assert client.post(
        "/api/v1/labels",
        json={
            "model_id": "fraud", "prediction_id": "secret-prediction",
            "label": 1, "observed_at": "2026-12-14T11:00:00Z",
        },
        headers=owner,
    ).status_code == 404
    assert client.get(
        "/api/v1/models/fraud/predictions/secret-prediction/label",
        headers=owner,
    ).status_code == 404
    assert client.get("/api/v1/models", headers=owner).json()["models"] == []


def test_concurrent_duplicate_prediction_posts_are_idempotent(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    client = _test_client(tmp_path / "concurrent-idempotency.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    event = {
        "event_id": "one-logical-event", "model_id": "fraud", "model_version": "1",
        "prediction_id": "one-logical-prediction",
        "occurred_at": "2026-12-14T10:00:00Z", "prediction": 1,
        "confidence": 0.91,
    }

    def submit(_):
        response = client.post("/api/v1/predictions", json=event, headers=headers)
        assert response.status_code == 200
        return response.json()["inserted"]

    with ThreadPoolExecutor(max_workers=12) as pool:
        inserted = list(pool.map(submit, range(48)))

    assert inserted.count(True) == 1
    assert inserted.count(False) == 47


def test_concurrent_distinct_prediction_posts_are_all_persisted(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    client = _test_client(tmp_path / "concurrent-ingestion.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)

    def submit(index):
        event = {
            "event_id": f"parallel-event-{index}", "model_id": "fraud",
            "model_version": "1", "prediction_id": f"parallel-prediction-{index}",
            "occurred_at": f"2026-12-14T10:{index // 60:02d}:{index % 60:02d}Z",
            "prediction": index % 2,
        }
        response = client.post("/api/v1/predictions", json=event, headers=headers)
        assert response.status_code == 200
        assert response.json()["inserted"] is True

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(submit, range(60)))

    from modelguard.storage import SQLiteEventStore

    store = SQLiteEventStore(tmp_path / "concurrent-ingestion.db")
    try:
        count = store._connection.execute(
            "SELECT COUNT(*) FROM prediction_events WHERE model_id = 'fraud'"
        ).fetchone()[0]
        assert count == 60
    finally:
        store.close()


def test_investigation_warning_creates_alert_and_alert_can_be_acknowledged(tmp_path):
    client = _test_client(tmp_path / "alerts.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    investigation = {
        "investigation_id": "investigation-alert-1",
        "model_id": "fraud",
        "model_version": "1",
        "window_start": "2026-12-11T00:00:00Z",
        "window_end": "2026-12-12T00:00:00Z",
        "signals": {
            "performance": "healthy",
            "drift": "drift_detected",
            "operations": "healthy",
        },
        "evidence_refs": ["profile:baseline-1"],
    }
    created = client.post("/api/v1/investigations", json=investigation, headers=headers)
    assert created.status_code == 201
    assert created.json()["status"] == "warning"

    url = "/api/v1/models/fraud/versions/1/alerts"
    listed = client.get(url, headers=headers)
    assert listed.status_code == 200
    alerts = listed.json()["alerts"]
    assert len(alerts) == 1
    assert alerts[0]["investigation_id"] == "investigation-alert-1"
    assert alerts[0]["severity"] == "warning"
    assert alerts[0]["status"] == "open"

    alert_id = alerts[0]["alert_id"]
    ack_url = f"{url}/{alert_id}/acknowledge"
    acknowledged = client.post(ack_url, headers=headers)
    assert acknowledged.status_code == 200
    assert acknowledged.json()["acknowledged"] is True
    assert acknowledged.json()["changed"] is True
    assert acknowledged.json()["audit_recorded"] is True
    replay = client.post(ack_url, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["changed"] is False

    final_alert = client.get(url, headers=headers).json()["alerts"][0]
    assert final_alert["status"] == "acknowledged"
    assert final_alert["acknowledged_at"]
    assert final_alert["acknowledged_by"] == "bootstrap"
    audit = client.get("/api/v1/models/fraud/versions/1/audit", headers=headers)
    assert audit.status_code == 200
    assert any(event["action"] == "alert.acknowledged" for event in audit.json()["events"])


@pytest.mark.parametrize(
    "failing_table",
    ["investigations", "alert_events", "audit_events", "notification_outbox"],
)
def test_investigation_bundle_rolls_back_at_every_persistence_boundary(
    tmp_path, monkeypatch, failing_table,
):
    import base64
    import os
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    pytest.importorskip("cryptography")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app

    monkeypatch.setenv(
        "MODELGUARD_NOTIFICATION_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )
    app = create_app(str(tmp_path / "atomic-investigation.db"), api_key=TEST_API_KEY)
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
        service = client.app.state.notification_service
        monkeypatch.setattr(service, "validate_url", lambda url: "hooks.example.com")
        destination = client.post(
            "/api/v1/notifications/destinations",
            headers=headers,
            json={
                "destination_id": "atomic-ops", "name": "Atomic operations",
                "endpoint_url": "https://hooks.example.com/ingest",
                "secret": "test-secret-material-that-is-long-enough",
                "enabled": True, "minimum_severity": "warning",
                "max_attempts": 3, "backoff_seconds": 10,
            },
        )
        assert destination.status_code == 201
        _register_model(client, headers)
        store = client.app.state.event_store
        trigger_name = f"reject_{failing_table}_insert"
        store._connection.execute(
            f"CREATE TRIGGER {trigger_name} BEFORE INSERT ON {failing_table} "
            "BEGIN SELECT RAISE(ABORT, 'injected persistence boundary failure'); END"
        )
        store._connection.commit()
        investigation = {
            "investigation_id": "atomic-rollback-1",
            "model_id": "fraud",
            "model_version": "1",
            "window_start": "2026-12-11T00:00:00Z",
            "window_end": "2026-12-12T00:00:00Z",
            "signals": {
                "performance": "healthy",
                "drift": "drift_detected",
                "operations": "healthy",
            },
            "evidence_refs": ["profile:baseline-1"],
        }
        failed = client.post("/api/v1/investigations", json=investigation, headers=headers)
        assert failed.status_code == 500
        assert store.list_investigations(model_id="fraud", model_version="1") == []
        assert store.list_alerts(model_id="fraud", model_version="1") == []
        assert store.list_audit_events(model_id="fraud", model_version="1") == []
        assert client.get("/api/v1/notifications/deliveries", headers=headers).json()["deliveries"] == []

        store._connection.execute(f"DROP TRIGGER {trigger_name}")
        store._connection.commit()
        recovered = client.post("/api/v1/investigations", json=investigation, headers=headers)
        assert recovered.status_code == 201
        assert recovered.json()["inserted"] is True
        assert recovered.json()["notification_deliveries_queued"] == 1
        audit = store.list_audit_events(model_id="fraud", model_version="1")
        assert sum(event["action"] == "investigation.created" for event in audit) == 1


def test_investigation_bundle_survives_app_restart_and_replay_is_idempotent(tmp_path, monkeypatch):
    import base64
    import os
    import sqlite3
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    pytest.importorskip("cryptography")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    from modelguard.notifications import NotificationService

    database = tmp_path / "restart-recovery.db"
    monkeypatch.setenv(
        "MODELGUARD_NOTIFICATION_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )
    monkeypatch.setattr(NotificationService, "validate_url", lambda self, url: "hooks.example.com")
    payload = {
        "investigation_id": "restart-replay-1",
        "model_id": "fraud", "model_version": "1",
        "window_start": "2026-12-11T00:00:00Z",
        "window_end": "2026-12-12T00:00:00Z",
        "signals": {
            "performance": "healthy", "drift": "drift_detected",
            "operations": "healthy",
        },
        "evidence_refs": ["profile:baseline-1"],
    }

    first_app = create_app(str(database), api_key=TEST_API_KEY)
    with TestClient(first_app) as first:
        headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
        _register_model(first, headers)
        created = first.post(
            "/api/v1/notifications/destinations", headers=headers,
            json={
                "destination_id": "restart-ops", "name": "Restart operations",
                "endpoint_url": "https://hooks.example.com/ingest",
                "secret": "test-secret-material-that-is-long-enough",
                "enabled": True, "minimum_severity": "warning",
                "max_attempts": 3, "backoff_seconds": 10,
            },
        )
        assert created.status_code == 201
        response = first.post("/api/v1/investigations", headers=headers, json=payload)
        assert response.status_code == 201
        assert response.json()["notification_deliveries_queued"] == 1

    # A fresh API and notification service instance recover the committed bundle.
    second_app = create_app(str(database), api_key=TEST_API_KEY)
    with TestClient(second_app) as second:
        headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
        store = second.app.state.event_store
        investigations = store.list_investigations(model_id="fraud", model_version="1")
        assert [item["investigation_id"] for item in investigations] == ["restart-replay-1"]
        alerts = store.list_alerts(model_id="fraud", model_version="1")
        assert len(alerts) == 1
        audit = store.list_audit_events(model_id="fraud", model_version="1")
        assert sum(item["entity_id"] == "restart-replay-1" for item in audit) == 1
        delivery = second.app.state.notification_service.db.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE alert_id=?",
            (alerts[0]["alert_id"],),
        ).fetchone()[0]
        assert delivery == 1

        replay = second.post("/api/v1/investigations", headers=headers, json=payload)
        assert replay.status_code == 201
        assert replay.json()["inserted"] is False
        assert replay.json()["notification_deliveries_queued"] == 0
        assert len(store.list_alerts(model_id="fraud", model_version="1")) == 1
        assert sum(
            item["entity_id"] == "restart-replay-1"
            for item in store.list_audit_events(model_id="fraud", model_version="1")
        ) == 1
        assert second.app.state.notification_service.db.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE alert_id=?",
            (alerts[0]["alert_id"],),
        ).fetchone()[0] == 1
        assert store.verify_audit_chain()["valid"] is True

    # SQLite itself must report a healthy persisted database after restart.
    connection = sqlite3.connect(database)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def test_concurrent_investigation_replays_create_one_alert_audit_and_outbox(tmp_path, monkeypatch):
    import base64
    import os
    from concurrent.futures import ThreadPoolExecutor
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    pytest.importorskip("cryptography")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app
    from modelguard.notifications import NotificationService
    from modelguard.storage import SQLiteEventStore

    database = tmp_path / "concurrent-investigation-replay.db"
    monkeypatch.setenv(
        "MODELGUARD_NOTIFICATION_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )
    monkeypatch.setattr(NotificationService, "validate_url", lambda self, url: "hooks.example.com")
    app = create_app(str(database), api_key=TEST_API_KEY)
    stores = []
    try:
        with TestClient(app) as client:
            headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
            _register_model(client, headers)
            destination = client.post(
                "/api/v1/notifications/destinations", headers=headers,
                json={
                    "destination_id": "concurrent-ops", "name": "Concurrent operations",
                    "endpoint_url": "https://hooks.example.com/ingest",
                    "secret": "test-secret-material-that-is-long-enough",
                    "enabled": True, "minimum_severity": "warning",
                    "max_attempts": 3, "backoff_seconds": 10,
                },
            )
            assert destination.status_code == 201
            stores.extend(SQLiteEventStore(database) for _ in range(8))
            kwargs = {
                "investigation_id": "concurrent-investigation-1",
                "model_id": "fraud", "model_version": "1",
                "created_at": "2026-12-11T12:00:00Z",
                "window_start": "2026-12-11T00:00:00Z",
                "window_end": "2026-12-12T00:00:00Z",
                "status": "warning", "rationale": "concurrent duplicate replay",
                "evidence": {"provenance": "test"},
                "workspace_id": "default", "actor": "bootstrap",
                "audit_action": "investigation.evaluated",
                "audit_details": {"status": "warning", "provenance": "test"},
            }
            with ThreadPoolExecutor(max_workers=len(stores)) as pool:
                results = list(pool.map(lambda store: store.record_investigation_bundle(**kwargs), stores))

            assert sum(inserted for inserted, _queued in results) == 1
            assert sum(queued for _inserted, queued in results) == 1
            store = client.app.state.event_store
            assert len(store.list_investigations(model_id="fraud", model_version="1")) == 1
            assert len(store.list_alerts(model_id="fraud", model_version="1")) == 1
            audit = store.list_audit_events(model_id="fraud", model_version="1")
            assert sum(
                event["action"] == "investigation.evaluated"
                and event["entity_id"] == "concurrent-investigation-1"
                for event in audit
            ) == 1
            outbox_count = client.app.state.notification_service.db.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE alert_id=?",
                ("alert-" + __import__("hashlib").sha256(
                    b"concurrent-investigation-1"
                ).hexdigest()[:32],),
            ).fetchone()[0]
            assert outbox_count == 1
            assert store.verify_audit_chain()["valid"] is True
    finally:
        for store in stores:
            store.close()


def test_healthy_and_insufficient_investigations_do_not_create_alerts(tmp_path):
    client = _test_client(tmp_path / "alerts.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    for investigation_id, signals in [
        ("healthy-1", {"performance": "healthy", "drift": "within_threshold", "operations": "healthy"}),
        ("insufficient-1", {"performance": "insufficient_evidence", "drift": "insufficient_evidence", "operations": "insufficient_evidence"}),
    ]:
        payload = {
            "investigation_id": investigation_id,
            "model_id": "fraud",
            "model_version": "1",
            "window_start": "2026-12-11T00:00:00Z",
            "window_end": "2026-12-12T00:00:00Z",
            "signals": signals,
            "evidence_refs": [],
        }
        assert client.post("/api/v1/investigations", json=payload, headers=headers).status_code == 201
    alerts = client.get("/api/v1/models/fraud/versions/1/alerts", headers=headers)
    assert alerts.status_code == 200
    assert alerts.json()["alerts"] == []


def test_notification_destinations_are_encrypted_workspace_scoped_and_auto_enqueue(tmp_path, monkeypatch):
    import base64
    import os
    pytest.importorskip("cryptography")
    monkeypatch.setenv(
        "MODELGUARD_NOTIFICATION_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )
    client = _test_client(tmp_path / "notifications.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    service = client.app.state.notification_service
    monkeypatch.setattr(service, "validate_url", lambda url: "hooks.example.com")

    created = client.post(
        "/api/v1/notifications/destinations",
        headers=headers,
        json={
            "destination_id": "ops", "name": "Operations",
            "endpoint_url": "https://hooks.example.com/ingest",
            "secret": "test-secret-material-that-is-long-enough",
            "enabled": True, "minimum_severity": "warning",
            "max_attempts": 4, "backoff_seconds": 15,
        },
    )
    assert created.status_code == 201
    assert created.json()["secret_stored_encrypted"] is True
    destinations = client.get("/api/v1/notifications/destinations", headers=headers)
    assert destinations.status_code == 200
    assert len(destinations.json()["destinations"]) == 1
    assert "secret" not in str(destinations.json()).lower()

    _register_model(client, headers)
    investigation = {
        "investigation_id": "notification-auto-enqueue",
        "model_id": "fraud", "model_version": "1",
        "window_start": "2026-12-11T00:00:00Z",
        "window_end": "2026-12-12T00:00:00Z",
        "signals": {
            "performance": "healthy", "drift": "drift_detected", "operations": "healthy",
        },
        "evidence_refs": [],
    }
    response = client.post("/api/v1/investigations", json=investigation, headers=headers)
    assert response.status_code == 201
    assert response.json()["notification_deliveries_queued"] == 1

    # Investigation, audit append and outbox intent are committed together.
    # Replaying the same immutable decision does not duplicate any side effect.
    replayed = client.post("/api/v1/investigations", json=investigation, headers=headers)
    assert replayed.status_code == 201
    assert replayed.json()["inserted"] is False
    assert replayed.json()["notification_deliveries_queued"] == 0
    audit = client.get("/api/v1/models/fraud/versions/1/audit", headers=headers)
    assert audit.status_code == 200
    assert sum(
        event["action"] == "investigation.created"
        and event["entity_id"] == "notification-auto-enqueue"
        for event in audit.json()["events"]
    ) == 1

    deliveries = client.get("/api/v1/notifications/deliveries", headers=headers)
    assert deliveries.status_code == 200
    assert len(deliveries.json()["deliveries"]) == 1
    assert deliveries.json()["deliveries"][0]["status"] == "pending"

    # Erasing a destination's credential retires it permanently. It must not
    # remain visible or be re-enabled through the operator API.
    deleted = client.delete("/api/v1/notifications/destinations/ops", headers=headers)
    assert deleted.status_code == 200
    retired = client.get("/api/v1/notifications/destinations", headers=headers)
    assert retired.status_code == 200
    assert retired.json()["destinations"] == []
    reenabled = client.patch(
        "/api/v1/notifications/destinations/ops",
        headers=headers,
        json={
            "enabled": True, "minimum_severity": "warning",
            "max_attempts": 4, "backoff_seconds": 15,
        },
    )
    assert reenabled.status_code == 404

    # Destination IDs remain reserved because historical outbox rows reference
    # them. Re-provisioning requires a fresh ID and secret.
    duplicate = client.post(
        "/api/v1/notifications/destinations",
        headers=headers,
        json={
            "destination_id": "ops", "name": "Operations replacement",
            "endpoint_url": "https://hooks.example.com/ingest",
            "secret": "replacement-secret-material-that-is-long-enough",
            "enabled": True, "minimum_severity": "warning",
            "max_attempts": 4, "backoff_seconds": 15,
        },
    )
    assert duplicate.status_code == 409
    replacement = client.post(
        "/api/v1/notifications/destinations",
        headers=headers,
        json={
            "destination_id": "ops-v2", "name": "Operations replacement",
            "endpoint_url": "https://hooks.example.com/ingest",
            "secret": "replacement-secret-material-that-is-long-enough",
            "enabled": True, "minimum_severity": "warning",
            "max_attempts": 4, "backoff_seconds": 15,
        },
    )
    assert replacement.status_code == 201


def test_notification_destination_rejects_non_allowlisted_host(tmp_path, monkeypatch):
    import base64
    import os
    pytest.importorskip("cryptography")
    monkeypatch.setenv(
        "MODELGUARD_NOTIFICATION_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )
    monkeypatch.setenv("MODELGUARD_WEBHOOK_ALLOWED_HOSTS", "allowed.example.com")
    client = _test_client(tmp_path / "notifications.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    response = client.post(
        "/api/v1/notifications/destinations", headers=headers,
        json={
            "destination_id": "bad", "name": "Bad target",
            "endpoint_url": "https://not-allowed.example.net/hook",
            "secret": "test-secret-material-that-is-long-enough",
        },
    )
    assert response.status_code == 422


def test_notification_worker_records_receipt_and_terminal_failure(tmp_path, monkeypatch):
    import base64
    import os
    pytest.importorskip("cryptography")
    monkeypatch.setenv(
        "MODELGUARD_NOTIFICATION_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(os.urandom(32)).decode("ascii"),
    )
    from modelguard.notifications import NotificationService

    service = NotificationService(str(tmp_path / "worker.db"), allowed_hosts="hooks.example.com")
    try:
        monkeypatch.setattr(service, "validate_url", lambda url: "hooks.example.com")
        service.create_destination(
            "ws", "success", "Success", "https://hooks.example.com/hook",
            "test-secret-material-that-is-long-enough", True, "warning", 2, 1, "admin",
        )
        service.enqueue_alert("ws", {"alert_id":"alert-ok","severity":"warning"})
        monkeypatch.setattr(service, "_send", lambda *args: (202, "receipt-42"))
        assert service.deliver_pending(1)["delivered"] == 1
        receipt = service.list_deliveries("ws")[0]
        assert receipt["status"] == "delivered"
        assert receipt["receipt_id"] == "receipt-42"
        assert receipt["response_status"] == 202

        service.update_destination("ws", "success", False, "warning", 2, 1)
        service.create_destination(
            "ws", "failure", "Failure", "https://hooks.example.com/fail",
            "test-secret-material-that-is-long-enough", True, "warning", 1, 1, "admin",
        )
        service.enqueue_alert("ws", {"alert_id":"alert-fail","severity":"warning"})
        monkeypatch.setattr(service, "_send", lambda *args: (_ for _ in ()).throw(RuntimeError("connection refused")))
        assert service.deliver_pending(1)["failed"] == 1
        failed = next(x for x in service.list_deliveries("ws") if x["alert_id"] == "alert-fail")
        assert failed["status"] == "failed"
        assert failed["attempt_count"] == 1
        assert service.retry_delivery("ws", failed["delivery_id"]) is True
        reset = next(x for x in service.list_deliveries("ws") if x["alert_id"] == "alert-fail")
        assert reset["status"] == "pending"
        assert reset["attempt_count"] == 0

        # Exhaust the retried attempt, retire the destination, and ensure
        # operators cannot queue another delivery to an inactive target.
        assert service.deliver_pending(1)["failed"] == 1
        retired_failure = next(
            x for x in service.list_deliveries("ws")
            if x["alert_id"] == "alert-fail"
        )
        assert service.delete_destination("ws", "failure") is True
        assert service.retry_delivery("ws", retired_failure["delivery_id"]) is False
    finally:
        service.close()


def test_investigation_mixed_sample_sufficiency_is_not_misreported_as_drift(tmp_path):
    client = _test_client(tmp_path / "investigation-evidence.db")
    owner = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, owner)
    evaluation_contract = {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification", "metric": "accuracy",
            "label_definition": "ground-truth binary outcome", "positive_label": "1",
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
            "protocol_version": "v1", "exclusions_fingerprint": "sha256:" + "5" * 64,
            "aggregation": "per_observation",
        },
    }
    assert client.post(
        "/api/v1/models/fraud/evaluation-contracts",
        json={"contract_id": "eval-v1", "contract": evaluation_contract},
        headers=owner,
    ).status_code == 201

    issued = client.post(
        "/api/v1/security/api-keys",
        json={"role": "analyst"},
        headers=owner,
    )
    assert issued.status_code == 201
    analyst_id = issued.json()["credential_id"]
    analyst = {"Authorization": f"Bearer {issued.json()['api_key']}"}

    policy = {
        "policy_id": "conservative", "policy_version": "1",
        "min_labeled_samples": 1, "min_operational_events": 1,
        "min_drift_samples": 30, "drift_warning_psi": 0.1,
        "drift_critical_psi": 0.25, "failure_rate_warning": 0.05,
        "failure_rate_critical": 0.2, "max_p95_latency_ms": None,
        "classification_min_accuracy": 0.8, "regression_max_mae": None,
    }
    created_policy = client.post(
        "/api/v1/models/fraud/versions/1/investigation-policies",
        json=policy, headers=analyst,
    )
    assert created_policy.status_code == 201

    baseline = {
        "country": {"kind": "categorical", "categories": ["A", "B"], "counts": [50, 50]},
        "segment": {"kind": "categorical", "categories": ["X", "Y"], "counts": [50, 50]},
    }
    profile = client.post(
        "/api/v1/models/fraud/versions/1/reference-profiles",
        json={"profile_id": "baseline", "features": baseline},
        headers=owner,
    )
    assert profile.status_code == 201

    event = {
        "event_id": "evidence-event", "model_id": "fraud", "model_version": "1",
        "prediction_id": "evidence-prediction",
        "occurred_at": "2026-12-11T10:00:00Z", "prediction": 1,
        "evaluation_contract_id": "eval-v1",
    }
    assert client.post("/api/v1/predictions", json=event, headers=owner).status_code == 200
    label = {
        "model_id": "fraud", "prediction_id": "evidence-prediction",
        "label": 1, "observed_at": "2026-12-12T10:00:00Z",
    }
    assert client.post("/api/v1/labels", json=label, headers=owner).status_code == 200
    operational = {
        "event_id": "evidence-operation", "model_id": "fraud",
        "model_version": "1", "component": "prediction-api",
        "status": "ok", "occurred_at": "2026-12-11T10:30:00Z",
        "latency_ms": 10,
    }
    assert client.post(
        "/api/v1/operational-events", json=operational, headers=owner,
    ).status_code == 201

    common = {
        "model_id": "fraud", "model_version": "1",
        "policy_id": "conservative", "policy_version": "1",
        "profile_id": "baseline", "contract_id": "eval-v1",
        "performance_kind": "classification",
        "window_start": "2026-12-11T00:00:00Z",
        "window_end": "2026-12-12T00:00:00Z",
        "labels_as_of": "2026-12-13T00:00:00Z",
    }
    healthy = client.post(
        "/api/v1/investigations/evaluate",
        json={
            **common, "investigation_id": "fully-measured",
            "current_features": baseline,
        },
        headers=analyst,
    )
    assert healthy.status_code == 201
    assert healthy.json()["status"] == "healthy"

    audit = client.get(
        "/api/v1/models/fraud/versions/1/audit", headers=owner,
    )
    evaluation = next(
        item for item in audit.json()["events"]
        if item["action"] == "investigation.evaluated"
        and item["entity_id"] == "fully-measured"
    )
    assert evaluation["actor"] == analyst_id

    # One feature is measured and stable; the other is under-sampled. This is
    # insufficient evidence, not a drift alert.
    mixed = {
        "country": baseline["country"],
        "segment": {
            "kind": "categorical", "categories": ["X", "Y"], "counts": [1, 0],
        },
    }
    insufficient = client.post(
        "/api/v1/investigations/evaluate",
        json={
            **common, "investigation_id": "mixed-sufficiency",
            "current_features": mixed,
        },
        headers=analyst,
    )
    assert insufficient.status_code == 201
    assert insufficient.json()["evidence"]["drift"]["status"] == "mixed_evidence"
    assert insufficient.json()["evidence"]["signals"]["drift"] == "insufficient_evidence"
    assert insufficient.json()["status"] == "insufficient_evidence"

    alerts = client.get(
        "/api/v1/models/fraud/versions/1/alerts", headers=owner,
    )
    assert alerts.status_code == 200
    assert alerts.json()["alerts"] == []

    shifted_but_under_sampled = {
        "country": {
            "kind": "categorical", "categories": ["A", "B"], "counts": [100, 0],
        },
        "segment": mixed["segment"],
    }
    actual_shift = client.post(
        "/api/v1/investigations/evaluate",
        json={
            **common, "investigation_id": "measured-shift-with-insufficient-feature",
            "current_features": shifted_but_under_sampled,
        },
        headers=analyst,
    )
    assert actual_shift.status_code == 201
    assert actual_shift.json()["evidence"]["drift"]["status"] == "drift_detected"
    assert actual_shift.json()["evidence"]["drift"]["features"]["country"]["status"] == "high_shift"
    assert actual_shift.json()["evidence"]["drift"]["features"]["segment"]["status"] == "insufficient_evidence"
    assert actual_shift.json()["evidence"]["signals"]["drift"] == "drift_detected"
    assert actual_shift.json()["status"] == "warning"

    alerts = client.get(
        "/api/v1/models/fraud/versions/1/alerts", headers=owner,
    )
    assert alerts.status_code == 200
    assert [item["investigation_id"] for item in alerts.json()["alerts"]] == [
        "measured-shift-with-insufficient-feature",
    ]


def test_monitoring_drift_rejects_malformed_aggregate_counts_as_client_error(tmp_path):
    client = _test_client(tmp_path / "malformed-drift.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    profile = {
        "country": {
            "kind": "categorical", "categories": ["A", "B"], "counts": [50, 50],
        },
    }
    stored = client.post(
        "/api/v1/models/fraud/versions/1/reference-profiles",
        json={"profile_id": "baseline", "features": profile},
        headers=headers,
    )
    assert stored.status_code == 201

    response = client.post(
        "/api/v1/models/fraud/versions/1/monitoring/drift",
        json={
            "profile_id": "baseline",
            "current_features": {
                "country": {
                    "kind": "categorical", "categories": ["A", "B"], "counts": None,
                },
            },
            "min_samples": 1,
        },
        headers=headers,
    )
    assert response.status_code == 422
    assert "invalid aggregate drift evidence" in response.json()["detail"]


def _register_comparison_contract(client, headers, *, kind="classification"):
    contract = {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification" if kind == "classification" else "regression",
            "metric": "accuracy" if kind == "classification" else "mae",
            "label_definition": "label observed within 30 days",
            "positive_label": "1" if kind == "classification" else None,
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
    response = client.post(
        "/api/v1/models/fraud/evaluation-contracts",
        json={"contract_id": "eval-v1", "contract": contract},
        headers=headers,
    )
    assert response.status_code == 201


def _add_comparison_observations(client, headers, *, prefix, start_hour, count, correct, kind):
    for index in range(count):
        minute = index // 60
        second = index % 60
        occurred_at = f"2026-12-11T{start_hour:02d}:{minute:02d}:{second:02d}Z"
        if kind == "classification":
            label = 0
            prediction = 0 if index < correct else 1
        else:
            label = float(index % 3) / 10
            prediction = label + (0.1 if index < correct else 1.0)
        event = {
            "event_id": f"{prefix}-event-{index}",
            "model_id": "fraud",
            "model_version": "1",
            "prediction_id": f"{prefix}-prediction-{index}",
            "occurred_at": occurred_at,
            "prediction": prediction,
            "evaluation_contract_id": "eval-v1",
        }
        assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
        observed = {
            "model_id": "fraud",
            "prediction_id": event["prediction_id"],
            "label": label,
            "observed_at": "2026-12-12T10:00:00Z",
        }
        assert client.post("/api/v1/labels", json=observed, headers=headers).status_code == 200


def test_historical_comparison_api_reports_accuracy_regression_without_claiming_population_comparability(tmp_path):
    # This integration test deliberately ingests 400+ events through the REST API.
    # Raise only this test app's authenticated quota; production defaults stay intact.
    client = _test_client(tmp_path / "comparison.db", rate_limit_requests=1000)
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    _register_comparison_contract(client, headers)
    _add_comparison_observations(
        client, headers, prefix="baseline", start_hour=0,
        count=100, correct=98, kind="classification",
    )
    _add_comparison_observations(
        client, headers, prefix="current", start_hour=2,
        count=100, correct=55, kind="classification",
    )

    response = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/compare",
        params={
            "baseline_start": "2026-12-11T00:00:00Z",
            "baseline_end": "2026-12-11T02:00:00Z",
            "current_start": "2026-12-11T02:00:00Z",
            "current_end": "2026-12-11T04:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "performance_kind": "classification",
            "min_samples": 30,
            "tolerance": 0.05,
        },
        headers=headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "measured"
    assert body["degradation_supported"] is None
    assert body["population_comparability"] == "declared_contract_match_execution_unverified"
    assert body["interpretation"] == (
        "descriptive_metric_difference_only_execution_provenance_unverified"
    )
    assert body["comparison"]["metric"] == "accuracy"
    assert body["comparison"]["difference_current_minus_baseline"] == pytest.approx(-0.43)
    assert body["windows"]["baseline"]["labeled_count"] == 100
    assert body["windows"]["current"]["labeled_count"] == 100


def test_historical_comparison_api_supports_regression_mae(tmp_path):
    client = _test_client(tmp_path / "comparison-regression.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    _register_comparison_contract(client, headers, kind="regression")
    _add_comparison_observations(
        client, headers, prefix="baseline", start_hour=0,
        count=20, correct=20, kind="regression",
    )
    _add_comparison_observations(
        client, headers, prefix="current", start_hour=2,
        count=20, correct=0, kind="regression",
    )
    response = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/compare",
        params={
            "baseline_start": "2026-12-11T00:00:00Z",
            "baseline_end": "2026-12-11T02:00:00Z",
            "current_start": "2026-12-11T02:00:00Z",
            "current_end": "2026-12-11T04:00:00Z",
            "labels_as_of": "2026-12-13T00:00:00Z",
            "performance_kind": "regression",
            "min_samples": 10,
            "tolerance": 0.1,
            "resamples": 500,
        },
        headers=headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "measured"
    assert body["degradation_supported"] is None
    assert body["population_comparability"] == "declared_contract_match_execution_unverified"
    assert body["comparison"]["metric"] == "mae"
    assert body["comparison"]["current_value"] > body["comparison"]["baseline_value"]


def test_historical_comparison_api_fails_closed_for_insufficient_or_overlapping_windows(tmp_path):
    client = _test_client(tmp_path / "comparison-insufficient.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    params = {
        "baseline_start": "2026-12-11T00:00:00Z",
        "baseline_end": "2026-12-11T02:00:00Z",
        "current_start": "2026-12-11T02:00:00Z",
        "current_end": "2026-12-11T04:00:00Z",
        "labels_as_of": "2026-12-13T00:00:00Z",
        "min_samples": 2,
    }
    response = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/compare",
        params=params, headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["status"] == "insufficient_evidence"
    assert response.json()["degradation_supported"] is None
    assert response.json()["reason"] == (
        "one_or_both_windows_have_no_predictions"
    )

    overlap = client.get(
        "/api/v1/models/fraud/versions/1/monitoring/compare",
        params={**params, "current_start": "2026-12-11T01:30:00Z"},
        headers=headers,
    )
    assert overlap.status_code == 422


def test_label_idempotency_key_deduplicates_late_replay_and_conflicts(tmp_path):
    client = _test_client(tmp_path / "labels.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    prediction = {
        "event_id": "evt-label-idempotency", "model_id": "fraud",
        "model_version": "1", "prediction_id": "pred-label-idempotency",
        "occurred_at": "2026-12-11T10:00:00Z", "prediction": 1,
    }
    assert client.post("/api/v1/predictions", json=prediction, headers=headers).status_code == 200

    first = {
        "model_id": "fraud", "prediction_id": "pred-label-idempotency",
        "label": 0, "observed_at": "2026-12-12T10:00:00Z",
        "source": "ground-truth", "idempotency_key": "label-delivery-1",
    }
    correction = {
        **first, "label": 1, "observed_at": "2026-12-13T10:00:00Z",
        "source": "corrected-ground-truth", "idempotency_key": "label-delivery-2",
    }
    assert client.post("/api/v1/labels", json=first, headers=headers).json()["inserted"] is True
    assert client.post("/api/v1/labels", json=correction, headers=headers).json()["inserted"] is True
    replay = client.post("/api/v1/labels", json=first, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["inserted"] is False
    conflict = client.post("/api/v1/labels", json={**first, "label": 1}, headers=headers)
    assert conflict.status_code == 409, conflict.text
    latest = client.get(
        "/api/v1/models/fraud/predictions/pred-label-idempotency/label",
        headers=headers,
    )
    assert latest.status_code == 200
    assert latest.json()["label"] == 1
    assert latest.json()["revision"] == 2


def test_versioned_feature_schema_validates_prediction_features(tmp_path):
    client = _test_client(tmp_path / "schema.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    schema = {
        "type": "object",
        "required": ["amount", "merchant_category"],
        "additionalProperties": False,
        "properties": {
            "amount": {"type": "number", "minimum": 0},
            "merchant_category": {"type": "string", "maxLength": 40},
        },
    }
    registered = client.post(
        "/api/v1/models/fraud/versions/1/feature-schemas",
        json={"schema_version": "3", "schema": schema}, headers=headers,
    )
    assert registered.status_code == 201
    event = {
        "event_id": "schema-event", "model_id": "fraud", "model_version": "1",
        "prediction_id": "schema-pred", "occurred_at": "2026-12-15T10:00:00Z",
        "prediction": 1, "features": {"amount": 20.5, "merchant_category": "retail"},
        "schema_version": "3",
    }
    assert client.post("/api/v1/predictions", json=event, headers=headers).status_code == 200
    invalid = {**event, "event_id": "schema-event-2", "prediction_id": "schema-pred-2",
               "features": {"amount": -1, "merchant_category": "retail"}}
    assert client.post("/api/v1/predictions", json=invalid, headers=headers).status_code == 422
    missing = {**event, "event_id": "schema-event-3", "prediction_id": "schema-pred-3",
               "features": {"amount": 2}}
    assert client.post("/api/v1/predictions", json=missing, headers=headers).status_code == 422


def test_feature_schema_is_immutable_and_model_version_scoped(tmp_path):
    client = _test_client(tmp_path / "schema.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    path = "/api/v1/models/fraud/versions/1/feature-schemas"
    body = {"schema_version": "1", "schema": {
        "type": "object", "properties": {"x": {"type": "integer"}},
    }}
    assert client.post(path, json=body, headers=headers).status_code == 201
    assert client.post(path, json=body, headers=headers).json()["inserted"] is False
    changed = {**body, "schema": {"type": "object", "properties": {"x": {"type": "string"}}}}
    assert client.post(path, json=changed, headers=headers).status_code == 409


def test_feature_schema_get_and_features_schema_pair_are_enforced(tmp_path):
    client = _test_client(tmp_path / "schema-read.db")
    headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    _register_model(client, headers)
    schema = {
        "type": "object",
        "required": ["amount"],
        "additionalProperties": False,
        "properties": {"amount": {"type": "number", "minimum": 0}},
    }
    path = "/api/v1/models/fraud/versions/1/feature-schemas"
    created = client.post(
        path, json={"schema_version": "v2", "schema": schema}, headers=headers,
    )
    assert created.status_code == 201, created.text
    fetched = client.get(path + "/v2", headers=headers)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["schema"] == schema
    assert len(fetched.json()["schema_hash"]) == 64

    event = {
        "event_id": "schema-pair-event", "model_id": "fraud", "model_version": "1",
        "prediction_id": "schema-pair-pred", "occurred_at": "2026-12-26T10:00:00Z",
        "prediction": 1, "features": {"amount": 10},
    }
    missing_version = client.post("/api/v1/predictions", json=event, headers=headers)
    assert missing_version.status_code == 422
    missing_features = client.post(
        "/api/v1/predictions",
        json={**event, "event_id": "schema-pair-event-2",
              "prediction_id": "schema-pair-pred-2", "features": None, "schema_version": "v2"},
        headers=headers,
    )
    assert missing_features.status_code == 422
