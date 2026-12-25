# Release qualification and acceptance gates

**Target:** usable self-hosted ModelGuard release candidate.  
**Status:** qualification in progress; this document is not a release approval.

ModelGuard's release bar is an evidence-backed workflow, not a green dashboard or a collection of passing unit tests. Every conclusion and lifecycle transition must be reproducible, scoped to a workspace, and fail closed when its evidence is missing or untrusted.

## Verified implementation in the current draft stack

The following capabilities have implementation and exact-head CI evidence in the stacked draft PRs. They are not considered merged into the default branch until the PR stack is reviewed and integrated.

- Workspace-scoped model/version registry, credentials, RBAC and audit history.
- Immutable evaluation contracts and prediction bindings; historical unbound data remains explicitly unknown.
- Server-recomputed evaluation runs with immutable snapshot identity, label cutoff, contract binding and sample sufficiency.
- Ed25519 evaluator attestations bound to the event snapshot, cohort, evaluator identity and immutable model artifact digest.
- Historical degradation conclusions remain descriptive-only without trusted paired runs; attested comparisons require exact model, window, cutoff, contract, cohort, evaluator and artifact identity.
- Retraining authorization rechecks persisted investigation evidence and trusted evaluation attestations; explicit approval remains a separate transition.
- Candidate validation is fail-closed for missing, mismatched or untrusted evidence. Trusted same-cohort accuracy/MAE comparisons use paired independent or ordered-block bootstrap intervals with optional predeclared Bonferroni adjustment. Passing validation does not itself authorize deployment.
- Signed canary telemetry, explicit one-use local deployment approval, checksum-verified artifact-pointer promotion and rollback; deployment artifacts, approvals, canaries, pointers and audit databases are physically isolated by workspace, with restrictive POSIX directory/file permissions.
- Investigation, alert, audit and eligible notification intent are committed atomically for the supported shared file-backed SQLite configuration. Tests inject failures at each insert boundary and cover restart, replay and concurrent connections.
- Webhook URL credential redaction, bounded failure diagnostics, DNS answer validation and pinned HTTPS socket connections with hostname-based TLS verification.
- Self-hosted Compose build and API/console health checks in CI.

## Release-blocking gates

- [ ] Integrate and review the complete dependency-ordered PR stack; no draft PR is treated as shipped functionality.
- [ ] Run the full end-to-end acceptance journey on a clean self-hosted deployment: register model/artifact and contract, ingest predictions/labels, create signed evaluation runs, investigate, authorize retraining, validate a candidate, attest canary telemetry, approve, promote, inspect audit, and roll back.
- [x] Qualify paired candidate-vs-incumbent accuracy/MAE uncertainty in the release stack. Candidate comparisons verify exact paired cohort members and timestamps, support independent or caller-sized ordered blocks, and document the independence/stationarity assumptions plus multiple-testing limitations.
- [ ] Perform security tests against the deployed configuration: workspace isolation, key rotation/custody, webhook DNS rebinding, secret redaction, authentication/session boundaries, rate limits and dependency review.
- [ ] Exercise backup and restore of the event store and lifecycle ledger as a coordinated snapshot; record checksums, audit verification, recovery duration and accepted data-loss window.
- [ ] Verify persistent volumes, encryption keys, trusted evaluator/canary public keys, API credentials and restore procedures from a clean host.
- [ ] Verify installation, upgrade/migration, startup, health checks, graceful shutdown and worker recovery. In particular, non-default workspace records from any prior shared deployment database are not automatically migrated into the new per-workspace roots.
- [ ] Complete the operator documentation, known-limitations page and release notes.

## Explicit product boundaries — do not overclaim

- **No built-in training executor:** ModelGuard authorizes retraining from evidence; an external training system must produce the candidate artifact and signed evaluation evidence.
- **No live serving orchestrator:** current promotion/rollback changes a single-host local artifact pointer. It does not switch inference traffic, manage distributed replicas, split traffic or automatically roll back a live serving fleet.
- **Canary telemetry is agent-attested:** the signature establishes which trusted agent key attested to the submitted measurements; it is not independent proof that the telemetry agent or upstream measurement system is honest.
- **Evaluator trust is configured out of band:** Ed25519 signatures depend on secure private-key custody and a correct evaluator implementation.
- **SQLite deployment scope:** atomic investigation/outbox and local deployment guarantees are scoped to the documented file-backed single-host configuration. Multi-replica and PostgreSQL deployments need separate transactional and recovery qualification.
- **Backup primitives are not disaster recovery:** scheduled/off-host backups, key recovery drills and measured RPO/RTO are not yet qualified.
- **Human approval remains explicit:** eligibility, approval, training, candidate validation, deployment approval and promotion are separate states. The product must never silently bypass configured approval policy.

## Release decision rule

A release candidate is acceptable only when all release-blocking gates above have recorded evidence, the exact tested commit is identified, and every unimplemented boundary is visible in the UI and documentation. If a gate cannot be completed, ship no production-release claim; publish a scoped preview with the limitation stated plainly.
