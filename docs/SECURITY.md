# Security guide

## Scope of the current security increment

ModelGuard currently supports machine/service API credentials, role permissions, credential revocation and expiry, and API-boundary workspace isolation for model resources. This is not human authentication or a production security certification.

## Bootstrap credential

Set `MODELGUARD_API_KEY` to a cryptographically random secret of at least 32 characters before starting the API. The value is used to bootstrap the owner credential for the configured workspace. Only its SHA-256 digest is stored in SQLite. Changing the environment secret rotates the bootstrap credential at application startup.

Do not use a short or human-memorable bootstrap secret. Keep it in a deployment secret manager, restrict access to the process environment, and do not expose it in logs, shell history, source control or support tickets. Bind the local API to localhost unless it is protected by a separately hardened TLS ingress.

The explicit `allow_unauthenticated=True` option disables authentication and grants local owner permissions. It exists only for isolated tests/development and must never be used for a network-facing service.

## Service roles

| Role | Permissions |
|---|---|
| owner | Workspace administration, model management, ingestion, monitoring, investigation, audit, credential administration and identity membership administration |
| admin | Model management, ingestion, monitoring, investigation, audit, credential administration and identity membership administration within its workspace |
| operator | Model management, ingestion, monitoring, investigation and audit |
| analyst | Read models, monitoring and audit; create investigations |
| ingestor | Read model identity and submit prediction/label/operational telemetry |
| reader | Read model identity and monitoring |

Credential issuers cannot grant a role with permissions they do not possess. The workspace bootstrap owner alone can create workspaces.

## Issue a least-privilege service key

Authenticate as the workspace owner/admin and call:

```http
POST /api/v1/security/api-keys
Authorization: Bearer <bootstrap-or-admin-key>
Content-Type: application/json

{"role":"ingestor"}
```

The response contains the plaintext API key exactly once. Store it in a secret manager and never log or commit it. Only the digest is stored. Optional `expires_at` must be a timezone-aware ISO-8601 timestamp in the future.

List credential metadata with `GET /api/v1/security/api-keys`. Revoke a credential with `DELETE /api/v1/security/api-keys/{credential_id}`. The active credential and bootstrap credential cannot revoke themselves through these endpoints; rotate the bootstrap secret through deployment configuration.

## Create a workspace

Only the bootstrap owner can call:

```http
POST /api/v1/workspaces
Authorization: Bearer <bootstrap-key>
Content-Type: application/json

{"workspace_id":"team-a","name":"Team A"}
```

The response includes a one-time initial administrator API key. Store it securely and issue separate least-privilege credentials for applications. Model listing is workspace-filtered; all model-bound API routes verify the model belongs to the authenticated workspace. Foreign-workspace model references intentionally return 404.

Model identifiers remain globally unique in this SQLite schema. This prevents cross-workspace identifier collisions but does not permit the same model ID in separate workspaces yet.

## Current limitations and deployment warning

- OIDC bearer-token authentication is available as an optional integration when configured with a trusted HTTPS issuer, audience and JWKS URL. Human login, SAML, browser sessions, interactive account recovery and MFA enforcement are not implemented.
- OIDC tokens are verified with RS256, exact issuer/audience, signature, expiry, issued-at and subject checks. Workspace membership is required and is selected with `X-ModelGuard-Workspace`; membership roles are checked on every API authorization decision.
- Membership grants, role changes and revocations are audited atomically. The final active workspace owner cannot be demoted or revoked.
- Audit actor IDs for OIDC users are stable one-way hashes of issuer and subject; raw tokens are never persisted.
- The API has SQLite-backed fixed-window limits per credential and per client IP for unauthenticated requests. These are local controls, not a distributed edge WAF or adaptive abuse-detection system; configure trusted ingress limits for internet-facing deployments.
- No managed secret provider integration or automated key rotation.
- No CSRF/session concerns yet because this increment uses bearer API credentials only; do not add cookie auth without CSRF defenses.
- Workspace checks are enforced by the API layer. Direct access to the SQLite store is a trusted internal application boundary.
- SQLite remains a local/single-process profile; production multi-tenant deployment requires a database and topology with demonstrated isolation and concurrency behavior.
- Existing historical model rows are migrated into the `default` workspace.
- Workspace-level security events (credential creation/revocation and workspace provisioning) are stored in an append-only, hash-linked SQLite ledger with verification endpoints. The ledger is local and is not protected from a privileged host/database administrator.

Before production use, add external audit anchoring, managed secrets, database hardening, backup/restore tests, deployment-specific security controls and independent penetration testing. MFA requirements must be enforced by the identity provider and are not currently evaluated from token assurance claims.


## Request rate limits

The API applies SQLite-backed fixed-window limits to all `/api/v1/` requests. The defaults are 300 requests per 60-second window per authenticated credential and 30 requests per 60-second window per client IP for unauthenticated/invalid credentials. A blocked request receives HTTP 429 and a `Retry-After` header. Configure `rate_limit_requests`, `unauthenticated_rate_limit_requests` and `rate_limit_window_seconds` in `create_app` to change these values.

The middleware intentionally ignores untrusted `X-Forwarded-For` headers. Behind a reverse proxy, the application sees the proxy address unless a separately trusted proxy integration is configured; put per-client limits at the ingress. These counters are a simple fixed-window safeguard, not a substitute for a WAF, bot mitigation, adaptive abuse detection or an independently operated distributed rate limiter.


## Optional OIDC user authentication

Install the optional verifier dependency with `pip install 'modelguard[api,identity]'`. Configure all three values together:

- `MODELGUARD_OIDC_ISSUER`: exact HTTPS issuer identifier, including any trailing slash used by the provider.
- `MODELGUARD_OIDC_AUDIENCE`: the API/resource audience expected in access tokens.
- `MODELGUARD_OIDC_JWKS_URL`: operator-configured HTTPS JWKS endpoint.

The existing `MODELGUARD_API_KEY` remains required as the bootstrap owner credential. Use it to provision the first workspace memberships; do not expose it to ordinary users or applications. ModelGuard does not perform interactive login, redirect flows, authorization-code exchange or refresh-token handling. The identity provider must issue signed access tokens directly to the API audience.

The verifier accepts RS256 only, validates the signature against the configured JWKS, and requires `iss`, `sub`, `aud`, `iat` and `exp`. The issuer must match exactly; clock skew allowance is 30 seconds. JWKS keys are cached for five minutes. Tokens are not stored. Configure the provider and API over TLS, and never accept an ID token intended for a different audience as an API access token.

Grant a membership using the provider's stable `sub` claim, not an email address:

```http
POST /api/v1/identity/memberships
Authorization: Bearer <bootstrap-or-workspace-admin-key>
X-ModelGuard-Workspace: default
Content-Type: application/json

{"subject":"provider-stable-subject","role":"analyst"}
```

OIDC users call the API with their access token and explicit workspace selector:

```http
GET /api/v1/models
Authorization: Bearer <oidc-access-token>
X-ModelGuard-Workspace: default
```

Manage memberships with `GET /api/v1/identity/memberships` and revoke one with `DELETE /api/v1/identity/memberships?subject=<provider-subject>`. Only workspace owners/admins can manage memberships, and they cannot grant a role whose permissions exceed their own. Membership revocation takes effect on the next request. An identity with no active membership receives 401; a member lacking permission receives 403.

This integration deliberately does not implement browser sessions or cookies, so it does not add a CSRF cookie-authentication surface. MFA/step-up authentication, group synchronization, SCIM, multi-issuer trust, OIDC discovery and human identity lifecycle automation remain future work.


## API request-size boundary

The API limits request bodies to 1 MiB by default, including chunked requests to `/api/v1/`. Set `MODELGUARD_MAX_REQUEST_BODY_BYTES` only when legitimate telemetry requires it; values below 1024 bytes are rejected at startup. Keep the application limit aligned with the reverse proxy or ingress limit. This does not replace edge-level connection, timeout and rate controls.

## Retraining separation of duties

The API rejects approval by the same credential that requested retraining. It snapshots the complete deployment-owned policy at authorization and checks that exact snapshot, current enablement and cooldown again in the approval transaction. Use a distinct, independently controlled approver credential. The console holds the approver key only in page memory and clears it after submission; this is not a substitute for secure credential issuance, storage or rotation.
