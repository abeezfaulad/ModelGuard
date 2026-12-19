import socket

import pytest

TEST_API_KEY = "test-key-for-modelguard-unit-tests-only-32-chars"


def _test_client(database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from modelguard.api import create_app

    return TestClient(create_app(str(database), api_key=TEST_API_KEY))


def _public_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        ],
    )


def _create_workspace(client, workspace_id):
    response = client.post(
        "/api/v1/workspaces",
        json={"workspace_id": workspace_id, "name": workspace_id.title()},
        headers={"Authorization": f"Bearer {TEST_API_KEY}"},
    )
    assert response.status_code == 201
    return {
        "Authorization": f"Bearer {response.json()['initial_admin_api_key']}",
        "X-ModelGuard-Workspace": workspace_id,
    }


def test_notification_destinations_are_isolated_between_workspaces(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    monkeypatch.setenv(
        "MODELGUARD_NOTIFICATION_ENCRYPTION_KEY",
        "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=",
    )
    monkeypatch.setenv("MODELGUARD_WEBHOOK_ALLOWED_HOSTS", "hooks.example.test")
    _public_dns(monkeypatch)
    client = _test_client(tmp_path / "events.db")

    workspace_a = _create_workspace(client, "workspace-a")
    workspace_b = _create_workspace(client, "workspace-b")

    created = client.post(
        "/api/v1/notifications/destinations",
        json={
            "destination_id": "ops",
            "name": "Operations",
            "endpoint_url": "https://hooks.example.test/webhook",
            "secret": "signing-secret-long-enough-for-test",
        },
        headers=workspace_a,
    )
    assert created.status_code == 201

    listed_a = client.get(
        "/api/v1/notifications/destinations", headers=workspace_a,
    )
    listed_b = client.get(
        "/api/v1/notifications/destinations", headers=workspace_b,
    )
    assert listed_a.status_code == 200
    assert [item["destination_id"] for item in listed_a.json()["destinations"]] == ["ops"]
    assert listed_b.status_code == 200
    assert listed_b.json()["destinations"] == []

    for method, path, payload in (
        ("patch", "/api/v1/notifications/destinations/ops", {
            "enabled": False, "minimum_severity": "warning",
            "max_attempts": 5, "backoff_seconds": 30,
        }),
        ("delete", "/api/v1/notifications/destinations/ops", None),
    ):
        response = getattr(client, method)(
            path, headers=workspace_b, **({"json": payload} if payload else {}),
        )
        assert response.status_code == 404

    still_present = client.get(
        "/api/v1/notifications/destinations", headers=workspace_a,
    )
    assert still_present.status_code == 200
    assert [item["destination_id"] for item in still_present.json()["destinations"]] == ["ops"]
