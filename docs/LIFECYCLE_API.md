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
The cooldown is derived from the lifecycle ledger's previous approved request.

A successful result is `eligible_for_approval`, not an executed training job.
`POST /api/v1/lifecycle/retraining/{request_id}/approve` requires a distinct principal
from the requester, the same active deployment policy version and exact policy snapshot,
and a fresh cooldown check inside the approval transaction. This prevents self-approval,
stale-policy approval and concurrent requests bypassing cooldown. Use a separate
approver credential. The system does not start a training worker, construct a dataset,
or launch MLflow; those integrations remain unimplemented.

## Candidate validation

`POST /api/v1/lifecycle/candidates/validate` compares candidate metrics against the
incumbent using explicit metric constraints and a minimum sample size. Results are
persisted immutably with the metric constraints, sample thresholds, temporal/bootstrap settings and evidence-source context, then hash-linked in the lifecycle ledger. Caller-supplied metrics are explicitly identified as such; they are not independently recomputed. The response always sets
`deployment_authorized: false`; passing validation is only eligibility evidence.

The local `DeploymentController` also persists validation results for an immutable
artifact version. Deployment approval requires a passing persisted validation record,
a passing canary record for the same model/version, an approver identity and a reason.
Promotion consumes a one-use approval record. Direct promotion with a caller-supplied
`validation_status` is no longer supported.

## Canary checks and rollback

The lifecycle API endpoint `POST /api/v1/lifecycle/canary/check` evaluates minimum
traffic, error rate, p95 latency and regression. Insufficient traffic is inconclusive;
failed or inconclusive checks cannot authorize promotion.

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
and operational events. Feature-payload expiry clears only raw feature values from eligible
prediction records; it preserves prediction metadata and linked labels. Active legal holds
prevent both event deletion and feature clearing. Security audit records, investigations, profiles, derived artifacts and backups
are not removed by these policies. The apply operation is transactional with its
hash-linked security audit append. It is manually invoked; no scheduler is included.

## Console and current API coverage

The Next.js console provides workspace API connection, model registration, security-audit
verification, and initial operator controls for:
- Creating immutable retention policies and manually applying expiry.
- Evaluating retraining authorization and separately recording an explicit approval.
- Submitting candidate-vs-incumbent metric validation requests.
- Evaluating canary health from operator-submitted metrics.

The console displays API responses and keeps the API key in component memory rather than
browser local storage. It is an initial operator surface, not a complete management UI.

The console also provides model/version-scoped monitoring queries for classification and
regression performance, predicted-class confidence reliability, and operational health over
explicit ISO-8601 windows. Delayed-label endpoints use a separate labels-as-of cutoff. Operators
can load persisted investigation history and model audit history, and submit evidence-based
investigation evaluations using immutable policy/profile identifiers and aggregate current-feature
counts. The server recomputes evidence from a consistent persisted-data snapshot; the console
renders the returned evidence and status without treating missing samples as healthy.

The monitoring form requires the operator to enter a model ID and version. The current API does
not expose a model-version listing endpoint, so the console does not infer or fabricate versions.

## Investigation alerts

A persisted alert event is created when a newly recorded investigation has a `warning` or
`degraded` status. Healthy and insufficient-evidence investigations do not create alerts.
Alert identifiers are deterministic per investigation, and the SQLite uniqueness constraint
prevents duplicate alert events for the same investigation. On startup, the store backfills alert
events for pre-existing warning/degraded investigations.

- `GET /api/v1/models/{model_id}/versions/{model_version}/alerts?limit=100` lists alert
  events for the authorized model/version. The limit is constrained to 1–1000.
- `POST /api/v1/models/{model_id}/versions/{model_version}/alerts/{alert_id}/acknowledge`
  records an explicit human acknowledgement. It requires `investigation:write` permission.
  Repeating the acknowledgement by the same actor is idempotent; a different actor cannot
  overwrite the original acknowledgement.
- Alert state transition and the `alert.acknowledged` hash-linked model audit append occur in one SQLite transaction.

Acknowledgement is not resolution, suppression, or deployment authorization.

## Webhook notification routing

Workspace-scoped API controls manage HTTPS webhook destinations, severity filters,
delivery history and manual retry. Destination credentials are encrypted at rest using
AES-256-GCM. Configure MODELGUARD_NOTIFICATION_ENCRYPTION_KEY as URL-safe base64
for 32 random bytes and MODELGUARD_WEBHOOK_ALLOWED_HOSTS as a comma-separated
exact-host allowlist. Only HTTPS on port 443 is accepted. IP literals, redirects, proxy
environment variables and non-public DNS answers are rejected. Requests include HMAC-SHA256
signatures in X-ModelGuard-Signature and a timestamp in X-ModelGuard-Timestamp.

The SQLite outbox is unique per workspace/destination/alert. A separate supervised
modelguard-notify-worker leases due work, stores HTTP status and receipt IDs, and retries
with capped exponential backoff. The worker must share the database, encryption key and
host allowlist with the API. The API never sends requests while configuring destinations.
Deleting a destination disables it and erases its credential; the destination ID remains
reserved so historical delivery records retain their identity. Provision a replacement
with a new destination ID and secret. Retired destinations cannot be re-enabled.
Use network egress controls as a second SSRF boundary; the deployment-level hostname
allowlist must not be writable by workspace administrators.


It does not execute training, construct reproducible datasets, collect live serving
telemetry, register/promote deployment artifacts, or perform deployment promotion and
rollback. The local `DeploymentController` remains a separate Python interface.

The console's JSON request editors expose the versioned API payloads directly; operators
must use measured evidence and verify workspace, policy, model, and request identifiers
before submitting destructive or privileged actions.

See [self-hosted Docker instructions](SELF_HOSTED_DOCKER.md) and
[retention policy scope](DATA_RETENTION_POLICY.md).
