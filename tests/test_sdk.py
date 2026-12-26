import time
import urllib.error
from email.message import Message

import pytest

from modelguard.sdk import ModelGuardClient


def test_sdk_requires_http_url_and_model_identity():
    with pytest.raises(ValueError):
        ModelGuardClient("file:///tmp", "model", "1")
    with pytest.raises(ValueError):
        ModelGuardClient("http://localhost:8000", "", "1")


def test_sdk_prediction_id_is_returned_without_network():
    client = ModelGuardClient("http://localhost:8000", "fraud", "v1")
    assert client.model_name == "fraud"
    assert client.model_version == "v1"


def test_sdk_registration_uses_explicit_model_identity_and_version():
    client = ModelGuardClient("http://localhost:8000", "fraud", "v2")
    calls = []
    client._post = lambda path, payload: calls.append((path, payload)) or {"inserted": True}

    client.register_model(display_name="Fraud detector", metadata={"owner": "risk"})
    client.register_version(metadata={"runtime": "external"})

    assert calls[0][0] == "/api/v1/models"
    assert calls[0][1]["model_id"] == "fraud"
    assert calls[1][0] == "/api/v1/models/fraud/versions"
    assert calls[1][1]["version"] == "v2"


def test_sdk_encodes_model_identifier_in_version_route():
    client = ModelGuardClient("http://localhost:8000", "risk/model", "v1")
    calls = []
    client._post = lambda path, payload: calls.append(path) or {}
    client.register_version()
    assert calls == ["/api/v1/models/risk%2Fmodel/versions"]


def _http_error(code, headers=None):
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError("https://example.test", code, "error", message, None)


def test_sdk_retries_transient_http_failure_with_identical_payload(monkeypatch):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=1, retry_backoff=0, max_retry_backoff=0,
    )
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"ok": true}'

    def fake_open(request, timeout):
        calls.append(request.data)
        if len(calls) == 1:
            raise _http_error(503)
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    assert client._post("/events", {"event_id": "stable"}) == {"ok": True}
    assert len(calls) == 2
    assert calls[0] == calls[1]


def test_sdk_does_not_retry_permanent_client_errors(monkeypatch):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=3, retry_backoff=0,
    )
    calls = []

    def fake_open(request, timeout):
        calls.append(request)
        raise _http_error(400)

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        client._post("/events", {"event_id": "stable"})
    assert len(calls) == 1


def test_sdk_retries_rate_limit_and_honors_bounded_retry_after(monkeypatch):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=1, retry_backoff=0, max_retry_backoff=0.1,
    )
    delays = []
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{}'

    def fake_open(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _http_error(429, {"Retry-After": "10"})
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    monkeypatch.setattr("time.sleep", delays.append)
    client._post("/events", {"event_id": "stable"})
    assert len(calls) == 2
    assert delays == [0.1]


@pytest.mark.parametrize("kwargs", [
    {"retry_attempts": -1},
    {"retry_attempts": 6},
    {"retry_attempts": True},
    {"retry_backoff": -0.1},
    {"max_retry_backoff": -0.1},
])
def test_sdk_rejects_invalid_retry_configuration(kwargs):
    with pytest.raises(ValueError):
        ModelGuardClient("https://example.test", "fraud", "v1", **kwargs)



def test_sdk_accepts_workspace_and_sends_workspace_header(monkeypatch):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        api_key="token", workspace_id="risk-team",
    )
    captured = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"ok": true}'

    def fake_open(request, timeout):
        captured.append(request)
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    client._post("/events", {"event_id": "stable"})
    assert captured[0].get_header("X-modelguard-workspace") == "risk-team"
    assert captured[0].get_header("Authorization") == "Bearer token"


@pytest.mark.parametrize("url", [
    "https:///missing-host",
    "https://user:password@example.test",
    "https://example.test:99999",
    "https://example.test/path?token=secret",
    "https://example.test/path#fragment",
    "http://example.test",
])
def test_sdk_rejects_unsafe_or_malformed_urls(url):
    with pytest.raises(ValueError):
        ModelGuardClient(url, "fraud", "v1")


@pytest.mark.parametrize("url", [
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://[::1]:8000",
    "https://example.test",
])
def test_sdk_accepts_https_and_loopback_urls(url):
    assert ModelGuardClient(url, "fraud", "v1")


@pytest.mark.parametrize("kwargs", [
    {"timeout": float("nan")},
    {"timeout": float("inf")},
    {"timeout": float("-inf")},
    {"timeout": True},
    {"timeout": "3"},
    {"retry_backoff": float("nan")},
    {"retry_backoff": float("inf")},
    {"retry_backoff": float("-inf")},
    {"retry_backoff": True},
    {"retry_backoff": "0.1"},
    {"max_retry_backoff": float("nan")},
    {"max_retry_backoff": float("inf")},
    {"max_retry_backoff": float("-inf")},
])
def test_sdk_rejects_non_finite_or_non_numeric_timing_configuration(kwargs):
    with pytest.raises(ValueError):
        ModelGuardClient("https://example.test", "fraud", "v1", **kwargs)


def test_sdk_accepts_zero_backoff_and_maximum_retry_count():
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=5, retry_backoff=0, max_retry_backoff=0,
    )
    assert client.retry_attempts == 5
    assert client.retry_backoff == 0


def test_sdk_parses_http_date_retry_after_and_caps_delay(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=1, retry_backoff=0.1, max_retry_backoff=0.5,
    )
    retry_at = datetime.now(timezone.utc) + timedelta(seconds=30)
    delay_header = format_datetime(retry_at, usegmt=True)
    delays = []
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{}'

    def fake_open(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _http_error(429, {"Retry-After": delay_header})
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    monkeypatch.setattr("time.sleep", delays.append)
    client._post("/events", {"event_id": "stable"})
    assert len(calls) == 2
    assert delays == [0.5]


def test_sdk_treats_past_retry_after_date_as_zero(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=1, retry_backoff=0.25, max_retry_backoff=1,
    )
    past = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=60), usegmt=True)
    delays = []
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{}'

    def fake_open(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _http_error(429, {"Retry-After": past})
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    monkeypatch.setattr("time.sleep", delays.append)
    client._post("/events", {"event_id": "stable"})
    assert delays == [0.0]


def test_sdk_uses_fallback_for_malformed_retry_after(monkeypatch):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=1, retry_backoff=0.2, max_retry_backoff=1,
    )
    delays = []
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{}'

    def fake_open(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _http_error(429, {"Retry-After": "not-a-date"})
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    monkeypatch.setattr("time.sleep", delays.append)
    client._post("/events", {"event_id": "stable"})
    assert delays == [0.2]


@pytest.mark.parametrize("error", [
    urllib.error.URLError("temporary"),
    TimeoutError("temporary timeout"),
    ConnectionResetError("connection reset"),
])
def test_sdk_retries_transient_network_errors(monkeypatch, error):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=1, retry_backoff=0, max_retry_backoff=0,
    )
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"ok": true}'

    def fake_open(request, timeout):
        calls.append(request.data)
        if len(calls) == 1:
            raise error
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    assert client._post("/events", {"event_id": "stable"}) == {"ok": True}
    assert len(calls) == 2
    assert calls[0] == calls[1]


def test_sdk_sanitizes_http_error_body(monkeypatch):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=0,
    )
    sensitive = "internal-db-path=/var/lib/private; token=secret"
    error = urllib.error.HTTPError(
        "https://example.test", 400, "bad request", Message(), None,
    )
    error.fp = type("Body", (), {
        "read": lambda self, size=-1: sensitive.encode("utf-8"),
    })()
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(error),
    )
    with pytest.raises(RuntimeError) as raised:
        client._post("/events", {"event_id": "stable"})
    assert "HTTP 400" in str(raised.value)
    assert "private" not in str(raised.value)
    assert "secret" not in str(raised.value)


def test_sdk_prediction_id_replay_uses_stable_event_identity(monkeypatch):
    client = ModelGuardClient("https://example.test", "fraud", "v1")
    payloads = []
    client._post = lambda path, payload: payloads.append(payload) or {"inserted": False}
    client.log_prediction(1, prediction_id="pred-stable", occurred_at="2026-12-15T00:00:00Z")
    client.log_prediction(1, prediction_id="pred-stable", occurred_at="2026-12-15T00:00:00Z")
    assert payloads[0]["event_id"] == "pred-stable"
    assert payloads[0] == payloads[1]


def test_sdk_label_returns_and_reuses_idempotency_key(monkeypatch):
    client = ModelGuardClient("https://example.test", "fraud", "v1")
    payloads = []
    client._post = lambda path, payload: payloads.append(payload) or {"inserted": False}
    key = client.log_label(
        "pred-1", 0, observed_at="2026-12-15T00:00:00Z", idempotency_key="label-evt-1",
    )
    replay_key = client.log_label(
        "pred-1", 0, observed_at="2026-12-15T00:00:00Z", idempotency_key=key,
    )
    assert key == replay_key == "label-evt-1"
    assert payloads[0] == payloads[1]



@pytest.mark.parametrize("status", [429, 500, 502, 504])
def test_sdk_stops_after_bounded_retry_budget(monkeypatch, status):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=2, retry_backoff=0, max_retry_backoff=0,
    )
    calls = []

    def fake_open(request, timeout):
        calls.append(request)
        raise _http_error(status)

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        client._post("/events", {"event_id": "stable"})
    assert len(calls) == 3


def test_sdk_retries_connection_reset_while_reading_response(monkeypatch):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        retry_attempts=1, retry_backoff=0, max_retry_backoff=0,
    )
    attempts = []

    class Response:
        def __init__(self, fail):
            self.fail = fail

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            if self.fail:
                raise ConnectionResetError("read reset")
            return b'{"accepted": true}'

    def fake_open(request, timeout):
        attempts.append(request.data)
        return Response(fail=len(attempts) == 1)

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    assert client._post("/events", {"event_id": "stable"}) == {"accepted": True}
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]


@pytest.mark.parametrize("kwargs", [
    {"api_key": "contains whitespace"},
    {"api_key": "line\nbreak"},
    {"workspace_id": "bad workspace"},
    {"workspace_id": "bad\nvalue"},
    {"workspace_id": ""},
])
def test_sdk_rejects_invalid_header_configuration(kwargs):
    with pytest.raises(ValueError):
        ModelGuardClient("https://example.test", "fraud", "v1", **kwargs)


def test_sdk_does_not_replace_explicit_empty_idempotency_values(monkeypatch):
    client = ModelGuardClient("https://example.test", "fraud", "v1")
    client._post = lambda path, payload: {}
    with pytest.raises(ValueError, match="prediction_id"):
        client.log_prediction(1, prediction_id="")
    with pytest.raises(ValueError, match="event_id"):
        client.log_prediction(1, prediction_id="pred-1", event_id="")
    with pytest.raises(ValueError, match="idempotency_key"):
        client.log_label("pred-1", 0, idempotency_key="")




def test_buffered_sdk_queues_prediction_until_flush_and_marks_server_ack(monkeypatch, tmp_path):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "outbox.db",
    )
    sent = []
    client._post = lambda path, payload: sent.append((path, payload)) or {"accepted": True}
    prediction_id = client.log_prediction(
        1, prediction_id="pred-buffered", occurred_at="2026-12-15T10:00:00Z",
    )
    assert prediction_id == "pred-buffered"
    assert sent == []
    assert client.buffer_status()["pending"] == 1

    result = client.flush()
    assert result["sent"] == 1
    assert result["pending"] == 0
    assert result["delivered"] == 1
    assert sent[0][1]["event_id"] == "pred-buffered"
    client.close()


def test_buffered_sdk_retries_transient_http_failure_and_replays_same_payload(monkeypatch, tmp_path):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "outbox.db",
        retry_attempts=0, retry_backoff=0, max_retry_backoff=0,
    )
    calls = []

    def send(path, payload):
        calls.append((path, dict(payload)))
        if len(calls) == 1:
            from modelguard.sdk import ModelGuardAPIError
            raise ModelGuardAPIError(503, retryable=True)
        return {"accepted": True}

    client._post = send
    client.log_prediction(1, prediction_id="pred-buffered", occurred_at="2026-12-15T10:00:00Z")
    first = client.flush()
    second = client.flush()
    assert first["retried"] == 1
    assert first["pending"] == 1
    assert second["sent"] == 1
    assert calls[0] == calls[1]
    client.close()


def test_buffered_sdk_dead_letters_permanent_http_errors_and_allows_requeue(monkeypatch, tmp_path):
    from modelguard.sdk import ModelGuardAPIError

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "outbox.db",
    )
    calls = []
    client._post = lambda path, payload: (
        calls.append((path, payload)) or (_ for _ in ()).throw(
            ModelGuardAPIError(400, retryable=False)
        )
    )
    client.log_label(
        "pred-1", 0, observed_at="2026-12-15T10:00:00Z", idempotency_key="label-1",
    )
    result = client.flush()
    assert result["dead_lettered"] == 1
    item = client.dead_letters()[0]
    assert item["queue_id"].startswith("label:")
    assert len(item["queue_id"]) == len("label:") + 64
    client.requeue_dead_letter(item["queue_id"])
    assert client.buffer_status()["pending"] == 1
    client.close()


def test_buffered_sdk_requires_explicit_buffer_configuration(tmp_path):
    client = ModelGuardClient("https://example.test", "fraud", "v1")
    with pytest.raises(RuntimeError, match="buffer_path"):
        client.flush()



def test_buffered_sdk_honors_capped_retry_after_hint(monkeypatch, tmp_path):
    from modelguard.sdk import ModelGuardAPIError

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "outbox.db",
        retry_attempts=0, retry_backoff=0.1, max_retry_backoff=0.5,
    )
    monkeypatch.setattr("modelguard.buffer.time.time", lambda: 1000.0)
    client._post = lambda path, payload: (_ for _ in ()).throw(
        ModelGuardAPIError(429, retryable=True, retry_after_seconds=30.0)
    )
    client.log_prediction(
        1, prediction_id="pred-retry-after", occurred_at="2026-12-15T00:00:00Z",
    )
    result = client.flush()
    assert result["retried"] == 1
    row = client._buffer._connection.execute(
        "SELECT next_attempt_at FROM telemetry_outbox WHERE state='pending'",
    ).fetchone()
    assert row["next_attempt_at"] == 1000.5
    client.close()



def test_buffered_sdk_binds_database_to_endpoint_model_and_workspace(tmp_path):
    from modelguard.buffer import BufferScopeError

    path = tmp_path / "scoped-outbox.db"
    original = ModelGuardClient(
        "https://one.example", "fraud", "v1",
        api_key="first-token", workspace_id="risk-workspace", buffer_path=path,
    )
    original.close()
    with pytest.raises(BufferScopeError):
        ModelGuardClient(
            "https://two.example", "fraud", "v1",
            api_key="first-token", workspace_id="risk-workspace", buffer_path=path,
        )
    with pytest.raises(BufferScopeError):
        ModelGuardClient(
            "https://one.example", "fraud", "v1",
            api_key="first-token", workspace_id="other-workspace", buffer_path=path,
        )


def test_buffered_sdk_allows_token_rotation_with_same_workspace_binding(tmp_path):
    path = tmp_path / "oidc-outbox.db"
    first = ModelGuardClient(
        "https://modelguard.example", "fraud", "v1",
        api_key="oidc-token-one", workspace_id="risk-workspace", buffer_path=path,
    )
    first.close()
    second = ModelGuardClient(
        "https://modelguard.example", "fraud", "v1",
        api_key="oidc-token-two", workspace_id="risk-workspace", buffer_path=path,
    )
    assert second.buffer_status()["records"] == 0
    second.close()


def test_buffered_sdk_rejects_credential_scope_change_without_workspace_binding(tmp_path):
    from modelguard.buffer import BufferScopeError

    path = tmp_path / "credential-outbox.db"
    first = ModelGuardClient(
        "https://modelguard.example", "fraud", "v1",
        api_key="workspace-one-token", buffer_path=path,
    )
    first.close()
    with pytest.raises(BufferScopeError):
        ModelGuardClient(
            "https://modelguard.example", "fraud", "v1",
            api_key="workspace-two-token", buffer_path=path,
        )


def test_buffered_sdk_hashes_non_ascii_or_path_like_event_ids(tmp_path):
    client = ModelGuardClient(
        "https://modelguard.example", "fraud", "v1",
        buffer_path=tmp_path / "unicode-outbox.db",
    )
    assert client.log_prediction(
        1, prediction_id="预测/one", event_id="event/α",
        occurred_at="2026-12-15T00:00:00Z",
    ) == "预测/one"
    assert client.buffer_status()["pending"] == 1
    client.close()



def test_async_ingestion_requires_durable_buffer_and_validates_worker_settings(tmp_path):
    with pytest.raises(ValueError, match="requires buffer_path"):
        ModelGuardClient(
            "https://example.test", "fraud", "v1", async_ingestion=True,
        )
    with pytest.raises(ValueError, match="worker_batch_size"):
        ModelGuardClient(
            "https://example.test", "fraud", "v1",
            buffer_path=tmp_path / "invalid-batch.db",
            worker_batch_size=0,
        )
    with pytest.raises(ValueError, match="worker_poll_interval"):
        ModelGuardClient(
            "https://example.test", "fraud", "v1",
            buffer_path=tmp_path / "invalid-poll.db",
            worker_poll_interval=float("nan"),
        )


def test_async_worker_delivers_queued_event_without_inference_thread_network_call(tmp_path):
    from threading import Event

    called = Event()
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "async-outbox.db",
        async_ingestion=True,
        worker_poll_interval=0.01,
    )
    calls = []
    calling_threads = []

    def fake_post(path, payload):
        calls.append((path, dict(payload)))
        calling_threads.append(__import__("threading").current_thread().name)
        called.set()
        return {"accepted": True}

    client._post = fake_post
    client.log_prediction(
        1, prediction_id="async-pred-1",
        occurred_at="2026-12-15T10:00:00Z",
    )
    # The producer returns after local persistence; delivery happens on the worker.
    assert called.wait(2)
    result = client.flush(timeout=2)
    assert result["timed_out"] == 0
    assert client.buffer_status()["delivered"] == 1
    assert len(calls) == 1
    assert calling_threads == ["modelguard-telemetry-delivery"]
    status = client.close(timeout=2)
    assert status["delivered"] == 1
    assert client._worker is not None and not client._worker.is_alive()


def test_async_worker_close_preserves_unacknowledged_queued_events(tmp_path):
    from threading import Event

    attempted = Event()
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "async-recovery.db",
        async_ingestion=True,
        retry_backoff=30,
        max_retry_backoff=30,
        worker_poll_interval=0.01,
    )

    def fail_transiently(path, payload):
        attempted.set()
        from modelguard.sdk import ModelGuardAPIError
        raise ModelGuardAPIError(503, retryable=True)

    client._post = fail_transiently
    client.log_prediction(
        1, prediction_id="async-pending-1",
        occurred_at="2026-12-15T10:00:00Z",
    )
    assert attempted.wait(2)
    closed_status = client.close(timeout=2)
    assert closed_status["pending"] == 1
    assert closed_status["delivered"] == 0
    reopened = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "async-recovery.db",
    )
    assert reopened.buffer_status()["pending"] == 1
    reopened.close()


def test_async_worker_close_timeout_leaves_database_open_until_worker_stops(tmp_path):
    from threading import Event

    entered = Event()
    release = Event()
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "async-close-timeout.db",
        async_ingestion=True,
        worker_poll_interval=0.01,
    )

    def blocked_post(path, payload):
        entered.set()
        if not release.wait(2):
            raise TimeoutError("test worker release timed out")
        return {"accepted": True}

    client._post = blocked_post
    client.log_prediction(
        1, prediction_id="async-close-1",
        occurred_at="2026-12-15T10:00:00Z",
    )
    assert entered.wait(2)
    with pytest.raises(TimeoutError, match="worker did not stop"):
        client.close(timeout=0.01)
    assert client._buffer is not None
    release.set()
    assert client._worker is not None
    client._worker.join(2)
    assert not client._worker.is_alive()
    result = client.close(timeout=2)
    assert result["delivered"] == 1


def test_async_worker_reports_only_exception_type(tmp_path):
    from threading import Event

    failed = Event()
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "async-error.db",
        async_ingestion=True,
        worker_poll_interval=0.01,
    )

    def fail_with_sensitive_detail(path, payload):
        failed.set()
        raise RuntimeError("credential=do-not-expose")

    client._post = fail_with_sensitive_detail
    client.log_prediction(
        1, prediction_id="async-error-1",
        occurred_at="2026-12-15T10:00:00Z",
    )
    assert failed.wait(2)
    # The worker catches the exception after the fake sets the event.
    for _ in range(100):
        if client.worker_error is not None:
            break
        time.sleep(0.005)
    assert client.worker_error == "RuntimeError"
    assert "credential" not in client.worker_error
    client.close(timeout=2)


def test_flush_timeout_retries_due_event_in_a_new_pass(tmp_path):
    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "flush-retry.db",
        retry_backoff=0.01,
        max_retry_backoff=0.01,
        worker_poll_interval=0.01,
    )
    calls = []

    def send(path, payload):
        calls.append(dict(payload))
        if len(calls) == 1:
            from modelguard.sdk import ModelGuardAPIError
            raise ModelGuardAPIError(503, retryable=True)
        return {"accepted": True}

    client._post = send
    client.log_prediction(
        1, prediction_id="flush-retry-1",
        occurred_at="2026-12-15T10:00:00Z",
    )
    result = client.flush(timeout=1)
    assert result["sent"] == 1
    assert result["pending"] == 0
    assert result["timed_out"] == 0
    assert len(calls) == 2
    assert calls[0] == calls[1]
    client.close()



def test_backpressure_reject_policy_fails_immediately_without_dropping(tmp_path):
    from modelguard.buffer import BufferFullError

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "reject.db",
        max_buffer_events=1,
        backpressure_policy="reject",
    )
    client.log_prediction(1, prediction_id="reject-first", occurred_at="2026-12-15T00:00:00Z")
    with pytest.raises(BufferFullError, match="buffer is full"):
        client.log_prediction(2, prediction_id="reject-second", occurred_at="2026-12-15T00:00:01Z")
    assert client.buffer_status()["pending"] == 1
    client.close()


def test_backpressure_block_policy_waits_for_capacity_then_enqueues(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "block.db",
        max_buffer_events=1,
        backpressure_policy="block",
        enqueue_timeout=1.0,
        worker_poll_interval=0.01,
    )
    client._post = lambda path, payload: {"accepted": True}
    client.log_prediction(1, prediction_id="block-first", occurred_at="2026-12-15T00:00:00Z")
    started = Event()

    def enqueue_second():
        started.set()
        return client.log_prediction(
            2, prediction_id="block-second", occurred_at="2026-12-15T00:00:01Z",
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(enqueue_second)
        assert started.wait(1)
        time.sleep(0.03)
        assert not future.done()
        client.flush(limit=1)
        assert future.result(timeout=1) == "block-second"
    assert client.buffer_status()["pending"] == 1
    assert client.buffer_status()["delivered"] == 0
    client.flush()
    assert client.buffer_status()["delivered"] == 1
    client.close()


def test_backpressure_block_times_out_without_discarding_event(tmp_path):
    from modelguard.buffer import BufferFullError

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "block-timeout.db",
        max_buffer_events=1,
        backpressure_policy="block",
        enqueue_timeout=0.02,
        worker_poll_interval=0.005,
    )
    client.log_prediction(1, prediction_id="timeout-first", occurred_at="2026-12-15T00:00:00Z")
    with pytest.raises(BufferFullError, match="enqueue_timeout"):
        client.log_prediction(2, prediction_id="timeout-second", occurred_at="2026-12-15T00:00:01Z")
    assert client.buffer_status()["pending"] == 1
    client.close()


def test_backpressure_rejects_event_that_can_never_fit_even_in_block_mode(tmp_path):
    from modelguard.buffer import BufferFullError

    client = ModelGuardClient(
        "https://example.test", "fraud", "v1",
        buffer_path=tmp_path / "oversize.db",
        max_buffer_bytes=64,
        backpressure_policy="block",
        enqueue_timeout=1,
    )
    with pytest.raises(BufferFullError, match="exceeds"):
        client.log_prediction(
            "x" * 256, prediction_id="oversized",
            occurred_at="2026-12-15T00:00:00Z",
        )
    assert client.buffer_status()["records"] == 0
    client.close()


@pytest.mark.parametrize("policy", ["drop", "invalid", "", None, [], {}])
def test_backpressure_rejects_unsupported_overflow_policy(tmp_path, policy):
    with pytest.raises(ValueError, match="backpressure_policy"):
        ModelGuardClient(
            "https://example.test", "fraud", "v1",
            buffer_path=tmp_path / "invalid-policy.db",
            backpressure_policy=policy,
        )


def test_sdk_registers_feature_schema_and_preserves_lifecycle_prediction_bindings(monkeypatch):
    client = ModelGuardClient("https://modelguard.example", "risk", "v2")
    calls = []
    monkeypatch.setattr(client, "_post", lambda path, payload: calls.append((path, payload)) or {})
    schema = {
        "type": "object",
        "required": ["amount"],
        "properties": {"amount": {"type": "number", "minimum": 0}},
    }
    client.register_feature_schema(schema_version="features-v1", schema=schema)
    prediction_id = client.log_prediction(
        1,
        prediction_id="prediction-1",
        event_id="event-1",
        features={"amount": 12.5},
        schema_version="features-v1",
        evaluation_contract_id="contract-v1",
        cohort_member_fingerprint="sha256:" + "a" * 64,
    )
    assert prediction_id == "prediction-1"
    assert calls[0][0] == "/api/v1/models/risk/versions/v2/feature-schemas"
    assert calls[0][1] == {"schema_version": "features-v1", "schema": schema}
    assert calls[1][0] == "/api/v1/predictions"
    assert calls[1][1]["features"] == {"amount": 12.5}
    assert calls[1][1]["schema_version"] == "features-v1"
    assert calls[1][1]["evaluation_contract_id"] == "contract-v1"
    assert calls[1][1]["cohort_member_fingerprint"] == "sha256:" + "a" * 64
