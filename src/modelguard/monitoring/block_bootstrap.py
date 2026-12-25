"""Dependence-aware paired block bootstrap utilities.

This module estimates uncertainty for ordered, paired observations when adjacent
observations may be dependent. It assumes a reasonably stationary ordered
series and a caller-selected block length; it is not a universal correction for
drift, seasonality, clustered sampling, or arbitrary dependence.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil, isfinite
from random import Random
from typing import Sequence


@dataclass(frozen=True)
class BlockBootstrapComparison:
    """Candidate-minus-baseline mean difference and its percentile interval."""

    baseline_value: float
    candidate_value: float
    difference: float
    lower: float
    upper: float
    confidence: float
    method: str
    block_length: int
    sample_count: int
    resamples: int


def _finite_values(values: Sequence[float], name: str) -> list[float]:
    if isinstance(values, (str, bytes)) or len(values) < 2:
        raise ValueError(f"{name} values must contain at least two paired observations")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values):
        raise ValueError(f"{name} values must be numeric, not booleans or strings")
    try:
        converted = [float(value) for value in values]
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} values must be finite numbers") from exc
    if any(not isfinite(value) for value in converted):
        raise ValueError(f"{name} values must be finite numbers")
    return converted


def _mean(values: Sequence[float]) -> float:
    return sum(value / len(values) for value in values)


def _percentile(sorted_values: list[float], probability: float) -> float:
    position = probability * (len(sorted_values) - 1)
    lower_index = int(position)
    upper_index = min(lower_index + 1, len(sorted_values) - 1)
    fraction = position - lower_index
    return sorted_values[lower_index] * (1 - fraction) + sorted_values[upper_index] * fraction


def compare_paired_block_bootstrap(
    baseline_values: Sequence[float], candidate_values: Sequence[float], *,
    block_length: int, confidence: float = 0.95,
    resamples: int = 2000, seed: int = 0,
) -> BlockBootstrapComparison:
    """Compare ordered paired values by resampling circular contiguous blocks.

    Input order is significant and must represent the intended time/order axis.
    Choose block_length from domain knowledge or separately validated dependence
    analysis; this helper does not infer it.
    """
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a finite number between 0.5 and 0.999")
    confidence = float(confidence)
    if not isfinite(confidence) or not 0.5 <= confidence <= 0.999:
        raise ValueError("confidence must be a finite number between 0.5 and 0.999")
    if type(block_length) is not int or block_length < 2:
        raise ValueError("block_length must be an integer of at least two")
    if type(resamples) is not int or not 200 <= resamples <= 100000:
        raise ValueError("resamples must be an integer between 200 and 100000")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    baseline = _finite_values(baseline_values, "baseline")
    candidate = _finite_values(candidate_values, "candidate")
    if len(baseline) != len(candidate):
        raise ValueError("baseline and candidate values must have equal paired lengths")
    count = len(baseline)
    if block_length > count:
        raise ValueError("block_length cannot exceed the paired sample count")
    blocks_per_sample = ceil(count / block_length)
    actual_draws = blocks_per_sample * block_length
    if resamples * actual_draws > 20_000_000:
        raise ValueError("bootstrap workload exceeds the 20 million draw safety limit")
    differences = [new - old for old, new in zip(baseline, candidate, strict=True)]
    if any(not isfinite(value) for value in differences):
        raise ValueError("paired differences must be finite")
    difference = _mean(differences)
    baseline_mean = _mean(baseline)
    candidate_mean = _mean(candidate)
    rng = Random(seed)
    samples: list[float] = []
    for _ in range(resamples):
        drawn: list[float] = []
        for _ in range(blocks_per_sample):
            start = rng.randrange(count)
            drawn.extend(differences[(start + offset) % count] for offset in range(block_length))
        samples.append(_mean(drawn[:count]))
    samples.sort()
    tail = (1 - confidence) / 2
    return BlockBootstrapComparison(
        baseline_mean, candidate_mean, difference,
        _percentile(samples, tail), _percentile(samples, 1 - tail),
        confidence, "paired_circular_block_percentile_bootstrap",
        block_length, count, resamples,
    )
