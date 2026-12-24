# Three-question reliability acceptance contract

**Status:** target acceptance contract; this is not a claim that all requirements are implemented.

ModelGuard succeeds when it can answer, with reproducible evidence and traceable decisions:

1. Is the deployed model actually becoming worse?
2. What evidence explains the deterioration?
3. Is retraining justified, and can a replacement model safely outperform the incumbent?

A dashboard that reports drift without establishing outcome degradation does not satisfy this contract. A recommendation without provenance, sample sufficiency, and explicit limitations does not satisfy it. A candidate that passes validation is not thereby authorized for deployment.

## 1. Is the model actually becoming worse?

### Required evidence

Every evaluation must identify and preserve:

- Model identity, immutable model version, task type, and applicable feature/output schema version.
- Explicit evaluation window with start and exclusive end timestamps.
- Label-observation cutoff (`labels_as_of`); labels arriving after that cutoff must not silently change a historical result.
- Immutable policy identifier and version, including task-specific thresholds and minimum sample requirements.
- Prediction count, eligible labelled count, excluded/late/corrected label counts, and the exact metric population.
- Current metric values and comparable baseline/incumbent values, with the metric direction and configured regression tolerance.
- Sample sufficiency and uncertainty information appropriate to the metric and comparison.

### Permitted conclusions

The decision must distinguish at least:

- **degraded** — sufficient, comparable outcome evidence crosses a predeclared task-specific regression boundary.
- **healthy** — sufficient, comparable outcome evidence remains within the policy boundary.
- **insufficient_evidence** — labels, sample size, baseline, schema compatibility, or required measurements are missing or inadequate.
- **warning** — a meaningful non-performance signal exists, but outcome degradation has not been established.

A distribution shift, PSI threshold, feature anomaly, or alert count alone must never prove model degradation. Missing labels are unknown, not healthy. Comparisons across incompatible schemas, tasks, populations, or time windows must fail closed or be explicitly marked non-comparable.

### Acceptance tests

- Delayed labels are evaluated only at the requested cutoff; later labels and corrections produce a new evaluation, not a silent rewrite.
- Under-sampled or incompatible windows cannot produce a healthy/degraded conclusion.
- A drift-only scenario remains a warning or insufficient-evidence result.
- A sufficiently sampled metric regression crosses the configured boundary and is traceable to its exact window, policy, and population.
- Repeating an evaluation against the same immutable inputs and policy produces the same evidence and decision.

## 2. What evidence explains the deterioration?

### Required evidence

An investigation must correlate, without conflating:

- Outcome/performance evidence (task metrics, calibration where supported, label coverage and maturity).
- Feature and prediction distribution evidence, including per-feature counts and sample sufficiency.
- Data-quality evidence (missingness, invalid values, schema violations, range/category changes) when such telemetry is available.
- Operational evidence (errors, latency, availability and pipeline/serving health) with source and observation windows.
- Model/version, policy, reference-profile and feature-schema changes.
- Temporal alignment, evidence references, provenance, and known gaps.

Each item must be labelled as a measured fact, a derived statistic, a caller-supplied observation, or a hypothesis. Correlation is not causation. ModelGuard must not present a likely explanation as a proven root cause.

### Required investigation record

Persist the complete decision snapshot, including:

- Evidence values, counts, units, source references and time boundaries.
- Policy and reference versions used.
- Per-signal state, aggregate decision, rationale and limitations.
- Evaluation timestamp and actor/credential attribution.
- Stable identifiers that let an operator retrieve the underlying events and reproduce the calculation.

Investigation persistence, audit append, alert creation and notification outbox intent must share one transaction or a documented durable reconciliation boundary. The current file-backed SQLite path implements a single event-store transaction for investigation, alert, audit and selected outbox rows; remote webhook delivery remains at-least-once. A crash must not leave a persisted alert without its intended delivery record, or a delivery record for an investigation that was rolled back.

### Acceptance tests

- A mixed signal scenario shows which features are shifted, which are under-sampled, and which outcome metrics are degraded.
- An operational incident is not mislabelled as model-quality degradation.
- Evidence with different windows or incompatible schema versions is not silently combined.
- Every explanation links to persisted evidence and records the policy/version used.
- Failure injection around investigation, audit, alert and outbox writes proves atomicity or deterministic recovery.
- Duplicate requests and worker retries remain idempotent; stale workers cannot overwrite newer delivery state.

## 3. Is retraining justified, and can a replacement safely outperform the incumbent?

Retraining is a lifecycle decision, not a side effect of drift or an investigation status.

### Retraining eligibility

A policy evaluation must use persisted, server-recomputed evidence and produce a traceable eligibility decision. It must specify:

- Which measured deterioration or policy condition justifies retraining.
- Required evidence domains, minimum sample sizes and label maturity.
- Why retraining is not justified when evidence is insufficient or drift is the only signal.
- Dataset/window selection rules and the immutable source-event cutoff.
- Resource, privacy, retention and execution constraints.

Eligibility, human authorization, training execution, candidate validation, deployment approval and promotion are separate states. No monitoring or investigation endpoint may implicitly authorize any later state.

### Reproducible candidate construction

Every candidate must be linked to an immutable training record containing:

- Dataset snapshot identity and content digest, source window, label cutoff and correction policy.
- Feature schema and preprocessing version.
- Training code/revision, configuration, random seeds, dependency/environment identity and relevant hardware/runtime details.
- Parent/incumbent model identity and candidate artifact digest.
- Training logs, resource usage, completion state and failure reason.

MLflow may be an optional integration, but the core evidence and safety contract must not depend on it.

### Candidate-vs-incumbent validation

Validation must compare candidate and incumbent on the same eligible evaluation population and protocol wherever the task permits. It must include:

- Predeclared primary and guardrail metrics, metric direction and regression tolerances.
- Minimum sample sufficiency and uncertainty intervals or another justified uncertainty method.
- Data/schema compatibility and integrity checks.
- Relevant subgroup/slice and robustness checks where policy requires them.
- Explicit treatment of missing, non-finite, incomparable or incomplete evidence.

A candidate must fail closed if required evidence is missing, malformed, non-finite, under-sampled or incompatible. A candidate may be eligible only when it meets the declared improvement/guardrail policy; a point-estimate improvement alone is not proof of safe superiority.

### Controlled deployment

- Validation eligibility does not equal deployment authorization.
- A named authorized operator must approve the exact candidate artifact, configuration and target.
- Promotion must verify artifact digest and approval freshness.
- Canary/rollout health must use predeclared checks and stop conditions.
- Rollback must restore the exact prior artifact and configuration, with a durable audit trail.
- A failed or inconclusive canary must not be reported as a successful replacement.

### Acceptance tests

- Drift without outcome deterioration does not authorize retraining.
- Degradation with insufficient labels or sample size blocks retraining eligibility.
- A candidate that improves the primary metric but violates a guardrail is rejected.
- Missing/non-finite/incompatible candidate evidence fails closed.
- Re-running validation with the same immutable artifacts and data produces the same result.
- An unapproved candidate cannot be promoted; an approved candidate with a mismatched digest cannot be promoted.
- Canary failure restores the exact incumbent artifact/configuration and records the reason.

## End-to-end release gate

The three-question contract is not complete until a deterministic, failure-injected journey proves:

1. Register an external model/version and compatible feature schema.
2. Ingest prediction events idempotently without requiring a framework migration.
3. Ingest delayed labels and corrections with explicit as-of semantics.
4. Evaluate comparable historical windows and establish healthy, degraded, warning or insufficient-evidence states correctly.
5. Produce an investigation whose evidence can be retrieved and recomputed.
6. Persist audit, alert and notification intent without a lost-write gap.
7. Evaluate retraining eligibility from the recorded evidence and policy.
8. Construct a reproducible candidate from a fixed dataset snapshot.
9. Validate candidate against incumbent with uncertainty and guardrails.
10. Require explicit approval, verify artifact integrity, perform a controlled rollout, and demonstrate exact rollback.

The journey must be tested across supported Python versions and self-hosted deployment, with concurrency, crash/restart, duplicate delivery, workspace isolation, retention and backup/restore cases. Reports must state what was tested and what remains unqualified.

## Non-negotiable product invariants

- Drift is not degradation.
- Unknown is not healthy.
- Hypothesis is not root cause.
- Retraining eligibility is not authorization.
- Validation approval is not deployment approval.
- Deployment is never automatic from monitoring.
- Every material decision is reproducible from versioned inputs, policy and persisted evidence.
- Every state transition is attributable and recoverable.
- The system remains model-agnostic and does not require users to replace their serving stack.

## Current qualification boundary (2026-12-25)

The following implementation evidence is present in the current draft PR stack and must still be integrated through the repository's normal merge/release process:

- Historical comparison can remain descriptive-only without signed evaluation runs; an attested path checks exact windows, labels-as-of, contract, cohort, evaluator identity and model artifact identity before it can support a degradation conclusion.
- Candidate validation uses immutable server-recomputed runs and requires trusted evaluator attestations, matching cohort/contract/task/window/cutoff and artifact-bound run evidence.
- Investigation, alert, audit and outbox intent share one file-backed SQLite transaction. Failure injection covers all four insert boundaries; restart, idempotent replay and concurrent independent-connection replay are tested.
- Local deployment APIs verify immutable artifact digests, signed canary telemetry, explicit approval, one-use promotion and checksum-verified rollback.

The following are deliberately **not** claimed as complete by these tests:

- The local deployment controller changes a local artifact pointer only. A live inference serving adapter, traffic splitting, multi-replica rollout and automatic post-promotion health-triggered rollback are not implemented or qualified.
- ModelGuard authorizes retraining from persisted evidence but does not itself execute a framework-specific training job. Dataset snapshot acquisition, training orchestration and candidate artifact production remain external integrations.
- Production backup/restore and disaster-recovery drills must be executed against the actual deployment storage and secret-management environment before production release.

A release candidate must preserve these boundaries in its UI and documentation; no endpoint or dashboard may imply live traffic has changed when only a local artifact pointer was updated.
