# Controlled retraining orchestration

ModelGuard schedules training only after the evidence and approval gates have completed. Drift by itself never creates a training job, and a successful training job never authorizes deployment.

## Lifecycle

1. Monitoring and investigation establish persisted, contract-bound performance degradation with sufficient delayed labels.
2. A deployment-owned retraining policy evaluates eligibility. The request stores the complete immutable policy snapshot.
3. A different principal approves the request. The ledger rechecks the current policy snapshot and cooldown atomically.
4. An operator registers a dataset snapshot containing an opaque source ID, content digest, sample count, training window, label cutoff, model version, evaluation contract and optional feature-schema version. ModelGuard stores metadata, not the dataset.
5. An administrator submits a job against that approved request and snapshot. The adapter must already be registered by deployment configuration; API data cannot select a Python module, shell command or image.
6. A separate worker claims the durable job, rechecks approval and policy, invokes the trusted adapter with deployment-owned resource limits, and verifies the output artifact.
7. The artifact is registered as a new candidate model version and copied into the workspace deployment artifact store. Training diagnostics and optional MLflow run ID are recorded.
8. The candidate must still complete independent evaluation, candidate validation, signed canary evidence and explicit deployment approval. The worker never validates, promotes or changes live traffic.

## API

- `POST /api/v1/training/datasets` registers an immutable dataset snapshot.
- `POST /api/v1/lifecycle/retraining/{request_id}/jobs` queues a job; the retraining request must already be approved under the active deployment policy.
- `GET /api/v1/training/jobs/{job_id}` reads workspace-scoped job status and result metadata.
- `POST /api/v1/training/jobs/{job_id}/cancel` cancels queued jobs. Running jobs are not force-killed by the API.

Dataset `source_id` must be an opaque, non-URL identifier. The `content_sha256` identifies the immutable source snapshot/manifest. The selected time window and label cutoff make the data selection reproducible; the registered evaluation contract and optional feature schema bind its semantics. The underlying training data stays in the operator's data system.

## Trusted adapter contract

Set `MODELGUARD_TRAINING_ADAPTER_FACTORY=package.module:factory` in the API and worker environments. The factory must return an adapter implementing the `TrainingAdapter` protocol with:

- Stable `adapter_id` and `version`.
- `isolation_mode = "container"`.
- `network_access = False`.
- `enforces_resource_limits = True`.
- A `run(...)` method that executes the actual trainer in an isolated container and writes one regular artifact file inside the supplied output directory.

The adapter must enforce the supplied CPU, memory, timeout, maximum-attempt and artifact-size limits. The worker verifies that its configured resource envelope is at least as restrictive as the queued job policy. The adapter must not place credentials in job config, result metadata or artifact metadata; credentials belong in the worker's secret manager or narrowly scoped mounted secret files.

The factory is operator-installed code loaded from trusted deployment configuration. Never expose it as an API field or accept adapter code, image names, commands, module paths or environment variables from job requests.

## Worker process

Install the API extra and the operator's adapter package in a dedicated worker image. Use the same event database, lifecycle database, deployment root and training work root as the API. Run:

```sh
modelguard-training-worker --once
# or run continuously with bounded polling:
modelguard-training-worker --poll-seconds 5
```

Required environment includes `MODELGUARD_DATABASE`, `MODELGUARD_TRAINING_ADAPTER_FACTORY`, the deployment root, and the same `MODELGUARD_RETRAINING_*` policy settings used by the API. Optional resource settings include `MODELGUARD_TRAINING_CPU_CORES`, `MODELGUARD_TRAINING_MEMORY_MB`, `MODELGUARD_TRAINING_TIMEOUT_SECONDS`, `MODELGUARD_TRAINING_MAX_ATTEMPTS` and `MODELGUARD_TRAINING_MAX_ARTIFACT_BYTES`.

Run the worker in a dedicated non-root container with a read-only root filesystem, no added capabilities, no network, bounded CPU/memory/PIDs, and only the persistent event/deployment/training volumes mounted. The worker and API must share the same database and deployment root. The default Compose profile does not start a training worker because no model-specific adapter is bundled.

The training queue and immutable dataset snapshots live in the event-store SQLite database, so the coordinated backup bundle includes them. Stop API and worker writers before creating a coordinated backup.

## Optional MLflow

MLflow is not a required dependency. Install `modelguard[mlflow]` only in the worker image when MLflow tracking is needed. Set `MODELGUARD_MLFLOW_ENABLED=true` and optionally `MODELGUARD_MLFLOW_TRACKING_URI` and `MODELGUARD_MLFLOW_EXPERIMENT`. For a network-isolated worker, use a local/file-backed tracking store or a deliberately designed isolated tracking path; do not silently give training containers general network access. The tracker logs job, dataset, adapter and candidate parameters, finite training diagnostics and the candidate artifact. MLflow metrics remain training diagnostics, not independent candidate qualification evidence.

## Failure and trust boundaries

- Job creation is idempotent per workspace key; candidate versions are reserved per model.
- Leases and worker ownership fence stale workers. Retries are bounded by the stored resource policy.
- Job state changes are hash-linked per job. The existing event-store backup includes job/snapshot tables.
- Adapter failures are recorded as sanitized error codes; exception text and secrets are not copied into the job record.
- Candidate artifact integrity is checked before publication. An orphaned unpromoted version may require operator reconciliation if a later publication step fails.
- No model-specific trainer is bundled. ModelGuard does not fetch training data, infer a dataset from monitoring events, or choose a training algorithm. Operators must supply and qualify an adapter.
- This orchestration does not provide distributed scheduling, GPU allocation, multi-node worker coordination, automatic MLflow server provisioning, live-serving traffic switching, or automatic promotion.
