# ModelGuard architecture

**Status:** target architecture and implementation contract  
**Scope:** self-hosted, single-workspace local mode first; multi-user and multi-workspace operation only after the isolation controls in this document are implemented and tested.

This document distinguishes the architecture ModelGuard is intended to have from capabilities already present in the repository. A component appearing in the target design is not evidence that it has shipped.

## 1. Product boundary

ModelGuard is an independent reliability and lifecycle control plane for externally hosted or locally hosted ML models. It observes model behavior through SDK and REST integrations; it does not require a model to move into ModelGuard, and it does not own model inference.

The inference path must remain available if ModelGuard is unavailable. ModelGuard's monitoring, investigation, retraining, evaluation and deployment control paths are asynchronous and must not become a synchronous dependency of prediction serving.

ModelGuard does not equate distribution shift with quality loss. It does not start training because drift exists. It does not deploy because a candidate passes metrics. It does not claim rollback unless it can restore the exact previously approved artifact and its compatible runtime configuration.

## 2. Architectural invariants

1. **Observe without owning inference.** Integrations emit prediction references, model/version identity, timestamps, bounded operational telemetry and delayed labels. Raw features are excluded by default.
2. **Evidence before conclusions.** Every computed metric records its model/version, time window, label cutoff, sample count, method, parameters, provenance and limitations.
3. **Unknown is not healthy.** Missing, stale, malformed, undersized or incompatible evidence produces an explicit inconclusive state.
4. **Drift is not degradation.** Drift can open an investigation or warning. It cannot independently make a model degraded or authorize retraining.
5. **Retraining is a controlled request.** A retraining job requires an authorized request, a recorded evidence basis, a reproducible data selection, a declared training adapter and resource limits. It is never an automatic side effect of monitoring.
6. **Validation is eligibility, not authorization.** A validation result is an immutable, independently verifiable record tied to exact candidate and incumbent digests, data selection, metrics and policy version.
7. **Approval is a separate identity-bound action.** A human or explicitly configured approval authority authorizes a specific candidate, environment, rollout plan and validation record. Approval is scoped, expiring and non-replayable.
8. **Deployment is transactional and observable.** Artifact integrity, compatibility, approval, health gates and rollout state are checked before changing traffic. Every transition is durable and idempotent.
9. **Rollback is exact.** The prior artifact digest, runtime configuration, routing configuration and deployment metadata are retained and verified before restoration.
10. **Tenant boundaries are enforced in storage and service layers.** Workspace identity is derived from authenticated credentials, never trusted from request JSON.
11. **Audit is independently verifiable.** Security-sensitive events are append-only, attributable to authenticated principals and exportable to a separately controlled immutable sink.
12. **Least privilege and fail-closed behavior.** Missing authorization, invalid signatures, expired approvals, unknown states, resource exhaustion and integrity failures block lifecycle actions.

## 3. System context

```mermaid
flowchart LR
    M[External model / serving system] -->|prediction references, bounded telemetry| SDK[SDK / REST ingestion]
    L[Label source] -->|delayed labels and revisions| SDK
    SDK --> REG[Registry and event store]
    REG --> MON[Monitoring and evidence]
    MON --> INV[Investigation and policy engine]
    INV -->|authorized retraining request only| ORCH[Retraining orchestrator]
    ORCH --> WORK[Isolated training worker]
    WORK --> ART[Artifact and provenance store]
    ART --> VAL[Candidate validation]
    REG --> VAL
    VAL --> APR[Approval service]
    APR --> DEP[Deployment controller]
    DEP --> SERVE[External serving integration]
    MON --> ALERT[Alert delivery]
    INV --> AUD[Audit ledger]
    ORCH --> AUD
    VAL --> AUD
    APR --> AUD
    DEP --> AUD
    UI[Dashboard / API clients] --> API[Authenticated control-plane API]
    API --> REG
    API --> MON
    API --> INV
    API --> ORCH
    API --> VAL
    API --> APR
    API --> DEP
```

The serving integration is an external boundary. ModelGuard records and governs lifecycle state; the serving system remains responsible for inference. The deployment adapter is responsible for safely applying an approved change to a supported target.

## 4. Logical planes and modules

### 4.1 Integration plane

- **Registry:** immutable model identity and version identity; owner/workspace association; adapter capabilities; lifecycle metadata.
- **SDK:** explicit prediction IDs, bounded batches, retry-safe idempotency keys, bounded local queue, flush/close semantics, opt-in redaction and field exclusion.
- **REST ingestion:** versioned schemas, authentication, request size limits, rate limits, timestamp validation, idempotency and strict payload validation.
- **Label association:** append-only label revisions with source and observation time; as-of evaluation must never see future labels.
- **Adapter contracts:** capability discovery and versioned contracts for serving, training, artifact storage and deployment. No mandatory model framework.

### 4.2 Evidence plane

- **Event ledger:** prediction references, delayed labels, operational events and ingestion provenance.
- **Feature schema and profile registry:** typed schemas, stable feature identities, versioned aggregate reference profiles and explicit histogram alignment.
- **Monitoring engine:** data quality, drift, performance, confidence reliability, fairness and operational metrics. Each monitor declares assumptions and minimum evidence requirements.
- **Window evaluator:** deterministic half-open time windows and explicit labels-as-of cutoffs. Evaluation results are reproducible from immutable inputs.
- **Evidence catalog:** content-addressed evidence snapshots, source lineage, freshness, completeness and limitations.

Raw feature retention is off by default. If enabled, it requires workspace policy, purpose, field-level minimization, encryption, access logging, retention and deletion controls. Aggregates are not automatically anonymous; small cells and high-cardinality categories can still disclose information.

### 4.3 Decision plane

- **Investigation engine:** correlates evidence without erasing its individual provenance.
- **Policy registry:** immutable, versioned policy definitions with controlled activation and review.
- **Decision record:** facts, derived signals, hypotheses, uncertainty, missing evidence, policy version and rationale are separate fields.
- **Alert router:** deduplication, suppression, delivery retries, delivery status and secret-safe payloads.
- **Retraining request service:** creates a request only when policy and authorization allow it. The request is not a running job.

### 4.4 Lifecycle plane

- **Dataset selector:** immutable manifest of source IDs, time range, label cutoff, filters, schema version, exclusions and content digest. Sensitive raw data remains in its source system where possible.
- **Training orchestrator:** queues work with idempotency, quotas, deadlines, cancellation and bounded concurrency.
- **Worker isolation:** separate process/container, unprivileged identity, read-only inputs, restricted network egress, resource limits, timeouts and no access to control-plane secrets.
- **Experiment tracker:** optional MLflow integration behind an adapter. Core job state and provenance must remain usable if MLflow is unavailable.
- **Artifact store:** immutable artifact versions, cryptographic digests, provenance manifests, compatibility metadata and retention policy.
- **Validation engine:** incumbent/candidate comparison on declared holdout data; sample sufficiency; metric constraints; uncertainty; regression and safety gates. Inconclusive is not pass.
- **Approval service:** separate from validation; identity-bound approvals for an exact deployment intent.
- **Deployment adapters:** environment-specific staged rollout, health checks, pause/abort, traffic state and exact rollback.

### 4.5 Product and operations plane

- **Dashboard:** overview, registry, monitoring, drift, performance, investigations, retraining, validation, approvals, deployments, alerts, audit and settings.
- **Identity and authorization:** users, service identities, roles, workspace membership, scoped API credentials and revocation.
- **Operations:** health/readiness, structured logs, metrics, backups, restore, migrations, retention, upgrade checks and incident procedures.

## 5. Trust boundaries

| Boundary | Untrusted input | Required controls |
|---|---|---|
| Model process → ingestion | event payloads, IDs, timestamps, features | authenticated identity, schema/size limits, redaction, idempotency, rate limits |
| Label source → evidence | labels, corrections, timestamps | source identity, append-only revisions, as-of cutoff, provenance |
| Browser/client → API | every request and workspace/model selector | authentication, authorization on every object, CSRF protection for cookie sessions, rate limits |
| API → database | query parameters and serialized payloads | parameterized SQL, transaction boundaries, tenant-scoped keys, migration review |
| Control plane → worker | job specification and dataset manifest | signed job envelope, allowlisted adapter, isolated worker, bounded resources |
| Worker → artifact store | generated files and metadata | untrusted artifact handling, digest, size/type limits, malware scanning where applicable |
| Validation → approval | validation result | signed immutable validation record; approval checks exact digest and policy |
| Approval → deployment | deployment intent | scoped expiring approval, nonce/idempotency, independent authorization |
| Deployment → serving target | adapter commands and artifacts | least-privilege credentials, staged rollout, health gates, reconciliation |
| Audit → external sink | audit records | authenticated append-only export, sequence continuity, independent retention |

## 6. Canonical lifecycle state machines

### Retraining job

`requested → authorized → queued → running → completed | failed | cancelled | timed_out`

A request records who requested it, why, evidence references, policy version, dataset manifest digest, training adapter/version, compute budget and idempotency key. A job cannot transition directly from monitoring or investigation to execution without authorization. Terminal states are immutable; retries create linked attempts rather than rewriting history.

### Candidate

`created → evaluating → eligible | rejected | inconclusive | blocked`

A candidate is immutable by digest. Eligibility is tied to the exact incumbent digest, candidate digest, dataset manifest, evaluation code/version, validation policy and metrics. Missing required evidence produces inconclusive or blocked.

### Approval

`pending → approved | rejected | expired | revoked`

Approval binds to one candidate digest, incumbent digest, environment, rollout plan digest and validation record digest. Approval is not transferable to a changed artifact or rollout plan.

### Deployment

`prepared → canary → progressing → completed` with terminal/interrupting states `aborted`, `failed`, `rolled_back`.

Every transition is idempotent and reconciled against the serving target. A timeout is not proof that a deployment failed or succeeded; the controller must inspect actual target state before retrying. Rollback requires a verified prior deployment manifest.

## 7. Persistence and consistency

- Use relational transactions for control-plane state transitions and uniqueness constraints for idempotency.
- Store large artifacts and optional raw datasets outside the relational database; persist immutable references, digests and access policy.
- Use an outbox pattern for durable event publication. Never commit a state transition and then silently lose its notification.
- Every state transition records actor, authorization decision, request/idempotency key, previous state, next state, timestamp and causal references.
- Use optimistic concurrency or row-level locking for job, approval and deployment transitions.
- Enforce tenant ownership in every query and foreign key; do not rely on UI filtering.
- SQLite is appropriate for local single-user mode. Multi-worker or multi-tenant deployments require a database and deployment topology with demonstrated transaction and isolation semantics.

## 8. Security architecture

- No unauthenticated control-plane API by default. Local development bypass must be explicit and visibly unsafe.
- Store password verifiers with a modern password-hashing scheme if local passwords are supported; prefer OIDC for hosted multi-user deployments.
- API keys are shown once, stored as hashes, scoped, expiring, revocable and rotated. Never log credentials.
- Authorization is deny-by-default and checked server-side on every resource and action.
- Separate read, operate, approve, deploy, administer and audit-export permissions. No single service identity should have all privileges by default.
- Encrypt secrets at rest using deployment-managed keys; keep secrets out of model metadata, job manifests, logs and artifacts.
- Use TLS for remote traffic. Configure trusted proxy headers explicitly; do not trust arbitrary forwarded headers.
- Apply request/body limits, timeouts, rate limits, pagination caps and bounded concurrency.
- Use parameterized SQL and strict serialization. Reject non-finite numbers and ambiguous encodings.
- Sign approval and worker envelopes with keys outside the application database. Include key IDs, purpose, expiry, nonce and canonical payload digest.
- Audit logs are exported to an independent append-only destination. Local hash chaining alone is not tamper-proof against a privileged host administrator.
- Build and release artifacts with pinned dependencies, provenance, vulnerability scanning and reproducible build metadata.

## 9. Failure behavior

| Failure | Required behavior |
|---|---|
| ModelGuard unavailable | model inference continues; SDK drops or buffers only within configured bounded limits |
| Label delay or low sample count | performance remains insufficient; no automatic retraining |
| Drift spike only | warning/investigation; no lifecycle action |
| Worker crash or timeout | job becomes failed/timed_out after reconciliation; candidate is not eligible |
| MLflow unavailable | core job/provenance state remains durable; optional tracking integration reports degraded |
| Validation missing or inconclusive | candidate blocked |
| Approval missing/expired/revoked | deployment denied |
| Artifact digest mismatch | promotion and rollback denied; incident raised |
| Deployment adapter timeout | inspect actual target state before retry; never assume success |
| Audit sink unavailable | security-sensitive action follows explicit configured fail-closed policy; local durable outbox retains export |
| Database restore | verify schema, audit continuity, artifact references and deployment reconciliation before enabling writes |

## 10. Deployment profiles

### Local development

Single process, SQLite, local filesystem artifact store, explicit development-only authentication bypass, no remote exposure. No production security claim.

### Self-hosted production

TLS reverse proxy, authenticated identity provider, durable relational database, private artifact store, isolated worker pool, managed secrets, independent audit sink, backups and tested restore. Separate control-plane and worker credentials.

### Cloud

Only after workspace isolation, authorization, tenant-scoped persistence, quota enforcement, per-tenant encryption boundaries and cross-tenant security tests pass. Cloud mode is not a shortcut around self-hosted security requirements.

## 11. Current implementation boundary

At the time this document was authored, the repository contains a Python package, optional FastAPI service, SQLite event store, registry and ingestion APIs, monitoring metrics, reference-profile drift, operational evidence, investigation policies, local hash-linked audit records, a preliminary validation helper and a local artifact/deployment controller.

The repository does **not** yet implement the full target architecture above. The current API increment includes hashed service credentials, role-based permissions, credential expiry/revocation, API-boundary workspace scoping for model resources, a workspace-scoped hash-linked security audit ledger, and SQLite-backed fixed-window request limits per credential/client IP. These are local control-plane safeguards, not a production security certification or a distributed edge abuse-control service. It does not yet provide human identity/OIDC/MFA, production-grade multi-tenant database isolation, managed secrets, external audit anchoring, secure retraining workers, immutable dataset manifests, independently verifiable validation receipts, scoped deployment approvals, robust deployment reconciliation, staged rollout, alert delivery, dashboard, backup/restore qualification or cloud isolation. The existing deployment API must not be treated as production-safe until its trust boundaries are redesigned and tested.

## 12. Architecture acceptance criteria

The architecture is not considered implemented until:
- each state machine has explicit transition rules and invalid-transition tests;
- all control-plane resources are workspace-scoped and authorization-tested;
- retraining workers cannot access control-plane secrets or unrestricted network resources;
- every candidate and validation result is content-addressed and reproducible;
- approval cannot be replayed for another digest, environment or rollout plan;
- deployment and rollback reconcile actual serving state and verify artifact/configuration digests;
- every security-sensitive transition is attributable and exported to an independently controlled audit sink;
- failure injection, concurrency, restore and cross-tenant tests pass;
- the inference path is demonstrably independent from ModelGuard availability.


## Versioned feature schemas

ModelGuard supports immutable feature contracts scoped to a registered model version.
Register a schema with `POST /api/v1/models/{model_id}/versions/{model_version}/feature-schemas`,
then attach both `features` and `schema_version` to prediction ingestion. The API
validates required fields, primitive types, nullability, numeric bounds, string lengths,
enumerations, and unknown-field policy before persistence. Schema versions are immutable;
a changed contract requires a new schema version. Legacy events without feature metadata
remain accepted for backward compatibility and are not implicitly schema-validated.

The supported schema format is intentionally a documented subset, not a claim of full
JSON Schema compatibility. Feature values should be minimized and must not include
secrets or raw sensitive data unless the deployment's data policy explicitly permits it.


### Python SDK feature-schema integration

The Python SDK exposes `register_feature_schema(schema_version=..., schema=...)`
and accepts `features` plus `schema_version` in `log_prediction`. Both values
must be supplied together. Synchronous and buffered asynchronous ingestion preserve
the same schema metadata in the queued event. Existing calls that omit both remain
backward compatible and do not claim schema validation.
