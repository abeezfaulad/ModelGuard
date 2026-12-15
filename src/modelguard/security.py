"""API credential authentication and deny-by-default role authorization.

Credentials are high-entropy bearer secrets. Only SHA-256 digests are persisted;
the plaintext is returned only at issuance. This module deliberately does not
pretend that a shared bootstrap credential is an individual human identity.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import re
from typing import Final

ROLE_PERMISSIONS: Final[dict[str, frozenset[str]]] = {
    "owner": frozenset({
        "workspace:read", "workspace:admin", "model:read", "model:write",
        "ingest:write", "monitor:read", "investigation:write", "audit:read",
        "credential:admin", "identity:admin", "retention:admin", "lifecycle:admin", "deployment:approve",
        "notification:admin", "notification:read", "notification:send",
    }),
    "admin": frozenset({
        "workspace:read", "model:read", "model:write", "ingest:write",
        "monitor:read", "investigation:write", "audit:read", "credential:admin",
        "identity:admin", "retention:admin", "lifecycle:admin", "deployment:approve",
        "notification:admin", "notification:read", "notification:send",
    }),
    "operator": frozenset({
        "workspace:read", "model:read", "model:write", "ingest:write",
        "monitor:read", "investigation:write", "audit:read", "notification:read", "notification:send",
    }),
    "analyst": frozenset({
        "workspace:read", "model:read", "monitor:read", "investigation:write",
        "audit:read", "notification:read", "notification:send",
    }),
    "ingestor": frozenset({"workspace:read", "model:read", "ingest:write"}),
    "reader": frozenset({"workspace:read", "model:read", "monitor:read", "notification:read"}),
}
KEY_RE: Final[re.Pattern[str]] = re.compile(r"^mgk_([a-f0-9]{16})_([A-Za-z0-9_-]{32,})$")


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated API credential identity and its workspace authority."""

    credential_id: str
    workspace_id: str
    role: str
    is_bootstrap: bool = False

    @property
    def permissions(self) -> frozenset[str]:
        return ROLE_PERMISSIONS.get(self.role, frozenset())

    def allows(self, permission: str) -> bool:
        return permission in self.permissions


def hash_api_key(secret: str) -> str:
    """Hash a high-entropy API key for indexed lookup; never persist plaintext."""
    if not isinstance(secret, str) or not secret or len(secret) > 512:
        raise ValueError("API key must be a non-empty string of at most 512 characters")
    return sha256(secret.encode("utf-8")).hexdigest()


def issue_api_key() -> tuple[str, str]:
    """Return (plaintext key, credential id); plaintext must be shown only once."""
    import secrets

    credential_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(36)
    return f"mgk_{credential_id}_{secret}", credential_id


def api_key_id(secret: str) -> str | None:
    """Extract the public lookup identifier from a generated key, if present."""
    match = KEY_RE.fullmatch(secret)
    return match.group(1) if match else None


def require_role(role: str) -> None:
    if role not in ROLE_PERMISSIONS:
        raise ValueError("unsupported role")
