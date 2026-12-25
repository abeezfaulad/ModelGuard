# Backup, restore and recovery runbook

**Status:** The event store and lifecycle ledger each expose an integrity-checked atomic SQLite backup primitive, with functional restore tests. Deployment state adds a third backup component: the complete deployment root, including the default controller database, every hashed per-workspace controller database, and every immutable artifact tree. All three components must be backed up and restored as one coordinated application snapshot while API and worker writes are quiesced. Scheduled/off-host backup, automated restore orchestration, PostgreSQL recovery, and measured RPO/RTO are not yet implemented or qualified. Do not treat this document as a production disaster-recovery
certification.

## Supported primitive

`SQLiteEventStore.backup_to(destination)` uses SQLite's online backup API while holding
the store lock, writes to a temporary file in the destination directory, runs
`PRAGMA integrity_check`, and atomically replaces the destination only after the
integrity check succeeds. It refuses to overwrite the active database path.

The event-store restore test checks registry state, delayed labels, audit-chain validity
and SQLite integrity. The lifecycle-ledger restore test checks concurrent audit appends,
canary records, audit-chain validity and SQLite integrity. These are functional tests,
not crash-injection or operational recovery drills.

## Operator procedure (single-node SQLite)

1. Stop API and worker writers to obtain a coordinated snapshot across both databases.
   Do not copy live SQLite databases with ordinary file copy.
2. Call `SQLiteEventStore.backup_to(...)` for the configured `MODELGUARD_DATABASE`
   and `LifecycleLedger.backup_to(...)` for the sibling `.lifecycle` database. Also
   preserve the complete `MODELGUARD_DEPLOYMENT_ROOT` tree (or its documented default
   sibling directory), including `deployments.sqlite3`, the `artifacts/` tree, and all
   `workspaces/<sha256(workspace_id)>/` subdirectories. Deployment pointers and audit
   records refer to artifacts in that tree; a database-only deployment backup is not
   restorable. Keep all components together under one manifest and timestamp.
3. Create copies on a separate filesystem or host. Encrypt them at rest and restrict
   access to the ModelGuard service/operator identity.
4. Preserve a dated manifest containing the ModelGuard version, schema version, backup
   timestamp, source instance identifier, file checksum and operator identity. Do not
   include API keys, bearer tokens or feature payloads in the manifest.
5. Before restore, preserve the failed database as read-only evidence. Never overwrite
   the only available copy.
6. Restore the event store and lifecycle ledger to their selected paths and restore the complete deployment root. New controller databases store artifact paths relative to the deployment root and can be relocated with the full artifact tree. For a legacy database that still stores absolute paths, first open it once at its original root so startup migrates in-root paths to relative form; direct relocation of an unmigrated legacy backup is not supported. Then verify:
   - `PRAGMA integrity_check` returns exactly `ok`;
   - `PRAGMA foreign_key_check` returns no rows;
   - the application opens the restored event store, lifecycle ledger and every
     workspace deployment controller at the preserved deployment-root path;
     event-store/lifecycle audit verifiers report
     `valid: true`, and every artifact referenced by a deployment pointer/approval is
     present and passes its recorded SHA-256 check;
   - expected workspace/model counts and a known prediction/label sample are present;
   - API authentication and workspace-scoped reads work in an isolated test instance.
7. Only after verification, point the service at the restored database and restart it.
   Record the restore operator, source backup, checksums, verification output and
   recovery time in an external incident record.
8. Keep the original database and selected backup until the recovery is accepted.

Example integrity checks:

```sql
PRAGMA integrity_check;
PRAGMA foreign_key_check;
```

## Required qualification before production

- Automated scheduled backups with failure alerts and a manifest covering event store, lifecycle ledger, every workspace deployment database and all artifact bytes.
- Encrypted, off-host copies and tested key recovery.
- Retention/rotation for backup artifacts and protection against ransomware deletion.
- Crash-injection tests during writes and during backup replacement.
- Restore drills from both recent and older backups, including schema migrations, legacy absolute-path migration, deployment-root relocation and clean-host verification.
- Concurrent writer/backup testing and disk-full/permission-failure testing.
- Documented and measured recovery point objective (RPO) and recovery time objective
  (RTO), including the maximum accepted loss window.
- PostgreSQL-specific backup, point-in-time recovery and restore qualification for
  multi-user deployments.

Until those gates pass, supported claims are limited to a consistent local SQLite
backup primitive and a functional restore test.
