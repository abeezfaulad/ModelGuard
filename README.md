# ModelGuard

**Machine Learning Reliability & Lifecycle Intelligence Platform**

Monitor. Detect. Diagnose. Validate. Recover.

ModelGuard is a model-agnostic reliability control layer for deployed machine-learning systems. It is designed to observe input and prediction changes, evaluate outcomes when labels arrive, investigate evidence, validate candidate models, and manage reversible local deployments.

> **Project status: active foundation / not production-ready.** The current repository contains working statistical primitives, local event persistence, a basic ingestion API and SDK, conservative decision logic, a candidate validation gate, and a checksum-verified local deployment controller. Enterprise multi-tenancy, distributed ingestion, full observability, and production security qualification are not complete.

## Core safety principles

- Drift is a signal, not proof of model failure.
- Missing or delayed labels mean performance is unknown, not healthy.
- Monitoring remains useful when retraining is disabled.
- A candidate must pass explicit validation before promotion.
- Deployment approval is explicit and auditable.
- Rollback restores the exact previously registered artifact and its configuration.
- Sensitive feature payloads are not collected by the default SDK.

## Implemented capabilities

| Area | Current implementation |
|---|---|
| Numeric drift | Reference-quantile PSI |
| Categorical drift | PSI and base-2 Jensen–Shannon divergence |
| Distribution statistics | Two-sample empirical KS distance and 1-D Wasserstein distance |
| Performance | Delayed-label binary classification and regression windows; predicted-class confidence reliability |
| Model registry | SQLite model identities and immutable versions; conflicting identity reuse is rejected |
| Event storage | SQLite prediction events, idempotency, delayed-label revision history, aggregate reference profiles, operational events, policies and investigations |
| API | Optional FastAPI registry, ingestion, historical performance, drift, operations, policy-backed investigations and audit verification |
| SDK | Standard-library synchronous Python client |
| Decisions | Evidence-aware conservative intervention policy |
| Candidate gate | Metric thresholds, regression tolerances and minimum sample size |
| Local deployment | Immutable SHA-256 artifacts, explicit promotion, audit history and exact rollback |
| CI | Python 3.10–3.12 test, compile and lint matrix |

Statistical outputs are measurements, not universal thresholds. The KS implementation returns the statistic only; it does not claim a p-value. PSI thresholds must be configured for the application and validated against its operating conditions.

## Quick start: core library

Python 3.10 or newer:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
pytest
```

Example:

```python
from modelguard.monitoring import numeric_drift, classification_metrics

drift = numeric_drift(
    reference=[10, 11, 12, 13, 14, 15],
    current=[10, 12, 14, 18, 20, 22],
)
print("PSI:", drift.psi)

quality = classification_metrics(
    y_true=[1, 0, 1, 0],
    y_pred=[1, 1, 0, 0],
)
print("Recall:", quality.recall)
```

## Run the local ingestion API

```bash
python -m pip install -e ".[api]"
export MODELGUARD_API_KEY="replace-with-a-long-random-secret"
uvicorn modelguard.api:create_app --factory --host 127.0.0.1 --port 8000
```

**Security status:** the API requires a bootstrap key unless the explicit unsafe `allow_unauthenticated=True` test/development opt-in is used. The bootstrap key is stored as a SHA-256 digest. Scoped service API keys, role permissions, revocation, expiry and API-boundary workspace isolation are implemented. This is not yet human identity/SSO, and the local SQLite deployment is not yet qualified for production multi-tenant hosting. Use a cryptographically random bootstrap secret of at least 32 characters and keep the API bound to localhost until deployment hardening is complete.

### Python SDK

```python
from modelguard.sdk import ModelGuardClient

guard = ModelGuardClient(
    api_url="http://127.0.0.1:8000",
    model_name="fraud-detector",
    model_version="1.0.0",
    api_key="replace-with-a-long-random-secret",
)

guard.register_model(display_name="Fraud detector")
guard.register_version(metadata={"runtime": "external"})
prediction_id = guard.log_prediction(1, confidence=0.91)
guard.log_label(prediction_id, 0)
```

The default SDK records prediction metadata, not raw feature vectors. Its synchronous calls raise on network failure; integrate them off the inference critical path or wrap them in your own bounded queue. It does not silently swallow monitoring failures or guarantee offline buffering.

## Evaluation evidence, retraining and local deployment

Evaluation contracts are immutable and workspace-scoped. Prediction events may be bound to a registered contract; mixed or missing contract coverage is insufficient performance evidence. ModelGuard recomputes metrics from persisted prediction/label events.

Candidate qualification requires incumbent and candidate evaluation runs with matching contract, cohort, task, window, label cutoff, evaluator version and evaluator image. Both runs must carry Ed25519 signatures from evaluator keys provisioned by the deployment operator. Caller-provided metrics and unsigned runs remain monitoring-only and cannot pass candidate qualification.

Configure the workspace-scoped trusted evaluator public keys out of band using `MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON`; see [evaluation contract and attestation documentation](docs/EVALUATION_CONTRACTS.md). Keep evaluator private keys in the evaluator's secret manager or hardware-backed key store. Never send private keys to ModelGuard.

Retraining authorization additionally requires a trusted evaluation run matching the investigation's model version, contract, exact time window, label cutoff, sample count and recomputed metric. An approved retraining request still requires a separate explicit approval.

The local deployment API and console support bounded artifact upload, SHA-256 integrity checks, persisted operator-submitted canary evidence, one-use approval, local version-pointer promotion, inspection and rollback. This is **single-host local deployment management**, not a live-serving orchestrator. Canary metrics are not independently collected, and promotion does not configure Kubernetes, cloud serving, load balancers or inference processes. See [local deployment API and safety boundaries](docs/DEPLOYMENT.md).

## API endpoints

- `GET /health`
- `POST /api/v1/models` — register an external model identity
- `POST /api/v1/models/{model_id}/versions` — register an immutable version
- `POST /api/v1/models/{model_id}/evaluation-contracts` — register an immutable evaluation contract
- `POST /api/v1/models/{model_id}/evaluation-runs` — create a server-recomputed evaluation run; optional trusted Ed25519 attestation
- `GET /api/v1/models` — list registered models and versions
- `POST /api/v1/predictions` — requires a registered model/version
- `POST /api/v1/labels`
- `GET /api/v1/models/{model_id}/predictions/{prediction_id}/label`
- `GET /api/v1/models/{model_id}/versions/{version}/monitoring/performance` — binary classification
- `GET /api/v1/models/{model_id}/versions/{version}/monitoring/regression` — regression MAE/MSE/RMSE
- `GET /api/v1/models/{model_id}/versions/{version}/monitoring/confidence` — predicted-class confidence reliability
- `POST /api/v1/models/{model_id}/versions/{version}/reference-profiles` — store aggregate histogram counts
- `POST /api/v1/models/{model_id}/versions/{version}/monitoring/drift` — compare current counts with a reference profile
- `POST /api/v1/operational-events` and `GET .../monitoring/operations` — bounded operational telemetry and window summaries
- `POST /api/v1/models/{model_id}/versions/{version}/investigation-policies` — create immutable, versioned decision thresholds
- `GET /api/v1/models/{model_id}/versions/{version}/investigation-policies/{policy_id}/{policy_version}` — retrieve a policy version
- `POST /api/v1/investigations/evaluate` — recompute performance, drift and operations from a consistent SQLite read snapshot
- `POST /api/v1/investigations` and `GET .../investigations` — legacy caller-supplied signal snapshots, explicitly marked as such
- `GET /api/v1/models/{model_id}/versions/{version}/audit` and `GET /api/v1/audit/verify` — inspect and verify the append-only hash-linked audit chain
- `POST /api/v1/lifecycle/retraining/authorize` — require a matching trusted evaluation run before eligibility; approval is a separate action
- `POST /api/v1/lifecycle/candidates/validate` — compare trusted incumbent/candidate evaluation runs
- `POST /api/v1/deployments/artifacts` — upload a bounded immutable artifact and record its SHA-256 digest
- `POST /api/v1/deployments/{model_id}/{version}/canary` — persist operator-submitted local canary evidence
- `POST /api/v1/deployments/{model_id}/{version}/approve` and `/promote` — one-use approval and local pointer promotion
- `GET /api/v1/deployments/{model_id}/current` and `POST /api/v1/deployments/{model_id}/rollback` — inspect and checksum-verify local rollback
- `GET /api/v1/deployments/{model_id}/audit` — inspect local artifact, validation, canary, approval, promotion and rollback events

Prediction events are idempotent by event ID and model/prediction ID. Conflicting reuse is rejected. Delayed label corrections are appended as revisions; the latest revision is returned by the lookup endpoint.

## Repository structure

```text
src/modelguard/
  api.py                 Optional FastAPI ingestion service
  sdk.py                 Standard-library Python SDK
  decision.py             Evidence-aware intervention policy
  deployment.py           Local artifact promotion and rollback
  validation.py           Candidate validation gate
  monitoring/
    drift.py              PSI and Jensen–Shannon divergence
    statistics.py         KS statistic and Wasserstein distance
    performance.py        Classification and regression metrics
  storage/
    sqlite.py             Model registry, prediction and delayed-label event store
tests/
docs/
```

## Development and verification

```bash
python -m pip install -e ".[dev,api]"
python -m pytest
python -m compileall -q src tests
python -m ruff check src tests
```

GitHub Actions runs this suite on Python 3.10, 3.11 and 3.12.

## Known limitations and next milestones

- Numeric PSI currently uses reference quantile bins; production-grade statistical calibration, small-sample policy and multiple-testing correction remain future work.
- Categorical categories are string-normalized; callers should avoid distinct category values with identical string representations.
- Performance endpoints cover binary classification, regression and predicted-class confidence reliability. Confidence reliability is not positive-class probability calibration; multiclass, ROC-AUC, fairness and probability-vector calibration are not implemented.
- Reference-profile drift compares caller-supplied aggregate histogram counts on fixed numeric edges or categorical categories. It does not extract features from prediction payloads or claim that drift proves model degradation.
- Operational telemetry stores bounded component/status/latency/error-code metadata, not raw exception messages. Its initial health summary is event-window based and not a full infrastructure observability agent.
- The new `/investigations/evaluate` workflow recomputes delayed-label performance, aggregate profile drift and operational health from a consistent local SQLite read snapshot under an immutable policy version. It requires caller-supplied aggregate current-feature counts; it does not extract raw features.
- Investigation policies currently support binary accuracy or regression MAE thresholds, PSI drift thresholds, operational failure-rate thresholds and optional p95 latency. They are model/version scoped, immutable by policy ID/version, and require explicit selection for each evaluation.
- Audit events are append-only through SQLite triggers and linked with SHA-256 hashes. This detects accidental or direct row tampering while the schema remains intact; it is not a signed external log and cannot protect against a privileged database administrator replacing the database or dropping triggers.
- Audit actor attribution is currently `api_key_holder` or `local_process`; per-user identity and RBAC are not implemented. The legacy `/investigations` endpoint remains caller-supplied and is explicitly labeled with its provenance.
- The event store currently stores prediction outputs and labels, not a complete feature-event warehouse. Registry metadata is caller-supplied and should not contain secrets or personal data.
- SDK async batching, retries, offline buffering and queue backpressure are not implemented.
- API workspace isolation, service-credential RBAC, OIDC bearer membership checks and fixed-window rate limits are implemented foundations. Manual workspace-scoped prediction/operational retention is implemented with legal holds and hash-linked audit records; automatic scheduling, broader data-class deletion and production secret rotation remain outstanding.
- Policy-gated retraining authorization requires trusted signed evaluation evidence; candidate validation and local artifact/canary/approval/promotion/rollback workflows are exposed through the API and starter console. Actual training-job orchestration, MLflow integration, distributed workers, cloud mode and live-traffic staged rollouts remain roadmap work.
- The historical local prototype has not been recovered or reconciled with this repository.

See [the development roadmap](docs/ROADMAP.md), [the safety model](docs/SAFETY_MODEL.md), [the target architecture](docs/ARCHITECTURE.md), [the threat model](docs/THREAT_MODEL.md), and [the lifecycle API guide](docs/LIFECYCLE_API.md).


### Service identities and workspace access

The configured `MODELGUARD_API_KEY` is the owner-level bootstrap credential for the configured workspace. Use it to issue scoped service credentials; generated secrets are returned once and only their SHA-256 digests are persisted.

Available service roles are `owner`, `admin`, `operator`, `analyst`, `ingestor`, and `reader`. Create and revoke credentials through the authenticated `/api/v1/security/api-keys` endpoints. An owner can create a workspace through `POST /api/v1/workspaces`; the response contains a one-time initial administrator key for that workspace. Model listing and model-bound API operations are restricted to the credential's workspace, and foreign model references return 404.

The service-credential path remains available alongside optional OIDC bearer-token authentication for individual users; this is not a browser login/session implementation. Do not share a bootstrap key with applications. Issue a separate least-privilege key per integration, rotate/revoke compromised keys, and keep all keys in a secret manager. Workspace isolation currently applies at the API boundary; SQLite remains a local single-process deployment profile, model identifiers are globally unique, and external audit anchoring, MFA enforcement, SAML/browser sessions and production multi-tenant qualification remain outstanding. Optional OIDC bearer authentication supports a configured HTTPS issuer/audience/JWKS, explicit workspace selection and audited membership-based RBAC; see [the security guide](docs/SECURITY.md). SQLite-backed fixed-window API limits apply per credential and to unauthenticated client IPs; these do not replace edge abuse controls. Credential and workspace lifecycle events are recorded in a separate workspace-scoped hash-linked security audit ledger. See [the security guide](docs/SECURITY.md).

## License

Apache-2.0.


### Historical delayed-label performance windows

The authenticated monitoring endpoint evaluates predictions in a timezone-aware
half-open interval `[start, end)`. Labels are selected only when their
`observed_at` timestamp is no later than the explicit `labels_as_of` cutoff.
This prevents later-arriving labels or corrections from leaking into a past
evaluation. Responses distinguish prediction, labeled, and unlabeled counts.
If fewer than `min_samples` labels are available (default 30), the response is
`insufficient_evidence` and metrics are omitted.

```http
GET /api/v1/models/{model_id}/versions/{model_version}/monitoring/performance
    ?start=2026-12-01T00:00:00Z
    &end=2026-12-02T00:00:00Z
    &labels_as_of=2026-12-05T00:00:00Z
    &min_samples=30
Authorization: Bearer <api-key>
```

This initial endpoint reports binary classification metrics only. It does not
infer degradation, trigger retraining, or authorize deployment. Callers must
choose an evaluation window and positive label appropriate to their task.


## Self-hosted web console

A starter Next.js console and Docker Compose profile are included for a single-host
SQLite deployment. See [the installation and qualification guide](docs/SELF_HOSTED_DOCKER.md).
The console uses the authenticated registry and security-audit APIs and exposes the
implemented monitoring, investigation, notification, retraining, candidate-validation
and local deployment workflows. It does not execute training or control an external
live-serving platform.
