import json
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
