# Release qualification checklist

A green pull-request workflow is necessary, but it is not by itself a production-readiness claim. Check every gate against the exact release candidate.

## Package identity and build

- [ ] Verify the normalized PyPI distribution name against the live PyPI project API and intended publisher account.
- [ ] Confirm the declared Apache-2.0 license is accompanied by the complete license text.
- [ ] Build wheel and source distribution from the exact release tag.
- [ ] Run `twine check` and install/import the wheel outside the source tree.
- [ ] Verify wheel/sdist contents and exclude secrets, databases, caches, test artifacts and environment files.
- [ ] Test on TestPyPI before production publication; use Trusted Publishing.

## Code and evidence

- [ ] All stacked PRs are integrated in dependency order and pass exact-head CI on Python 3.12, 3.13 and 3.14.
- [ ] Request-body limits cover declared-length and chunked requests; readiness checks cover both SQLite databases.
- [ ] SDK retries, durable outbox, async delivery, backpressure, dead letters and schema-conformance tests pass.
- [ ] Feature schemas are immutable and version-scoped; raw feature collection remains opt-in.
- [ ] Independent feature-payload retention preserves prediction metadata and labels, respects legal holds and writes audit evidence.
- [ ] Retraining approval requires a distinct principal, the complete persisted policy snapshot and an approval-time cooldown check inside the write transaction.
- [ ] Candidate validation stores its constraints, sample thresholds, temporal/bootstrap settings and evidence provenance.
- [ ] Canary evidence records its source and exact policy; caller-supplied metrics are not described as independently measured.
- [ ] The public API lifecycle test passes from ingestion and delayed labels through investigation, authorization, independent approval, candidate validation, signed canary, promotion, rollback and audit verification.
- [ ] Clean self-hosted Compose builds, verifies API readiness and console health, completes the lifecycle acceptance journey and tears down cleanly.
- [ ] Backup/restore, clean-host recovery and off-host backup procedures are separately qualified.

## Security and governance

- [ ] No unresolved blocking findings or high/critical dependency vulnerabilities.
- [ ] Review credential rotation, OIDC issuer/audience/JWKS configuration, workspace isolation and API-key handling.
- [ ] Review TLS/reverse-proxy limits, backup encryption, retention/legal-hold procedures and local outbox data handling.
- [ ] Require independent review for security-sensitive changes; authors do not approve their own changes.
- [ ] Protect `main` with required PR checks, independent approval, stale-approval dismissal and restricted force pushes/deletes.
- [ ] Confirm deployment limitations are explicit: the single-host SQLite Compose profile is not distributed, multi-node or internet-hardened production infrastructure.

## Release execution

- [ ] Merge only after dependency order, independent review and required checks are satisfied.
- [ ] Re-run the complete workflow on the final `main` commit.
- [ ] Prepare release notes covering capabilities, migrations, configuration, limitations and breaking changes.
- [ ] Tag the exact verified commit, publish distributions and verify clean installation.
- [ ] Confirm rollback instructions and a known-good prior package/artifact are available.

## Current qualification boundary

The current stack does not yet provide actual model training execution, MLflow orchestration, live serving traffic collection/switching, distributed deployment, automatic retention scheduling, off-host immutable audit anchoring, production browser OIDC sessions/CSRF, or independent external security certification. Do not claim these capabilities or publish until the remaining gates are completed.
