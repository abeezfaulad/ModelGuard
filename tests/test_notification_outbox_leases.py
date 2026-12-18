import base64
import os
import socket

import pytest


def _service(tmp_path):
    pytest.importorskip("cryptography")
    from modelguard.notifications import NotificationService

    key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    return NotificationService(
        str(tmp_path / "outbox.db"),
        encryption_key=key,
        allowed_hosts="hooks.example.test",
    )


def test_stale_worker_cannot_finish_delivery_after_lease_reclaimed(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        ],
    )
    try:
        service.create_destination(
            "workspace", "ops", "Operations",
            "https://hooks.example.test/webhook",
            "signing-secret-long-enough-for-test",
            actor="admin",
        )
        assert service.enqueue_alert(
            "workspace", {"alert_id": "alert-1", "severity": "warning"}
        ) == 1
        row = service.db.execute(
            "SELECT * FROM notification_outbox"
        ).fetchone()

        with service.db:
            service.db.execute(
                """UPDATE notification_outbox
                   SET status='sending', lease_until=?, lease_token=?
                   WHERE delivery_id=?""",
                (9999999999, "new-worker-token", row["delivery_id"]),
            )

        # A worker holding the expired/replaced token must not overwrite the
        # result or clear the active worker's lease.
        assert not service._finish(
            row, True, 204, "receipt-old", None, "stale-worker-token"
        )
        current = service.db.execute(
            "SELECT status, attempt_count, lease_token, receipt_id "
            "FROM notification_outbox WHERE delivery_id=?",
            (row["delivery_id"],),
        ).fetchone()
        assert current["status"] == "sending"
        assert current["attempt_count"] == 0
        assert current["lease_token"] == "new-worker-token"
        assert current["receipt_id"] is None

        assert service._finish(
            row, True, 204, "receipt-new", None, "new-worker-token"
        )
        completed = service.db.execute(
            "SELECT status, attempt_count, lease_token, receipt_id "
            "FROM notification_outbox WHERE delivery_id=?",
            (row["delivery_id"],),
        ).fetchone()
        assert completed["status"] == "delivered"
        assert completed["attempt_count"] == 1
        assert completed["lease_token"] is None
        assert completed["receipt_id"] == "receipt-new"
    finally:
        service.close()


def test_notification_outbox_schema_has_lease_token(tmp_path):
    service = _service(tmp_path)
    try:
        columns = {
            row["name"]
            for row in service.db.execute("PRAGMA table_info(notification_outbox)")
        }
        assert "lease_token" in columns
    finally:
        service.close()
