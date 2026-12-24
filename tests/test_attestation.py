import base64
import json

import pytest

from modelguard.attestation import (
    canonical_attestation_message,
    sign_evaluation_attestation,
    verify_evaluation_attestation,
)


def test_trusted_ed25519_attestation_sign_and_verify(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    monkeypatch.setenv("MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON", json.dumps({
        "workspace-a": {"evaluator-a": base64.b64encode(public_key).decode("ascii")}
    }))
    fields = {
        "schema_version": 1, "workspace_id": "workspace-a",
        "model_id": "fraud", "model_version": "v2",
        "run_id": "run-001", "contract_fingerprint": "sha256:" + "a" * 64,
        "snapshot_fingerprint": "sha256:" + "b" * 64,
    }
    signature = sign_evaluation_attestation(
        key_id="evaluator-a", private_key_pem=private_pem, fields=fields,
    )
    digest = verify_evaluation_attestation(
        workspace_id="workspace-a", key_id=signature["key_id"],
        signature=signature["signature"], fields=fields,
    )
    assert digest.startswith("sha256:")
    with pytest.raises(ValueError, match="not trusted"):
        verify_evaluation_attestation(
            workspace_id="workspace-b", key_id=signature["key_id"],
            signature=signature["signature"], fields=fields,
        )
    altered = {**fields, "model_version": "v3"}
    with pytest.raises(ValueError, match="signature is invalid"):
        verify_evaluation_attestation(
            workspace_id="workspace-a", key_id=signature["key_id"],
            signature=signature["signature"], fields=altered,
        )


def test_attestation_canonical_json_is_order_independent():
    assert canonical_attestation_message({"b": 2, "a": 1}) == canonical_attestation_message(
        {"a": 1, "b": 2}
    )

def test_canary_telemetry_attestation_is_workspace_scoped_and_tamper_evident(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from modelguard.attestation import verify_canary_attestation

    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw,
    )
    monkeypatch.setenv("MODELGUARD_CANARY_TRUSTED_KEYS_JSON", json.dumps({
        "workspace-a": {"canary-a": base64.b64encode(public_key).decode("ascii")}
    }))
    fields = {
        "schema_version": 1, "workspace_id": "workspace-a",
        "deployment_id": "deploy-1", "model_id": "fraud", "model_version": "v2",
        "window_start": "2026-12-11T00:00:00Z",
        "window_end": "2026-12-11T01:00:00Z",
        "requests": 100, "errors": 0, "p95_latency_ms": 25.0,
        "regression": 0.01, "artifact_sha256": "a" * 64,
    }
    signature = base64.b64encode(
        private_key.sign(canonical_attestation_message(fields))
    ).decode("ascii")
    fingerprint = verify_canary_attestation(
        workspace_id="workspace-a", key_id="canary-a",
        signature=signature, fields=fields,
    )
    assert fingerprint.startswith("sha256:")
    with pytest.raises(ValueError, match="not trusted"):
        verify_canary_attestation(
            workspace_id="workspace-b", key_id="canary-a",
            signature=signature, fields=fields,
        )
    tampered = {**fields, "errors": 1}
    with pytest.raises(ValueError, match="signature is invalid"):
        verify_canary_attestation(
            workspace_id="workspace-a", key_id="canary-a",
            signature=signature, fields=tampered,
        )
