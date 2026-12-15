# ModelGuard threat model

**Status:** initial threat model; must be revisited before every production deployment and after material architecture changes.

## 1. Assets to protect

- Model and version identity; serving endpoint and deployment configuration.
- Prediction references, labels, feature aggregates and any explicitly retained raw data.
- Investigation evidence, policy versions and decision records.
- Dataset manifests, training jobs, worker credentials and compute quotas.
- Candidate artifacts, validation records, approvals and deployment state.
- API credentials, identity-provider secrets, signing keys and encryption keys.
- Audit records, backups, restore points and release artifacts.
- Workspace membership, customer data boundaries and operational availability.

## 2. Security objectives

Confidentiality: prevent unauthorized access to data, artifacts, credentials and cross-workspace information.

Integrity: prevent forged events, altered policies, fabricated validation results, artifact substitution, approval replay and unauthorized lifecycle transitions.

Availability: prevent ingestion floods, oversized payloads, unbounded jobs, worker exhaustion and ModelGuard outages from taking down model inference.

Accountability: identify the principal and authorization basis for every sensitive action; preserve independently verifiable audit history.

Safety: prevent monitoring noise, incomplete evidence, compromised workers or API callers from causing unauthorized retraining or deployment.

## 3. Adversaries and assumptions

Consider unauthenticated internet clients, malicious authenticated workspace users, compromised SDK/API credentials, malicious or compromised model owners, poisoned or malformed labels, compromised training code/dependencies, malicious model artifacts, compromised workers, deployment adapter failures, insider administrators and host/database administrators.

A local SQLite database and triggers do not defend against a privileged host administrator. A compromised signing key can forge whatever that key is authorized to sign. A malicious model artifact can execute code if loaded unsafely. These are explicit trust assumptions, not risks that a hash field eliminates.

## 4. High-priority attack scenarios

| Threat | Attack path and impact | Required mitigation and test |
|---|---|---|
| Unauthenticated API access | API starts without a key and accepts control-plane writes | Fail closed by default; explicit development bypass; tests for every route |
| Broken object-level authorization | Caller changes model/workspace IDs to read or mutate another tenant's records | Derive workspace from principal; authorize every object; cross-tenant negative tests |
| Credential theft/replay | Leaked static API key permits ingestion or control actions | Hashed scoped keys, expiry, rotation, revocation, TLS, rate limits, no secret logging |
| Forged approval | Caller supplies a string claiming validation passed or names an approver | Signed validation receipt plus authenticated approval service; exact digest/target binding |
| Approval replay | Valid approval is reused for a different artifact, environment or rollout | Nonce, expiry, single-use state, canonical intent digest, transactionally consumed approval |
| Artifact substitution | Artifact is replaced between validation and deployment | Immutable content-addressed storage; verify digest at validation, staging and activation |
| Malicious artifact execution | Validation or serving process loads hostile pickle/code | Never deserialize untrusted formats in control plane; sandbox evaluation; allowlisted formats |
| Training worker compromise | Training code reads secrets or attacks control plane/network | Isolated unprivileged worker, no ambient secrets, egress deny-by-default, quotas, ephemeral runtime |
| Dataset poisoning | Attacker manipulates labels or training selection | Source provenance, immutable manifests, label revision history, holdout separation, anomaly review |
| Evidence/window manipulation | Caller chooses windows/cutoffs to hide degradation or leak future labels | Explicit policy constraints, immutable window definitions, as-of semantics, audit and replay tests |
| Resource exhaustion | Huge payloads, many events, long jobs or unbounded queues | Body limits, quotas, backpressure, bounded concurrency, timeouts, pagination caps |
| SQL/data injection | Malformed IDs or metadata alter queries or corrupt state | Parameterized SQL, strict schemas, safe JSON handling, fuzz tests |
| Audit tampering | Local administrator drops triggers or rewrites database and hash chain | External signed/append-only audit export, key separation, periodic anchoring and verification |
| SSRF / unsafe adapters | User-controlled URL or adapter makes server access internal services | No arbitrary URL fetch; egress allowlist; adapter registration by administrator; SSRF tests |
| Secret leakage | Tokens or sensitive features appear in logs, exceptions, artifacts or metadata | Structured allowlisted logging, redaction, secret scanning, retention controls |
| Dependency/supply-chain compromise | Malicious package or build artifact ships in release | Pinned/locked dependencies, provenance, scanning, review, reproducible build checks |
| Backup/restore rollback | Old backup reintroduces revoked keys or stale deployment state | Key revocation outside DB, restore reconciliation, audit continuity and recovery exercises |

## 5. Security controls by layer

### Identity and authorization
- Every non-health API route requires an authenticated principal.
- Principal identity and workspace membership come from a verified token/session, never request-body fields.
- Authorization uses explicit action/resource checks and deny-by-default policy.
- Approval and deployment privileges are distinct from ordinary model administration.
- Service identities have narrow scopes and short-lived credentials where feasible.

### Input and API
- Validate content type, schema, length, nesting depth, numeric finiteness, timestamps and identifier syntax.
- Enforce request-size and per-principal rate limits before expensive parsing or database work.
- Use bounded pagination and query windows.
- Reject unexpected fields on security-sensitive schemas.
- Treat all SDK data as untrusted even when authenticated.

### Data and privacy
- Minimize collection. Prediction output, labels and aggregate features may themselves be sensitive.
- Raw feature retention is opt-in and must specify purpose, fields, retention, access and deletion.
- Encrypt transport and sensitive storage; isolate keys from application data.
- Enforce workspace scope in database constraints and repository methods.
- Redact identifiers and sensitive payloads from logs by default.

### Training and artifact handling
- Run untrusted training code outside the API process and with no privileged credentials.
- Use resource quotas, timeouts, filesystem isolation and restricted network egress.
- Store immutable dataset and artifact manifests with cryptographic digests.
- Do not load arbitrary pickle or executable model formats in the control plane.
- Verify artifacts at every trust transition, not only at initial registration.

### Validation, approval and deployment
- Validation result is signed or otherwise protected by a verifiable service identity and binds all inputs by digest.
- Approval is authenticated, scoped, expiring, single-use and tied to the exact deployment intent.
- Deployment adapter independently verifies authorization and artifact digest.
- Rollout transitions use idempotency and compare-and-swap state changes.
- Rollback is allowed only to a verified retained deployment manifest and artifact digest.

### Audit and operations
- Audit records include actor principal, workspace, action, resource, authorization decision, request ID, timestamp, causal references and outcome.
- Audit export uses a separate credential and independently controlled append-only storage.
- Monitor failed authentication, denied authorization, integrity failures, approval replay, worker failures and unusual resource use.
- Backups are encrypted, access-controlled and restore-tested.
- Incident response includes credential revocation, worker isolation, deployment pause, rollback assessment and evidence preservation.

## 6. Required security test suite

1. Unauthenticated requests are denied for every non-health endpoint.
2. A user cannot read or mutate another workspace's models, events, policies, investigations, jobs, artifacts, approvals or audit records.
3. Read-only roles cannot create jobs, approve candidates or deploy.
4. Expired, revoked, malformed, replayed or wrong-target approvals are rejected.
5. Validation receipts fail verification after any bound input or artifact digest changes.
6. Artifact replacement between validation and deployment is detected.
7. A worker cannot read API, database, signing or deployment credentials.
8. Worker network egress and filesystem access match the declared policy.
9. Oversized, deeply nested, malformed and non-finite payloads fail within bounded resources.
10. Duplicate requests are idempotent; conflicting reuse is rejected under concurrency.
11. Tenant isolation holds under concurrent requests and database query paths.
12. Audit export detects missing, reordered, duplicated and modified events.
13. Restore tests preserve authorization revocations and reconcile deployment state.
14. Model inference remains available during ModelGuard API, database, worker and alerting failures.

## 7. Risk acceptance

No control is marked complete based only on documentation or a unit test that mocks the security boundary. Production readiness requires integration tests against the actual identity provider, database, worker isolation, artifact store, deployment adapter and external audit destination.

Critical findings block release. High findings require remediation or a documented, time-bounded exception approved by the system owner. The threat model must record residual risks and the evidence used to accept them.
