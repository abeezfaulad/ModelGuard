# ModelGuard safety invariants

1. Observation is not intervention: drift is not proof of model-quality degradation.
2. Unknown is not healthy: missing labels, insufficient samples, stale telemetry, and failed jobs are explicit states.
3. No implicit promotion: candidates require hard-gate validation and configured approval.
4. Preserve the incumbent artifact and compatible configuration until a replacement is safely committed.
5. Rollback restores the exact prior artifact digest and deployment configuration.
6. Monitoring and retraining failures must not block production inference.
7. Every metric records its window, sample count, reference identity, method, parameters, and status.
8. Raw feature capture is opt-in and supports exclusion, redaction, retention, and access controls.

PSI thresholds are heuristics, not universal significance tests. Divergence measures distribution change, not model failure. Delayed or selectively observed labels can bias performance estimates. Statistical tests require assumptions, sample-size policy, and multiple-testing awareness.

Candidate states: eligible, rejected, inconclusive, blocked. Only eligible candidates may proceed to configured approval; this is not automatic deployment authorization.
