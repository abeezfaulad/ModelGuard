import pytest

from modelguard.sdk import ModelGuardClient
from modelguard.buffer import BufferConflictError, BufferFullError, SQLiteTelemetryBuffer


def test_outbox_persists_pending_event_across_reopen(tmp_path):
    path = tmp_path / "outbox.db"
    first = SQLiteTelemetryBuffer(path)
    assert first.enqueue(
        queue_id="prediction:evt-1",
        endpoint="/api/v1/predictions",
        payload={"event_id": "evt-1", "prediction": 1},
    ) is True
    first.close()

    reopened = SQLiteTelemetryBuffer(path)
    assert reopened.status()["pending"] == 1
    claimed = reopened.claim_due(now=1000, lease_seconds=10)
    assert claimed["queue_id"] == "prediction:evt-1"
    assert claimed["payload"] == {"event_id": "evt-1", "prediction": 1}
    reopened.mark_delivered(claimed["queue_id"], now=1001)
    assert reopened.status()["delivered"] == 1
    reopened.close()


def test_outbox_exact_replay_is_idempotent_and_conflict_is_rejected(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db")
    event = {
        "queue_id": "prediction:evt-1",
        "endpoint": "/api/v1/predictions",
        "payload": {"event_id": "evt-1", "prediction": 1},
    }
    assert buffer.enqueue(**event) is True
    assert buffer.enqueue(**event) is False
    with pytest.raises(BufferConflictError):
        buffer.enqueue(
            queue_id="prediction:evt-1",
            endpoint="/api/v1/predictions",
            payload={"event_id": "evt-1", "prediction": 0},
        )
    buffer.close()


def test_outbox_enforces_event_and_payload_byte_bounds_without_dropping(tmp_path):
    buffer = SQLiteTelemetryBuffer(
        tmp_path / "outbox.db", max_events=1, max_bytes=1000,
    )
    buffer.enqueue(
        queue_id="prediction:one",
        endpoint="/api/v1/predictions",
        payload={"event_id": "one"},
    )
    with pytest.raises(BufferFullError):
        buffer.enqueue(
            queue_id="prediction:two",
            endpoint="/api/v1/predictions",
            payload={"event_id": "two"},
        )
    assert buffer.status()["pending"] == 1
    buffer.close()


def test_outbox_enforces_payload_byte_limit(tmp_path):
    buffer = SQLiteTelemetryBuffer(
        tmp_path / "outbox.db", max_events=5, max_bytes=20,
    )
    with pytest.raises(BufferFullError):
        buffer.enqueue(
            queue_id="prediction:large",
            endpoint="/api/v1/predictions",
            payload={"large": "x" * 100},
        )
    assert buffer.status()["records"] == 0
    buffer.close()


def test_outbox_recovers_expired_in_flight_lease(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db")
    buffer.enqueue(
        queue_id="prediction:lease",
        endpoint="/api/v1/predictions",
        payload={"event_id": "lease"},
    )
    first = buffer.claim_due(now=10, lease_seconds=5)
    assert first["attempts"] == 1
    assert buffer.claim_due(now=14, lease_seconds=5) is None
    recovered = buffer.claim_due(now=15, lease_seconds=5)
    assert recovered["queue_id"] == first["queue_id"]
    assert recovered["attempts"] == 2
    buffer.close()


def test_outbox_schedules_retry_until_due(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db")
    buffer.enqueue(
        queue_id="prediction:retry",
        endpoint="/api/v1/predictions",
        payload={"event_id": "retry"},
    )
    item = buffer.claim_due(now=100)
    buffer.schedule_retry(item["queue_id"], reason_code="network_error", delay_seconds=10, now=100)
    assert buffer.claim_due(now=109) is None
    assert buffer.claim_due(now=110)["attempts"] == 2
    buffer.close()


def test_outbox_dead_letter_is_persisted_and_can_be_requeued(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db")
    buffer.enqueue(
        queue_id="label:label-1",
        endpoint="/api/v1/labels",
        payload={"idempotency_key": "label-1"},
    )
    item = buffer.claim_due(now=100)
    buffer.mark_dead_letter(item["queue_id"], reason_code="http_400", now=101)
    assert buffer.status()["dead_letter"] == 1
    assert buffer.list_dead_letters()[0]["last_error"] == "http_400"
    buffer.requeue_dead_letter(item["queue_id"], now=102)
    assert buffer.status()["pending"] == 1
    buffer.close()


def test_outbox_prunes_only_confirmed_delivered_history_to_configured_tail(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db", max_events=3, history_limit=1)
    for index in range(3):
        queue_id = f"prediction:evt-{index}"
        buffer.enqueue(
            queue_id=queue_id,
            endpoint="/api/v1/predictions",
            payload={"event_id": f"evt-{index}"},
        )
        buffer.claim_due(now=100 + index)
        buffer.mark_delivered(queue_id, now=100 + index)
    # The next insert removes old delivered records only; no pending/dead-letter row is dropped.
    assert buffer.enqueue(
        queue_id="prediction:new",
        endpoint="/api/v1/predictions",
        payload={"event_id": "new"},
    ) is True
    assert buffer.status()["delivered"] == 1
    buffer.close()


def test_outbox_rejects_memory_database_and_untrusted_routes(tmp_path):
    with pytest.raises(ValueError):
        SQLiteTelemetryBuffer(":memory:")
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db")
    with pytest.raises(ValueError):
        buffer.enqueue(
            queue_id="arbitrary",
            endpoint="https://other.example/collect",
            payload={},
        )
    buffer.close()


def test_outbox_rejects_invalid_limits(tmp_path):
    with pytest.raises(ValueError):
        SQLiteTelemetryBuffer(tmp_path / "outbox.db", max_events=True)
    with pytest.raises(ValueError):
        SQLiteTelemetryBuffer(tmp_path / "outbox.db", max_bytes=0)



def test_outbox_can_discard_only_an_explicit_dead_letter(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db")
    buffer.enqueue(
        queue_id="label:discard",
        endpoint="/api/v1/labels",
        payload={"idempotency_key": "discard"},
    )
    item = buffer.claim_due(now=100)
    buffer.mark_dead_letter(item["queue_id"], reason_code="http_400", now=101)
    buffer.discard_dead_letter(item["queue_id"])
    assert buffer.status()["records"] == 0
    buffer.close()


def test_outbox_claim_is_atomic_across_independent_connections(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "shared-outbox.db"
    first = SQLiteTelemetryBuffer(path)
    second = SQLiteTelemetryBuffer(path)
    first.enqueue(
        queue_id="prediction:shared",
        endpoint="/api/v1/predictions",
        payload={"event_id": "shared"},
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda buffer: buffer.claim_due(now=100), (first, second)))
    assert sum(claim is not None for claim in claims) == 1
    first.close()
    second.close()



def test_buffered_sdk_can_discard_explicit_dead_letter(tmp_path):
    from modelguard.sdk import ModelGuardAPIError

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "outbox.db",
    )
    client._post = lambda path, payload: (_ for _ in ()).throw(
        ModelGuardAPIError(400, retryable=False)
    )
    client.log_prediction(1, prediction_id="pred-discard", occurred_at="2026-12-15T00:00:00Z")
    client.flush()
    queue_id = client.dead_letters()[0]["queue_id"]
    client.discard_dead_letter(queue_id)
    assert client.buffer_status()["records"] == 0
    client.close()



def test_outbox_attempts_item_only_once_per_flush_token(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "outbox.db")
    buffer.enqueue(
        queue_id="prediction:once",
        endpoint="/api/v1/predictions",
        payload={"event_id": "once"},
    )
    first = buffer.claim_due(now=10, flush_id="flush-one")
    assert first["attempts"] == 1
    buffer.schedule_retry(first["queue_id"], reason_code="network_error", delay_seconds=0, now=10)
    # Zero delay does not let the same flush reclaim the failed record.
    assert buffer.claim_due(now=10, flush_id="flush-one") is None
    # A subsequent flush is allowed to claim it.
    second = buffer.claim_due(now=10, flush_id="flush-two")
    assert second["attempts"] == 2
    buffer.close()



def test_outbox_status_exposes_capacity_and_oldest_unfinished_age(tmp_path):
    buffer = SQLiteTelemetryBuffer(
        tmp_path / "metrics.db", max_events=10, max_bytes=1000,
    )
    buffer.enqueue(
        queue_id="prediction:metrics",
        endpoint="/api/v1/predictions",
        payload={"event_id": "metrics"},
    )
    buffer._connection.execute(
        "UPDATE telemetry_outbox SET created_at=? WHERE queue_id=?",
        (100.0, "prediction:metrics"),
    )
    import time
    status = buffer.status()
    assert status["pending"] == 1
    assert status["queue_depth"] == 1
    assert status["max_events"] == 10
    assert status["max_bytes"] == 1000
    assert status["available_event_slots"] == 9
    assert status["available_payload_bytes"] < 1000
    assert status["oldest_unfinished_age_seconds"] >= int(time.time() - 100)
    assert 0 <= status["utilization_percent"] <= 100
    buffer.close()


def test_outbox_prunes_delivered_history_under_capacity_pressure(tmp_path):
    buffer = SQLiteTelemetryBuffer(
        tmp_path / "pressure.db", max_events=1, max_bytes=1000, history_limit=256,
    )
    buffer.enqueue(
        queue_id="prediction:first",
        endpoint="/api/v1/predictions",
        payload={"event_id": "first"},
    )
    item = buffer.claim_due()
    buffer.mark_delivered(item["queue_id"])
    # Capacity pressure removes old confirmed history to make room, not pending work.
    assert buffer.enqueue(
        queue_id="prediction:second",
        endpoint="/api/v1/predictions",
        payload={"event_id": "second"},
    ) is True
    assert buffer.status()["pending"] == 1
    assert buffer.status()["delivered"] == 0
    buffer.close()



def test_outbox_serialized_payload_size_matches_stored_byte_count(tmp_path):
    buffer = SQLiteTelemetryBuffer(tmp_path / "serialized-size.db")
    payload = {"name": "café", "prediction": 1}
    expected = len(
        __import__("json").dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    )
    assert buffer.serialized_payload_size(payload) == expected
    buffer.enqueue(
        queue_id="prediction:serialized",
        endpoint="/api/v1/predictions",
        payload=payload,
    )
    row = buffer._connection.execute(
        "SELECT payload_bytes FROM telemetry_outbox WHERE queue_id=?",
        ("prediction:serialized",),
    ).fetchone()
    assert row["payload_bytes"] == expected
    buffer.close()


def test_outbox_database_is_private_and_symlink_paths_are_rejected(tmp_path):
    import os
    import stat

    database = tmp_path / "private-outbox.sqlite3"
    database.write_bytes(b"")
    os.chmod(database, 0o644)
    buffer = SQLiteTelemetryBuffer(database)
    try:
        assert stat.S_IMODE(database.stat().st_mode) == 0o600
    finally:
        buffer.close()

    target = tmp_path / "target.sqlite3"
    target.write_bytes(b"")
    link = tmp_path / "linked-outbox.sqlite3"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        SQLiteTelemetryBuffer(link)


