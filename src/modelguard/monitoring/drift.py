"""Dependency-free distribution comparisons; drift is not proof of model failure."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, log
from typing import Hashable, Sequence


@dataclass(frozen=True)
class DriftResult:
    reference_count: int
    current_count: int
    psi: float
    reference_proportions: tuple[float, ...]
    current_proportions: tuple[float, ...]
    categories: tuple[str, ...] = ()
    js_divergence: float | None = None


def _proportions(counts: Sequence[int], smoothing: float) -> tuple[float, ...]:
    total = sum(counts) + smoothing * len(counts)
    return tuple((x + smoothing) / total for x in counts)


def _psi(p: Sequence[float], q: Sequence[float]) -> float:
    return sum((b - a) * log(b / a) for a, b in zip(p, q, strict=True))


def jensen_shannon_divergence(p: Sequence[float], q: Sequence[float]) -> float:
    """Base-2 Jensen-Shannon divergence for probability vectors."""
    if len(p) != len(q) or len(p) == 0:
        raise ValueError("vectors must have equal non-zero length")
    if any(not isfinite(x) or x < 0 for x in (*p, *q)) or abs(sum(p)-1) > 1e-9 or abs(sum(q)-1) > 1e-9:
        raise ValueError("vectors must be valid probability distributions")
    m = [(a+b)/2 for a,b in zip(p,q,strict=True)]
    def kl(a: Sequence[float], b: Sequence[float]) -> float:
        return sum(x*log(x/y,2) for x,y in zip(a,b,strict=True) if x > 0)
    return (kl(p,m)+kl(q,m))/2


def _quantile(values: Sequence[float], fraction: float) -> float:
    pos=(len(values)-1)*fraction
    lo=int(pos); hi=min(lo+1,len(values)-1); w=pos-lo
    return values[lo]*(1-w)+values[hi]*w


def numeric_drift(reference: Sequence[float], current: Sequence[float], *, bins: int = 10, smoothing: float = 1e-6) -> DriftResult:
    """Compare numeric samples using reference quantile bins and PSI."""
    if len(reference) == 0 or len(current) == 0:
        raise ValueError("samples must be non-empty")
    if bins < 2 or smoothing <= 0:
        raise ValueError("bins must be >= 2 and smoothing positive")
    values=[float(x) for x in (*reference,*current)]
    if any(not (x == x and abs(x) != float('inf')) for x in values):
        raise ValueError("samples must be finite")
    ordered=sorted(float(x) for x in reference)
    edges=sorted(set(_quantile(ordered,i/bins) for i in range(bins+1)))
    if len(edges)==1:
        center = edges[0]
        epsilon = max(abs(center), 1.0) * 1e-9
        edges = [float('-inf'), center - epsilon, center + epsilon, float('inf')]
    else:
        edges[0]=float('-inf'); edges[-1]=float('inf')
    def count(sample: Sequence[float]) -> list[int]:
        result=[0]*(len(edges)-1)
        for raw in sample:
            x=float(raw); idx=len(result)-1
            for i in range(len(result)):
                if x < edges[i+1]: idx=i; break
            result[idx]+=1
        return result
    p=_proportions(count(reference),smoothing); q=_proportions(count(current),smoothing)
    return DriftResult(len(reference),len(current),_psi(p,q),p,q)


def categorical_drift(reference: Sequence[Hashable], current: Sequence[Hashable], *, smoothing: float = 1e-6) -> DriftResult:
    """Compare categorical samples over the union of observed categories."""
    if len(reference) == 0 or len(current) == 0:
        raise ValueError("samples must be non-empty")
    if smoothing <= 0:
        raise ValueError("smoothing must be positive")
    cats=tuple(sorted({str(x) for x in (*reference,*current)}))
    p=_proportions([sum(str(x)==c for x in reference) for c in cats],smoothing)
    q=_proportions([sum(str(x)==c for x in current) for c in cats],smoothing)
    return DriftResult(len(reference),len(current),_psi(p,q),p,q,cats,jensen_shannon_divergence(p,q))
