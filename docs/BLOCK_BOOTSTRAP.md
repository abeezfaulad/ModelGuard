# Dependence-aware paired block bootstrap

ModelGuard's paired block-bootstrap utility provides a deterministic percentile interval for the mean candidate-minus-baseline difference when paired observations are ordered and adjacent observations may be dependent.

## Contract

- Baseline and candidate arrays must contain the same number of finite numeric observations in corresponding order.
- `block_length` is explicit, bounded by the sample count, and at least two. ModelGuard does not guess it from the data.
- Each replicate samples circular contiguous blocks of paired differences with replacement until it reaches the original sample count.
- Confidence, resample count, seed, method, block length, and sample count are returned with the interval.
- Work is bounded to 20 million resampled draws.

## Interpretation and limitations

The method assumes the supplied order is meaningful and that a stationary local-dependence approximation is defensible. Circular wrap-around is an approximation. The interval does not correct for non-stationarity, seasonality, distribution shift, clustered units, multiple testing, or a poorly selected block length. Block length must be justified by the evaluation protocol.

This utility is not yet wired into the candidate-validation API or lifecycle authorization path. It does not authorize retraining, approval, promotion, or deployment. Until API integration and protocol-level acceptance tests exist, the existing candidate-validation behavior must not be described as block-bootstrap protected.
