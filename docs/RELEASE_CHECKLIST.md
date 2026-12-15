# Release qualification

This checklist is the release gate for ModelGuard. A green pull-request workflow is
necessary but is not, by itself, a production-readiness claim.

## Package identity

- [ ] Confirm the release version in `pyproject.toml` and the API metadata are aligned.
- [ ] Confirm the declared Apache-2.0 license is accompanied by the complete license text.
- [ ] Build both wheel and source distribution from the exact release tag.
- [ ] Run `twine check` and install/import the built wheel outside the source tree.
- [ ] Verify the wheel and sdist contain the expected package modules and no secrets,
      local databases, test artifacts or environment files.
- [ ] Publish first to TestPyPI and verify clean installation before the production index.

## Code and evidence gates

- [ ] All stacked PRs are rebased onto their current dependency and have green CI on the
      final head commit, including Python 3.10, 3.11 and 3.12.
- [ ] The public API end-to-end test passes from ingestion and delayed labels through
      server-recomputed investigation, retraining authorization, explicit approval,
      candidate validation, canary evidence and audit verification.
- [ ] Retraining authorization uses deployment-owned startup policy. Caller-supplied
      policy identity, enablement, thresholds and cooldown must not affect the decision.
- [ ] Raw feature payload expiry is independently configured and tested. Expiry must
      preserve prediction metadata and linked labels, respect active legal holds, and
      append a hash-linked audit record without copying erased values.
- [ ] SDK retry, durable buffering, async ingestion, backpressure and schema-conformance
      tests pass on the final combined stack.
- [ ] Self-hosted Compose builds from a clean environment and verifies API and console
      health. Persistence, backup/restore and recovery are separately exercised.

## Security and governance gates

- [ ] Independent reviewers approve the security-sensitive changes; authors do not
      self-approve their own work.
- [ ] No unresolved blocking review threads or known high/critical vulnerabilities.
- [ ] Enable protected `main`: require pull requests, required CI checks, at least one
      independent approval, stale-approval dismissal and restricted force pushes/deletes.
- [ ] Review OIDC issuer/audience/JWKS settings, credential rotation, workspace isolation,
      TLS/reverse-proxy controls, backup encryption and retention/legal-hold procedures.
- [ ] Confirm the deployment profile and documented limitations match the intended
      release audience. The single-host SQLite Compose profile is not a distributed,
      multi-node or internet-hardened production deployment.

## Release execution

- [ ] Merge only after dependency order, review approvals and required checks are satisfied.
- [ ] Re-run the complete workflow on the final `main` commit.
- [ ] Prepare release notes listing capabilities, migrations, configuration, limitations
      and breaking changes.
- [ ] Tag the exact verified commit, publish distributions, verify installation, then
      create the GitHub release.
- [ ] Confirm rollback instructions and a known-good prior package/artifact are available.

## Current gate

The repository is in pre-release qualification. Do not tag or publish until every
required item above is checked on the final combined commit. A successful CI run does
not certify production suitability; actual training orchestration, live traffic
collection, distributed deployment, automatic retention scheduling, external audit
anchoring and production multi-tenant qualification remain outside the current scope.
