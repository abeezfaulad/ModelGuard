import base64
import os
import socket
import ssl
import urllib.error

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



def test_transport_error_classification_is_bounded_and_never_contains_exception_text():
    from modelguard.notifications import (
        WebhookResponseTooLargeError,
        safe_transport_error_category,
    )

    cases = [
        (urllib.error.URLError(socket.gaierror("dns-secret.example")), "dns_resolution_failed"),
        (ssl.SSLCertVerificationError("certificate-secret"), "tls_verification_failed"),
        (ssl.SSLError("tls-secret"), "tls_handshake_failed"),
        (ConnectionRefusedError("endpoint-secret"), "connection_refused"),
        (TimeoutError("url-secret"), "connection_timeout"),
        (WebhookResponseTooLargeError("payload-secret"), "response_size_exceeded"),
        (ConnectionResetError("request-secret"), "connection_failed"),
        (RuntimeError("https://hooks.example.test/private?token=sentinel"), "internal_delivery_error"),
    ]

    for error, expected in cases:
        category = safe_transport_error_category(error)
        assert category == expected
        assert "secret" not in category
        assert "sentinel" not in category


def test_delivery_persists_classified_transport_error_without_exception_details(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
    )
    sentinel = "private-path-token-do-not-persist"
    try:
        service.create_destination(
            "workspace", "ops", "Operations",
            "https://hooks.example.test/webhook",
            "signing-secret-long-enough-for-test", True, "warning", 1, 1, "admin",
        )
        service.enqueue_alert("workspace", {"alert_id": "alert-classification", "severity": "warning"})
        monkeypatch.setattr(
            service, "_send",
            lambda *args: (_ for _ in ()).throw(
                urllib.error.URLError(socket.gaierror(f"lookup failed for {sentinel}"))
            ),
        )
        assert service.deliver_pending(1)["failed"] == 1
        delivery = service.list_deliveries("workspace")[0]
        assert delivery["last_error"] == "dns_resolution_failed"
        assert sentinel not in repr(delivery)
    finally:
        service.close()
