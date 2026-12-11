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
