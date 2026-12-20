# Immutable evaluation contracts

**Status:** canonical contract validation, deterministic fingerprints, immutable workspace-scoped SQLite registration, audited registration, API lookup and prediction-event binding are implemented. Historical-comparison gating remains required before a contract can establish comparability.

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

## Implemented registry and event binding

The SQLite registry stores canonical contract JSON and its SHA-256 fingerprint under a workspace-scoped `(contract_id, version)` identity. Update/delete triggers enforce immutability. Registration and its audit event are committed in one transaction. Exact registration replay is idempotent; reusing an identity with different canonical content returns a conflict.

Prediction ingestion accepts optional `evaluation_contract_id` and `evaluation_contract_version` fields. Both must be supplied together and resolve inside the model's workspace. Event replay includes the contract binding in its idempotency comparison. Missing fields remain an explicit unknown state; legacy rows are migrated with NULL bindings and are never backfilled. Historical window reads now return each event's contract identity and fingerprint.

## Required next integration

Before the historical comparison endpoint can report comparable populations, the implementation must:

- expose per-window contract fingerprint counts and coverage;
- return `incomparable` for conflicting fingerprints and `insufficient_evidence` for missing/unknown contract coverage;
- verify contract task/metric semantics against the requested comparison;
- enforce workspace authorization and test cross-workspace access, replay, concurrent registration and attempted mutation;
- preserve the distinction between matching declared metadata and independently verified execution/representativeness.

Even a matching fingerprint proves only declared-contract equivalence. It does not independently verify population representativeness, label correctness or the execution of preprocessing code.
