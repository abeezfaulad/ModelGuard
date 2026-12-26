# Local deployment control

ModelGuard's deployment API provides a **single-host artifact pointer controller**. It is not a model server, Kubernetes operator, or distributed rollout engine. Promotion changes the verified local artifact pointer only; it does not switch a live inference runtime. A serving adapter must explicitly consume this pointer before any production traffic is changed.

## Required sequence

1. Register the model version in the workspace.
2. Upload its artifact as the raw request body to `POST /api/v1/models/{model_id}/versions/{model_version}/artifact` using `Content-Type: application/octet-stream`. Uploads are limited to 256 MiB. The controller copies the file into its managed artifact store, verifies SHA-256, and makes the model/version artifact immutable.
3. Register an immutable evaluation contract, ingest predictions and delayed labels bound to that contract, and create incumbent and candidate evaluation runs.
4. Candidate validation must reference both persisted run IDs. Each run must have an operator-trusted Ed25519 execution attestation, matching contract/task/window/label cutoff/cohort and evaluator version/image digest. The signed attestation also binds the exact model artifact SHA-256. Both incumbent and candidate artifacts must be registered before signed runs are created; candidate validation and later approval verify those stored digests again.
5. Submit canary telemetry to `POST /api/v1/lifecycle/canary/check`. It must include the model version, a timezone-aware telemetry window and an Ed25519 telemetry attestation. The attestation binds workspace, model/version, deployment ID, telemetry window, request/error/latency/regression metrics, thresholds, telemetry-agent identity and the exact artifact SHA-256.
6. Approve the candidate with `POST /api/v1/lifecycle/deployments/approve`. The API rechecks the persisted candidate validation, trusted run identities, artifact checksum and signed passing canary record.
7. Promote with `POST /api/v1/lifecycle/deployments/promote` and the one-use approval ID. The pointer update and deployment audit append are atomic in the local deployment database.
8. Roll back with `POST /api/v1/lifecycle/deployments/{model_id}/rollback` and a non-empty reason. Rollback restores the exact prior artifact pointer after checksum verification.

The current pointer is available from `GET /api/v1/lifecycle/deployments/{model_id}`; deployment audit history is available from `GET /api/v1/lifecycle/deployments/{model_id}/audit`. Public API responses do not expose host filesystem paths.

## Trusted telemetry keys

Configure canary-agent public keys out of band with `MODELGUARD_CANARY_TRUSTED_KEYS_JSON`. The JSON structure is workspace-scoped:

```json
{
  "default": {
    "canary-prod-2026": "<base64-encoded 32-byte raw Ed25519 public key>"
  }
}
```

Keep private keys in the telemetry agent's secret manager or hardware-backed key store. Never accept a request-supplied public key as a trust root. The agent signs canonical UTF-8 JSON using sorted keys, compact separators and no NaN. The signed fields are:

- `schema_version`, `workspace_id`, `deployment_id`, `model_id`, `model_version`;
- `window_start`, `window_end`, `requests`, `errors`, `p95_latency_ms`, `regression`;
- `minimum_requests`, `maximum_error_rate`, `maximum_p95_latency_ms`, `maximum_regression`;
- `agent_version`, `agent_image_digest`, and `artifact_sha256` (normalized as `sha256:` plus 64 lowercase hexadecimal characters).

The server obtains the artifact digest from its immutable artifact registry before signature verification. By default, the telemetry window must end within the last 24 hours and cannot be more than five minutes in the future; configure `MODELGUARD_CANARY_MAX_AGE_SECONDS` to change the maximum window age. A signature from a workspace-trusted key is an attestation by that telemetry agent, not a mathematical guarantee that the agent or its upstream metrics source is correct.

## Operational boundary

- Artifacts, deployment pointers, approvals, canary records and deployment audit records are stored in physically separate local controller roots per workspace. The workspace identifier is SHA-256 hashed before it is used as a path component; model identifiers remain separately namespaced within each workspace. On POSIX hosts, controller roots/model/version directories are mode `0700`, while the SQLite controller database and immutable artifact files are mode `0600`. These permissions restrict local filesystem access but are not encryption at rest; backup encryption remains operator-managed.
- Promotion and rollback are explicit authenticated actions; there is no automatic deployment or hidden traffic switch.
- Canary metrics are accepted only with a valid trusted telemetry signature. Unsigned caller-supplied metrics are rejected.
- This controller is single-host. Multi-replica deployment requires a shared transactional artifact store and a serving adapter with its own rollout/health/rollback contract.
- Configure `MODELGUARD_DEPLOYMENT_ROOT` to select a persistent artifact/controller directory. Without it, file-backed databases use a sibling `.deployments` directory; in-memory test apps use a temporary directory.


### Upgrade note for per-workspace deployment storage

The default workspace continues to use the configured deployment root for backward compatibility. Non-default workspaces use `workspaces/<sha256(workspace_id)>` beneath that root. Artifact database rows now store paths relative to each controller root; legacy absolute paths are migrated on startup when they resolve beneath the original root. For older shared controller databases, `migrate_legacy_workspace_model(legacy_root, target_root, model_keys)` copies all supplied model namespaces for one workspace, including artifacts, pointers, canaries, approvals, validations and audit records, into one new isolated workspace root. It opens the shared source database read-only, verifies copied artifact digests, writes a migration manifest and leaves the shared source untouched for rollback. The caller must enumerate every known model in the workspace and derive the same hashed model keys used by the API; this migration is explicit, not automatic.

For a complete registry-driven migration, stop the API and notification worker, preserve the old deployment root as a read-only rollback copy, and run:

```bash
python scripts/migrate_legacy_deployments.py \
  --event-database /path/to/modelguard.db \
  --legacy-root /path/to/legacy-deployments \
  --target-root /path/to/new-deployments
```

The command enumerates model/workspace pairs from the event-store registry, checks that every legacy deployment model key maps to a registered workspace/model, and creates the default and hashed non-default workspace roots. Review each `workspace-migration.json` and compare counts/digests before changing `MODELGUARD_DEPLOYMENT_ROOT` to the new root. The command refuses an existing target root; never point it at the live legacy root.
 Before upgrading an installation that has such records, preserve the old deployment root and perform a separately verified migration; the release upgrade gate remains open until that migration path is qualified.
