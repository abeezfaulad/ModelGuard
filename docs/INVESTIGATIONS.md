# Evidence-driven investigations

ModelGuard exposes two investigation paths with deliberately different trust semantics.

## Legacy caller-supplied snapshots

`POST /api/v1/investigations` records signal states supplied by the caller. The stored evidence labels its provenance as `caller_supplied_signal_snapshot`. This endpoint is useful for importing external conclusions but must not be treated as an independently verified ModelGuard assessment.

## Recomputed investigation workflow

The preferred path is:

1. Register the model and immutable version.
2. Ingest prediction events and delayed labels.
3. Store a version-scoped reference profile containing aggregate histogram counts.
4. Ingest bounded operational events.
5. Create an immutable investigation policy version.
6. Submit an evaluation referencing the exact policy and profile versions, time window, label cutoff, task type and current aggregate histogram counts.
7. Inspect the persisted investigation and its audit record.

`POST /api/v1/models/{model_id}/versions/{version}/investigation-policies` creates an immutable policy version. A policy identity/version cannot be reused with different content.

Example policy:

```json
{
  "policy_id": "production",
  "policy_version": "1",
  "min_labeled_samples": 100,
  "min_operational_events": 50,
  "min_drift_samples": 100,
  "drift_warning_psi": 0.1,
  "drift_critical_psi": 0.25,
  "failure_rate_warning": 0.02,
  "failure_rate_critical": 0.1,
  "max_p95_latency_ms": 250,
  "classification_min_accuracy": 0.9,
  "regression_max_mae": null
}
```

A task-specific performance threshold is mandatory for an investigation. Classification uses binary labels `0` and `1` and the configured minimum accuracy. Regression uses finite numeric labels and the configured maximum MAE. If the selected task has no corresponding threshold, performance evidence remains insufficient rather than being treated as healthy.

`POST /api/v1/investigations/evaluate` accepts:

```json
{
  "investigation_id": "case-2026-001",
  "model_id": "risk",
  "model_version": "v1",
  "policy_id": "production",
  "policy_version": "1",
  "profile_id": "baseline-2026-01",
  "performance_kind": "classification",
  "window_start": "2026-01-01T00:00:00Z",
  "window_end": "2026-01-02T00:00:00Z",
  "labels_as_of": "2026-01-05T00:00:00Z",
  "current_features": {
    "amount": {
      "kind": "numeric",
      "edges": [0, 1, 2],
      "counts": [80, 20]
    }
  }
}
```

The server reads the selected policy, reference profile, prediction/label window and operational window in one SQLite read transaction. The client supplies only aggregate current histogram counts, not raw feature records. The server independently computes the supported metrics from the persisted event store and returns the selected policy version, measured evidence, sample counts, decision rationale and limitations.

## Decision semantics

- `healthy`: required performance, drift and operational evidence is sufficient and within the selected policy.
- `warning`: at least one signal warrants investigation, including drift without measured performance degradation.
- `degraded`: measured performance breaches its task-specific threshold, or critical operational evidence is present.
- `insufficient_evidence`: one or more required domains lack sufficient samples, compatible labels, a task threshold or latency observations required by policy.

A high PSI or other drift measurement alone is never enough to produce `degraded`. Feature-level sample sufficiency is evaluated separately: a stable feature plus an under-sampled feature does not become a drift warning, while a measured shift in one sufficiently sampled feature remains a warning even if another feature is under-sampled. No investigation result triggers retraining, candidate validation, promotion or deployment.

The returned confidence field is explicitly `not_statistically_calibrated`; this version does not calculate confidence intervals or statistical power for the combined decision. Operational evidence represents submitted telemetry, not an independently probed infrastructure agent.

## Audit history

Policy creation and newly persisted investigations append audit events. Each event includes the authenticated principal's credential identifier, action, model/version, entity reference, structured details, previous hash and SHA-256 entry hash. OIDC actors use a stable digest-derived identifier rather than storing the raw issuer/subject pair in the model audit event. SQLite triggers reject row updates and deletes, and `GET /api/v1/audit/verify` recomputes the chain.

Credential-level attribution is not a human-readable identity directory: a shared bootstrap credential remains attributable only to that credential, and a service credential does not identify the individual operator behind it. Per-user identity mapping and signed, externally anchored audit export remain separate requirements. Hash chaining detects row tampering while the schema and chain remain intact; it is not a signed, externally anchored audit log and cannot protect against a privileged administrator replacing the database or dropping triggers.

## Persistence and notification atomicity

For file-backed SQLite deployments, investigation creation/evaluation uses one transaction on the event-store connection to persist the investigation, its warning/degraded alert, its hash-linked audit event, and notification outbox rows selected for currently enabled destinations in the same workspace. The notification service uses a separate connection to the same database file, but the API no longer performs a second-connection enqueue after committing the investigation. SQLite serializes competing writers around this transaction.

An identical replay is idempotent: it does not create a second investigation, alert, audit event, or outbox delivery. It can repair a missing audit append and uses deterministic delivery IDs plus the outbox uniqueness constraint to avoid duplicate notification intent. Reusing an investigation ID with different content remains a conflict. If any write in the bundle fails, the transaction rolls back as a unit. CI injects a failing SQLite trigger at each of the four insert boundaries (investigation, alert, audit and outbox), then verifies full rollback and successful retry. Separate restart and eight-connection concurrent-replay tests verify durable recovery and single logical notification intent.

This is **atomic persistence of notification intent**, not exactly-once webhook delivery. Remote delivery remains at-least-once; receivers should deduplicate using the stable delivery ID. Destination deletion/disablement after enqueue prevents future delivery through the existing destination safeguards. This transactional guarantee applies to file-backed databases where the event store and notification service share the same SQLite file. Separate in-memory SQLite connections do not share state and are not a supported multi-connection notification durability configuration.

## Operational safeguards

- Keep the API on localhost until a proper authentication and network security layer is deployed.
- Do not place secrets or personal data in model metadata, policy content, error codes or evidence references.
- Choose windows and sample thresholds based on the task and data-generation process.
- Review policy changes as controlled configuration changes; a new policy version does not automatically activate for prior investigations.
- Treat every decision as evidence for a human investigation, not authorization for an automated lifecycle action.

Retraining requests are revalidated at the separate approval step. Approval reloads the immutable persisted investigation and checks server-recomputed provenance, exact registered evaluation-contract coverage, degraded performance state and the current minimum labeled-sample policy. A request created from legacy or unbound evidence cannot be approved, even if an older request record says it was eligible.
