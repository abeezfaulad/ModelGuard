# Lifecycle API and deployment safety gates

## Retraining authorization

`POST /api/v1/lifecycle/retraining/authorize` accepts only a request ID,
model/version and persisted investigation ID. The active retraining policy is
deployment-owned and frozen when the API process starts; callers cannot supply or
override its identity, enabled state, sample threshold or cooldown.

Configure the policy before startup with:
- `MODELGUARD_RETRAINING_POLICY_ID` (default: `deployment-managed`)
- `MODELGUARD_RETRAINING_POLICY_VERSION` (default: `1`)
- `MODELGUARD_RETRAINING_ENABLED` (default: `false`; must be `true` or `false`)
- `MODELGUARD_RETRAINING_MIN_LABELED_SAMPLES` (default: `30`)
- `MODELGUARD_RETRAINING_COOLDOWN_SECONDS` (default: `86400`)

Change the policy version whenever any policy value changes. Retraining is disabled
unless the deployment explicitly enables it. The server resolves the investigation from
its own SQLite event store and requires the stored evidence provenance
`server_recomputed_from_persisted_event_store_snapshot`. The measured performance
decision state and labeled sample count come from that persisted evidence; clients
cannot override them. Drift-only or unknown performance evidence is not sufficient.
The complete policy snapshot is persisted with each request. Approval checks both the policy ID/version and every policy value, so changing configuration without bumping the version also invalidates previously eligible requests. The cooldown is derived from the lifecycle ledger's previous approved request. After upgrading from a version that did not persist complete policy snapshots, any previously eligible but unapproved request must be re-authorized; the server fails closed rather than approving a legacy request with unknown policy values.

A successful result is `eligible_for_approval`, not an executed training job.
`POST /api/v1/lifecycle/retraining/{request_id}/approve` requires a distinct principal
from the requester, the same active deployment policy version, and a fresh cooldown
check inside the approval transaction. This prevents self-approval and prevents two
requests that were eligible before the first approval from both bypassing cooldown.
Use a separate approver identity/credential; a shared credential cannot satisfy this
separation-of-duties rule. The system does not start a training worker, construct a
dataset, or launch MLflow. Those integrations remain unimplemented.

## Candidate validation

`POST /api/v1/lifecycle/candidates/validate` compares candidate metrics against the
incumbent using explicit metric constraints and a minimum sample size. Results are
persisted immutably with the exact metric constraints, sample thresholds and an explicit `caller_supplied_metrics` provenance marker, then hash-linked in the lifecycle ledger. ModelGuard does not independently recompute candidate metrics from a dataset or signed evaluation receipt. The response always sets
`deployment_authorized: false`; passing validation is only eligibility evidence.

The local `DeploymentController` also persists validation results for an immutable
artifact version. Deployment approval requires a passing persisted validation record,
a passing canary record for the same model/version, an approver identity and a reason.
Promotion consumes a one-use approval record. Direct promotion with a caller-supplied
`validation_status` is no longer supported.

## Canary checks and rollback

The lifecycle API endpoint `POST /api/v1/lifecycle/canary/check` evaluates minimum
traffic, error rate, p95 latency and regression. Insufficient traffic is inconclusive;
failed or inconclusive checks cannot authorize promotion. The API currently receives observed counts, latency and regression values from the caller; it does not collect live traffic or independently measure those values. Each record stores both the supplied observations and the exact policy thresholds used.

The local deployment controller persists immutable canary evidence and its thresholds.
A new canary attempt requires a new deployment ID. Rollback verifies the previously
registered artifact's SHA-256 before switching the active version. This is a local
single-host pointer controller, not a distributed serving router; it does not shift live
traffic or automatically observe real serving metrics.

## Retention

- `POST /api/v1/retention/policies` creates an immutable workspace-scoped policy.
- `POST /api/v1/retention/apply` manually expires records for the selected policy.
- `POST /api/v1/retention/holds` places a prediction event on legal/incident hold.
- `DELETE /api/v1/retention/holds/{event_id}` releases an active hold.

The implemented classes are prediction events (with linked labels), raw feature payloads
and operational events. Feature-payload expiry clears only the raw feature values from
eligible prediction records; it preserves prediction metadata and linked labels. Active
legal holds prevent both event deletion and feature clearing. Security audit records,
investigations, profiles, derived artifacts and backups are not removed by these policies.
The apply operation is transactional with its hash-linked security audit append. It is
manually invoked; no scheduler is included.

## Console and current API coverage

The Next.js console provides workspace API connection, model registration, security-audit
verification, and initial operator controls for:
- Creating immutable retention policies and manually applying expiry.
- Evaluating retraining authorization and separately recording an explicit approval.
- Submitting candidate-vs-incumbent metric validation requests.
- Evaluating canary health from operator-submitted metrics.

The console displays API responses and keeps the API key in component memory rather than
browser local storage. It is an initial operator surface, not a complete management UI.
It does not execute training, construct reproducible datasets, collect live serving
telemetry, register/promote deployment artifacts, or perform deployment promotion and
rollback. The local `DeploymentController` remains a separate Python interface.

The console's JSON request editors expose the versioned API payloads directly; operators
must use measured evidence and verify workspace, policy, model, and request identifiers
before submitting destructive or privileged actions.

See [self-hosted Docker instructions](SELF_HOSTED_DOCKER.md) and
[retention policy scope](DATA_RETENTION_POLICY.md).
