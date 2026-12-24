"""Verification for trusted evaluator execution attestations.

Trusted keys are provisioned out of band by the deployment operator. A
caller-provided public key is never accepted as a trust root.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from typing import Any, Mapping


def canonical_attestation_message(fields: Mapping[str, Any]) -> bytes:
    """Return the exact deterministic message that trusted evaluators sign."""
    if not isinstance(fields, Mapping):
        raise ValueError("attestation fields must be an object")
    try:
        return json.dumps(
            dict(fields), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("attestation fields are not canonical JSON values") from exc


def verify_evaluation_attestation(
    *, workspace_id: str, key_id: str, signature: str,
    fields: Mapping[str, Any],
) -> str:
    """Verify an Ed25519 signature against an operator-provisioned workspace key.

    MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON must contain
    {workspace_id: {key_id: base64_raw_ed25519_public_key}}.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", key_id):
        raise ValueError("invalid evaluator key_id")
    try:
        trusted = json.loads(os.environ.get("MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON", "{}"))
        encoded_key = trusted[workspace_id][key_id]
        public_key_bytes = base64.b64decode(encoded_key, validate=True)
        signature_bytes = base64.b64decode(signature, validate=True)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("evaluator key is not trusted for this workspace") from exc
    if len(public_key_bytes) != 32 or len(signature_bytes) != 64:
        raise ValueError("invalid Ed25519 evaluator key or signature length")
    message = canonical_attestation_message(fields)
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(public_key_bytes).verify(signature_bytes, message)
    except ImportError as exc:  # pragma: no cover - API extra includes cryptography
        raise RuntimeError("install ModelGuard API dependencies to verify evaluator attestations") from exc
    except Exception as exc:
        raise ValueError("evaluation execution attestation signature is invalid") from exc
    return "sha256:" + hashlib.sha256(message).hexdigest()

def sign_evaluation_attestation(
    *, key_id: str, private_key_pem: bytes, fields: Mapping[str, Any],
) -> dict[str, str]:
    """Sign canonical evidence fields with an Ed25519 evaluator private key.

    This helper belongs in the trusted evaluator process. Keep the PEM in that
    process's secret manager; never send it to the ModelGuard API.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", key_id):
        raise ValueError("invalid evaluator key_id")
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        private_key = serialization.load_pem_private_key(private_key_pem, password=None)
    except (ImportError, ValueError, TypeError) as exc:
        raise ValueError("invalid Ed25519 evaluator private key PEM") from exc
    if not isinstance(private_key, Ed25519PrivateKey):
        raise ValueError("evaluator private key must use Ed25519")
    signature = private_key.sign(canonical_attestation_message(fields))
    return {
        "key_id": key_id,
        "signature": base64.b64encode(signature).decode("ascii"),
    }

def verify_canary_attestation(
    *, workspace_id: str, key_id: str, signature: str,
    fields: Mapping[str, Any],
) -> str:
    """Verify signed serving telemetry against an operator-provisioned workspace key.

    MODELGUARD_CANARY_TRUSTED_KEYS_JSON uses the same workspace/key mapping as
    evaluation attestations, but has an independent trust root.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", key_id):
        raise ValueError("invalid telemetry key_id")
    try:
        trusted = json.loads(os.environ.get("MODELGUARD_CANARY_TRUSTED_KEYS_JSON", "{}"))
        encoded_key = trusted[workspace_id][key_id]
        public_key_bytes = base64.b64decode(encoded_key, validate=True)
        signature_bytes = base64.b64decode(signature, validate=True)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("telemetry key is not trusted for this workspace") from exc
    if len(public_key_bytes) != 32 or len(signature_bytes) != 64:
        raise ValueError("invalid Ed25519 telemetry key or signature length")
    message = canonical_attestation_message(fields)
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(public_key_bytes).verify(signature_bytes, message)
    except ImportError as exc:  # pragma: no cover - API extra includes cryptography
        raise RuntimeError("install ModelGuard API dependencies to verify telemetry attestations") from exc
    except Exception as exc:
        raise ValueError("canary telemetry attestation signature is invalid") from exc
    return "sha256:" + hashlib.sha256(message).hexdigest()
