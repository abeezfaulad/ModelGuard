import time
from types import SimpleNamespace

import pytest


jwt = pytest.importorskip("jwt")
cryptography = pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import rsa

from modelguard.oidc import OIDCAuthenticationError, OIDCConfigurationError, OIDCVerifier


def _keys(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key()

    class FakeJWKClient:
        def __init__(self, *args, **kwargs):
            pass

        def get_signing_key_from_jwt(self, token):
            return SimpleNamespace(key=public)

    monkeypatch.setattr(jwt, "PyJWKClient", FakeJWKClient)
    return private


def _verifier(monkeypatch):
    private = _keys(monkeypatch)
    verifier = OIDCVerifier(
        issuer="https://identity.example.test/",
        audience="modelguard-api",
        jwks_url="https://identity.example.test/.well-known/jwks.json",
    )
    return private, verifier


def _token(private, **overrides):
    now = int(time.time())
    claims = {
        "iss": "https://identity.example.test/",
        "sub": "user-123",
        "aud": "modelguard-api",
        "iat": now,
        "exp": now + 300,
    }
    claims.update(overrides)
    return jwt.encode(claims, private, algorithm="RS256", headers={"kid": "test-key"})


def test_oidc_verifier_accepts_valid_signed_access_token(monkeypatch):
    private, verifier = _verifier(monkeypatch)
    claims = verifier.verify(_token(private))
    assert claims["sub"] == "user-123"
    assert claims["aud"] == "modelguard-api"


@pytest.mark.parametrize("claims", [
    {"iss": "https://attacker.example/"},
    {"aud": "different-api"},
    {"exp": int(time.time()) - 60},
    {"sub": ""},
])
def test_oidc_verifier_rejects_invalid_claims(monkeypatch, claims):
    private, verifier = _verifier(monkeypatch)
    with pytest.raises(OIDCAuthenticationError):
        verifier.verify(_token(private, **claims))


def test_oidc_verifier_rejects_non_rs256_algorithm(monkeypatch):
    private, verifier = _verifier(monkeypatch)
    token = jwt.encode(
        {
            "iss": "https://identity.example.test/",
            "sub": "user-123",
            "aud": "modelguard-api",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        },
        "not-a-valid-rsa-secret",
        algorithm="HS256",
    )
    with pytest.raises(OIDCAuthenticationError):
        verifier.verify(token)


def test_oidc_configuration_requires_https_trust_endpoints():
    with pytest.raises(OIDCConfigurationError, match="HTTPS"):
        OIDCVerifier(
            issuer="http://identity.example.test/",
            audience="modelguard-api",
            jwks_url="https://identity.example.test/jwks",
        )


def test_oidc_verifier_rejects_oversized_token(monkeypatch):
    _, verifier = _verifier(monkeypatch)
    with pytest.raises(OIDCAuthenticationError):
        verifier.verify("x" * 16385)
