# Historical metric comparison and uncertainty

**Status:** the statistical comparison primitives in this document are implemented; API integration, production policy calibration and end-to-end qualification remain open.

ModelGuard must not infer deterioration by comparing two point estimates alone. A comparison must use an explicit baseline and current window, report sample sizes, preserve the label-observation cutoff, and quantify uncertainty around the difference.

## Implemented primitives

The dependency-free `modelguard.monitoring.comparison` module currently provides:

- **Binary accuracy:** Newcombe's confidence interval for the difference between two independent proportions, constructed from Wilson score intervals.
- **Regression MAE:** a deterministic percentile bootstrap interval for current-minus-baseline mean absolute error, resampling observations independently within each window.
- **Policy boundary check:** a helper that confirms degradation only when the complete interval crosses a predeclared regression tolerance in the adverse direction.

The sign convention is always:

`difference = current_metric - baseline_metric`

Therefore:
- For higher-is-better metrics such as accuracy, a negative difference is adverse.
- For lower-is-better metrics such as MAE, a positive difference is adverse.

An interval overlapping the policy boundary is inconclusive; it is not evidence of health. An interval wholly beyond the boundary supports a regression conclusion, subject to all other acceptance gates.

## Assumptions and limitations

- The two windows must represent comparable task definitions, model identity/version semantics, label definitions, schemas, populations and evaluation protocols. The helper cannot establish comparability.
- The accuracy interval treats the two window estimates as independent proportions. It is not a paired test.
- The MAE bootstrap assumes independent observations within and across windows. Temporal dependence, clustered users, repeated entities and covariate shift can invalidate nominal coverage; use a block/cluster-aware method when those structures exist. A 20-million-resampled-observation work limit prevents unbounded CPU use; callers must lower the resample count for larger windows.
- Bootstrap output is deterministic for a fixed input order, seed and resample count. This supports reproducibility, not statistical validity by itself.
- The current primitives do not address multiple-window/multiple-metric testing, sequential peeking, confidence-interval calibration under drift, subgroup fairness, or multiplicity correction.
- A confidence interval is not a posterior probability that the model is worse.
- Minimum sample and label-maturity requirements remain separate, mandatory gates. These functions do not decide whether a window is mature or sufficiently representative.

## Required API and product integration

Before these intervals can drive an investigation decision, ModelGuard must:

1. Persist or deterministically identify a baseline evaluation window and its immutable label cutoff.
2. Enforce task, schema, population and policy compatibility before comparing windows.
3. Report both window sample counts, labelled/unlabelled counts, label maturity, point estimates, interval, confidence level, method and comparison provenance.
4. Require a policy-defined minimum sample size in both windows.
5. Apply a predeclared practical regression tolerance; statistical evidence alone must not create a retraining authorization.
6. Mark comparisons as `insufficient_evidence` or `incomparable` when inputs are missing or incompatible.
7. Add tests for delayed/corrected labels, repeated observations, temporal dependence, multiple comparisons and deterministic recomputation.
8. Keep drift, operations and data-quality evidence separate from outcome degradation.

## Example interpretation

Suppose baseline accuracy is 0.95 and current accuracy is 0.70. The helper estimates the difference and its confidence interval. If the full interval lies below a predeclared `-0.05` tolerance, the accuracy comparison supports a material regression. If the interval overlaps that boundary, the correct conclusion is inconclusive and the investigation must not silently call the model healthy.

The interval does not explain *why* the model changed. That requires separate evidence correlation with explicit provenance and non-causal language.

## REST comparison endpoint

The API exposes:

`GET /api/v1/models/{model_id}/versions/{model_version}/monitoring/compare`

Required query parameters:
- `baseline_start`, `baseline_end`
- `current_start`, `current_end`
- `labels_as_of`

Optional parameters:
- `performance_kind=classification|regression` (default: classification)
- `min_samples` (default: 30, minimum 2)
- `confidence` (default: 0.95)
- `tolerance` (default: 0.05)
- `resamples` (default: 2000; used for MAE bootstrap)

The endpoint requires timezone-aware, ordered, non-overlapping windows and one shared label cutoff. Both windows are read inside a single SQLite read transaction. The endpoint uses the latest label revision observed by the supplied cutoff, and reports labeled and unlabeled counts separately.

For classification it currently accepts binary integer labels/predictions and compares accuracy. For regression it compares per-observation absolute errors and MAE. Unsupported/malformed data and insufficient label counts fail closed.

**Critical limitation:** this endpoint only establishes that both windows belong to the same registered model version and task kind. It cannot establish that their underlying populations, cohorts, feature schemas or evaluation protocols are equivalent. It therefore returns `population_comparability: "unverified"` and describes any interval result as a *statistical regression signal*, never as a definitive model-degradation verdict. A caller must not use this response alone to authorize retraining or deployment.

The SQLite method `comparison_windows` reads both windows under one database snapshot to avoid baseline/current reads straddling concurrent writes. This provides local snapshot consistency, not an immutable external dataset snapshot.
