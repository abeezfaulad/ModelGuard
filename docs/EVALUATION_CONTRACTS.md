# Immutable evaluation contracts

**Status:** canonical contract validation and deterministic fingerprint primitives are implemented. Persistent registration, prediction-event binding, API enforcement, workspace isolation and historical-comparison gating remain required before a contract can establish comparability.

## Purpose

A model version alone does not establish that two evaluation windows measure the same task or population. ModelGuard therefore needs an immutable evaluation contract that describes the semantics of a measurement without retaining raw feature rows or sensitive prediction inputs.

The first contract schema supports the currently implemented historical metrics:

- binary classification accuracy, including an explicit positive-label convention;
- regression MAE, with no positive-label convention.

The contract records fingerprints—not raw feature values—for input schema, preprocessing, population definition, sampling protocol and evaluation exclusions. A fingerprint is evidence of identical declared metadata, not proof that a caller truthfully implemented the declaration.

## Version 1 shape

A version-1 contract contains exactly these fields:

- `schema_version`: integer `1`;
- `task`: `kind`, `metric`, `label_definition`, `positive_label`;
- `input`: `schema_fingerprint`, `preprocessing_fingerprint`;
- `population`: `definition_fingerprint`, `sampling_fingerprint`;
- `evaluation`: `protocol_version`, `exclusions_fingerprint`, `aggregation`.

All fingerprint values use the lowercase `sha256:<64 hex characters>` representation. The current aggregation contract is `per_observation`. Unsupported or missing fields are rejected rather than silently ignored.

## Canonicalization and immutability requirements

The dependency-free `modelguard.evaluation` module:

1. Validates the exact schema and supported task/metric pair.
2. Normalizes strings to Unicode NFC and rejects control/surrogate characters.
3. Serializes with sorted keys, compact separators, UTF-8 and non-finite JSON values disabled.
4. Enforces a 16 KiB canonical representation limit.
5. Computes a SHA-256 fingerprint over the canonical UTF-8 bytes.

The same canonical contract must produce the same fingerprint independent of mapping insertion order and supported Python version. Any semantic change requires a new contract identity/version and a new fingerprint; an existing identity must never be mutated.

## Privacy and trust boundaries

Do not include raw records, feature values, labels, customer identifiers, credentials or secrets in a contract. Hashing low-entropy sensitive values does not make them safe; fingerprints should describe schema/protocol definitions, not individual observations. Keep contracts workspace-scoped and audit registration. An unknown or missing event contract must remain explicitly unknown.

## Required next integration

Before the historical comparison endpoint can report comparable populations, the implementation must:

- persist canonical contract content and fingerprint in a workspace-scoped immutable registry;
- bind each prediction event to a registered contract or explicit unknown state;
- reject contract identity reuse with different canonical content;
- expose per-window contract fingerprints and event coverage;
- return `incomparable` for conflicting fingerprints and `insufficient_evidence` for missing/unknown contract coverage;
- verify contract task/metric semantics against the requested comparison;
- preserve legacy events as unknown and never infer a contract retroactively;
- enforce workspace authorization and test cross-workspace access, replay, concurrent registration and attempted mutation.

Even a matching fingerprint proves only declared-contract equivalence. It does not independently verify population representativeness, label correctness or the execution of preprocessing code.

## Implemented registry and ingestion binding

The SQLite event store now persists immutable contracts keyed by workspace, model and caller-supplied contract ID. Registration canonicalizes and fingerprints the contract, is idempotent for exact replays, rejects identity reuse with different content, and appends a workspace security-audit event in the same transaction. SQLite triggers reject updates and deletes.

The REST registration endpoint is:

`POST /api/v1/models/{model_id}/evaluation-contracts`

It requires the workspace-scoped `model:write` permission. The response exposes the contract fingerprint, not raw feature data.

Prediction ingestion may now include `evaluation_contract_id`. The store resolves that ID within the authenticated model workspace and writes the resulting fingerprint onto the event in the same transaction as the event insert. Unknown IDs and cross-workspace model references fail closed. Exact event replays include the fingerprint in their idempotency comparison, so a replay cannot silently change its evaluation binding.

Events submitted without an evaluation contract remain explicitly unknown (`contract_fingerprint = NULL`). A migration adds this nullable field to existing databases without inferring or backfilling contracts for historical events. This is intentional: historical contract identity cannot safely be reconstructed from predictions.

This increment establishes registry and ingestion provenance only. Historical comparison still reports `population_comparability: unverified` until the next increment adds window-level contract coverage and fail-closed comparison gating.


## Window-level comparability gate

Historical comparison summarizes contract coverage independently for each
window: prediction count, bound count, unbound count, invalid fingerprint
count, coverage ratio and distinct fingerprints.

The gate fails closed:

- An empty window, any unbound legacy event, or an invalid stored fingerprint
  yields `insufficient_evidence`.
- Multiple declared contracts inside either pooled window, or different
  fingerprints between windows, yields `incomparable`.
- Exactly one matching fingerprint in each fully bound window yields
  `declared_contract_match_execution_unverified`.

The last state is deliberately not called `comparable`. A fingerprint proves
that the caller declared matching contract metadata; it does not attest that
the preprocessing, sampling or label pipeline actually executed as declared.
The endpoint may return descriptive metric differences in this state, but
`degradation_supported` remains null and no degradation decision is made.
Legacy events are never backfilled or silently treated as comparable. The registered contract's task kind and metric must also match the requested comparison (binary classification/accuracy or regression/MAE); a task mismatch is incomparable.

## Candidate validation execution trust boundary

The candidate-validation API currently accepts aggregate metric values and sample counts in its request. These values are caller assertions; the API does not independently attest that the incumbent and candidate were executed against the declared populations, with the registered preprocessing and label protocol. Accordingly, the API records the metric comparison only as **inconclusive** and includes `evaluation_execution_provenance_unverified`. It never emits candidate eligibility from this request shape. The pure comparison helper remains available for deterministic local calculations, but its result is not a server-verified evaluation. The local `DeploymentController` applies the same fail-closed rule: caller-supplied aggregate metrics cannot produce an approvable validation record, even when a canary passes. This intentionally blocks promotion until immutable evaluation-run attestation is implemented.

A future trusted path must persist immutable evaluation-run records that bind model/version, registered contract fingerprint, population/cohort snapshot identity, input and label window boundaries, sample counts, metric outputs, evaluator identity/version and execution provenance. Both incumbent and candidate runs must be present and satisfy the same declared protocol before a server-side candidate decision can be considered. Contract fingerprints alone do not attest execution.


## Server-recomputed evaluation runs

The API endpoint `POST /api/v1/models/{model_id}/evaluation-runs` creates an immutable evaluation run from one registered model version and a bounded prediction window. It:

- resolves the registered contract inside the authenticated workspace;
- requires every prediction in the window to carry that exact contract fingerprint;
- selects the latest label revision known at the supplied `labels_as_of` cutoff;
- enforces a minimum labeled sample count and task/metric compatibility;
- recomputes accuracy or MAE from persisted predictions and labels;
- fingerprints the event and label-revision snapshot; and
- persists the result and an audit event atomically.

Run IDs are immutable and exact replays are idempotent. Reusing a run ID with different content is rejected. Run records retain aggregate metrics and opaque event/revision references only; they do not copy raw feature rows or labels.

Prediction ingestion may optionally include a `cohort_member_fingerprint`: a lowercase SHA-256 digest of a stable opaque sample identifier, shared by the same sample across model versions. The API stores no raw sample identifier. A run derives a cohort fingerprint from the sorted member fingerprints only when every labeled event supplies one. This permits the service to compare declared cohort membership without assuming that different event IDs represent the same population.

Candidate validation may reference an incumbent run and a candidate run. The API rejects mismatched model, contract, task, time-window, label-cutoff or cohort identities and stores both run IDs in the lifecycle audit. A matching cohort fingerprint is still caller-declared, not independently verified. Candidate results therefore remain `inconclusive` with `cohort_identity_caller_declared_unverified` and `evaluation_execution_provenance_unverified` until trusted cohort identity and preprocessing execution attestation exist. A passing aggregate comparison or canary cannot bypass that gate.

This is server-recomputed evidence from persisted prediction/label events, not cryptographic proof that the model or preprocessing pipeline executed exactly as declared. It does not authorize deployment.

## Trusted evaluator execution attestations

Server-side metric recomputation proves which persisted prediction/label snapshot ModelGuard measured. It does not, by itself, prove that the declared preprocessing and evaluation runtime actually produced those predictions. Candidate qualification therefore requires an additional Ed25519 execution attestation from an evaluator whose public key is provisioned by the deployment operator.

Provision trusted raw Ed25519 public keys out of band using the environment variable `MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON`. Its JSON shape is workspace-scoped:

```json
{
  "default": {
    "evaluator-prod-2026": "<base64-encoded 32-byte Ed25519 public key>"
  },
  "team-a": {
    "evaluator-team-a": "<base64-encoded 32-byte Ed25519 public key>"
  }
}
```

Never accept a public key supplied by the request as a trust root. Keep private signing keys in the evaluator's secret manager or hardware-backed key store; never place them in ModelGuard configuration or prediction metadata.

The `execution_attestation` object on evaluation-run creation contains `key_id`, base64 `signature`, `evaluator_version`, and a SHA-256 evaluator image digest. The evaluator signs the UTF-8 bytes of canonical JSON (sorted keys, compact separators, UTF-8, no NaN) containing:

- `schema_version` = 1, `workspace_id`, `model_id`, `model_version`, `run_id`;
- `contract_fingerprint`, `performance_kind`, `window_start`, `window_end`, `labels_as_of`;
- `sample_count`, `snapshot_fingerprint`, `cohort_fingerprint`;
- `evaluator_version`, `evaluator_image_digest`, `model_artifact_sha256` (normalized as `sha256:` plus 64 lowercase hexadecimal characters).

The server independently recomputes the snapshot and cohort fingerprints, verifies the signature against the workspace's configured trusted key, and persists the key ID and signed-message fingerprint in the immutable evaluation run and audit event. Exact run replays remain idempotent; a different signature identity or changed snapshot cannot reuse the run ID. Trusted signed runs are accepted only after the corresponding immutable model-version artifact is registered. The artifact digest is obtained from the local artifact registry, included in the signed message and persisted with the run. Before deployment approval, ModelGuard checks that both incumbent and candidate run digests still match the exact registered artifacts.

Candidate runs must also carry the same evaluator version and immutable image digest; otherwise the pair is incomparable. A verified signature means that a configured trusted evaluator key signed the exact evidence identity. It is not a mathematical proof that the evaluator's software was bug-free or that an external data provider was truthful. Trust still depends on secure key custody, evaluator deployment controls, reproducible images, and operator governance. Unsigned runs remain useful for monitoring but candidate validation stays inconclusive; legacy and caller-supplied metric payloads cannot satisfy the trust gate.

## Investigation and retraining evidence binding

`POST /api/v1/investigations/evaluate` requires a registered `contract_id`. The registered contract's task kind and metric must match the selected performance evaluator, and every prediction in the evaluation window must be bound to that exact contract fingerprint before performance metrics can influence the investigation decision. Missing, legacy-unbound or mixed-contract windows remain insufficient performance evidence.

The persisted evidence bundle records the contract ID/fingerprint and whether the full window was bound. Retraining authorization checks that persisted contract-binding result again; it rejects investigations whose performance evidence was computed from unbound or mixed-contract events. Contract binding is a declared ingestion relationship, not cryptographic proof that preprocessing executed as declared.

## Attested historical comparisons

The historical monitoring comparison endpoint remains descriptive-only when called with windows alone. To obtain a qualified degradation conclusion, provide both `baseline_run_id` and `current_run_id` for immutable evaluation runs that exactly match the requested model/version, windows, label cutoff and contract fingerprints.

Both runs must have trusted evaluator signatures, server-recomputed snapshot fingerprints, verified cohort identity, the same cohort fingerprint, the same evaluator key/version/image identity, and the same artifact-bound model SHA-256. Run sample counts must match the persisted labeled windows. Any missing attestation is insufficient evidence; a cohort, artifact, evaluator or window mismatch is incomparable. Only the attested path may set `degradation_supported` to a boolean. Window-only comparisons continue to return `degradation_supported: null`.


## Paired candidate uncertainty and dependence policy

Candidate validation computes paired candidate-minus-incumbent uncertainty only for trusted, artifact-bound evaluation runs with matching model, contract, evaluator identity, evaluation window, label cutoff and signed cohort identity. Per-observation records are aligned by unique cohort-member fingerprints. The service verifies that the labeled member count matches each immutable run's sample count, that both runs contain the exact same member set, and that each paired member has the same event timestamp and ground-truth label. Missing, duplicate, malformed, reordered, timestamp-mismatched, count-inconsistent or invalid observations fail closed.

The supported metrics are classification accuracy and regression MAE. The default `independent_pairs` policy uses paired individual resampling and assumes independent cohort members. The optional `ordered_blocks` policy uses circular contiguous paired blocks with an explicitly supplied block length; it assumes meaningful event order and approximate local stationarity. ModelGuard does not infer block length. Circular wrap-around is an approximation, not a guarantee for arbitrary time-series dependence.

Confidence defaults to 95% and bootstrap resamples to 2,000. Both are strictly typed and bounded. A predeclared multiple-testing family may be supplied with a stable family identifier and family size; ModelGuard applies Bonferroni confidence adjustment. The caller is responsible for declaring the complete family before inspecting results: the service does not persist or independently verify family membership across requests or control adaptive repeated looks. The bootstrap workload is capped at 20 million draws. Confirmed regression rejects a candidate; intervals overlapping the configured regression tolerance are inconclusive. Passing validation never authorizes deployment.
