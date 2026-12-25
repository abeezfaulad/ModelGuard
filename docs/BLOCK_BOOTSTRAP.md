# Paired bootstrap candidate evaluation

ModelGuard candidate validation supports two explicit paired-observation policies:

- `independent_pairs` (default): paired observations are resampled individually (block length 1). This assumes independent cohort members.
- `ordered_blocks`: observations are sorted by event time and resampled as circular contiguous blocks. The caller must supply `block_length >= 2`; ModelGuard never guesses it.

Both modes require trusted, attested incumbent and candidate runs with matching contract, evaluator identity, evaluation window, label cutoff, artifact binding, and exact cohort identity. Per-observation pairs are aligned by cohort-member fingerprint. Missing, duplicate, or mismatched identities and mismatched temporal order fail closed.

The candidate-validation request accepts `confidence` (default 0.95) and `bootstrap_resamples` (default 2,000). Multiple comparisons can be controlled with a predeclared `multiple_testing_family_id` and `multiple_testing_family_size`. ModelGuard applies a Bonferroni adjustment to the confidence level: `1 - (1 - confidence) / family_size`. The family size is bounded, and a family identifier is required for sizes greater than one. The caller is responsible for using one stable family identifier and declaring the complete family size before inspecting outcomes; this API does not independently track or verify family membership across separate requests.

Accuracy uses candidate-minus-incumbent correctness; negative values indicate regression. MAE uses candidate-minus-incumbent absolute error; positive values indicate regression. Confirmed regression rejects the candidate; an interval crossing the configured tolerance is inconclusive. A passing result is eligibility only: it never authorizes approval, promotion, or deployment.

## Statistical limitations

The independent-pairs policy assumes independent cohort members. The ordered-block policy assumes meaningful event ordering and a reasonably stationary local-dependence process. Circular wrap-around is an approximation. Neither method corrects non-stationarity, seasonality, distribution shift, clustered units beyond the supplied order, adaptive repeated looks, or misspecified evaluation contracts. Block length and family membership must be predeclared and justified by the evaluation protocol. The 20-million-draw ceiling bounds computational work, not statistical error.
