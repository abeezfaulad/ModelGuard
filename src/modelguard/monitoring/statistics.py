"""Distribution statistics with explicit, dependency-free implementations."""
from __future__ import annotations

from typing import Sequence


def kolmogorov_smirnov_statistic(reference: Sequence[float], current: Sequence[float]) -> float:
    """Two-sample empirical KS distance; returns D, not a p-value."""
    if not reference or not current:
        raise ValueError("samples must be non-empty")
    a = sorted(float(x) for x in reference)
    b = sorted(float(x) for x in current)
    if any(not abs(x) < float("inf") for x in (*a, *b)):
        raise ValueError("samples must be finite")
    i = j = 0
    distance = 0.0
    while i < len(a) or j < len(b):
        value = min(a[i] if i < len(a) else float("inf"),
                    b[j] if j < len(b) else float("inf"))
        while i < len(a) and a[i] <= value:
            i += 1
        while j < len(b) and b[j] <= value:
            j += 1
        distance = max(distance, abs(i / len(a) - j / len(b)))
    return distance


def wasserstein_1d(reference: Sequence[float], current: Sequence[float]) -> float:
    """Exact empirical 1-Wasserstein distance for equally weighted 1-D samples."""
    if not reference or not current:
        raise ValueError("samples must be non-empty")
    a = sorted(float(x) for x in reference)
    b = sorted(float(x) for x in current)
    if any(not abs(x) < float("inf") for x in (*a, *b)):
        raise ValueError("samples must be finite")
    # Integrate the absolute difference between empirical quantile functions.
    points = sorted({i / len(a) for i in range(len(a) + 1)} |
                    {i / len(b) for i in range(len(b) + 1)})
    total = 0.0
    for left, right in zip(points, points[1:]):
        mid = (left + right) / 2
        av = a[min(int(mid * len(a)), len(a) - 1)]
        bv = b[min(int(mid * len(b)), len(b) - 1)]
        total += (right - left) * abs(av - bv)
    return total
