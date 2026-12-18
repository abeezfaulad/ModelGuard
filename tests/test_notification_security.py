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



def _dns_answer(address, family=None):
    import ipaddress

    parsed = ipaddress.ip_address(address)
    family = family or (socket.AF_INET if parsed.version == 4 else socket.AF_INET6)
    sockaddr = (address, 443) if family == socket.AF_INET else (address, 443, 0, 0)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


def test_dns_rebinding_private_second_lookup_is_rejected_before_socket(tmp_path, monkeypatch):
    service = _service(tmp_path)
    answers = iter([[_dns_answer("8.8.8.8")], [_dns_answer("127.0.0.1")]])
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: next(answers))
    try:
        service.create_destination(
            "workspace", "ops", "Operations", "https://hooks.example.test/webhook",
            "signing-secret-long-enough-for-test", True, "warning", 1, 1, "admin",
        )
        def forbidden_socket(*args, **kwargs):
            raise AssertionError("socket must not be created for a non-global DNS answer")
        monkeypatch.setattr(socket, "socket", forbidden_socket)
        from modelguard.notifications import NotificationConfigurationError

        with pytest.raises(NotificationConfigurationError, match="public IP"):
            service._send(
                "https://hooks.example.test/webhook",
                "signing-secret-long-enough-for-test", "{}", "delivery-1",
            )
    finally:
        service.close()


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.1", "169.254.1.1", "0.0.0.0",
    "224.0.0.1", "192.0.2.1", "100.64.0.1", "::1", "fe80::1",
    "fc00::1", "ff02::1", "::ffff:8.8.8.8",
])
def test_dns_rejects_non_global_and_special_use_addresses(tmp_path, monkeypatch, address):
    service = _service(tmp_path)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [_dns_answer(address)])
    try:
        from modelguard.notifications import NotificationConfigurationError

        with pytest.raises(NotificationConfigurationError):
            service.validate_url("https://hooks.example.test/webhook")
    finally:
        service.close()


def test_dns_rejects_mixed_public_and_private_answer_set(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *args, **kwargs: [_dns_answer("8.8.8.8"), _dns_answer("10.0.0.8")],
    )
    try:
        from modelguard.notifications import NotificationConfigurationError

        with pytest.raises(NotificationConfigurationError, match="public IP"):
            service.validate_url("https://hooks.example.test/webhook")
    finally:
        service.close()


def test_pinned_https_connection_uses_ip_but_keeps_hostname_for_tls_and_host(monkeypatch):
    from modelguard.notifications import _PinnedHTTPSConnection

    observed = {}

    class FakeSocket:
        def settimeout(self, timeout):
            observed["timeout"] = timeout

        def connect(self, address):
            observed["connected_to"] = address

        def close(self):
            observed["closed"] = True

    class FakeTLSContext:
        check_hostname = True

        def wrap_socket(self, sock, server_hostname):
            observed["sni"] = server_hostname
            return sock

    monkeypatch.setattr(socket, "socket", lambda *args: FakeSocket())
    connection = _PinnedHTTPSConnection(
        "hooks.example.test", pinned_family=socket.AF_INET,
        pinned_sockaddr=("8.8.8.8", 443), timeout=4, context=FakeTLSContext(),
    )
    connection.connect()
    connection.putrequest("POST", "/webhook")
    request_headers = b"\\r\\n".join(connection._buffer)
    assert observed["connected_to"] == ("8.8.8.8", 443)
    assert observed["sni"] == "hooks.example.test"
    assert b"Host: hooks.example.test" in request_headers
    connection.close()
