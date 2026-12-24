# Local artifact and deployment workflows

ModelGuard exposes its single-host deployment controller through the API. These endpoints operate on an immutable local artifact store and an atomic local deployment pointer; they do **not** configure Kubernetes, a managed model-serving platform, a load balancer, or a production traffic router.

## API workflows

All endpoints require a workspace-authorized credential.

- `POST /api/v1/deployments/artifacts`: upload a base64 artifact (16 MiB maximum) with model ID, version and JSON config. The controller stores it immutably and returns its SHA-256 digest.
- `POST /api/v1/lifecycle/candidates/validate`: compare persisted incumbent/candidate evaluation runs. Only matching workspace-trusted Ed25519 attestations, cohorts, contracts, windows, evaluator versions and image digests can produce an eligible result. The approved result is also persisted into the local deployment gate for the candidate model version.
- `POST /api/v1/deployments/{model_id}/{version}/canary`: persist a canary result. These measurements are operator-submitted and are explicitly labelled as not independently probed. They are not a substitute for live serving telemetry.
- `POST /api/v1/deployments/{model_id}/{version}/approve`: issue a one-use approval only when the artifact checksum is valid, candidate validation is approved, and the referenced canary passed.
- `POST /api/v1/deployments/{model_id}/{version}/promote`: consume the one-use approval and atomically move the local deployment pointer after rechecking the artifact checksum.
- `GET /api/v1/deployments/{model_id}/current`: inspect the current local pointer and verify its artifact checksum.
- `GET /api/v1/deployments/{model_id}/audit`: inspect persisted artifact, validation, canary, approval, promotion and rollback events.
- `POST /api/v1/deployments/{model_id}/rollback`: atomically restore the previous registered version after checksum verification.

The local deployment database and artifact directory are placed under `MODELGUARD_DEPLOYMENT_DIR`, or by default at `{MODELGUARD_DATABASE}.deployments`. Keep this directory on durable storage and include it in backup/restore procedures. In-memory API mode creates a temporary local deployment directory and is for tests only.

## Safety boundaries and production gaps

- Candidate validation remains fail-closed without trusted evaluator attestations; caller-provided aggregate metrics do not qualify.
- A canary result currently records operator-submitted metrics. Live-traffic routing, automatic serving telemetry, canary traffic shifting, health probing and automatic rollback are not implemented by this local controller.
- Promotion updates a local version pointer. It does not restart or reconfigure an external inference service.
- Artifact uploads are size-limited and stored with SHA-256 verification, but production deployments should use object storage, signed artifact provenance, malware scanning and managed secret/key storage.
- Local deployment audit rows reject ordinary UPDATE/DELETE operations through SQLite triggers, but are not hash-chained and are not tamper-proof against a privileged database administrator who can replace the database or drop triggers. Production deployments should export audit evidence to an independent immutable system.
