"""Outcome-based model performance metrics.

Metrics are computed only over explicitly paired predictions and labels. The
caller is responsible for choosing a valid temporal evaluation window.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, sqrt
from typing import Hashable, Sequence


@dataclass(frozen=True)
class ClassificationMetrics:
    count: int
    accuracy: float
    precision: float
    recall: float
    f1: float
    true_positive: int
    false_positive: int
    true_negative: int
    false_negative: int


@dataclass(frozen=True)
class RegressionMetrics:
    count: int
    mae: float
    mse: float
    rmse: float


def classification_metrics(
    y_true: Sequence[Hashable], y_pred: Sequence[Hashable], *,
    positive_label: Hashable = 1,
) -> ClassificationMetrics:
    """Binary classification metrics with zero-division-safe semantics."""
    if len(y_true) == 0 or len(y_pred) == 0 or len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must be non-empty and equal length")
    tp = sum(t == positive_label and p == positive_label for t, p in zip(y_true, y_pred))
    fp = sum(t != positive_label and p == positive_label for t, p in zip(y_true, y_pred))
    tn = sum(t != positive_label and p != positive_label for t, p in zip(y_true, y_pred))
    fn = sum(t == positive_label and p != positive_label for t, p in zip(y_true, y_pred))
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return ClassificationMetrics(len(y_true), (tp + tn) / len(y_true),
                                 precision, recall, f1, tp, fp, tn, fn)


def regression_metrics(y_true: Sequence[float], y_pred: Sequence[float]) -> RegressionMetrics:
    """MAE, MSE and RMSE; rejects NaN and infinite values."""
    if not y_true or not y_pred or len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must be non-empty and equal length")
    pairs = [(float(a), float(b)) for a, b in zip(y_true, y_pred)]
    if any(not (abs(a) < float("inf") and abs(b) < float("inf")) for a, b in pairs):
        raise ValueError("values must be finite")
    errors = [a - b for a, b in pairs]
    if any(not isfinite(error) for error in errors):
        raise ValueError("prediction errors must be finite")
    squared_errors = [error * error for error in errors]
    if any(not isfinite(error) for error in squared_errors):
        raise ValueError("squared prediction errors must be finite")
    mae = sum(abs(error) for error in errors) / len(errors)
    mse = sum(squared_errors) / len(errors)
    rmse = sqrt(mse)
    if not all(isfinite(value) for value in (mae, mse, rmse)):
        raise ValueError("regression metrics must be finite")
    return RegressionMetrics(len(errors), mae, mse, rmse)
