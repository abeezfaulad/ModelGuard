import base64
import os
import socket
import threading
import time

import pytest


def _service(database, allowed_hosts="hooks.example.test"):
    pytest.importorskip("cryptography")
    from modelguard.notifications import NotificationService

    key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    return NotificationService(
        str(database),
        encryption_key=key,
        allowed_hosts=allowed_hosts,
    )


def _destination(service, workspace="workspace"):
    service.create_destination(
        workspace, "ops", "Operations",
        "https://hooks.example.test/webhook",
        "signing-secret-long-enough-for-test",
        actor="admin",
    )
    assert service.enqueue_alert(
        workspace, {"alert_id": "alert-1", "severity": "warning"}
    ) == 1
    return service.db.execute(
        "SELECT * FROM notification_outbox WHERE workspace_id=?",
        (workspace,),
    ).fetchone()


def _public_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        ],
    )


def test_expired_lease_is_reclaimed_and_new_worker_completes(tmp_path, monkeypatch):
    service = _service(tmp_path / "outbox.db")
    _public_dns(monkeypatch)
    try:
        row = _destination(service)
        with service.db:
            service.db.execute(
                """UPDATE notification_outbox
                   SET status='sending', lease_until=0, lease_token='expired-token'
                   WHERE delivery_id=?""",
                (row["delivery_id"],),
            )
        monkeypatch.setattr(service, "_send", lambda *args: (204, "receipt-reclaimed"))
        result = service.deliver_pending(1)
        current = service.db.execute(
            "SELECT status, attempt_count, lease_token, receipt_id "
            "FROM notification_outbox WHERE delivery_id=?",
            (row["delivery_id"],),
        ).fetchone()
        assert result == {"delivered": 1, "retried": 0, "failed": 0}
        assert current["status"] == "delivered"
        assert current["attempt_count"] == 1
        assert current["lease_token"] is None
        assert current["receipt_id"] == "receipt-reclaimed"
    finally:
        service.close()


def test_retry_uses_backoff_and_does_not_run_before_available_at(tmp_path, monkeypatch):
    service = _service(tmp_path / "outbox.db")
    _public_dns(monkeypatch)
    try:
        row = _destination(service)
        with service.db:
            service.db.execute(
                "UPDATE notification_outbox SET backoff_seconds=7 WHERE delivery_id=?",
                (row["delivery_id"],),
            )
        monkeypatch.setattr(service, "_send", lambda *args: (503, None))
        before = time.time()
        result = service.deliver_pending(1)
        pending = service.db.execute(
            "SELECT status, attempt_count, available_at, last_error "
            "FROM notification_outbox WHERE delivery_id=?",
            (row["delivery_id"],),
        ).fetchone()
        assert result == {"delivered": 0, "retried": 1, "failed": 0}
        assert pending["status"] == "pending"
        assert pending["attempt_count"] == 1
        assert before + 6 <= pending["available_at"] <= time.time() + 8
        assert pending["last_error"] == "webhook returned HTTP 503"
        assert service.deliver_pending(1) == {
            "delivered": 0, "retried": 0, "failed": 0,
        }
    finally:
        service.close()


def test_concurrent_workers_claim_one_delivery_only(tmp_path, monkeypatch):
    database = tmp_path / "shared.db"
    first = _service(database)
    second = _service(database)
    _public_dns(monkeypatch)
    entered_send = threading.Event()
    release_send = threading.Event()
    sends = []
    errors = []

    _destination(first)

    def blocked_send(*args):
        sends.append(args[-1])
        entered_send.set()
        assert release_send.wait(timeout=5)
        return 204, "single-receipt"

    monkeypatch.setattr(first, "_send", blocked_send)
    monkeypatch.setattr(second, "_send", blocked_send)

    def run(service):
        try:
            service.deliver_pending(1)
        except Exception as exc:  # surfaced in the test thread
            errors.append(exc)

    worker_one = threading.Thread(target=run, args=(first,))
    worker_one.start()
    try:
        assert entered_send.wait(timeout=5)
        worker_two = threading.Thread(target=run, args=(second,))
        worker_two.start()
        worker_two.join(timeout=5)
        assert not worker_two.is_alive()
        assert len(sends) == 1
    finally:
        release_send.set()
        worker_one.join(timeout=5)
        first.close()
        second.close()

    assert not worker_one.is_alive()
    assert errors == []
    assert len(sends) == 1


def test_worker_shutdown_closes_service_after_interrupt(monkeypatch):
    import modelguard.notifications as notifications

    closed = []
    class FakeService:
        def __init__(self, database):
            pass

        def deliver_pending(self, limit):
            raise KeyboardInterrupt

        def close(self):
            closed.append(True)

    monkeypatch.setattr(notifications, "NotificationService", FakeService)
    monkeypatch.setenv("MODELGUARD_DATABASE", ":memory:")
    with pytest.raises(KeyboardInterrupt):
        notifications.worker_main()
    assert closed == [True]


def test_worker_shutdown_on_sigterm_finishes_current_poll_and_closes(monkeypatch):
    import signal
    import modelguard.notifications as notifications

    handlers = {}
    restored = []
    closed = []

    def fake_signal(signum, handler):
        if handler is notifications.signal.getsignal(signum):
            restored.append(signum)
        else:
            handlers[signum] = handler
        return signal.SIG_DFL

    class FakeService:
        def __init__(self, database):
            pass

        def deliver_pending(self, limit):
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(notifications, "NotificationService", FakeService)
    monkeypatch.setattr(notifications.signal, "signal", fake_signal)
    monkeypatch.setenv("MODELGUARD_DATABASE", ":memory:")
    monkeypatch.setenv("MODELGUARD_NOTIFICATION_POLL_SECONDS", "1")

    notifications.worker_main()

    assert signal.SIGTERM in handlers
    assert closed == [True]
    assert set(restored) == {signal.SIGINT, signal.SIGTERM}
