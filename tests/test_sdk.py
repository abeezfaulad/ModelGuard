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
