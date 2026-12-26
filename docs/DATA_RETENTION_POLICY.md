# Data retention and privacy policy contract

**Status:** Workspace-scoped policy creation, manual expiry execution, legal holds and
hash-linked security-audit records are implemented for prediction events, raw feature
payloads and operational events. Raw feature expiry is independent: it clears only the
stored feature payload while retaining the prediction event and its labels. Automated scheduling, API listing/version selection, derived-artifact cleanup,
backup expiry and a production privacy certification are not implemented. Expiry runs
only when an authorized administrator explicitly invokes the apply endpoint.

## Principles

- Minimize collection: predictions and privacy-safe summaries are the default. Raw
  features, prompts, labels containing personal data and arbitrary metadata require
  explicit opt-in and documented purpose.
- Retention is workspace-scoped, explicit, versioned and fail-closed. An absent or
  invalid policy must never silently mean indefinite collection is compliant.
- The policy engine must distinguish operational telemetry from security/audit evidence.
  Expiring predictions must not erase the security audit chain or rewrite historical
  decisions.
- Deletion must be auditable without copying the deleted payload into the audit record.
- Legal holds and incident holds override scheduled expiry and must themselves be
  authorized, scoped and audited.
- Deletion is not anonymization. Backups, exports, caches and downstream systems require
  separate expiry or purge handling.

## Data classes and required policy fields

Implemented policy records are immutable by workspace, data class and policy version.
They define a positive retention duration, enabled state, creation time and creator. No
duration is inferred from a UI default.

| Data class | Required treatment |
|---|---|
| Prediction events | Configurable expiry; delete linked label revisions in the same transaction |
| Raw feature payloads | Opt-in only; independently configured expiry; expiry clears feature values but preserves event metadata; legal holds prevent clearing |
| Delayed labels | Retain no longer than linked prediction unless a documented evaluation need applies |
| Operational events | Configurable expiry independent of prediction retention |
| Reference profiles | Explicit owner-controlled expiry; preserve only the minimum aggregate needed |
| Investigations/evidence | Preserve decision provenance; redact personal payloads rather than erase immutable decision history |
| Security audit events | Append-only; never purge through ordinary workspace retention |
| API credentials and memberships | Revoke promptly; retain minimal non-secret revocation evidence |
| Backups and exports | Separate encrypted retention schedule and verified expiry |

## Deletion protocol

The implemented prediction, raw-feature and operational expiry paths perform the following transactionally:

1. Resolve workspace and data-class scope server-side; never accept a caller-supplied
   workspace identifier as the sole authorization check.
2. Evaluate policy version, expiry cutoff, legal holds, dependency references and actor
   permissions before mutation.
3. Execute deletion atomically. For prediction deletion, remove dependent label revisions
   in the same transaction. For raw feature expiry, clear only `features_json` and `schema_version` on eligible prediction events; do not delete prediction events or labels. Legal holds exclude both event deletion and feature clearing.
4. Append a hash-linked audit event containing actor, workspace, policy/version, data
   class, cutoff, counts and a one-way digest of the deletion batch. Do not include
   deleted values, raw features, labels, tokens or direct personal identifiers.
5. Make retries idempotent and expose a batch identifier and terminal outcome.
6. Verify postconditions and audit-chain integrity. Fail closed if the audit append or
   deletion transaction cannot commit together.
7. Apply the same policy to derived artifacts, exports and backups, with explicit
   reporting of copies that cannot be synchronously erased.

## Privacy safeguards

- Never log authorization headers, bearer tokens, API-key secrets or raw request bodies.
- Support schema-level allowlists and redaction before persistence.
- Keep audit metadata minimal; hash identifiers where operationally sufficient.
- Separate access to audit records from access to model telemetry.
- Provide export and deletion reports that contain counts and identifiers needed for
  accountability, not the erased content.
- Require independent review for policy changes that shorten or extend retention.
- Test cross-workspace deletion attempts, concurrent ingestion during expiry, legal-hold
  races, rollback on audit failure, idempotent retries and backup expiry.

## Release gate

Do not advertise automatic retention scheduling or broad privacy-compliant deletion.
The current implementation covers only manually triggered prediction, raw-feature and
operational expiry in SQLite; derived records, exports, backups, legal requirements and scheduled
worker recovery remain outside its verified scope.
