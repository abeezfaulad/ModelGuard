# ModelGuard development roadmap

This is a target plan, not a claim that every capability exists. The product acceptance standard is [the three-question reliability contract](THREE_QUESTION_ACCEPTANCE.md): prove deterioration, explain it with traceable evidence, and justify/validate/deploy a replacement safely.

## Stage 0 — Repository foundation
- [x] Initialize package metadata and source layout.
- [x] Add initial dependency-free drift-statistics slice.
- [x] Add deterministic statistical tests and CI workflow.
- [ ] Recover and reconcile the historical local prototype.
- [x] Record target architecture, trust boundaries, lifecycle state machines and architecture acceptance criteria.
- [x] Add an initial threat model with concrete attack scenarios and required security tests.
- [ ] Convert architecture contracts into tested enforcement in the API, storage, workers and deployment adapters.

## Stage 1 — Monitoring
- [x] Versioned aggregate reference profiles with numeric edges and categorical category counts.
- [ ] Feature schema registry and automated feature extraction from external adapters.
- [ ] Numerical, categorical, probability, text, and time-series monitors.
- [ ] KS tests, assumptions, sample-size and multiple-testing policies.
- [x] Historical prediction windows, delayed-label cutoffs, and an API endpoint for uncertainty-aware accuracy/MAE comparisons across two ordered windows; population/cohort/schema comparability, temporal/cluster-aware inference, calibration and multiple-window controls remain open.
- [x] Delayed-label association, revision/correction history, and as-of evaluation semantics.
- [x] Binary classification and regression window metrics with delayed-label cutoffs.
- [x] Predicted-class confidence reliability (ECE/Brier); positive-class probability-vector calibration remains open.
- [x] SQLite event store, model/version registry, idempotent prediction ingestion, and delayed-label persistence.

## Stage 2 — Integration
- [x] Synchronous Python SDK with prediction IDs and registry operations; batch/async logging, retries, offline buffering, and backpressure remain open.
- [x] Versioned REST registry, prediction/label ingestion, monitoring, investigation, and lifecycle contracts; generated OpenAPI compatibility qualification remains open.
- [ ] Field-level redaction/exclusion and framework adapter examples; manual workspace-scoped retention policies and legal holds are implemented, while scheduled retention and broader data-class deletion remain open.

## Stage 3 — Investigation
- [x] Conservative correlation of supplied performance, drift and operations signal states; drift alone cannot produce degraded status.
- [x] Persisted investigation snapshots with evidence references and explicit caller-supplied provenance.
- [x] Independent recomputation of delayed-label performance, aggregate profile drift and operational health from one consistent SQLite read snapshot.
- [x] Immutable model/version-scoped policy versions with task-specific performance thresholds and operational/drift limits.
- [x] Append-only, hash-linked audit events for policy creation and computed investigations, with chain verification.
- [ ] Signed external audit export, per-user actor identity, and independent evidence provenance for externally supplied aggregate counts.
- [ ] Separate measured facts from hypotheses, preserve per-signal provenance, and prevent correlated signals from being presented as causal root causes.
- [x] Make investigation persistence, audit append, alert creation and notification intent atomic for the supported shared file-backed SQLite configuration; failure injection covers all four insert boundaries, with restart, idempotent replay and concurrent-connection tests. Remote delivery remains at-least-once.
- [x] Monitoring endpoints distinguish measured, warning/shift and insufficient-evidence states.
- [x] Persisted immutable model/version policies and explicit warning/degraded/healthy/insufficient-evidence decision rules.
- [ ] Workspace-scoped policy inheritance, policy approval workflow and policy change authorization.
- [x] Initial investigation history and operational event persistence.
- [x] Append-only audit history with SHA-256 hash chaining and verification endpoint (local SQLite trust boundary).
- [ ] Trusted per-user actor identity and external immutable log export.
- [x] Workspace-scoped HTTPS webhook destinations, encrypted credentials, persistent outbox, bounded retry/backoff, delivery receipts and failure tracking; KMS integration and delivery SLOs remain open.

## Stage 4 — Lifecycle safety
- [ ] Isolated reproducible retraining and immutable dataset construction with label cutoff, schema/preprocessing, code/configuration and artifact provenance.
- [x] Trusted same-cohort candidate-vs-incumbent accuracy/MAE qualification supports paired percentile bootstrap with explicit independent-pair or ordered circular-block policy and predeclared Bonferroni family size. Block length and family membership remain caller-declared; adaptive repeated looks, broader metric coverage and non-stationarity controls remain open.
- [x] Policy-gated retraining eligibility from persisted server-recomputed performance evidence; explicit approval is separate from authorization.
- [x] Candidate validation with metric constraints and independent incumbent/candidate minimum-sample sufficiency; missing baseline sample counts fail closed, and passing validation does not authorize deployment.
- [x] Local artifact registration and SHA-256 integrity verification.
- [x] Persisted local validation/canary evidence, explicit one-use deployment approval, and checksum-verified rollback in the local controller.
- [ ] Live-traffic canary orchestration, automated serving telemetry, transactional distributed promotion, and exact rollback across serving infrastructure.
- [ ] Training workers, reproducible dataset snapshots, MLflow integration, and resource-aware execution.

## Stage 5 — Product surface
- [x] Local API and single-host SQLite Docker Compose deployment with clean-stack CI smoke verification.
- [x] Starter Next.js console for workspace API connection, model registry, and security-audit verification.
- [x] Initial console controls for manual retention, retraining authorization/approval, candidate validation, and canary evaluation.
- [x] Operator console monitoring queries for delayed-label classification/regression, confidence reliability, and operational health; investigation history/evaluation and model audit history.
- [x] Persist warning/degraded investigation alerts, expose model-version-scoped alert history, and support audited human acknowledgement.
- [x] Operator workflows for outbound alert delivery, artifact management, signed canary evidence, explicit local approval, local artifact-pointer promotion and checksum-verified rollback. These do not orchestrate live serving traffic.
- [ ] Browser OIDC authorization-code/PKCE sessions, secure server-side sessions, and full production authentication UX.
- [x] Hashed service API credentials, role-based permissions, revocation and expiry.
- [x] API-boundary workspace isolation for model registry and model-bound routes, with physically separate deployment artifact, approval, canary, pointer and audit stores per workspace.
- [x] Workspace-scoped append-only security audit events for workspace and credential lifecycle actions.
- [x] SQLite-backed fixed-window request limits per credential and unauthenticated client IP.
- [x] Optional OIDC RS256 access-token verification against configured HTTPS issuer, audience and JWKS.
- [x] Workspace-scoped OIDC membership RBAC with audited grant/change/revoke and last-owner protection.
- [ ] MFA enforcement/step-up claims, SAML/SCIM, multi-issuer trust, distributed ingress abuse controls and production secret-manager integration.

## Stage 6 — Release qualification
- [ ] Pass the live clean-Compose lifecycle acceptance journey, including external evaluator/telemetry signing, investigation, retraining authorization, candidate promotion, rollback and audit verification. CI now runs this journey; exact-head qualification is pending.
- [x] Adversarial workspace, artifact path/tamper, local file-permission, concurrency, audit-chain, webhook SSRF/secret-redaction, backup symlink/tamper and atomic failure-cleanup regression tests.
- [ ] Finish clean-host coordinated recovery, crash/disk-full/resource-limit drills, off-host/key recovery and production RPO/RTO qualification. A coordinated bundle/restore primitive now covers event store, lifecycle ledger, workspace deployment DBs and artifacts; tests record an injected 10-second RPO window and measured local RTO.
- [ ] Complete the internal adversarial security qualification and obtain independent external security review. Exact-head strict pip-audit is in CI; see docs/SECURITY_QUALIFICATION.md for verified controls and remaining gaps.
- [x] Clean Docker Compose installation and API/console health smoke test in CI.
- [ ] Run all legacy workspace/model migrations and clean-host restore; qualify off-host backup/key recovery and publish the exact-head release-readiness report.

## Stage 7 — Advanced
- [ ] Text/embedding and multimodal monitoring.
- [ ] Time-series, fairness, and explainability integrations.
- [ ] Cloud mode only after self-hosted isolation and scale evidence.
