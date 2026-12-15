# Lifecycle API and deployment safety gates

## Retraining authorization

`POST /api/v1/lifecycle/retraining/authorize` accepts a request ID, model/version,
persisted investigation ID, versioned policy identity, enabled flag, minimum labeled
sample threshold and cooldown.

The server resolves the investigation from its own SQLite event store. It rejects
caller-supplied investigation snapshots and requires the stored evidence provenance
`server_recomputed_from_persisted_event_store_snapshot`. The measured performance
decision state and labeled sample count are taken from that persisted evidence; clients
cannot override them in the authorization request. Drift-only or unknown performance
evidence is not sufficient. The cooldown is derived from the lifecycle ledger's previous
approved request, not from a caller-supplied timestamp.

A successful result is `eligible_for_approval`, not an executed training job.
`POST /api/v1/lifecycle/retraining/{request_id}/approve` records a separate explicit
approval and reason. The system does not start a training worker, construct a dataset,
or launch MLflow. Those integrations remain unimplemented.

## Candidate validation

`POST /api/v1/lifecycle/candidates/validate` compares candidate metrics against the
incumbent using explicit metric constraints and a minimum sample size. Results are
persisted immutably and hash-linked in the lifecycle ledger. The response always sets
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
