# Security qualification notes

**Scope:** current draft release stack; internal adversarial review and automated regression tests.  
**Status:** improved, not an independent third-party penetration-test certification.

## Controls with implementation and automated coverage

- **Authentication and workspace authority:** API credentials are hashed, workspace-scoped, role-checked, revocable and expiry-aware. Model-bound routes resolve workspace authority from the authenticated principal rather than trusting request-body workspace IDs.
- **Workspace deployment isolation:** each workspace has a separate controller database and artifact root beneath a hashed path. Tests verify that an approval created in one workspace cannot promote another workspace's artifact and that state survives process restart.
- **Local data permissions:** deployment directories use POSIX `0700`; deployment databases and immutable artifacts use `0600`. Event-store and lifecycle databases are also restricted to `0600`; the self-hosted `/data` volume is `0700`.
- **Artifact integrity and path safety:** artifact versions are immutable and SHA-256 checked before approval, promotion and rollback. Root-relative artifact paths are resolved and rejected if they escape the controller root. Legacy absolute paths are migrated only when they resolve inside the original root.
- **Trusted evidence:** evaluator and canary evidence use Ed25519 signatures bound to workspace, model/version, immutable artifact digest, event/cohort identity and evaluation/telemetry window. Missing or mismatched evidence fails closed.
- **Webhook egress:** destination URLs are deployment-allowlisted, HTTPS-only and DNS-validated; delivery pins the validated address while retaining hostname TLS verification, rejects redirects/proxies, and bounds response bodies and diagnostics. URL credentials and transport secrets are redacted.
- **Persistence and recovery:** append-only audit chains are verifiable. Investigation/alert/outbox intent is atomic for the documented SQLite configuration. Coordinated backup bundles hash every file, verify SQLite integrity and artifact references, reject symlinks/tampering and publish restores only to a new destination.
- **Failure injection:** tests cover workspace cross-access, artifact path traversal, artifact tampering, symlink rejection, backup component failure cleanup, concurrent lifecycle writes, stale notification-worker leases, restart recovery and audit-chain verification.
- **Dependency review:** exact-head CI runs strict `pip-audit` against the installed API/identity dependency set.

## Remaining security and operations work

1. Establish evaluator/canary private-key provisioning, rotation, revocation, backup and recovery procedures. Public-key configuration alone does not secure private-key custody.
2. Verify authentication/session boundaries in the actual deployment, including OIDC issuer/audience/JWKS rotation, token expiry, credential revocation, owner recovery and browser-session behavior. Browser OIDC sessions and MFA/step-up are not implemented.
3. Test rate limits and abuse controls behind the intended reverse proxy; current limits are process/local SQLite controls, not distributed ingress protection.
4. Verify deployment-controlled outbound egress, DNS rebinding behavior under the production resolver/network path, and webhook allowlist change procedures.
5. Perform clean-host restore, crash interruption, disk-full, permission failure, backup encryption/key recovery and off-host retention drills.
6. Repeat migration against a real legacy deployment database. The migration utility copies all supplied model namespaces for one workspace in a single staged publication and deliberately preserves the source; the operator must enumerate every workspace/model pair and reconcile the per-workspace migration manifest before cutover.
7. Obtain independent external security review before claiming a third-party audit or production security certification.

## Release interpretation

The controls above reduce concrete local risks but do not establish immunity from compromise. A trusted signature does not prove an evaluator or telemetry agent is honest; filesystem permissions are not encryption at rest; a single-host SQLite stack is not a multi-replica security boundary; and a backup bundle is not a scheduled disaster-recovery service. Keep these limits visible in release notes and deployment guidance.
