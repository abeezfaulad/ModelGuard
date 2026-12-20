"""Monitoring primitives."""
from .drift import categorical_drift, jensen_shannon_divergence, numeric_drift
from .evidence import (
    compare_aggregate_profiles, confidence_reliability, correlate_evidence, distribution_drift,
)
from .performance import classification_metrics, regression_metrics
from .comparison import MetricComparison, compare_accuracy, compare_mae, confirms_degradation
from .statistics import kolmogorov_smirnov_statistic, wasserstein_1d

__all__ = [
    "categorical_drift",
    "jensen_shannon_divergence",
    "numeric_drift",
    "compare_aggregate_profiles",
    "confidence_reliability",
    "correlate_evidence",
    "distribution_drift",
    "classification_metrics",
    "regression_metrics",
    "MetricComparison",
    "compare_accuracy",
    "compare_mae",
    "confirms_degradation",
    "kolmogorov_smirnov_statistic",
    "wasserstein_1d",
]
