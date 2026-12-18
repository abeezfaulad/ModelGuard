import base64
import os
import socket

import pytest


def _service(tmp_path):
    pytest.importorskip("cryptography")
    from modelguard.notifications import NotificationService

    key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    return NotificationService(
        str(tmp_path / "notifications.db"),
        encryption_key=key,
        allowed_hosts="hooks.example.test",
    )


def test_destination_listing_redacts_path_credentials_and_transport_errors(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
    )
    path_secret = "path-token-do-not-disclose"
    query_secret = "query-token-do-not-disclose"
    try:
        service.create_destination(
            "workspace", "ops", "Operations",
            f"https://hooks.example.test/{path_secret}",
            "signing-secret-long-enough-for-test", True, "warning", 1, 1, "admin",
        )
        listed = service.list_destinations("workspace")
        assert len(listed) == 1
        serialized = repr(listed)
        assert path_secret not in serialized
        assert query_secret not in serialized
        assert listed[0]["endpoint_url"] == "https://hooks.example.test"

        service.enqueue_alert("workspace", {"alert_id": "alert-1", "severity": "warning"})
        monkeypatch.setattr(
            service, "_send",
            lambda *args: (_ for _ in ()).throw(
                RuntimeError(f"request failed for https://hooks.example.test/{path_secret}?token={query_secret}")
            ),
        )
        assert service.deliver_pending(1)["failed"] == 1
        delivery = service.list_deliveries("workspace")[0]
        assert delivery["last_error"] == "webhook transport failure"
        assert path_secret not in repr(delivery)
        assert query_secret not in repr(delivery)
    finally:
        service.close()


@pytest.mark.parametrize("suffix", ["?token=query-secret", "#fragment-secret"])
def test_destination_rejects_url_query_and_fragment(tmp_path, monkeypatch, suffix):
    service = _service(tmp_path)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
    )
    try:
        from modelguard.notifications import NotificationConfigurationError

        with pytest.raises(NotificationConfigurationError):
            service.create_destination(
                "workspace", "ops", "Operations",
                "https://hooks.example.test/webhook" + suffix,
                "signing-secret-long-enough-for-test", True, "warning", 1, 1, "admin",
            )
    finally:
        service.close()
