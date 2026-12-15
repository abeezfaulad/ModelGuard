"""OIDC JWT verification for externally managed user identities.

ModelGuard does not issue passwords or implement its own login protocol. The
configured identity provider signs access tokens; this module validates them
against a pinned issuer, audience and operator-configured JWKS endpoint.
"""
from __future__ import annotations

from urllib.parse import urlparse
from typing import Any


class OIDCConfigurationError(ValueError):
    """OIDC configuration is incomplete or unsafe."""


class OIDCAuthenticationError(ValueError):
    """An OIDC access token is invalid or cannot be verified."""


class OIDCVerifier:
    """Validate RS256 access tokens against a configured OIDC trust boundary."""

    def __init__(self, *, issuer: str, audience: str, jwks_url: str) -> None:
        for name, value in (("issuer", issuer), ("audience", audience), ("JWKS URL", jwks_url)):
            if not isinstance(value, str) or not value.strip():
                raise OIDCConfigurationError(f"OIDC {name} must be non-empty")
        issuer_url = urlparse(issuer)
        jwks = urlparse(jwks_url)
        if issuer_url.scheme != "https" or not issuer_url.netloc:
            raise OIDCConfigurationError("OIDC issuer must be an HTTPS URL")
        if jwks.scheme != "https" or not jwks.netloc:
            raise OIDCConfigurationError("OIDC JWKS URL must be an HTTPS URL")
        try:
            import jwt
            from jwt import PyJWKClient
        except ImportError as exc:  # pragma: no cover - exercised in minimal installs
            raise ImportError(
                "Install OIDC identity support with: pip install 'modelguard[identity]'"
            ) from exc
        self._jwt = jwt
        self._issuer = issuer
        self._audience = audience
        self._keys = PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=300, timeout=5)

    def verify(self, token: str) -> dict[str, Any]:
        if not isinstance(token, str) or not token or len(token) > 16384:
            raise OIDCAuthenticationError("invalid bearer token")
        try:
            signing_key = self._keys.get_signing_key_from_jwt(token)
            claims = self._jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                leeway=30,
                options={
                    "require": ["exp", "iat", "sub", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except Exception as exc:
            # Do not return provider/library details to an untrusted caller.
            raise OIDCAuthenticationError("invalid bearer token") from exc
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject or len(subject) > 255:
            raise OIDCAuthenticationError("invalid bearer token")
        return claims
